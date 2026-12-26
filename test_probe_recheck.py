"""Offline tests for v4.4. All controller transport is replaced before a probe."""
from dataclasses import asdict, replace
from queue import SimpleQueue
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import catalog_probe
import monitor
import probe_recheck as review
from quality import (ProbeResult, QualityStore, assess_quality, quality_score,
                     subscription_signature, STALE_AFTER)
from standalone.engine import LocalController
from traffic_watch import ControllerSource


URL = 'https://www.gstatic.com/path?token=private-query'


class RecheckTests(unittest.TestCase):
    def test_transport_advice_requires_positive_ssh_and_explicit_negative_udp_results(self):
        from quality import probe_summary
        data = {'u': {'type': 'WireGuard'}, 'v': {'type': 'WireGuard'}, 't': {'type': 'SSH'}}
        positive = probe_summary(dict(u='timeout', v='failed', t='success'), data)
        note = review.RecheckResult('recovered', positive, current_status='timeout').text()
        self.assertIn('WireGuard 未测通，SSH 可达', note)
        self.assertIn('UDP', note)
        for status in ('skipped', 'unreported', 'throttled', 'success'):
            self.assertFalse(probe_summary(dict(u='timeout',v=status,t='success'), data).transport_note())
        self.assertFalse(probe_summary(dict(u='failed', t='failed'), data).transport_note())
        self.assertNotIn('SSH 可达', review.RecheckResult('cross_only',positive).text())

    def setUp(self):
        self.enterContext(patch.dict(monitor._provider_wait, {}, clear=True))
        self.s = monitor.Settings(group='G', url=URL, threshold=120000, secret='private-key',
                                  route_bindings={'google':'G','claude':'C','muse':'M'})
        self.data = {
            n: {'type': protocol, 'rw-source': 'private-' + source, 'id':n}
            for n, source, protocol in [('a','one','Trojan'), ('b','one','Trojan'),
                                        ('c','two','Trojan'), ('d','two','Vless'),
                                        ('e','three','WireGuard'), ('f','four','HTTP')]}
        for group in ('G', 'C', 'M'):
            self.data[group] = {'type':'Selector','now':'b','all':list('abcdef') + ['DIRECT']}
        self.data['DIRECT'] = {'type':'Direct'}
        self.pools = NS(bank='nodes', revision='v1', wire=lambda bank,n:(bank, 'wire-'+n))
        self.core = NS(nodes=tuple('abcdef'), pools=self.pools)
        owner = self.core
        class Private(LocalController):
            @property
            def owner(self):
                return owner
        backend = NS(core=self.core, engine_root='test', app_controller=Private)
        self.source = ControllerSource(backend, self.core, 'test', 'v1')
        self.calls = []
        self.response = lambda path, params: (504, None) if params['url'] == URL else (200, 44)
        self.snapshots = Mock(return_value=self.data)
        self.enterContext(patch.object(monitor.Controller, 'proxies', self.snapshots))
        self.enterContext(patch.object(Private, 'proxies', self.snapshots))
        self.enterContext(patch.object(monitor.Controller, 'request', side_effect=self.request))
        self.switch = self.enterContext(patch.object(monitor.Controller, 'switch'))
        self.enterContext(patch('standalone.windows_tun.other_tun', return_value=False))

    def request(self, method, path, *, params, **kwargs):
        self.assertEqual(method, 'GET')
        self.assertNotIn('/group/', path)
        self.calls.append((path, params.copy()))
        code, value = self.response(path, params)
        return NS(status_code=code, headers={'Retry-After':'318'}, json=lambda:{'delay':value})

    def run_job(self, source=None):
        events = SimpleQueue()
        job = catalog_probe.Job(1, subscription_signature(self.data, self.s.route_bindings), 'G',
                                'google', frozenset('bcde'), Event(), source=source)
        catalog_probe.worker(events, job, self.s, self.data, Event())
        rows = []
        while not events.empty():
            rows.append(events.get_nowait())
        self.assertEqual(rows[-1], ('done',1))
        return job, rows[-2][2], rows[-2][3]

    def test_both_modes_check_diverse_visible_nodes_and_compare_separate_hosts(self):
        for source in (None, self.source):
            with self.subTest(local=bool(source)):
                self.calls.clear()
                before = asdict(self.s)
                report = review.recheck_failures(self.s, self.data, names=list('abcde')+['DIRECT'], source=source)
                self.assertEqual(report.status, 'cross_only')
                self.assertEqual((report.same_ok, report.cross_ok), (0,2))
                self.assertEqual(report.same.counts, {'timeout':3})
                self.assertEqual(len(report.same.sources), 3)
                self.assertEqual(set(report.same.protocols), {'Trojan','VLESS','WireGuard'})
                self.assertNotIn('private-', repr(asdict(report)) + report.text())
                self.assertEqual(len(self.calls), 5)
                selected = [p for p, _ in self.calls[:3]]
                expected = ['/providers/proxies/nodes/wire-'+n+'/healthcheck' if source else
                            '/proxies/'+n+'/delay' for n in 'bde']
                self.assertEqual(selected, expected)
                self.assertTrue(all(params == {'url': URL, 'timeout':8000} for _,params in self.calls[:3]))
                cross = [params['url'] for _,params in self.calls[3:]]
                self.assertEqual(len(set(cross)), 2)
                self.assertTrue(all(url.startswith('https://') and 'gstatic' not in url and '?' not in url
                                    for url in cross))
                self.assertEqual(asdict(self.s), before)
                self.switch.assert_not_called()

    def test_catalog_cross_success_is_never_a_business_sample_in_either_mode(self):
        for source in (None, self.source):
            job, status, results = self.run_job(source)
            self.assertEqual(status, 'finished')
            self.assertEqual(job.recheck.status, 'cross_only')
            self.assertEqual(set(results), set('bcde'))
            self.assertTrue(all(v.status=='timeout' and v.delay is None and v.url == URL for v in results.values()))
            self.assertIn('仅供诊断', job.advisory)
            self.switch.assert_not_called()

    def test_only_recovered_same_target_repairs_manual_reading(self):
        self.s = replace(self.s, threshold=1000)
        self.response = lambda path, p: (200, 88) if p['timeout']==8000 and '/b/' in path else (503, None)
        job, status, rows = self.run_job()
        self.assertEqual((status, job.recheck.status), ('finished','recovered'))
        self.assertEqual(job.recheck.current_status, 'success')
        self.assertEqual(rows['b'].delay, 88)
        self.assertEqual(rows['c'].status, 'failed')
        self.assertEqual({params['url'] for _,params in self.calls}, {URL})
        self.assertEqual(self.s.threshold, 1000)
        self.switch.assert_not_called()

    def test_recovered_candidate_never_implies_current_succeeded(self):
        for source in (None, self.source):
            self.response = lambda path, p: (200, 88) if 'd/' in path else (504, None)
            result = review.recheck_failures(self.s, self.data, names=('b','d'), source=source)
            self.assertEqual((result.status, result.current_status), ('recovered', 'timeout'))
            result = review.recheck_failures(self.s, self.data, names=('d',), source=source)
            self.assertEqual((result.status, result.current_status), ('recovered', ''))
        self.switch.assert_not_called()

    def test_no_extra_probes_on_success_invalid_or_protected_route(self):
        for code, delay in ((200,55), (200,True), (500,None)):
            self.calls.clear()
            self.response = lambda path, params: (code, delay) if '/b/' in path else (504, None)
            job, _, _ = self.run_job()
            self.assertIsNone(job.recheck)
            self.assertEqual(len(self.calls), 4)
        self.calls.clear()
        for group in ('C','M'):
            self.assertEqual(review.recheck_failures(self.s, self.data, group=group).status, 'protected')
        for names in ([], ['DIRECT','gone']):
            self.assertEqual(review.recheck_failures(self.s, self.data, names=names).status, 'empty')
        self.assertFalse(self.calls)

    def test_denial_or_rate_limit_halts_immediately_and_blocks_repeat_panel_clicks(self):
        for code in (401, 403, 429):
            with self.subTest(code=code), patch.dict(monitor._provider_wait, {}, clear=True):
                self.calls.clear()
                self.response = lambda *args: (code, None)
                self.snapshots.reset_mock()
                first = review.recheck_failures(self.s, self.data)
                repeated = review.recheck_failures(self.s, self.data)
                self.assertEqual(first.status, 'denied' if code != 429 else 'throttled')
                self.assertEqual(repeated.status, first.status)
                self.assertEqual(first.retry_after, 318 if code == 429 else 60)
                self.assertEqual(len(self.calls), 1)
                self.snapshots.assert_called_once()

    def test_cross_throttle_keeps_business_failures_and_never_dispatches_next_target(self):
        self.response = lambda path, p: (504,None) if p['url'] == URL else (429,None)
        job, kind, retry = self.run_job()
        self.assertEqual((kind, retry), ('throttled', 318))
        self.assertEqual(len([p for _,p in self.calls if p['url'] != URL]), 1)
        self.assertEqual(set(job.partial), set('bcde'))
        self.assertTrue(all(item.status == 'timeout' and item.url == URL for item in job.partial.values()))

    def test_identity_change_cancellation_and_budget_discard_unverified_data(self):
        changed = {**self.data, 'b':{**self.data['b'], 'id':'new'}}
        self.snapshots.side_effect = [self.data, changed]
        self.assertEqual(review.recheck_failures(self.s, self.data).status, 'outdated')
        self.assertEqual(len(self.calls), 3)
        self.snapshots.side_effect = None
        for why in ('outdated', 'budget', 'cancelled'):
            self.calls.clear()
            self.pools.revision = 'v1'
            stop = Event()
            with patch('probe_recheck.time.monotonic', return_value=10) as clock:
                def interrupt(*args):
                    if why == 'outdated':
                        self.pools.revision = 'v2'
                    elif why == 'budget':
                        clock.return_value += review.REVIEW_BUDGET + 1
                    else:
                        stop.set()
                    return 200, 30
                self.response = interrupt
                result = review.recheck_failures(self.s, self.data, source=self.source, valid=lambda:not stop.is_set())
                self.assertEqual(result.status, why)
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(result.same_ok, 0)
                self.assertEqual(review.review_wait(self.s), 0)


class PurposeQualityTests(unittest.TestCase):
    @staticmethod
    def rows(values):
        return [dict(time=i, status='timeout' if value is None else 'success', delay=value, source='full')
                for i, value in enumerate(values)]

    def test_observation_and_missing_evidence_never_assign_purpose_scores(self):
        noise = [{'status':v, 'time':1} for v in ('cancelled','skipped','throttled','unreported')]
        noise += [dict(status='success', delay=v, time=1) for v in (None,0,False,-1,700000)]
        noise += [dict(status='success', delay=1, time=1, source=v) for v in ('cross','light','reference')]
        empty = quality_score(noise, 300, now=10)
        self.assertIsNone(empty['score'])
        self.assertIsNone(empty['assessment']['reachability'])
        for n in range(5):
            report = assess_quality(noise + self.rows([50]*n), 300, now=10)
            self.assertEqual(report['label'], '观察中')
            self.assertEqual(report['count'], n)
            self.assertIsNone(report['score'])
            self.assertIsNone(report['stability'])
            self.assertEqual(set(report['purposes'].values()), {'观察中'})

    def test_purpose_hints_distinguish_slow_steady_spiky_and_intermittent_nodes(self):
        def assess(*values):
            return assess_quality(reversed(self.rows(values)), 1000, now=10)
        steady = assess(490, 495, 500, 505, 510)
        self.assertEqual((steady['median_ms'], steady['jitter_ms'], steady['stability']), (500,5,1))
        self.assertEqual(steady['purposes']['continuous'], '较适合')
        self.assertEqual(steady['purposes']['interactive'], '需留意')
        spiky = assess(40, 400, 40, 400, 40)
        self.assertEqual(spiky['stability'], 0)
        self.assertEqual(spiky['purposes']['interactive'], '需留意')
        flaky = assess(50, 50, None, 50, 50)
        self.assertEqual((flaky['stability'], flaky['reachability']), (.5,.8))
        self.assertEqual(flaky['purposes']['browsing'], '较适合')
        self.assertEqual(flaky['purposes']['continuous'], '需留意')
        offline = assess(*([None]*5))
        self.assertEqual(offline['reachability'], 0)
        self.assertIsNone(offline['jitter_ms'])
        self.assertIsNone(offline['median_ms'])
        self.assertEqual(set(offline['purposes'].values()), {'未连通'})

    def test_display_cache_owns_its_purpose_verdicts_and_expires(self):
        store = QualityStore('unused')
        key = ('google', 'pool', 'n', URL)
        with patch('quality.time.time', return_value=100):
            for _ in range(5):
                store.record(*key, ProbeResult('success', 25, 'node', URL), 'scope', {})
        def display(now):
            return store.display_score(*key, 300, 'scope', {}, now)['assessment']
        display(100)['purposes']['interactive'] = 'edited'
        self.assertEqual(display(101)['purposes']['interactive'], '较适合')
        stale = display(101 + STALE_AFTER)
        self.assertEqual(stale['label'], '数据过期')
        for key in ('score','reachability','jitter_ms','stability','median_ms'):
            self.assertIsNone(stale[key])

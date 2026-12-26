"""Offline Windows probe contracts. No Tk root, child process, lease or network."""
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import catalog_probe as catalog
import main
import monitor
import quality
from quality import ProbeResult, QualityStore, node_fingerprint, subscription_signature
from standalone import backend, windows_tun
from standalone.engine import Core, Problem
from standalone.live import PREFIX


TARGET = 'https://check.invalid/path?token=private-query'
OTHER = 'https://check.invalid/path?token=another'


def settings():
    return monitor.Settings(
        group='G', url=TARGET, secret='private-secret',
        route_bindings={'google':'G', 'codex':'C', 'other':'O', 'claude':'P', 'muse':'M'},
        group_policies={'C': {'threshold': 9100}, 'P': {'probe_url': TARGET}, 'M': {'probe_url': TARGET}})


def snapshot():
    data = {n: {'id': n, 'type': 'Trojan' if n == 'a' else 'Vless',
                'rw-source': 'https://private-provider.invalid/token' if n == 'a' else 'pool',
                'rw-original': n, 'rw-revision': 'one'} for n in 'abcd'}
    data.update({g: {'type':'Selector', 'all':list('abcd'), 'now':'a'} for g in 'GCOPM'})
    return data


class QualityBatches(unittest.TestCase):
    def setUp(self):
        app = self.app = main.App.__new__(main.App)
        app.s, app.data, app.generation = settings(), snapshot(), 7
        app.quality_signature = subscription_signature(app.data, app.s.route_bindings)
        app.busy = app.runtime_busy = app.connection_stale = app.closing = False
        app.cancel, app.override_cancel, app.events = Event(), None, SimpleQueue()
        app.group_retry_until, app.values, app.active_page = {}, {}, 3
        app.root, app.display, app.update_route_cards, app.render = Mock(), Mock(), Mock(), Mock()
        app.quality_store, app.schedule_quality_save = Mock(), Mock()
        app.status = Mock()
        pane = NS(app=app, index=3, refresh=Mock(), tell=Mock(), measure_btn=Mock(),
                  measure_caption=lambda:'测速')
        self.catalog = catalog.CatalogProbe(pane)

    def launch(self, handler):
        app = self.app
        def immediate(target, daemon):
            return NS(start=target)
        with patch('main.threading.Thread', immediate), patch('main.Controller', side_effect=handler):
            app.launch_quality_evaluation()
        rows = []
        while not app.events.empty():
            rows.append(app.events.get_nowait())
        self.assertEqual(rows.pop(), ('done', app.generation))
        self.assertTrue(all(e[:2] == ('quality_result', app.generation) for e in rows))
        app.busy = False
        return rows

    def test_same_target_different_thresholds_have_independent_reads_and_resume(self):
        app = self.app
        calls = []
        def controller(s):
            calls.append((s.group, s.threshold, s.url))
            api = Mock(s=s)
            api.proxies.return_value = app.data
            if len(calls) == 2:
                api.group_delay.side_effect = monitor.ProbeUnavailable('HTTP 429 ' + TARGET, 321)
            else:
                api.group_delay.return_value = dict.fromkeys('abcd', s.threshold)
            return api
        first, failed = self.launch(controller)
        self.assertEqual(calls, [('G', 1500, TARGET), ('C', 9100, TARGET)])
        self.assertEqual({r for r, n in first[3]}, {'google','other'})
        self.assertNotIn('private-query', repr((first, failed)))
        for row in (first, failed):
            app._accept_quality_batch(*row[2:])
        self.assertEqual(set(app.group_retry_until), {'C'})
        self.assertNotIn('private-query', repr(app._quality_retry))
        with patch('main.time.monotonic', return_value=app.quality_next_due + 1):
            resumed, = self.launch(controller)
            app._accept_quality_batch(*resumed[2:])
        self.assertEqual([g for g, _, _ in calls], ['G', 'C', 'C'])
        self.assertEqual(app.quality_store.record.call_count, 12)
        self.assertEqual({r.delay for r in resumed[3].values()}, {9100})
        self.assertIsNone(app._quality_retry)

    def test_policy_id_and_source_changes_between_read_and_accept(self):
        app = self.app
        app.independent = True
        app.backend = NS(core=NS(pools=NS(revision='one')), engine_root='engine')
        def controller(s):
            api = Mock(s=s)
            api.proxies.return_value = app.data
            api.group_delay.return_value = dict.fromkeys('abcd', 21)
            return api
        row = self.launch(controller)[0]
        for target, key, value in ((app.data['a'],'id','new'), (app.data['a'],'rw-source','new'),
                                   (app.data['a'],'rw-source-id',97),
                                   (app.s.group_policies['C'],'threshold',19000)):
            with patch.dict(target, {key:value}):
                app._accept_quality_batch(*row[2:])
        app.backend.core.pools.revision = 'next'
        app._accept_quality_batch(*row[2:])
        app.quality_store.record.assert_not_called()
        app.schedule_quality_save.assert_not_called()

    def test_history_keeps_query_distinct_and_writes_no_link_or_credentials(self):
        row = self.app.data['a']
        provider, node = row['rw-source'], 'trojan://private-pass@private-host'
        identity = node_fingerprint(row)
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'history.json'
            store = QualityStore(path)
            sample = ProbeResult('success', 20, 'node', TARGET)
            store.record('google', provider, node, TARGET, sample, 'sig', identity)
            store.record('google', provider, node, OTHER, sample, 'sig', identity)
            store.save()
            text = path.read_text(encoding='utf8')
            self.assertNotIn('private-', text)
            self.assertNotIn('://', text)
            loaded = QualityStore(path).load()
            def read(url, fp=identity):
                return loaded.samples('google', provider, node, url, 'sig', fp)
            self.assertEqual(len(read(TARGET+'#fragment')), 1)
            self.assertFalse(read(OTHER))
            for key in ('id','rw-original','rw-source','rw-revision'):
                self.assertFalse(read(TARGET, node_fingerprint({**row, key:'replacement'})))

    def job(self, group='G', slot='google', names='abcd'):
        app = self.app
        probe = self.catalog
        probe.job = catalog.Job(app.generation, app.quality_signature, group, slot, frozenset(names), Event(),
                                probe.context_of(app), tuple((n, n) for n in names),
                                policy=catalog._policy(app.s, group))
        return probe.job

    def test_recheck_caption_is_display_only_and_expires_on_a_new_measurement(self):
        from inventory_grid import Entry
        app, probe = self.app, self.catalog
        job = self.job(names='ab')
        job.recheck = catalog.RecheckResult('recovered')
        probe.finish(job, 'finished', {'a': ProbeResult('success', 30, 'node', TARGET),
                                       'b': ProbeResult('timeout', None, 'node', TARGET)})
        self.assertEqual(probe.labels(app)['a'], (30,'G','rechecked'))
        self.assertEqual(probe.labels(app)['b'], (0,'G','timeout'))
        self.assertEqual(probe.reference_reader(app)('O','a'), 30)
        app.s = replace(app.s, group='O')
        self.assertEqual(probe.labels(app)['a'], (30,'G','rechecked'))
        item = Entry(('G','a'), 'a', '', '', 30, '', True, False, False, probe='shared-rechecked')
        self.assertEqual(item.meter, '≈ 复测 30 ms')
        self.assertEqual(replace(item, probe='manual-rechecked').meter, '复测 30 ms')
        app.s = replace(app.s, group='G')
        probe.finish(self.job(names='a'), 'finished', {'a': ProbeResult('success', 12, 'node', TARGET)})
        self.assertEqual(probe.labels(app)['a'], (12,'G','success'))
        self.assertFalse(app.values)
        app.schedule_quality_save.assert_not_called()

    def test_manual_breakdown_and_reference_scope(self):
        app, probe = self.app, self.catalog
        job = self.job()
        job.advisory = '仅测试指定网址。'
        probe.finish(job, 'finished', {
            'a': ProbeResult('success', 30, 'node', TARGET), 'b': ProbeResult('timeout', None, 'node', TARGET),
            'c': ProbeResult('failed', None, 'node', TARGET), 'd': ProbeResult('success', 5, 'node', OTHER)})
        self.assertEqual(probe.last_summary.counts, dict(success=1, timeout=1, failed=1, skipped=1))
        message = probe.pane.refresh.call_args.kwargs['message']
        for text in ('成功 1','超时 1','未连通 1','跳过 1','Trojan 1/1','VLESS 0/3','来源',job.advisory):
            self.assertIn(text, message)
        self.assertNotIn('private-', message)
        self.assertEqual(len(probe.last_summary.sources), 2)
        self.assertNotIn('d', probe.labels(app))
        app.s.group_policies['X'] = {'probe_url': OTHER}
        read = probe.reference_reader(app)
        self.assertEqual(read('O','a'), 30)
        for group in ('C', 'X', 'P', 'M'):
            self.assertIsNone(read(group, 'a'))
            app.s = replace(app.s, group=group)
            self.assertFalse(probe.labels(app))
        self.assertFalse(app.values)
        app.quality_store.record.assert_not_called()
        app.data['a']['rw-original'] = 'replacement'
        self.assertIsNone(probe.reference_reader(app)('O','a'))

    def test_manual_throttle_keeps_only_verified_results_and_stops_at_backoff(self):
        app, probe = self.app, self.catalog
        job = self.job()
        error = monitor.ProbeUnavailable('HTTP 429 ' + TARGET, 307)
        error.partial_results = {('google','a'):ProbeResult('success', 42, 'node', TARGET),
                                 ('google','b'):ProbeResult('timeout', None, 'node', TARGET)}
        error.blocked_nodes = ('c',)
        with patch('catalog_probe.probe_shard', side_effect=error):
            catalog.worker(app.events, job, app.s, app.data, app.cancel)
        probe.finish(*app.events.get_nowait()[1:])
        self.assertEqual(probe.last_summary.counts, dict(success=1, timeout=1, throttled=1, skipped=1))
        self.assertEqual(probe.labels(app)['a'], (42,'G','success'))
        self.assertEqual(probe.labels(app)['b'], (0,'G','timeout'))
        self.assertEqual(app.group_retry_until['G'], app._quality_blocked_until)
        self.assertIn('307 秒', app.status.set.call_args.args[0])
        self.assertNotIn('private-', app.status.set.call_args.args[0])
        self.assertEqual(app.events.get_nowait(), ('done', app.generation))

    def test_retained_reader_rechecks_lifetime_identity_membership_and_reset(self):
        app, probe = self.app, self.catalog
        app.data['O']['all'].remove('b')
        app.quality_signature = subscription_signature(app.data, app.s.route_bindings)
        sample = ProbeResult('success', 32, 'node', TARGET)
        probe.finish(self.job(), 'finished', {'a':sample, 'b':sample})
        read = probe.reference_reader(app)
        self.assertEqual(read('O','a'), 32)
        self.assertIsNone(read('O','b'))
        with patch.dict(app.data['a'], {'rw-source':'replacement'}):
            self.assertIsNone(read('O','a'))
        with patch('catalog_probe.time.monotonic', return_value=probe.expires):
            self.assertIsNone(read('O','a'))
        probe.reset()
        self.assertIsNone(read('O','a'))

    def test_authentication_failure_is_not_a_rate_limit_or_node_failure(self):
        app, probe = self.app, self.catalog
        job = self.job()
        error = monitor.ProbeUnavailable('控制器测速返回 HTTP 403 ' + TARGET, 60)
        with patch('catalog_probe.probe_shard', side_effect=error):
            catalog.worker(app.events, job, app.s, app.data, app.cancel)
        probe.finish(*app.events.get_nowait()[1:])
        message = probe.pane.refresh.call_args.kwargs['message']
        self.assertIn('拒绝访问', message)
        self.assertNotIn('限流', message)
        self.assertNotIn('private-', message)
        self.assertFalse(probe.samples)
        self.assertGreater(app.group_retry_until['G'], 0)

    def test_wrong_group_response_never_supplies_an_unmeasured_member(self):
        app = self.app
        app.data['G']['all'] = list('abc')
        app.data['O']['all'] = list('ad')
        api = Mock(s=app.s)
        api.group_delay.return_value = dict.fromkeys('abcd', 44)
        api.delay_result.return_value = ProbeResult('success', 8, 'node', OTHER)
        rows = quality.probe_shard(app.s, [('google','G'),('other','O')], app.data,
                                   lambda:True, lambda s:api)
        api.delay_result.assert_called_once_with('d', url=TARGET)
        self.assertEqual(rows['other','d'].status, 'skipped')
        self.assertEqual(rows['other','a'].delay, 44)

    def test_protected_current_cannot_supply_another_group_or_retry_another_target(self):
        app, probe = self.app, self.catalog
        for group, slot in [('P', 'claude'), ('M', 'muse')]:
            job = self.job(group, slot, 'a')
            sample = ProbeResult('success', 40, 'node', TARGET)
            probe.finish(job, 'finished', {'a':sample})
            self.assertIsNone(probe.reference_reader(app)('G','a'))
            self.assertFalse(probe.labels(app))
            with self.assertRaises(ValueError):
                quality.probe_shard(app.s, [(slot,group)], app.data, lambda:True, Mock())
            app.data[group]['now'] = 'b'
            self.assertFalse(probe.labels(app))
            self.assertFalse(probe.samples)

    def test_retry_success_on_different_query_does_not_override_timeouts(self):
        app = self.app
        job = self.job()
        job.source = Mock()
        first = {('google',n):ProbeResult('timeout', None, 'node', TARGET) for n in job.names}
        retry = {('google','a'):ProbeResult('success', 4, 'node', OTHER)}
        with (patch.object(windows_tun,'other_tun',return_value=False),
              patch('catalog_probe.probe_shard', side_effect=[first, retry])):
            catalog.worker(app.events, job, app.s, app.data, app.cancel)
        self.assertEqual(app.events.get_nowait()[2], 'retry')
        self.assertEqual(app.events.get_nowait()[3]['a'].status, 'timeout')
        self.assertIn('未连通', job.advisory)


class StartupHealth(unittest.TestCase):
    def setUp(self):
        wait = patch.dict(monitor._provider_wait, {}, clear=True)
        wait.start()
        self.addCleanup(wait.stop)
        core = self.core = Core.__new__(Core)
        core.nodes = tuple('abcd')
        core.owned = Mock(return_value=True)
        core.settings = settings()
        core.pools = NS(bank='nodes', layouts={'nodes':{}}, revision='one',
                        wire=lambda bank, name: (bank, name))
        core.api = Mock()
        core.api.proxies.return_value = snapshot()

    @staticmethod
    def reply(code, data=None):
        return NS(status_code=code, headers={'Retry-After':'303'}, json=lambda:data)

    def test_group_delay_keeps_diagnostics_separate_from_positive_map(self):
        core = self.core
        body = {PREFIX['nodes']+n:delay for n,delay in zip('abcX', (22,0,True,500))}
        core.api.request.return_value = self.reply(200, body)
        self.assertEqual(core.delay_map(TARGET), {'a':22})
        self.assertEqual(core.health_summary.counts, dict(success=1, failed=1, skipped=1, unreported=1))
        self.assertEqual(core.health_summary.protocols['Trojan'], {'success':1})
        self.assertEqual(len(core.health_summary.sources), 2)
        self.assertNotIn('private-', repr(core.health_summary))
        for code in (503,504):
            core.api.request.return_value = self.reply(code)
            self.assertFalse(core.delay_map(TARGET))
            self.assertEqual(core.health_summary.counts, {'unreported':4})
        for call in core.api.request.call_args_list:
            self.assertEqual(call.kwargs['params'], {'url':TARGET, 'timeout':6500})

    def test_single_and_mixed_banks_handle_429_without_partial_selection(self):
        for layout in ({}, {'a':('nodes', 'a')}):
            with self.subTest(layout=layout), patch.dict(monitor._provider_wait, {}, clear=True):
                core = self.core
                core.pools.layouts['nodes'] = layout
                core.api.request.return_value = self.reply(429)
                with self.assertRaises(Problem) as caught:
                    core.delay_map(TARGET)
                self.assertEqual(caught.exception.status, 429)
                self.assertEqual(caught.exception.retry_after, 303)
                self.assertIn('控制器限流', str(caught.exception))
                self.assertNotIn('private-', str(caught.exception))
                self.assertEqual(core.health_summary.counts['throttled'], 4)
                core.api.reset_mock()
                with self.assertRaises(Problem):
                    core.delay_map(TARGET)
                core.api.request.assert_not_called()
                core.api.proxies.assert_not_called()

    def test_provider_reports_incomplete_controller_read_without_returning_successes(self):
        core = self.core
        core.pools.layouts['nodes'] = {n:('nodes', n) for n in core.nodes}
        replies = {'a':self.reply(200, {'delay':9}), 'b':self.reply(504), 'c':self.reply(503),
                   'd':self.reply(200, {'delay':True})}
        core.api.request.side_effect = lambda method,path,**kw: replies[path.split('/')[-2]]
        with self.assertRaises(Problem) as caught:
            core.delay_map(TARGET)
        self.assertEqual(core.health_summary.counts, dict(success=1, timeout=1, failed=1, skipped=1))
        self.assertIn('Trojan 1/1', str(caught.exception))
        self.assertNotIn('private-', str(caught.exception))
        replies['d'] = self.reply(200, {'delay':0})
        self.assertEqual(core.delay_map(TARGET), {'a':9})
        self.assertEqual(core.health_summary.counts, dict(success=1, timeout=1, failed=2))

    def test_staged_names_do_not_inherit_active_protocol_and_changed_revision_is_discarded(self):
        core = self.core
        core.pools.layouts['reserve'] = {'a':('reserve', 'a'), 'b':('reserve-1', 'b')}
        core.api.request.return_value = self.reply(200, {'delay': 33})
        self.assertEqual(core.delay_map(TARGET, bank='reserve', names=['a','b']), {'a':33,'b':33})
        core.api.proxies.assert_not_called()
        self.assertNotIn('Trojan', core.health_summary.protocols)
        self.assertEqual(len(core.health_summary.sources), 2)
        def changed(*args, **kwargs):
            core.pools.revision = 'next'
            return self.reply(200, {PREFIX['nodes']+'a':11})
        core.api.request.side_effect = changed
        with self.assertRaisesRegex(Problem, '订阅已变化'):
            core.delay_map(TARGET)
        self.assertIsNone(core.health_summary)

    def startup(self):
        instance = backend.Backend.__new__(backend.Backend)
        instance.core, instance.root = None, Path('unused')
        instance._check_selection = Mock()
        instance.sources = NS(active=dict(id=5, blob='one', picks={}), items=[], mix=None,
                              read=Mock(return_value=(None, b'')), remember=Mock())
        core = self.core
        core.start, core.close = Mock(), Mock()
        core.picks = Mock(return_value=dict.fromkeys(backend.GROUPS, 'a'))
        core.api.proxies.return_value.update({
            g: {'type':'Selector','now':'a','all':list(core.nodes)} for g in backend.GROUPS})
        self.enterContext(patch.object(backend, 'Core', return_value=core))
        self.enterContext(patch.object(backend, 'verify_pins'))
        self.enterContext(patch.object(backend, 'target_areas', return_value={}))
        self.enterContext(patch.object(backend, 'compatible', return_value=True))
        return instance

    def test_group_control_timeout_not_counted_as_individual_timeouts(self):
        from requests import Timeout
        from standalone.startup_review import NoConnection
        instance, core = self.startup(), self.core
        core.api.request.side_effect = Timeout('secret')
        with patch.object(windows_tun,'other_tun',return_value=False), self.assertRaises(NoConnection) as caught:
            instance._connect(core.settings, dedicated=True)
        self.assertTrue(caught.exception.unreported)
        self.assertNotIn('secret',str(caught.exception))
        self.assertNotIn('所有节点都未通过',str(caught.exception))
        self.assertEqual(core.health_summary.counts, {'unreported':4})
        core.api.request.assert_called_once()
        instance.sources.remember.assert_not_called()
        core.close.assert_called_once()

    def test_all_failed_connect_preserves_counts_and_tun_advisory(self):
        instance, core = self.startup(), self.core
        core.api.request.return_value = self.reply(504)
        with patch.object(windows_tun, 'other_tun', return_value=True), self.assertRaises(Problem) as caught:
            instance._connect(core.settings, dedicated=True)
        self.assertNotIn('超时 4', str(caught.exception))
        for part in ('整组测速未返回', '整组未返回 4', '来源', 'Trojan', windows_tun.CONFLICT):
            self.assertIn(part, str(caught.exception))
        self.assertNotIn('private-', str(caught.exception))
        self.assertIsNone(instance.core)
        core.close.assert_called_once_with()

    def test_partially_failed_connect_keeps_only_positive_delays_and_displays_counts(self):
        instance, core = self.startup(), self.core
        core.api.request.return_value = self.reply(200, {PREFIX['nodes']+'a':24, PREFIX['nodes']+'b':0})
        with (patch.object(backend, 'connection_policy', return_value=monitor.group_policy(core.settings, 'G')),
              patch.dict('sys.modules', {'standalone.takeover': NS(Capture=Mock())})):
            instance._connect(core.settings, dedicated=True)
        self.assertEqual(core.health_delays, {'a':24})
        self.assertIn('成功 1', core.selection_note)
        self.assertIn('未连通 1', core.selection_note)
        self.assertIn('整组未返回 2', core.selection_note)
        self.assertNotIn('private-', core.selection_note)

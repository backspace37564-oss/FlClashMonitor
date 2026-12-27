"""Full-scan ratings and background fallback scheduling, entirely in memory."""
import unittest
from unittest.mock import Mock, patch

from monitor import ProbeUnavailable, Settings
from observations import full_series
from quality import (BACKGROUND_RECHECK, STALE_AFTER, ProbeResult, QualitySnapshotChanged,
                     QualityStore, background_deferred_nodes, node_fingerprint, probe_shard,
                     quality_score, subscription_signature)


URL = 'https://probe.invalid/check?q=1'
NOW = 100000
GROUPS = (('google', 'G'), ('codex', 'C'))


def rows(values):
    return [dict(time=i, status='success' if isinstance(v, int) else v,
                 delay=v if isinstance(v, int) else None) for i, v in enumerate(values)]


class RecentRating(unittest.TestCase):
    def test_high_history_does_not_endorse_two_recent_timeouts(self):
        samples = rows(['failed'] * 2 + [130] * 16 + ['timeout'] * 2)
        samples += [dict(status='success', delay=1, time=20, source='light'),
                    dict(status='skipped', time=21), dict(status='success', delay=2, time=500)]
        rating = quality_score(reversed(samples), 500, now=22)
        self.assertEqual((rating['score'], rating['count'], rating['failure_streak']), (86, 20, 2))
        self.assertTrue(rating['history_recommend'])
        self.assertFalse(rating['recommend'])
        self.assertEqual((rating['grade'], rating['recent_status']), ('—', 'timeout'))
        self.assertIn('连续 2 轮超时', rating['assessment']['text'])
        self.assertNotIn('较适合', rating['assessment']['text'])
        self.assertEqual(rating['assessment']['reachability'], .8)

    def test_first_recovery_needs_confirmation_and_second_clears_it(self):
        history = [80] * 12 + ['timeout', 'failed']
        failed = quality_score(rows(history), 500)
        self.assertEqual(failed['recent_text'], '连续 2 轮未连通')
        recovered = quality_score(rows(history + [81]), 500)
        self.assertEqual((recovered['recent_status'], recovered['failure_streak']), ('recovering', 0))
        self.assertFalse(recovered['recommend'])
        self.assertIn('刚恢复', recovered['assessment']['text'])
        confirmed = quality_score(rows(history + [81, 82]), 500)
        self.assertTrue(confirmed['recommend'])
        self.assertEqual((confirmed['recent_status'], confirmed['recent_text']), ('success', ''))

    def test_insufficient_stale_and_negative_history(self):
        early = quality_score(rows(['failed']), 500)
        self.assertIsNone(early['score'])
        self.assertEqual(early['recent_text'], '上轮未连通')
        self.assertEqual(early['assessment']['label'], '观察中')
        tentative = quality_score(rows([10, 10, 10, 'timeout']), 500)
        self.assertEqual((tentative['grade'], tentative['label']), ('—', '上轮超时'))
        stale = quality_score(rows(['failed']), 500, now=STALE_AFTER + 1)
        self.assertEqual((stale['recent_status'], stale['recent_text']), ('stale', ''))
        self.assertEqual(quality_score([], 500)['recent_status'], 'unknown')
        offline = quality_score(rows(['timeout'] * 5), 500)
        self.assertEqual((offline['score'], offline['grade'], offline['label']), (0, 'D', '不可用'))

    def test_history_explanation_uses_historical_gate(self):
        store = Mock()
        settings = Settings(group='G', route_bindings={'google': 'G'}, url=URL)
        data = {'G': {'type': 'Selector', 'all': ['a']}, 'a': {'type': 'Vless'}}
        for samples, rejected in (([80] * 9 + ['timeout'], False), ([80] * 3 + ['failed'] * 2, True)):
            store.samples.return_value = rows(samples)
            series = full_series(store, settings, data, 'sig', 'google', 'a', now=10)
            self.assertEqual('80%' in series.reason, rejected)
            self.assertEqual(series.grade, 'D' if rejected else '—')


class BackgroundRating(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(group='G', url=URL, route_bindings=dict(GROUPS))
        self.data = {n: {'type': 'Vless', 'id': n} for n in 'abcd'}
        self.data.update({g: {'type': 'Selector', 'now': 'a', 'all': list('abcd')} for _, g in GROUPS})
        self.store = QualityStore('unused')
        self.api = Mock(s=self.settings, independent_controller=False)
        self.api.proxies.return_value = self.data
        self.api.group_delay.return_value = {'a': 50, 'b': 30}
        self.api.delay_result.return_value = ProbeResult('failed', None, 'node', URL)

    def signature(self):
        return subscription_signature(self.data, self.settings.route_bindings)

    def record(self, name, values, route='google', *, interval=1800, end=NOW, source='full'):
        for row in rows(values):
            stamp = end - (len(values) - 1 - row['time']) * interval
            sample = ProbeResult(row['status'], row['delay'], 'node', URL)
            with patch('quality.time.time', return_value=stamp):
                self.store.record(route, '', name, URL, sample, self.signature(),
                                  node_fingerprint(self.data[name]), source=source)

    def plan(self, groups=GROUPS[:1], now=NOW):
        return background_deferred_nodes(self.store, self.settings, groups, self.data,
                                         self.signature(), now=now)

    def probe(self, groups=GROUPS[:1], **options):
        return probe_shard(self.settings, groups, self.data, lambda: True, lambda s: self.api,
                           expected_signature=self.signature(), **options)

    def test_elapsed_time_failure_only_expiry_and_success(self):
        self.record('c', ['failed', 'timeout'] * 3)
        self.assertFalse(self.plan())
        self.record('a', [40])
        self.record('b', ['failed'] * 6, interval=30)
        self.record('d', [40] + ['failed'] * 5)
        self.assertEqual(self.plan(), {'c'})
        self.assertFalse(self.plan(now=NOW + BACKGROUND_RECHECK))
        self.record('c', [10], source='light')
        self.assertEqual(self.plan(), {'c'})
        self.record('c', [20])
        self.assertFalse(self.plan())

    def test_each_shared_route_and_identity_must_match(self):
        for route, _ in GROUPS:
            self.record('a', [40], route)
        self.record('c', ['failed'] * 5)
        self.assertFalse(self.plan(GROUPS))
        self.record('c', ['timeout'] * 5, 'codex')
        self.assertEqual(self.plan(GROUPS), {'c'})
        with patch.dict(self.data['c'], id='another'):
            self.assertFalse(self.plan(GROUPS))
        with patch.dict(self.settings.group_policies, C={'probe_url': URL + '2'}):
            self.assertFalse(self.plan(GROUPS))
        with patch.dict(self.data['C'], now='c'):
            self.assertFalse(self.plan(GROUPS))
        self.settings.group_policies['C'] = {'pinned_node': 'c'}
        self.assertFalse(self.plan(GROUPS))

    def test_keep_a_same_region_alternative_and_check_failed_pool(self):
        names = ['日本 1', '日本 2', '日本 3', '美国 1']
        self.data.update({n: {'type': 'Vless'} for n in names})
        self.data['G'].update(now=names[0], all=names)
        self.settings.group_policies['G'] = {'regions': ['日本']}
        self.record(names[0], [50])
        self.record(names[1], ['failed'] * 5, end=NOW - 200)
        self.record(names[2], ['failed'] * 5)
        self.assertEqual(self.plan(), {names[2]})
        self.api.group_delay.return_value = {names[3]: 30}
        result = self.probe(deferred_nodes=self.plan())
        self.assertEqual(result.deferred_count, 0)
        self.assertEqual(len(result), 4)

    def test_group_probe_stays_shared_and_only_unanswered_fallbacks_are_saved(self):
        for route, _ in GROUPS:
            self.record('a', [50], route)
            for node in 'bcd':
                self.record(node, ['failed'] * 5, route)
        planned = self.plan(GROUPS)
        self.assertEqual(planned, set('bcd'))
        result = self.probe(GROUPS, deferred_nodes=planned)
        self.api.group_delay.assert_called_once()
        self.api.delay_result.assert_not_called()
        self.assertEqual(result.deferred_count, 2)
        self.assertEqual(set(result), {(r, n) for r, _ in GROUPS for n in 'ab'})
        self.assertEqual(result['google', 'b'].status, 'success')
        self.assertEqual(self.plan(GROUPS), planned)
        manual = self.probe(GROUPS)
        self.assertEqual((manual.deferred_count, len(manual)), (0, 8))
        self.assertEqual(self.api.delay_result.call_count, 2)

    def test_no_group_read_retries_all_on_outage_without_repeating_finished_nodes(self):
        self.data['G']['all'].append('DIRECT')
        self.data['DIRECT'] = {'type': 'Direct'}
        result = self.probe(deferred_nodes={'c', 'd'}, skip_nodes={'b'})
        self.api.group_delay.assert_not_called()
        self.assertEqual(result.deferred_count, 0)
        self.assertEqual(self.api.delay_result.call_args_list[0].args[0], 'a')
        self.assertCountEqual([n for _, n in result], 'acd')
        self.assertEqual(self.api.delay_result.call_count, 3)

    def test_independent_copies_save_one_request_only_if_all_peers_can_wait(self):
        self.api.independent_controller = True
        self.api.delay_result.return_value = ProbeResult('success', 40, 'node', URL)
        with patch('quality.probe_copies.runtime_keys', return_value={'c': 1, 'd': 1}):
            result = self.probe(deferred_nodes={'c', 'd'})
            self.assertEqual((len(result), result.deferred_count), (2, 1))
            self.assertEqual(self.api.delay_result.call_count, 2)
            self.api.delay_result.reset_mock()
            result = self.probe(deferred_nodes={'c'})
            self.assertEqual((len(result), result.deferred_count), (4, 0))
            self.assertEqual(self.api.delay_result.call_count, 3)
        self.api.group_delay.assert_not_called()

    def test_other_route_success_cannot_suppress_fallback_for_a_failed_route(self):
        self.data['G']['all'] = ['a', 'b']
        self.data['C'].update(now='c', all=['c', 'd'])
        self.api.group_delay.return_value = {'a': 40}
        result = self.probe(GROUPS, deferred_nodes={'b', 'd'})
        self.assertEqual(result.deferred_count, 1)
        self.assertEqual(set(result), {('google', 'a'), ('codex', 'c'), ('codex', 'd')})
        self.assertEqual([call.args[0] for call in self.api.delay_result.call_args_list], ['c', 'd'])

    def test_permissions_throttling_and_snapshot_changes(self):
        self.settings.group_policies['G'] = {'pinned_node': 'c'}
        self.api.group_delay.return_value = {'b': 80}
        result = self.probe(deferred_nodes=set('acd'))
        self.assertEqual({n for _, n in result}, set('abc'))
        explicit = self.probe(deferred_nodes={'d'}, only_nodes=['b', 'd'])
        self.assertIn(('google', 'd'), explicit)
        self.api.delay_result.side_effect = ProbeUnavailable('limited', 123)
        with self.assertRaises(ProbeUnavailable) as caught:
            self.probe(deferred_nodes={'d'})
        self.assertEqual(caught.exception.retry_after, 123)
        self.assertNotIn(('google', 'd'), caught.exception.partial_results)
        self.api.proxies.return_value = {**self.data, 'G': {**self.data['G'], 'now': 'd'}}
        with self.assertRaises(QualitySnapshotChanged):
            self.probe(deferred_nodes={'d'})

    def test_same_machine_backup_and_nested_current_are_not_delayed(self):
        tag = 'a' * 64
        self.settings.group_policies['G'] = {'ssh_pair': tag}
        for name, peer in (('a', 'b'), ('b', 'a')):
            self.data[name].update({'_rw_pair': (tag, peer), 'rw-revision': 'one'})
        self.api.delay_result.return_value = ProbeResult('success', 50, 'node', URL)
        self.assertEqual({n for _, n in self.probe(deferred_nodes={'b'})}, set('ab'))
        self.settings.group_policies.clear()
        self.data['child'] = {'type': 'Selector', 'all': ['b', 'c'], 'now': 'b'}
        self.data['G'].update(now='child', all=['child'])
        self.assertEqual(set(self.probe(deferred_nodes={'b'})), {('google', 'b')})

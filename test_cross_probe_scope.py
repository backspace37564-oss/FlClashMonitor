"""In-memory catalog and review contracts. No controller, files, GUI or timers."""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace as NS
import unittest

import catalog_probe as catalog
from inventory_grid import Entry
from monitor import Settings
import probe_recheck as review
from quality import ProbeResult, subscription_signature
from source_priority import LOCAL_ID


URL = 'https://check.invalid/ping?service=one'
OTHER = 'https://check.invalid/ping?service=two'


class Snapshot(dict):
    origin = ('root', 1, (1, 2, 3))


class CrossProbeScope(unittest.TestCase):
    def setUp(self):
        data = Snapshot({g: {'type': 'Selector', 'now': 'a', 'all': ['a', 'b']}
                         for g in ('G', 'O', 'C', 'P')})
        data.update({n: {'type': 'Vless', 'id': n, 'rw-source': 'pool',
                         'rw-original': n, 'rw-revision': 'r1', LOCAL_ID: 1} for n in 'ab'})
        settings = Settings(group='G', url=URL,
                            route_bindings={'google':'G', 'other':'O', 'codex':'C', 'claude':'P'},
                            group_policies={'C': {'probe_url': OTHER}, 'P': {'probe_url': URL}})
        self.app = NS(s=settings, data=data, values={}, route_results={}, generation=1,
                      quality_signature=subscription_signature(data, settings.route_bindings),
                      active_page=1, closing=False, connection_stale=False, independent=False,
                      group_retry_until={},
                      _subscription_identity=1, _probe_epoch=1, rescue=NS(network_epoch=1))
        self.messages = []
        pane = NS(app=self.app, index=1, job=None, queue=lambda: self.messages.append('refresh'),
                  measure_btn=NS(set_text=lambda text: None), measure_caption=lambda: '',
                  refresh=lambda message: self.messages.append(message))
        self.probe = catalog.CatalogProbe(pane)

    def begin(self, group='G'):
        app = self.app
        self.probe.job = catalog.Job(
            app.generation, app.quality_signature, group, 'google' if group == 'G' else 'other',
            frozenset('a'), Event(), self.probe.context_of(app), policy=catalog._policy(app.s, group),
            node_keys={'a': review.probe_identity(app.data['a'])})
        return self.probe.job

    def measure(self, group='G', status='success'):
        sample = ProbeResult(status, 40 if status == 'success' else None, 'node', URL)
        self.probe.finish(self.begin(group), 'finished', {'a': sample})
        return self.probe.reference_reader(self.app)

    def test_share_only_matching_policy_and_never_promote_to_own(self):
        app = self.app
        read = self.measure()
        until = self.probe.expires
        self.assertEqual(read('O', 'a'), 40)
        self.assertIsNone(read('C', 'a'))
        self.assertIsNone(read('P', 'a'))
        app.s = replace(app.s, group='O')
        self.assertEqual(self.probe.labels(app), {'a': (40, 'G', 'success')})
        self.assertEqual(self.probe.expires, until)
        self.assertEqual((app.values, app.route_results), ({}, {}))
        self.assertTrue(self.probe.expire(until))
        self.assertFalse(self.probe.labels(app))
        self.assertIsNone(read('O', 'a'))

    def test_retained_reader_rechecks_both_policies_in_place(self):
        for group in ('G', 'O'):
            for policy in ({'probe_url': OTHER}, {'threshold': 9100}):
                with self.subTest(group=group, field=next(iter(policy))):
                    read = self.measure()
                    self.assertEqual(read('O', 'a'), 40)
                    self.app.s.group_policies[group] = policy
                    try:
                        self.assertIsNone(read('O', 'a'))
                    finally:
                        self.app.s.group_policies.pop(group)

    def test_retained_reader_rechecks_membership_on_both_sides(self):
        for group in ('G', 'O'):
            with self.subTest(group=group):
                read = self.measure()
                self.assertEqual(read('O', 'a'), 40)
                self.app.data[group]['all'][0] = 'b'
                try:
                    self.assertIsNone(read('O', 'a'))
                finally:
                    self.app.data[group]['all'][0] = 'a'

    def test_deleted_group_or_new_protected_binding_cannot_receive_hint(self):
        read = self.measure()
        self.assertEqual(read('O', 'a'), 40)
        self.app.s.route_bindings['muse'] = 'O'
        self.assertIsNone(read('O', 'a'))
        self.app.s.route_bindings.pop('muse')
        read = self.measure()
        del self.app.data['O']
        self.assertIsNone(read('O', 'a'))
        self.assertIsNone(self.probe.reference_reader(self.app)('O', 'a'))
        del self.app.data['G']
        self.assertFalse(self.probe.labels(self.app))

    def test_physical_source_switch_with_identical_public_fields(self):
        read = self.measure()
        self.app.data['a'][LOCAL_ID] = 2
        self.assertEqual(subscription_signature(self.app.data, self.app.s.route_bindings),
                         self.app.quality_signature)
        self.assertIsNone(read('O', 'a'))
        self.assertFalse(self.probe.labels(self.app))
        self.assertFalse(self.probe.samples)

    def test_quiet_snapshot_replacement_refreshes_only_invalid_evidence(self):
        app = self.app
        self.measure()
        now = self.probe.expires - 10
        app.data = Snapshot(app.data)
        self.assertFalse(self.probe.expire(now))
        app.data = Snapshot(app.data, a={**app.data['a'], LOCAL_ID: 2})
        self.assertTrue(self.probe.expire(now + 1))
        self.assertFalse(self.probe.samples)
        self.assertEqual(self.messages.count('refresh'), 1)

    def test_replacement_after_last_controller_read_rejects_delivery(self):
        job = self.begin()
        self.app.data['a'][LOCAL_ID] = 2
        self.probe.finish(job, 'finished', {'a': ProbeResult('success', 41, 'node', URL)})
        self.assertFalse(self.probe.samples)
        self.assertIn('丢弃', self.messages[-1])

    def test_verified_partial_timeout_withdraws_green_hint_at_next_tick(self):
        self.measure()
        job = self.begin()
        job.partial = {'a': ProbeResult('timeout', None, 'node', URL)}
        self.probe.finish(job, 'throttled', 12)
        self.assertTrue(self.probe.expire(self.probe.expires - 1))
        self.assertIsNone(self.probe.reference_reader(self.app)('O', 'a'))
        self.assertEqual(self.probe.labels(self.app)['a'], (0, 'G', 'timeout'))

    def test_outdated_final_snapshot_drops_previous_success(self):
        read = self.measure()
        self.probe.finish(self.begin(), 'outdated', {})
        self.assertIsNone(read('O', 'a'))
        self.assertFalse(self.probe.labels(self.app))

    def test_same_layout_profile_revision_rejects_late_completion(self):
        job = self.begin()
        self.app.data.origin = ('root', 1, (1, 2, 4))
        self.probe.finish(job, 'finished', {'a': ProbeResult('success', 41, 'node', URL)})
        self.assertFalse(self.probe.samples)
        self.assertIn('丢弃', self.messages[-1])

    def test_network_epoch_retires_evidence_before_session_reset(self):
        read = self.measure()
        self.app.rescue.network_epoch += 1
        self.assertIsNone(read('G', 'a'))
        self.assertTrue(self.probe.expire(self.probe.expires - 10))
        self.assertIsNone(self.probe.last_summary)
        self.assertFalse(self.probe.samples)

    def test_offline_tick_prevents_revival_after_reconnect(self):
        read = self.measure()
        now = self.probe.expires - 10
        self.app.connection_stale = True
        self.assertTrue(self.probe.expire(now))
        self.app.connection_stale = False
        self.assertFalse(self.probe.expire(now + 1))
        self.assertIsNone(read('G', 'a'))
        self.assertIsNone(self.probe.reference_reader(self.app))
        self.assertEqual(self.messages.count('refresh'), 1)

    def test_independent_port_loss_revokes_cached_and_inflight_samples(self):
        app = self.app
        app.independent = True
        app.backend = NS(core=NS(pools=NS(revision='r1')), engine_root='local')
        read = self.measure()
        job = self.begin()
        now = self.probe.expires - 10
        app._port_misses = 1
        self.assertIsNone(read('O', 'a'))
        self.probe.expire(now)
        app._port_misses = 0
        self.probe.finish(job, 'finished', {'a': ProbeResult('success', 41, 'node', URL)})
        self.assertFalse(self.probe.samples)

    def test_newer_poll_timeout_wins_even_for_retained_reader(self):
        read = self.measure()
        self.assertEqual(read('O', 'a'), 40)
        self.app.route_results['G'] = NS(values=NS(deadlines={'a': self.probe.expires + 1}))
        self.assertIsNone(read('O', 'a'))
        self.assertFalse(self.probe.labels(self.app))

    def test_receiver_timeout_blocks_borrowing(self):
        read = self.measure()
        self.app.route_results['O'] = NS(values={'a': None})
        self.assertIsNone(read('O', 'a'))

    def test_later_same_target_failure_supersedes_third_group_hint(self):
        self.app.s.group_policies['C'] = {'probe_url': URL + '#ignored'}
        read = self.measure()
        self.assertEqual(read('C', 'a'), 40)
        latest = self.measure('O', 'timeout')
        self.assertIsNone(latest('C', 'a'))
        self.assertIsNone(read('C', 'a'))
        self.assertEqual(latest('G', 'a'), 40)
        self.app.s = replace(self.app.s, group='O')
        self.assertEqual(self.probe.labels(self.app), {'a': (0, 'O', 'timeout')})

    def test_recheck_samples_physical_subscriptions_with_equal_captions(self):
        data = self.app.data
        data['c'] = {**data['a'], 'id': 'c', LOCAL_ID: 2}
        data['G']['all'].append('c')
        self.assertEqual(review.representative_nodes(data, 'G'), ['a', 'c', 'b'])

    def test_recheck_rejects_substituted_physical_source(self):
        def shard(config, groups, data, active, factory, **options):
            data['a'][LOCAL_ID] = 2
            return {('google', 'a'): ProbeResult('success', 18, 'node', URL)}

        result, rows = review._review(self.app.s, self.app.data, 'G', ['a'], None, None, shard)
        self.assertEqual((result.status, result.current_status, rows), ('outdated', '', {}))

    def test_comparison_success_never_repairs_original_target(self):
        def shard(config, groups, data, active, factory, **options):
            target = review.group_policy(config, 'G')['probe_url']
            sample = (ProbeResult('timeout', None, 'node', target) if target == URL else
                      ProbeResult('success', 30, 'node', target))
            return {('google', 'a'): sample}

        result, rows = review._review(self.app.s, self.app.data, 'G', ['a'], None, None, shard)
        self.assertEqual((result.status, result.current_status, rows), ('cross_only', 'timeout', {}))
        self.assertNotIn(URL, result.text())

    def test_inventory_distinguishes_reference_and_stale_from_live_success(self):
        item = Entry((1, 'a'), 'a', '', '', 40, '当前节点', True, False, True)
        self.assertEqual(item.meter_ink, 'success')
        for kind in ('shared-success', 'shared-rechecked'):
            shared = replace(item, probe=kind)
            self.assertTrue(shared.display_meter.startswith('≈ '))
            self.assertEqual(shared.meter_ink, 'muted')
        for stale in (replace(item, state='上次读取'), replace(item, plan=())):
            self.assertNotIn('40', stale.display_meter)
            self.assertEqual(stale.meter_ink, 'muted')

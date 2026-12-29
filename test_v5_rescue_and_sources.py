"""Phase 2B. Temporary encrypted catalogs, actual selectors and isolated controller transport."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import os
import time
import unittest
from unittest.mock import patch

import app_routes
import main
import network_rescue as rescue
import probe_recheck as probes
import test_app_routes as routes_lab
import test_network_rescue as rescue_lab
import test_probe_recheck as probe_lab
import update_guard as upgrades
from monitor import Settings
from standalone import backend, policy_scope as policy, sources, resident
from standalone.test_resident import Catalog
from standalone import test_hot_primary as hot


class SourcesAndPolicy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Catalog()
        self.app = backend.Backend.__new__(backend.Backend)
        self.app.sources, self.app.core, self.app.root = self.store, None, self.root
        self.group = policy.GROUPS[0]
        self.settings = Settings(group_policies={self.group: {'monitor_enabled': False}})

    def test_incremental_lost_paused_pick_rejected_explicit_switch_allowed(self):
        self.store.remember({self.group: 'Tokyo-A'})
        previous = self.store.revision
        with self.assertRaisesRegex(sources.Problem, '暂停'):
            self.app.mix_sources([2], {}, self.settings)
        self.assertEqual(self.store.revision, previous)
        self.app.use(self.store.row(2), self.settings)
        self.assertEqual(self.store.selected, (2,))
        for op in ('INITIAL', 'PRIMARY', 'RESTORE', 'MANUAL'):
            self.assertFalse(policy.retain_only(self.settings, self.group, policy.SelectionOperation[op]))
        self.assertTrue(policy.retain_only(self.settings, self.group, policy.SelectionOperation.INCREMENTAL))

    def test_paused_hot_add_missing_positive_delay_keeps_original(self):
        fixture = hot.HotPrimary()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.settings = replace(self.settings, url=hot.CHECK)
        fixture.attach(resident=False)
        fixture.delays.pop('Tokyo-B')
        with self.assertRaises(sources.Problem):
            fixture.app.set_resident(fixture.store.row(2), True, fixture.settings)
        self.assertFalse(fixture.writes)
        self.assertEqual(fixture.store.data, fixture.before)

    def test_plain_mix_freezes_every_group_and_solo_c_cannot_override(self):
        self.app.mix_sources([1, 2], {}, Settings())
        picks = {g: ('Tokyo-B 〔2〕' if i % 2 else 'Tokyo-A') for i, g in enumerate(policy.GROUPS)}
        self.store.remember(picks)
        self.app.use(self.store.row(3), Settings(), keep_residents=False)
        before = self.store.data['previous_mix']['picks']
        self.assertEqual({pair[0] for pair in before.values()}, {1, 2})
        self.store.remember(dict.fromkeys(policy.GROUPS, 'Tokyo-B'))
        self.store.data = self.store.parse(self.store.data)
        self.app.restore_previous(Settings(), expected=resident.plan_key(self.store))
        self.assertEqual(self.store.picks, picks)

    def catalog(self, folder):
        store = sources.Sources(folder)
        for label in 'ABC':
            store.save(label, '', ('payload-' + label).encode(), '', lambda _: ['US-test'], activate=False)
        return store

    def test_delete_skips_bad_count_duplicate_wrong_pick_and_missing_legacy_payload(self):
        for i, change in enumerate((dict(count=2), dict(count=2, names=['US-test']*2),
                                    dict(picks={self.group: 'gone'}), dict(names=[]),
                                    dict(names=['same-count-wrong-name']))):
            with self.subTest(change=change):
                store = self.catalog(self.root / str(i))
                first, bad, good = store.items
                store.commit([first, dict(bad, **change), good], first['id'])
                store.delete(first, inspect=lambda _: self.fail('complete index must not launch a kernel'))
                self.assertEqual(store.active['id'], good['id'])
                self.assertEqual(sources.Sources(self.root / str(i)).active['id'], good['id'])

    def test_legacy_candidate_is_inspected_and_persisted_without_switching_on_error(self):
        store = self.catalog(self.root)
        first, second, third = store.items
        legacy = {k: v for k, v in second.items() if k not in ('names', 'blob_sha256')}
        store.commit([first, legacy, third], first['id'])
        seen = []
        store.delete(first, inspect=lambda raw: seen.append(raw) or ['US-test'])
        self.assertEqual(seen, [b'payload-B'])
        self.assertEqual(store.active['id'], second['id'])
        self.assertEqual(store.active['blob_sha256'], second['blob_sha256'])

    def test_no_safe_fallback_leaves_catalog_manageable(self):
        store = self.catalog(self.root)
        first, second, third = store.items
        store.commit([first, dict(second, count=0), dict(third, count=7)], first['id'])
        store.delete(first)
        self.assertIsNone(sources.Sources(self.root).active)
        self.assertEqual(len(store.items), 2)

    def test_index_already_installed_before_cleanup_error_is_not_rolled_back(self):
        store = self.catalog(self.root)
        first = store.active
        atomic = sources.atomic
        def late(path, raw):
            atomic(path, raw)
            if path == store.index:
                raise OSError('late')
        with patch.object(sources, 'atomic', side_effect=late):
            store.delete(first)
        self.assertNotEqual(store.active, first)
        self.assertEqual(sources.Sources(self.root).active, store.active)
        self.assertFalse(store.sync_status['pending'])

    def test_mirror_outage_is_a_post_commit_task_and_retry_collects_retired_blob(self):
        store = self.catalog(self.root)
        previous = store.backup.read_bytes()
        first = store.active
        atomic = sources.atomic
        def fail_backup(path, raw):
            if path == store.backup:
                raise OSError('offline')
            atomic(path, raw)
        with patch.object(sources, 'atomic', side_effect=fail_backup):
            store.delete(first)
            self.assertNotEqual(store.active['id'], first['id'])
            self.assertEqual(store.backup.read_bytes(), previous)
            self.assertTrue(store.file(first).exists())
            self.assertTrue(store.retry_recovery_sync(collect_unreferenced=True)['pending'])
            self.assertTrue(store.file(first).exists())
            self.assertEqual(sources.Sources(self.root).active, store.active)
        self.assertFalse(store.retry_recovery_sync()['pending'])
        self.assertEqual(store.index.read_bytes(), store.backup.read_bytes())
        self.assertFalse(store.file(first).exists())


class Reconciliation(unittest.TestCase):
    def test_post_commit_external_change_neither_undoes_nor_refreshes_new_profile(self):
        lab = routes_lab.LiveRouteTest()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        lab.install()
        target = lab.saved.change('Browser.exe', 'google')
        commit = app_routes.FileBatch.commit
        def change(batch, *args):
            commit(batch, *args)
            lab.configure(2)
        with (patch.object(app_routes.FileBatch, 'commit', change),
              patch.object(app_routes.FileBatch, 'undo') as undo,
              self.assertRaises(app_routes.AppliedPendingReview) as result):
            lab.apply(target)
        self.assertTrue(result.exception.committed)
        self.assertEqual(lab.stored.read_bytes(), target.pack())
        self.assertEqual(app_routes.read_state(lab.root).profile[0], 2)
        undo.assert_not_called()

    def test_only_predeclared_backend_normalization_is_expected(self):
        state = app_routes.AppState((1,), (4,), 'controller', 'script', 'strict', None, ())
        local = NS(expected_app_state=lambda expected: replace(expected, stamp=(5,), process_mode='always'))
        with patch.object(app_routes.fl, 'local_backend', local):
            self.assertEqual(app_routes.expected_after_commit(state, None).stamp, (5,))
            local.expected_app_state = lambda expected: replace(expected, controller='another')
            with self.assertRaises(app_routes.AppRuleError):
                app_routes.expected_after_commit(state, None)


class RescueScope(unittest.TestCase):
    def setUp(self):
        lab = rescue_lab.PanelTests()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        self.p, self.app = lab.p, lab.a
        self.p.slot = 'google'
        self.p.present(rescue.Advice('复查结论', '详情 https://private.invalid/token', '复查本组',
                                    'google', 'current'))

    def test_age_only_revokes_authorization_and_preserves_manual_result(self):
        panel = self.p
        original = panel.projection()
        self.assertEqual(panel.projection(panel.shown_at + 179).status, 'current')
        for seconds in (180, 181, 1200):
            view = panel.projection(panel.shown_at + seconds)
            self.assertEqual((view.status, view.reason), ('expired', 'expired_180s'))
            self.assertFalse(view.can_apply or view.can_retry)
            self.assertTrue(view.can_recheck)
            self.assertEqual(view.observed_at, original.observed_at)
            self.assertIn('详情', view.detail)
            self.assertNotIn('private.invalid', repr(view))
        panel.shown_at -= 180
        panel.tick(time.monotonic())
        self.assertFalse(panel.repeat_check(original.task_id))
        self.assertEqual(panel.slot, 'google')
        self.assertEqual(panel.projection().task_id, original.task_id)
        self.app.data['G']['now'] = 'new'
        self.assertEqual(panel.projection().status, 'old_environment')
        self.assertEqual(panel.projection().reason, 'dependency_changed')

    def test_broad_signals_do_not_cancel_target_but_versions_and_controller_do(self):
        panel, app = self.p, self.app
        app.evidence_revision += 1
        app.generation += 1
        app.quality_signature = 'unrelated'
        app.runtime_revision += 1
        app.s = replace(app.s, group='C', paused=True)
        app.data['C']['now'] = 'new'
        self.assertEqual(panel.projection().status, 'current')
        for name, value, reason in (('_network_epoch', 3, 'network_changed'),
                                    ('_config_revision', 'new', 'configuration_changed'),
                                    ('provider_revision', 'new', 'provider_changed'),
                                    ('_controller_epoch', 3, 'controller_changed'),
                                    ('group_versions', {'G': 5}, 'dependency_changed')):
            with patch.object(app, name, value, create=True):
                self.assertEqual(panel.projection().reason, reason)

    def test_superseded_click_cannot_apply_identical_new_advice(self):
        old = self.p.projection()
        self.p.present(self.p.advice)
        self.assertNotEqual(self.p.projection().task_id, old.task_id)
        self.p.apply(old.task_id)
        self.app.launch_multi.assert_not_called()

    def test_queued_probe_rechecks_the_actual_target_before_transport(self):
        lab = probe_lab.RecheckTests()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        def valid():
            return True
        valid.target_cooling = lambda url: True
        result = probes.recheck_failures(lab.s, lab.data, valid=valid)
        self.assertEqual(result.status, 'cooldown')
        self.assertFalse(lab.calls)

    def test_slot_rebinding_and_superseded_task_never_follow_new_focus(self):
        old = self.p.projection()
        self.app.s = replace(self.app.s, route_bindings={'google': 'C'})
        with patch.object(self.p, 'request') as request:
            self.assertFalse(self.p.repeat_check(old.task_id))
            self.assertIn('原组已变化', self.p.advice.title)
            self.p.apply()
            request.assert_not_called()
        for i in range(20):
            self.p.present(rescue.Advice(str(i), '只读历史'))
        self.assertEqual(len(self.p.history_views()), rescue.HISTORY_LIMIT)
        self.assertTrue(all(not x.can_retry and not x.can_apply for x in self.p.history_views()))
        self.assertFalse(self.p.repeat_check(old.task_id))

    def test_worker_scoped_signature_ignores_other_group_and_fences_physical_source(self):
        lab = probe_lab.RecheckTests()
        self.addCleanup(lab.doCleanups)
        lab.setUp()
        lab.response = lambda *args: (200, 19)
        other = {**lab.data, 'C': dict(now='DIRECT', all=['DIRECT'])}
        lab.snapshots.side_effect = [other, other]
        self.assertEqual(probes.recheck_failures(lab.s, lab.data).status, 'recovered')
        changed = {**lab.data, 'b': {**lab.data['b'], 'rw-source-id': 122}}
        lab.snapshots.side_effect = [lab.data, changed]
        self.assertEqual(probes.recheck_failures(lab.s, lab.data).status, 'outdated')

    def test_shared_subgroup_generation_and_active_parent_are_dependencies(self):
        app = self.app
        app.data = {'G': {'type': 'Selector', 'now': 'shared', 'all': ['shared']},
                    'C': {'type': 'Selector', 'now': 'shared', 'all': ['shared']},
                    'shared': {'type': 'Selector', 'now': 'node', 'all': ['node'], 'generation': 2},
                    'node': {'type': 'Trojan', 'id': 'leaf'}}
        self.p.present(rescue.Advice('子组结果', '只读'))
        self.assertEqual(self.p.projection().status, 'current')
        app.data['shared']['generation'] = 3
        self.assertEqual(self.p.projection().reason, 'dependency_changed')
        app.data['shared']['generation'] = 2
        app.data['C']['now'] = 'other'
        self.assertEqual(self.p.projection().reason, 'dependency_changed')

    def test_paused_manual_review_allowed_but_target_specific_backoff_blocks(self):
        self.app.s = replace(self.app.s, paused=True, route_cooldowns={'claude': time.time()+600},
                             route_bindings={'google': 'G', 'claude': 'Claude'},
                             group_policies={'G': {'monitor_enabled': False, 'probe_url': 'https://allowed.invalid'}})
        with patch.object(self.p, 'start') as start:
            self.p.request('google')
            start.assert_called_once()
            self.app.s.group_policies['G']['probe_url'] = 'https://api.anthropic.com/'
            self.p.request('google')
            start.assert_called_once()
            self.assertEqual(self.p.advice.action, 'log')


class UpgradeBatch(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.folder/'notice.json'
        self.target = self.folder/'app.exe'
        self.a, self.b = 'a'*32, 'b'*32

    def write(self, state, generation, **kwargs):
        return upgrades.write_upgrade_status(self.path, state, generation, self.target, **kwargs)

    def test_ui_consumption_cannot_remove_rollback_evidence_or_confirm_newer_generation(self):
        self.write('waiting', self.a)
        self.write('unconfirmed', self.a, detail='installer')
        with patch.dict(os.environ, FLCLASHMONITOR_UPGRADE=''):
            main.App._consume_upgrade_warning(NS(_upgrade_status_path=self.path))
        self.assertFalse(self.path.exists())
        self.assertEqual(upgrades.upgrade_status_message(upgrades.read_upgrade_status(self.path), ''), '')
        self.assertEqual(upgrades.read_upgrade_batch(self.path)['state'], 'unconfirmed')
        self.write('waiting', self.b)
        with self.assertRaises(upgrades.UpgradeConflict):
            self.write('confirmed', self.a, detail='installer')
        with self.assertRaises(upgrades.UpgradeConflict):
            self.write('unconfirmed', self.b, expected_state='replaced')
        self.assertEqual(upgrades.read_upgrade_batch(self.path)['generation'], self.b)

    def test_late_ui_notification_does_not_acknowledge_new_generation(self):
        self.write('waiting', self.a)
        notice = upgrades.read_upgrade_status(self.path)
        self.write('waiting', self.b)
        self.assertEqual(upgrades.upgrade_status_message(notice, ''), '')
        fresh = upgrades.read_upgrade_status(self.path)
        self.assertIn('等待', upgrades.upgrade_status_message(fresh, ''))
        self.assertEqual(upgrades.upgrade_status_message(fresh, ''), '')
        self.assertEqual(upgrades.read_upgrade_batch(self.path)['generation'], self.b)

    def test_expiry_is_bounded_and_late_confirmation_rejected(self):
        old = self.write('waiting', self.a)
        with patch.object(upgrades.time, 'time', return_value=old['updated'] + upgrades.UPGRADE_TIMEOUT):
            self.assertEqual(upgrades.read_upgrade_status(self.path)['state'], 'quarantined')
        with self.assertRaises(upgrades.UpgradeConflict):
            self.write('confirmed', self.a)
        self.write('waiting', self.b)
        upgrades.quarantine_upgrade_batch(self.path, self.b, 'waiting')
        self.assertEqual(len(list(self.folder.glob('*.isolated'))), 1)
        self.assertFalse(self.target.exists())
        # Retired generation A cannot resurrect even after B overwrites .isolated.
        with self.assertRaises(upgrades.UpgradeConflict):
            self.write('waiting', self.a)
        script = upgrades.upgrade_script_text()
        for key in ('waiting', 'replacing', 'replaced', 'unconfirmed', 'rolling-back', 'rolled-back'):
            self.assertIn(f"'{key}' =", script)

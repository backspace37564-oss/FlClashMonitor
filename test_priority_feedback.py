"""Preference hints from in-memory snapshots only. No controller, files or widgets."""
from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from classic_multisub import FileLoad, HydrationStatus
from monitor import GroupCheckResult, Settings, SwitchInfo
from priority_feedback import status
from resident_priority import ClassicScope, endpoint
from source_priority import FIELD, FOLDS, LOCAL_ID, LOCAL_OWNER, provider_key


G = 'G'
A, B, C = '日本 a', '日本 b', '美国 c'
PRIMARY = 'https://private.invalid/path?token=private'
BACKUP = 'backup'


class Snapshot(dict):
    pass


def selector(*names):
    return dict(type='Selector', now=names[0], all=list(names))


def fixture(local=False):
    order = [11, 22] if local else [provider_key(41, p) for p in (PRIMARY, BACKUP)]
    policy = {FIELD: order, 'regions': ['日本'], 'auto_switch_enabled': True}
    settings = Settings(group=G, secret='fixture', route_bindings={'google': G, 'codex': 'D'},
                        group_policies={G: policy})
    data = Snapshot({G: selector(B, A, C), 'D': selector(A, B, C)})
    app = NS(s=settings, data=data, independent=local, route_results={}, runtime={'mode': 'rule'},
             route_evidence={'google': NS(level='ok')})
    ids = {A: 11, B: 22, C: 11}
    for name, key in ids.items():
        data[name] = {'type': 'Vless', 'provider-name': PRIMARY if key == 11 else BACKUP}
        if local:
            data[name].update({LOCAL_ID: key, LOCAL_OWNER: key, 'rw-revision': 'bank1'})
    if local:
        core = NS(settings=settings, pools=NS(revision='bank1'), source_ids=ids, source_owners=ids.copy(),
                  source_groups=NS(owners={}), last_picks=('bank1', {G: B, 'D': A}), live=NS(failed=False))
        app.backend = NS(core=core, sources=NS(selected=(11, 22), recovery_required=False, picks={G: B}))
    else:
        data.origin = ('fixture', 41)
        app._subscription_identity = 41
        data.priority_scope = app._priority_scope = ClassicScope(41, endpoint(settings))
    return app


class PriorityFeedback(unittest.TestCase):
    def setUp(self):
        for target in ('source_priority.classic_scope', 'source_priority.source_options',
                       'source_priority.local_owners', 'source_priority.read_scope'):
            self.enterContext(patch(target, side_effect=AssertionError('must use published evidence')))

    def test_both_modes_keep_preference_region_and_existing_selection(self):
        for local in (False, True):
            with self.subTest(local=local):
                app = fixture(local)
                before = deepcopy(vars(app))
                result = status(app, G)
                self.assertEqual(result.title, '正在用备用')
                self.assertFalse(result.using_preferred)
                self.assertEqual(result.preferred_candidates, (A,))
                self.assertNotIn('恢复', result.title + result.detail)
                self.assertNotIn('private', repr(result))
                self.assertNotIn(A, repr(result))
                self.assertEqual(vars(app), before)
                with self.assertRaises(FrozenInstanceError):
                    result.title = 'changed'
                app.data[G]['now'] = A
                if local:
                    app.backend.core.last_picks[1][G] = A
                self.assertEqual(status(app, G).title, '首选来源 · 监控中')
                self.assertTrue(status(app, G).using_preferred)

    def test_only_confirmed_restore_describes_restoration(self):
        app = fixture()
        change = SwitchInfo(A, B, None, 71, '启动时恢复上次选点 · 日本')
        result = GroupCheckResult(G, B, {B: 71}, change, '')
        app.route_results[G] = result
        self.assertEqual(status(app, G).title, '正在用备用 · 上次出口已恢复')
        for row in (result._replace(current=A), result._replace(error='error'),
                    result._replace(switch=change._replace(reason='启动时回到所选地区 · 日本'))):
            app.route_results[G] = row
            self.assertNotIn('恢复', status(app, G).title)
        app.route_results[G] = result
        app.data.manual = True
        self.assertNotIn('恢复', status(app, G).title)
        app.data.manual = False
        app.route_results[G] = result._replace(pending=object())
        self.assertIsNone(status(app, G))

    def test_unbound_multi_bound_unverified_inactive_and_stale_are_silent(self):
        self.assertIsNone(status(NS(), G))
        for change in (dict(connection_stale=True), dict(_watch_degraded=True), dict(config_read_failed=True),
                       dict(runtime={'mode': 'global'}), dict(route_conflicts={'google': True}),
                       dict(override_cancel=object()), dict(local_task='change')):
            app = fixture()
            vars(app).update(change)
            self.assertIsNone(status(app, G), change)
        app = fixture()
        self.assertIsNone(status(app, 'D'))
        self.assertIsNone(status(app, 'missing'))
        app.data.unverified = {G}
        self.assertIsNone(status(app, G))
        app.data.unverified.clear()
        app.s.route_bindings['codex'] = G
        self.assertIsNone(status(app, G))
        app.s.route_bindings.clear()
        self.assertIsNone(status(app, G))

    def test_mode_mismatch_bad_order_and_pair_are_not_source_preferences(self):
        for local in (True, False):
            app = fixture(local)
            raw = app.s.group_policies[G]
            with patch.dict(raw, ssh_pair='a' * 64):
                self.assertIsNone(status(app, G))
            for order in ([], ['not-an-id'], [11, 11], [True], [11] if not local else [provider_key(1, 'a')]):
                raw[FIELD] = order
                self.assertIsNone(status(app, G))

    def test_selected_region_empty_outside_and_fresh_measured_region(self):
        app = fixture()
        raw = app.s.group_policies[G]
        raw['regions'] = []
        self.assertFalse(status(app, G).preferred_candidates)
        self.assertIn('尚未选择', status(app, G).detail)
        raw['regions'] = ['英国']
        self.assertIn('没有候选', status(app, G).detail)
        app.data[C]['_exit'] = ('英国', 101)
        with patch('time.time', return_value=100):
            self.assertEqual(status(app, G).preferred_candidates, (C,))
        with patch('time.time', return_value=102):
            self.assertFalse(status(app, G).preferred_candidates)

    def test_unknown_current_and_missing_source_do_not_invent_an_outage(self):
        app = fixture()
        app.data[G] = selector(B)
        hint = status(app, G)
        self.assertEqual(hint.title, '本组未见首选来源')
        self.assertFalse(hint.preferred_candidates)
        app.data[B].pop('provider-name')
        self.assertIsNone(status(app, G))
        app.data[G]['now'] = C
        self.assertIsNone(status(app, G))

    def test_classic_requires_matching_profile_endpoint_and_origin(self):
        for change in (dict(_subscription_identity=42), dict(_home_subscription=NS(current=NS(identity=42))),
                       dict(_priority_scope=ClassicScope(42, b'other'))):
            app = fixture()
            vars(app).update(change)
            self.assertIsNone(status(app, G))
        app = fixture()
        app.s = replace(app.s, secret='changed')
        self.assertIsNone(status(app, G))
        app = fixture()
        app.data.origin = ('fixture', 42)
        self.assertIsNone(status(app, G))

    def test_empty_provider_needs_both_inline_snapshots_to_agree(self):
        app = fixture()
        app.data[B]['provider-name'] = ''
        app.s.group_policies[G][FIELD] = [provider_key(41, 'default')]
        self.assertIsNone(status(app, G))
        original = {B: ('vless', b'checked', '443')}
        running = original.copy()
        app._priority_scope = app.data.priority_scope = ClassicScope(
            41, endpoint(app.s), inline=(original, running))
        self.assertTrue(status(app, G).using_preferred)
        running[B] = ('vless', b'changed', '443')
        self.assertIsNone(status(app, G))

    def test_remote_controller_never_uses_local_profile_for_same_caption(self):
        app = fixture()
        app.s = replace(app.s, api='https://controller.invalid')
        app.s.group_policies[G][FIELD] = [provider_key(('controller', app.s.api), PRIMARY)]
        self.assertEqual(status(app, G).preferred_candidates, (A,))
        app.s = replace(app.s, api='https://second.invalid')
        self.assertFalse(status(app, G).preferred_candidates)

    def test_resident_owner_and_empty_file_evidence_are_scoped(self):
        app = fixture()
        app.s.group_policies[G][FIELD] = [provider_key(70, 'default')]
        sources = ((PRIMARY, 70, {A: ('vless', None, '')}),)
        app.data.priority_scope = app._priority_scope = ClassicScope(41, endpoint(app.s), sources=sources)
        self.assertEqual(status(app, G).preferred_candidates, (A,))
        del app.data[A]
        app.data[G] = selector(B)
        app.data['D'] = selector(B, C)
        app._hydration = NS(status=HydrationStatus(41, endpoint(app.s), (FileLoad(PRIMARY, 70, 0, 2),)))
        self.assertNotIn('暂未载入', status(app, G).title)
        del app.data[C]
        app.data['D'] = selector(B)
        result = status(app, G)
        self.assertEqual(result.title, '首选来源暂未载入')
        self.assertNotIn('private', repr(result))
        app._hydration.status = replace(app._hydration.status, profile_id=42)
        self.assertNotIn('暂未载入', status(app, G).title)

    def test_priorities_are_per_group_not_per_shared_node(self):
        app = fixture()
        app.data['D'] = selector(B, A, C)
        app.s.group_policies['D'] = {FIELD: [provider_key(41, BACKUP)], 'regions': ['日本']}
        self.assertFalse(status(app, G).using_preferred)
        self.assertTrue(status(app, 'D').using_preferred)
        self.assertEqual(status(app, 'D').preferred_candidates, (B,))
        app.s.group_policies[G].update(awaiting_initial_regions=True)
        self.assertIsNone(status(app, G))

    def test_auto_off_cooldown_and_pause_are_distinct_from_source_selection(self):
        app = fixture()
        app.data[G]['now'] = A
        app.s.group_policies[G]['auto_switch_enabled'] = False
        self.assertIn('自动换点已关闭', status(app, G).detail)
        app.group_retry_until = {G: float('inf')}
        self.assertNotIn('监控中', status(app, G).title)
        app.s = replace(app.s, paused=True)
        self.assertIn('暂停', status(app, G).detail)
        self.assertTrue(status(app, G).using_preferred)
        app.route_evidence['google'].level = 'error'
        self.assertIsNone(status(app, G))

    def test_nested_leaf_manual_and_lock_are_display_only(self):
        app = fixture()
        app.data.update({G: selector('child'), 'child': selector(B, A)})
        raw = app.s.group_policies[G]
        raw.update(monitor_enabled=False)
        self.assertEqual(status(app, G).preferred_candidates, (A,))
        self.assertIn('仅手动', status(app, G).detail)
        raw.update(pinned_node=B)
        self.assertIn('锁定', status(app, G).detail)
        app.data['child']['now'] = A
        self.assertIsNone(status(app, G))
        raw.pop('pinned_node')
        self.assertTrue(status(app, G).using_preferred)
        self.assertNotIn('监控中', status(app, G).title)

    def test_independent_fold_and_split_follow_confirmed_bank_only(self):
        app = fixture(True)
        core = app.backend.core
        core.source_groups.owners[11] = 33
        for name in A, C:
            app.data[name][LOCAL_OWNER] = core.source_owners[name] = 33
        self.assertEqual(status(app, G).preferred_candidates, (A,))
        app.s.group_policies[G].update({FIELD: [33, 22], FOLDS: [[11, 33]]})
        self.assertEqual(status(app, G).preferred_candidates, (A,))
        core.source_groups.owners.clear()
        self.assertIsNone(status(app, G))

    def test_independent_rejects_old_bank_or_changed_owner_and_pick(self):
        for change in (dict(last_picks=None), dict(last_picks=('bank1', {G: A})),
                       dict(pools=NS(revision='bank2')), dict(staged_source_ids={}),
                       dict(live=NS(failed=True)), dict(source_ids={}), dict(source_owners={A: 44})):
            app = fixture(True)
            vars(app.backend.core).update(change)
            self.assertIsNone(status(app, G), change)
        app = fixture(True)
        app.backend.sources.selected = (22,)
        self.assertIsNone(status(app, G))
        app.data[G] = selector(B)
        self.assertEqual(status(app, G).title, '首选来源未启用')
        app.backend.sources.recovery_required = True
        self.assertIsNone(status(app, G))

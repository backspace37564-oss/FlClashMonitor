"""Safety boundaries for independent TCP-only standby on an approved SSH endpoint."""
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

import monitor
from . import pair_policy as pair
from . import pair_tools
from .session_pairs import Partner
from .sources import Problem
from .engine import LocalController
from .backend import Backend

G = 'Codex 出站'
A, B, C = 'Tokyo-TCP', 'Tokyo-TCP-B', 'Tokyo-Faster'
TAG = 'a'*64
TARGET = 'https://test.invalid/status'
POLICY = dict(regions=['日本'], mode='速度优先', auto_switch_enabled=True, monitor_enabled=True,
              ssh_pair=TAG, probe_url=TARGET)
PAIRS = {A: Partner(B, TAG, 'A'), B: Partner(A, TAG, 'B')}
NODES = (A, B, C)


def controls(**updates):
    return monitor.Settings(group=G,group_policies={G:{**POLICY, **updates}})


def snapshot(current=A):
    return {G:dict(type='Selector', now=current, all=list(NODES)),
            **{n:{'type':'SSH','rw-revision':'fresh'} for n in NODES}}


class SessionPolicy(TestCase):
    def setUp(self):
        self.owner = NS(session_pairs=PAIRS, source_groups=None)
        self.api = NS(owner=self.owner, s=controls(), independent_controller=True,
                      proxies=Mock(side_effect=[snapshot(),snapshot(B)]),
                      switch=Mock(), delay=Mock())
        self.valid = Mock(return_value=True)

    def check(self, values, **kwargs):
        self.api.delay.side_effect = values
        return monitor.check(self.api, snapshot(), self.valid, Mock(), **kwargs)

    def test_two_strikes_then_verified_same_endpoint_only(self):
        before = Mock()
        out = self.check([None,None,58],before_switch=before)
        self.assertEqual([c.args[0] for c in self.api.delay.call_args_list], [A,A,B])
        self.assertEqual(out.current, B)
        self.assertIn('同机备用',out.switch.reason)
        self.api.switch.assert_called_once_with(B)
        before.assert_called_once()

    def test_no_speed_race_when_slow(self):
        out = self.check([9000])
        self.assertFalse(out.switch)
        self.api.delay.assert_called_once_with(A)
        self.api.switch.assert_not_called()

    def test_failed_primary_then_recovery_keeps_primary(self):
        self.assertFalse(self.check([None,66]).switch)
        self.api.switch.assert_not_called()

    def test_two_failed_legs_no_third_node(self):
        out = self.check([None,None,None])
        self.assertFalse(out.switch)
        self.assertEqual(set(out.values),{A,B})
        self.api.switch.assert_not_called()

    def test_read_only_controls_never_probe_other_session(self):
        for s in (replace(controls(),paused=True),controls(auto_switch_enabled=False),
                  controls(monitor_enabled=False), controls(pinned_node=A)):
            self.api.s=s
            self.api.delay.reset_mock()
            self.assertFalse(self.check([None,None]).switch)
            self.assertEqual([c.args[0] for c in self.api.delay.call_args_list],[A,A])
            self.api.switch.assert_not_called()

    def test_stale_pair_or_disallowed_pool_cannot_degrade_to_default(self):
        for s in (controls(ssh_pair='b'*64),controls(regions=[]),controls(regions=['美国']),
                  controls(source_priority=[1]),controls(pinned_node=C)):
            self.api.s=s
            with self.assertRaises(monitor.ProbeUnavailable):
                self.check([])
        self.api.delay.assert_not_called()
        self.api.switch.assert_not_called()

    def test_new_binding_cannot_reuse_a_pair(self):
        for slot in ('claude','muse'):
            group = self.api.s.route_bindings[slot]
            self.assertFalse(pair.allowed(self.api.s, group))
        self.api.independent_controller=False
        with self.assertRaises(monitor.ProbeUnavailable):
            self.check([])
        self.assertFalse(self.check([],startup=Mock()).switch)
        self.api.switch.assert_not_called()

    def test_bad_persisted_tag_does_not_silently_remove_scope(self):
        for tag in ('', 'abc', None, 1, [], {}, 'f'*65, 'a'*63+'Z'):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                monitor.validated(controls(ssh_pair=tag))
        self.assertEqual(monitor.validated(controls()).group_policies[G]['ssh_pair'],TAG)

    def test_provider_or_config_changed_at_write(self):
        def change(_api):
            self.owner.session_pairs = {}
        with self.assertRaises(monitor.ProbeUnavailable):
            self.check([None,None,34],before_switch=change)
        self.api.switch.assert_not_called()
        self.owner.session_pairs=PAIRS
        self.api.proxies.side_effect=[snapshot()]
        with self.assertRaises(monitor.ProbeUnavailable):
            self.check([None,None,34],write_valid=lambda:False)
        self.api.switch.assert_not_called()

    def test_user_settings_modified_while_switching(self):
        b = object.__new__(Backend)
        b.selection_cancel = None
        b.selection_valid = lambda:False
        with self.assertRaisesRegex(Problem,'磁盘设置'):
            b._check_selection()

    def test_expired_session_never_falls_back_to_a_controller_that_reused_its_port(self):
        api = LocalController(controls())
        with patch.dict('standalone.engine.CONNECTIONS', {}, clear=True), \
                patch.object(monitor.Controller,'request') as request:
            with self.assertRaisesRegex(Problem,'连接已结束'):
                api.switch(A)
        request.assert_not_called()

    def test_pending_write_is_revoked_when_a_pair_is_enabled_or_removed(self):
        from threading import RLock
        bound = controls()
        unbound = monitor.Settings(group=G)
        for previous,updated in ((unbound,bound),(bound,unbound)):
            api = LocalController(previous)
            core = NS(session_pairs=PAIRS, selection_settings=updated, live=NS(lock=RLock()), pools=Mock())
            with patch.dict('standalone.engine.CONNECTIONS',{(api.s.api,api.s.secret):core}):
                with self.assertRaisesRegex(Problem,'同机备用设置已变化'):
                    api.switch(B)
            core.pools.choose.assert_not_called()

    def test_direct_controller_rejects_third_node_even_on_an_alternate_ui_path(self):
        from threading import RLock
        api = LocalController(controls())
        core=NS(session_pairs=PAIRS, live=NS(lock=RLock()), pools=Mock())
        with patch.dict('standalone.engine.CONNECTIONS',{(api.s.api,api.s.secret):core}):
            with self.assertRaisesRegex(Problem,'同机'):
                api.switch(C)
            core.pools.choose.assert_not_called()
            api.switch(B)
            core.pools.choose.assert_called_once_with(G,B)


class StartupPolicy(TestCase):
    def test_recovery_notice_does_not_imply_every_node_was_tested(self):
        from .desktop import _AppliedCatalog
        self.assertEqual(pair.recovery_note([]), '')
        detail = pair.recovery_note([G])
        done = _AppliedCatalog({G: dict(now=B)}, detail).message('mix')
        self.assertIn(G + '已切到同机备用', done)
        self.assertIn('已应用勾选', done)
        self.assertNotIn('重新读取', done)
        self.assertNotIn(B, done)
        pending = _AppliedCatalog(None, detail).message('refresh')
        self.assertIn('订阅已更新', pending)
        self.assertIn('无需重复应用', pending)
        self.assertNotIn('已恢复原订阅', pending)

    def select(self, statuses, *, paused=False, settings=None, current=A, pairs=PAIRS, bank=None):
        outcomes = iter(statuses)
        self.original = object()
        self.check = Mock()
        def measure(url, names, bank):
            result = next(outcomes)
            self.core.health_summary = NS(counts={result:1})
            self.core.health_unreported = frozenset(names) if result=='unreported' else frozenset()
            return {names[0]:31} if result=='success' else {}
        self.core = NS(health_summary=self.original, health_unreported=frozenset({'old'}),
                       delay_map=Mock(side_effect=measure))
        settings = settings or controls()
        try:
            return pair.select(self.core,pairs,current,settings,G,monitor.group_policy(settings,G),
                               NODES,{},paused=paused,check=self.check,bank=bank)
        finally:
            self.assertIs(self.core.health_summary, self.original)
            self.assertEqual(self.core.health_unreported,{'old'})

    def test_hot_bank_uses_own_target_and_only_verified_pair(self):
        self.assertEqual(self.select(['timeout','failed','success'],bank='stage'),B)
        self.assertEqual([(call.args[0],call.kwargs) for call in self.core.delay_map.call_args_list],
                         [(TARGET,{'names':(n,), 'bank':'stage'}) for n in (A,A,B)])
        self.assertEqual(self.check.call_count,6)

    def test_healthy_backup_is_sticky(self):
        self.assertEqual(self.select(['success'], current=B),B)
        self.assertEqual(self.core.delay_map.call_count,1)

    def test_no_positive_confirmation_is_not_endpoint_failure(self):
        for status in ('unreported','throttled','skipped'):
            with self.assertRaisesRegex(Problem,'明确'):
                self.select([status])
            self.assertEqual(self.core.delay_map.call_count,1)

    def test_hot_or_cold_removal_blocks_auto_selection(self):
        for changes in (dict(current=None),dict(current=C),dict(pairs={A:PAIRS[A]}),
                        dict(settings=controls(ssh_pair='c'*64))):
            with self.assertRaisesRegex(Problem,'同机'):
                self.select([], **changes)
            self.core.delay_map.assert_not_called()

    def test_no_automatic_write_while_paused_pinned_or_disabled(self):
        for opts in ({'paused':True},{'settings':controls(pinned_node=A)},
                     {'settings':controls(auto_switch_enabled=False)}):
            with self.assertRaisesRegex(Problem,'保留原选点'):
                self.select(['failed','timeout'],**opts)
            self.assertEqual(self.core.delay_map.call_count,2)

    def test_both_sessions_fail(self):
        with self.assertRaisesRegex(Problem,'未切到其他'):
            self.select(['failed','failed','timeout'])


class PairEditor(TestCase):
    def setUp(self):
        opts = dict(POLICY)
        opts.pop('ssh_pair')
        self.core = NS(session_pairs=PAIRS,pools=NS(revision='fresh'))
        self.app = NS(s=monitor.Settings(group=G, group_policies={G:opts}),independent=True,
                      backend=NS(core=self.core),_live=lambda:True,data=snapshot(),root=None,
                      save=Mock(return_value=True), display=Mock())
        self.panel = NS(app=self.app, group=lambda:G,pair_view=pair_tools.view(self.app,G),
                        refresh=Mock(),on_saved=Mock())

    def test_stale_confirmation_cannot_authorize_automatic_switch(self):
        def change(*a,**kw):
            self.app.data = snapshot(B)
            return True
        with patch.object(pair_tools.messagebox,'askyesno',side_effect=change):
            pair_tools.toggle(self.panel)
        self.app.save.assert_not_called()

    def test_offline_missing_tag_can_be_released_without_broadening_automatic_selection(self):
        self.app.s = controls()
        self.app.backend.core = None
        self.panel.pair_view = pair_tools.view(self.app,G)
        pair_tools.toggle(self.panel)
        p = self.app.save.call_args.kwargs['group_policies'][G]
        self.assertNotIn('ssh_pair', p)
        self.assertFalse(p['auto_switch_enabled'])

    def test_approval_or_cancel(self):
        with patch.object(pair_tools.messagebox,'askyesno',side_effect=[False,True]):
            pair_tools.toggle(self.panel)
            self.app.save.assert_not_called()
            pair_tools.toggle(self.panel)
        p=self.app.save.call_args.kwargs['group_policies'][G]
        self.assertTrue(p['auto_switch_enabled'])
        self.assertEqual(p['ssh_pair'], TAG)

"""Offline only. Memory registry, scripted controller and temporary encrypted files."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from standalone import capture_center as center, windows_tun as wt
from standalone.backend import Backend
from standalone.proxy import Lease
from standalone.sources import Problem
from standalone.takeover import Capture
from standalone.test_independent import Registry


class Handoff(TestCase):
    def setUp(self):
        self.peer = wt.FlClash(123, 9090, True, (7890,), (7890,), 'verified-process')
        self.admin = self.enterContext(patch.object(wt, 'elevated', return_value=True))
        self.writable = self.enterContext(patch.object(center, '_writable', return_value=True))
        self.inspect = self.enterContext(patch.object(wt, 'inspect_flclash', side_effect=lambda: self.peer))
        self.listeners = self.enterContext(patch.object(wt, 'verify_listeners'))
        self.switch = self.enterContext(patch.object(wt, '_switch_external', side_effect=self.write_tun))
        b = self.b = Backend.__new__(Backend)
        b.root = Path(self.enterContext(TemporaryDirectory()))
        self.reg = Registry()
        self.reg.values.update(ProxyEnable=[1, 4], ProxyServer=['127.0.0.1:7890', 1])
        self.before = self.reg.read()
        b.guard, b._lease_tag, b._connection_lock = False, None, Lock()
        b.lease = Lease(b.root, self.reg)
        b.core = SimpleNamespace(port=17001, owned=Mock(return_value=True),
                                 live=SimpleNamespace(failed=False), api=Mock())
        b.core.api.configs.return_value = {'tun': {'enable': False}}
        b.core.capture = Capture(b, b.core)

    def write_tun(self, expected, enabled, check):
        self.assertEqual(expected, self.peer)
        check()
        self.peer = replace(self.peer, tun=enabled)

    def inspect_state(self):
        return center.inspect_capture(self.b)

    def take(self):
        return center.handoff(self.b, self.inspect_state(), confirmed=True)

    def restore(self):
        return center.restore_handoff(self.b, self.inspect_state(), confirmed=True)

    def test_port_only_requires_a_user_choice_fresh_owner_and_no_other_capture(self):
        core = self.b.core
        proxy = dict(enabled=False, pac=False, auto=False)
        self.peer = replace(self.peer, tun=False)
        self.reg.values.update(ProxyEnable=[0, 4])
        def confirmed(observation=proxy, port=core.port, listening=True):
            return center.confirmed_port_only(core, port, observation, lambda p: listening and p == port)
        self.assertFalse(confirmed())
        core.capture.port_only_selected = True
        self.assertTrue(confirmed())
        for state in (dict(enabled=False), dict(proxy, enabled=True), dict(proxy, pac=True),
                      dict(proxy, auto=True), dict(proxy, enabled=None)):
            self.assertFalse(confirmed(state))
        self.assertFalse(confirmed(port=core.port+1))
        self.assertFalse(confirmed(listening=False))
        self.reg.values.update(AutoConfigURL=['pac',1])
        self.assertFalse(confirmed())
        self.reg.values['AutoConfigURL'] = None
        self.assertTrue(confirmed())
        state = self.inspect_state()
        for change in (dict(owned=False), dict(tun=None), dict(tun=True), dict(lease='pending'),
                       dict(record='handoff'), dict(port=0), dict(session=-1), dict(proxy='unknown'),
                       dict(pac=True), dict(external=replace(self.peer, tun=None)),
                       dict(external=replace(self.peer, tun=True))):
            with self.subTest(change=change), patch.object(center, 'inspect_capture',
                                                          return_value=replace(state, **change)):
                self.assertFalse(confirmed())
        self.switch.assert_not_called()
        core.api.set_tun.assert_not_called()

    def test_dual_handoff_and_confirmed_return(self):
        initial = self.inspect_state()
        self.assertEqual(initial.proxy, 'flclash')
        self.assertTrue(initial.public()['can_handoff'])
        self.assertNotIn('verified-process', repr(initial.public()))
        with self.assertRaises(Problem):
            center.handoff(self.b, initial)
        self.switch.assert_not_called()
        self.take()
        live = self.inspect_state()
        self.assertTrue(live.record)
        self.assertEqual(live.proxy, 'ours')
        self.assertFalse(live.external.tun)
        self.assertNotIn(b'verified-process', center._record(self.b).read_bytes())
        with self.assertRaises(Problem):
            center.restore_handoff(self.b, live)
        center.keep_flclash(self.b, live, confirmed=True)
        self.assertEqual(self.inspect_state(), initial)
        self.assertEqual(self.reg.values, self.before)
        self.assertEqual([c.args[1] for c in self.switch.call_args_list], [False, True])

    def test_tun_only_and_post_disconnect_restore(self):
        self.reg.values['ProxyEnable'] = None
        original = self.reg.read()
        self.take()
        self.b.release_proxy()
        self.b.core = None
        self.restore()
        self.assertTrue(self.peer.tun)
        self.assertEqual(self.reg.values, original)
        self.assertFalse(self.inspect_state().record)

    def test_pending_blocks_ordinary_capture_until_return_even_after_restart(self):
        self.take()
        capture = self.b.core.capture
        for advanced in (False, True):
            capture.advanced = advanced
            with self.assertRaisesRegex(Problem, '接管中心'):
                with capture.enabling_tun():
                    self.fail('TUN write was authorized')
            self.assertEqual(self.inspect_state().proxy, 'ours')
        capture.port_only()
        self.assertEqual(self.inspect_state().proxy, 'off')
        restarted = Capture(self.b, self.b.core)
        with patch.object(self.b, 'take_proxy') as take:
            for action in (restarted.proxy, restarted.before_elevation):
                with self.assertRaisesRegex(Problem, '还给 FlClash'):
                    action()
            self.assertFalse(restarted._recover_proxy())
            take.assert_not_called()
        self.b.core.api.set_tun.assert_not_called()
        self.restore()
        self.assertEqual(self.reg.values, self.before)

    def test_new_journal_before_write_prevents_proxy_and_tun_reacquisition(self):
        self.reg.values['ProxyEnable'] = [0, 4]
        journal = center._record(self.b)
        def appeared():
            journal.write_bytes(b'pending')
            return False
        capture = self.b.core.capture
        with patch.object(wt, 'other_tun', side_effect=appeared), patch.object(self.b, 'take_proxy') as take:
            with self.assertRaisesRegex(Problem, '接管中心'):
                capture.proxy()
            take.assert_not_called()
            journal.unlink()
            with self.assertRaisesRegex(Problem, '接管中心'):
                with capture.enabling_tun():
                    self.fail('late handoff was ignored')
            take.assert_not_called()
        self.assertEqual(journal.read_bytes(), b'pending')

    def test_pending_desktop_blocks_start_and_uac_but_keeps_port_only(self):
        from standalone.desktop import Desktop
        app = Desktop.__new__(Desktop)
        app.backend = self.b
        app.local_task = ''
        app.runtime_busy = app.config_read_failed = False
        app._work, app.display, app._local_view = Mock(), Mock(), Mock()
        app._commit_before_leaving = Mock(return_value=True)
        app.s = object()
        app.runtime = {'tun': {'enable': False}}
        app.backend.sources = SimpleNamespace(active=True)
        center._record(self.b).write_bytes(b'pending')
        with patch('tkinter.messagebox.askyesno') as ask:
            app._proxy()
            app._request_runtime_change('tun', True)
            app._request_runtime_change('protection', SimpleNamespace(target=SimpleNamespace(enabled=True)))
            app.backend.core = None
            app._tun_button()
            app._toggle(system=True)
            ask.assert_not_called()
            app._work.assert_not_called()
            app._toggle(system=False)
            self.assertEqual(app._work.call_args.args[0], 'start')

    def test_exit_offers_return_and_keeps_the_record(self):
        from standalone.desktop import Desktop
        app = Desktop.__new__(Desktop)
        app.backend = self.b
        app.root, app.open_capture_center = Mock(), Mock()
        app.local_task = ''
        app.runtime_busy = app.closing = False
        journal = center._record(self.b)
        journal.write_bytes(b'pending')
        with patch('main.App.exit_app') as leave, patch('tkinter.messagebox.askyesno',
                                                        side_effect=[False, True]) as ask:
            self.assertFalse(app.exit_app())
            app.open_capture_center.assert_called_once_with()
            leave.assert_not_called()
            self.assertIn('还给 FlClash', ask.call_args.args[1])
            self.assertEqual(ask.call_args.kwargs['default'], 'no')
            app.exit_app(change_mode=True)
            leave.assert_called_once_with(change_mode=True, installer_deadline=None)
        self.assertEqual(journal.read_bytes(), b'pending')

    def test_public_redraw_after_network_change_preserves_pending_without_io(self):
        from standalone.desktop import Desktop
        app = Desktop.__new__(Desktop)
        app.backend = self.b
        app._capture_open = app._handoff_pending = True
        app._capture_state = None
        app.local_kind = app.local_task = ''
        app.runtime_busy = False
        for attr in ('capture_detail', 'capture_hint', 'center_port_btn', 'keep_btn', 'handoff_btn',
                     'capture_refresh_btn', 'archive_btn', '_work', 'select_page'):
            setattr(app, attr, Mock())
        app.render_capture_center()
        app.keep_btn.set_text.assert_called_once_with('还给 FlClash')
        app.handoff_btn.configure.assert_called_once_with(state='disabled')
        app._work.assert_not_called()
        app.select_page.assert_not_called()
        self.inspect.assert_not_called()

    def test_manual_only_requires_no_elevation_and_never_patches_tun(self):
        self.peer = replace(self.peer, tun=False)
        self.admin.return_value = False
        self.take()
        self.restore()
        self.assertEqual(self.reg.values, self.before)
        self.switch.assert_not_called()

    def test_keep_external_never_reconfigures_it(self):
        center.keep_flclash(self.b, self.inspect_state(), confirmed=True)
        self.assertEqual(self.reg.values, self.before)
        self.switch.assert_not_called()

    def test_uncertain_owner_permissions_pac_and_ambiguous_addresses_block(self):
        for field, val in [('AutoConfigURL', ['https://private.invalid/secret', 1]),
                           ('ProxyServer', ['remote.invalid:7890', 1]),
                           ('ProxyServer', ['http=127.0.0.1:7890;https=127.0.0.1:80', 1]),
                           ('ProxyServer', ['127.0.0.1:9999', 1])]:
            with self.subTest(field=field), patch.dict(self.reg.values, {field: val}):
                self.assertNotIn('private', repr(self.inspect_state().public()))
                with self.assertRaises(Problem):
                    self.take()
        for probe in (self.admin, self.writable, self.b.core.owned):
            probe.return_value = False
            with self.assertRaises(Problem):
                self.take()
            probe.return_value = True
        original = self.peer
        for peer in (wt.FlClash(tun=None), replace(original, verified=()), wt.FlClash()):
            self.peer = peer
            with self.assertRaises(Problem):
                self.take()
        self.switch.assert_not_called()
        self.assertFalse(center._record(self.b).exists())
        self.assertEqual(self.reg.values, self.before)

    def test_confirmation_binds_process_registration_session_and_age(self):
        state = self.inspect_state()
        for stale in (replace(state, session=0), replace(state, registry='changed'),
                      replace(state, observed=state.observed-70),
                      replace(state, external=replace(self.peer, identity='reused-pid'))):
            with self.assertRaisesRegex(Problem, '变化'):
                center.handoff(self.b, stale, confirmed=True)
        self.switch.assert_not_called()
        self.assertEqual(self.reg.values, self.before)

    def test_failed_take_restores_verified_changes(self):
        with patch.object(self.b, 'take_proxy', side_effect=Problem('failed')):
            with self.assertRaisesRegex(Problem, '已核对并恢复'):
                self.take()
        self.assertTrue(self.peer.tun)
        self.assertEqual(self.reg.values, self.before)
        self.assertFalse(self.inspect_state().record)

    def test_recheck_just_before_registry_write_catches_intervening_change(self):
        self.peer = replace(self.peer, tun=False)
        def intervened(_):
            self.reg.values['ProxyServer'] = ['127.0.0.1:7999', 1]
        self.listeners.side_effect = intervened
        with self.assertRaises(Problem):
            self.take()
        self.assertEqual(self.reg.values['ProxyEnable'], [1, 4])
        self.assertEqual(self.reg.values['ProxyServer'], ['127.0.0.1:7999', 1])
        self.assertFalse(self.b.lease.path.exists())

    def test_must_write_recovery_record_first(self):
        with patch.object(center, 'atomic_write', side_effect=OSError):
            with self.assertRaises(OSError):
                self.take()
        self.switch.assert_not_called()
        self.assertEqual(self.reg.read(), self.before)

    def test_failed_commit_rolls_back_own_lease_and_external_capture(self):
        save = center.atomic_write
        def commit(path, data, *, expected):
            if expected is not None:
                raise OSError
            save(path, data, expected=None)
        with patch.object(center, 'atomic_write', side_effect=commit):
            with self.assertRaisesRegex(Problem, '已核对并恢复'):
                self.take()
        self.assertFalse(self.b.lease.path.exists())
        self.assertTrue(self.peer.tun)
        self.assertEqual(self.reg.read(), self.before)

    def test_rescue_and_confirmation_do_not_call_controller_on_ui_thread(self):
        from standalone.desktop import Desktop
        app = Desktop.__new__(Desktop)
        app.backend = self.b
        app._capture_state = self.inspect_state()
        app.local_task = ''
        app.runtime_busy = app.closing = False
        app._live = Mock(return_value=True)
        app._work = app._local_view = Mock()
        app.root = None
        self.inspect.reset_mock()
        self.assertTrue(app.capture_status()['can_handoff'])
        with patch('tkinter.messagebox.askyesno', return_value=False):
            app._capture_action('handoff')
        app._work.assert_not_called()
        with patch('tkinter.messagebox.askyesno', return_value=True):
            app._capture_action('handoff')
        self.assertEqual(app._work.call_args.args[0], 'handoff')
        self.inspect.assert_not_called()
        self.switch.assert_not_called()
        self.b.core = None
        self.assertTrue(app.capture_status()['stale'])

    def test_lost_patch_reply_is_not_retried(self):
        def lost(*args):
            self.write_tun(*args)
            raise OSError('secret')
        self.switch.side_effect = lost
        with self.assertRaisesRegex(Problem, '记录已保留') as error:
            self.take()
        self.assertNotIn('secret', str(error.exception))
        self.assertEqual(self.switch.call_count, 1)
        self.assertEqual(self.reg.values, self.before)
        self.switch.side_effect = self.write_tun
        self.restore()
        self.assertTrue(self.peer.tun)

    def test_foreign_change_after_patch_suspends_rollback(self):
        def changed(*args):
            self.write_tun(*args)
            self.reg.values['AutoConfigURL'] = ['new', 1]
        self.switch.side_effect = changed
        with self.assertRaisesRegex(Problem, '记录已保留'):
            self.take()
        with self.assertRaises(Problem):
            self.restore()
        self.assertEqual(self.reg.values['AutoConfigURL'], ['new', 1])
        self.assertEqual(self.switch.call_count, 1)
        self.assertFalse(self.b.lease.path.exists())

    def test_another_lease_and_restarted_client_are_never_restored(self):
        self.take()
        self.b.release_proxy()
        self.b.take_proxy()
        with self.assertRaises(Problem):
            self.restore()
        self.assertEqual(self.inspect_state().proxy, 'ours')
        self.b.release_proxy()
        self.peer = replace(self.peer, identity='restarted')
        with self.assertRaises(Problem):
            self.restore()
        snapshot = self.reg.read()
        center.archive_handoff(self.b, self.inspect_state(), confirmed=True)
        self.assertEqual(self.reg.read(), snapshot)
        self.assertFalse(self.inspect_state().record)
        self.assertTrue(list(self.b.root.glob('capture-archived-*.bin')))
        self.assertEqual(self.switch.call_count, 1)


class ExternalIdentity(TestCase):
    def setUp(self):
        self.enterContext(patch('flclash_setup._tasklist_pids', return_value={'flclashcore.exe': {12}}))
        path = Path.cwd() / 'fixture'
        self.enterContext(patch('flclash_setup.find_client_root', return_value=path))
        self.enterContext(patch('flclash_setup.find_executable', return_value=path/'FlClash.exe'))
        self.enterContext(patch('flclash_setup._process_path', return_value=path/'FlClashCore.exe'))
        self.enterContext(patch('flclash_setup.read_preferences', return_value=({}, {},
            {'external-controller':'127.0.0.1:9090', 'secret':'fixture-only'})))
        self.born = self.enterContext(patch.object(wt, '_created', return_value=11))
        self.owners = self.enterContext(patch('egress_probe._loopback_owners', return_value={9090:12, 7890:12}))
        self.api = self.enterContext(patch('standalone.engine.Controller')).return_value
        self.api.request.return_value.status_code = 200
        self.api.request.return_value.json.return_value = {'tun': {'enable':True}, 'mixed-port':7890}
        self.enterContext(patch.object(wt, 'elevated', return_value=True))

    def test_pid_reuse_and_multiple_candidates_never_authorize(self):
        with patch('flclash_setup._tasklist_pids', return_value={'flclashcore.exe': {12, 13}}):
            self.assertIsNone(wt.other_tun())
        self.born.side_effect = [11, 12]
        self.assertIsNone(wt.other_tun())
        self.api.request.assert_not_called()

    def test_patch_bound_to_port_and_process(self):
        current = wt.inspect_flclash()
        self.assertEqual(current.verified, (7890,))
        self.assertNotIn('fixture-only', repr(current))
        def changed():
            self.owners.return_value = {9090:13}
        with self.assertRaises(Problem):
            wt._switch_external(current, False, changed)
        self.assertTrue(all(c.args[0] == 'GET' for c in self.api.request.call_args_list))

    def test_changed_creation_time_after_final_check_is_not_the_same_client(self):
        self.born.side_effect = None
        current = wt.inspect_flclash()
        with self.assertRaises(Problem):
            wt._switch_external(current, False, lambda: setattr(self.born, 'return_value', 12))
        self.assertTrue(all(c.args[0] == 'GET' for c in self.api.request.call_args_list))

    def test_wrong_image_or_controller_owner_does_not_receive_credentials(self):
        with patch('flclash_setup._process_path', return_value=Path.cwd()/'unrelated'/'FlClashCore.exe'):
            self.assertIsNone(wt.other_tun())
        self.owners.return_value = {9090:99}
        self.assertIsNone(wt.other_tun())
        self.api.request.assert_not_called()

    def test_only_runtime_tun_is_patched(self):
        self.api.request.return_value.json.side_effect = [
            {'tun': {'enable': enabled}, 'mixed-port': 7890} for enabled in (True, True, False)]
        wt._switch_external(wt.inspect_flclash(), False, lambda: None)
        calls = self.api.request.call_args_list
        self.assertEqual([c.args for c in calls], [(verb, '/configs') for verb in ('GET', 'GET', 'PATCH', 'GET')])
        self.assertEqual(calls[2].kwargs, {'json': {'tun': {'enable': False}}, 'timeout': 4})

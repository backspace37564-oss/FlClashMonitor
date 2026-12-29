"""Offline service-mode tests. All files live under an isolated temporary root."""
from dataclasses import replace
import hashlib
from itertools import count
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from monitor import Settings, read_strict_route
from standalone import capture_center as center, desktop, engine, proxy, windows_tun as wt
from standalone.backend import Backend
from standalone.sources import Problem
from standalone.takeover import Capture
from standalone.test_independent import Registry


class ServiceHandoff(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        for name in ('FlClash.exe', 'FlClashCore.exe'):
            (self.root/name).touch()
        self.pid = 124312
        self.tasks = self.enterContext(patch('flclash_setup._tasklist_pids', return_value={
            'flclashcore.exe': {self.pid}, 'flclashhelperservice.exe': {6728}}))
        self.real_created = wt._created
        self.created = self.enterContext(patch.object(wt, '_created', return_value=300))
        self.image = self.enterContext(patch('flclash_setup._process_path', return_value=None))
        self.enterContext(patch('flclash_setup.find_executable', return_value=self.root/'FlClash.exe'))
        self.enterContext(patch('flclash_setup.find_client_root', return_value=self.root))
        self.profile = {'currentProfileId': 54}
        self.settings = {'external-controller': '127.0.0.1:9090', 'secret': 'fixture-key'}
        self.enterContext(patch('flclash_setup.read_preferences', return_value=({}, self.profile, self.settings)))
        self.owners = self.enterContext(patch('egress_probe._loopback_owners',
                                              return_value={9090: self.pid, 7890: self.pid}))
        self.admin = self.enterContext(patch.object(wt, 'elevated', return_value=False))
        self.clock = self.enterContext(patch.object(wt, 'time'))
        self.clock.monotonic.side_effect = count(0, 0.05)

        # Exercise Controller's actual bearer header, URL and error handling, without a socket.
        self.session = self.enterContext(patch('requests.Session')).return_value
        self.http = self.session.request
        self.http.side_effect = self.request
        self.data = {'tun': {'enable': True}, 'mixed-port': 7890, 'port': 0}
        self.status = 200
        self.writes = []
        self.readbacks = []

        self.enterContext(patch.object(center, '_writable', return_value=True))
        # Substitute opaque, single-test tokens for access to the Windows user's DPAPI store.
        packets = {}

        def seal(data, *, decrypt=False):
            if decrypt:
                return packets[data]
            key = f'packet-{len(packets)}'.encode()
            packets[key] = data
            return key

        for module in (center, proxy):
            self.enterContext(patch.object(module, 'seal', seal))
        self.reg = Registry()
        self.reg.values.update(ProxyEnable=[1, 4], ProxyServer=['127.0.0.1:7890', 1])
        self.before = self.reg.read()
        b = self.backend = Backend.__new__(Backend)
        b.root, b.guard, b._lease_tag, b._connection_lock = self.root, False, None, Lock()
        b.lease = proxy.Lease(self.root, self.reg)
        b.core = SimpleNamespace(port=17899, owned=lambda: True, live=SimpleNamespace(failed=False),
                                 api=Mock(), listeners=())
        b.core.api.configs.return_value = {'tun': {'enable': False}}
        b.core.capture = Capture(b, b.core)
        self.journal = self.root/'capture-handoff.bin'

    def request(self, method, url, *, headers, allow_redirects, timeout, **kwargs):
        self.assertEqual(url, 'http://127.0.0.1:9090/configs')
        self.assertIs(self.session.trust_env, False)
        self.assertIs(allow_redirects, False)
        self.assertGreater(timeout, 0)
        if headers.get('Authorization') != 'Bearer fixture-key':
            return Mock(status_code=401)
        if method == 'PATCH':
            payload = kwargs['json']
            self.writes.append(payload)
            self.data['tun'] = payload['tun']
            return Mock(status_code=204)
        self.assertEqual(method, 'GET')
        data = self.readbacks.pop(0) if self.writes and self.readbacks else self.data
        return Mock(status_code=self.status, json=Mock(return_value=data))

    def inspect(self):
        return center.inspect_capture(self.backend)

    def take(self):
        center.handoff(self.backend, self.inspect(), confirmed=True)

    def restore(self):
        center.restore_handoff(self.backend, self.inspect(), confirmed=True)

    def test_open_process_denied_by_windows(self):
        kernel = Mock()
        kernel.OpenProcess.return_value = 0
        self.created.side_effect = self.real_created
        with (patch.object(wt.ctypes, 'WinDLL', return_value=kernel),
              patch.object(wt.ctypes, 'get_last_error', return_value=5)):
            peer = wt.inspect_flclash()
        kernel.OpenProcess.assert_called_with(0x1000, False, self.pid)
        kernel.GetProcessTimes.assert_not_called()
        self.assertTrue(peer.service_owned)
        self.assertIs(peer.tun, True)

    def test_access_denied_and_unavailable_image_use_verified_service_identity(self):
        denied = OSError()
        denied.winerror = 5
        for failure in (PermissionError(), denied, OSError(), None):
            with self.subTest(failure=failure):
                self.created.side_effect = failure
                self.created.return_value = 300
                peer = wt.inspect_flclash()
                self.assertTrue(peer.service_owned)
                self.assertIs(peer.tun, True)
                born = 0 if failure else 300
                self.assertEqual((peer.pid, peer.control, peer.born), (self.pid, 9090, born))
                self.assertEqual(peer.can_modify, bool(born))
                self.assertEqual(peer.verified, (7890,))
                stamp = ('service', self.pid, born, 9090, str(self.root), 54, 'fixture-key', (7890,))
                self.assertEqual(peer.identity, hashlib.sha256(json.dumps(stamp).encode()).hexdigest())
                self.assertNotIn('fixture-key', repr(peer))
                self.assertEqual(peer, wt.inspect_flclash())
        self.tasks.return_value = {'flclash-core.exe': {self.pid}, 'flclash.exe': {126968}}
        self.assertTrue(wt.inspect_flclash().service_owned)
        self.assertFalse(wt.inspect_flclash().can_modify)
        self.assertFalse(wt.FlClash(1, 2, True, (), (), 'id', 3).service_owned)
        self.admin.return_value = True
        self.created.side_effect = denied
        self.assertTrue(wt.inspect_flclash().service_owned)
        self.created.side_effect = OSError()
        self.assertIs(wt.other_tun(), True)
        self.assertFalse(wt.inspect_flclash().can_modify)

    def test_untrusted_controller_never_receives_credentials(self):
        for address in ('', '0.0.0.0:9090', '127.0.0.1:9090@host.invalid:9090', 'remote.invalid:9090'):
            with self.subTest(address=address), patch.dict(self.settings, {'external-controller': address}):
                self.assertIsNone(wt.other_tun())
        for secret in ('', None, '   '):
            with self.subTest(secret=secret), patch.dict(self.settings, secret=secret):
                self.assertIsNone(wt.other_tun())
        for tasks in ({'flclashcore.exe': {self.pid}},
                      {'flclashcore.exe': {self.pid}, 'flclash.exe': {0}},
                      {**self.tasks.return_value, 'flclash-core.exe': {self.pid}},
                      {**self.tasks.return_value, 'flclashcore.exe': {self.pid, 42}},
                      {**self.tasks.return_value, 'flclash-core.exe': {42}}):
            with self.subTest(tasks=tasks), patch.dict(self.tasks.return_value, tasks, clear=True):
                self.assertIsNone(wt.other_tun())
        with patch('flclash_setup.find_executable', return_value=None):
            self.assertIsNone(wt.other_tun())
        with patch('flclash_setup.find_executable', return_value=self.root/'missing'/'FlClash.exe'):
            self.assertIsNone(wt.other_tun())
        self.owners.return_value[9090] = 42
        self.assertIsNone(wt.other_tun())
        self.http.assert_not_called()

    def test_ownership_and_controller_rejection_have_distinct_safe_hints(self):
        def blocked(reason):
            state = self.inspect()
            self.assertEqual(state.external.check_state, reason)
            self.assertEqual(state.proxy, 'other')
            self.assertFalse(state.public()['can_handoff'])
            self.assertEqual(state.block_reason[0], reason)
            with self.assertRaises(Problem) as caught:
                center.handoff(self.backend, state, confirmed=True)
            self.assertEqual(caught.exception.health_state, reason)
            self.assertEqual(self.reg.read(), self.before)
            self.assertFalse(self.journal.exists() or self.backend.lease.path.exists())
            return state

        with patch.dict(self.owners.return_value, {9090: 42}):
            state = blocked('external_owner')
            self.assertIn('端口归属', state.blocker)
            self.http.assert_not_called()
        with patch.dict(self.settings, secret='wrong-key'):
            state = blocked('denied')
            self.assertIn('拒绝访问', state.blocker)
            self.assertIn('已保留原设置', state.blocker)
            self.assertNotIn('wrong-key', repr(state.public()))
            self.assertTrue(self.http.called)
            self.assertTrue(all(call.args[0] == 'GET' for call in self.http.call_args_list))
        self.assertFalse(self.writes)
        self.assertFalse(state.public()['can_handoff'])
        self.assertTrue(self.inspect().public()['can_handoff'])

    def test_denial_does_not_hide_a_pending_return_or_pac(self):
        with patch.dict(self.settings, secret='wrong-key'):
            with patch.dict(self.reg.values, AutoConfigURL=['private-pac',1]):
                state = self.inspect()
                self.assertEqual(state.block_reason[0], 'pac_active')
                self.assertFalse(state.public()['can_handoff'])
                self.assertNotIn('private-pac', repr(state.public()))
            self.journal.write_bytes(b'pending')
            state = self.inspect()
            self.assertEqual(state.block_reason[0], 'handoff_pending')
            self.assertFalse(state.public()['can_handoff'])
            self.assertEqual(self.journal.read_bytes(), b'pending')
            self.assertFalse(self.writes)

    def test_known_wrong_image_cannot_fall_back_to_service(self):
        self.image.return_value = self.root.parent/'unrelated'/'FlClashCore.exe'
        self.assertIsNone(wt.other_tun())
        self.created.side_effect = None
        self.created.return_value = 222
        self.assertIsNone(wt.other_tun())
        self.http.assert_not_called()

    def test_non_service_process_still_requires_admin(self):
        self.created.side_effect = None
        self.created.return_value = 222
        self.image.return_value = self.root/'FlClashCore.exe'
        state = self.inspect()
        self.assertFalse(state.external.service_owned)
        self.assertIn('管理员', state.blocker)
        with self.assertRaises(Problem):
            wt._switch_external(state.external, False, lambda: None)
        self.assertFalse(self.writes)

    def test_reject_invalid_authentication_status_body_or_ports(self):
        with patch.dict(self.settings, secret='wrong-key'):
            self.assertIsNone(wt.other_tun())
        self.http.assert_called_once()
        for status in (201, 302, 401, 500):
            self.status = status
            with self.subTest(status=status):
                self.assertIsNone(wt.other_tun())
        self.status = 200
        for data in ([], {}, {'tun': {'enable': True}}, {'tun': None, 'mixed-port': 7890},
                     {'tun': {'enable': 1}, 'mixed-port': 7890},
                     *({'tun': {'enable': True}, 'mixed-port': p} for p in (9090, '7890', -1, 65536, True))):
            self.data = data
            with self.subTest(data=data):
                self.assertIsNone(wt.other_tun())
        self.assertFalse(self.writes)

    def test_process_or_controller_change_during_get_invalidates_snapshot(self):
        for probe, changed in ((self.tasks, {'flclashcore.exe': {42}}), (self.owners, {9090: 42})):
            def replaced(*args, **kwargs):
                reply = self.request(*args, **kwargs)
                probe.return_value.update(changed)
                return reply

            with self.subTest(changed=changed), patch.dict(probe.return_value):
                self.http.side_effect = replaced
                self.assertIsNone(wt.other_tun())
        self.assertEqual(self.http.call_count, 2)
        self.assertFalse(self.writes)

    def test_recheck_all_listeners_and_unique_process_before_patch(self):
        peer = wt.inspect_flclash()
        self.created.reset_mock()
        wt.verify_listeners(peer)
        self.created.assert_called_once_with(self.pid)
        for mapping, change in ((self.owners.return_value, {7890: 42}),
                                (self.owners.return_value, {9090: 42}),
                                (self.tasks.return_value, {'flclash-core.exe': {42}})):
            with self.subTest(change=change), patch.dict(mapping), self.assertRaises(Problem):
                wt._switch_external(peer, False, lambda: mapping.update(change))
        self.assertFalse(self.writes)

    def test_patch_polls_until_confirmed_without_resending(self):
        peer = wt.inspect_flclash()
        self.readbacks = [self.data.copy(), self.data.copy()]
        wt._switch_external(peer, False, lambda: None)
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.assertEqual([c.args[0] for c in self.http.call_args_list][-4:], ['PATCH', 'GET', 'GET', 'GET'])

    def test_unconfirmed_patch_times_out_without_retry(self):
        peer = wt.inspect_flclash()
        self.readbacks = [self.data.copy()] * 100
        with self.assertRaises(Problem):
            wt._switch_external(peer, False, lambda: None)
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.assertTrue(0 < len(self.readbacks) < 100)

    def test_delayed_pause_after_timeout_does_not_discard_recovery_plan(self):
        self.readbacks = [self.data.copy()] * 100
        with self.assertRaisesRegex(Problem, '记录已保留'):
            self.take()
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.assertEqual(self.reg.read(), self.before)
        self.assertTrue(self.journal.exists())
        self.readbacks.clear()
        self.restore()
        self.assertTrue(self.data['tun']['enable'])
        self.assertFalse(self.journal.exists())

    def test_service_tun_only_returns_after_disconnect(self):
        self.reg.values['ProxyEnable'] = None
        original = self.reg.read()
        self.take()
        self.backend.release_proxy()
        self.backend.core = None
        self.restore()
        self.assertEqual(self.reg.read(), original)
        self.assertTrue(self.data['tun']['enable'])
        self.assertFalse(self.journal.exists())

    def test_readback_must_come_from_same_process(self):
        peer = wt.inspect_flclash()

        def restarted(*args, **kwargs):
            reply = self.request(*args, **kwargs)
            if self.writes and args[0] == 'GET':
                self.tasks.return_value['flclashcore.exe'] = {42}
            return reply

        self.http.side_effect = restarted
        with self.assertRaises(Problem):
            wt._switch_external(peer, False, lambda: None)
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])

    def test_lost_patch_reply_keeps_record_until_explicit_return(self):
        def lost(*args, **kwargs):
            reply = self.request(*args, **kwargs)
            if args[0] == 'PATCH':
                raise TimeoutError('fixture-key')
            return reply

        self.http.side_effect = lost
        with self.assertRaisesRegex(Problem, '记录已保留') as error:
            self.take()
        self.assertNotIn('fixture-key', str(error.exception))
        self.assertEqual(error.exception.health_state, 'capture_timeout')
        self.assertEqual(error.exception.recovery, 'handoff_pending')
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.assertTrue(self.journal.is_file())
        self.assertEqual(self.reg.read(), self.before)
        self.http.side_effect = self.request
        self.restore()
        self.assertFalse(self.journal.exists())
        self.assertIs(self.data['tun']['enable'], True)

    def test_owner_change_during_readback_keeps_journal_without_acquiring_proxy(self):
        def replaced(*args, **kwargs):
            reply = self.request(*args, **kwargs)
            if self.writes and args[0] == 'GET':
                self.owners.return_value[7890] = 42
            return reply

        self.http.side_effect = replaced
        with self.assertRaisesRegex(Problem, '记录已保留') as caught:
            self.take()
        self.assertEqual(caught.exception.health_state, 'external_owner')
        self.assertEqual(caught.exception.recovery, 'handoff_pending')
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.assertTrue(self.journal.is_file())
        self.assertFalse(self.backend.lease.path.exists())
        self.assertEqual(self.reg.read(), self.before)
        self.owners.return_value[7890] = self.pid
        self.http.side_effect = self.request
        self.restore()
        self.assertFalse(self.journal.exists())
        self.assertIs(self.data['tun']['enable'], True)

    def test_non_admin_capture_center_handoff_and_return(self):
        app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.root, app._capture_state = self.backend, None, self.inspect()
        app.local_task = ''
        app.runtime_busy = app.closing = False
        app._work, app._live, app._restore_blocked = Mock(), Mock(return_value=True), Mock(return_value=False)
        self.http.reset_mock()
        status = app.capture_status()
        self.assertTrue(status['can_handoff'])
        self.assertFalse(status['admin'])
        self.assertIn('控制器 9090（系统服务），TUN 开，代理端口 7890 已核实', status['summary'])
        self.assertNotIn('fixture-key', repr(status))
        app._capture_open, app.local_kind = True, ''
        app.backend.sources = SimpleNamespace(active=True)
        for attr in ('capture_detail', 'capture_hint', 'center_port_btn', 'keep_btn',
                     'handoff_btn', 'capture_refresh_btn', 'archive_btn'):
            setattr(app, attr, Mock())
        app.render_capture_center()
        app.handoff_btn.configure.assert_called_once_with(state='normal')
        app.keep_btn.configure.assert_called_once_with(state='normal')
        with patch.object(desktop.messagebox, 'askyesno', side_effect=[False, True]):
            app._capture_action('handoff')
            app._work.assert_not_called()
            app._capture_action('handoff')
        self.http.assert_not_called()
        self.assertEqual(app._work.call_args.args[0], 'handoff')
        live, _ = app._work.call_args.args[2]()
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.assertEqual((live.proxy, live.proxy_port, live.external.tun), ('ours', 17899, False))
        self.assertTrue(self.backend.lease.owns(17899))
        plan = json.loads(center.seal(self.journal.read_bytes(), decrypt=True))
        self.assertEqual(plan['lease'], live.lease)
        self.assertEqual(plan['identity'], live.external.identity)
        self.assertNotIn('fixture-key', repr(plan))
        self.assertIs(plan['tun'], True)
        with patch.object(app, '_capture_state', live), patch.object(app, '_handoff_pending', True, create=True):
            app.render_capture_center()
            app.keep_btn.set_text.assert_called_with('还给 FlClash')
            app.handoff_btn.configure.assert_called_with(state='disabled')
            self.assertIn('可继续使用', app.capture_status()['blocker'])
        with self.assertRaisesRegex(Problem, '还给 FlClash'):
            self.backend.core.capture.before_elevation()
        self.restore()
        self.assertEqual(self.writes, [{'tun': {'enable': False}}, {'tun': {'enable': True}}])
        self.assertEqual(self.http.call_args.args[0], 'GET')
        self.assertEqual(self.inspect(), app._capture_state)
        self.assertEqual(self.reg.read(), self.before)
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.backend.lease.path.exists())

    def test_new_pac_on_return_is_preserved_and_recheck_can_succeed(self):
        self.take()
        with patch.dict(self.reg.values, AutoConfigURL=['private-pac',1]):
            with self.assertRaises(Problem) as caught:
                self.restore()
            self.assertEqual(caught.exception.health_state, 'pac_active')
            self.assertNotIn('private-pac', str(caught.exception))
            self.assertEqual(self.reg.values['AutoConfigURL'], ['private-pac',1])
            self.assertTrue(self.journal.is_file())
            self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.restore()
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.reg.read(), self.before)

    def test_profile_change_prevents_restore_and_preserves_lease(self):
        self.take()
        with patch.dict(self.profile, currentProfileId=55), self.assertRaises(Problem) as caught:
            self.restore()
        self.assertEqual(caught.exception.health_state, 'external_owner')
        self.assertIn('原 FlClash 实例', str(caught.exception))
        self.assertTrue(self.journal.is_file())
        self.assertTrue(self.backend.lease.owns(17899))
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        self.restore()
        self.assertEqual(self.reg.read(), self.before)

    def tun_desktop(self):
        app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.root, app._capture_state = self.backend, None, self.inspect()
        app.runtime = self.backend.core.api.configs()
        app._strict_route = read_strict_route(self.backend.core.api, app.runtime)
        app._external_tun = True
        app.local_task = ''
        app.runtime_busy = app.closing = app.config_read_failed = app._home_failed_runtime = False
        app.downloading_update = app.updating = app.diagnostic_waiting = False
        app.inventory, app.app_routes = Mock(geo=None), Mock(writing=False)
        app._has_inventory_draft = app._has_domain_draft = Mock(return_value=False)
        app._commit_before_leaving = app._live = Mock(return_value=True)
        app.display, app._local_view, app.open_capture_center, app._work = Mock(), Mock(), Mock(), Mock()
        self.http.reset_mock()
        return app

    def test_uac_decision_opens_center_or_elevates_without_pausing_flclash(self):
        app = self.tun_desktop()
        with (patch.object(desktop.messagebox, 'askyesnocancel', side_effect=[None, False, True]) as dialog,
              patch.object(wt, 'request_restart', side_effect=Problem('取消授权')) as restart):
            app._tun_button()
            app.open_capture_center.assert_not_called()
            app._tun_button()
            app.open_capture_center.assert_called_once_with()
            app._work.assert_not_called()
            app._tun_button()
            self.assertIn('接管中心', dialog.call_args.args[1])
            self.assertEqual(dialog.call_args.kwargs['default'], 'cancel')
            self.assertEqual(app._work.call_args.args[0], 'elevate')
            self.http.assert_not_called()
            restart.assert_not_called()
            with self.assertRaisesRegex(Problem, '取消授权'):
                app._work.call_args.args[2]()
            restart.assert_called_once_with(False)
        self.assertEqual(self.reg.read(), self.before)
        self.assertFalse(self.writes or self.journal.exists())

    def test_uac_worker_rejects_changed_peer_or_new_pending_record(self):
        app = self.tun_desktop()
        with (patch.object(desktop.messagebox, 'askyesnocancel', return_value=True),
              patch.object(wt, 'request_restart') as restart):
            app._tun_button()
            authorize = app._work.call_args.args[2]
            with patch.dict(self.profile, currentProfileId=99), self.assertRaises(Problem):
                authorize()
            self.journal.write_bytes(b'another handoff')
            with self.assertRaisesRegex(Problem, '还给 FlClash'):
                authorize()
            restart.assert_not_called()
        self.assertFalse(self.writes)
        self.assertEqual(self.journal.read_bytes(), b'another handoff')

    def test_unverified_tun_and_proxy_offer_read_only_inspection(self):
        app = self.tun_desktop()
        app._capture_state = None
        with patch.object(desktop.messagebox, 'askyesno', return_value=True) as ask:
            app._tun_button()
            self.assertIn('接管中心', ask.call_args.args[1])
            app._proxy()
            self.assertIn('交给本软件', ask.call_args.args[1])
        self.assertEqual(app.open_capture_center.call_count, 2)
        self.http.assert_not_called()
        app._work.assert_not_called()

    def elevated_desktop(self):
        # Exercise LocalController's real ownership, permission and pending-record gates.
        self.admin.return_value = True
        self.created.side_effect = None
        self.created.return_value = 222
        self.image.return_value = self.root/'FlClashCore.exe'
        core = self.backend.core
        settings = Settings(api='http://127.0.0.1:1', secret='local-fixture')
        self.enterContext(patch.dict(engine.CONNECTIONS, {(settings.api, settings.secret): core}))
        core.api = engine.LocalController(settings)
        self.local_tun = False
        self.local_writes = []

        def request(method, path, **kwargs):
            self.assertEqual(path, '/configs')
            if method == 'PATCH':
                self.assertTrue(self.journal.is_file())
                self.assertIs(self.data['tun']['enable'], False)
                self.assertEqual(self.reg.values['ProxyEnable'], [0, 4])
                self.local_tun = kwargs['json']['tun']['enable']
                self.local_writes.append(self.local_tun)
            return Mock(json=Mock(return_value={'tun': {'enable': self.local_tun}}))

        core.api.request = Mock(side_effect=request)
        return self.tun_desktop()

    def test_elevated_confirmation_and_reversible_tun_without_wininet_lease(self):
        app = self.elevated_desktop()
        capture = self.backend.core.capture
        with patch.object(desktop.messagebox, 'askyesno', side_effect=[False, True]) as ask:
            app._tun_button()
            app._work.assert_not_called()
            app._tun_button()
        self.assertIn('严格路由', ask.call_args.args[1])
        self.http.assert_not_called()
        self.assertEqual(app._work.call_args.args[0], 'handoff')
        live, note = app._work.call_args.args[2]()
        self.assertIs(live.tun, True, note)
        self.assertIs(live.external.tun, False)
        self.assertEqual((live.proxy, live.lease), ('off', ''))
        self.assertEqual(self.local_writes, [True])
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        with self.assertRaises(Problem):
            self.restore()
        with self.assertRaisesRegex(Problem, '还给 FlClash'):
            self.backend.core.api.set_tun(True)
        self.assertTrue(self.journal.is_file())
        capture.port_only()
        with self.assertRaisesRegex(Problem, '还给 FlClash'):
            capture.before_elevation()
        self.restore()
        self.assertEqual(self.local_writes, [True, False])
        self.assertEqual(self.writes, [{'tun': {'enable': False}}, {'tun': {'enable': True}}])
        self.assertEqual(self.reg.read(), self.before)
        self.assertFalse(self.journal.exists())

    def test_failed_local_tun_rechecks_off_before_rollback(self):
        app = self.elevated_desktop()
        core = self.backend.core
        with patch.object(core.api, '_patch_checked', side_effect=OSError):
            with self.assertRaisesRegex(Problem, '已核对并恢复') as caught:
                center.handoff_tun(self.backend, app._capture_state, confirmed=True, strict_before=app._strict_route)
        self.assertEqual(caught.exception.recovery, 'restored')
        self.assertEqual(self.writes, [{'tun': {'enable': False}}, {'tun': {'enable': True}}])
        self.assertFalse(self.local_tun or self.journal.exists())
        self.assertEqual(self.reg.read(), self.before)

    def test_direct_tun_rejects_unconfirmed_stale_or_preexisting_handoff(self):
        app = self.elevated_desktop()
        state = app._capture_state
        with self.assertRaises(Problem):
            center.handoff_tun(self.backend, state, strict_before=app._strict_route)
        with self.assertRaises(Problem):
            center.handoff_tun(self.backend, state, confirmed=True,
                               strict_before=replace(app._strict_route, guard='other-route'))
        self.assertFalse(self.writes or self.journal.exists())
        self.take()
        self.backend.release_proxy()
        with self.assertRaises(Problem):
            center.handoff_tun(self.backend, self.inspect(), confirmed=True, strict_before=app._strict_route)
        self.assertFalse(self.local_writes)
        self.assertTrue(self.journal.exists())
        self.restore()

    def test_replacement_journal_before_local_tun_write_never_authorizes(self):
        app = self.elevated_desktop()
        core = self.backend.core
        write = core.api.set_tun

        def replaced(enabled):
            self.journal.write_bytes(b'foreign')
            return write(enabled)

        with patch.object(core.api, 'set_tun', side_effect=replaced), self.assertRaisesRegex(Problem, '记录已保留'):
            center.handoff_tun(self.backend, app._capture_state, confirmed=True, strict_before=app._strict_route)
        self.assertEqual(self.journal.read_bytes(), b'foreign')
        self.assertFalse(self.local_writes)
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        with self.assertRaisesRegex(Problem, '还给 FlClash'):
            write(True)

    def test_lost_local_tun_reply_never_restores_over_active_tun(self):
        app = self.elevated_desktop()
        core = self.backend.core
        write = core.api._patch_checked

        def lost(*args):
            write(*args)
            raise TimeoutError

        with patch.object(core.api, '_patch_checked', side_effect=lost):
            with self.assertRaisesRegex(Problem, '记录已保留'):
                center.handoff_tun(self.backend, app._capture_state, confirmed=True, strict_before=app._strict_route)
        self.assertEqual(self.local_writes, [True])
        self.assertTrue(self.journal.exists())
        self.assertEqual(self.writes, [{'tun': {'enable': False}}])
        core.capture.port_only()
        self.restore()
        self.assertTrue(self.data['tun']['enable'])

    def test_port_hint_only_probes_from_capture_worker_and_only_names_verified_ports(self):
        core = self.backend.core
        app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app._work = self.backend, Mock()
        app.local_task = ''
        app.runtime_busy = app.closing = False
        ports = range(17890, 17894)
        self.owners.return_value.update(dict.fromkeys(ports, self.pid))
        app._inspect_capture()
        self.owners.assert_not_called()
        self.tasks.assert_not_called()
        self.assertEqual(app._work.call_args.args[0], 'capture_check')
        inspect_worker = app._work.call_args.args[2]
        inspect_worker()
        for text in ('主端口 17899 已就绪', '系统代理或 TUN', '17890–17893', 'FlClash 占用', '退出 FlClash 后重连'):
            self.assertIn(text, core.dedicated_hint)
        self.take()
        inspect_worker()
        self.assertIn('还给 FlClash', core.dedicated_hint)
        self.restore()
        self.owners.return_value[17891] = 42
        inspect_worker()
        self.assertIn('17890', core.dedicated_hint)
        self.assertNotIn('17891', core.dedicated_hint)
        self.assertNotIn('17890–17893', core.dedicated_hint)
        self.owners.return_value[9090] = 42
        inspect_worker()
        self.assertNotIn('FlClash', core.dedicated_hint)
        core.listeners = [{'port': port} for port in ports]
        inspect_worker()
        self.assertFalse(core.dedicated_hint)

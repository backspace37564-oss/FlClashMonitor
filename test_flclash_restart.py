"""Offline tests of native action selection, verified shutdown and controller handoff."""
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import quote, urlsplit
import ctypes
import json
import os
import socket
import struct
import time

import flclash_setup as setup
import flclash_tray as tray
import main
import monitor
import subscription_strip
import test_profile_switch_boundary as ui
import windows_listeners as listeners


EXE = Path("client-fixture", "FlClash.exe").resolve()
PID = 456
GROUP = ui.GROUP
MENU = ("显示", "启动\tCtrl+S", "复制", "", "退出\tShift+Q")


class NativeClient(TestCase):
    def setUp(self):
        self.enterContext(patch.object(setup, "_client_listeners", return_value={}))

    def test_supported_labels_and_accelerators_are_exact(self):
        self.assertEqual(tray.menu_action(MENU, "exit"), 4)
        for show, start, stop, leave in tray._LABELS:
            self.assertEqual(tray.menu_action([show, start, "", leave], "start"), 1)
            self.assertEqual(tray.menu_action([show, stop, "", leave], "start"), -1)
        for bad in [("显示", "启动", "", "退出登录"), ("显示", "启动", "退出", "退出"),
                    ("显示", "启动", "", "Exit"), ("退出",), ("显示", "启动", "暂停", "退出")]:
            self.assertIsNone(tray.menu_action(bad, "exit"))
        self.assertIsNone(tray.menu_action(MENU, "stop"))

    def test_accessible_menu_child_has_windows_variant_layout(self):
        if ctypes.sizeof(ctypes.c_long) != 4:
            self.skipTest("requires native Windows ABI")
        child = tray._Child(vt=3, value=5)
        self.assertEqual(ctypes.sizeof(child), 24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16)
        self.assertEqual((child.vt, child.value, tray._Child.value.offset), (3, 5, 8))

    def test_frontend_exit_alone_does_not_release_occupied_core_ports(self):
        with patch.object(setup, "_listener_owners", side_effect=[{9012: PID}, {9012: PID}, {}]) as read, \
                patch("time.sleep"):
            setup._wait_ports_released({9012: PID}, Mock())
            self.assertEqual(read.call_count, 3)
        for owners in (None, {9012: PID}, {9012: 123}):
            with patch.object(setup, "_listener_owners", return_value=owners), \
                    patch("time.monotonic", side_effect=[0., 9.]), self.assertRaises(setup.ClientExited):
                setup._wait_ports_released({9012: PID}, Mock())

    def test_shared_lan_and_dual_stack_bindings_are_only_for_client_observation(self):
        port = socket.htons(7890)
        one = struct.pack("<I", 1)
        v4 = one + struct.pack("<I4sIIII", 2, bytes(4), port, 0, 0, PID)
        v6 = one + struct.pack("<16sII16sIIII", bytes(15) + b"\1", 0, port, bytes(16), 0, 0, 2, PID)
        rows4 = listeners._rows(v4, socket.AF_INET, {7890})
        rows6 = listeners._rows(v6, socket.AF_INET6, {7890})
        self.assertEqual(rows4, [(bytes(4), 7890, PID)])
        self.assertEqual(rows6, [(bytes(15) + b"\1", 7890, PID)])
        self.assertIsNone(listeners._rows(v6[:-1], socket.AF_INET6, {7890}))
        with patch.object(listeners, "_table", side_effect=[rows4, rows6, rows4]):
            self.assertEqual(listeners.client_owners({7890}), {7890: PID})
            self.assertEqual(listeners.loopback_owners({7890}), {7890: None})
        for addr, pid in ((bytes(16), PID + 1), (b"\x01" * 16, PID)):
            with patch.object(listeners, "_table", side_effect=[rows4, [(addr, 7890, pid)]]):
                self.assertIsNone(listeners.client_owners({7890})[7890])

    def test_only_ipv6_can_answer_proxy_probe_without_changing_other_checks(self):
        with patch("socket.create_connection", side_effect=[OSError(), Mock(__enter__=Mock(), __exit__=Mock())]):
            self.assertTrue(setup.port_listening(1234, allow_ipv6=True))
        with patch("socket.create_connection", side_effect=OSError()) as create:
            self.assertFalse(setup.port_listening(1234))
        create.assert_called_once()

    def native(self):
        api = self.enterContext(patch.object(tray, "_Windows")).return_value
        api.windows.side_effect = lambda _p, kind, *a: [] if kind == "#32768" else [(11, 22)]
        api.popup.return_value = 33
        api.read.return_value = (44, 4, MENU)
        invoke = self.enterContext(patch.object(tray, "_invoke", side_effect=lambda _, __, guard: guard()))
        return api, invoke

    def test_only_matched_native_popup_is_ever_invoked(self):
        api, invoke = self.native()
        self.assertEqual(tray.request(PID, EXE, "exit", lambda pid: EXE), "sent")
        api.post.assert_called_once_with(11, 0x401, 1, 0x205)
        self.assertEqual(invoke.call_args.args[:2], (33, 4))
        self.assertEqual(api.read.call_count, 2)

    def test_delayed_native_menu_after_cancel_is_dismissed_not_invoked(self):
        api, invoke = self.native()
        cancel = Event()
        api.post.side_effect = lambda *args: cancel.set() or True
        api.popup.side_effect = [None, 33, 33]
        with patch("time.sleep"):
            self.assertEqual(tray.request(PID, EXE, "start", lambda _: EXE,
                                          valid=lambda: not cancel.is_set()), "unavailable")
        invoke.assert_not_called()
        self.assertEqual(api.post.call_args.args, (11, 0x1F, 0, 0))

    def test_unknown_ack_after_native_commit_never_invokes_a_second_action(self):
        def no_ack(popup, position, commit):
            self.assertTrue(commit())
            return False
        with patch.object(tray, "_invoke_accessible", side_effect=no_ack):
            self.assertIsNone(tray._invoke(33, 4, lambda: True))
        api, invoke = self.native()
        invoke.side_effect = lambda *_: None
        self.assertEqual(tray.request(PID, EXE, "start", lambda _: EXE), "uncertain")
        api.post.assert_called_once_with(11, 0x401, 1, 0x205)

    def test_pid_reuse_window_replacement_and_preexisting_menu(self):
        api, invoke = self.native()
        self.assertEqual(tray.request(PID, EXE, "exit", lambda _: None), "denied")
        api.windows.side_effect = [[(11, 22)], [(14, 22)]]
        self.assertEqual(tray.request(PID, EXE, "exit", lambda _: EXE), "denied")
        api.windows.side_effect = [[(11, 22)], [(11, 22)], [(33, 22)]]
        self.assertEqual(tray.request(PID, EXE, "exit", lambda _: EXE), "busy")
        api.post.assert_not_called()
        invoke.assert_not_called()

    def test_menu_changed_between_read_and_action_is_rejected(self):
        api, invoke = self.native()
        api.read.side_effect = [(44, 4, MENU), (55, 4, MENU)]
        self.assertEqual(tray.request(PID, EXE, "exit", lambda _: EXE), "unavailable")
        invoke.assert_called_once()
        self.assertEqual(api.post.call_args.args, (11, 0x1F, 0, 0))

    def test_running_client_is_not_toggled_off(self):
        api, invoke = self.native()
        api.read.return_value = (44, -1, ("显示", "暂停", "", "退出"))
        self.assertEqual(tray.request(PID, EXE, "start", lambda _: EXE), "running")
        invoke.assert_not_called()

    def test_tun_status_never_executes_the_start_or_stop_command(self):
        api, invoke = self.native()
        api.read.return_value = (44, 1, MENU)
        self.assertEqual(tray.request(PID, EXE, "status", lambda _: EXE), "stopped")
        api.read.return_value = (44, -1, ("显示", "暂停", "", "退出"))
        self.assertEqual(tray.request(PID, EXE, "status", lambda _: EXE), "running")
        invoke.assert_not_called()

    def test_no_arbitrary_process_and_no_force_kill(self):
        with patch.object(setup, "_tasklist_pids") as rows, patch.object(setup, "_process_path") as image, \
                patch.object(tray, "request") as request, patch("subprocess.run") as run:
            rows.return_value = {"flclashcore.exe": {1234}}
            self.assertFalse(setup.stop_flclash(EXE))
            for pids, path in (({PID, 98}, EXE), ({PID}, None), ({PID}, EXE.parent.parent / EXE.name)):
                rows.return_value = {"flclash.exe": pids}
                image.return_value = path
                with self.assertRaises(setup.SetupError):
                    setup.stop_flclash(EXE)
            run.assert_not_called()
            request.assert_not_called()

    def test_access_denied_is_never_interpreted_as_process_exit(self):
        with patch.object(ctypes, "WinDLL", create=True) as lib, \
                patch.object(ctypes, "get_last_error", return_value=5, create=True) as err:
            lib.return_value.OpenProcess.return_value = None
            with patch.object(setup, "_only_client", return_value=PID), patch.object(tray, "request") as request:
                with self.assertRaises(setup.SetupError):
                    setup.stop_flclash(EXE)
                request.assert_not_called()
            err.return_value = 87
            with setup._observe_process(PID) as alive:
                self.assertFalse(alive())
            lib.return_value.OpenProcess.return_value = 1234
            lib.return_value.WaitForSingleObject.return_value = 0xFFFFFFFF
            with self.assertRaises(setup.SetupError), setup._observe_process(PID) as alive:
                alive()
            lib.return_value.CloseHandle.assert_called_once_with(1234)

    def test_closing_to_tray_requires_real_exit_and_does_not_force_any_process(self):
        progress = Mock()
        with patch.object(setup, "_only_client", return_value=PID), \
                patch.object(setup, "_observe_process", return_value=nullcontext(lambda: True)), \
                patch.object(tray, "request", side_effect=["unavailable", "sent"]) as request, \
                patch("time.monotonic", side_effect=[0, 6, 31]), patch("time.sleep"), \
                patch("subprocess.run") as run, self.assertRaisesRegex(setup.SetupError, "未退出"):
            setup.stop_flclash(EXE, Event(), progress)
        run.assert_not_called()
        self.assertIn("退出", progress.call_args.args[0])
        self.assertEqual([call.args[2] for call in request.call_args_list], ["exit", "close"])

    def test_exit_after_cancel_is_observed_for_relaunch(self):
        cancel = Event()
        with patch.object(setup, "_only_client", return_value=PID), \
                patch.object(setup, "_observe_process", return_value=nullcontext(Mock(side_effect=[True, False]))), \
                patch.object(tray, "request", side_effect=lambda *a, **kw: cancel.set() or "sent"), \
                patch("time.sleep"):
            self.assertTrue(setup.stop_flclash(EXE, cancel))

    def test_close_to_tray_fallback_tracks_late_exit_even_after_cancel(self):
        for cancel_at in (.1, .49, .6, 2.):
            with self.subTest(cancel_at=cancel_at):
                clock = [0.]
                cancel = Event()

                def advance(seconds):
                    clock[0] += seconds
                    if clock[0] >= cancel_at:
                        cancel.set()

                with patch.object(tray, "request", side_effect=["unavailable", "sent"]) as request, \
                        patch.object(setup, "_only_client", return_value=PID), \
                        patch.object(setup, "_observe_process", return_value=nullcontext(lambda: clock[0] < 2.5)), \
                        patch("time.monotonic", side_effect=lambda: clock[0]), patch("time.sleep", side_effect=advance):
                    self.assertTrue(setup.stop_flclash(EXE, cancel))
                self.assertTrue(cancel.is_set())
                self.assertGreaterEqual(clock[0], 2.5)
                self.assertEqual([c.args[2] for c in request.call_args_list], ["exit", "close"])


    def test_real_file_lock_retry_and_cancellation_in_disposable_directory(self):
        import msvcrt
        with TemporaryDirectory() as folder:
            path = Path(folder)
            with setup.offline_lock(path):
                with self.assertRaises(BlockingIOError), setup.offline_lock(path):
                    self.fail("the other owner was bypassed")
            cancel = Event()
            with patch.object(msvcrt, "locking", side_effect=[OSError(), None, None]) as lock, \
                    patch("time.sleep"), setup.offline_lock(path, wait=4, cancel=cancel):
                self.assertEqual(lock.call_count, 2)
            self.assertEqual(lock.call_count, 3)
            cancel.set()
            with self.assertRaises(InterruptedError), setup.offline_lock(path, wait=4, cancel=cancel):
                self.fail("a cancelled request got the write lock")


class StartClient(TestCase):
    def setUp(self):
        self.launch = setup.ClientStart(EXE, PID, time.monotonic() - 5)
        self.progress, self.cancel = Mock(), Event()
        self.api = Mock()
        self.api.s = setup.Settings()
        owners = {setup.local_controller_port(self.api.s.api): PID + 1, 7890: PID + 1}
        self.owners = self.enterContext(patch.object(setup, "_listener_owners", return_value=owners))
        self.api.configs.return_value = {"mixed-port": 7890}
        self.path = self.enterContext(patch.object(setup, "_process_path", return_value=EXE))
        self.listener = self.enterContext(patch.object(setup, "port_listening", return_value=False))
        self.tray = self.enterContext(patch.object(tray, "request", return_value="sent"))

    def test_start_is_sent_once_only_then_verified_by_readback(self):
        for _ in range(3):
            with self.assertRaises(setup.SetupError):
                self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.listener.return_value = True
        self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.tray.assert_called_once()
        self.assertEqual(self.tray.call_args.args[:3], (PID, EXE, "start"))

    def test_cold_controller_can_be_started_before_it_has_any_http_endpoint(self):
        def discover(*_a, **_kw):
            if not self.tray.called:
                raise setup.SetupError("cold")
            return self.api.s.api, self.api.s.secret, (7890,)

        with patch.object(setup, "discovery_endpoints", side_effect=discover), \
                patch.object(setup, "current_profile_id", return_value=41), \
                patch.object(setup, "Controller", return_value=self.api), \
                patch.object(self.cancel, "wait", return_value=False):
            self.listener.return_value = True
            self.api.proxies.return_value = {"group": {"type": "Selector", "all": ["A"]}}
            self.assertIn("group", setup.wait_reconnect(Path("."), 41, self.launch, self.cancel,
                                                        self.progress, timeout=1)[2])
        self.tray.assert_called_once()

    def test_six_route_verification_can_wake_the_client_on_cold_boot(self):
        with patch.object(setup, "verify_live", side_effect=[setup.SetupError("cold"), "verified"]), \
                patch.object(setup, "current_profile_id", return_value=41), \
                patch.object(self.cancel, "wait", return_value=False):
            result = setup.wait_verify(Path("."), self.cancel, self.progress,
                                       wake=lambda: self.launch.wake(Path("."), 41, self.cancel, self.progress))
        self.assertEqual(result, "verified")
        self.tray.assert_called_once()

    def test_changed_profile_cannot_trigger_start(self):
        with patch.object(setup, "current_profile_id", return_value=99), self.assertRaises(setup.ClientChanged):
            self.launch.wake(Path("."), 41, self.cancel, self.progress)
        self.tray.assert_not_called()

    def test_other_clients_open_proxy_port_is_not_connection_proof(self):
        self.listener.return_value = True
        self.owners.return_value = {setup.local_controller_port(self.api.s.api): PID, 7890: PID + 1}
        with self.assertRaisesRegex(setup.SetupError, "同一进程"):
            self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.tray.assert_not_called()

    def test_owner_query_failure_or_closed_secondary_port_is_not_success(self):
        self.api.configs.return_value = {"mixed-port": 7890, "socks-port": 7891}
        self.listener.side_effect = lambda p, **_: p == 7890
        control = setup.local_controller_port(self.api.s.api)
        for unknown in ({}, None, {control: None, 7890: PID}, {control: PID, 7891: PID, 7890: PID + 1}):
            self.owners.return_value = unknown
            with self.assertRaises(setup.SetupError):
                self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.assertFalse(self.launch.listening)
        self.tray.assert_not_called()

    def test_tun_only_rechecks_status_after_start_without_toggling_twice(self):
        self.api.configs.return_value = {"mixed-port": 0, "tun": {"enable": True}}
        self.tray.side_effect = ["sent", "running"]
        with self.assertRaisesRegex(setup.SetupError, "TUN"):
            self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.launch.next_check = 0
        self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.assertTrue(self.launch.listening)
        self.assertEqual([c.args[2] for c in self.tray.call_args_list], ["start", "status"])

    def test_native_timeout_is_not_permission_for_another_toggle(self):
        self.api.configs.return_value = {"tun": {"enable": True}}
        self.tray.side_effect = ["uncertain", "stopped", "busy", "stopped", "stopped"]
        for _ in range(5):
            self.launch.next_check = 0
            with self.assertRaises(setup.SetupError):
                self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.assertFalse(self.launch.listening)
        self.assertEqual([c.args[2] for c in self.tray.call_args_list], ["start"] + ["status"] * 4)

    def test_already_listening_or_cancelled_or_replaced_never_receives_start(self):
        self.listener.return_value = True
        self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.path.return_value = None
        with self.assertRaises(setup.SetupError):
            self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.cancel.set()
        with self.assertRaises(InterruptedError):
            self.launch.ensure_running(self.api, self.cancel, self.progress)
        self.tray.assert_not_called()

    def test_normal_restored_config_is_verified_without_six_custom_listeners(self):
        data = {"A": {"type": "Vless"}, "原始策略组": {"type": "Selector", "now": "A", "all": ["A"]}}
        self.api.proxies.return_value = data
        current = (self.api.s.api, self.api.s.secret, (7890,))
        with patch.object(setup, "discovery_endpoints", return_value=current), \
                patch.object(setup, "Controller", return_value=self.api), \
                patch.object(setup, "current_profile_id", return_value=41) as identity, \
                patch.object(setup, "verify_live") as six:
            self.listener.return_value = True
            self.assertEqual(setup.wait_reconnect(Path("."), 41, self.launch, self.cancel,
                                                  self.progress, timeout=0), (*current[:2], data))
            six.assert_not_called()
            self.api.proxies.return_value = {}
            with self.assertRaisesRegex(setup.SetupError, "重连"):
                setup.wait_reconnect(Path("."), 41, self.launch, self.cancel, self.progress, timeout=0)
            identity.return_value = 42
            with self.assertRaisesRegex(setup.ClientChanged, "主订阅"):
                setup.wait_reconnect(Path("."), 41, self.launch, self.cancel, self.progress, timeout=0)

    def test_controller_rotation_between_discovery_and_confirmation_cannot_start(self):
        with patch.object(setup, "discovery_endpoints", return_value=(self.api.s.api, "rotated", (7890,))), \
                patch.object(setup, "current_profile_id", return_value=41), self.assertRaises(setup.ClientChanged):
            self.launch.confirm(Path("."), self.api, 41, self.cancel, self.progress)
        self.api.configs.assert_not_called()
        self.tray.assert_not_called()

    def test_duplicate_launch_and_substitution_are_blocked(self):
        with TemporaryDirectory() as folder:
            exe = Path(folder) / "FlClash.exe"
            exe.touch()
            with patch.object(setup, "_only_client", return_value=PID) as current, \
                    patch("subprocess.Popen") as popen:
                self.assertEqual(setup.start_flclash(exe).pid, PID)
                popen.assert_not_called()
                current.return_value = None
                popen.return_value.pid = PID
                self.assertEqual(setup.start_flclash(exe).pid, PID)
                popen.assert_called_once_with([str(exe.resolve())], cwd=exe.resolve().parent, close_fds=True)
                with self.assertRaises(setup.SetupError):
                    setup.start_flclash(exe.with_name("Other.exe"))


@skipUnless(os.name == "nt", "Windows listener PID and image checks")
class LoopbackReconnect(TestCase):
    """Exercise the Windows handles, files, real HTTP and provider URLs without starting any client."""
    def setUp(self):
        root = self.root = Path(self.enterContext(TemporaryDirectory()))
        (root / "profiles").mkdir()
        (root / "profiles/41.yaml").write_text("proxies: []", encoding="utf-8")
        mixed = self.enterContext(socket.socket())
        mixed.bind(("127.0.0.1", 0))
        mixed.listen(4)
        proxy_port = mixed.getsockname()[1]
        name, source = "东京 #2", "附加 A"
        self.path = f"/providers/proxies/{quote(source, safe='')}/{quote(name, safe='')}/healthcheck"
        self.requests = []
        self.on_read = lambda: None
        case = self

        class HTTP(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                code = 200
                path = urlsplit(self.path).path
                case.requests.append(path)
                if self.headers.get("Authorization") != "Bearer fixture":
                    code, data = 401, {}
                elif path == "/configs":
                    data = {"mode": "rule", "mixed-port": proxy_port}
                elif path == "/proxies":
                    case.on_read()
                    data = {"proxies": {GROUP: {"type": "Selector", "all": [name], "now": name}}}
                elif path == "/providers/proxies":
                    data = {"providers": {source: {"vehicleType": "File",
                                                   "proxies": [{"name": name, "type": "Ssh"}]}}}
                elif path == case.path and case.requests.count(path) > 1:
                    data = {"delay": 83}
                else:
                    code, data = 404, {}
                content = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), HTTP))
        runner = Thread(target=server.serve_forever, args=(.03,), daemon=True)
        runner.start()
        self.addCleanup(runner.join, 3)
        self.addCleanup(server.shutdown)
        self.address = f"127.0.0.1:{server.server_port}"
        (root / "config.yaml").write_text(f"external-controller: {self.address}\nsecret: fixture\n"
                                          f"mixed-port: {proxy_port}\n", encoding="utf-8")
        self.prefs = dict(currentProfileId=41, patchClashConfig={
            "external-controller": self.address, "secret": "fixture", "mixed-port": proxy_port})
        self.write_profile(41)
        self.client = setup.ClientStart(setup._process_path(os.getpid()), os.getpid(), time.monotonic() - 5)
        self.assertIsNotNone(self.client.executable)
        self.tray = self.enterContext(patch.object(tray, "request", side_effect=AssertionError("no tray")))

    def write_profile(self, value):
        self.prefs["currentProfileId"] = value
        (self.root / "shared_preferences.json").write_text(
            json.dumps({"flutter.config": json.dumps(self.prefs)}), encoding="utf-8")

    def test_real_windows_owner_discovery_and_file_provider_probe(self):
        with setup._observe_process(os.getpid()) as alive:
            self.assertTrue(alive())
            api, secret, data = setup.wait_reconnect(self.root, 41, self.client, Event(), Mock(), timeout=0)
        self.assertTrue(self.client.listening)
        self.assertEqual((api, secret), ("http://" + self.address, "fixture"))
        self.assertEqual(self.requests, ["/configs", "/proxies", "/providers/proxies"])
        controller = monitor.Controller(monitor.Settings(api=api, secret=secret))
        monitor.bind_probe_snapshot(controller, data)
        node = data[GROUP]["now"]
        with self.assertRaises(monitor.ProbeScopeChanged):
            controller.delay(node)
        self.assertEqual(controller.delay(node), 83)
        self.assertEqual(self.requests[-2:], [self.path, self.path])
        self.tray.assert_not_called()

    def test_real_profile_change_during_http_cannot_return_a_false_reconnection(self):
        self.on_read = lambda: self.write_profile(42)
        with self.assertRaises(setup.SetupError):
            setup.wait_reconnect(self.root, 41, self.client, Event(), Mock(), timeout=0)
        self.assertIn("/proxies", self.requests)
        self.tray.assert_not_called()


class MonitorLifecycle(TestCase):
    def setUp(self):
        harness = self.ui = ui.ProfileSwitchBoundary()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        a = self.app = harness.app
        a.fields = {"secret": Mock(), "api": Mock()}
        a.fields["secret"].get.return_value, a.fields["api"].get.return_value = a.s.secret, a.s.api
        a.updating, a.form_timer = False, None
        a.setup_button, a.restore_button, a.restart_client_btn = Mock(), Mock(), Mock()
        a._reset_connection, a._conceal_secret = Mock(), Mock()
        a._refresh_domestic_probe_vars, a._set_diagnostic_selection_enabled = Mock(), Mock()
        a._invalidate_evidence, a.refresh_runtime = Mock(), Mock()
        a.save = Mock(return_value=True)
        a._route_domain_updates = Mock(return_value={})
        self.flow = []
        def stage(key, result):
            return Mock(side_effect=lambda *_a, **_kw: self.flow.append(key) or result)
        stubs = {
            "find_root": Mock(return_value=Path(".")), "find_executable": Mock(return_value=EXE),
            "current_profile_id": Mock(return_value=41), "check_current_profile": Mock(return_value=(41,)),
            "stop_flclash": stage("exit", True), "offline_lock": stage("lock", nullcontext()),
            "change_override": stage("write", True), "start_flclash": stage("start", Mock()),
            "wait_reconnect": stage("verify", (a.s.api, a.s.secret, self.ui.rows)),
        }
        self.stubs = stubs
        self.enterContext(patch.multiple(main, **stubs))
        for method in ("showwarning", "showinfo"):
            self.enterContext(patch.object(main.messagebox, method))

    def test_one_confirmation_restores_restarts_and_reconnects(self):
        a = self.app
        settings = a.s
        a.configure_override(restore=True)
        self.ui.complete()
        self.assertEqual(self.flow, ["exit", "lock", "write", "start", "verify"])
        self.ui.confirm.assert_called_once()
        self.assertIsNone(a.override_cancel)
        self.assertIs(a.s, settings)
        self.assertEqual(a.next_node_sync, 0)
        self.assertTrue(a._profile_confirming)
        a.refresh_runtime.assert_called_once()
        self.assertFalse(a.save.call_args.kwargs["domestic_rules_verified"])

    @skipUnless(os.name == "nt", "FlClash Windows file lock")
    def test_replacing_extra_waits_for_its_nodes_then_rebinds_without_a_second_confirmation(self):
        """Exercise real SQLite, override, byte lock, hydration guard, retry and bind receipt."""
        import classic_multisub as multi
        import test_classic_multisub as files
        import requests

        store = files.ClassicStoreFixture()
        self.addCleanup(store.doCleanups)
        store.setUp()
        store.apply((files.EXTRA,), keep=False)
        plan = store.state().make_plan((files.AMAZON,), keep_private=False)
        a = self.app
        a.active_page = 6
        a._subscription_identity, a._hydration = files.MAIN, multi.HydrationGuard()
        a._reset_connection = main.App._reset_connection.__get__(a)
        a._show_connection_reset = Mock()
        a._refresh_group_timing, a.mode_seg, a.group = Mock(), Mock(), MagicMock()
        a.bind_source = ""
        a.data[files.OTHER] = dict(type="Selector", now=ui.NODE, all=[ui.NODE])
        a.route_results[GROUP] = monitor.GroupCheckResult(GROUP, ui.NODE, {}, None, "巡检异常")
        a.route_next_due[GROUP] = time.monotonic() + 3600
        old = a.generation
        self.stubs["find_root"].return_value = store.root
        self.stubs["check_current_profile"].side_effect = setup.check_current_profile
        self.stubs["offline_lock"].side_effect = setup.offline_lock
        self.stubs["change_override"].side_effect = setup.change_override
        client = Mock()
        node = "东京 0"
        def rows():
            result = dict(self.ui.rows)
            for group in [g for _, g, _ in setup.ROUTES] + [files.OTHER]:
                result[group] = dict(type="Selector", now=ui.NODE, all=[ui.NODE])
            if store.live["AMAZON"]["proxies"]:
                result[node] = monitor._ProviderNode({"type": "Trojan", "provider-name": "AMAZON"})
                result[GROUP]["all"].append(node)
            return result

        def restart(exe):
            store.start_runtime(multi.extract_multisub_marker(store.source()))
            store.publish_listeners(a.s)
            setup.port_listening.return_value = True
            store.api.proxies.side_effect = rows
            def reload(*args, **kwargs):
                if store.api.request.call_count == 1:
                    raise requests.Timeout("fixture")
                store.reload(*args, **kwargs)
            store.api.request.side_effect = reload
            return client

        self.stubs["start_flclash"].side_effect = restart
        with patch.object(main, "Controller", side_effect=lambda s: store.api), \
                patch.object(setup, "Controller", side_effect=lambda s: store.api), \
                patch.object(main, "verify_applied_routes") as rules:
            a.apply_classic_multisub(plan)
            self.ui.complete()
        self.assertIn(node, a.data, a.display.call_args)
        self.assertEqual(store.state().extra_profile_ids, (files.AMAZON,))
        self.assertEqual(len(store.live["AMAZON"]["proxies"]), 10)
        self.assertEqual(store.api.request.call_count, 2)
        self.assertGreaterEqual(client.confirm.call_count, 4)
        rules.assert_called_once()
        self.ui.confirm.assert_called_once()
        for name in ("stop_flclash", "change_override", "start_flclash"):
            self.stubs[name].assert_called_once()
        self.assertGreater(a.generation, old)
        self.assertEqual(a.route_results[GROUP], monitor.GroupCheckResult(GROUP, ui.NODE, {}, None, ""))
        self.assertEqual(a.route_next_due[GROUP], 0)
        self.assertEqual(a.next_node_sync, 0)
        self.assertFalse(a.connection_stale)
        self.assertIsNone(a.override_cancel)
        self.assertIn("附加订阅已更新", a.display.call_args.args[0])
        a.select_page.assert_not_called()
        main.messagebox.showinfo.assert_not_called()

    def test_subscription_page_relays_progress_and_cancel_only_to_current_operation(self):
        pane = object.__new__(subscription_strip.ClassicSources)
        pane.app = a = self.app
        pane.multisub_panel, pane.multisub_summary, pane.cancel_wait = Mock(), Mock(), Mock()
        pane._draft_edits, pane._show_multisub, pane.refresh = Mock(), Mock(), Mock()
        token = a.override_cancel = Event()
        a._client_progress = "正在核对"
        pane._watch_override()
        pending = pane.multisub_panel.after.call_args.args[1]
        a._handle_event(("override_progress", "等待代理端口"))
        pending()
        pane.multisub_summary.configure.assert_called_with(text="等待代理端口")
        pane._cancel_wait()
        self.assertTrue(token.is_set())
        a.override_cancel = Event()
        pane._cancel_wait()
        self.assertFalse(a.override_cancel.is_set())
        pending()
        pane.refresh.assert_called_once()
        pane.cancel_wait.pack_forget.assert_called_once()
        self.assertIsNone(pane._waiting_for)

    def test_restart_only_never_touches_rules_or_manual_policy(self):
        a = self.app
        a.restart_client()
        self.ui.complete()
        self.assertEqual(self.flow, ["exit", "start", "verify"])
        self.assertEqual(set(a.save.call_args.kwargs), {"api", "secret"})
        self.stubs["change_override"].assert_not_called()
        self.stubs["check_current_profile"].assert_not_called()
        self.assertIsNone(a.override_cancel)

    def test_old_socket_cannot_hold_new_worker_or_release_it_with_late_done(self):
        a = self.app
        old = a.generation
        a.busy, a.active_worker_generation, a.last_launch_kind = True, old, "measure"
        a._home_measuring = "google"
        a.pending = ("measure", None, old)
        a.restart_client()
        self.assertFalse(a.busy)
        self.assertIsNone(a.pending)
        self.assertFalse(a._home_measuring)
        self.ui.complete()
        a.busy, a.active_worker_generation = True, a.generation
        a.accept(("done", old))
        self.assertTrue(a.busy)
        self.assertEqual(a.active_worker_generation, a.generation)

    def test_stale_additional_subscription_preview_does_not_quit_the_wrong_primary(self):
        from classic_multisub import MultiSubPlan, ClassicProfile
        plan = MultiSubPlan((88,), revision=(ClassicProfile(41, "Main", 8, True, b"x"), (), ()))
        a = self.app
        self.stubs["check_current_profile"].return_value = (42,)
        with patch.object(main, "require_other_group"):
            a.configure_override(multisub=plan)
            self.ui.complete()
        self.assertEqual(self.flow, [])
        self.assertIn("主订阅", a.display.call_args.args[0])
        self.assertIsNone(a.override_cancel)

    def test_failed_lock_restores_client_once_and_retires_old_snapshot(self):
        self.stubs["offline_lock"].side_effect = BlockingIOError
        self.app.configure_override(restore=True)
        self.ui.complete()
        self.assertEqual(self.flow, ["exit", "start"])
        self.app._reset_connection.assert_called_once()
        self.assertIn("占用", self.app.display.call_args.args[0])

    def test_stop_detecting_lingering_core_still_reopens_client_without_writing(self):
        self.stubs["stop_flclash"].side_effect = setup.ClientExited("旧核心未退出")
        self.app.configure_override(restore=True)
        self.ui.complete()
        self.stubs["start_flclash"].assert_called_once()
        self.stubs["change_override"].assert_not_called()
        self.assertIn("旧核心未退出", self.app.display.call_args.args[0])

    def test_manual_restart_cancel_after_exit_recovers_the_proxy_without_a_second_shutdown(self):
        client = Mock()
        self.stubs["start_flclash"].side_effect = None
        self.stubs["start_flclash"].return_value = client
        self.stubs["stop_flclash"].side_effect = lambda _e, token, _p: token.set() or True
        self.app.restart_client()
        self.ui.complete()
        self.stubs["start_flclash"].assert_called_once()
        self.stubs["stop_flclash"].assert_called_once()
        client.recover.assert_called_once()
        self.stubs["change_override"].assert_not_called()


    def test_cancel_after_quit_restarts_without_writing(self):
        def stop(_exe, token, _progress):
            token.set()
            return True
        self.stubs["stop_flclash"].side_effect = stop
        self.app.configure_override(restore=True)
        self.ui.complete()
        self.stubs["change_override"].assert_not_called()
        self.stubs["start_flclash"].assert_called_once()
        self.assertIsNone(self.app.override_cancel)

    def test_reconnect_failure_does_not_announce_success(self):
        self.stubs["wait_reconnect"].side_effect = setup.SetupError("无法确认控制器")
        self.app.configure_override(restore=True)
        self.ui.complete()
        self.app._reset_connection.assert_called_once()
        self.assertIn("无法确认控制器", self.app.display.call_args.args[0])
        self.assertFalse(self.app.save.call_args.kwargs["domestic_rules_verified"])
        self.stubs["start_flclash"].assert_called_once()

    def test_new_profile_or_busy_manual_switch_cannot_reuse_confirmation(self):
        self.stubs["current_profile_id"].return_value = 56
        self.app.restart_client()
        self.ui.complete()
        self.app.busy = True
        self.app.last_launch_kind = "manual"
        self.app.restart_client()
        self.assertEqual(self.flow, [])
        self.assertIsNone(self.app.override_cancel)

    def test_failed_dispatch_does_not_leave_a_permanent_busy_state(self):
        self.ui.fail_next = True
        self.app.restart_client()
        self.assertIsNone(self.app.override_cancel)
        self.ui.fail_next = True
        self.app.configure_override(restore=True)
        self.assertIsNone(self.app.override_cancel)
        self.assertEqual(self.flow, [])


class PhaseOneRuntime(TestCase):
    def test_profile_switch_while_menu_is_open_cannot_commit(self):
        selected = [7]
        cancel = Event()
        client = setup.ClientStart(EXE, PID, -10.)
        commits = []

        def request(*args, valid):
            self.assertTrue(valid())
            selected[0] = 8
            if valid():
                commits.append(True)
            return "unavailable"

        with patch.object(setup, "current_profile_id", side_effect=lambda _: selected[0]), \
                patch.object(setup, "_process_path", return_value=EXE), \
                patch.object(tray, "request", side_effect=request), self.assertRaises(setup.ClientChanged):
            client.wake(Path("."), 7, cancel, Mock())
        self.assertEqual(commits, [])

    def test_generation_and_native_commit_share_a_gate(self):
        guard = tray.StartGuard(lambda: True, lambda: True)
        self.assertTrue(guard())
        with tray.profile_switch():
            self.assertFalse(guard())
        self.assertFalse(guard.reserve())  # ABA, even if the ID has switched back.
        active = tray.StartGuard(lambda: True, lambda: True)
        self.assertTrue(active.reserve())
        try:
            with self.assertRaises(BlockingIOError), tray.profile_switch():
                self.fail("profile switch entered while a Start was committed")
        finally:
            active.release()
        with tray.profile_switch():
            pass

    def test_profile_switch_in_final_menu_verification_rejects_native_commit(self):
        guard = tray.StartGuard(lambda: True, lambda: True)

        def verify():
            with tray.profile_switch():
                pass
            return True

        with patch.object(tray, "_invoke_accessible", side_effect=lambda popup, pos, commit: commit()):
            self.assertFalse(tray._invoke(1, 2, verify, start_guard=guard))

    def test_cancel_after_committed_start_finishes_read_only_observation(self):
        for sent in ("sent", "uncertain"):
            for intermediate in ("stopped", "busy"):
                cancel = Event()
                client = setup.ClientStart(EXE, PID, -10.)
                actions = []
                states = iter([sent, intermediate, "running"])

                def request(pid, path, action, *args, **kwargs):
                    actions.append(action)
                    if action == "start":
                        cancel.set()
                    return next(states)

                api = Mock()
                api.configs.return_value = {"tun": {"enable": True}}
                with patch.object(setup, "_process_path", return_value=EXE), \
                        patch.object(tray, "request", side_effect=request), patch("time.sleep"), \
                        self.assertRaises(InterruptedError):
                    client.ensure_running(api, cancel, Mock())
                self.assertEqual(actions, ["start", "status", "status"])
                self.assertTrue(client.listening)

    def test_status_observation_stops_on_pid_replacement(self):
        client = setup.ClientStart(EXE, PID, -10., requested=True, observe_until=100.)
        with patch.object(setup, "_process_path", return_value=None), patch("time.monotonic", return_value=0), \
                patch.object(tray, "request") as request, self.assertRaises(setup.ClientChanged):
            client.observe_start()
        request.assert_not_called()

    def test_unavailable_profile_and_cancel_prevent_new_side_effects(self):
        for expiry, success in ((False, True), (True, True), (True, False)):
            clock, cancel, wake = [0.], Event(), Mock()

            def verify(*args, **kwargs):
                if expiry:
                    clock[0] = 41.
                else:
                    cancel.set()
                if success:
                    return "late"
                raise setup.SetupError("late")

            with patch("time.monotonic", side_effect=lambda: clock[0]), patch.object(setup, "verify_live", verify), \
                    self.assertRaises(setup.SetupError if expiry else InterruptedError):
                setup.wait_verify(Path("."), cancel, Mock(), wake=wake)
            wake.assert_not_called()

    def test_reconnect_rejects_late_discovery_without_waking_client(self):
        clock = [0.]
        client = Mock()

        def discover(*args, **kwargs):
            clock[0] = 9.
            return "http://127.0.0.1:9090", "", ()

        with patch("time.monotonic", side_effect=lambda: clock[0]), \
                patch.object(setup, "discovery_endpoints", side_effect=discover), self.assertRaises(setup.SetupError):
            setup.wait_reconnect(Path("."), 7, client, Event(), Mock(), timeout=1)
        client.wake.assert_not_called()
        client.confirm.assert_not_called()

    def test_all_dedicated_ports_and_control_require_one_owner(self):
        api = "http://127.0.0.1:9090"
        ports = {9090, *(p for _, _, p in setup.ROUTES)}
        valid = {p: PID for p in ports}
        with patch.object(listeners, "route_owners", return_value=valid) as table:
            self.assertEqual(setup._dedicated_owner(api), PID)
            self.assertEqual(table.call_args.args[0], ports)
            for port in ports:
                table.return_value = dict(valid)
                table.return_value[port] = PID + 1
                with self.assertRaisesRegex(setup.SetupError, "同一进程"):
                    setup._dedicated_owner(api)
            table.return_value = None
            with self.assertRaisesRegex(setup.SetupError, "重试"):
                setup._dedicated_owner(api)
            table.return_value = {p: PID + 1 for p in ports}
            with self.assertRaises(setup.SetupError):
                setup._dedicated_owner(api, PID)

    def test_port_reuse_verified_before_socket_closes(self):
        with patch.object(socket, "create_connection") as connection:
            def check():
                connection.return_value.__exit__.assert_not_called()
                raise setup.SetupError("owner changed")

            with self.assertRaisesRegex(setup.SetupError, "owner changed"):
                setup.port_listening(17890, verify=check)
            connection.return_value.__exit__.assert_called_once()

    def test_route_tables_disallow_duplicates_wildcards_and_ipv6_shadow(self):
        row = (listeners._LOCAL4, 17890, PID)
        for v4, v6 in (([row, row], []), ([(bytes(4), 17890, PID)], []),
                       ([row], [(listeners._LOCAL6, 17890, PID)])):
            with patch.object(listeners, "_table", side_effect=[v4, v6]):
                self.assertIsNone(listeners.route_owners({17890})[17890])
        with patch.object(listeners, "_table", side_effect=[[row], [(listeners._LOCAL6, 9090, PID)]]):
            self.assertEqual(listeners.route_owners({17890, 9090}, ipv6_control=9090), {17890: PID, 9090: PID})
        with patch.object(listeners, "_table", side_effect=[[row], None]):
            self.assertIsNone(listeners.route_owners({17890}))

    def test_nested_route_requires_permitted_slot_and_unique_active_leaf(self):
        def selector(*names):
            return {"type": "Selector", "now": names[0], "all": list(names)}

        data = {"A": selector("B"), "B": selector("leaf"), "leaf": {"type": "Vless"}}
        for slot in ("google", "codex", "other", "claude", "muse"):
            self.assertEqual(setup._route_selectable(data, "A", slot, {slot: "A"}),
                             slot in ("google", "codex", "other"))
        for child in (selector("A"), selector("B"), selector("leaf", "leaf"), selector("C")):
            data.update(B=child, C=selector("leaf"))
            self.assertFalse(setup._route_selectable(data, "A", "google", {"google": "A"}))
        data["A"] = selector("B", "leaf")
        self.assertTrue(setup._route_selectable(data, "A", "google", {"google": "A"}))


"""Offline network protection tests. All HTTP writes terminate at a fixture."""

import json
import threading
import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import product
from unittest.mock import patch

import diagnostics as d
import main
import monitor
import test_regressions as reg
from leakguard import audit_capture
from network_care import protection_error, protection_step
from tun_policy import (
    AUDITED_TUN_VERSIONS,
    StrictChange,
    capture_change,
    strict_change,
    strict_route_state,
)


def runtime(**changes):
    # FlClash's default stack is spelled "Mips" on the wire.
    return {"mode": "rule", "mixed-port": 7890, "tun": {
        "enable": True, "auto-route": True, "auto-detect-interface": True, "stack": "Mips",
        "device": "FixtureTun", "dns-mode": "", "dns-hijack": ["any:53"],
        "inet4-address": ["198.18.0.1/30"], "file-descriptor": 0, "recvmsgx": True,
        "processors-per-channel": 1, "mtu": 9000, **changes,
    }}


def version(number="v1.19.34"):
    return {"meta": True, "version": number}


def read(data):
    return strict_route_state(data, version())


def applied(data, change):
    result = deepcopy(data)
    tun = result["tun"]
    fields = change.payload()["tun"]
    # The actual Go schema has a non-pointer enable flag.
    tun["enable"] = fields.get("enable", False)
    tun.update(fields)
    if not tun.get("strict-route"):
        tun.pop("strict-route", None)
    if tun["enable"] and not tun.get("gso-max-size"):
        tun["gso-max-size"] = 65536
    if not tun["enable"] and tun.get("gso-max-size") == 65536:
        tun.pop("gso-max-size")
    return result


class ProtectionPolicyTest(unittest.TestCase):
    def test_compatible_versions_all_preconditions_and_stack_spellings(self):
        total = 0
        for core, stack, enabled, automatic, dns, raw in product(
                ("v1.19.33", "v1.19.34"), ("Mips", "Mixed", "System", "gVisor", "mixed"),
                (True, False), (True, False), ("", "hijack", "native", "disabled"), (None, False, True)):
            with self.subTest(core=core, stack=stack, enabled=enabled, automatic=automatic, dns=dns, raw=raw):
                data = runtime(stack=stack, enable=enabled, **{"auto-route": automatic, "dns-mode": dns})
                if raw is not None:
                    data["tun"]["strict-route"] = raw
                status = strict_route_state(data, version(core))
                ready = enabled and automatic and dns in ("", "hijack")
                self.assertEqual(status.adjustable, ready)
                self.assertEqual(status.can_prepare, not ready)
                self.assertEqual(status.value, bool(raw) if ready else None)
                if ready:
                    self.assertEqual(status.inferred, raw is None)
                change = strict_change(status)
                self.assertIn("整机网络可能短暂中断", change.confirmation())
                self.assertIn("本次运行", change.confirmation())
                fields = change.payload()["tun"]
                self.assertIs(fields["enable"], True)
                self.assertEqual("auto-route" in fields, not automatic)
                self.assertEqual("dns-mode" in fields, dns not in ("", "hijack"))
                self.assertTrue(fields.keys() <= {"enable", "auto-route", "strict-route", "dns-mode"})
                modified = applied(data, change)
                after = strict_route_state(modified, version(core))
                self.assertTrue(after.adjustable and change.confirmed(after))
                self.assertIs(after.value, not (ready and bool(raw)))
                undo = change.reverse(after)
                self.assertTrue(undo.restoring)
                reverted = strict_route_state(applied(modified, undo), version(core))
                self.assertTrue(undo.confirmed(reverted))
                self.assertEqual(reverted.options, status.options)
                self.assertIsNone(undo.reverse(reverted))
                total += 1
        self.assertEqual(total, 480)

    def test_partial_malformed_remote_or_unaudited_never_create_changes(self):
        valid = runtime()
        self.assertEqual(AUDITED_TUN_VERSIONS, ("v1.19.33", "v1.19.34"))
        for data in ({}, {"tun": False}, {"tun": {"enable": False}}, {"tun": {"enable": True}},
                     *(runtime(**{field: value}) for field, value in (
                         ("strict-route", None), ("strict-route", 0), ("strict-route", "false"),
                         ("device", ""), ("stack", "unknown"), ("auto-route", 1), ("enable", "no"),
                         ("mtu", float("nan")), ("dns-mode", None), ("dns-hijack", "any:53"),
                         ("auto-detect-interface", None), ("dns-hijack", [False])))):
            state = read(data)
            with self.subTest(data=data):
                self.assertFalse(state.adjustable or state.can_prepare)
                self.assertIsNone(capture_change(state))
                self.assertTrue(protection_step(state).button)
                with self.assertRaises(ValueError):
                    strict_change(state)
        for meta in (None, {}, version("v1.19.35"), version(""), version(1), {"meta": 1, "version": "v1.19.34"}):
            state = strict_route_state(valid, meta)
            self.assertIsNone(state.value)
            self.assertFalse(state.adjustable or state.can_prepare)
            self.assertEqual(protection_step(state).action, "refresh")
        remote = monitor.Controller(monitor.Settings(api="https://outside.invalid:9090"))
        with patch.object(remote, "request", side_effect=AssertionError("unexpected request")):
            state = monitor.read_strict_route(remote, valid)
            self.assertEqual(protection_step(state).action, "connection")
            with self.assertRaises(ValueError):
                remote.apply_protection(strict_change(read(valid)), cancelled=lambda: False)

    def test_capture_only_repair_never_activates_dormant_strict_or_changes_dns(self):
        for active, auto, flag, mode in product((True, False), (True, False), (True, False), ("", "native")):
            data = runtime(enable=active, **{"auto-route": auto, "strict-route": flag, "dns-mode": mode})
            state = read(data)
            change = capture_change(state)
            if active or flag:
                self.assertIsNone(change)
                continue
            self.assertTrue(change.capture_only)
            self.assertEqual(set(change.payload()["tun"]), {"enable"} if auto else {"enable", "auto-route"})
            self.assertIn("严格路由和系统代理保持原样", change.confirmation())
            after = read(applied(data, change))
            self.assertTrue(change.confirmed(after))
            self.assertFalse(after.options.strict)
            self.assertTrue(change.reverse(after).capture_only)

    def test_guard_rejects_unauthorized_goal_and_changed_untouched_fields(self):
        state = read(runtime())
        change = strict_change(state)
        for goal in (replace(state.options, automatic=False), replace(state.options, strict=1),
                     replace(state.options, dns_mode="disabled"), state.options):
            with self.assertRaises(ValueError):
                StrictChange(state, goal)
        for field, bad in (("mtu", 1300), ("gso-max-size", 16384), ("device", "B"),
                           ("dns-hijack", []), ("auto-detect-interface", False)):
            data = applied(runtime(), change)
            data["tun"][field] = bad
            self.assertFalse(change.confirmed(read(data)))
            self.assertIsNone(change.reverse(read(data)))

    def test_routing_only_does_not_probe_services_or_read_historical_model_logs(self):
        settings = monitor.Settings(domestic_rules_verified=True)
        api = monitor.Controller(settings)
        with patch.object(api, "configs", return_value=runtime(**{"strict-route": True})), \
                patch.object(api, "proxies", return_value=reg.example_data()), \
                patch.object(api, "rules", return_value=reg.standard_rules(settings)), \
                patch.object(api, "request", side_effect=AssertionError("unexpected endpoint")), \
                patch.object(api, "connection_snapshot", return_value=[]), \
                patch.object(d, "read_strict_route", return_value=read(runtime(**{"strict-route": True}))), \
                patch.object(d, "_with_active_paths", side_effect=lambda _, __, checks: checks), \
                patch.object(d, "recent_antigravity_issue", side_effect=AssertionError("not in this scope")):
            report = d.run_diagnostics(settings, routing_only=True, controller=lambda _: api,
                                       windows_proxy=dict, port_open=lambda _: True)
        self.assertTrue(report.evidence)
        self.assertIn("未测速", report.headline)
        self.assertFalse(any(x.title == "Antigravity 模型" for x in report.findings))
        self.assertIn("未实测", next(i.detail for i in report.findings if i.code == "leak.tun_strict_route"))

    def test_general_diagnosis_never_requests_optional_protection(self):
        for fields in ({}, {"strict-route": False}, {"strict-route": True},
                       {"auto-route": False}, {"dns-mode": "native"}, {"strict-route": "invalid"}):
            data = runtime(**fields)
            items = [x for x in audit_capture(data, read(data)) if x.code == "leak.tun_strict_route"]
            if fields.get("strict-route") is True:
                self.assertFalse(items)
                continue
            self.assertEqual(len(items), 1)
            item = items[0]
            self.assertIn("普通 DNS", item.detail)
            self.assertEqual(item.level, "warning" if fields.get("strict-route") == "invalid" else "info")
            report = d.DiagnosticReport(datetime.now(), tuple(d._leak_findings(items)), "fixture")
            self.assertIsNone(d.diagnostic_repair_plan(report))
            self.assertEqual(d.diagnostic_next_action(report), "network" if item.level == "warning" else "")


class StubController(BaseHTTPRequestHandler):
    """A local, deterministic controller. Not a real DNS or firewall test."""

    def log_message(self, *args):
        pass

    def respond(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        store = self.server
        store.calls.append(("GET", self.path))
        if self.path == "/version":
            return self.respond(store.meta)
        if self.path != "/configs":
            return self.respond({}, 404)
        if store.writes and store.failure == "read":
            return self.respond({}, 503)
        return self.respond(store.data)

    def do_PATCH(self):
        store = self.server
        store.calls.append(("PATCH", self.path))
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        store.writes.append(payload)
        if self.path != "/configs" or self.headers.get("Authorization") != "Bearer test-only":
            return self.respond({}, 401)
        if isinstance(store.failure, int):
            return self.respond({"message": "untrusted payload: test-only"}, store.failure)
        fields = payload["tun"]
        tun = store.data["tun"]
        if store.failure != "ignore":
            tun["enable"] = fields.get("enable", False)
            tun.update(fields)
            if not tun.get("strict-route"):
                tun.pop("strict-route", None)
        if store.failure == "adapter":
            tun["enable"] = False
        if store.failure == "drift":
            tun["device"] = "different"
        if store.failure == "version":
            store.meta = version("v1.19.33")
        if store.failure == "malformed":
            tun["strict-route"] = None
        return self.respond({})


class ProtectionHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stub = ThreadingHTTPServer(("127.0.0.1", 0), StubController)
        cls.addClassCleanup(cls.stub.server_close)
        thread = threading.Thread(target=cls.stub.serve_forever, args=(.02,), daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 3)
        cls.addClassCleanup(cls.stub.shutdown)
        cls.settings = monitor.Settings(api=f"http://127.0.0.1:{cls.stub.server_port}", secret="test-only")

    def setUp(self):
        self.api = monitor.Controller(self.settings)
        self.reset()

    def reset(self, data=None):
        self.stub.data = data or runtime()
        self.stub.calls, self.stub.writes = [], []
        self.stub.meta, self.stub.failure = version(), None

    def execute(self, change, cancelled=lambda: False):
        return self.api.apply_protection(change, cancelled=cancelled)

    def test_one_patch_preflight_readback_and_explicit_undo_only(self):
        for core, fields in product(("v1.19.33", "v1.19.34"), (
                {}, {"strict-route": True}, {"enable": False}, {"auto-route": False},
                {"dns-mode": "native"}, {"dns-mode": "disabled", "strict-route": True},
                {"enable": False, "auto-route": False, "dns-mode": "disabled"})):
            with self.subTest(core=core, fields=fields):
                self.reset(runtime(**fields))
                self.stub.meta = version(core)
                baseline = strict_route_state(self.stub.data, self.stub.meta)
                change = strict_change(baseline)
                data, result = self.execute(change)
                self.assertTrue(change.confirmed(result))
                self.assertTrue(data["tun"]["enable"] and data["tun"]["auto-route"])
                self.assertEqual(self.stub.writes, [change.payload()])
                self.assertEqual(self.stub.calls, [("GET", "/configs"), ("GET", "/version"),
                                                  ("PATCH", "/configs"), ("GET", "/configs"), ("GET", "/version")])
                undo = change.reverse(result)
                data, final = self.execute(undo)
                self.assertEqual(final.options, baseline.options)
                self.assertEqual(self.stub.writes, [change.payload(), undo.payload()])
                self.assertEqual(data["tun"]["dns-hijack"], ["any:53"])
                self.assertEqual(data["tun"]["mtu"], 9000)

    def test_controller_rejects_or_readback_ambiguous_no_replay(self):
        for failure in [301, 401, 403, 404, 405, 429, 503, "ignore", "adapter", "drift", "version", "malformed", "read"]:
            with self.subTest(failure=failure):
                self.reset()
                self.stub.failure = failure
                with self.assertRaises(ValueError) as caught:
                    self.execute(strict_change(read(self.stub.data)))
                self.assertNotIn("test-only", protection_error(caught.exception))
                self.assertEqual(len(self.stub.writes), 1)
                self.assertTrue(all(p in ("/configs", "/version") for _, p in self.stub.calls))

    def test_version_guard_malformed_flags_mode_and_cancellation_block_writes(self):
        change = strict_change(read(runtime()))
        for field, value in (("enable", False), ("strict-route", True), ("auto-route", False), ("device", ""),
                             ("mtu", 1500), ("dns-mode", "native"), ("dns-hijack", ["0.0.0.0:53"])):
            self.stub.data = runtime(**{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.execute(change)
        for top in ({"mixed-port": 1234}, {"mode": "global"}):
            self.stub.data = {**runtime(), **top}
            with self.assertRaises(ValueError):
                self.execute(change)
        self.stub.data = runtime()
        for v in ("v1.19.33", "v1.19.35", ""):
            self.stub.meta = version(v)
            with self.assertRaises(ValueError):
                self.execute(change)
        self.stub.meta = version()
        for checks in ((True,), (False, True)):
            with self.assertRaises(ValueError):
                self.execute(change, iter(checks).__next__)
        self.assertEqual(self.stub.writes, [])

    def test_reloaded_config_does_not_accept_old_undo(self):
        plan = strict_change(read(runtime()))
        _, state = self.execute(plan)
        self.stub.data["tun"]["auto-route"] = False
        with self.assertRaises(ValueError):
            self.execute(plan.reverse(state))
        self.assertEqual(len(self.stub.writes), 1)


class CarePanelTest(unittest.TestCase):
    # Share only the isolated widget fixture, not its 100+ independent tests.
    setUpClass = classmethod(reg.PanelIntegrationTest.setUpClass.__func__)
    _release_widgets = classmethod(reg.PanelIntegrationTest._release_widgets.__func__)
    drain_events = reg.PanelIntegrationTest.drain_events

    def setUp(self):
        reg.PanelIntegrationTest.setUp(self)
        app = self.app
        self.panel = app.protection
        self.panel.clear()
        self.panel.render()
        app._repair_comparison = None
        self.api = main.Controller.return_value
        self.api.rules.return_value = reg.standard_rules(app.s)
        self.api.apply_protection.side_effect = self.apply
        self.api.set_strict_route.side_effect = lambda _, before, **kw: self.apply(strict_change(before), **kw)
        main.messagebox.askyesno.return_value = True
        self.original = self.file.read_bytes()
        self.saved = app.s
        task = patch("main.threading.Thread", reg.immediate_thread)
        task.start()
        self.addCleanup(task.stop)

    def apply(self, change, *, cancelled):
        self.assertFalse(cancelled())
        data = applied(self.app.runtime, change)
        return data, read(data)

    def load(self, data, status=None):
        self.app.apply_runtime(data, {"enabled": False}, strict=status or read(data))

    def assert_no_config_write(self):
        self.assertEqual(self.original, self.file.read_bytes())
        self.assertEqual(self.saved, self.app.s)
        self.api.set_tun.assert_not_called()
        self.api.set_mode.assert_not_called()

    def test_theme_and_interaction_changes_keep_intrinsic_control_sizes(self):
        from ui_kit import THEMES, CardFrame, FilterChip, PillButton

        card = CardFrame(self.root)
        self.addCleanup(card.destroy)
        chip = FilterChip(card.body, "节点")
        button = PillButton(card.body, text="检查接管")
        for item in (chip, button, card):
            item.pack()
        self.root.update_idletasks()

        def dimensions():
            return [(item.winfo_reqwidth(), item.winfo_reqheight()) for item in (chip, button, card)]

        initial = dimensions()
        self.assertTrue(all(min(pair) > 1 for pair in initial))
        for theme in ("dark", "light", "dark"):
            for item in (chip, button, card):
                item.apply_theme(THEMES[theme])
            self.root.update_idletasks()
            self.assertEqual(dimensions(), initial)
            for enabled in (False, True, True):
                chip.set_enabled(enabled)
                button.configure(state="normal" if enabled else "disabled")
                self.root.update_idletasks()
                self.assertEqual(dimensions(), initial)
        button.set_text("开启 TUN 接管")
        self.root.update_idletasks()
        self.assertEqual(button.content_width(), button.winfo_reqwidth())

    def test_manual_recheck_completes_even_when_refresh_fails_or_is_stale(self):
        app = self.app

        def reset():
            self.load(runtime(), strict_route_state(runtime(), version("not-yet-supported")))
            self.assertEqual(self.panel.step().action, "refresh")
            self.api.s = app.s
            self.api.request.return_value.json.return_value = version()
            self.api.configs.return_value = runtime()
            app.refresh_runtime = main.App.refresh_runtime.__get__(app)

        previous = app.refresh_runtime
        self.addCleanup(setattr, app, "refresh_runtime", previous)
        for case in ("success", "failure", "stale"):
            reset()
            self.api.configs.side_effect = TimeoutError("late") if case == "failure" else None
            self.panel.act()
            self.assertTrue(self.panel.checking and self.panel.action._disabled)
            if case == "stale":
                app.invalidate()
            self.drain_events()
            self.assertFalse(self.panel.checking or app.runtime_busy or app.runtime_loading)
            if case == "success":
                self.assertTrue(app.strict_tun_sw._enabled)
            else:
                self.assertFalse(self.panel.action._disabled)
                self.assertEqual(self.panel.step().action, "refresh")
        self.api.apply_protection.assert_not_called()
        self.assert_no_config_write()

    def test_automatic_read_after_change_keeps_receipt_only_for_identical_snapshot(self):
        app = self.app
        initial = runtime(enable=False)
        self.load(initial)
        plan = strict_change(read(initial))
        final = applied(initial, plan)
        self.api.s = app.s
        self.api.request.return_value.json.return_value = version()
        self.api.configs.return_value = final
        with patch.object(app, "refresh_runtime", main.App.refresh_runtime.__get__(app)):
            self.panel.act()
            self.drain_events()
            self.assertTrue(self.panel.undo)
            self.assertIn("已核对", self.panel.receipt)
            self.assertFalse(app.runtime_loading)
            self.api.configs.return_value = deepcopy(final)
            app.refresh_runtime(manual=True)
            self.drain_events()
            self.assertTrue(self.panel.undo)
            self.api.configs.return_value = runtime(**{"strict-route": True, "mtu": 1460})
            app.refresh_runtime(manual=True)
            self.drain_events()
            self.assertIsNone(self.panel.undo)
            self.assertFalse(self.panel.feedback.winfo_manager())
        self.api.apply_protection.assert_called_once()
        self.assert_no_config_write()

    def test_late_read_matches_timed_out_change_does_not_attribute_or_reverse_it(self):
        app = self.app
        initial = runtime(enable=False)
        self.load(initial)
        self.api.apply_protection.side_effect = TimeoutError("not printed")
        self.api.s = app.s
        self.api.request.return_value.json.return_value = version()
        self.api.configs.return_value = applied(initial, strict_change(read(initial)))
        with patch.object(app, "refresh_runtime", main.App.refresh_runtime.__get__(app)):
            self.panel.act()
            self.drain_events()
        self.assertTrue(app.strict_tun.get())
        self.assertIn("无法确认变更来源", self.panel.receipt)
        self.assertFalse(self.panel.undo_button.winfo_manager())
        self.assertIsNone(self.panel.undo)
        self.api.apply_protection.assert_called_once()
        self.assert_no_config_write()

    def test_protected_config_retries_read_not_binding_or_writing(self):
        app = self.app
        app.config_read_failed = True
        self.panel.render()
        self.assertEqual(self.panel.step().action, "config")
        with patch.object(app, "bind_flclash") as bind, patch("main.write_config_json") as write:
            self.file.write_bytes(b"{broken")
            self.panel.act()
            self.assertTrue(app.config_read_failed)
            self.assertEqual(self.file.read_bytes(), b"{broken")
            self.file.write_bytes(self.original)
            self.panel.act()
            self.assertFalse(app.config_read_failed)
            self.assertNotEqual(self.panel.action.label.cget("text"), "重读设置")
            write.assert_not_called()
            bind.assert_not_called()
        self.assertEqual(self.file.read_bytes(), self.original)

    def test_click_routing_only_never_promotes_to_a_full_check_or_repair(self):
        app = self.app
        app.select_page(2, settings_section="connect")
        report = replace(self.report_for("runtime.mode_direct"), routing_only=True)
        with patch("main.run_diagnostics", return_value=report) as run, patch.object(app, "repair_diagnostics") as repair:
            app.check_routing()
            self.drain_events()
            self.assertEqual(app.active_page, 3)
            self.assertEqual(run.call_count, 1)
            self.assertTrue(run.call_args.kwargs["routing_only"])
            self.assertIn("未测速", app.diagnostic_title.get())
            self.assertIn("未测速", d.diagnostic_share_summary(app.diagnostic_report, app.s))
            repair.assert_not_called()
            main.messagebox.askyesno.assert_not_called()
        with patch("main.require_current_evidence"), patch("main.run_diagnostics", return_value=report) as run:
            app.repair_diagnostics()
            self.drain_events()
            self.assertTrue(run.call_args.kwargs["routing_only"])

    def test_retry_or_reconnect_from_quick_check_preserves_no_probe_scope(self):
        app = self.app
        app.select_page(3)
        for status in (403, 503):
            self.api.proxies.side_effect = monitor.ControllerHTTPError(status)
            report = d.run_diagnostics(app.s, routing_only=True, controller=lambda _: self.api)
            app.show_diagnostics(report)
            self.assertTrue(app.diagnostic_report.routing_only)
            with patch.object(app, "start_diagnostics") as scan, patch.object(app, "bind_flclash") as bind:
                app.diagnostic_next()
                if status == 403:
                    bind.assert_called_once_with(diagnose="routes")
                    scan.assert_not_called()
                else:
                    scan.assert_called_once_with(routing_only=True)
                    bind.assert_not_called()

    def test_queued_read_keeps_its_scope_and_next_scan_is_full(self):
        app = self.app
        app.busy = True
        app.last_launch_kind = "refresh"
        report = self.report_for("runtime.mode_direct")
        with patch("main.run_diagnostics", return_value=report) as run:
            app.check_routing()
            self.assertTrue(app.diagnostic_waiting and app._waiting_routes_only)
            run.assert_not_called()
            app.busy = False
            app.start_diagnostics()
            self.drain_events()
            self.assertTrue(run.call_args.kwargs["routing_only"])
            with patch.object(app.root, "deiconify"), patch.object(app.root, "lift"):
                app.start_diagnostics()
                self.drain_events()
            self.assertFalse(run.call_args.kwargs.get("routing_only"))
        main.messagebox.askyesno.assert_not_called()
        self.assert_no_config_write()

    def test_clickable_next_steps_instead_of_disabled_switch(self):
        app = self.app
        panel = self.panel
        self.assertIn("普通 DNS", panel.explainer.cget("text"))
        self.assertIn("虚拟机", panel.explainer.cget("text"))
        for data, state, action in (
                ({}, None, "refresh"),
                (runtime(enable=False), None, "prepare"),
                (runtime(**{"auto-route": False}), None, "prepare"),
                (runtime(**{"dns-mode": "native"}), None, "prepare"),
                (runtime(), strict_route_state(runtime(), version("new")), "refresh"),
                (runtime(), strict_route_state(runtime(), local=False), "connection"),
                (runtime(), None, "toggle")):
            self.load(data, state)
            self.assertEqual(panel.step().action, action)
            self.assertTrue(app.strict_tun_hint.get())
            self.assertEqual(app.strict_tun_sw._enabled, action == "toggle")
            self.assertEqual(bool(app.strict_tun_sw.winfo_manager()), action == "toggle")
            self.assertEqual(bool(panel.action.winfo_manager()), action != "toggle")
            if action != "toggle":
                self.assertFalse(panel.action._disabled)
        self.load(runtime(), strict_route_state(runtime(), version("new")))
        panel.act()
        app.refresh_runtime.assert_called_once_with(manual=True)
        app.connection_stale = True
        panel.render()
        self.assertEqual(panel.step().action, "connect")
        with patch.object(app, "recover") as recover:
            panel.act()
            recover.assert_called_once_with("connect")
        app.config_read_failed = True
        self.assertEqual(panel.step().action, "config")
        main.messagebox.askyesno.assert_not_called()
        self.api.apply_protection.assert_not_called()
        self.assert_no_config_write()

    def test_cancel_and_confirm_preconditions_then_cancel_and_confirm_undo(self):
        app = self.app
        panel = self.panel
        original = runtime(enable=False, **{"auto-route": False, "dns-mode": "disabled"})
        self.load(original)
        main.messagebox.askyesno.return_value = False
        panel.act()
        confirm = main.messagebox.askyesno
        self.assertEqual(confirm.call_args.kwargs["default"], "no")
        prompt = confirm.call_args.args[1]
        for part in ("TUN 虚拟网卡 关 → 开", "自动路由 关 → 开", "DNS 模式 禁用 → 拦截",
                     "严格路由 关 → 开", "内网", "虚拟机", "整机网络可能短暂中断"):
            self.assertIn(part, prompt)
        self.api.apply_protection.assert_not_called()
        self.assertFalse(app.runtime_busy or app.tun.get() or app.strict_tun.get())
        self.assertIsNone(panel.undo)
        confirm.return_value = True
        panel.act()
        panel.act()
        self.assertTrue(app.runtime_busy and panel.action._disabled)
        self.assertFalse(app.tun.get() or app.strict_tun.get())
        self.drain_events()
        self.api.apply_protection.assert_called_once()
        self.assertTrue(app.tun.get() and app.strict_tun.get())
        self.assertTrue(app.strict_tun_sw._enabled)
        self.assertIn("已核对", panel.note.cget("text"))
        self.assertEqual(panel.undo_button.winfo_manager(), "pack")
        self.assertTrue(panel.undo.restoring)
        self.load(app.runtime)
        confirm.return_value = False
        panel.restore()
        self.assertIsNotNone(panel.undo)
        self.api.apply_protection.assert_called_once()
        confirm.return_value = True
        panel.restore()
        self.assertIn("DNS 模式 拦截 → 禁用", confirm.call_args.args[1])
        self.drain_events()
        self.assertEqual(self.api.apply_protection.call_count, 2)
        self.assertFalse(app.tun.get() or app.strict_tun.get())
        self.assertIn("已撤销", panel.receipt)
        self.assertIsNone(panel.undo)
        self.assertFalse(panel.undo_button.winfo_manager())
        self.assertEqual(read(app.runtime).options, read(original).options)
        self.assert_no_config_write()

    def test_toggle_test_and_restore_previous_off_without_stopping_tun(self):
        self.load(runtime())
        app = self.app
        app.strict_tun.set(True)
        app.set_strict_tun()
        self.drain_events()
        self.assertIsNotNone(self.panel.undo)
        self.assertTrue(app.strict_tun.get())
        self.panel.restore()
        self.drain_events()
        self.assertFalse(app.strict_tun.get())
        self.assertTrue(app.tun.get())
        self.api.set_strict_route.assert_called_once()
        change = self.api.apply_protection.call_args.args[0]
        self.assertEqual(change.payload()["tun"], {"enable": True, "strict-route": False})
        self.assert_no_config_write()

    def test_manual_tun_discloses_dormant_protection_and_rejects_config_drift(self):
        app = self.app
        self.load(runtime(enable=False, **{"strict-route": True}))
        self.api.s = app.s
        self.api.configs.return_value = runtime(enable=False, mtu=1230, **{"strict-route": True})
        self.api.request.return_value.json.return_value = version()
        app.tun.set(True)
        app.set_tun()
        self.drain_events()
        self.assertIn("严格路由开启值", main.messagebox.askyesno.call_args.args[1])
        self.assertEqual(main.messagebox.askyesno.call_args.kwargs["default"], "no")
        self.api.apply_protection.assert_not_called()
        self.assert_no_config_write()

    def test_stale_control_click_or_stale_confirmation_never_changes_network(self):
        app = self.app
        self.load(runtime())
        app.connection_stale = True
        app.set_core_mode("global")
        main.messagebox.askyesno.assert_not_called()
        app.connection_stale = False

        def stale(*args, **kwargs):
            app.connection_stale = True
            return True

        main.messagebox.askyesno.side_effect = stale
        app.tun.set(False)
        app.set_tun()
        self.drain_events()
        self.assertFalse(app.runtime_busy)
        self.assert_no_config_write()

    def test_draft_cancelled_while_confirming_and_late_completion(self):
        app = self.app
        self.load(runtime(enable=False))
        app.dirty = True
        self.panel.act()
        main.messagebox.askyesno.assert_not_called()
        app.dirty = False

        def edit(*args, **kwargs):
            self.load(runtime(enable=False, mtu=1330))
            return True

        main.messagebox.askyesno.side_effect = edit
        self.panel.act()
        self.api.apply_protection.assert_not_called()
        main.messagebox.askyesno.side_effect = None
        self.panel.act()
        app.invalidate()
        self.drain_events()
        self.assertFalse(app.runtime_busy or app.strict_tun.get())
        self.assertIsNone(self.panel.undo)
        self.assertIn("待确认", app.runtime_status_var.get())
        self.assert_no_config_write()

    def test_reload_connection_or_route_change_disarms_undo(self):
        self.load(runtime(enable=False))
        self.panel.act()
        self.drain_events()
        self.assertIsNotNone(self.panel.undo)
        self.load({**self.app.runtime, "mode": "global"})
        self.assertIsNone(self.panel.undo)
        self.panel.restore()
        self.api.apply_protection.assert_called_once()
        self.assert_no_config_write()

    def test_ambiguous_write_rereads_once_without_retry_or_optimistic_switch(self):
        for problem, message in ((TimeoutError("test-secret"), "未能核实"),
                                 (monitor.ControllerHTTPError(403), "操作权限"),
                                 (monitor.ControllerHTTPError(405), "不提供"),
                                 (monitor.ControllerHTTPError(429), "请求过多")):
            self.api.reset_mock()
            self.app.refresh_runtime.reset_mock()
            self.load(runtime(enable=False))
            self.api.apply_protection.side_effect = problem
            self.panel.act()
            self.drain_events()
            self.assertIn(message, self.panel.receipt)
            self.assertNotIn("test-secret", self.panel.receipt)
            self.assertIsNone(self.panel.undo)
            self.api.apply_protection.assert_called_once()
            self.app.refresh_runtime.assert_called_once_with(manual=False)
            self.assertTrue(self.app._home_failed_runtime)
            self.assertFalse(self.app.strict_tun_sw.winfo_manager())
            self.assertEqual(self.panel.step().action, "refresh")
        self.assert_no_config_write()

    def report_for(self, code, *, protected=None, action="settings", evidence="fixture"):
        issue = d.Finding("接管", "warning", "需要核对", action, code)
        return d.DiagnosticReport(datetime.now(), (issue,), evidence, protection=protected)

    def test_diagnostic_warning_and_inline_links_open_read_only_check(self):
        app = self.app
        app.select_page(3)
        report = self.report_for("leak.tun_strict_route", action="")
        app.show_diagnostics(report)
        self.assertTrue(app.diagnostic_text.tag_ranges("network-care"))
        self.assertEqual(app.diagnostic_next_btn.label.cget("text"), "复查保护")
        self.assertFalse(app.diagnostic_repair_btn.winfo_manager())
        app.diagnostic_next()
        self.assertEqual((app.active_page, app._settings_key), (2, "connect"))
        app.select_page(3)
        app.show_diagnostics(self.report_for("runtime.capture_disabled"))
        self.assertEqual(app.diagnostic_next_btn.label.cget("text"), "检查接管")
        app.diagnostic_next()
        self.assertEqual((app.active_page, app._settings_key), (2, "connect"))
        main.messagebox.askyesno.assert_not_called()
        self.api.apply_protection.assert_not_called()
        self.assert_no_config_write()

    def test_capture_offer_requires_matching_evidence_and_confirmed_system_proxy_off(self):
        app = self.app
        data = runtime(enable=False)
        app.select_page(3)
        self.load(data)
        report = self.report_for("runtime.capture_disabled", protected=read(data))
        for invalid in (replace(report, protection=None), replace(report, evidence=""),
                        replace(report, protection=read(runtime(enable=False, mtu=1220)))):
            app.show_diagnostics(invalid)
            self.assertIsNone(app._network_offer())
        app.show_diagnostics(report)
        self.assertEqual(app.diagnostic_next_btn.label.cget("text"), "开启 TUN 接管")
        with patch("main.require_current_evidence") as recheck, \
                patch("main.read_windows_proxy_state", return_value={"enabled": False}):
            app.diagnostic_next()
            self.drain_events()
            recheck.assert_called_once_with(self.api, self.saved, report.evidence)
        self.assertEqual(app.active_page, 2)
        self.api.apply_protection.assert_called_once()
        change = self.api.apply_protection.call_args.args[0]
        self.assertEqual(change.payload()["tun"], {"enable": True})
        self.assertTrue(app.tun.get() and self.panel.undo.capture_only)
        self.assertFalse(app.strict_tun.get())
        self.assert_no_config_write()

    def test_capture_offer_expires_on_proxy_change_or_protected_preference(self):
        app = self.app
        app.select_page(3)
        data = runtime(enable=False, **{"strict-route": True})
        self.load(data)
        app.show_diagnostics(self.report_for("runtime.capture_disabled", protected=read(data)))
        self.assertIsNone(app._network_offer())
        data = runtime(enable=False)
        self.load(data)
        app.show_diagnostics(self.report_for("runtime.capture_disabled", protected=read(data)))
        with patch("main.require_current_evidence"), patch("main.read_windows_proxy_state", return_value={"enabled": True}):
            app.diagnostic_next()
            self.drain_events()
        self.api.apply_protection.assert_not_called()
        self.assert_no_config_write()

    def test_repair_comparison_visible_in_result_and_clears_on_next_scan(self):
        app = self.app
        app.select_page(3)
        app.show_diagnostics(self.report_for("runtime.mode_global"))
        good = d.Finding("运行模式", "ok", "规则模式", code="runtime.ok")
        after = d.DiagnosticReport(datetime.now(), (good,), "after", protection=read(runtime()))
        with patch("main.require_current_evidence"), patch("main.run_diagnostics", return_value=after):
            app.repair_diagnostics()
            self.drain_events()
        self.assertIn("全局代理 → 规则分流", app.diagnostic_text.get("1.0", "end"))
        self.assertIn("全局代理", d.diagnostic_share_summary(app.diagnostic_report, app.s))
        payload = d.diagnostic_export_payload(app.diagnostic_report, app.s)
        self.assertIn("review", payload)
        self.assertNotIn("FixtureTun", str(payload))
        self.assertNotIn("protection", payload)
        app.show_diagnostics(after)
        self.assertNotIn("模式复查", app.diagnostic_text.get("1.0", "end"))


class ComparisonTest(unittest.TestCase):
    def test_disappeared_issues_and_partial_checks_do_not_count_as_fixed(self):
        issue = d.Finding("规则", "error", "未匹配", "settings", "route.mismatch")
        ok = d.Finding("某条规则", "ok", "已确认", code="route.ok")
        original = d.DiagnosticReport(datetime.now(), (issue, ok), "before")
        trace = d.RepairComparison.start(d.diagnostic_repair_plan(original), original)
        verified = tuple(replace(ok, title=f"规则{i}") for i in range(6))
        self.assertIn("1 → 6", trace.result(replace(original, findings=verified)))
        for findings in ((), (ok,), (ok,) * 6, (replace(ok, level="info"),) * 6):
            self.assertIn("待核对", trace.result(replace(original, findings=findings)))
        self.assertIn("未能确认", trace.result(replace(original, evidence="", findings=verified)))
        self.assertIn("未能确认", trace.result(replace(original, findings=(replace(issue, code="route.result_stale"),))))

    def test_confirmed_mode_change_distinguishes_missing_traffic_capture(self):
        issue = d.Finding("模式", "warning", "直连", "settings", "runtime.mode_direct")
        before = d.DiagnosticReport(datetime.now(), (issue,), "current")
        trace = d.RepairComparison.start(d.diagnostic_repair_plan(before), before)
        self.assertIn("未确认", trace.result(before))
        result = trace.result(replace(before, findings=(replace(issue, code="runtime.capture_disabled"),)))
        self.assertIn("全部直连 → 规则分流", result)
        self.assertIn("系统代理仍关闭", result)

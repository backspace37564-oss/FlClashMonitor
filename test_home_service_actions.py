"""Exercise the Home action, diagnostics queue and readback without a Tk interpreter or live I/O."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from queue import Queue
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import diagnostics
import main
from flclash_setup import _SelectionOrigin
from monitor import ServiceProbe, Settings
from overview import Dashboard
from standalone.desktop import Desktop
from standalone.engine import LocalController
from subscription_summary import Profile, Subscription, Subscriptions
from traffic_panel import Meter, Reading


class HomeServiceActions(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 27, 20, 30).timestamp()
        self.enterContext(patch("main.time.time", side_effect=lambda: self.now))
        clock = self.enterContext(patch("diagnostics.datetime", wraps=datetime))
        clock.now.side_effect = lambda: datetime.fromtimestamp(self.now)
        self.enterContext(patch("main.CONFIG", Mock(exists=lambda: True)))
        self.write = self.enterContext(patch("main.write_config_json"))
        self.work = []
        self.dispatch = self.enterContext(patch("main.start_worker", side_effect=self.enqueue))
        self.scan = self.enterContext(patch("main.run_diagnostics", side_effect=self.run_scan))
        self.enterContext(patch("traffic_panel._read", side_effect=AssertionError("no traffic sampling")))
        self.build(main.App)

    def build(self, cls):
        app = self.app = cls.__new__(cls)
        app.s = Settings(paused=True, domestic_domains=("deepseek.com",), domestic_probe_domains=("deepseek.com",),
                         domestic_rules_verified=True, url="https://custom.invalid/")
        app.runtime = {"mode": "rule", "tun": {"enable": True}}
        app.data = {"DIRECT": {"type": "Direct"}, "日本 A": {"type": "Vless"}, "日本 B": {"type": "Vless"}}
        groups = app.s.route_bindings
        for slot, group in groups.items():
            if slot != "domestic":
                app.data[group] = dict(type="Selector", now="日本 A", all=["日本 A", "日本 B"])
        app.live_rules = [dict(type="DomainSuffix", payload=domain, proxy=groups[slot])
                          for slot in ("domestic", "codex", "claude", "muse")
                          for domain in getattr(app.s, slot + "_domains")]
        app.live_rules.extend([dict(type="GeoSite", payload="google", proxy=groups["google"]),
                               dict(type="Match", proxy=groups["other"])])
        app.live_other_target = groups["other"]
        app.route_evidence = diagnostics.route_rule_findings(app.s, app.live_rules)
        app.watch, app.quality_signature = main.RouteWatch(), ""
        app.events = Queue()
        app.active_page = 5
        app.generation = app.runtime_revision = app.evidence_revision = 1
        app.group_retry_until, app.route_results, app._home_pools = {}, {}, {}
        app._home_started = app._home_runtime_read = app.domestic_retry_until = 0
        app._home_failed_runtime = app._pause_dirty = app._home_proxy = False
        app._home_subscription = main.Subscription()
        app._subscription_request = None
        app.initial_pools = {}
        app._home_measuring = app._home_exit_note = app.leak_fingerprint = ""
        app.diagnostic_waiting = app.diagnostic_busy = app.diagnostic_repairing = False
        app.runtime_busy = app.runtime_loading = app.config_read_failed = app.connection_stale = False
        app.busy = app.egress_busy = app.ready = app.closing = False
        app.diagnostic_report = app.override_cancel = app.pending = None
        app.last_launch_kind = "measure"
        app.earliest_due = Mock(return_value=0)
        app.views = NS(values={"traffic": "off"})
        app.traffic = Meter()
        app.cancel = Mock()
        for name in ("root", "display", "select_page", "launch_multi", "_set_quick", "_render_diagnostic_text",
                     "_set_diagnostic_selection_enabled", "diagnostic_title", "diagnostic_copy_btn",
                     "diagnostic_export_btn", "diagnostic_next_btn", "diagnostic_repair_btn", "update_route_cards"):
            setattr(app, name, Mock())
        app.domestic_health = {}
        for name in ("update_pause_label", "_refresh_tray_menu", "_sync_backup_action", "_refresh_mode_desc"):
            setattr(app, name, Mock())
        app.save = Mock(wraps=app.save)
        surface = self.surface = Dashboard.__new__(Dashboard)
        app.home = NS(surface=surface)
        surface.command = app._home_action
        surface.model = surface.view = surface.launch = surface._animation = None
        surface._knob, surface._animate = 0., False
        surface._show_range, surface._draw_focus = Mock(), Mock()
        surface.traffic_mode, surface.traffic, surface.service_checks = "off", Reading(), {}
        surface.scale, surface.slot = 1, "google"
        surface.hits = {"service": (0, 0, 100, 30)}
        surface.winfo_viewable = lambda: True
        surface._schedule_paint, surface._highlight = Mock(), Mock()
        surface.focus_set, surface.delete = Mock(), Mock()
        self.api = Mock(spec=["configs", "rules", "proxies", "delay", "service_probe", "switch",
                              "independent_controller", "owner"])
        self.api.independent_controller = app.independent
        if app.independent:
            app.local_task = app.connection_loss = ""
            core = NS(alive=lambda: True, live=NS(failed=False), owned=lambda: True, settings=app.s,
                      pools=NS(revision=1))
            app.backend = NS(core=core, engine_root="isolated")
            self.api.owner = core
        self.api.proxies.return_value = app.data
        self.api.configs.return_value = app.runtime
        self.api.rules.return_value = app.live_rules
        self.api.delay.return_value = 22
        self.api.service_probe.return_value = ServiceProbe(200, 25, {}, {}, "controller")
        app._refresh_home()

    def enqueue(self, worker):
        self.work.append(worker)
        return True

    def run_scan(self, settings, **options):
        # Preserve the actual scheduler arguments on self.scan, replace only I/O boundaries.
        options.pop("controller", None)
        log = Mock()
        line = getattr(self, "log_line", b"")
        if line:
            log.stat.return_value.st_size = len(line)
            log.open.return_value = BytesIO(line)
        else:
            log.open.side_effect = FileNotFoundError
        return diagnostics.run_diagnostics(settings, **options, now=datetime.fromtimestamp(self.now),
                                           controller=lambda _: self.api, windows_proxy=dict,
                                           port_open=lambda _: True, log_path=log)

    def click(self, slot):
        self.surface.slot = slot
        self.surface._shown_actions = {"service": self.surface._action_identity("service")}
        point = NS(x=42, y=12)
        self.surface._press(point)
        self.surface._release(point)

    def receipt(self):
        self.assertEqual(len(self.work), 1)
        self.work.pop()()
        event = self.app.events.get_nowait()
        self.assertEqual(event[0], "diagnostics_done")
        return event

    def finish(self):
        event = self.receipt()
        self.app._handle_event(event)
        self.assertFalse(self.app.diagnostic_busy)
        self.assertFalse(self.app.diagnostic_waiting)
        self.assertFalse(getattr(self.app, "_active_service", ""))
        self.api.switch.assert_not_called()
        return event[3]

    def busy(self):
        self.app.busy = True
        self.app.active_worker_generation = self.app.generation

    def release(self):
        self.app.accept(("done", self.app.active_worker_generation))

    def read_profile(self, identity):
        app = self.app
        result = Subscriptions(current=Profile(identity, "同名订阅", Subscription()))
        with patch("main.read_subscriptions", return_value=result):
            app._home_action("subscriptions", "google")
            self.work.pop()()
            app._handle_event(app.events.get_nowait())

    def sync_profile(self, identity):
        app = self.app
        app.group, app.current = {}, ""
        for name in ("_set_rail_state", "summary", "render", "sync_focused_node",
                     "prune_quality_history", "_remember_node_choices"):
            setattr(app, name, Mock())
        app._selection_memory_ready = True
        origin = _SelectionOrigin(Path("fixture"), identity, (1, 2, 3), app.s.api,
                                  sha256(app.s.secret.encode()).digest(), {})
        with patch("main.selection_origin", return_value=origin), patch("source_priority.classic_scope", return_value=None), \
                patch("main.Controller", return_value=self.api):
            app.launch("sync")
            self.work.pop()()
            while not app.events.empty():
                app._handle_event(app.events.get_nowait())
        app._refresh_home()

    def test_same_name_profile_switch_retires_full_report_and_late_service_receipt(self):
        app = self.app
        del app._render_diagnostic_text
        app.diagnostic_text = Mock()
        self.read_profile(41)
        app.start_diagnostics()
        full = self.finish()
        app._refresh_home()
        self.assertIn("google", self.surface.service_checks)
        self.click("codex")
        late = self.receipt()
        self.read_profile(42)
        app._handle_event(late)
        app.traffic.poll(app)
        self.assertFalse(self.surface.service_checks)
        self.assertFalse(app.diagnostic_busy or app.diagnostic_waiting)
        self.assertFalse(app._shareable_diagnostics())
        self.assertIn("只读", app.diagnostic_title.set.call_args.args[0])
        app.diagnostic_text.insert.reset_mock()
        app._toggle_diagnostic_details()
        rendered = "".join(call.args[1] for call in app.diagnostic_text.insert.call_args_list)
        self.assertIn(full.time.strftime("%H:%M:%S"), rendered)
        self.assertNotIn("route-link", str(app.diagnostic_text.insert.call_args_list))
        self.sync_profile(42)
        self.click("codex")
        self.finish()
        self.assertEqual(set(self.surface.service_checks), {"codex"})
        self.assertFalse(app._shareable_diagnostics())

    def test_google_recheck_after_profile_switch_cannot_relabel_old_model_log(self):
        self.read_profile(41)
        self.log_line = b"E1227 20:29:20 LOCATION_NOT_ELIGIBLE"
        self.click("google")
        self.finish()
        self.assertIn("地区限制", self.surface.service_checks["google"].model)
        self.now += 90
        self.read_profile(42)
        self.sync_profile(42)
        self.assertFalse(self.surface.service_checks)
        self.click("google")
        self.finish()
        self.app.traffic.poll(self.app)
        check = self.surface.service_checks["google"]
        self.assertIn("测速通过", check.entry)
        with self.subTest(log="before switch"):
            self.assertNotIn("地区限制", check.model)
        self.now += 60
        self.log_line = b"E1227 20:32:10 LOCATION_NOT_ELIGIBLE"
        self.click("google")
        self.finish()
        with self.subTest(log="after switch"):
            self.assertIn("地区限制", self.surface.service_checks["google"].model)

    def test_full_report_loses_authority_when_every_selected_exit_gets_a_new_runtime_id(self):
        app = self.app
        del app._render_diagnostic_text
        app.diagnostic_text = Mock()
        self.read_profile(41)
        app.data["日本 A"]["id"] = "old"
        self.sync_profile(41)
        app.start_diagnostics()
        self.finish()
        app._refresh_home()
        self.assertTrue(app._shareable_diagnostics())
        self.assertIn("google", self.surface.service_checks)
        fresh = deepcopy(dict(app.data))
        fresh["日本 A"]["id"] = "new"
        self.api.proxies.return_value = fresh
        self.sync_profile(41)
        app.traffic.poll(app)
        self.assertEqual(app.data["日本 A"]["id"], "new")
        self.assertNotIn("google", self.surface.service_checks)
        app.copy_diagnostics()
        self.assertFalse(app.root.clipboard_append.called, "旧出口自查仍能复制到剪贴板")
        self.assertFalse(app._shareable_diagnostics())
        with patch("main.filedialog.asksaveasfilename", return_value="") as choose:
            app.export_diagnostics()
            choose.assert_not_called()
        self.assertIn("只读", app.diagnostic_title.set.call_args.args[0])
        app.diagnostic_text.insert.reset_mock()
        app._toggle_diagnostic_details()
        details = "".join(call.args[1] for call in app.diagnostic_text.insert.call_args_list)
        self.assertIn("完整自查", details)
        self.assertIn("Antigravity", details)
        self.assertNotIn("route-link", str(app.diagnostic_text.insert.call_args_list))
        app.start_diagnostics()
        self.finish()
        self.assertTrue(app._shareable_diagnostics())

    def test_pending_profile_scan_is_read_only_and_only_post_sync_model_events_return(self):
        app = self.app
        self.read_profile(41)
        self.read_profile(42)
        self.now += 60
        self.log_line = b"E1227 20:30:50 LOCATION_NOT_ELIGIBLE"
        app.start_diagnostics()
        self.finish()
        self.assertFalse(app._shareable_diagnostics())
        self.assertFalse(any(f.code == "model.region" for f in app._diagnostic_history().findings))
        self.sync_profile(42)
        self.now += 20
        app.start_diagnostics()
        self.finish()
        self.assertTrue(app._shareable_diagnostics())
        self.assertFalse(any(f.code == "model.region" for f in app.diagnostic_report.findings))
        self.log_line = b"E1227 20:31:10 LOCATION_NOT_ELIGIBLE"
        self.sync_profile(42)
        app.start_diagnostics()
        self.finish()
        self.assertTrue(any(f.code == "model.region" for f in app.diagnostic_report.findings))

    def test_pending_scan_finishing_after_profile_sync_cannot_regain_authority(self):
        self.read_profile(41)
        self.read_profile(42)
        self.app.start_diagnostics()
        late = self.receipt()
        self.sync_profile(42)
        self.app._handle_event(late)
        self.assertFalse(self.app._shareable_diagnostics())
        self.assertTrue(self.app._diagnostic_history().read_only)
        self.assertFalse(self.app.diagnostic_busy)

    def test_rotation_invalidates_inflight_report_and_rejects_earlier_google_log(self):
        self.read_profile(41)
        self.app.data["日本 A"]["id"] = "original"
        self.sync_profile(41)
        self.log_line = b"E1227 20:29:50 LOCATION_NOT_ELIGIBLE"
        self.app.start_diagnostics()
        late = self.receipt()
        fresh = deepcopy(dict(self.app.data))
        fresh["日本 A"]["id"] = "replacement"
        self.api.proxies.return_value = fresh
        self.sync_profile(41)
        self.app._handle_event(late)
        self.assertTrue(self.app._diagnostic_history().read_only)
        self.assertFalse(self.app._shareable_diagnostics())
        self.now += 15
        self.click("google")
        self.finish()
        self.assertNotIn("地区限制", self.surface.service_checks["google"].model)

    def test_current_google_exit_change_starts_new_log_window_without_profile_switch(self):
        self.read_profile(41)
        self.sync_profile(41)
        self.log_line = b"E1227 20:29:10 LOCATION_NOT_ELIGIBLE"
        self.click("google")
        self.finish()
        fresh = deepcopy(dict(self.app.data))
        fresh[self.app.s.route_bindings["google"]]["now"] = "日本 B"
        self.api.proxies.return_value = fresh
        self.sync_profile(41)
        self.now += 15
        self.click("google")
        self.finish()
        self.assertNotIn("地区限制", self.surface.service_checks["google"].model)

    def test_unselected_backup_id_change_keeps_current_report_and_google_log(self):
        self.read_profile(41)
        self.sync_profile(41)
        self.log_line = b"E1227 20:29:40 LOCATION_NOT_ELIGIBLE"
        self.app.start_diagnostics()
        self.finish()
        fresh = deepcopy(dict(self.app.data))
        fresh["日本 B"]["id"] = "new backup"
        self.api.proxies.return_value = fresh
        self.sync_profile(41)
        self.assertTrue(self.app._shareable_diagnostics())
        self.click("google")
        self.finish()
        self.assertIn("地区限制", self.surface.service_checks["google"].model)

    def test_click_dispatches_only_selected_service_and_keeps_home(self):
        app = self.app
        for slot in diagnostics.SERVICE_SLOTS:
            with self.subTest(slot=slot):
                self.click(slot)
                self.assertEqual(self.surface.model.measuring, "service/" + slot)
                self.assertTrue(app.diagnostic_busy)
                self.assertEqual(self.finish().service_slot, slot)
                self.assertEqual(self.scan.call_args.kwargs["service_slot"], slot)
                self.assertIn(slot, self.surface.service_checks)
                self.assertFalse(self.surface.model.measuring)
        self.assertEqual(self.scan.call_count, len(diagnostics.SERVICE_SLOTS))
        self.assertNotIn("gstatic", str(self.api.delay.call_args_list))
        self.assertNotIn("custom.invalid", str(self.api.delay.call_args_list))
        app.select_page.assert_not_called()
        app.root.deiconify.assert_not_called()
        app.launch_multi.assert_not_called()
        app.save.assert_not_called()
        self.assertIsNone(app.diagnostic_report)
        self.assertTrue(app.s.paused)

    def test_keyboard_uses_visible_slot_and_rejects_changed_action(self):
        surface = self.surface
        surface.focus_key = "service"
        surface._shown_actions = {"service": surface._action_identity("service")}
        surface.slot = "muse"
        surface._key(NS(keysym="Return", state=0))
        self.dispatch.assert_not_called()
        surface._shown_actions = {"service": surface._action_identity("service")}
        surface._key(NS(keysym="Return", state=0))
        self.assertEqual(self.finish().service_slot, "muse")
        self.app.launch_multi.assert_not_called()

    def test_busy_retains_slot_rejects_second_click_and_never_runs_full(self):
        self.busy()
        self.click("claude")
        self.click("muse")
        self.assertTrue(self.app.diagnostic_waiting)
        self.assertFalse(self.work)
        self.assertEqual(self.surface.model.measuring, "service/claude")
        self.release()
        self.click("codex")
        self.assertEqual(self.finish().service_slot, "claude")
        self.assertEqual(self.scan.call_count, 1)
        self.assertEqual(self.api.service_probe.call_count, 2)
        self.api.delay.assert_not_called()
        self.app.select_page.assert_not_called()
        self.assertEqual(set(self.surface.service_checks), {"claude"})

    def test_click_guard_and_queue_reject_changed_leaf(self):
        group = self.app.s.route_bindings["google"]
        self.app.data[group]["now"] = "日本 B"
        self.click("google")
        self.assertFalse(self.work)
        self.busy()
        self.click("google")
        self.app.data[group]["now"] = "日本 A"
        self.release()
        self.assertFalse(self.app.diagnostic_waiting)
        self.assertFalse(self.surface.model.measuring)
        self.dispatch.assert_not_called()
        self.click("google")
        self.assertEqual(self.finish().service_slot, "google")

    def test_full_report_is_preserved_and_routes_only_does_not_refresh_cards(self):
        app = self.app
        app.start_diagnostics()
        full = self.finish()
        app._refresh_home()
        before = dict(self.surface.service_checks)
        self.assertEqual(set(before), set(main.ROUTE_ORDER))
        self.now += 100
        self.api.delay.return_value = None
        self.click("codex")
        self.finish()
        self.assertIs(app.diagnostic_report, full)
        self.assertTrue(app._shareable_diagnostics())
        self.assertEqual(self.surface.service_checks["google"], before["google"])
        self.assertIn("未通过", self.surface.service_checks["codex"].entry)
        after = dict(self.surface.service_checks)
        self.api.reset_mock()
        self.now += 100
        app.start_diagnostics(routing_only=True)
        self.assertTrue(self.finish().routing_only)
        self.api.delay.assert_not_called()
        self.api.service_probe.assert_not_called()
        app.traffic.poll(app)
        self.assertEqual(self.surface.service_checks, after)
        self.now += 701
        app.traffic.poll(app)
        self.assertEqual(set(self.surface.service_checks), {"codex"})
        self.now += 100
        app.traffic.poll(app)
        self.assertFalse(self.surface.service_checks)
        self.assertIsNone(app.traffic.worker)

    def test_success_notice_describes_the_entry_instead_of_proxy_inventory(self):
        self.click("codex")
        report = self.finish()
        self.assertEqual(self.surface.service_checks["codex"].tone, "text")
        message = self.app.display.call_args.args[0]
        self.assertNotIn("个节点及策略组", message)
        self.assertRegex(message, r"测速通过|入口可达|检查通过|[0-9]+\s*ms")
        self.assertIn("probe.delay", {f.code for f in report.findings})

    def test_manual_only_domestic_selection_change_retires_old_target(self):
        app = self.app
        self.click("google")
        self.finish()
        self.click("domestic")
        self.finish()
        self.assertIsNone(app.diagnostic_report)
        self.assertIn("domestic", self.surface.service_checks)
        self.assertTrue(app.save(domestic_probe_domains=()))
        self.write.assert_called_once()
        app._refresh_home()
        app.traffic.poll(app)
        self.assertFalse(self.surface.model.line("domestic").checkable)
        self.assertNotIn("domestic", self.surface.service_checks)
        self.assertIn("google", self.surface.service_checks)

    def test_timeout_change_keeps_unrelated_cards_and_expires_full_report(self):
        app = self.app
        app.start_diagnostics()
        full = self.finish()
        app._refresh_home()
        before = dict(self.surface.service_checks)
        self.assertIn("domestic", before)
        self.assertTrue(app.save(domestic_timeout_ms=8000))
        app._refresh_home()
        app.traffic.poll(app)
        self.assertIsNone(app.diagnostic_report)
        self.assertTrue(app._diagnostic_snapshot.read_only)
        self.assertEqual(app._diagnostic_snapshot.time, full.time)
        self.assertEqual(self.surface.service_checks, {k: v for k, v in before.items() if k != "domestic"})
        self.click("domestic")
        self.finish()
        self.assertIn("domestic", self.surface.service_checks)
        self.assertEqual(self.api.delay.call_args.kwargs["timeout_ms"], 8000)

    def test_meter_does_not_restore_hidden_cards_during_resync(self):
        self.click("codex")
        self.finish()
        self.app._watch_degraded = True
        self.app._refresh_home()
        self.assertFalse(self.surface.model.connected)
        self.app.traffic.poll(self.app)
        self.assertFalse(self.surface.service_checks)
        self.app._watch_degraded = False
        self.app._refresh_home()
        self.app.traffic.poll(self.app)
        self.assertIn("codex", self.surface.service_checks)

    def test_controller_failure_drops_only_requested_card_and_retry_works(self):
        app = self.app
        app.start_diagnostics()
        full = self.finish()
        app._refresh_home()
        self.api.proxies.side_effect = ValueError("控制器返回 HTTP 503")
        self.click("muse")
        self.finish()
        app.traffic.poll(app)
        self.assertNotIn("muse", self.surface.service_checks)
        self.assertIn("google", self.surface.service_checks)
        self.assertIn("503", app.display.call_args.args[0])
        self.assertIs(app.diagnostic_report, full)
        self.api.proxies.side_effect = None
        self.click("muse")
        self.finish()
        self.assertIn("muse", self.surface.service_checks)
        self.assertIs(app.diagnostic_report, full)

    def test_dispatch_refusal_and_worker_exception_release_slot_for_retry(self):
        app = self.app
        app.start_diagnostics()
        full = self.finish()
        with patch("main.start_worker", return_value=False):
            self.click("google")
        self.assertTrue(app.diagnostic_busy)
        app._handle_event(app.events.get_nowait())
        self.assertFalse(app.diagnostic_busy)
        self.assertFalse(self.surface.model.measuring)
        self.assertNotIn("google", self.surface.service_checks)
        self.assertIs(app.diagnostic_report, full)
        with patch("main.run_diagnostics", side_effect=RuntimeError("do-not-show")):
            self.click("google")
            self.assertEqual(self.finish().service_slot, "google")
        self.assertNotIn("do-not-show", app.display.call_args.args[0])
        self.assertIs(app.diagnostic_report, full)
        self.click("google")
        self.finish()
        self.assertIn("google", self.surface.service_checks)

    def test_generation_and_duplicate_receipt_cannot_overwrite_new_job(self):
        app = self.app
        self.click("google")
        first = self.receipt()
        app.generation += 1
        app._handle_event(first)
        self.assertFalse(app.diagnostic_busy)
        self.assertNotIn("google", self.surface.service_checks)
        self.click("muse")
        job = app._diagnostic_job
        app._handle_event(first)
        self.assertTrue(app.diagnostic_busy)
        self.assertIs(app._diagnostic_job, job)
        self.finish()
        self.assertEqual(set(self.surface.service_checks), {"muse"})
        app._handle_event(first)
        self.assertEqual(set(self.surface.service_checks), {"muse"})

    def test_rebind_rejects_late_limit_same_endpoint_consumes_it_once(self):
        app = self.app
        self.api.service_probe.return_value = ServiceProbe(429, 0, {"Retry-After": "55"}, {}, "controller")
        self.click("claude")
        first = self.receipt()
        app.s = replace(app.s, secret="different")
        app._handle_event(first)
        app.save.assert_not_called()
        self.assertFalse(self.surface.service_checks)
        self.click("claude")
        second = self.receipt()
        app.evidence_revision += 1
        app._handle_event(second)
        app._handle_event(second)
        app.save.assert_called_once()
        self.assertEqual(app.s.route_cooldowns["claude"], self.now + 55)
        self.assertNotIn("claude", self.surface.service_checks)

    def test_in_flight_provider_change_even_with_same_label_rejects_result(self):
        self.click("codex")
        self.finish()
        self.assertIn("codex", self.surface.service_checks)
        self.click("codex")
        result = self.receipt()
        self.app.data["日本 A"]["server"] = "new.invalid"
        self.app._handle_event(result)
        self.assertFalse(self.surface.service_checks)
        self.assertFalse(self.app.diagnostic_busy)

    def test_independent_dispatch_passes_local_controller_and_checks_provider_revision(self):
        self.build(Desktop)
        self.click("codex")
        result = self.receipt()
        self.assertIs(self.scan.call_args.kwargs["controller"], LocalController)
        self.assertTrue(result[3].independent)
        self.app.backend.core.pools.revision += 1
        self.app._handle_event(result)
        self.assertFalse(self.surface.service_checks)
        self.click("codex")
        self.finish()
        self.app.traffic.poll(self.app)
        self.assertIn("codex", self.surface.service_checks)

    def test_independent_port_review_while_waiting_does_not_leave_queue_blocked(self):
        self.build(Desktop)
        self.busy()
        self.click("muse")
        self.assertTrue(self.app.diagnostic_waiting)
        self.app.next_check = 0
        self.app.app_routes = Mock()
        self.app.rail_state_var = Mock()
        self.app.backend.core.owned = Mock(return_value=None)
        self.app._schedule_background()
        self.assertFalse(self.app._live())
        self.release()
        self.assertFalse(self.work)
        self.assertFalse(self.app.diagnostic_waiting)
        self.assertFalse(self.surface.model.measuring)
        self.app.select_page.assert_not_called()
        self.app._port_misses = 0
        self.app.backend.core.owned = Mock(return_value=True)
        self.click("muse")
        self.assertEqual(self.finish().service_slot, "muse")

    def test_independent_offline_click_stays_on_home(self):
        self.build(Desktop)
        self.app.backend.core = None
        self.click("google")
        self.app.select_page.assert_not_called()
        self.dispatch.assert_not_called()
        self.assertFalse(self.app.diagnostic_waiting)
        self.app.display.assert_called()

    def test_queued_service_does_not_probe_a_disconnected_session(self):
        self.busy()
        self.click("codex")
        self.app.current = ""
        for name in ("sync_focused_node", "hero_node_var", "hero_delay_var", "summary", "rail_state_var", "render"):
            setattr(self.app, name, Mock())
        self.app.accept(("error", self.app.generation, "offline"))
        self.assertTrue(self.app.connection_stale)
        self.release()
        self.assertFalse(self.app.diagnostic_waiting)
        self.assertFalse(self.app.diagnostic_busy)
        self.dispatch.assert_not_called()

    def test_manual_quality_measurement_is_not_cancelled_by_service_click(self):
        self.busy()
        app = self.app
        app.last_launch_kind = "quality"
        app._quality_background = False
        token = app.cancel
        self.click("codex")
        token.set.assert_not_called()
        self.assertTrue(app.diagnostic_waiting)
        self.assertFalse(self.work)
        self.release()
        self.assertEqual(self.finish().service_slot, "codex")

    def test_background_quality_also_completes_before_service_check(self):
        self.busy()
        self.app.last_launch_kind = "quality"
        self.app._quality_background = True
        token = self.app.cancel
        self.click("muse")
        self.assertFalse(self.work)
        token.set.assert_not_called()
        self.release()
        self.assertEqual(self.finish().service_slot, "muse")

    def test_invalidation_only_cancels_the_service_waiter(self):
        self.busy()
        self.app.start_diagnostics(routing_only=True)
        self.app.invalidate()
        self.assertTrue(self.app.diagnostic_waiting)
        self.release()
        self.assertTrue(self.finish().routing_only)
        self.api.delay.assert_not_called()
        self.api.service_probe.assert_not_called()

    def test_busy_connection_settings_release_service_waiter_for_retry(self):
        self.busy()
        self.click("google")
        self.app.runtime_busy = True
        self.release()
        self.assertFalse(self.work)
        self.assertFalse(self.app.diagnostic_waiting)
        self.assertFalse(self.surface.model.measuring)
        self.app.runtime_busy = False
        self.app._refresh_home()
        self.click("google")
        self.assertEqual(self.finish().service_slot, "google")

    def test_new_evidence_invalidates_full_report_retains_read_only_history(self):
        app = self.app
        app.start_diagnostics()
        full = self.finish()
        app._refresh_home()
        self.api.rules.return_value = [dict(type="Domain", payload="new.invalid", proxy="DIRECT"), *app.live_rules]
        self.click("google")
        self.finish()
        self.assertFalse(self.surface.service_checks)
        self.assertIsNone(app.diagnostic_report)
        self.assertTrue(app._diagnostic_snapshot.read_only)
        self.assertEqual(app._diagnostic_snapshot.time, full.time)
        self.assertFalse(app._shareable_diagnostics())
        self.assertEqual(app.next_node_sync, 0)

    def test_probe_detects_rotated_exit_before_home_sync_retires_prior_success(self):
        app = self.app
        self.click("google")
        self.finish()
        self.assertIn("测速通过", self.surface.service_checks["google"].entry)
        # The controller rotates during the second request, before the ordinary Home sync.
        group = app.s.route_bindings["google"]
        rotated = dict(app.data)
        rotated[group] = dict(app.data[group], now="日本 B")
        self.api.proxies.side_effect = [app.data, rotated]
        self.click("google")
        result = self.finish()
        self.assertTrue(result.stale)
        app.traffic.poll(app)
        self.assertNotIn("google", self.surface.service_checks)

    def test_controller_and_home_both_notice_a_rotation_before_receipt(self):
        self.click("google")
        self.finish()
        group = self.app.s.route_bindings["google"]
        rotated = dict(self.app.data)
        rotated[group] = dict(rotated[group], now="日本 B")
        self.api.proxies.side_effect = [self.app.data, rotated]
        self.click("google")
        event = self.receipt()
        self.assertTrue(event[3].stale)
        self.app.data = rotated
        self.app._handle_event(event)
        self.assertFalse(self.surface.service_checks)
        self.assertEqual(self.app.next_node_sync, 0)

    def test_stale_receipt_from_cancelled_generation_cannot_expire_unrelated_cards(self):
        self.click("muse")
        self.finish()
        before = dict(self.surface.service_checks)
        self.click("google")
        event = self.receipt()
        self.app.invalidate()
        self.app._handle_event((*event[:3], event[3].expired("过期"), *event[4:]))
        self.assertEqual(before, self.surface.service_checks)

    def test_controller_rate_limit_is_recorded_once_and_expires_without_switch(self):
        self.api.service_probe.return_value = ServiceProbe(429, 0, {"Retry-After": "55"}, {}, "controller")
        self.click("claude")
        self.finish()
        self.assertIn("控制器限流", self.surface.service_checks["claude"].entry)
        self.api.service_probe.assert_called_once()
        self.app.save.assert_called_once()
        self.click("claude")
        self.assertFalse(self.work)
        self.now += 56
        self.app._refresh_home()
        self.api.service_probe.return_value = ServiceProbe(200, 13, {}, {}, "controller")
        self.click("claude")
        self.finish()
        self.assertIn("测速通过", self.surface.service_checks["claude"].entry)
        self.app.save.assert_called_once()

    def test_route_only_waiter_is_not_converted_by_home_click(self):
        self.busy()
        self.app.start_diagnostics(routing_only=True)
        self.click("claude")
        self.release()
        self.assertTrue(self.finish().routing_only)
        self.assertNotIn("service_slot", self.scan.call_args.kwargs)
        self.api.delay.assert_not_called()
        self.api.service_probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()

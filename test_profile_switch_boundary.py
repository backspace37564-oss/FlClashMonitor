"""Headless user actions crossing a FlClash profile change."""
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from queue import Queue
from threading import Event, Lock
from types import SimpleNamespace as NS
from unittest import TestCase, main as run_tests
from unittest.mock import Mock, patch
import time

import main
import quality
import source_priority as priority
from classic_multisub import HydrationResult
from flclash_setup import _SelectionOrigin
from monitor import Settings, ProbeUnavailable
from quality import ProbeResult, subscription_signature
from resident_priority import ClassicScope, endpoint
from subscription_summary import Profile, Subscription, Subscriptions


HOST = "deepseek.com"
NODE = "日本 A"
TARGET = "日本 B"
GROUP = Settings().route_bindings["google"]


def summary(identity, stamp=1):
    return Subscriptions(current=Profile(identity, "同名订阅", Subscription()), catalog_stamp=stamp)


class Button:
    """Keep the actual command registered by the panel and honour its enabled state."""

    def __init__(self, parent, *, command, **kwargs):
        self.command = command
        self.state = "normal"
        self.manager = ""

    def winfo_manager(self):
        return self.manager

    def pack(self, **kwargs):
        self.manager = "pack"

    def pack_forget(self):
        self.manager = ""

    def configure(self, **kwargs):
        self.state = kwargs.get("state", self.state)

    def set_text(self, text):
        self.text = text

    def click(self):
        if self.state != "disabled":
            self.command()


class ProfileSwitchBoundary(TestCase):
    def setUp(self):
        app = self.app = main.App.__new__(main.App)
        app.s = Settings(group=GROUP, group_policies={GROUP: {}}, domestic_domains=(HOST,),
                         domestic_probe_domains=(HOST,), domestic_rules_verified=True)
        self.origin = _SelectionOrigin(Path("fixture"), 41, (1, 2, 3), app.s.api,
                                       sha256(app.s.secret.encode()).digest(), {GROUP: NODE})
        self.rows = {NODE: {"type": "Vless", "provider-name": "default"},
                     GROUP: dict(type="Selector", now=NODE, all=[NODE]),
                     "DIRECT": {"type": "Direct"}}
        app.data = main._SelectionSnapshot(deepcopy(self.rows), self.origin)
        app._selection_memory_ready = True
        app._subscription_identity = 41
        app._home_subscription = summary(41)
        app._subscription_request = app._startup_regions = app._priority_scope = None
        app._subscription_due = 0
        app.generation = app.runtime_revision = app.evidence_revision = app._probe_epoch = 1
        app.quality_signature = subscription_signature(app.data, app.s.route_bindings)
        app.runtime = {"mode": "rule"}
        app.live_rules, app.live_other_target = [], ""
        app.route_evidence, app.route_conflicts = {}, {}
        app.protection = NS(checking=False, unconfirmed=False, render=Mock(), rechecked=Mock())
        app._strict_route = main.strict_route_state(app.runtime)
        app.runtime_mode_seg, app.runtime_status_var, app.runtime_tun_sw, app.tun = Mock(), Mock(), Mock(), Mock()
        app.root, app.tray, app.group = Mock(), Mock(), {}
        app.hero_delay_var = Mock()
        app.hero_delay_var.get.return_value = ""
        app.root.state.return_value = "normal"
        app.active_page = 5
        app.events, app.switch_lock, app.cancel = Queue(), Lock(), Event()
        app.probe_coordinator, app.watch = main.ProbeCoordinator(), main.RouteWatch()
        app.closing = app.connection_stale = app.config_read_failed = app._home_failed_runtime = False
        app.runtime_loading = app.runtime_busy = app.busy = app.egress_busy = app.downloading_update = False
        app.diagnostic_busy = app.diagnostic_repairing = app.diagnostic_waiting = False
        app.pending = app.diagnostic_report = app.override_cancel = app.quality_save_job = None
        app.quality_progress = dict(completed=0, total=0, current="")
        app.quality_pending = app.dirty = False
        app.quality_last_full_scan = app._quality_retry = None
        app.quality_store = Mock()
        app._quality_blocked_until = 0
        app.quality_next_due = time.monotonic() + 1800
        app.quality_skip_count = app.next_node_sync = app.runtime_next_due = app.monitor_retry_at = 0
        app.domestic_next_due = app.domestic_retry_until = 0
        app.route_next_due, app.group_retry_until, app.domestic_health = {}, {}, {}
        app.values, app.route_results, app.initial_pools = {}, {}, {}
        app._home_measuring = app.current = app.leak_fingerprint = ""
        app._hydration = NS(managed=True, check=Mock(return_value=None), status=None)
        app.home = NS(surface=NS(model=NS(line=lambda slot: NS(
            group=app.s.route_bindings[slot], node="直连", checkable=True))))
        for method in ("display", "_refresh_home", "update_route_cards", "render", "record",
                       "select_page", "sync_focused_node", "_set_rail_state", "summary", "_set_quick",
                       "prune_quality_history", "schedule_quality_save", "_health_event",
                       "_remember_node_choices", "_refresh_mode_desc", "_refresh_tray_menu",
                       "_sync_backup_action", "update_pause_label", "save_quality_history", "_notify_tray",
                       "_release_variable_traces", "_flow_controls", "_wrap_text", "update_domain_status"):
            setattr(app, method, Mock())
        app.save_group_timing = Mock(return_value=True)
        app.earliest_due = Mock(return_value=0)
        self.jobs = []
        self.fail_next = False
        self.enterContext(patch("main.threading.Thread", side_effect=self.thread))
        self.enterContext(patch("main.CONFIG", Mock(exists=lambda: True)))
        self.write = self.enterContext(patch("main.write_config_json", return_value=None))
        self.select_mode = self.enterContext(patch("standalone.mode.select_independent"))
        self.confirm = self.enterContext(patch("main.messagebox.askyesno", return_value=True))
        self.reader = self.enterContext(patch("main.read_subscriptions", return_value=summary(41)))
        self.api = self.enterContext(patch("main.Controller")).return_value
        self.api.proxies.side_effect = lambda: deepcopy(self.rows)
        self.api.configs.return_value = {"mode": "rule", "tun": {"enable": True}}
        self.api.rules.return_value = []
        self.enterContext(patch("main.read_strict_route", return_value=None))
        self.enterContext(patch("main.read_windows_proxy_state", return_value={}))
        self.read_origin = self.enterContext(patch("main.selection_origin", return_value=self.origin))
        self.enterContext(patch("main.read_startup_profile", return_value=None))
        self.scope = self.enterContext(patch("source_priority.classic_scope", return_value=ClassicScope(41, endpoint(app.s))))
        self.direct = self.enterContext(patch("main.probe_domains", return_value={HOST: {"ok": True, "delay": 42}}))
        self.enterContext(patch("main.probe_shard", return_value={
            ("google", NODE): ProbeResult("success", 42, "node", app.s.url)}))

    def thread(self, *, target, **kwargs):
        def start():
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("worker unavailable")
            self.jobs.append(target)
        return NS(start=start)

    def drain(self):
        while not self.app.events.empty():
            self.app._handle_event(self.app.events.get_nowait())

    def complete(self):
        self.assertTrue(self.jobs, "该操作应发起后台任务")
        self.jobs.pop(0)()
        self.drain()

    def read_profile(self, identity, stamp=1):
        # Click the Home subscription action while a measurement may still be running.
        self.reader.return_value = summary(identity, stamp)
        pending = len(self.jobs)
        self.app._home_action("subscriptions", "google")
        self.assertGreater(len(self.jobs), pending)
        self.jobs.pop()()
        self.drain()

    def before_first_summary(self):
        self.app._home_subscription = Subscription()
        self.app._subscription_identity = None

    def priority_panel(self):
        app = self.app
        app._card_frames, app._text_labels, app._themed_widgets, app._muted_labels = [], [], [], []
        combo = Mock()
        combo.current.return_value = 0
        with patch.object(priority.tk.Frame, "__init__", return_value=None), \
                patch.object(priority, "tk", NS(Frame=Mock(), Label=Mock())), \
                patch.object(priority, "ttk", NS(Combobox=Mock(return_value=combo))), \
                patch("ui_kit.PillButton", Button):
            return priority.SourcePriorityPanel(None, app)

    def saved_order(self):
        return self.app.s.group_policies[GROUP].get(priority.FIELD, [])

    def assert_old_source_not_saved(self):
        old = priority.provider_key(41, "default")
        for call in self.write.call_args_list:
            saved = call.args[1].group_policies.get(GROUP, {})
            self.assertNotIn(old, saved.get(priority.FIELD, ()), "旧来源被写入了首选顺序")
        self.assertNotIn(old, self.saved_order())

    def add_target(self):
        self.rows[TARGET] = dict(self.rows[NODE])
        self.rows[GROUP]["all"].append(TARGET)
        self.app.data = main._SelectionSnapshot(deepcopy(self.rows), self.origin)
        self.app.quality_signature = subscription_signature(self.app.data, self.app.s.route_bindings)
        self.api.switch.side_effect = lambda node: self.rows[GROUP].update(now=node)

    def test_manual_click_rechecks_same_id_revision_before_write(self):
        self.add_target()
        self.read_origin.return_value = self.origin._replace(revision=(4, 5, 6))
        self.app.manual_node(TARGET)
        self.complete()
        self.api.switch.assert_not_called()
        self.assertEqual(self.rows[GROUP]["now"], NODE)
        self.assertFalse(self.app.busy)

    def test_manual_click_rechecks_profile_after_reading_nodes(self):
        self.add_target()

        def read_nodes():
            self.read_origin.return_value = self.origin._replace(profile=42)
            return deepcopy(self.rows)

        self.api.proxies.side_effect = read_nodes
        self.app.manual_node(TARGET)
        self.complete()
        self.api.switch.assert_not_called()
        self.assertFalse(self.app.busy)

    def test_confirmed_same_profile_manual_click_switches_once_and_reads_back(self):
        self.add_target()
        self.before_first_summary()
        self.app.manual_node(TARGET)
        self.read_profile(41)
        self.complete()
        self.api.switch.assert_called_once_with(TARGET)
        self.assertEqual(self.app.data[GROUP]["now"], TARGET)
        self.assertFalse(self.app.busy)

    def test_switch_during_manual_write_never_confirms_the_previous_click_on_new_profile(self):
        self.add_target()

        def switch(node):
            self.rows[GROUP]["now"] = node
            self.read_origin.return_value = self.origin._replace(profile=42)

        self.api.switch.side_effect = switch
        self.app.manual_node(TARGET)
        self.complete()
        self.api.switch.assert_called_once_with(TARGET)
        self.assertFalse(self.app.busy)
        self.assertFalse(getattr(self.app.data, "confirmed", {}).get(GROUP))
        self.app._notify_tray.assert_not_called()
        self.write.assert_not_called()

    def test_first_summary_confirms_same_snapshot_during_domestic_retest(self):
        self.before_first_summary()
        self.app._home_action("measure", "domestic")
        self.read_profile(41)
        self.complete()
        self.assertTrue(self.app.domestic_health.get(HOST, {}).get("ok"))
        self.assertFalse(self.app.busy)

    def hold_replies(self):
        """Finish one worker, pausing delivery until a second UI action has run."""
        self.jobs.pop()()
        replies = []
        while not self.app.events.empty():
            replies.append(self.app.events.get_nowait())
        self.assertTrue(replies)
        return replies

    def test_same_profile_confirmation_before_queued_rate_limit_preserves_backoff(self):
        self.before_first_summary()
        self.direct.side_effect = ProbeUnavailable("limited", 90)
        self.app._home_action("measure", "domestic")
        replies = self.hold_replies()
        self.read_profile(41)
        before = time.monotonic()
        for reply in replies:
            self.app._handle_event(reply)
        self.assertGreaterEqual(self.app.domestic_retry_until, before + 89)
        self.assertFalse(self.app.busy)

    def test_round_trip_between_profiles_does_not_revive_old_manual_result(self):
        self.app._home_action("measure", "domestic")
        replies = self.hold_replies()
        self.read_profile(42)
        self.read_profile(41)
        for reply in replies:
            self.app._handle_event(reply)
        self.assertFalse(self.app.domestic_health)
        self.assertFalse(self.app.busy)
        self.app._home_action("measure", "domestic")
        self.complete()
        self.assertTrue(self.app.domestic_health[HOST]["ok"])

    def test_same_profile_confirmation_does_not_silently_end_manual_quality(self):
        self.before_first_summary()
        self.app.launch_quality_evaluation()
        self.read_profile(41)
        self.complete()
        self.assertIsNotNone(self.app.quality_last_full_scan)
        self.assertTrue(self.app.quality_store.record.called)

    def quality_routes(self, monitored=("google",)):
        # Shared names and probe targets must not give a disabled route a
        # sample from a neighbouring route, even in the same quality batch.
        app = self.app
        policies = {}
        for slot, group in app.s.route_bindings.items():
            if slot == "domestic":
                continue
            self.rows[group] = dict(type="Selector", now=NODE, all=[NODE])
            policies[group] = dict(monitor_enabled=slot in monitored, probe_url=app.s.url)
        app.s = replace(app.s, group_policies=policies)
        app.data = main._SelectionSnapshot(deepcopy(self.rows), self.origin)
        app.quality_signature = subscription_signature(app.data, app.s.route_bindings)
        app.quality_store.data = {}
        self.api.s = app.s
        self.api.group_delay.return_value = {NODE: 45, TARGET: 55}
        self.enterContext(patch("main.probe_shard", wraps=quality.probe_shard))

    def recorded_routes(self):
        return [call.args[0] for call in self.app.quality_store.record.call_args_list]

    def quality_tick(self, when):
        # Exercise the scheduled retry, keeping unrelated polls out of this tick.
        app = self.app
        app.active_page = 0
        app._last_clock_second = int(when)
        app.next_node_sync = app.runtime_next_due = app.domestic_next_due = when + 60
        app.route_next_due = dict.fromkeys(app.s.route_bindings.values(), when + 60)
        with patch("main.time.monotonic", return_value=when), patch("main.check_groups", return_value={}):
            app._schedule_background()
            for _ in range(len(self.jobs)):
                self.complete()

    def sync_new_profile(self):
        self.read_origin.return_value = self.origin._replace(profile=42)
        self.scope.return_value = ClassicScope(42, endpoint(self.app.s))
        self.app.launch("sync")
        self.complete()

    def replace_controller_member(self):
        self.rows[TARGET] = self.rows.pop(NODE)
        for row in self.rows.values():
            if row.get("now") == NODE:
                row.update(now=TARGET, all=[TARGET])

    def test_home_shows_pending_sync_then_recovers_without_exposing_old_node(self):
        app = self.app
        del app._refresh_home
        app._home_started = app._home_runtime_read = 0
        app._pause_dirty = app._home_proxy = False
        app._home_exit_note, app._home_pools = "", {}
        app.home.surface = Mock(service_checks={})

        def overview():
            app._refresh_home()
            return app.home.surface.present.call_args.args[0]

        self.assertEqual(overview().line("google").node, NODE)
        self.read_profile(42)
        waiting = overview()
        self.assertFalse(waiting.connected)
        self.assertIn("同步", waiting.connection)
        self.assertNotEqual(waiting.line("google").node, NODE)
        self.assertFalse(waiting.line("google").checkable)
        self.replace_controller_member()
        self.sync_new_profile()
        current = overview()
        self.assertTrue(current.connected)
        self.assertEqual(current.line("google").node, TARGET)

    def test_automatic_wait_for_sync_is_quiet_then_only_scans_monitored_groups(self):
        self.quality_routes()
        self.read_profile(42)
        app = self.app
        app.display.reset_mock()
        app.launch_quality_evaluation(automatic=True)
        app.display.assert_not_called()
        self.assertFalse(self.jobs or app.busy)
        self.api.group_delay.assert_not_called()
        self.sync_new_profile()
        self.quality_tick(app.quality_next_due + 1)
        self.assertEqual(self.recorded_routes(), ["google"])

    def check_manual_after_sync(self, expected_node):
        app = self.app
        self.read_profile(42)
        app.launch_quality_evaluation()
        notice = app.display.call_args.args[0]
        self.assertIn("同步", notice)
        self.assertIn("评估", notice)
        self.assertTrue(app.quality_pending)
        self.assertFalse(self.jobs or app.busy)
        self.api.group_delay.assert_not_called()
        self.sync_new_profile()
        self.assertEqual(app.data[GROUP]["now"], expected_node)
        self.quality_tick(app.quality_next_due + 1)
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])
        self.assertEqual({c.args[2] for c in app.quality_store.record.call_args_list}, {expected_node})
        self.assertFalse(app.busy or app.quality_pending)
        self.api.switch.assert_not_called()

    def test_waiting_manual_evaluation_runs_even_if_all_groups_are_manual(self):
        self.quality_routes(())
        self.check_manual_after_sync(NODE)

    def test_waiting_manual_evaluation_follows_replaced_runtime_id(self):
        self.quality_routes(())
        self.app.data[NODE]["id"] = "old"
        self.rows[NODE]["id"] = "new"
        self.check_manual_after_sync(NODE)

    def test_waiting_manual_evaluation_uses_new_profile_members(self):
        self.quality_routes(())
        self.replace_controller_member()
        self.check_manual_after_sync(TARGET)

    def test_explicit_click_after_replacement_can_scan_new_manual_only_pool(self):
        self.quality_routes(())
        self.read_profile(42)
        self.replace_controller_member()
        self.sync_new_profile()
        self.app.launch_quality_evaluation()
        self.complete()
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])
        self.assertEqual({c.args[2] for c in self.app.quality_store.record.call_args_list}, {TARGET})

    def test_scheduled_retry_preserves_manual_scope_after_controller_rate_limit(self):
        self.quality_routes()
        app = self.app
        self.api.group_delay.side_effect = ProbeUnavailable("limited", 150)
        app.launch_quality_evaluation()
        self.complete()
        self.assertTrue(app.quality_pending)
        self.assertIn("续测", app.display.call_args.args[0])
        retry = app.quality_next_due
        self.api.group_delay.side_effect = None
        self.api.group_delay.reset_mock()
        self.quality_tick(retry - 1)
        self.api.group_delay.assert_not_called()
        self.assertFalse(self.recorded_routes())
        self.quality_tick(retry + 1)
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])
        self.assertFalse(app.quality_pending)

    def test_scheduled_retry_of_background_failure_never_adds_manual_groups(self):
        self.quality_routes()
        app = self.app
        self.api.group_delay.side_effect = ProbeUnavailable("limited", 150)
        app.launch_quality_evaluation(automatic=True)
        self.complete()
        self.assertTrue(app.quality_pending)
        self.api.group_delay.side_effect = None
        self.quality_tick(app.quality_next_due + 1)
        self.assertEqual(self.recorded_routes(), ["google"])
        self.assertFalse(app.quality_pending)

    def test_manual_request_survives_worker_dispatch_failure(self):
        self.quality_routes(())
        self.fail_next = True
        self.app.launch_quality_evaluation()
        self.drain()
        self.assertFalse(self.app.busy or self.jobs)
        self.assertTrue(self.app.quality_pending)
        self.quality_tick(self.app.quality_next_due + 1)
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])

    def test_background_quality_filters_manual_groups_but_summary_and_explicit_scan_keep_them(self):
        self.quality_routes(("google", "claude", "muse"))
        app = self.app
        self.assertEqual({slot for slot, _, _ in app._quality_groups(background=True)}, {"google"})
        self.assertEqual({slot for slot, _, _ in app._quality_groups()}, {"google", "codex", "other"})
        self.assertEqual(app.quality_summary()["total"], 3)
        app.launch_quality_evaluation(automatic=True)
        self.complete()
        self.assertEqual(self.recorded_routes(), ["google"])
        self.assertIsNotNone(app.quality_last_full_scan)
        app.quality_store.record.reset_mock()
        app.launch_quality_evaluation()
        self.complete()
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])
        self.api.switch.assert_not_called()
        self.write.assert_not_called()

    def test_background_with_no_monitored_groups_preserves_manual_results_silently(self):
        self.quality_routes(())
        app = self.app
        app.launch_quality_evaluation()
        self.complete()
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])
        previous = app.quality_last_full_scan, dict(app.quality_progress)
        app.display.reset_mock()
        self.api.reset_mock()
        app.launch_quality_evaluation(automatic=True)
        self.assertFalse(self.jobs or app.busy or app.quality_pending)
        self.api.group_delay.assert_not_called()
        app.display.assert_not_called()
        self.assertEqual((app.quality_last_full_scan, app.quality_progress), previous)
        self.assertGreater(app.quality_next_due, time.monotonic())

    def test_manual_group_cooldown_does_not_block_background_but_holds_manual_request(self):
        self.quality_routes()
        app = self.app
        deadline = time.monotonic() + 60
        app.group_retry_until[app.s.route_bindings["codex"]] = deadline
        app.launch_quality_evaluation(automatic=True)
        self.complete()
        self.assertEqual(self.recorded_routes(), ["google"])
        app.quality_store.record.reset_mock()
        app.launch_quality_evaluation()
        self.assertFalse(self.jobs)
        self.assertTrue(app.quality_pending)
        self.assertGreaterEqual(app.quality_next_due, deadline)
        self.quality_tick(deadline + 1)
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])

    def test_manual_click_during_automatic_scan_runs_once_after_background_finishes(self):
        self.quality_routes()
        app = self.app
        app.launch_quality_evaluation(automatic=True)
        app.launch_quality_evaluation()
        app.launch_quality_evaluation()
        self.assertEqual(len(self.jobs), 1)
        self.complete()
        self.assertEqual(self.recorded_routes(), ["google"])
        self.assertTrue(app.quality_pending)
        self.assertLess(app.quality_next_due, time.monotonic() + 10)
        app.quality_store.record.reset_mock()
        self.quality_tick(app.quality_next_due + 1)
        self.assertCountEqual(self.recorded_routes(), ["google", "codex", "other"])
        self.assertFalse(self.jobs or app.busy or app.quality_pending)

    def test_different_first_profile_cannot_reuse_in_flight_selection(self):
        self.before_first_summary()
        self.app.launch_quality_evaluation()
        self.read_profile(42)
        self.complete()
        self.app.quality_store.record.assert_not_called()
        self.assertFalse(self.app.busy)

    def test_same_profile_catalog_update_keeps_current_measurements(self):
        self.app._home_action("measure", "domestic")
        self.complete()
        self.app.launch_quality_evaluation()
        self.complete()
        self.assertTrue(self.app.domestic_health)
        scanned = self.app.quality_last_full_scan
        self.assertIsNotNone(scanned)
        self.read_profile(41, stamp=2)
        self.assertTrue(self.app.domestic_health[HOST]["ok"])
        self.assertEqual(self.app.quality_last_full_scan, scanned)

    def test_same_layout_new_profile_retires_domestic_status_and_schedule(self):
        self.app._home_action("measure", "domestic")
        self.complete()
        self.assertTrue(self.app.domestic_health[HOST]["ok"])
        old_due = self.app.domestic_next_due
        self.read_profile(42)
        self.assertFalse(self.app.domestic_health)
        self.assertLess(self.app.domestic_next_due, old_due)
        self.app._home_action("measure", "domestic")
        self.complete()
        self.assertTrue(self.app.domestic_health[HOST]["ok"])

    def test_same_layout_new_profile_retires_quality_progress_without_erasing_history(self):
        self.app.launch_quality_evaluation()
        self.complete()
        self.assertIsNotNone(self.app.quality_last_full_scan)
        self.assertGreater(self.app.quality_progress["completed"], 0)
        self.read_profile(42)
        self.assertIsNone(self.app.quality_last_full_scan)
        self.assertFalse(self.app.quality_progress["completed"])
        self.app.quality_store.clear.assert_not_called()

    def test_quality_sample_between_new_quota_and_new_nodes_is_not_a_scan_of_the_new_pool(self):
        # The local catalog changes first. The controller can still serve
        # the old instance for both reads surrounding the group delay.
        app = self.app
        self.rows[NODE]["id"] = app.data[NODE]["id"] = "old"
        self.api.s = app.s
        self.api.group_delay.return_value = {NODE: 51}
        self.read_profile(42)
        with patch("main.probe_shard", quality.probe_shard):
            app.launch_quality_evaluation()
            if self.jobs:
                self.complete()
        self.read_origin.return_value = self.origin._replace(profile=42)
        self.scope.return_value = ClassicScope(42, endpoint(app.s))
        self.rows[NODE]["id"] = "new"
        app.launch("sync")
        self.complete()
        self.assertEqual(app.data[NODE]["id"], "new")
        self.assertIsNone(app.quality_last_full_scan)
        self.assertFalse(app.quality_progress["completed"])
        app.quality_store.clear.assert_not_called()

    def test_old_priority_button_cannot_save_after_same_name_profile_switch(self):
        panel = self.priority_panel()
        button = panel.buttons["first"]
        self.assertEqual(button.state, "normal")
        self.read_profile(42)
        # The dialog is still showing A. The real click must revalidate without
        # depending on a repaint, even when every visible name is the same.
        button.click()
        self.assertFalse(self.saved_order())
        self.write.assert_not_called()
        self.api.switch.assert_not_called()

    def test_repeated_summary_must_not_authorize_an_older_snapshot(self):
        self.read_profile(42)
        self.read_profile(42, stamp=2)
        panel = self.priority_panel()
        panel.buttons["first"].click()
        self.assertFalse(self.saved_order())
        self.write.assert_not_called()

    def test_fresh_sync_reenables_priority_for_new_profile_without_switching_nodes(self):
        self.read_profile(42)
        self.read_origin.return_value = self.origin._replace(profile=42)
        self.scope.return_value = ClassicScope(42, endpoint(self.app.s))
        self.app.launch("sync")
        self.complete()
        self.priority_panel().buttons["first"].click()
        expected = priority.provider_key(42, "default")
        self.assertEqual(priority.validate_order(self.saved_order()), (expected,))
        self.assertTrue(self.write.called)
        self.api.switch.assert_not_called()

    def test_same_profile_summary_does_not_prevent_an_existing_priority_button_click(self):
        self.before_first_summary()
        panel = self.priority_panel()
        self.read_profile(41)
        panel.buttons["first"].click()
        self.assertEqual(priority.validate_order(self.saved_order()), (priority.provider_key(41, "default"),))
        self.assertTrue(self.write.called)

    def change_during_hydration(self, origin):
        def hydrate(*args, **kwargs):
            self.read_origin.return_value = origin
            self.scope.return_value = ClassicScope(origin.profile, endpoint(self.app.s))
            self.rows[NODE]["provider-name"] = "FILE"
            return HydrationResult(hydrated={"FILE": 1})

        self.app._hydration.check.side_effect = hydrate

    def test_profile_change_during_file_hydration_never_assigns_new_provider_to_old_profile(self):
        self.change_during_hydration(self.origin._replace(profile=42))
        self.app.launch("sync")
        self.complete()
        self.assertEqual(self.rows[NODE]["provider-name"], "FILE")
        self.assertFalse(self.app.busy)
        self.priority_panel().buttons["first"].click()
        self.assertNotIn(priority.provider_key(41, "FILE"), self.saved_order())
        self.assertNotIn(priority.provider_key(41, "FILE"), priority.source_options(self.app, GROUP))

    def test_previously_open_priority_button_after_hydration_detected_profile_change(self):
        panel = self.priority_panel()
        self.assertEqual(panel.buttons["first"].state, "normal")
        self.change_during_hydration(self.origin._replace(profile=42))
        self.app.launch("sync")
        self.complete()
        self.assertEqual(self.rows[NODE]["provider-name"], "FILE")
        # A rejected mixed read must not make the old displayed provider safe
        # to save in the gap before the next successful read.
        panel.buttons["first"].click()
        self.assert_old_source_not_saved()

    def test_same_id_summary_after_revision_change_cannot_revalidate_old_provider(self):
        self.change_during_hydration(self.origin._replace(revision=(4, 5, 6)))
        self.app.commit_form = Mock(return_value=True)
        self.app.refresh()
        self.complete()
        self.assertEqual(self.rows[NODE]["provider-name"], "FILE")
        # Even a new quota read confirming the same ID says nothing about
        # the provider that disappeared from the new revision.
        self.reader.return_value = summary(41, stamp=2)
        self.app._home_action("subscriptions", "google")
        if self.jobs:
            self.complete()
        panel = self.priority_panel()
        panel.buttons["first"].click()
        self.assert_old_source_not_saved()
        self.assertFalse(self.app.busy)

    def test_priority_recovers_after_consistent_reread_of_new_revision(self):
        self.change_during_hydration(self.origin._replace(revision=(4, 5, 6)))
        self.app.launch("sync")
        self.complete()
        self.app._hydration.check.side_effect = None
        self.app.launch("sync")
        self.complete()
        self.priority_panel().buttons["first"].click()
        self.assertEqual(priority.validate_order(self.saved_order()), (priority.provider_key(41, "FILE"),))
        self.api.switch.assert_not_called()

    def test_background_monitor_recovers_profile_without_opening_home(self):
        # In the node list the Home quota poll is normally inactive. A due
        # monitored group must not keep preempting recovery of the new list.
        app = self.app
        app.active_page = 0
        app._last_clock_second = 0
        app._last_clock_state = None
        app._refresh_countdown = Mock()
        self.assertIn(GROUP, app.due_groups())
        self.read_origin.return_value = self.origin._replace(profile=42)
        self.scope.return_value = ClassicScope(42, endpoint(app.s))
        self.reader.return_value = summary(42)
        self.api.rules.return_value = [dict(type="GeoSite", payload="google", proxy=GROUP)]
        expected = priority.provider_key(42, "default")
        with patch("main.time.monotonic", return_value=time.monotonic()) as clock, \
                patch("main.check_groups", return_value={}):
            for _ in range(7):
                clock.return_value += 5
                app._schedule_background()
                for _ in range(len(self.jobs)):
                    self.complete()
                if expected in priority.source_options(app, GROUP):
                    break
        self.priority_panel().buttons["first"].click()
        self.assertEqual(priority.validate_order(self.saved_order()), (expected,))
        self.api.switch.assert_not_called()

    def test_same_profile_confirmation_keeps_manual_runtime_refresh(self):
        self.before_first_summary()
        self.app.refresh_runtime(manual=True)
        self.read_profile(41)
        self.complete()
        self.assertTrue(self.app.runtime["tun"]["enable"])
        self.assertFalse(self.app.runtime_loading)

    def test_sync_discovers_new_profile_before_home_and_rejects_old_quota_and_runtime(self):
        self.app._home_action("subscriptions", "google")
        self.app.refresh_runtime(manual=True)
        self.read_origin.return_value = self.origin._replace(profile=42)
        self.scope.return_value = ClassicScope(42, endpoint(self.app.s))
        self.app.launch("sync")
        self.jobs.pop()()
        self.drain()
        self.complete()
        self.complete()
        self.assertFalse(self.app.runtime.get("tun", {}).get("enable"))
        self.assertFalse(self.app.runtime_loading)
        self.priority_panel().buttons["first"].click()
        self.assertEqual(priority.validate_order(self.saved_order()), (priority.provider_key(42, "default"),))

    def start_runtime_write(self):
        self.app.runtime = {"mode": "global"}
        self.api.set_mode.return_value = {"mode": "rule"}
        self.app.set_core_mode("rule")
        self.assertTrue(self.app.runtime_busy)

    def test_switch_to_independent_waits_for_runtime_write(self):
        self.start_runtime_write()
        self.app.switch_client_mode()
        self.select_mode.assert_not_called()
        self.app.root.destroy.assert_not_called()
        self.assertFalse(self.app.closing)

    def test_runtime_write_started_inside_confirmation_cancels_handoff_and_allows_retry(self):
        def confirm(*args, **kwargs):
            self.start_runtime_write()
            return True

        self.confirm.side_effect = confirm
        self.app.switch_client_mode()
        self.assertTrue(self.confirm.called)
        self.select_mode.assert_not_called()
        self.app.root.destroy.assert_not_called()
        self.assertFalse(self.app.closing)
        self.confirm.side_effect = None
        self.complete()
        self.api.set_mode.assert_called_once_with("rule")
        if self.jobs:
            self.complete()
        self.app.switch_client_mode()
        self.select_mode.assert_called_once_with(True)
        self.app.root.destroy.assert_called_once()

    def test_subscription_click_after_start_failure_can_read_another_profile(self):
        self.fail_next = True
        self.app._home_action("subscriptions", "google")
        self.drain()
        self.assertFalse(self.fail_next)
        self.read_profile(42)
        self.assertEqual(self.app._home_subscription.current.identity, 42)

    def test_refresh_click_after_start_failure_can_publish_fresh_nodes(self):
        self.app.commit_form = Mock(return_value=True)
        self.fail_next = True
        self.app.refresh()
        self.drain()
        self.assertFalse(self.fail_next)
        self.rows[NODE]["provider-name"] = "FILE"
        self.app.refresh()
        self.complete()
        self.assertEqual(self.app.data[NODE]["provider-name"], "FILE")
        self.assertFalse(self.app.busy)


if __name__ == "__main__":
    run_tests()

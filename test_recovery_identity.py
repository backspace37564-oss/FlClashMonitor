"""Offline classic startup, from local profile reads to the worker result callback."""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import queue
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import flclash_setup as setup
import main
import monitor
from recovery import StartupRegions
from subscription_summary import read_startup_profile
from test_regressions import immediate_thread, selector
from test_startup_regions import ControllerFixture, fixture, GB, GB2, US, US2


class RecoveryIdentityTest(unittest.TestCase):
    def setUp(self):
        work = Path(__file__).resolve().parent / "work"
        work.mkdir(exist_ok=True)
        folder = TemporaryDirectory(dir=work)
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "profiles").mkdir()
        self.yaml = self.root / "profiles" / "41.yaml"
        self.yaml.write_text("fixture", encoding="utf8")
        settings, self.live = fixture(now=US)
        self.s = replace(settings, secret="fixture")
        self.g = self.s.group
        self.other = self.s.known_bindings["google"]
        self.db = sqlite3.connect(self.root / "database.sqlite", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            PRAGMA user_version=26;
            CREATE TABLE profiles(id INTEGER PRIMARY KEY,type,extend_type,script_id,selected_map);
            INSERT INTO profiles VALUES(41,'file','standard',NULL,'{}');
        """)
        self.save({self.g: US2})
        prefs = {"currentProfileId": 41, "patchClashConfig": {
            "secret": self.s.secret, "external-controller": "127.0.0.1:9090"}}
        (self.root / "shared_preferences.json").write_text(
            json.dumps({"flutter.config": json.dumps(prefs)}), encoding="utf8")
        self.api = ControllerFixture(self.s, self.live)
        for name, value in (
            ("flclash_setup.find_root", lambda: self.root),
            # Provider attribution must use this same disposable store, not
            # discover a different installed client's subscription metadata.
            ("flclash_setup.find_client_root", lambda: self.root),
            ("subscription_summary.find_root", lambda: self.root),
            ("main.Controller", self.api.connect), ("monitor.Controller", self.api.connect),
            ("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)),
            ("main.CONFIG", self.yaml),
        ):
            scope = patch(name, value)
            scope.start()
            self.addCleanup(scope.stop)
        self.clock = time.monotonic()
        clock = patch("main.time.monotonic", side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def save(self, choices):
        with closing(sqlite3.connect(self.root / "database.sqlite", isolation_level=None)) as db:
            db.execute("UPDATE profiles SET selected_map=?", (json.dumps({"foreign": "keep", **choices}),))

    def saved(self):
        return json.loads(self.db.execute("SELECT selected_map FROM profiles").fetchone()[0])

    def app(self):
        # Exercise App's scheduler, workers, snapshot and event handlers without constructing Tk.
        a = object.__new__(main.App)
        a.s, a.data, a.values, a.group = self.s, {}, {}, {}
        a.events, a.generation, a.cancel, a.switch_lock = queue.Queue(), 1, threading.Event(), threading.Lock()
        a.runtime, a.live_rules, a.live_other_target = {"mode": "rule"}, self.api.routes, ""
        a.route_evidence = main.route_rule_findings(self.s, a.live_rules)
        a.group_retry_until, a.route_next_due, a.route_results = {}, {}, {}
        a._startup_regions = StartupRegions(a.s, self.clock, require_profile=True)
        a._selection_memory_ready, a._remembered_selection_signature = True, None
        a.pending = a.override_cancel = None
        a.quality_signature, a.active_page, a.current = "", 0, ""
        a.runtime_next_due = a.quality_next_due = a.domestic_next_due = float("inf")
        a.root, a.summary, a.hero_delay_var = Mock(), Mock(), Mock()
        a.root.state.return_value = "withdrawn"
        a.hero_delay_var.get.return_value = ""
        a._quality_blocked_until = a.domestic_retry_until = a._last_clock_second = 0
        a._last_clock_state = ()
        a.busy = a.runtime_busy = a.runtime_loading = a.connection_stale = a.config_read_failed = False
        a.diagnostic_busy = a.diagnostic_waiting = a.diagnostic_repairing = a.egress_busy = False
        a.dirty = a.closing = a.updating = a._home_failed_runtime = False
        for name in ("display", "record", "render", "_observe_evidence", "sync_focused_node",
                     "_set_rail_state", "prune_quality_history", "_poll_subscriptions",
                     "update_route_cards", "_refresh_countdown"):
            setattr(a, name, Mock())
        a.launch("refresh")
        self.drain(a)
        return a

    def drain(self, a):
        while not a.events.empty():
            event = a.events.get_nowait()
            self.assertNotIn(event[0], ("error", "selection_stale"), event)
            a.accept(event)
        self.assertFalse(a.busy)

    def tick(self, a, seconds=0):
        self.clock += seconds
        a._schedule_background()
        self.drain(a)

    def settle(self, a):
        for seconds in (0, 1, 2):
            self.tick(a, seconds)
            self.assertFalse(self.api.writes)
        self.tick(a)

    def test_saved_b_replaces_provisional_a_once_even_in_tray_with_daily_switching_off(self):
        self.live[self.g]["all"].append("美国 03")
        self.live["美国 03"] = {"type": "Vless"}
        a = self.app()
        self.assertIn(self.g, a._startup_regions.reserved)
        self.assertFalse(a._remember_node_choices(a.data))
        self.assertEqual(self.saved()[self.g], US2)
        self.settle(a)
        self.assertEqual(self.api.queries, [(self.g, US2)])
        self.assertEqual(self.api.writes, [(self.g, US2)])
        self.assertEqual(a.data[self.g]["now"], US2)
        self.assertTrue(monitor.settings_for_group(a.s, self.g).paused)
        self.live[self.g]["now"] = US
        self.tick(a, 26)
        self.tick(a, 26)
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(self.saved(), {self.g: US2, "foreign": "keep"})

    def test_saved_timeout_keeps_a_without_trying_a_third_or_erasing_b(self):
        self.live[self.g]["all"].append("美国 03")
        self.live["美国 03"] = {"type": "Vless"}
        self.api.delays[US2] = None
        a = self.app()
        self.settle(a)
        self.tick(a, 26)
        self.assertFalse(self.api.writes)
        self.assertEqual(self.api.queries, [(self.g, US2)])
        self.assertEqual(self.live[self.g]["now"], US)
        self.assertEqual(self.saved()[self.g], US2)

    def test_startup_prefers_measured_then_saved_within_tier_then_latency(self):
        for measured_ms, saved_measured, target in (
            (310, False, US), (None, False, US2), (310, True, US2), (650, False, US),
        ):
            with self.subTest(measured=measured_ms, saved_measured=saved_measured):
                self.live[self.g]["now"] = GB
                self.live[US]["_exit"] = ("美国", time.time() + 600)
                if saved_measured:
                    self.live[US2]["_exit"] = ("美国", time.time() + 600)
                else:
                    self.live[US2].pop("_exit", None)
                self.save({self.g: US2})
                self.api.writes.clear()
                self.api.delays.update({US: measured_ms, US2: 400 if saved_measured else 50})
                self.settle(self.app())
                self.assertEqual(self.api.writes, [(self.g, target)])
                self.assertEqual(self.saved()[self.g], target)

    def test_daily_uses_reachable_measured_tier_after_group_threshold(self):
        for mode, measured_ms, target in (
            ("阈值切换", 310, US), ("阈值切换", 501, US2), ("阈值切换", None, US2),
            ("速度优先", 310, US), ("稳住 IP", 501, US), ("稳住 IP", None, US2),
        ):
            with self.subTest(mode=mode, measured=measured_ms):
                s, data = fixture(mode=mode, enabled=True, auto=True, now=GB)
                data[US]["_exit"] = ("美国", time.time() + 600)
                api = ControllerFixture(s, data)
                api.delays.update({US: measured_ms, US2: 50})
                api.check(startup=False)
                self.assertEqual(api.writes, [(s.group, target)])

    def test_saved_inference_cannot_jump_a_full_batch_of_measured_candidates(self):
        nodes = [f"线路 {i}" for i in range(10)]
        self.live[self.g] = selector(GB, US2, *nodes)
        for node in nodes:
            self.live[node] = {"type": "Vless", "_exit": ("美国", time.time() + 600)}
            self.api.delays[node] = 310
        self.api.delays[US2] = 50
        self.settle(self.app())
        self.assertCountEqual(self.api.queries, [(self.g, n) for n in nodes])
        self.assertEqual(self.api.writes, [(self.g, nodes[0])])

    def test_paused_manual_choice_survives_resume_and_restart_without_seeding_a_sibling(self):
        self.s = replace(self.s, paused=True)
        self.live[self.g]["now"] = US2
        self.s.group_policies[self.other]["regions"] = ["美国"]
        self.live[self.other] = selector(US, US2)
        a = self.app()
        a.launch("manual", US)
        self.drain(a)
        self.assertTrue(a.s.paused)
        self.assertEqual(self.saved(), {self.g: US, "foreign": "keep"})
        self.s = replace(self.s, paused=False)
        self.live[self.g]["now"] = US2
        self.api.writes.clear()
        self.settle(self.app())
        self.assertEqual(self.api.writes, [(self.g, US)])

    def test_paused_manual_selection_cannot_overwrite_a_concurrent_client_change(self):
        self.s = replace(self.s, paused=True)
        self.live[self.g]["now"] = US2
        a = self.app()
        a.launch("manual", US)
        self.save({self.g: GB2})
        self.drain(a)
        self.assertEqual(self.saved(), {self.g: GB2, "foreign": "keep"})

    def test_profile_replacement_under_the_same_id_during_daily_check_blocks_writes(self):
        self.s.group_policies[self.g].update(monitor_enabled=True, auto_switch_enabled=True)
        self.live[self.g]["now"] = GB
        self.api.on_probe = lambda: self.yaml.write_text("reloaded new provider", encoding="utf-8")
        origin = setup.selection_origin(self.s)
        self.assertIsNotNone(origin)
        data = main._SelectionSnapshot(deepcopy(self.live), origin)
        results = monitor.check_groups(self.s, [self.g], data, lambda: True, lambda _: None,
                                       before_switch=main.verify_switch_route)
        self.assertIn("订阅或选点", results[self.g].error)
        self.assertFalse(self.api.writes)

    def test_two_manual_switches_in_a_row_persist_only_the_latest_across_restart(self):
        self.save({self.g: US})
        a = self.app()
        for target in (US2, US):
            a.launch("manual", target)
            self.drain(a)
            self.assertEqual(self.saved()[self.g], target)
        self.live[self.g]["now"] = US2
        self.api.writes.clear()
        self.settle(self.app())
        self.assertEqual(self.api.writes, [(self.g, US)])

    def test_controller_rebind_during_probe_revokes_the_startup_write(self):
        a = self.app()
        self.api.on_probe = lambda: setattr(a, "s", replace(self.s, api="http://127.0.0.1:9900"))
        self.settle(a)
        self.assertEqual(self.api.queries, [(self.g, US2)])
        self.assertFalse(self.api.writes)
        self.assertEqual(self.saved()[self.g], US2)

    def test_inferred_preference_cannot_displace_measured_current(self):
        self.live[US]["_exit"] = ("美国", time.time() + 600)
        self.api.delays.update({US: 310, US2: 50})
        a = self.app()
        for seconds in (1, 2, 4, 8, 4, 26):
            self.tick(a, seconds)
        self.assertFalse(self.api.queries or self.api.writes)
        self.assertEqual(self.saved()[self.g], US2)

    def test_outside_returns_to_pool_and_remembers_confirmed_exit_while_sibling_is_loading(self):
        self.save({self.g: GB, self.other: US2})
        self.live[self.g]["now"] = GB
        self.s.group_policies[self.other]["regions"] = ["美国"]
        del self.live[self.other]
        a = self.app()
        self.tick(a)
        self.assertEqual(self.api.writes, [(self.g, US)])
        self.assertEqual(set(a._startup_regions.remaining), {self.other})
        self.assertEqual(self.saved(), {self.g: US, self.other: US2, "foreign": "keep"})
        self.assertNotIn((self.g, GB), self.api.queries)

    def test_only_stable_in_pool_exit_can_replace_a_known_outside_record(self):
        self.save({self.g: GB})
        a = self.app()
        for seconds in (1, 2, 4, 8):
            self.tick(a, seconds)
            self.assertEqual(self.saved()[self.g], GB)
        self.live[self.g]["now"] = US2
        self.tick(a, 4)
        self.assertEqual(self.saved()[self.g], GB)
        for seconds in (1, 2, 4, 8, 4):
            self.tick(a, seconds)
        self.assertEqual(self.saved()[self.g], US2)
        self.assertFalse(self.api.writes or self.api.queries)

    def test_daily_speed_mode_cannot_trade_a_measured_exit_for_an_inferred_one(self):
        s, data = fixture(mode="速度优先", now=US, enabled=True, auto=True)
        data[US]["_exit"] = ("美国", time.time() + 600)
        api = ControllerFixture(s, data)
        api.delays.update({US: 310, US2: 50})
        api.check(startup=False)
        self.assertIn((s.group, US2), api.queries)
        self.assertFalse(api.writes)

    def test_manual_reselect_of_a_supersedes_b_while_other_group_still_pending(self):
        self.s.group_policies[self.other]["regions"] = ["美国"]
        self.live[self.other] = selector(GB, US, US2)
        self.save({self.g: US2, self.other: US2})
        a = self.app()
        a.launch("manual", US)
        self.drain(a)
        self.assertEqual(self.saved()[self.g], US)
        self.assertNotIn(self.g, a._startup_regions.remaining)
        self.settle(a)
        self.assertEqual(self.api.writes, [(self.other, US2)])
        self.assertEqual(self.saved()[self.other], US2)

    def test_native_change_between_get_and_callback_is_per_group_even_on_first_read(self):
        self.s.group_policies[self.other]["regions"] = ["美国"]
        self.live[self.other] = selector(GB, US)
        self.api.on_read = lambda: self.save({self.g: GB2})
        a = self.app()
        self.api.on_read = None
        self.tick(a)
        self.assertEqual(self.api.writes, [(self.other, US)])
        self.assertEqual(self.saved(), {self.g: GB2, self.other: US, "foreign": "keep"})

    def test_manual_change_during_probe_or_lost_ack_never_reissues(self):
        self.api.on_probe = lambda: self.save({self.g: GB2})
        a = self.app()
        self.settle(a)
        self.tick(a, 26)
        self.assertFalse(self.api.writes)
        self.assertEqual(self.saved()[self.g], GB2)
        self.api.on_probe = None
        self.save({self.g: US2})
        self.api.on_write = Mock(side_effect=TimeoutError("ack lost"))
        a = self.app()
        self.settle(a)
        self.tick(a, 26)
        self.assertEqual(self.api.writes, [(self.g, US2)])
        self.assertEqual(self.saved()[self.g], US2)

    def test_unverified_or_invalid_preference_cannot_replace_a(self):
        for case in ("missing", "outside", "rules", "direct", "cooldown", "paused", "pinned", "changed"):
            with self.subTest(case=case):
                s, data = fixture(now=US, paused=case == "paused", pinned=US2 if case == "pinned" else "")
                s = replace(s, secret=self.s.secret)
                if case == "cooldown":
                    s.route_cooldowns["codex"] = time.time() + 1000
                if case == "missing":
                    del data[US2]
                if case == "outside":
                    data[US2]["_exit"] = ("英国", time.time() + 1000)
                if case == "direct":
                    data[US2]["type"] = "Direct"
                w = StartupRegions(s, self.clock, require_profile=True)
                source = read_startup_profile(s, self.root)
                w.record_profile(source, self.clock)
                origin = setup.selection_origin(s, self.root)
                observed = main._SelectionSnapshot(data, origin)
                rules = {} if case == "rules" else {"codex": Mock(level="ok")}
                for seconds in (0, 1, 3):
                    w.observe(s, observed, self.clock + seconds, rules)
                groups = w.take(s, self.clock + 3, rules, {})
                if case != "changed":
                    self.assertFalse(groups)
                    continue
                self.assertEqual(groups, (self.g,))
                job = w.begin(observed, groups, lambda: s, self.clock + 3, classic=True,
                              read_profile=lambda: source)
                api = ControllerFixture(s, deepcopy(data))
                api.on_probe = lambda: api.data[US2].update(id="different")
                api.check(startup=job)
                self.assertFalse(api.writes)

    def test_old_snapshot_cannot_undo_native_pick_or_deletion_but_sibling_can_commit(self):
        self.s.group_policies[self.other]["regions"] = ["美国"]
        self.live[self.other] = selector(US)
        for newer in ({self.g: GB2}, {}):
            self.save({self.g: US2})
            origin = setup.selection_origin(self.s, self.root)
            self.save(newer)
            self.assertFalse(setup.remember_current_selections(
                self.root, self.s, self.live, expected=origin, confirmed={self.g, self.other}))
            self.assertEqual(self.saved(), {**newer, self.other: US, "foreign": "keep"})
        origin = setup.selection_origin(self.s, self.root)
        self.yaml.write_text("updated fixture", encoding="utf8")
        self.assertFalse(setup.remember_current_selections(self.root, self.s, self.live, expected=origin))
        self.assertNotIn(self.g, self.saved())

    def test_explicit_empty_outside_indirect_and_mismatched_pin_never_seed_memory(self):
        for case in ("empty", "outside", "indirect", "pin", "shared", "missing", "awaiting", "cooldown"):
            with self.subTest(case=case):
                s, data = fixture(now=GB if case == "outside" else US,
                                  areas=() if case == "empty" else ("美国",),
                                  pinned=US2 if case == "pin" else "")
                if case == "indirect":
                    data[US] = selector(US2)
                if case == "shared":
                    s.route_bindings["google"] = self.g
                if case == "missing":
                    data[US] = {}
                if case == "awaiting":
                    s.group_policies[self.g]["awaiting_initial_regions"] = True
                if case == "cooldown":
                    s.route_cooldowns["codex"] = time.time() + 1000
                self.assertNotIn(self.g, setup.current_selection_choices(s, data))

    def test_full_override_skips_provisional_group_then_rechecks_a_new_snapshot(self):
        a = self.app()
        for groups in (set(a.s.known_bindings.values()) - a._startup_regions.memory_blocked, {self.g}):
            snapshot, _ = setup.capture_selections(self.root, a.s, (41, "standard", None, 26),
                                                   controller=self.api.connect, seed_groups=groups)
            self.assertIsNone(snapshot)
        self.assertEqual(self.saved()[self.g], US2)
        a._startup_regions = None
        a.group, a.mode_seg, a.bind_source = MagicMock(), Mock(), "fixture"
        for name in ("_reset_connection", "ensure_route_policies", "refresh_route_settings", "save_group_timing",
                     "_refresh_group_timing", "_refresh_mode_desc", "refresh_runtime", "select_page", "save"):
            setattr(a, name, Mock(return_value=True))
        a.accept(("bind_result", a.generation, deepcopy(self.live), True, False))
        self.assertTrue(a._startup_regions.profile_wait)
        self.assertEqual(a.next_node_sync, 0)
        self.assertFalse(self.api.writes)
        self.tick(a)
        self.settle(a)
        self.assertEqual(self.api.writes, [(self.g, US2)])

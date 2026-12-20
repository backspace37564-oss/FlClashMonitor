"""Cold-start area alignment. The fake controller never accesses a live user profile."""

from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

import main
import monitor
import flclash_setup
from recovery import StartupRegions
from subscription_summary import StartupProfile, read_startup_profile
from test_regressions import example_data, selector, standard_rules

US = "美国 01"
US2 = "🇺🇸 US 02"
GB = "英国 01"
GB2 = "🇬🇧 London 02"
SLOTS = ("google", "codex", "claude", "muse", "other")


def fixture(
    *,
    slot="codex",
    areas=("美国",),
    auto=False,
    enabled=False,
    mode="阈值切换",
    now=GB,
    pinned="",
    paused=False,
    interval=3600,
):
    groups = monitor.DEFAULT_ROUTE_BINDINGS
    group = groups[slot]
    policies = {
        groups[k]: {"monitor_enabled": False, "auto_switch_enabled": False, "regions": []} for k in SLOTS
    }
    policies[group].update(
        regions=list(areas),
        monitor_enabled=enabled,
        auto_switch_enabled=auto,
        mode=mode,
        interval=interval,
        threshold=500,
        pinned_node=pinned,
    )
    s = monitor.load_settings(
        dict(
            group=group,
            group_policies=policies,
            paused=paused,
            notify=False,
            auto_check_update=False,
            domestic_rules_verified=True,
            domestic_probe_domains=[],
        )
    )
    data = example_data()
    data[group] = selector(GB, US, GB2, US2)
    data[group]["now"] = now
    for node in (US, US2, GB, GB2):
        data[node] = {"type": "Vless", "provider-name": "demo"}
    return s, data


class ControllerFixture:
    def __init__(self, settings, data):
        self.data = data
        self.settings = settings
        self.delays = {US: 80, US2: 123, GB: 2, GB2: 4}
        self.queries = []
        self.timeouts = []
        self.writes = []
        self.current_mode = "rule"
        self.routes = standard_rules(settings)
        self.verify_count = 0
        self.on_read = self.on_write = self.on_probe = None

    def connect(self, s):
        backend = self

        class Api:
            def __init__(self):
                self.s = s

            def proxies(self):
                if backend.on_read:
                    backend.on_read()
                return deepcopy(backend.data)

            def configs(self):
                return {"mode": backend.current_mode}

            def rules(self):
                backend.verify_count += 1
                return deepcopy(backend.routes)

            def delay(self, node, **kw):
                backend.queries.append((s.group, node))
                backend.timeouts.append(kw.get("timeout_ms"))
                if backend.on_probe:
                    backend.on_probe()
                value = backend.delays.get(node, 90)
                if isinstance(value, Exception):
                    raise value
                return value

            def switch(self, node):
                backend.writes.append((s.group, node))
                if backend.on_write:
                    backend.on_write(s.group, node)
                else:
                    backend.data[s.group]["now"] = node

        return Api()

    def check(self, *groups, startup=True, allowed=True, valid=lambda: True, verify=main.verify_switch_route):
        s = self.settings
        if startup is True:
            startup = monitor.StartupCheck(
                deepcopy(self.data), time.monotonic() + 20, groups or (s.group,), lambda: self.settings
            )
        with patch("monitor.Controller", self.connect):
            return monitor.check_groups(
                s,
                groups or (s.group,),
                deepcopy(self.data),
                valid,
                lambda _: None,
                probe_all=False,
                allow_switch=allowed,
                before_switch=verify,
                startup=startup or None,
            )


class StartupSelectionTest(unittest.TestCase):
    def test_only_checked_area_wins_once_across_routes_modes_and_daily_settings(self):
        for slot in SLOTS:
            for mode in monitor.MODES:
                for enabled, auto in ((False, False), (True, False), (True, True)):
                    with self.subTest(slot=slot, mode=mode, enabled=enabled, auto=auto):
                        s, data = fixture(slot=slot, enabled=enabled, auto=auto, mode=mode)
                        controller = ControllerFixture(s, data)
                        original = deepcopy(s)
                        if not auto:
                            controller.check(startup=False)
                            self.assertFalse(controller.writes)
                            controller.queries.clear()
                        result = controller.check()[s.group]
                        self.assertEqual(controller.writes, [(s.group, US)])
                        self.assertEqual(controller.verify_count, 2)
                        self.assertEqual(result.current, US)
                        self.assertEqual(result.switch.new, US)
                        self.assertEqual({n for g, n in controller.queries}, {US, US2})
                        self.assertEqual(s, original)
                        if not auto:
                            data[s.group]["now"] = GB
                            controller.check(startup=False)
                            self.assertEqual(len(controller.writes), 1)
                        self.assertEqual(monitor.settings_for_group(s, s.group).paused, not auto)

    def test_regional_names_in_traditional_chinese_and_english_match_the_same_pool(self):
        for brit, american in (
            ("英國 01", "美國 02"),
            ("倫敦", "洛杉磯"),
            ("United Kingdom", "U.S.A."),
            ("U.K.1", "U.S.2"),
        ):
            with self.subTest(brit=brit, american=american):
                s, data = fixture()
                data[s.group] = selector(brit, american)
                data[brit] = data[american] = {"type": "Vless"}
                self.assertEqual(monitor.region(brit), "英国")
                self.assertEqual(monitor.region(american), "美国")
                backend = ControllerFixture(s, data)
                backend.check()
                self.assertEqual(backend.writes, [(s.group, american)])
        for name in ("BUSINESS", "STATUS", "AUS", "TRUST", "UKRAINE", "EX.U.S.ABC"):
            self.assertNotIn(monitor.region(name), ("美国", "英国"))

    def test_no_churn_if_already_inside_even_in_speed_mode(self):
        for now in (US2, GB2):
            s, data = fixture(areas=("美国", "英国"), now=now, mode="速度优先", auto=True, enabled=True)
            backend = ControllerFixture(s, data)
            backend.check()
            self.assertEqual(backend.writes, [])
            self.assertEqual(backend.queries, [])

    def test_reachable_slow_node_beats_outside_node_but_no_valid_delay_never_switches(self):
        for value, ok in ((2700, True), (0, False), (-4, False), (True, False), (None, False)):
            s, data = fixture()
            backend = ControllerFixture(s, data)
            backend.delays.update({US: None, US2: value})
            with patch.object(monitor.StartupCheck, "wait_for_retry", return_value=False):
                r = backend.check()[s.group]
            self.assertEqual(backend.writes, [(s.group, US2)] if ok else [])
            if ok:
                self.assertIn("阈值", r.switch.reason)
            else:
                self.assertIn("未测通", r.error)

    def test_protection_and_conflicts_prevent_writes_and_region_probes(self):
        for case in (
            "paused",
            "pinned",
            "awaiting",
            "no_area",
            "unavailable",
            "shared",
            "conflict",
            "wrong_mode",
            "stale_rules",
            "no_verifier",
            "disallowed",
            "cancelled",
            "cooldown",
            "unbound",
            "global",
            "dropped",
            "nested",
        ):
            with self.subTest(case=case):
                s, data = fixture(
                    slot="claude",
                    areas=() if case == "no_area" else ("日本",) if case == "unavailable" else ("美国",),
                    paused=case == "paused",
                    pinned=US if case == "pinned" else "",
                )
                g = s.group
                if case == "awaiting":
                    s.group_policies[g]["awaiting_initial_regions"] = True
                if case == "shared":
                    s.route_bindings["google"] = g
                if case == "conflict":
                    s = replace(s, claude_domains=("deepseek.com",))
                if case == "cooldown":
                    s = replace(s, route_cooldowns={"claude": time.time() + 3600})
                if case == "unbound":
                    s.route_bindings["claude"] = "unbound"
                if case == "global":
                    data["GLOBAL"] = data.pop(g)
                    s.route_bindings["claude"] = "GLOBAL"
                    s = replace(s, group="GLOBAL", group_policies={"GLOBAL": s.group_policies[g]})
                if case == "dropped":
                    data.pop(g)
                if case == "nested":
                    data["second"] = selector(GB)
                    data[g] = selector("second", US)
                backend = ControllerFixture(s, data)
                if case == "wrong_mode":
                    backend.current_mode = "direct"
                if case == "stale_rules":
                    backend.routes = []
                backend.check(
                    allowed=case != "disallowed",
                    valid=lambda: case != "cancelled",
                    verify=None if case == "no_verifier" else main.verify_switch_route,
                )
                self.assertFalse(backend.writes)
                self.assertFalse(backend.queries)

    def test_startup_probes_are_fresh_and_controller_errors_never_trigger_failover(self):
        for code in (401, 403, 429):
            s, data = fixture()
            backend = ControllerFixture(s, data)
            backend.delays[US] = monitor.ProbeUnavailable(f"HTTP {code}", 77)
            r = backend.check()[s.group]
            self.assertEqual(r.retry_after, 77)
            self.assertFalse(backend.writes)

    def test_startup_verifies_again_after_measurement_and_stops_on_drift(self):
        for case in ("rule", "mode", "manual", "moved", "id", "list", "cancel", "not_selector"):
            with self.subTest(case=case):
                s, data = fixture()
                g = s.group
                backend = ControllerFixture(s, data)
                cancelled = threading.Event()

                def change():
                    if case == "rule":
                        backend.routes = []
                    elif case == "mode":
                        backend.current_mode = "global"
                    elif case == "manual":
                        data[g]["now"] = US2
                    elif case == "moved":
                        data[g]["now"] = GB2
                    elif case == "id":
                        data[US]["provider-name"] = "changed"
                    elif case == "list":
                        data[g]["all"] = [US, GB]
                    elif case == "cancel":
                        cancelled.set()
                    elif case == "not_selector":
                        data[g]["type"] = "UrlTest"

                backend.on_probe = change
                backend.check(valid=lambda: not cancelled.is_set())
                self.assertFalse(backend.writes)

    def test_startup_retry_recovers_warming_providers_but_never_retries_writes_or_unsafe_reads(self):
        for case in (
            "recovered",
            "auth",
            "limit",
            "rule_changed",
            "manual",
            "reload",
            "paused",
            "unconfirmed",
            "timeout",
        ):
            with self.subTest(case=case):
                s, data = fixture()
                backend = ControllerFixture(s, data)
                backend.delays.update({US: None, US2: None})
                if case in ("auth", "limit"):
                    backend.delays[US] = monitor.ProbeUnavailable(
                        "HTTP 401" if case == "auth" else "HTTP 429", 60
                    )

                def reset_provider(group):
                    self.assertEqual(group, s.group)
                    self.assertFalse(backend.writes)
                    if case != "timeout":
                        backend.delays[US] = 70
                    if case == "rule_changed":
                        backend.routes = []
                    if case == "manual":
                        data[s.group]["now"] = US2
                    if case == "reload":
                        data[US]["provider-name"] = "other"
                    if case == "paused":
                        backend.settings = replace(s, paused=True)
                    if case == "unconfirmed":
                        backend.on_write = lambda *_: None
                    return True

                with patch.object(
                    monitor.StartupCheck, "wait_for_retry", side_effect=reset_provider
                ) as retry:
                    result = backend.check()[s.group]
                self.assertEqual(retry.call_count, 0 if case in ("auth", "limit") else 1)
                self.assertEqual(len(backend.writes), 1 if case in ("recovered", "unconfirmed") else 0)
                self.assertEqual(bool(result.switch), case == "recovered")
                self.assertEqual(len(backend.queries) > 2, case in ("recovered", "timeout", "unconfirmed"))
                if case == "unconfirmed":
                    self.assertTrue(result.pending)

    def test_startup_limits_a_long_probe_without_changing_the_daily_threshold(self):
        s, data = fixture()
        s.group_policies[s.group]["threshold"] = 120000
        backend = ControllerFixture(s, data)
        backend.check()
        self.assertEqual(backend.timeouts, [5000, 5000])
        self.assertEqual(monitor.settings_for_group(s, s.group).threshold, 120000)
        backend.timeouts.clear()
        backend.check(startup=False)
        self.assertEqual(backend.timeouts, [None])

    def test_snapshot_is_bound_to_the_original_selector_before_starting_measurements(self):
        for case in ("provider", "member", "exit", "expired"):
            with self.subTest(case=case):
                s, data = fixture()
                backend = ControllerFixture(s, data)
                context = monitor.StartupCheck(
                    deepcopy(data),
                    time.monotonic() + (-1 if case == "expired" else 20),
                    (s.group,),
                    lambda: backend.settings,
                )
                if case == "provider":
                    data[US]["provider-name"] = "reloaded"
                if case == "member":
                    data[s.group]["all"].remove(US2)
                if case == "exit":
                    data[s.group]["now"] = GB2
                r = backend.check(startup=context)[s.group]
                self.assertTrue(r.error)
                self.assertFalse(backend.writes)
                self.assertFalse(backend.queries)

    def test_deadline_blocks_a_new_write_but_does_not_lose_a_late_acknowledgement(self):
        for phase in ("during_probe", "during_switch"):
            with self.subTest(phase=phase):
                s, data = fixture()
                backend = ControllerFixture(s, data)
                now = [100]
                context = monitor.StartupCheck(deepcopy(data), 120, (s.group,), lambda: backend.settings)

                def expire():
                    now[0] = 121

                def switched(group, node):
                    expire()
                    backend.data[group]["now"] = node

                if phase == "during_probe":
                    backend.on_probe = expire
                else:
                    backend.on_write = switched
                with patch("monitor.time.monotonic", side_effect=lambda: now[0]):
                    r = backend.check(startup=context)[s.group]
                if phase == "during_probe":
                    self.assertIn("启动核对时间", r.error)
                    self.assertFalse(backend.writes)
                else:
                    self.assertEqual(backend.writes, [(s.group, US)])
                    self.assertEqual(r.switch.new, US)
                    self.assertEqual(r.current, US)

    def test_large_subscription_stops_after_first_reachable_batch_but_skips_failed_batches(self):
        for skipped in (0, 10, 20):
            with self.subTest(skipped=skipped):
                s, data = fixture()
                backend = ControllerFixture(s, data)
                nodes = [f"美国 {i + 10}" for i in range(100)]
                data[s.group] = selector(GB, *nodes)
                for i, node in enumerate(nodes):
                    data[node] = {"type": "Vless"}
                    backend.delays[node] = None if i < skipped else 30 + (i % 3)
                result = backend.check()[s.group]
                self.assertEqual(len(backend.queries), skipped + 10)
                self.assertIn(result.switch.new, nodes[skipped : skipped + 10])
                self.assertEqual(backend.delays[result.switch.new], 30)
                self.assertNotIn((s.group, GB), backend.queries)

    def test_missing_write_acknowledgement_never_retries_or_claims_success(self):
        s, data = fixture()
        backend = ControllerFixture(s, data)
        backend.on_write = lambda *a: None
        r = backend.check()[s.group]
        self.assertEqual(backend.writes, [(s.group, US)])
        self.assertIsNone(r.switch)
        self.assertIn("未确认", r.error)
        self.assertEqual(r.current, GB)

    def test_final_snapshot_can_confirm_once_and_later_sync_only_clears_matching_warning(self):
        s, data = fixture()
        group = s.group
        backend = ControllerFixture(s, data)
        backend.on_write = lambda *a: None
        with patch("monitor.confirm_manual_selection", return_value=(data, False)):
            pending = backend.check()
        self.assertFalse(pending[group].switch)
        self.assertTrue(pending[group].pending)
        self.assertTrue(pending[group].error)
        after = deepcopy(data)
        after[group]["now"] = US
        immediate = monitor.checked_group_results(data, after, pending)[group]
        self.assertEqual(immediate.switch.new, US)
        self.assertFalse(immediate.error)
        self.assertIsNone(immediate.pending)
        late = monitor.reconcile_group_measurements(after, pending, {})[group]
        self.assertEqual(late.current, US)
        self.assertFalse(late.error)
        self.assertIsNone(late.pending)
        self.assertIsNone(late.switch)
        for change in ("wrong_target", "another_provider", "not_member", "automatic", "different_error"):
            with self.subTest(change=change):
                updated = deepcopy(after)
                old = pending
                if change == "wrong_target":
                    updated[group]["now"] = US2
                elif change == "another_provider":
                    updated[US]["provider-name"] = "new identity"
                elif change == "not_member":
                    updated[group]["all"].remove(US)
                elif change == "automatic":
                    updated[group]["type"] = "UrlTest"
                elif change == "different_error":
                    old = {group: monitor.GroupCheckResult(group, GB, {}, None, "HTTP 429", 60)}
                rechecked = monitor.checked_group_results(data, updated, old)[group]
                self.assertIsNone(rechecked.switch)
                self.assertTrue(rechecked.error)
                synced = monitor.reconcile_group_measurements(updated, old, {})
                self.assertTrue(group not in synced or synced[group].error)
        self.assertEqual(backend.writes, [(group, US)])

    def test_nested_other_selector_uses_own_member_only_and_never_alters_child(self):
        for first, change in ((GB, False), (US, False), (GB, True)):
            s, data = fixture(slot="other")
            data[s.group] = selector("child", US, US2)
            data["child"] = {"type": "UrlTest", "now": first, "all": [GB, US]}
            backend = ControllerFixture(s, data)
            if change:
                backend.on_probe = lambda: data["child"].update(now=US)
            backend.check()
            self.assertEqual(backend.writes, [(s.group, US)] if first == GB and not change else [])
            self.assertEqual(data["child"]["now"], US if change else first)

    def test_other_auto_group_is_not_a_selector_and_not_probed_by_startup(self):
        s, data = fixture(slot="other")
        data[s.group]["type"] = "UrlTest"
        backend = ControllerFixture(s, data)
        backend.check()
        self.assertEqual(backend.writes, [])
        self.assertEqual(backend.queries, [])


class StartupWindowTest(unittest.TestCase):
    def setUp(self):
        self.s, self.data = fixture()
        self.g = self.s.group
        self.window = StartupRegions(self.s, 100)
        self.rules = {"codex": Mock(level="ok")}

    def test_delayed_restore_survives_refused_dispatch_and_settles_on_completion(self):
        self.data[self.g]["now"] = US
        w = self.window
        w.observe(self.s, self.data, 105)
        self.assertEqual(w.next_read, 106)
        self.assertFalse(w.take(self.s, 105, self.rules, {}))
        self.data[self.g]["now"] = GB
        w.observe(self.s, self.data, 108)
        self.assertEqual(w.next_read, 110)
        self.assertFalse(w.take(self.s, 108, {}, {}))
        self.assertEqual(w.take(self.s, 109, self.rules, {}), (self.g,))
        w.observe(self.s, self.data, 110)
        self.assertEqual(w.take(self.s, 110, self.rules, {}), (self.g,))
        job = w.begin(self.data, (self.g,), lambda: self.s, 110)
        self.assertIsNone(w.begin(self.data, (self.g,), lambda: self.s, 110))
        job.finish(self.g)
        w.interrupt(self.s, 111, preempted=False)
        w.observe(self.s, self.data, 150)
        self.assertFalse(w.take(self.s, 150, self.rules, {}))

    def test_explicit_region_changes_manual_cancel_and_cooldown_do_not_rearm(self):
        for case in ("manual", "cleared", "changed", "pinned", "paused", "cooldown", "other_binding"):
            with self.subTest(case=case):
                w = StartupRegions(self.s, 0)
                w.observe(self.s, self.data, 1)
                copy = deepcopy(self.s)
                if case == "manual":
                    w.cancel(self.g)
                if case == "cleared":
                    copy.group_policies[self.g]["regions"] = []
                if case == "changed":
                    copy.group_policies[self.g]["regions"] = ["日本"]
                if case == "pinned":
                    copy.group_policies[self.g]["pinned_node"] = US
                if case == "paused":
                    copy = replace(copy, paused=True)
                if case == "other_binding":
                    copy.route_bindings["codex"] = "another"
                retry = {self.g: 5} if case == "cooldown" else {}
                self.assertFalse(w.take(copy, 2, self.rules, retry))
                w.observe(self.s, self.data, 6)
                self.assertFalse(w.take(self.s, 6, self.rules, {}))

    def test_unavailable_or_unloaded_groups_keep_the_selection_until_ready(self):
        w = self.window
        original = deepcopy(self.s)
        w.observe(self.s, {}, 103)
        self.assertEqual(w.next_read, 105)
        self.assertFalse(w.pending)
        missing = deepcopy(self.data)
        missing[self.g] = selector(GB)
        w.observe(self.s, missing, 109)
        self.assertFalse(w.take(self.s, 109, self.rules, {}))
        w.observe(self.s, self.data, 114)
        self.assertEqual(w.take(self.s, 114, self.rules, {}), (self.g,))
        self.assertEqual(self.s, original)

    def test_settled_area_does_not_apply_at_an_arbitrary_later_refresh(self):
        w = self.window
        self.data[self.g]["now"] = US
        for now in (101, 102, 104, 108, 116, 120):
            w.observe(self.s, self.data, now, self.rules)
        self.assertFalse(w.active(120))
        self.data[self.g]["now"] = GB
        w.observe(self.s, self.data, 130)
        self.assertFalse(w.pending)
        self.assertFalse(w.take(self.s, 130, self.rules, {}))

    def test_controller_or_group_can_finish_loading_after_a_sibling_has_settled(self):
        for cause in ("empty", "late_group", "no_member", "no_current", "incomplete", "late_rules"):
            with self.subTest(cause=cause):
                s, data = fixture()
                other = s.known_bindings["google"]
                s.group_policies[other].update(regions=["英国"])
                data[other] = selector(GB, US)
                rules = {**self.rules, "google": Mock(level="ok")}
                w = StartupRegions(s, 0)
                early = deepcopy(data)
                if cause == "empty":
                    early = {}
                elif cause == "late_group":
                    early.pop(self.g)
                elif cause == "no_member":
                    early[self.g] = selector(GB)
                elif cause == "no_current":
                    early[self.g]["now"] = ""
                elif cause == "incomplete":
                    early.pop(US)
                    early.pop(US2)
                elif cause == "late_rules":
                    early[self.g]["now"] = US
                for t in (1, 2, 4, 8, 16, 20, 40, 100, 160):
                    w.observe(s, early, t, {"google": rules["google"]})
                    self.assertFalse(w.take(s, t, {"google": rules["google"]}, {}))
                self.assertTrue(w.active(180))
                if cause != "empty":
                    self.assertNotIn(other, w.remaining)
                self.assertEqual(w.next_read, float("inf"))
                w.rules_ready(199, rules)
                if cause == "late_rules":
                    self.assertEqual(w.next_read, 199)
                w.observe(s, data, 200, rules)
                self.assertEqual(w.take(s, 200, rules, {}), (self.g,))

    def test_stale_snapshot_forces_reread_and_stale_begin_is_not_a_write_permit(self):
        w = self.window
        w.observe(self.s, self.data, 101, self.rules)
        picked = w.take(self.s, 101, self.rules, {})
        self.assertIsNone(w.begin(self.data, picked, lambda: self.s, 120))
        self.assertFalse(w.take(self.s, 121, self.rules, {}))
        self.assertEqual(w.next_read, 121)
        w.observe(self.s, self.data, 122, self.rules)
        self.assertEqual(w.take(self.s, 122, self.rules, {}), (self.g,))

    def test_repeated_or_delayed_reads_cannot_substitute_for_independent_confirmations(self):
        self.data[self.g]["now"] = US
        w = self.window
        for now in (101, 101.01, 101.1, 101.2, 101.8, 101.99):
            w.observe(self.s, self.data, now, self.rules)
        self.assertEqual(w.next_read, 102)
        w.observe(self.s, self.data, 300, self.rules)
        self.assertEqual(w.next_read, 302)
        self.data[self.g]["now"] = GB
        w.observe(self.s, self.data, 302, self.rules)
        self.assertEqual(w.take(self.s, 302, self.rules, {}), (self.g,))

    def test_late_tray_restore_gets_a_full_probe_budget_without_reopening_after_completion(self):
        self.data[self.g]["now"] = US
        w = self.window
        for now in (101, 102, 104, 108, 116):
            w.observe(self.s, self.data, now)
        self.assertEqual(w.next_read, 120)
        self.data[self.g]["now"] = GB
        w.observe(self.s, self.data, 120)
        self.assertEqual(w.take(self.s, 120, self.rules, {}), (self.g,))
        job = w.begin(self.data, (self.g,), lambda: self.s, 120)
        self.assertEqual(job.deadline, 140)
        job.finish(self.g)
        w.interrupt(self.s, 121, preempted=False)
        self.assertFalse(w.active(122))

    def test_indirect_other_inside_settles_but_direct_or_automatic_group_is_ineligible(self):
        for kind in ("Selector", "Direct", "UrlTest"):
            s, data = fixture(slot="other")
            data[s.group] = selector("child", US, US2)
            data[s.group]["type"] = kind
            data["child"] = {"type": "UrlTest", "now": US, "all": [GB, US]}
            w = StartupRegions(s, 0)
            for now in (1, 2, 4, 8, 16, 20):
                w.observe(s, data, now)
                if kind != "Selector":
                    self.assertFalse(w.active(now))
            self.assertFalse(w.active(20))
            data["child"]["now"] = GB
            data[s.group]["type"] = "Selector"
            w.observe(s, data, 60)
            self.assertFalse(w.pending)

    def test_manual_preemption_keeps_unwritten_groups_only_and_cannot_authorize_two_writes(self):
        for state in ("not_started", "committed", "finished"):
            with self.subTest(state=state):
                now = time.monotonic()
                w = StartupRegions(self.s, now)
                w.observe(self.s, self.data, now)
                groups = w.take(self.s, now, self.rules, {})
                job = w.begin(self.data, groups, lambda: self.s, now)
                if state == "committed":
                    job.check_policy(self.g, commit=True)
                elif state == "finished":
                    job.finish(self.g)
                w.interrupt(self.s, now + 0.2)
                with self.assertRaises(monitor.ProbeUnavailable):
                    job.check_policy(self.g, commit=True)
                w.observe(self.s, self.data, now + 1)
                self.assertEqual(
                    w.take(self.s, now + 1, self.rules, {}), (self.g,) if state == "not_started" else ()
                )

    def test_new_cooldown_or_pause_is_checked_live_and_only_for_the_affected_group(self):
        for change in ("pause", "codex", "muse"):
            with self.subTest(change=change):
                backend = ControllerFixture(self.s, deepcopy(self.data))
                job = monitor.StartupCheck(
                    self.data, time.monotonic() + 10, (self.g,), lambda: backend.settings
                )

                def changed():
                    if change == "pause":
                        backend.settings = replace(self.s, paused=True)
                    else:
                        backend.settings = replace(self.s, route_cooldowns={change: time.time() + 100})

                backend.on_probe = changed
                result = backend.check(startup=job)[self.g]
                self.assertEqual(backend.writes, [(self.g, US)] if change == "muse" else [])
                self.assertEqual(bool(result.error), change != "muse")

    def test_slots_never_borrow_the_focused_group_regions(self):
        s = self.s
        other = s.route_bindings["google"]
        s.group_policies[other] = dict(regions=["英国"], monitor_enabled=False, auto_switch_enabled=False)
        self.data[other] = selector(US, GB)
        w = StartupRegions(s, 100)
        w.observe(s, self.data, 101)
        self.assertEqual(w.take(s, 101, self.rules, {}), (self.g,))
        self.assertEqual(w.take(s, 102, {"google": Mock(level="ok")}, {}), (other,))
        backend = ControllerFixture(s, self.data)
        backend.check(self.g, other)
        self.assertCountEqual(backend.writes, [(self.g, US), (other, GB)])
        self.assertEqual(self.data[other]["now"], GB)
        self.assertEqual(self.data[self.g]["now"], US)


class StartupProfileTest(unittest.TestCase):
    def setUp(self):
        self.s, self.data = fixture()
        self.g = self.s.group
        self.now = time.monotonic()
        self.source = StartupProfile(41, (1, 2, 3), {self.g: GB})
        self.rules = {"codex": Mock(level="ok")}
        self.w = StartupRegions(self.s, self.now, require_profile=True)

    def test_verified_classic_preference_and_late_cancel(self):
        for case in ("saved", "timeout", "cancel", "unverified"):
            with self.subTest(case=case):
                data = deepcopy(self.data)
                nodes = [f"美国 {i}" for i in range(100, 111)]
                data[self.g] = selector(GB, *nodes, US2)
                for name in nodes:
                    data[name] = {"type": "Vless"}
                source = replace(self.source, selected={self.g: US2})
                origin = None if case == "unverified" else ("fixture", 41, source.revision)
                observed = main._SelectionSnapshot(deepcopy(data), origin)
                w = StartupRegions(self.s, self.now, require_profile=True)
                w.record_profile(source, self.now)
                for t in (0, 1, 3):
                    w.observe(self.s, observed, self.now + t, self.rules)
                cancelled = threading.Event()
                reads = []
                def read():
                    reads.append(1)
                    if case == "cancel" and len(reads) == 3:
                        cancelled.set()
                    return source
                job = w.begin(observed, (self.g,), lambda: self.s, self.now + 3,
                              read_profile=read, classic=True)
                self.assertIsNotNone(job)
                backend = ControllerFixture(self.s, data)
                backend.delays[US2] = None if case == "timeout" else 500
                backend.check(startup=job, valid=lambda: not cancelled.is_set())
                target = US2 if case == "saved" else nodes[0]
                self.assertEqual(backend.writes, [] if case == "cancel" else [(self.g, target)])
                self.assertEqual(len(backend.queries), 10)
                self.assertNotIn((self.g, GB), backend.queries)

    def test_late_flclash_restore_takes_precedence_over_a_provisional_exit(self):
        for saved, restored, expect in (
            (US2, US2, False),
            (GB2, GB2, True),
            (US2, GB, True),
            (GB2, GB, True),
        ):
            with self.subTest(saved=saved, restored=restored):
                w = StartupRegions(self.s, self.now)
                data = deepcopy(self.data)
                w.record_profile(replace(self.source, selected={self.g: saved}), self.now)
                w.observe(self.s, data, self.now, self.rules)
                self.assertFalse(w.take(self.s, self.now, self.rules, {}))
                self.assertIn(self.g, w.reserved)
                self.assertIn("恢复订阅选点", w.status()[("codex", self.g)])
                for t in (0.2, 0.7, 0.9):
                    w.observe(self.s, data, self.now + t, self.rules)
                    self.assertFalse(w.pending)
                data[self.g]["now"] = restored
                w.observe(self.s, data, self.now + 1, self.rules)
                if restored == saved:
                    self.assertEqual(bool(w.pending), expect)
                else:
                    self.assertFalse(w.pending)
                    w.observe(self.s, data, self.now + 3, self.rules)
                groups = w.take(self.s, self.now + 3, self.rules, {})
                backend = ControllerFixture(self.s, data)
                if groups:
                    job = w.begin(data, groups, lambda: self.s, self.now + 3, read_profile=lambda: w.profile)
                    backend.check(*groups, startup=job)
                self.assertEqual(backend.writes, [(self.g, US)] if expect else [])
                self.assertEqual(data[self.g]["now"], US if expect else US2)

    def test_worker_queue_does_not_spend_another_groups_clock(self):
        s = self.s
        other = s.route_bindings["google"]
        s.group_policies[other].update(regions=["英国"])
        self.data[other] = selector(US, GB)
        w = StartupRegions(s, 100)
        w.observe(s, self.data, 100)
        backend = ControllerFixture(s, self.data)
        clock = [100]

        def advance(group, node):
            backend.data[group]["now"] = node
            clock[0] += 24

        backend.on_write = advance
        with patch("monitor.time", wraps=time) as timing, patch("monitor.Controller", backend.connect):
            timing.monotonic.side_effect = lambda: clock[0]
            job = w.begin(deepcopy(self.data), (self.g, other), lambda: s, 100)
            results = monitor.check_groups(
                s,
                (self.g, other),
                deepcopy(self.data),
                lambda: True,
                lambda _: None,
                max_workers=1,
                probe_all=False,
                before_switch=main.verify_switch_route,
                startup=job,
            )
        self.assertEqual(backend.writes, [(self.g, US), (other, GB)])
        self.assertTrue(all(r.switch and not r.error for r in results.values()))
        w.interrupt(s, 149, preempted=False)
        self.assertFalse(w.remaining)

    def test_first_summary_checks_the_profile_even_after_leaving_home(self):
        from subscription_summary import Profile
        for identity in (41, 42):
            app = object.__new__(main.App)
            context = (1, 2, "same")
            app.generation, app.runtime_revision, app.quality_signature = context
            app._subscription_request = ticket = object()
            app._subscription_due, app._subscription_identity = 5, None
            app._home_subscription = main.Subscriptions()
            app._startup_regions, app.data = self.w, self.data
            self.w.record_profile(self.source, self.now)
            app.connection_stale = app._home_failed_runtime = False
            app.override_cancel, app.active_page = None, 0
            app._discard_profile_state = Mock()
            result = main.Subscriptions(Profile(identity, "local", main.Subscription()))
            app._accept_subscriptions(ticket, context, result)
            self.assertEqual(app._discard_profile_state.call_count, int(identity != 41))

    def test_classic_retry_does_not_follow_a_new_exit_before_metadata_catches_up(self):
        w, s, now = self.w, self.s, self.now
        w.record_profile(self.source, now)
        w.observe(s, self.data, now, self.rules)
        job = w.begin(self.data, (self.g,), lambda: s, now, classic=True, read_profile=lambda: self.source)
        backend = ControllerFixture(s, deepcopy(self.data))
        del backend.data[GB]
        with patch("monitor.controller_backoff", return_value=0):
            backend.check(startup=job)
        w.interrupt(s, now, preempted=False)
        self.assertIn(self.g, w.remaining)
        live = deepcopy(self.data)
        live[self.g]["now"] = GB2
        for t in (2, 3, 5, 30):
            w.record_profile(self.source, now + t)
            w.observe(s, live, now + t, self.rules)
            self.assertFalse(w.take(s, now + t, self.rules, {}))
        self.assertFalse(w.active(now + 30))

    def test_native_choice_cannot_be_saved_back_from_earlier_get(self):
        app = object.__new__(main.App)
        app.s, app._startup_regions = self.s, self.w
        app._selection_memory_ready = True
        app._remembered_selection_signature = None
        app.connection_stale = app.config_read_failed = False
        app.data = main._SelectionSnapshot(self.data, ("fixture", 41, self.source.revision))
        self.w.record_profile(self.source, self.now)
        self.w.record_profile(replace(self.source, selected={self.g: GB2}), self.now + 1)
        self.assertFalse(self.w.active(self.now + 1))
        with patch("main.remember_current_selections") as save:
            self.assertFalse(app._remember_node_choices(app.data))
            save.assert_not_called()

    def test_classic_selection_origin_across_reads(self):
        from test_regressions import immediate_thread
        a = ("fixture", 41, self.source.revision)
        b = ("fixture", 42, self.source.revision)
        for mode, origins, profile, writes, stale in (
            ("sync", [a], 42, 0, True),
            ("refresh", [a], 42, 0, True),
            ("sync", [a], 41, 0, False),
            ("sync", [("fixture", 41, (9, 9, 9))], 41, 0, True),
            ("manual", [b], 41, 0, True),
            ("manual", [a, b], 41, 0, True),
            ("manual", [a, None], 41, 0, True),
            ("manual", [a, a, b], 41, 1, True),
            ("manual", [a, a, a], 41, 1, False),
        ):
            with self.subTest(mode=mode, origins=origins, profile=profile):
                app = object.__new__(main.App)
                app.s, app.generation, app.values = self.s, 1, {}
                app._selection_memory_ready = True
                app.data = main._SelectionSnapshot(self.data, a) if mode == "manual" else {}
                app._startup_regions = StartupRegions(self.s, self.now, require_profile=True)
                app.cancel, app.events = threading.Event(), Mock()
                app.busy, app.override_cancel = False, None
                backend = ControllerFixture(self.s, deepcopy(self.data))
                source = replace(self.source, identity=profile)
                with (
                    patch("main.Controller", backend.connect),
                    patch("main.threading.Thread", immediate_thread),
                    patch("main.selection_origin", side_effect=origins),
                    patch("main.read_startup_profile", return_value=source),
                ):
                    app.launch(mode, US if mode == "manual" else None)
                events = [c.args[0][0] for c in app.events.put.call_args_list]
                self.assertEqual(len(backend.writes), writes)
                self.assertNotIn("error", events)
                if stale:
                    self.assertEqual(events, ["selection_stale", "done"])
                else:
                    self.assertIn("result" if mode == "manual" else "node_snapshot", events)

    def test_classic_current_missing_at_dispatch(self):
        cases = ("manual_only", "monitor_only", "persistent", "pause", "pin", "native", "profile",
                 "rules", "moved", "list", "drift", "backoff", "default", "edit")
        for case in cases:
            wait = 30 if case == "backoff" else 0
            with self.subTest(case=case), patch("monitor.controller_backoff", return_value=wait):
                s, data = fixture(enabled=case == "monitor_only", auto=False)
                w = StartupRegions(s, self.now, require_profile=True)
                if case == "edit":
                    w.region_edit(s, s.group, self.now - 1)
                backend = ControllerFixture(s, deepcopy(data))
                del backend.data[GB]  # Still listed and selected, but no provider detail.
                if case == "moved":
                    backend.data[s.group]["now"] = GB2
                    del backend.data[GB2]
                if case == "list":
                    backend.data[s.group]["all"].remove(US2)
                if case == "drift":
                    backend.data[US]["provider-name"] = "changed"
                source = self.source
                starts = 0
                for step in range(5):
                    now = self.now + step * 10
                    w.record_profile(source, now)
                    w.observe(s, data, now, self.rules)
                    groups = w.take(s, now, self.rules, {})
                    if not groups:
                        break
                    starts += 1
                    job = w.begin(data, groups, lambda: s, now, classic=case != "default",
                                  read_profile=lambda: source)
                    result = backend.check(*groups, startup=job)[s.group]
                    w.interrupt(s, now, preempted=False)
                    if not step or case == "persistent":
                        self.assertTrue(result.error)
                        self.assertFalse(backend.queries or backend.writes)
                        self.assertFalse(w.take(s, now, self.rules, {}))
                    if step or case == "persistent":
                        continue
                    backend.data = deepcopy(data)
                    if case == "pause":
                        s = replace(s, paused=True)
                    elif case == "pin":
                        s.group_policies[s.group]["pinned_node"] = US
                    elif case == "native":
                        source = replace(source, selected={s.group: GB2})
                    elif case == "profile":
                        source = replace(source, identity=42)
                    elif case == "rules":
                        backend.routes = []
                recover = case in ("manual_only", "monitor_only")
                self.assertEqual(starts, 2 if recover else {"persistent": 3, "rules": 2}.get(case, 1))
                self.assertEqual(backend.writes, [(s.group, US)] if recover else [])
                self.assertEqual({n for _, n in backend.queries}, {US, US2} if recover else set())
                self.assertTrue(monitor.settings_for_group(s, s.group).paused)
                self.assertFalse(w.active(now))

    def test_group_unavailable_at_dispatch_does_not_exhaust_read_retries(self):
        for case in ("absent", "incomplete", "not_ready", "temporarily_inside"):
            with self.subTest(case=case):
                data = deepcopy(self.data)
                backend = ControllerFixture(self.s, data)
                w = StartupRegions(self.s, self.now)
                for i in range(5):
                    now = self.now + 5 * i
                    w.observe(self.s, data, now, self.rules)
                    job = w.begin(deepcopy(data), (self.g,), lambda: self.s, now)
                    self.assertIsNotNone(job)
                    backend.data = deepcopy(data)
                    if case == "absent":
                        del backend.data[self.g]
                    elif case == "incomplete":
                        backend.data[self.g] = selector(GB)
                    elif case == "not_ready":
                        backend.data[self.g]["now"] = ""
                    else:
                        backend.data[self.g]["now"] = US
                    backend.check(startup=job)
                    w.interrupt(self.s, now + 1, preempted=False)
                self.assertFalse(backend.writes)
                self.assertFalse(backend.queries)
                backend.data = data
                w.observe(self.s, data, self.now + 60, self.rules)
                job = w.begin(deepcopy(data), (self.g,), lambda: self.s, self.now + 60)
                self.assertIsNotNone(job)
                backend.check(startup=job)
                w.interrupt(self.s, self.now + 61, preempted=False)
                self.assertEqual(backend.writes, [(self.g, US)])
                self.assertFalse(w.remaining)

    def test_identity_and_monitored_selections_are_only_read_from_the_matched_local_database(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            path = root / "database.sqlite"
            s = replace(self.s, api="http://127.0.0.1:9090", secret="test-token")
            files = root / "profiles"
            files.mkdir()
            (files / "41.yaml").write_text("test", encoding="utf8")
            db = sqlite3.connect(path)
            try:
                db.execute("CREATE TABLE profiles(id INTEGER PRIMARY KEY, selected_map TEXT)")
                db.executemany(
                    "INSERT INTO profiles VALUES (?,?)",
                    [(41, json.dumps({self.g: GB, "unrelated": "private"})), (42, json.dumps({self.g: US}))],
                )
                db.commit()
                prefs = (
                    {},
                    {"currentProfileId": 41},
                    {"external-controller": "localhost:9090", "secret": s.secret},
                )

                def read():
                    return read_startup_profile(s, root)

                with patch("subscription_summary.read_preferences", return_value=prefs) as read_prefs:
                    before = {
                        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()
                    }
                    result = read()
                    self.assertEqual(result.identity, 41)
                    self.assertEqual(result.selected, {self.g: GB})
                    for value in (GB, s.secret, "private"):
                        self.assertNotIn(value, repr(result))
                    self.assertEqual(read_startup_profile(replace(s, secret="wrong"), root), StartupProfile())
                    self.assertEqual(
                        read_startup_profile(replace(s, api="http://127.0.0.1:9900"), root), StartupProfile()
                    )
                    db.execute("BEGIN EXCLUSIVE")
                    self.assertEqual(read(), StartupProfile())
                    db.rollback()
                    read_prefs.side_effect = [prefs, ({}, {"currentProfileId": 42}, prefs[2])]
                    self.assertEqual(read(), StartupProfile())
                    read_prefs.side_effect = None
                    self.assertEqual(
                        before,
                        {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()},
                    )
                    for bad in ("{", '{"x":"a","x":"b"}', "[]", '{"x":42}', None):
                        db.execute("UPDATE profiles SET selected_map=? WHERE id=41", (bad,))
                        db.commit()
                        self.assertEqual(read(), StartupProfile())
                    db.execute("UPDATE profiles SET selected_map=? WHERE id=41", ("{}",))
                    db.commit()
                    self.assertEqual(read().identity, 41)
                    (files / "41.yaml").unlink()
                    self.assertEqual(read(), StartupProfile())
            finally:
                db.close()

    def test_last_actual_selector_nodes_are_remembered_in_native_selected_map(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            db = sqlite3.connect(root / "database.sqlite")
            try:
                db.execute("PRAGMA user_version=23")
                db.execute("CREATE TABLE profiles(id INTEGER PRIMARY KEY,type TEXT,extend_type TEXT,"
                           "script_id INTEGER,selected_map TEXT)")
                db.execute("INSERT INTO profiles VALUES (41,'url','standard',NULL,?)",
                           (json.dumps({"unrelated": "keep-me"}),))
                db.commit()
                settings = self.s
                data = deepcopy(self.data)
                data[self.g]["now"] = US
                prefs = ({}, {"currentProfileId": 41}, {})
                with patch("flclash_setup.read_preferences", return_value=prefs):
                    self.assertTrue(flclash_setup.remember_current_selections(root, settings, data))
                    saved = json.loads(db.execute(
                        "SELECT selected_map FROM profiles WHERE id=41").fetchone()[0])
                    self.assertEqual(saved[self.g], US)
                    self.assertEqual(saved["unrelated"], "keep-me")
                    db.execute("UPDATE profiles SET selected_map=? WHERE id=41", ("{",))
                    db.commit()
                    self.assertFalse(flclash_setup.remember_current_selections(root, settings, data))
                    self.assertEqual(db.execute(
                        "SELECT selected_map FROM profiles WHERE id=41").fetchone()[0], "{")
            finally:
                db.close()

    def test_ambiguous_source_never_silently_falls_back_to_standalone(self):
        w = self.w
        w.observe(self.s, self.data, self.now)
        self.assertFalse(w.pending)
        for source in (StartupProfile(), None):
            w.record_profile(source, self.now)
            w.observe(self.s, self.data, self.now)
            self.assertFalse(w.pending)
            self.assertIn("订阅", w.status()[("codex", self.g)])
        w.record_profile(self.source, self.now)
        w.observe(self.s, self.data, self.now)
        self.assertEqual(w.take(self.s, self.now, self.rules, {}), (self.g,))
        w.record_profile(None, self.now)
        self.assertFalse(w.pending)
        self.assertIsNone(w.begin(self.data, (self.g,), lambda: self.s, self.now))

    def test_changed_subscription_cancels_even_identical_controller_data(self):
        w = self.w
        w.record_profile(self.source, self.now)
        w.observe(self.s, self.data, self.now)
        self.assertTrue(w.pending)
        note = w.record_profile(replace(self.source, identity=42), self.now)
        self.assertIn("切换订阅", note)
        self.assertNotIn(GB, note)
        w.observe(self.s, self.data, self.now)
        self.assertFalse(w.active(self.now))

    def test_native_choice_only_cancels_its_own_waiting_group(self):
        s = self.s
        other = s.route_bindings["google"]
        s.group_policies[other].update(regions=["英国"])
        self.data[other] = selector(US, GB)
        w = StartupRegions(s, self.now)
        w.record_profile(self.source, self.now)
        w.observe(s, self.data, self.now)
        note = w.record_profile(replace(self.source, selected={self.g: GB2}), self.now)
        self.assertIn("1 组", note)
        self.assertNotIn(GB2, note)
        w.observe(s, self.data, self.now)
        self.assertEqual(w.pending, {other})

    def test_last_identity_check_protects_same_names_before_submitting_a_switch(self):
        for change in (
            "subscription",
            "native",
            "revision",
            "disappears",
            "unknown",
            "unrelated",
            "same",
            "appeared",
        ):
            with self.subTest(change=change):
                data = deepcopy(self.data)
                w = StartupRegions(self.s, self.now)
                source = self.source
                w.record_profile(None if change == "appeared" else source, self.now)
                w.observe(self.s, data, self.now)
                altered = {
                    "subscription": replace(source, identity=99),
                    "native": replace(source, selected={self.g: GB2}),
                    "revision": replace(source, revision=(1, 2, 4)),
                    "disappears": None,
                    "unknown": StartupProfile(),
                    "unrelated": replace(source, selected={self.g: GB, "other": US2}),
                    "same": source,
                    "appeared": source,
                }[change]
                reader = Mock(side_effect=[None if change == "appeared" else source] * 2 + [altered])
                job = w.begin(data, (self.g,), lambda: self.s, self.now, read_profile=reader)
                backend = ControllerFixture(self.s, data)
                backend.check(startup=job)
                w.interrupt(self.s, self.now, preempted=False)
                self.assertEqual(reader.call_count, 3)
                self.assertEqual(backend.writes, [(self.g, US)] if change in ("unrelated", "same") else [])
                self.assertEqual(bool(w.remaining), change in ("disappears", "unknown"))

    def test_unsubmitted_read_failure_can_resume_but_lost_write_reply_and_rate_limit_never_repeat(self):
        for case in ("read", "write", "blocked", "persistent", "http"):
            with self.subTest(case=case):
                w = StartupRegions(self.s, self.now)
                backend = ControllerFixture(self.s, deepcopy(self.data))
                if case == "blocked":
                    backend.delays[US] = backend.delays[US2] = monitor.ProbeUnavailable("blocked", 60)
                elif case == "write":
                    backend.on_write = Mock(side_effect=TimeoutError("ack lost"))
                elif case == "http":
                    backend.on_read = Mock(side_effect=monitor.requests.HTTPError("denied"))
                else:
                    backend.on_read = Mock(side_effect=TimeoutError("busy"))
                starts = 0
                for i in range(6):
                    now = time.monotonic()
                    w.observe(self.s, backend.data, now)
                    groups = w.take(self.s, now, self.rules, {})
                    if not groups:
                        continue
                    starts += 1
                    job = w.begin(backend.data, groups, lambda: self.s, now)
                    backend.check(startup=job)
                    w.interrupt(self.s, now, preempted=False)
                    if case == "read":
                        backend.on_read = None
                self.assertEqual(starts, {"read": 2, "persistent": 3}.get(case, 1))
                self.assertEqual(backend.writes, [(self.g, US)] if case in ("write", "read") else [])
                self.assertFalse(w.active(time.monotonic()))

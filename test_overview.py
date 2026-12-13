"""Offline tests for subscription ownership, dashboard provenance and route actions."""

import ctypes
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import ui_kit
from diagnostics import route_rule_findings
from monitor import (
    ROUTE_ORDER,
    GroupCheckResult,
    Settings,
    check_groups,
    domestic_probe_targets,
)
from observations import RouteWatch
from overview_state import Signals
from subscription_summary import (
    Subscription,
    format_bytes,
    parse_subscription,
    read_subscription,
)
from test_regressions import example_data, selector, standard_rules


class SystemMotionTest(unittest.TestCase):
    def test_animation_preference_needs_no_shell_or_windows_version_probe(self):
        with patch("platform.system", side_effect=AssertionError("version probe")), \
                patch("subprocess.Popen", side_effect=AssertionError("external command")):
            self.assertIsInstance(ui_kit.system_animations_enabled(), bool)

    def test_animation_preference_uses_win32_bool_buffer_and_honors_disabled(self):
        def disabled(option, size, output, flags):
            self.assertEqual((option, size, flags), (0x1042, 0, 0))
            self.assertEqual(ctypes.sizeof(output._obj), 4)
            self.assertIsInstance(output._obj, ui_kit.wintypes.BOOL)
            output._obj.value = 0
            return 1

        with patch.object(ui_kit.ctypes.windll.user32, "SystemParametersInfoW", side_effect=disabled) as call:
            self.assertFalse(ui_kit.system_animations_enabled())
            call.assert_called_once()


class SubscriptionTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.prefs = self.root / "shared_preferences.json"
        self.db = self.root / "database.sqlite"
        self.patch = {"external-controller": "127.0.0.1:9090", "secret": "test"}
        self.s = Settings(secret="test")
        self.set_profile(2)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("CREATE TABLE profiles(id INTEGER PRIMARY KEY, subscription_info TEXT, url TEXT)")
            db.executemany("INSERT INTO profiles VALUES(?, ?, ?)", [
                (1, '{"upload":42,"download":2,"total":400}', "test-secret-1"),
                (2, '{"upload":1,"download":2,"total":100,"expire":1900000000}', "test-secret-2")])
            db.commit()

    def set_profile(self, current):
        config = {"currentProfileId": current, "patchClashConfig": self.patch}
        self.prefs.write_text(json.dumps({"flutter.config": json.dumps(config)}), encoding="utf-8")

    def read(self):
        return read_subscription(self.s, self.root)

    def test_only_active_profile_selected_without_writes_or_url(self):
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        original = sqlite3.connect
        queries = []

        def capture(*args, **kwargs):
            self.assertTrue(args[0].endswith("?mode=ro"))
            db = original(*args, **kwargs)
            db.set_trace_callback(queries.append)
            return db
        with patch("subscription_summary.sqlite3.connect", side_effect=capture):
            self.assertEqual(self.read(), Subscription(3, 100, 1900000000))
        self.assertTrue(any("query_only" in stmt for stmt in queries))
        self.assertFalse(any("url" in stmt.lower() or "*" in stmt for stmt in queries))
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})
        self.set_profile(1)
        self.assertEqual(self.read(), Subscription(44, 400))

    def test_mismatched_controller_and_profile_are_never_guessed(self):
        for settings in (Settings(secret="bad"), Settings(api="http://127.0.0.1:7788", secret="test"),
                         Settings(api="https://unused.invalid:9090", secret="test")):
            self.assertEqual(read_subscription(settings, self.root), Subscription())
        for idx in ("2", False, None, 3, 2**100):
            self.set_profile(idx)
            self.assertEqual(self.read(), Subscription())
        self.patch["secret"] = ""
        self.s = Settings()
        self.set_profile(2)
        self.assertEqual(self.read().used, 3)

    def test_profile_change_while_reading_discards_the_result(self):
        with patch("subscription_summary.read_preferences", side_effect=[
                ({}, {"currentProfileId": 1}, self.patch), ({}, {"currentProfileId": 2}, self.patch)]):
            self.assertEqual(self.read(), Subscription())

    def test_invalid_or_busy_database_is_optional(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(self.read(), Subscription())
            db.rollback()
            db.execute("ALTER TABLE profiles RENAME COLUMN subscription_info TO missing")
            self.assertEqual(self.read(), Subscription())
        self.db.write_bytes(b"not a database")
        self.assertEqual(self.read(), Subscription())
        self.db.unlink()
        self.assertEqual(self.read(), Subscription())
        self.assertFalse(self.db.exists())
        self.prefs.write_text("[]", encoding="utf-8")
        self.assertEqual(self.read(), Subscription())

    def test_absent_malformed_and_zeroed_subscription_are_not_free_quota(self):
        for raw in (None, "", "[]", "true", "{", '{"upload":0,"download":0,"total":0,"expire":0}',
                    '{"download":false,"upload":2}', '{"upload":1}', '{"total":-1,"expire":-1}',
                    '{"total":false,"expire":10000000000000}', "[" * 8000, "x" * 8200):
            self.assertEqual(parse_subscription(raw), Subscription())
        self.assertIsNone(Subscription().fraction)
        self.assertEqual(Subscription().usage()[0], "未提供")

    def test_quota_math_expiration_and_no_invented_month_or_percent(self):
        value = parse_subscription('{"upload":40,"download":80,"total":100,"expire":1900000000}')
        self.assertEqual(value.fraction, 1)
        self.assertEqual(value.usage()[2], "danger")
        self.assertEqual(value.remaining(1900000000)[0], "已到期")
        self.assertEqual(value.remaining(1899999999)[0], "不足 1 天")
        self.assertEqual(value.remaining(1900000000 - 86400 * 3)[0], "3 天")
        self.assertEqual(parse_subscription('{"upload":0,"download":0,"total":5}').fraction, 0)
        self.assertIsNone(parse_subscription('{"upload":0,"download":1}').fraction)
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes(2**30), "1 GiB")
        self.assertEqual(format_bytes(3 * 2**29), "1.5 GiB")


class HomeStateTest(unittest.TestCase):
    def setUp(self):
        self.s = Settings(group="Codex 出站", domestic_rules_verified=True)
        self.data = example_data()
        self.watch = RouteWatch()
        self.signals = Signals(self.s, self.data, self.watch, "test", 1_900_000_000, 2, 72,
                               "rule", route_rule_findings(self.s, standard_rules(self.s)))
        self.sample()

    def sample(self, slot="claude", delay=120, manual=False):
        group = self.s.route_bindings[slot]
        current = self.data[group]["now"]
        result = GroupCheckResult(group, current, {current: delay}, None, "")
        self.watch.observe(self.s, self.data, "test", {group: result}, manual=manual, now=self.signals.now)

    def line(self, **updates):
        return replace(self.signals, **updates).snapshot().line("claude")

    def test_fresh_rule_verified_measurement_only(self):
        self.assertEqual(self.line().status, "线路就绪")
        self.assertEqual(self.line().metric, "120 ms")
        for opts in ({"signature": "other"}, {"now": self.signals.now + 601},
                     {"now": self.signals.now - 1}, {"data": {}}, {"mode": "global"},
                     {"failed": True}, {"problem": "连接中断"}, {"config": False}, {"findings": {}},
                     {"settings": replace(self.s, group_policies={"Claude 出站": {
                         "probe_url": "https://unrelated.invalid/"}})}):
            item = self.line(**opts)
            self.assertNotEqual(item.tone, "success", opts)
            self.assertFalse(item.metric, opts)

    def test_latest_overrides_slow_timeout_errors_wait_and_pool(self):
        self.sample(delay=6000)
        self.assertEqual(self.line().status, "延迟偏高")
        self.sample(delay=None)
        self.assertEqual(self.line().status, "线路超时")
        self.assertEqual(self.line(errors={"claude"}).status, "巡检未完成")
        cooling = self.line(waits={"claude": 61})
        self.assertEqual((cooling.metric, cooling.checkable), ("1:01", False))
        self.sample()
        self.assertEqual(self.line(pools={"claude": "outside"}).status, "出口在池外")
        self.s.route_cooldowns["claude"] = self.signals.now+180
        self.assertEqual(self.line().status, "探测暂停")

    def test_manual_test_when_monitor_off_does_not_enable_it(self):
        self.assertEqual(self.signals.snapshot().line("muse").status, "监控关闭")
        self.sample("muse")
        self.assertEqual(self.signals.snapshot().line("muse").status, "监控关闭")
        self.sample("muse", manual=True)
        self.assertIn("监控仍关闭", self.signals.snapshot().line("muse").reason)
        self.assertTrue(self.signals.snapshot().line("muse").one_off)
        self.assertEqual(self.signals.snapshot().ready, 1)

    def test_unknown_chains_non_nodes_and_wrong_pins_cannot_be_ready(self):
        self.s.group_policies["Claude 出站"] = {"pinned_node": "日本 9"}
        self.assertEqual(self.line().tone, "danger")
        self.s.group_policies.clear()
        for target in ("DIRECT", "REJECT", "日本 3", "不存在", "Codex 出站"):
            self.data["Claude 出站"] = selector(target)
            self.assertNotEqual(self.line().tone, "success", target)

    def test_other_uses_running_match_and_distinguishes_automatic_groups(self):
        route = replace(self.signals, other="Codex 出站").snapshot().line("other")
        self.assertEqual((route.node, route.status), ("日本 1", "待应用"))
        self.assertFalse(route.checkable)
        self.data[self.s.route_bindings["other"]]["type"] = "URLTest"
        self.assertEqual(self.signals.snapshot().line("other").status, "由核心管理")

    def test_domestic_probe_counts_are_bound_to_exact_selection(self):
        targets = domestic_probe_targets(self.s)
        health = {key: {"ok": True} for key in targets}
        self.watch.domestic(self.s, health, now=self.signals.now)
        self.assertEqual(self.signals.snapshot().line("domestic").tone, "success")
        health[targets[0]]["ok"] = False
        self.watch.domestic(self.s, health, now=self.signals.now)
        self.assertNotEqual(self.signals.snapshot().line("domestic").tone, "success")
        self.s = replace(self.s, domestic_probe_domains=())
        self.assertEqual(self.line_for_domestic().status, "未选测速项")

    def line_for_domestic(self):
        return replace(self.signals, settings=self.s).snapshot().line("domestic")

    def test_exactly_one_current_probe_even_in_speed_mode_or_on_timeout(self):
        self.data["Codex 出站"] = selector("日本 1", "日本 2", "日本 3")
        self.s.group_policies["Codex 出站"] = {
            "mode": "速度优先", "threshold": 100, "regions": ["日本"], "auto_switch_enabled": True}
        for delay in (None, 4000, 35):
            coordinator = Mock()
            coordinator.delay.return_value = delay
            with patch("monitor.Controller.switch", side_effect=AssertionError("write")):
                result = check_groups(self.s, ["Codex 出站"], self.data, lambda: True,
                                      self.fail, coordinator=coordinator, current_only=True)
            self.assertEqual(result["Codex 出站"].values, {"日本 1": delay})
            self.assertIsNone(result["Codex 出站"].switch)
            coordinator.delay.assert_called_once()
            self.assertTrue(coordinator.delay.call_args.kwargs["fresh"])

    def test_no_fabricated_authorizations_or_issue_counts(self):
        d = self.signals.snapshot()
        self.assertEqual((d.ready, d.automatic, d.issues), (1, 0, ()))
        self.assertEqual(d.uptime, "1 分钟")
        self.assertEqual([line.slot for line in d.lines], list(ROUTE_ORDER))
        self.s.group_policies["Codex 出站"] = {"auto_switch_enabled": True}
        self.assertEqual(self.signals.snapshot().automatic, 1)

    def test_proxy_absence_is_distinct_from_controller_and_group_access(self):
        state = replace(self.signals, tun=False, system_proxy=False).snapshot()
        self.assertTrue(state.connected)
        self.assertTrue(state.no_default_entry)
        self.assertEqual(state.line("claude").status, "请核对入口")
        self.assertEqual(state.ready, 0)
        self.assertEqual(self.line(tun=True, system_proxy=False).status, "线路就绪")

    def test_monotonic_clock_in_this_session_ignores_wall_clock_jumps(self):
        group = "Claude 出站"
        result = GroupCheckResult(group, "日本 2", {"日本 2": 99}, None, "")
        with patch("observations.time.monotonic", return_value=72):
            self.watch.observe(self.s, self.data, "test", {group: result})
        for wall in (999, 9_999_999_999):
            self.assertEqual(self.line(now=wall, tick=82).metric, "99 ms")
            self.assertFalse(self.line(now=wall, tick=700).metric)

    def test_temporary_sync_is_never_reported_as_a_verified_connection(self):
        state = replace(self.signals, problem="状态待同步").snapshot()
        self.assertEqual(state.connection, "同步中")
        self.assertFalse(state.connected)
        self.assertFalse(state.ready)
        self.assertFalse(state.issues)

    def test_unavailable_connection_hides_subscription_and_last_path(self):
        snapshot = replace(self.signals, problem="状态待同步",
                           subscription=Subscription(12, 43, 1950000000)).snapshot()
        self.assertEqual(snapshot.usage[0], "未提供")
        self.assertFalse(any(x.node or x.checkable for x in snapshot.lines))
        self.assertFalse(snapshot.issues)

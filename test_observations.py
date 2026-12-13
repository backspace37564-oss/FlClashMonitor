"""No live network, proxy or persistent settings are used for these observation tests."""
import copy
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import monitor
from observations import (
    LIMIT,
    Point,
    RouteWatch,
    Series,
    full_series,
    recent_series,
    route_path,
)
from quality import (
    HISTORY_WINDOW,
    STALE_AFTER,
    ProbeResult,
    QualityStore,
    node_fingerprint,
)
from test_regressions import example_data, selector
from ui_kit import fit_text


class ObservationTest(unittest.TestCase):
    def setUp(self):
        self.watch = RouteWatch()
        self.s = monitor.Settings(group="Codex 出站")
        self.data = example_data()
        self.group = self.s.route_bindings["claude"]
        self.data[self.group] = selector("日本 2", "日本 1")
        self.watch.observe(self.s, self.data, "demo", now=10)

    def add(self, value, *, at=100, manual=False, node="日本 2", error="", retry=0, group=None):
        group = group or self.group
        r = monitor.GroupCheckResult(group, node, {node: value}, None, error, retry)
        self.watch.observe(self.s, self.data, "demo", {group: r}, now=at, manual=manual)

    def test_controller_reads_never_create_samples(self):
        self.add(221)
        for _ in range(120):
            self.watch.observe(self.s, self.data, "demo", now=102)
        current = self.watch.trails["claude"]
        self.assertEqual(list(current.points), [Point(100, 221)])
        self.assertFalse(self.watch.trails["codex"].points)
        self.assertEqual(current.change_count, 0)

    def test_error_throttle_missing_and_invalid_values_do_not_turn_into_timeouts(self):
        for error, retry in (("429", 5), ("401", 0), ("timeout reading controller", 0), ("", 2)):
            self.add(None, error=error, retry=retry)
        for bad in (0, -1, True, "", "32", False, 1.1):
            self.add(bad)
        self.add(31, node="日本 1")
        trail = self.watch.trails["claude"]
        self.assertFalse(trail.points)
        self.add(None)
        self.assertEqual(recent_series(trail, 101).summary()[2][1], "—")
        self.assertEqual(recent_series(trail, 101).summary()[1][1], "0/1")

    def test_only_actual_path_counts_and_switch_starts_a_new_series(self):
        self.add(112, at=100)
        self.data[self.group]["now"] = "日本 1"
        self.add(250, at=125)  # stale result from previous visible node
        current = self.watch.trails["claude"]
        self.assertEqual(list(current.changes), [(125, "日本 2", "日本 1")])
        self.assertFalse(current.points)
        self.add(65, node="日本 1", at=126, manual=True)
        self.assertEqual(list(current.points), [Point(126, 65, True)])
        self.data[self.group]["now"] = "日本 2"
        self.watch.observe(self.s, self.data, "demo", now=150)
        self.assertFalse(current.points)
        self.assertEqual(current.change_count, 2)

    def test_switch_and_observation_history_are_bounded(self):
        for i in range(30):
            self.data[self.group]["now"] = ("日本 2", "日本 1")[i % 2]
            self.watch.observe(self.s, self.data, "demo", now=i)
        trail = self.watch.trails["claude"]
        self.assertEqual((len(trail.changes), trail.change_count), (5, 29))
        for i in range(70):
            self.add(i+1, node="日本 1", at=i+50)
        self.assertEqual(len(trail.points), LIMIT)
        self.assertEqual(trail.points[0].value, 51)

    def test_same_name_different_subscription_does_not_show_old_series(self):
        self.add(110)
        self.data["日本 2"]["port"] = 443
        self.watch.observe(self.s, self.data, "different")
        self.assertFalse(self.watch.trails["claude"].points)
        self.watch.observe(self.s, {}, "")
        self.assertFalse(self.watch.trails)

    def test_policy_identity_changes_clear_only_affected_route(self):
        self.add(120)
        self.add(74, group="Codex 出站", node="日本 1")
        changed = replace(self.s, group_policies={self.group: {"probe_url": "https://example.invalid"}})
        self.watch.settings_changed(self.s, changed)
        self.assertNotIn("claude", self.watch.trails)
        self.assertEqual(self.watch.trails["codex"].points[0].value, 74)
        self.watch.settings_changed(changed, replace(changed, secret="fixture"))
        self.assertFalse(self.watch.trails)

    def test_disabled_route_accepts_only_explicit_measurements(self):
        group = self.s.route_bindings["muse"]
        self.assertFalse(monitor.group_policy(self.s, group)["monitor_enabled"])
        self.add(321, group=group, node="日本 3")
        trail = self.watch.trails["muse"]
        self.assertFalse(trail.points)
        self.add(411, group=group, node="日本 3", manual=True)
        self.assertEqual(trail.points[-1].value, 411)

    def test_composite_path_cannot_attribute_a_group_value_to_the_wrong_terminal(self):
        self.data["nested"] = selector("日本 2")
        self.data[self.group] = selector("nested")
        self.add(50, node="nested")
        self.assertFalse(self.watch.trails["claude"].points)
        self.data["nested"] = selector(self.group)
        self.assertEqual(route_path(self.data, self.group), ())
        self.data["nested"] = selector("absent")
        self.assertEqual(route_path(self.data, self.group), ())

    def test_other_direct_and_external_auto_group_respect_live_selection(self):
        s = replace(self.s, route_bindings={**self.s.route_bindings, "other": "DIRECT"})
        update = monitor.GroupCheckResult("DIRECT", "", {"DIRECT": 63}, None, "")
        self.watch.observe(s, self.data, "demo2", {"DIRECT": update}, manual=True)
        self.assertEqual(self.watch.trails["other"].points[-1].value, 63)
        group = self.s.route_bindings["other"]
        self.data[group] = {"type": "URLTest", "all": ["日本 1", "日本 2"], "now": "日本 1"}
        update = monitor.GroupCheckResult(group, "日本 2", {group: 116}, None, "")
        self.watch.observe(self.s, self.data, "demo3", {group: update}, manual=True)
        self.assertFalse(self.watch.trails["other"].points)
        self.watch.observe(self.s, self.data, "demo3", {group: update._replace(current="日本 1")}, manual=True)
        self.assertEqual(self.watch.trails["other"].points[-1].value, 116)

    def test_domestic_aggregate_is_never_a_latency_or_reused_after_change(self):
        scope = monitor.domestic_probe_targets(self.s)[:3]
        self.s = replace(self.s, domestic_probe_domains=scope)
        health = {d: {"ok": False} for d in scope}
        self.watch.domestic(self.s, {scope[0]: health[scope[0]]})
        self.assertNotIn("domestic", self.watch.trails)
        self.watch.domestic(self.s, health, now=700)
        health[scope[0]]["ok"] = True
        self.watch.domestic(self.s, health, now=701)
        observed = recent_series(self.watch.trails["domestic"], 702)
        self.assertEqual(observed.values, (0, 1))
        self.assertEqual(observed.summary()[0][1], "1/3")
        self.assertNotIn("ms", str(observed.summary()))
        self.watch.settings_changed(self.s, replace(self.s, domestic_probe_domains=scope[1:]))
        self.assertNotIn("domestic", self.watch.trails)

    def test_latency_summary_includes_failures_only_in_denominator(self):
        data = Series(tuple(Point(0, x) for x in [40, 90, 80, 560, None]))
        self.assertEqual(tuple(v for _, v in data.summary()), ("未响应", "4/5", "85 ms", "25 ms"))
        self.assertEqual(Series((Point(0, 43),)).summary()[3][1], "—")

    def test_expiry_and_clock_skew(self):
        self.add(119)
        trail = self.watch.trails["claude"]
        self.assertFalse(recent_series(trail, 100+STALE_AFTER).stale)
        self.assertTrue(recent_series(trail, 101+STALE_AFTER).stale)
        self.assertTrue(recent_series(trail, 0).stale)

    def test_full_samples_match_provenance_and_do_not_modify_storage(self):
        with TemporaryDirectory() as td:
            store = QualityStore(Path(td)/"quality.json")
            node = "日本 1"
            url = monitor.group_policy(self.s, self.s.group)["probe_url"]
            fp = node_fingerprint(self.data[node])
            now = 100000
            for val, stamp, source, sig, identity in [
                (444, now-10, "light", "demo", fp), (333, now-9, "full", "old", fp),
                (222, now-8, "full", "demo", {**fp, "port": 1}),
                (5, now-HISTORY_WINDOW-5, "full", "demo", fp), (3, now+400, "full", "demo", fp),
                (410, now-3, "full", "demo", fp), (260, now-6, "full", "demo", fp),
                (210, now-1, "full", "demo", fp)
            ]:
                with patch("quality.time.time", return_value=stamp):
                    store.record("codex", "", node, url, ProbeResult("success", val, source, url),
                                 sig, identity, source=source)
            old = copy.deepcopy(store.data)
            series = full_series(store, self.s, self.data, "demo", "codex", node, now)
            self.assertEqual(series.values, (260, 410, 210))
            self.assertIn("暂定", series.reason)
            self.assertEqual(series.grade, "")
            self.assertEqual(series.score, store.score("codex", "", node, url, 1500, "demo", fp, now)["score"])
            self.assertEqual(store.data, old)
            self.assertFalse(store.path.exists())
            for slot in ("claude", "muse", "domestic"):
                self.assertFalse(full_series(store, self.s, self.data, "demo", slot, node, now).points)

    def test_full_ineligible_score_explains_reason_and_expiry(self):
        store = unittest.mock.Mock()
        store.samples.return_value = [{"time": 33+i, "delay": delay, "status": "success" if delay else "timeout"}
                                       for i, delay in enumerate([15, None, 10, 13, None])]
        args = (store, self.s, self.data, "demo", "codex", "日本 1")
        result = full_series(*args, now=40)
        self.assertEqual(result.grade, "D")
        self.assertIn("80%", result.reason)
        result = full_series(*args, now=40+STALE_AFTER)
        self.assertTrue(result.stale)
        self.assertFalse(result.grade)
        self.assertIsNone(result.score)

    def test_long_names_keep_their_identifying_suffix(self):
        title = "日本\n"+"同名 " * 600+"018"
        actual = fit_text(len, title, 18, tail=True)
        self.assertTrue(actual.startswith("日本") and actual.endswith("018"))
        self.assertIn("…", actual)
        self.assertNotIn("\n", actual)
        self.assertLessEqual(len(actual), 18)
        self.assertEqual(fit_text(len, "文", 0), "")

"""Offline tests for subscription ownership, dashboard provenance and route actions."""

import ctypes
import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image, ImageColor

import surface_art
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
    PROFILE_LIMIT,
    Profile,
    Subscription,
    Subscriptions,
    format_bytes,
    parse_subscription,
    read_subscription,
    read_subscriptions,
)
from test_regressions import example_data, selector, standard_rules


class ProductIconTest(unittest.TestCase):
    def test_google_uses_the_unchanged_official_gradient_g_in_all_themes(self):
        asset = Path(__file__).parent / "assets" / "brands" / "google.png"
        self.assertEqual(hashlib.sha256(asset.read_bytes()).hexdigest(),
                         "7b6054b2e8919bf44722eec59413da74a8fc7d16fcb827da165d0b8c8217f8e9")
        with Image.open(asset) as source:
            self.assertEqual((source.size, source.mode), ((192, 192), "RGBA"))
            for theme, palette in ui_kit.THEMES.items():
                ink = ui_kit.service_icon_ink("google", palette)
                for size in (14, 16, 18, 20, 28, 40, 56):
                    with self.subTest(theme=theme, size=size):
                        mark = surface_art.icon("google", size, ink)
                        self.assertEqual(mark.tobytes(),
                                         source.resize((size, size), Image.Resampling.LANCZOS).tobytes())


    def test_chatgpt_for_codex_and_color_muse_are_the_packaged_marks_at_each_size(self):
        assets = Path(__file__).parent / "assets" / "brands"
        with Image.open(assets / "openai.png") as source:
            mask = source.convert("RGBA").getchannel("A")
        with Image.open(assets / "muse.png") as source:
            muse = source.convert("RGBA")
        for theme, palette in ui_kit.THEMES.items():
            for size in (14, 16, 18, 20, 28, 40, 56):
                with self.subTest(theme=theme, size=size):
                    ink = ui_kit.service_icon_ink("codex", palette)
                    mark = surface_art.icon("codex", size, ink)
                    self.assertEqual(mark.mode, "RGBA")
                    self.assertEqual(mark.getchannel("A").tobytes(),
                                     mask.resize((size, size), Image.Resampling.LANCZOS).tobytes())
                    self.assertEqual(mark.convert("RGB").getcolors(), [(size*size, ImageColor.getrgb(palette["text"]))])
                    self.assertEqual(surface_art.icon("muse", size, ink).tobytes(),
                                     muse.resize((size, size), Image.Resampling.LANCZOS).tobytes())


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
        self.assertEqual(value.remaining(1900000000)[0], "时间已过")
        self.assertEqual(value.remaining(1899999999)[0], "不足 1 天")
        self.assertEqual(value.remaining(1900000000 - 86400 * 3)[0], "3 天")
        self.assertEqual(parse_subscription('{"upload":0,"download":0,"total":5}').fraction, 0)
        self.assertIsNone(parse_subscription('{"upload":0,"download":1}').fraction)
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes(2**30), "1 GiB")
        self.assertEqual(format_bytes(3 * 2**29), "1.5 GiB")

    def modern_profiles(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("ALTER TABLE profiles ADD COLUMN label TEXT")
            db.execute("ALTER TABLE profiles ADD COLUMN type TEXT")
            db.execute('ALTER TABLE profiles ADD COLUMN "order" INTEGER')
            db.execute('UPDATE profiles SET label=?,type=?,"order"=3-id', ("备用线路", "url"))
            db.execute("UPDATE profiles SET subscription_info=? WHERE id=1",
                       ('{"upload":6,"download":5,"total":500,"expire":2000000000}',))
            db.executemany('INSERT INTO profiles(id,type,label,"order",subscription_info) VALUES(?,?,?,?,?)', [
                (3, "url", "无日期", 3, '{"upload":0,"download":0,"total":0,"expire":0}'),
                (4, "file", "本地文件", 4, '{"upload":2,"download":2,"total":4,"expire":3000000000}')])
            db.commit()

    def test_multi_profile_reads_keep_duplicate_labels_tied_to_their_dates_after_switch(self):
        self.modern_profiles()
        before = self.db.read_bytes()
        first = read_subscriptions(self.s, self.root)
        self.assertEqual((first.current.name, first.active), ("#2 备用线路", Subscription(3, 100, 1900000000)))
        self.assertEqual([(p.name, p.usage.expires) for p in first.others],
                         [("#1 备用线路", 2000000000), ("无日期", None)])
        self.set_profile(1)
        second = read_subscriptions(self.s, self.root)
        self.assertEqual(second.current, first.others[0])
        self.assertEqual(second.others[0], first.current)
        self.assertEqual(second.active, Subscription(11, 500, 2000000000))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertNotIn("备用线路", repr(first))
        self.assertNotIn("test-secret", repr(second))

    def test_persistent_numbers_survive_reordering_insertion_and_another_read(self):
        from subscription_strip import profile_tiles
        self.modern_profiles()
        labels = {r.identity: r.label for r in profile_tiles(read_subscriptions(self.s, self.root))}
        with closing(sqlite3.connect(self.db)) as db:
            db.execute('UPDATE profiles SET "order"=-id')
            db.execute('INSERT INTO profiles(id,type,label,"order") VALUES(7,"url","备用线路",-9)')
            db.commit()
        self.set_profile(1)
        rows = profile_tiles(read_subscriptions(self.s, self.root))
        self.assertTrue(all(r.label == labels[r.identity] for r in rows if r.identity in labels))
        self.assertEqual(len({r.label for r in rows}), len(rows))

    def test_plan_counts_deduplicate_physical_nodes_not_labels(self):
        import hashlib
        from classic_multisub import ClassicProfile, ClassicMultiSubState
        from subscription_strip import _node_index, plan_counts
        folder = self.root / "profiles"
        folder.mkdir(exist_ok=True)
        rows = []
        for pid, name, host in ((11, "A", "one"), (12, "B", "one"), (13, "A", "two")):
            raw = f"proxies: [{{name: {name}, type: ss, server: {host}, port: 443}}]".encode()
            (folder / f"{pid}.yaml").write_bytes(raw)
            rows.append(ClassicProfile(pid, name, 1, True, hashlib.sha256(raw).digest()))
        state = ClassicMultiSubState(11, tuple(rows))
        index = _node_index(self.root, state)
        self.assertEqual(plan_counts(state, (11, 12, 13, 11), index), (3, 3, 2))
        self.assertEqual(plan_counts(state, (12,), {}), (2, 2, None))

    def test_unavailable_expiry_and_local_file_never_borrow_another_profiles_usage(self):
        self.modern_profiles()
        for identity, name, local in ((3, "无日期", False), (4, "本地文件", True)):
            self.set_profile(identity)
            result = read_subscriptions(self.s, self.root)
            self.assertEqual((result.current.name, result.current.local), (name, local))
            self.assertEqual(result.active, Subscription())
            self.assertEqual(result.others[0].usage.expires, 1900000000)
        self.set_profile(404)
        self.assertEqual(read_subscriptions(self.s, self.root), Subscriptions())

    def test_multiple_profiles_read_only_no_urls_and_no_credentials_in_display_labels(self):
        self.modern_profiles()
        malicious = ("https://demo.invalid/?key=abc", "contact@invalid.net", "10.0.1.5", "k"*36, "abc\u202eabc",
                     "代理\n标签", "令牌=ABC", "  ", "http：／／private")
        with closing(sqlite3.connect(self.db)) as db:
            db.executemany('INSERT INTO profiles(id,type,label,"order") VALUES(?,?,?,?)',
                           [(i, "url", name, i) for i, name in enumerate(malicious, 5)])
            db.commit()
        original = sqlite3.connect
        queries = []
        def capture(path, **kw):
            self.assertTrue(path.endswith("?mode=ro"))
            db = original(path, **kw)
            db.set_trace_callback(queries.append)
            return db
        with patch("subscription_summary.sqlite3.connect", side_effect=capture):
            result = read_subscriptions(self.s, self.root)
        self.assertEqual(len(result.others), 2 + len(malicious))
        for item in result.others[2:]:
            self.assertRegex(item.name, r"^订阅 \d+$")
        self.assertTrue(any("query_only" in stmt for stmt in queries))
        self.assertFalse(any("url" in stmt.lower() or "*" in stmt for stmt in queries))

    def test_profile_lock_switch_mismatch_and_huge_ids_discard_the_entire_list(self):
        self.modern_profiles()
        with patch("subscription_summary.read_preferences", side_effect=[
                ({}, {"currentProfileId": 2}, self.patch), ({}, {"currentProfileId": 1}, self.patch)]):
            self.assertEqual(read_subscriptions(self.s, self.root), Subscriptions())
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertEqual(read_subscriptions(self.s, self.root), Subscriptions())
            db.rollback()
        for settings in (Settings(secret="bad"), Settings(api="http://localhost:7676", secret="test")):
            self.assertEqual(read_subscriptions(settings, self.root), Subscriptions())
        for identity in (2**65, False, "2", -2**68):
            self.set_profile(identity)
            self.assertEqual(read_subscriptions(self.s, self.root), Subscriptions())

    def test_bounded_list_always_includes_last_active_profile_and_tolerates_bad_sibling(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("UPDATE profiles SET subscription_info=? WHERE id=1", ("x"*8300,))
            db.executemany("INSERT INTO profiles(id,subscription_info) VALUES(?,?)",
                           [(i, json.dumps({"expire": 1900000000+i})) for i in range(3, PROFILE_LIMIT+9)])
            db.commit()
        self.set_profile(PROFILE_LIMIT+5)
        result = read_subscriptions(self.s, self.root)
        self.assertTrue(result.truncated)
        self.assertEqual(result.active.expires, 1900000000+PROFILE_LIMIT+5)
        self.assertLessEqual(len(result.others), PROFILE_LIMIT)
        self.assertEqual(result.others[0].usage, Subscription())
        self.assertEqual(result.others[1].usage.expires, 1900000000)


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

    def test_subscription_projection_never_mixes_dates_quota_or_old_names(self):
        now = self.signals.now
        active = Profile(11, "主订阅", Subscription(3, 10, now-1))
        other = Profile(22, "副订阅", Subscription(8, 12, now+36000))
        model = replace(self.signals, subscription=Subscriptions(active, (other,)))
        result = model.snapshot()
        self.assertEqual(result.expiry[0], "时间已过")
        self.assertEqual(result.fraction, .3)
        self.assertEqual(result.profiles[0].deadline, result.expiry[1])
        self.assertEqual(result.profiles[1].remaining, "不足 1 天")
        self.assertEqual(result.profiles[1].usage, "8 B / 12 B")
        self.assertNotIn("主订阅", repr(result))
        self.assertEqual(replace(model, problem="状态待同步").snapshot().profiles, ())
        changed = replace(model, subscription=Subscriptions(other, (active,))).snapshot()
        self.assertEqual(changed.profiles, result.profiles[::-1])
        self.assertEqual(changed.expiry[1], result.profiles[1].deadline)
        self.assertNotEqual(changed.fraction, result.fraction)

    def line(self, **updates):
        return replace(self.signals, **updates).snapshot().line("claude")

    def test_fresh_rule_verified_measurement_only(self):
        self.assertEqual(self.line().status, "测速有响应")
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
        self.assertEqual(self.line().status, "测速未通过")
        self.assertEqual(self.line(errors={"claude"}).status, "巡检未完成")
        cooling = self.line(waits={"claude": 61})
        self.assertEqual((cooling.metric, cooling.checkable), ("1:01", False))
        self.sample()
        self.assertEqual(self.line(pools={"claude": "outside"}).status, "不在候选内")
        self.s.route_cooldowns["claude"] = self.signals.now+180
        self.assertEqual(self.line().status, "探测暂停")

    def test_manual_test_when_monitor_off_does_not_enable_it(self):
        self.assertEqual(self.signals.snapshot().line("muse").status, "仅手动测速")
        self.sample("muse")
        self.assertEqual(self.signals.snapshot().line("muse").status, "仅手动测速")
        self.sample("muse", manual=True)
        self.assertIn("定时测速仍关闭", self.signals.snapshot().line("muse").reason)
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
        self.assertEqual(self.signals.snapshot().line("other").status, "由 FlClash 选点")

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

    def test_global_switch_only_counts_distinct_groups_eligible_in_settings(self):
        selected = self.s.route_bindings["codex"]
        other = self.s.route_bindings["other"]
        for group in (selected, other):
            self.s.group_policies[group] = {"monitor_enabled": True, "auto_switch_enabled": True}
        self.assertEqual(self.signals.snapshot().automatic, 2)
        self.data.pop(selected)
        self.assertEqual(self.signals.snapshot().automatic, 1)
        for kind in ("URLTest", "LoadBalance", "Fallback", "Direct"):
            self.data[other]["type"] = kind
            view = self.signals.snapshot()
            self.assertEqual(view.automatic, 0)
            self.assertEqual(view.line("other").controls.mode, "monitor")
        self.data[other]["type"] = "Selector"
        self.s.route_bindings["codex"] = other
        self.assertEqual(self.signals.snapshot().automatic, 1)

    def test_proxy_absence_is_distinct_from_controller_and_group_access(self):
        state = replace(self.signals, tun=False, system_proxy=False).snapshot()
        self.assertTrue(state.connected)
        self.assertTrue(state.no_default_entry)
        self.assertEqual(state.line("claude").action, "entry")
        self.assertEqual((state.ready, state.issues), (0, ()))
        self.assertEqual(self.line(tun=True, system_proxy=False).action, "observe")
        self.assertEqual(self.line(tun=None, system_proxy=False).action, "observe")

    def test_local_port_does_not_multiply_route_warnings(self):
        self.sample("google", 1)
        self.sample("codex", 1)
        self.sample("claude", None)
        self.sample("muse", 1, manual=True)
        health = {k: {"ok": True} for k in domestic_probe_targets(self.s)}
        health[next(iter(health))]["ok"] = False
        self.watch.domestic(self.s, health, now=self.signals.now)
        local = replace(self.signals, independent=True, tun=False, system_proxy=False)
        view = local.snapshot()
        self.assertEqual([r.slot for r in view.issues], ["claude", "domestic"])
        row = view.line("codex")
        self.assertEqual((row.status, row.metric, row.action), ("测速有响应", "1 ms", "entry"))
        self.assertEqual(row.tone, "warn")
        self.assertIn("实际访问未验证", row.reason)
        self.assertTrue(view.line("muse").one_off)
        self.assertEqual(view.line("claude").action, "measure")
        for change in (dict(waits={"codex": 30}), dict(findings={}), dict(signature="old")):
            self.assertNotEqual(replace(local, **change).snapshot().line("codex").action, "entry")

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

    def test_home_import_only_while_classic_is_offline_and_idle(self):
        fresh = replace(self.signals, data={}, config=False, mode="")
        self.assertTrue(fresh.snapshot().offer_import)
        self.assertFalse(self.signals.snapshot().offer_import)
        for changes in (dict(independent=True), dict(checking=True), dict(failed=True),
                        dict(problem="状态待同步"), dict(data=self.data)):
            with self.subTest(changes=list(changes)):
                self.assertFalse(replace(fresh, **changes).snapshot().offer_import)
        local = replace(self.signals, independent=True)
        self.assertEqual(local.snapshot().connection, "本机已连接")
        self.assertEqual(self.signals.snapshot().connection, "已连 FlClash")
        for changes in (dict(mode="direct"), dict(mode="global"), dict(data={}), dict(config=False)):
            state = replace(local, **changes).snapshot()
            self.assertTrue(all('FlClash' not in line.reason for line in state.lines))

    def test_unavailable_connection_hides_subscription_and_last_path(self):
        snapshot = replace(self.signals, problem="状态待同步",
                           subscription=Subscription(12, 43, 1950000000)).snapshot()
        self.assertEqual(snapshot.usage[0], "未提供")
        self.assertFalse(any(x.node or x.checkable for x in snapshot.lines))
        self.assertFalse(snapshot.issues)

"""Classic routes backed by the two-level monitorPrevious layout."""
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from dataclasses import replace
import gc
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import tkinter as tk
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote

import all_nodes
import main
import monitor as m
from config_store import read_config_snapshot
from recovery import StartupRegions, choose_offer
from standalone.engine import connection_choice
from subscription_summary import Profile, Subscription, Subscriptions
from test_regressions import immediate_thread, selector, standard_rules


SLOTS = ("google", "codex", "claude", "muse", "other")
ROUTES = tuple(m.DEFAULT_ROUTE_BINDINGS[k] for k in SLOTS)
NESTED = {"google": ("AI", "Antigravity"), "codex": ("Codex", "Codex"), "other": ("日常", "日常")}
HIDDEN = {f"{place} · {role}" for place in ("东京", "俄勒冈")
          for role in ("AI", "Codex", "WireGuard", "日常")}
AREAS = ("日本", "美国", "英国")
UK = "🇬🇧英国-AI(通用)"
PROFILE = ("新加坡 1", UK, *(f"香港 {i}" for i in range(51)))


def catalog():
    data = {"DIRECT": {"type": "Direct"}, "GLOBAL": selector("DIRECT")}
    for index, name in enumerate(PROFILE):
        data[name] = {"type": "Vless", "provider-name": (None, "", "default")[index % 3]}
    for city, site in (("东京", "Tokyo"), ("俄勒冈", "Oregon")):
        for role, kind in (("AI", "TCP"), ("Codex", "Code"), ("日常", "Web"), ("WireGuard", "WG")):
            nodes = []
            for suffix in (("",) if kind == "WG" else ("", "B")):
                name = f"{site}-{kind}{suffix}"
                provider = site + "LocalWG" if kind == "WG" else f"Private{site}{kind}{suffix}"
                data[name] = {"type": "WireGuard" if kind == "WG" else "SSH", "provider-name": provider}
                nodes.append(name)
            data[f"{city} · {role}"] = dict(selector(*nodes), hidden=True)
    for slot, (role, label) in NESTED.items():
        child = label + " · 其他节点"
        data[child] = selector(*PROFILE)
        data[m.DEFAULT_ROUTE_BINDINGS[slot]] = selector(
            f"东京 · {role}", f"俄勒冈 · {role}", "东京 · WireGuard", "俄勒冈 · WireGuard", child)
    for slot in ("muse", "claude"):
        data[m.DEFAULT_ROUTE_BINDINGS[slot]] = selector(*PROFILE)
    return data


def settings(slot="codex", regions=AREAS, **overrides):
    group = m.DEFAULT_ROUTE_BINDINGS[slot]
    policy = dict(regions=list(regions), monitor_enabled=True, auto_switch_enabled=False, mode="阈值切换")
    return m.Settings(group=group, regions=regions, notify=False, domestic_rules_verified=True,
                      group_policies={group: {**policy, **overrides}}, group_regions={group: list(regions)})


class ClassicGroups(unittest.TestCase):
    def test_bound_then_visible_then_fallback_and_direct_last(self):
        data = catalog()
        data["公开组"] = selector(UK)
        data["自动测速"] = dict(selector(UK), type="URLTest")
        fallbacks = tuple(label + " · 其他节点" for _, label in NESTED.values())
        self.assertEqual({n for n, e in data.items() if e.get("hidden")}, HIDDEN)
        self.assertEqual(m.route_group_options(data, "google", settings=settings()),
                         (*ROUTES, "公开组", *fallbacks))
        self.assertEqual(m.route_group_options(data, "other", settings=settings()),
                         (*ROUTES, "公开组", "自动测速", *fallbacks, "DIRECT"))
        self.assertTrue(HIDDEN.isdisjoint(m.route_group_options(data, "google")))
        self.assertTrue(HIDDEN.issubset(m.route_group_options(data, "google", include_hidden=True)))

    def test_bound_hidden_group_remains_reachable(self):
        s = settings()
        custom = replace(s, route_bindings={**s.route_bindings, "codex": "东京 · Codex"})
        groups = m.route_group_options(catalog(), "google", settings=custom)
        self.assertEqual(groups[1], "东京 · Codex")
        self.assertEqual(HIDDEN.intersection(groups), {"东京 · Codex"})

    def test_duplicate_leaves_prefer_active_then_first_valid_branch(self):
        data, s = catalog(), settings()
        group = data[s.group]
        first, second, *_, last = group["all"]
        for child in (first, second):
            data[child]["all"].extend((UK, "DIRECT", "GLOBAL", "missing", "自动"))
        data["自动"] = dict(selector(UK), type="URLTest")
        for active, expected in ((second, second), (last, last), (group["all"][2], first)):
            group["now"] = active
            owners = m.nested_leaf_owners(data, s.group, s)
            self.assertEqual(owners[UK], expected)
            self.assertEqual(len(owners), 59)
            self.assertFalse(set(owners).intersection({"自动", "missing", "GLOBAL", "DIRECT"}))
            self.assertFalse(m.direct_member(data, s.group, UK))
        data[first]["all"].append(UK)
        self.assertEqual(m.nested_leaf_owners(data, s.group, s)[UK], second)

    def test_nested_pool_and_first_bind_respect_mode_and_explicit_clear(self):
        app = main.App.__new__(main.App)
        data = app.data = catalog()
        for slot in NESTED:
            s = settings(slot)
            policy = m.group_policy(s, s.group)
            pool = m.nested_candidate_pool(data, s.group, policy, s)
            self.assertEqual(len(pool.members), 59)
            self.assertEqual(len(pool.nodes), 7)
            self.assertEqual(pool.current, data[data[s.group]["now"]]["now"])
            self.assertEqual(m.initial_regions(data, s.group, "稳住 IP", settings=s), AREAS)
            first = m.Settings(group=s.group)
            self.assertEqual(m.initial_regions(data, s.group, "稳住 IP", settings=first), ("日本",))
            all_regions = m.initial_regions(data, s.group, "阈值切换", settings=first)
            self.assertEqual(set(all_regions), {*AREAS, "新加坡", "香港"})
            for waiting in (False, True):
                s = settings(slot, (), awaiting_initial_regions=waiting)
                updated = replace(s, **app._policy_defaults(s, [s.group]))
                self.assertEqual(updated.regions, all_regions if waiting else ())
        s = m.Settings(group=ROUTES[-1])
        fresh = replace(s, **app._policy_defaults(s, ROUTES))
        self.assertEqual(m.active_mode(fresh), "阈值切换")
        self.assertEqual(m.group_policy(fresh, ROUTES[2])["mode"], "稳住 IP")


class Transport:
    """Run Controller's actual GET/PUT paths against a changing, isolated proxy snapshot."""

    def __init__(self, data):
        self.live = deepcopy(data)
        self.puts, self.probes, self.reads = [], [], []
        self.ignore = set()

    def request(self, method, path, **kwargs):
        if (method, path) == ("GET", "/proxies"):
            self.reads.append(len(self.puts))
            return SimpleNamespace(json=lambda: {"proxies": deepcopy(self.live)})
        if method == "GET" and path.endswith("/delay"):
            node = unquote(path.split("/")[2])
            self.probes.append(node)
            return SimpleNamespace(status_code=200, json=lambda: {"delay": 12 if node == UK else 180})
        if method == "PUT" and path.startswith("/proxies/"):
            group = unquote(path[len("/proxies/"):])
            name = kwargs["json"]["name"]
            assert name in self.live[group]["all"]
            self.puts.append((group, name))
            if group not in self.ignore:
                self.live[group]["now"] = name
            return SimpleNamespace(status_code=204)
        raise AssertionError((method, path))


class AutomaticSwitch(unittest.TestCase):
    def test_stable_failover_uses_same_region_then_falls_back_in_both_runtimes(self):
        current, near, far, denied = "日本 A", "日本 B", "美国 C", "英国 D"
        nodes = current, near, far, denied
        for slot in SLOTS:
            s = settings(slot, ("美国", "日本"), mode="稳住 IP", auto_switch_enabled=True)
            data = {name: {"type": "Vless"} for name in nodes}
            data[s.group] = selector(*nodes)
            # Cross-region evidence and lower latency cannot displace a local backup.
            data[far]["_exit"] = ("美国", time.time() + 90)
            for independent in (False, True):
                for first, retry, local, expected in (
                        (2200, 0, 75, current), (0, 2100, 75, current),
                        (0, 0, 75, near), (0, 0, 0, far)):
                    with self.subTest(slot=slot, standalone=independent, first=first, retry=retry, local=local):
                        transport = Transport(data)
                        api = m.Controller(s)
                        api.independent_controller = independent
                        api.request = transport.request
                        samples = {current: first, near: local, far: 8, denied: 1}
                        remeasure = Mock(return_value=retry)
                        result = m.check(api, data, lambda: True, Mock(), delay=samples.__getitem__,
                                         remeasure=remeasure)
                        self.assertEqual(result.current, expected)
                        self.assertNotIn(denied, result.values)
                        self.assertEqual(remeasure.call_count, int(first == 0))
                        self.assertEqual(transport.puts, [] if expected == current else [(s.group, expected)])

    def test_stable_startup_does_not_replace_an_eligible_exit_with_an_old_preference(self):
        s = settings("claude", ("英国", "新加坡"), mode="稳住 IP")
        data = catalog()
        check = m.StartupCheck(data, time.monotonic() + 10, [s.group], lambda: s)
        with patch.object(check, "preferred", return_value=UK), patch.object(m.Controller, "request") as request:
            result = m.check_groups(s, [s.group], data, lambda: True, Mock(), startup=check,
                                    before_switch=Mock())[s.group]
        self.assertFalse(result.error)
        self.assertFalse(result.switch)
        request.assert_not_called()

    def test_stable_recovery_offer_and_reconnect_respect_the_failed_nodes_region(self):
        s = settings("google", ("英国", "日本"), mode="稳住 IP")
        current, near = "日本 A", "日本 B"
        nodes = current, near, UK
        data = {n: {"type": "Vless"} for n in nodes}
        data[s.group] = selector(*nodes)
        for local, expected in ((88, near), (0, UK)):
            values = {current: 0, near: local, UK: 5}
            result = m.GroupCheckResult(s.group, current, values, None, "")
            self.assertEqual(choose_offer(s, data, "google", result).target, expected)
            self.assertEqual(connection_choice(nodes, s.regions, data, current, paused=False, stable=True,
                                               delays=values), expected)

    def test_nested_stable_failover_prefers_local_backup_then_other_chosen_region(self):
        s = settings("codex", ("英国", "日本"), mode="稳住 IP", auto_switch_enabled=True)
        for local, expected in ((90, "Tokyo-CodeB"), (0, UK)):
            data = catalog()
            transport = Transport(data)
            values = {"Tokyo-Code": 0, "Tokyo-CodeB": local, "Tokyo-WG": 0, UK: 5}
            with patch.object(m.Controller, "request", side_effect=transport.request):
                result = m.check(m.Controller(s), data, lambda: True, Mock(), delay=values.__getitem__)
            self.assertEqual(result.current, expected)
            self.assertEqual(m.nested_node(transport.live, s.group, s), expected)

    def test_daily_and_startup_choose_fast_healthy_leaf_and_verify_both_groups(self):
        for slot, (_, label) in NESTED.items():
            for startup in (False, True):
                with self.subTest(slot=slot, startup=startup):
                    s = settings(slot, ("美国", "英国"), auto_switch_enabled=True)
                    data = catalog()
                    api = Transport(data)
                    child = label + " · 其他节点"
                    checker = None
                    if startup:
                        now = time.monotonic()
                        window = StartupRegions(s, now)
                        evidence = {slot: SimpleNamespace(level="ok")}
                        window.observe(s, data, now, evidence)
                        ready = window.take(s, now, evidence, {})
                        self.assertEqual(ready, (s.group,))
                        checker = window.begin(data, ready, lambda: s, now, classic=True)
                        self.assertIsNotNone(checker)
                    verify = Mock()
                    with patch.object(m.Controller, "request", side_effect=api.request):
                        results = m.check_groups(s, [s.group], data, lambda: True, Mock(),
                                                 before_switch=verify, startup=checker)
                    result = m.checked_group_results(data, api.live, results)[s.group]
                    self.assertFalse(result.error, result.error)
                    self.assertEqual(api.puts, [(child, UK), (s.group, child)])
                    self.assertEqual(api.reads[-2:], [1, 2])
                    self.assertEqual(result.switch.new, UK)
                    self.assertEqual(result.current, child)
                    self.assertEqual(m.nested_node(api.live, s.group, s), UK)
                    verify.assert_called()
                    if startup:
                        self.assertTrue(all(m.region(n, data) in s.regions for n in api.probes))
                    api.live[child]["now"] = PROFILE[0]
                    changed = m.checked_group_results(data, api.live, results)[s.group]
                    self.assertIsNone(changed.switch)
                    self.assertTrue(changed.error)

    def test_paused_pinned_cooldown_disabled_and_steady_do_not_switch(self):
        s = settings(auto_switch_enabled=True, mode="速度优先")
        for guarded in (replace(s, paused=True), replace(s, route_cooldowns={"codex": time.time()+120}),
                        settings(), settings(auto_switch_enabled=True, pinned_node="Tokyo-Code"),
                        settings(auto_switch_enabled=True, mode="稳住 IP")):
            data = catalog()
            api = Transport(data)
            with patch.object(m.Controller, "request", side_effect=api.request):
                result = m.check_groups(guarded, [s.group], data, lambda: True, Mock(), probe_all=False)[s.group]
            self.assertFalse(result.error, result.error)
            self.assertIsNone(result.switch)
            self.assertNotIn(UK, api.probes)
            self.assertFalse(api.puts)

    def test_denied_second_write_never_activates_the_child(self):
        s, data = settings(), catalog()
        transport = Transport(data)
        with patch.object(m.Controller, "request", side_effect=transport.request), self.assertRaises(m.ProbeUnavailable):
            m.switch_nested_leaf(m.Controller(s), data, "Codex · 其他节点", UK,
                                 write_valid=lambda: not transport.puts)
        self.assertEqual(transport.puts, [("Codex · 其他节点", UK)])
        self.assertEqual(transport.live[s.group]["now"], "东京 · Codex")

    def test_skip_redundant_writes_but_confirm_the_full_path(self):
        s, child = settings(), "Codex · 其他节点"
        for active, preselected in ((True, False), (False, True), (True, True)):
            data = catalog()
            if active:
                data[s.group]["now"] = child
            if preselected:
                data[child]["now"] = UK
            transport = Transport(data)
            with patch.object(m.Controller, "request", side_effect=transport.request):
                latest, ok = m.switch_nested_leaf(m.Controller(s), data, child, UK)
            self.assertTrue(ok)
            self.assertEqual(m.nested_node(latest, s.group, s), UK)
            expected = ([] if preselected else [(child, UK)]) + ([] if active else [(s.group, child)])
            self.assertEqual(transport.puts, expected)
            self.assertEqual(transport.reads[-1], len(expected))

    def test_rule_change_after_child_confirmation_stops_automatic_parent_write(self):
        s = settings(regions=("美国", "英国"), auto_switch_enabled=True)
        data = catalog()
        transport = Transport(data)

        def verify(_):
            if transport.puts:
                raise m.ProbeUnavailable("分流已变化")

        with patch.object(m.Controller, "request", side_effect=transport.request):
            result = m.check_groups(s, [s.group], data, lambda: True, Mock(), before_switch=verify)[s.group]
        self.assertIn("分流已变化", result.error)
        self.assertIsNone(result.switch)
        self.assertEqual(transport.puts, [("Codex · 其他节点", UK)])

    def test_shared_submenu_does_not_displace_another_routes_pin(self):
        s, data = settings(), catalog()
        other, shared = s.route_bindings["other"], "东京 · WireGuard"
        data[other]["now"] = shared
        data[shared]["all"].append("Tokyo-WebB")
        s = replace(s, group_policies={**s.group_policies, other: {"pinned_node": data[shared]["now"]}})
        transport = Transport(data)
        with patch.object(m.Controller, "request", side_effect=transport.request), self.assertRaises(m.ProbeUnavailable):
            m.switch_nested_leaf(m.Controller(s), data, shared, "Tokyo-WebB")
        self.assertFalse(transport.puts)


class ClassicPanel(unittest.TestCase):
    """Exercise both Tk views, local configuration persistence, and the real manual worker."""

    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(cls.release)
        cls.addClassCleanup(stack.close)
        cls.file = Path(stack.enter_context(TemporaryDirectory())) / "config.json"
        stack.enter_context(patch.multiple(main, CONFIG=cls.file, migrate_user_files=Mock(),
                                          startup_enabled=Mock(return_value=False), apply_win_titlebar=Mock(),
                                          read_windows_proxy_state=Mock(return_value={}), messagebox=Mock()))
        stack.enter_context(patch("main.pystray.Icon"))
        stack.enter_context(patch.object(m.Controller, "request", side_effect=AssertionError("unexpected network")))
        cls.root = tk.Tk()
        cls.root.withdraw()
        stack.callback(cls.root.destroy)
        cls.app = main.App(cls.root)
        cls.root.update_idletasks()

    @classmethod
    def release(cls):
        cls.app = cls.root = None
        gc.collect()

    def setUp(self):
        app = self.app
        app.override_cancel = app._startup_regions = app._subscription_identity = None
        app.busy = app.connection_stale = app._selection_memory_ready = False
        app.runtime = {"mode": "rule"}
        app.search.set("")
        app.select_page(0)
        self.open_route("codex")

    def open_route(self, slot, regions=AREAS):
        app = self.app
        app.s = settings(slot, regions)
        app.group.set(app.s.group)
        app.mode_seg.set(m.active_mode(app.s))
        app._refresh_group_timing()
        app.apply_node_snapshot(catalog())
        app._home_subscription = Subscriptions(Profile(1, "射手座", Subscription()))
        app.refresh_route_settings()
        inv = app.inventory
        inv._source_key, inv.scope = None, "all"
        inv.query.set("")
        inv.refresh()

    def test_sources_filter_profile_and_keep_original_provider_scope(self):
        app, inv = self.app, self.app.inventory
        self.assertEqual(inv._stats, "2 个运行来源 · 67 个节点")
        self.assertEqual(tuple(inv.source["values"]), ("运行来源", "射手座 · 配置节点", "自建附加节点"))
        self.assertEqual(tuple(inv.target["values"]), tuple(app.group["values"]))
        self.assertEqual(tuple(app.group["values"])[:5], ROUTES)
        self.assertTrue(HIDDEN.isdisjoint(inv.target["values"]))
        self.assertEqual(inv.groups[-1][1], "自建附加节点 · 本地附加源")
        self.assertEqual(len(inv.groups[-1][2]), 14)
        self.assertEqual(all_nodes.favorite_scope(app, "自建附加节点", "Tokyo-Code"),
                         ("classic", 1, "PrivateTokyoCode"))
        inv.source.current(1)
        inv.filter_changed(None)
        self.assertEqual(set(inv.live.values()), set(PROFILE))
        inv.source.current(2)
        inv.filter_changed(None)
        self.assertEqual(len(inv.live), 14)
        self.assertTrue(set(PROFILE).isdisjoint(inv.live.values()))
        inv.query.set("PrivateTokyoCode")
        inv.refresh()
        self.assertEqual(set(inv.live.values()), {"Tokyo-Code", "Tokyo-CodeB"})

    def test_multiple_subscriptions_are_separate_sections(self):
        app, inv = self.app, self.app.inventory
        for provider in ("一毛机场", "AMAZON"):
            for i in range(2):
                app.data[f"{provider}-{i}"] = {"type": "Vless", "provider-name": provider}
        inv.refresh()
        self.assertEqual(inv._stats, "4 个运行来源 · 71 个节点")
        self.assertEqual(tuple(inv.source["values"])[2:4], ("一毛机场 · 附加订阅", "AMAZON · 附加订阅"))
        inv.source.current(3)
        inv.filter_changed(None)
        self.assertEqual(set(inv.live.values()), {"AMAZON-0", "AMAZON-1"})
        buttons = {w.label.cget("text"): w for w in inv.profile_box.master.winfo_children()
                   if isinstance(w, main.PillButton)}
        self.assertIn("导入到独立模式", buttons)
        self.assertEqual(buttons["多订阅设置"]._variant, "tonal")
        with patch.object(app, "select_page") as select:
            buttons["多订阅设置"]._command()
            select.assert_called_once_with(6)

    def test_all_three_parents_multi_select_persist_and_display_leaf_rows(self):
        app = self.app
        for slot, (_, label) in NESTED.items():
            with self.subTest(slot=slot):
                self.open_route(slot, ())
                group = app.s.group
                self.assertEqual(app.region_title.cget("text"), "候选地区")
                self.assertTrue(app.mode_seg.winfo_manager())
                self.assertTrue(all(btn.winfo_manager() for btn in app.bulk_buttons))
                self.assertTrue(app.manual_pick_action.winfo_manager())
                self.assertEqual(set(app.region_keys), {*AREAS, "香港", "新加坡"})
                for key in AREAS:
                    app.on_chip_click(key)
                for saved in (app.s, read_config_snapshot(self.file)[0]):
                    self.assertEqual(saved.regions, AREAS)
                    self.assertEqual(saved.group_policies[group]["regions"], list(AREAS))
                    self.assertEqual(saved.group_regions[group], list(AREAS))
                rows = {item[0]: item for item in app.card_grid._items}
                self.assertEqual(len(rows), 7)
                self.assertEqual(rows[app.current][4:6], ("当前", True))
                self.assertEqual(app.card_grid.sources[UK], label + " · 其他节点")
                self.assertNotIn(PROFILE[0], rows)
                app.switch_view_mode("table")
                self.assertTrue(app._table_rows[app.current][4])
                self.assertEqual(app._table_rows[UK][-1], label + " · 其他节点")
                app.switch_view_mode("cards")
                app.select_all(True)
                self.assertEqual(len(app.card_grid._items), 59)
                self.assertEqual(app.s.regions, tuple(app.region_keys))
                app.select_all(False)
                self.assertEqual(app.s.group_regions[group], [])
                self.assertEqual(app.s.group_policies[group]["regions"], [])
                self.assertEqual(app.s.regions, ())
                self.assertFalse(app.card_grid._items)

    def test_stable_mode_preserves_multiple_regions_and_bulk_buttons_in_every_selector(self):
        app = self.app
        for slot in SLOTS:
            with self.subTest(slot=slot):
                self.open_route(slot, ())
                group = app.s.group
                app.select_all(True)
                choices = tuple(app.region_keys)
                self.assertGreater(len(choices), 1)
                app.select_mode("稳住 IP")
                self.assertEqual(app.s.regions, choices)
                self.assertIn("优先同地区备用", app.mode_desc_var.get())
                self.assertTrue(all(btn.winfo_manager() for btn in app.bulk_buttons))
                self.assertEqual(app._focused_pool(m.group_policy(app.s, group)).regions, choices)
                app.bulk_buttons[1]._command()
                self.assertEqual(app.s.regions, ())
                self.assertFalse(app.card_grid._items)
                first, second = choices[:2]
                app.region_chips[first]._on_click()
                app.region_chips[second]._on_click()
                self.assertEqual(app.s.regions, choices[:2])
                self.assertTrue(all(app.region_chips[k]._selected for k in choices[:2]))
                self.assertEqual(read_config_snapshot(self.file)[0].group_regions[group], list(choices[:2]))
                app.region_chips[first]._on_click()
                self.assertEqual(app.s.regions, (second,))
                app.bulk_buttons[0]._command()
                self.assertEqual(app.s.regions, choices)
                app.select_mode("速度优先")
                self.assertEqual(app.s.regions, choices)
                self.assertFalse(m.group_policy(app.s, group)["auto_switch_enabled"])

    def test_route_switches_and_lock_are_bound_to_actual_leaf(self):
        app = self.app
        for slot in NESTED:
            self.open_route(slot)
            self.assertTrue(app.route_auto_switches[slot]._enabled)
            self.assertFalse(app.route_lock_buttons[slot]._disabled)
            app.route_auto_vars[slot].set(True)
            app.update_route_policy(slot, "auto_switch_enabled")
            self.assertTrue(m.group_policy(app.s, app.s.group)["auto_switch_enabled"])
            app.toggle_route_node_lock(slot)
            self.assertEqual(m.group_policy(app.s, app.s.group)["pinned_node"], app.current)
            self.assertEqual(app.current, m.nested_node(app.data, app.s.group, app.s))
            app.toggle_route_node_lock(slot)
            self.assertFalse(m.group_policy(app.s, app.s.group)["pinned_node"])

    def test_overview_matches_settings_only_for_verified_routes(self):
        app = self.app
        app.live_rules = standard_rules(app.s)
        app.update_live_route_conflicts()
        app.select_page(5)
        home = app.home.surface
        home.activate("pick/codex")
        self.assertTrue(home.model.line("codex").controls.can_lock)
        home.activate("mode/auto")
        self.assertEqual(home.model.line("codex").controls.mode, "auto")
        self.assertEqual(home.model.automatic, 1)
        home.activate("lock")
        self.assertEqual(m.group_policy(app.s, app.s.group)["pinned_node"], "Tokyo-Code")
        app.live_rules = []
        app.update_live_route_conflicts()
        app.update_route_cards()
        self.assertIsNone(home.model.line("codex").controls)

    def pick(self, transport, inventory=False):
        app, inv = self.app, self.app.inventory
        with patch.object(m.Controller, "request", side_effect=transport.request), \
                patch("main.threading.Thread", immediate_thread):
            if inventory:
                with patch.object(app, "manual_node", wraps=app.manual_node) as manual:
                    inv.switch(("射手座", UK))
                    manual.assert_called_once_with(UK, inventory_group=app.s.group)
            else:
                app.manual_node(UK)
        while not app.events.empty():
            app._handle_event(app.events.get_nowait())

    def test_verified_child_then_parent_from_strategy_and_inventory(self):
        app = self.app
        for slot, (_, label) in NESTED.items():
            for inventory in (False, True):
                with self.subTest(slot=slot, inventory=inventory):
                    self.open_route(slot)
                    child = label + " · 其他节点"
                    inv = app.inventory
                    self.assertEqual(inv.tokens["射手座", UK].state, "可切换")
                    self.assertEqual(inv.tokens["自建附加节点", app.current].state, "当前节点")
                    transport = Transport(app.data)
                    self.pick(transport, inventory)
                    self.assertEqual(transport.puts, [(child, UK), (app.s.group, child)])
                    self.assertEqual(transport.reads[-2:], [1, 2])
                    self.assertEqual(app.current, UK)
                    self.assertIn("已切换", app.status.get())
                    self.assertIn(child, app.status.get())
                    self.assertIn(UK, app.status.get())
                    self.assertTrue(next(row[5] for row in app.card_grid._items if row[0] == UK))
                    inv.refresh()
                    self.assertEqual(inv.tokens["射手座", UK].state, "当前节点")

    def test_manual_inventory_pick_keeps_empty_pool_and_auto_disabled(self):
        self.open_route("other", ())
        app = self.app
        self.assertEqual(app.inventory.tokens["射手座", UK].state, "手动可选")
        self.pick(Transport(app.data), inventory=True)
        self.assertEqual(app.current, UK)
        self.assertFalse(app.s.regions)
        self.assertFalse(m.group_policy(app.s, app.s.group)["auto_switch_enabled"])

    def test_manual_memory_records_only_the_parents_direct_selection(self):
        app = self.app
        app.s = replace(app.s, paused=True)  # Exclude passive memory updates for unrelated flat groups.
        app._selection_memory_ready = True
        origin = (self.file.parent, 7, "revision", "", "")
        with patch("main.selection_origin", return_value=origin), \
                patch("main.remember_current_selections", return_value=True) as remember:
            self.pick(Transport(app.data))
        self.assertEqual(app.current, UK)
        self.assertEqual(remember.call_args.kwargs["groups"], {app.s.group: "Codex · 其他节点"})
        self.assertEqual(set(remember.call_args.kwargs["confirmed"]), {app.s.group})

    def test_stale_path_and_unconfirmed_child_or_parent_do_not_report_success(self):
        app = self.app
        child = "Codex · 其他节点"
        for change, count in (("rotated", 0), ("replaced", 0), (child, 1), (app.s.group, 2)):
            with self.subTest(change=change):
                self.open_route("codex")
                transport = Transport(app.data)
                if change == "rotated":
                    transport.live[child]["now"] = PROFILE[2]
                elif change == "replaced":
                    transport.live[UK]["provider-name"] = "new-provider"
                else:
                    transport.ignore.add(change)
                self.pick(transport)
                self.assertEqual(len(transport.puts), count)
                self.assertNotEqual(app.current, UK)
                self.assertNotIn("已切换", app.status.get())

    def test_multisub_plan_confirmation_and_legacy_call_contract(self):
        app = self.app
        plan = SimpleNamespace(action_title="启用两份附加订阅", confirm_note="选择了两份订阅")
        for conflict in (dict(restore=True), dict(repair_evidence="old"), dict(apps=object())):
            app.configure_override(multisub=plan, **conflict)
            self.assertIsNone(app.override_cancel)
        profile = (1, "standard", None, 7)
        with patch.multiple(main, find_root=Mock(return_value=self.file.parent),
                            check_current_profile=Mock(return_value=profile), find_executable=Mock(return_value=None),
                            capture_selections=Mock(return_value=(None, "")), offline_lock=Mock(return_value=nullcontext()),
                            wait_verify=Mock(side_effect=InterruptedError)), \
                patch("main.threading.Thread", immediate_thread), patch("main.change_override") as change, \
                patch("main.messagebox.askyesno", return_value=True) as ask:
            app.apply_classic_multisub(plan)
            self.assertEqual(ask.call_args.args[0], plan.action_title)
            self.assertIn(plan.confirm_note, ask.call_args.args[1])
            self.assertIs(change.call_args.kwargs["multisub"], plan)
            legacy = {k: v for k, v in change.call_args.kwargs.items() if k != "multisub"}
            app.override_cancel = None
            app.configure_override(multisub=None, confirmed=True)
            self.assertEqual(change.call_count, 2)
            self.assertEqual(change.call_args.kwargs, legacy)
            self.assertNotIn("multisub", change.call_args.kwargs)
            # Legacy second positional confirmed argument remains compatible.
            app.override_cancel = None
            app.configure_override(False, True)
            self.assertEqual(change.call_count, 3)

    def test_inventory_nested_out_of_region_and_stable_outside_hint_preserved(self):
        app, inv = self.app, self.app.inventory
        self.open_route("codex", ("日本",))
        hk = PROFILE[2]  # 香港 0, outside ("日本",)
        with patch.object(app, "manual_node") as manual:
            inv.switch(("射手座", hk))
            manual.assert_not_called()
        self.assertIn("不在", inv._notice)
        # In 稳住 IP mode when current node is outside selected region, abnormal hint is NOT overwritten.
        app.select_mode("稳住 IP")
        app.s = replace(app.s, regions=("英国",),
                        group_regions={**app.s.group_regions, app.s.group: ["英国"]},
                        group_policies={**app.s.group_policies, app.s.group: {
                            **m.group_policy(app.s, app.s.group), "mode": "稳住 IP", "regions": ["英国"]}})
        app._refresh_mode_desc()
        self.assertNotIn("优先同地区备用", app.mode_desc_var.get())
        self.assertIn("不在候选内", app.mode_desc_var.get())


if __name__ == "__main__":
    unittest.main()

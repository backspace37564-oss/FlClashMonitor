"""Offline regression cases for interaction, configuration, and proxy evidence."""

from dataclasses import replace
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import datetime
import gc
import json
import os
import queue
import shutil
import subprocess
import socket
import threading
import time
import tkinter as tk
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import weakref
from unittest.mock import Mock, patch

import diagnostics
import egress_probe
import config_store
import flclash_setup
import leakguard
import main
from main import App
import monitor
import quality
import update_guard
import ui_kit
from monitor import Controller, Settings, check_groups, group_policy, load_settings
from quality import QualityStore, quality_score
from subscription_summary import Profile, Subscriptions
from tun_policy import strict_route_state


def selector(*nodes):
    return {"type": "Selector", "now": nodes[0], "all": list(nodes)}


def immediate_thread(target, **kwargs):
    return SimpleNamespace(start=target)


def example_data():
    data = {"DIRECT": {"type": "Direct"}}
    for index, slot in enumerate(("google", "codex", "claude", "muse", "other")):
        node = f"日本 {index}"
        data[node] = {"type": "Vless"}
        data[monitor.DEFAULT_ROUTE_BINDINGS[slot]] = selector(node)
    return data


def standard_rules(settings):
    routes = []
    for slot in ("domestic", "codex", "claude", "muse"):
        routes.extend({"type": "DomainSuffix", "payload": host, "proxy": settings.route_bindings[slot]}
                      for host in getattr(settings, slot + "_domains"))
    return routes + [{"type": "GeoSite", "payload": "google", "proxy": settings.route_bindings["google"]},
                     {"type": "Match", "proxy": settings.route_bindings["other"]}]


class MonitorFlowTest(unittest.TestCase):
    def test_we_never_treat_controller_auth_or_throttling_as_a_dead_node(self):
        data = example_data()
        data["Claude 出站"] = selector("日本 2", "日本 3")
        settings = Settings(group_policies={"Claude 出站": {"regions": ["日本"], "auto_switch_enabled": True}})
        for code in (401, 403, 429, 404, 500):
            with self.subTest(code=code), patch.object(Controller, "request") as request, \
                    patch.object(Controller, "switch") as switch:
                request.return_value = Mock(status_code=code, headers={"Retry-After": "180"})
                result = check_groups(settings, ("Claude 出站",), data, lambda: True,
                                      lambda _: None)["Claude 出站"]
                self.assertTrue(result.error)
                self.assertEqual(request.call_count, 1)
                if code == 429:
                    self.assertEqual(result.retry_after, 180)
                switch.assert_not_called()

    def test_switch_guard_rechecks_rules_and_core_mode_at_write_time(self):
        settings = Settings(group="Claude 出站")
        api = Mock(s=settings)
        api.configs.return_value = {"mode": "rule"}
        rules = standard_rules(settings)
        api.rules.return_value = rules
        main.verify_switch_route(api)
        rules.insert(0, {"type": "DomainSuffix", "payload": "anthropic.com", "proxy": "DIRECT"})
        with self.assertRaises(monitor.ProbeUnavailable):
            main.verify_switch_route(api)
        api.configs.return_value = {"mode": "global"}
        rules.pop(0)
        with self.assertRaises(monitor.ProbeUnavailable):
            main.verify_switch_route(api)
        api.switch.assert_not_called()

    def test_cancel_during_guard_prevents_write(self):
        data = example_data()
        data["Claude 出站"] = selector("日本 2", "日本 3")
        settings = Settings(group="Claude 出站", regions=("日本",))
        api = Mock(s=settings)
        api.proxies.return_value = data
        api.delay.side_effect = [None, None, 50]
        cancelled = threading.Event()
        monitor.check(api, data, lambda: not cancelled.is_set(), lambda _: None,
                      before_switch=lambda _: cancelled.set())
        api.switch.assert_not_called()

    def test_outside_return_rechecks_fresh_policy_and_membership_under_lock(self):
        group = "Codex 出站"
        live = example_data()
        live["香港 F"] = {"type": "Vless"}
        live[group] = selector("香港 F", "日本 1")
        policy = {"regions": ["日本"], "auto_switch_enabled": True, "mode": "速度优先"}
        for drift in ("cleared", "pinned", "paused", "manual", "member", "replaced", "stopped"):
            with self.subTest(drift=drift):
                config = Settings(group=group, group_policies={group: dict(policy)})
                api = Mock(s=monitor.settings_for_group(config, group))
                api.delay.side_effect = lambda node: 1 if node == "香港 F" else 200
                lock = threading.Lock()
                valid = threading.Event()
                valid.set()

                def reread(change=drift, core=api, mutex=lock, token=valid):
                    self.assertTrue(mutex.locked())
                    actual = deepcopy(live)
                    if change == "cleared":
                        core.s.group_policies[group]["regions"] = []
                    elif change == "pinned":
                        core.s.group_policies[group]["pinned_node"] = "香港 F"
                    elif change == "paused":
                        core.s = replace(core.s, paused=True)
                    elif change == "manual":
                        actual[group]["now"] = "日本 1"
                    elif change == "member":
                        actual[group]["all"] = ["香港 F"]
                    elif change == "replaced":
                        actual["日本 1"]["provider-name"] = "replacement"
                    else:
                        token.clear()
                    return actual

                api.proxies.side_effect = reread
                if drift == "replaced":
                    with self.assertRaises(monitor.ProbeUnavailable):
                        monitor.check(api, live, valid.is_set, lambda _: None, write_lock=lock)
                else:
                    result = monitor.check(api, live, valid.is_set, lambda _: None, write_lock=lock)
                    self.assertIsNone(result.switch)
                api.switch.assert_not_called()

    def test_outside_return_readback_confirms_identity_inside_lock_and_no_second_write(self):
        group = "Codex 出站"
        data = example_data()
        data["香港 F"] = {"type": "Vless"}
        data[group] = selector("香港 F", "日本 1")
        settings = Settings(group=group, regions=("日本",), group_modes={group: "速度优先"})
        api = Mock(s=settings)
        api.delay.side_effect = lambda node: 1 if node == "香港 F" else 200
        lock, live = threading.Lock(), deepcopy(data)

        def snapshot():
            self.assertTrue(lock.locked())
            return deepcopy(live)

        def write(node):
            self.assertTrue(lock.locked())
            live[group]["now"] = node

        api.proxies.side_effect = snapshot
        api.switch.side_effect = write
        result = monitor.check(api, data, lambda: True, lambda _: None, write_lock=lock)
        self.assertEqual(result.current, "日本 1")
        api.switch.assert_called_once_with("日本 1")
        self.assertFalse(lock.locked())
        live["日本 1"]["provider-name"] = "changed"
        api.proxies.side_effect = lambda: deepcopy(live)
        _, confirmed = monitor.confirm_manual_selection(api, group, "日本 1", data, Mock())
        self.assertFalse(confirmed)
        api.switch.assert_called_once()

    def test_unknown_or_direct_reliability_route_makes_zero_requests(self):
        data = example_data()
        for node in ("DIRECT", "absent", "Codex 出站"):
            with self.subTest(node=node):
                data["Claude 出站"] = selector(node)
                api = Mock(s=Settings(group="Claude 出站"))
                with self.assertRaises(monitor.ProbeUnavailable):
                    monitor.check(api, data, lambda: True, lambda _: None)
                api.delay.assert_not_called()

    def test_same_name_subscription_change_never_becomes_an_auto_switch(self):
        data = example_data()
        data["Codex 出站"] = selector("日本 1", "日本 2")
        api = Mock(s=Settings(group="Codex 出站", regions=("日本",)))
        api.proxies.return_value = {**data, "日本 2": {"type": "Vless", "server": "replacement.invalid"}}
        api.delay.side_effect = [None, None, 12]
        with self.assertRaises(monitor.ProbeUnavailable):
            monitor.check(api, data, lambda: True, lambda _: None)
        api.switch.assert_not_called()

    def test_old_finish_does_not_release_new_manual_switch_or_log_obsolete_error(self):
        app = App.__new__(App)
        app.busy, app.generation, app.active_worker_generation = True, 12, 12
        app.record = Mock()
        app.accept(("done", 11))
        app.accept(("audit", 11, "stale", "error", None))
        self.assertTrue(app.busy)
        app.record.assert_not_called()

    def test_auto_decision_never_reuses_a_previous_rounds_fast_candidate(self):
        for mode in ("速度优先", "阈值切换"):
            with self.subTest(mode=mode):
                group, a, b = "分流", "日本 1", "日本 2"
                s = Settings(group=group, group_policies={group: {
                    "regions": ["日本"], "mode": mode, "auto_switch_enabled": True,
                    "threshold": 500, "speed_delta": 50}})
                data = {group: selector(a, b), a: {"type": "SS"}, b: {"type": "SS"}}
                coordinator = monitor.ProbeCoordinator(ttl=15)
                api = Mock(s=monitor.settings_for_group(s, group))
                api.proxies.return_value = data
                api.delay.side_effect = {a: 100, b: 10}.__getitem__
                with patch("monitor.Controller", return_value=api):
                    start = check_groups(s, [group], data, lambda: True, lambda _: None,
                                         coordinator=coordinator, allow_switch=False)[group]
                    self.assertEqual(start.values, {a: 100, b: 10})
                    self.assertFalse(api.s.paused)
                    api.delay.reset_mock()
                    current = 250 if mode == "速度优先" else 700
                    api.delay.side_effect = {a: current, b: 950}.__getitem__
                    result = check_groups(s, [group], data, lambda: True, lambda _: None,
                                          coordinator=coordinator, probe_all=False)[group]
                self.assertFalse(result.error)
                self.assertEqual(result.values, {a: current, b: 950})
                self.assertIsNone(result.switch)
                api.switch.assert_not_called()
                self.assertEqual(api.delay.call_count, 2 if mode == "速度优先" else 3)

    def test_simultaneous_groups_share_bounded_probe_and_write_capacity(self):
        groups = tuple(f"G{i}" for i in range(5))
        data = {g: selector("日本 1", "日本 2") for g in groups}
        data.update({"日本 1": {"type": "SS"}, "日本 2": {"type": "SS"}})
        grants = []
        def remember(*args, **kwargs):
            grants.append((kwargs["probe_workers"], kwargs["write_lock"]))
            return monitor.CheckResult("日本 1", {}, None)
        with patch("monitor.check", side_effect=remember):
            results = check_groups(Settings(), (*groups, *groups), data, lambda: True, lambda _: None,
                                   max_workers=50)
        self.assertEqual(tuple(results), groups)
        self.assertEqual(len(grants), len(groups))
        self.assertIsNotNone(grants[0][1])
        self.assertTrue(all(n == 4 and lock is grants[0][1] for n, lock in grants))

    def test_partial_results_drop_old_siblings_after_exit_change_error_or_removal(self):
        g, a, b, c = "G", "日本 1", "日本 2", "日本 3"
        old = monitor.GroupCheckResult(g, a, {a: 42, b: 61, c: 90}, None, "")
        part = monitor.GroupCheckResult(g, a, {a: None}, None, "")
        def merge(item, previous=old, new=part, partial=True):
            return monitor.reconcile_group_measurements(
                {g: item}, {g: previous}, {g: new}, current_only=partial)[g].values
        self.assertEqual(merge(selector(a, b)), {a: None, b: 61})
        self.assertEqual(merge(selector(a, b), partial=False), {a: None})
        self.assertEqual(merge(selector(a, b), new=part._replace(error="失败")), {a: None})
        self.assertEqual(merge(selector(a, b), previous=old._replace(current=b)), {a: None})
        self.assertEqual(merge(selector(b, a)), {a: None})
        self.assertEqual(part.values, {a: None})
        self.assertEqual(old.values, {a: 42, b: 61, c: 90})

    def test_measured_nodes_are_shared_across_groups_for_display_only(self):
        g1, g2 = "组一", "组二"
        data = {g1: selector("A", "B"), g2: selector("A", "B"),
                "A": {"type": "Vless", "server": "a.example"},
                "B": {"type": "Vless", "server": "b.example"}}
        settings = Settings(group=g1, route_bindings={
            **monitor.DEFAULT_ROUTE_BINDINGS, "google": g1, "other": g2})
        update = monitor.GroupCheckResult(g1, "A", {"A": 42, "B": None}, None, "")
        result = monitor.reconcile_group_measurements(data, {}, {g1: update}, settings=settings)
        self.assertEqual(result[g2].current, "A")
        self.assertEqual(result[g1].values, {"A": 42, "B": None})
        # A different service timing out cannot hide an untested node here.
        self.assertEqual(result[g2].values, {"A": 42})
        self.assertIsNone(result[g2].switch)

        own = monitor.GroupCheckResult(g2, "A", {"A": 99}, None, "")
        result = monitor.reconcile_group_measurements(
            data, {g1: update, g2: own}, {}, settings=settings)
        self.assertEqual(result[g2].values, {"A": 99})
        self.assertIsNone(result[g1].values['B'])

    def test_one_refresh_preserves_peer_samples_through_scheduled_updates(self):
        data = {"Google": selector("A", "B"), "Codex": selector("B", "A"),
                "A": {"type": "Vless", "id": "one"}, "B": {"type": "Vless", "id": "two"}}
        a = monitor.GroupCheckResult("Google", "A", {"A": 32}, None, "")
        b = monitor.GroupCheckResult("Codex", "B", {"B": 76}, None, "")
        merge = monitor.reconcile_group_measurements
        with patch("monitor.time.monotonic", return_value=20):
            first = merge(data, {}, {"Google": a, "Codex": b})
        self.assertEqual(first["Codex"].values, {"B": 76, "A": 32})
        self.assertEqual(first["Google"].values, {"B": 76, "A": 32})
        self.assertEqual(set(first["Codex"].values.own), {"B"})
        with patch("monitor.time.monotonic", return_value=200):
            fresh = merge(data, first, {"Codex": b._replace(values={"B": 63})})
            idle = merge(data, fresh, {})
            self.assertEqual(fresh["Codex"].values, {"A": 32, "B": 63})
            self.assertEqual(fresh["Codex"].values, idle["Codex"].values)
            self.assertEqual(fresh["Codex"].values.expires, 620)
            failed = merge(data, fresh, {"Codex": b._replace(values={"A": None, "B": 48})})
            self.assertIsNone(failed["Codex"].values["A"])
            self.assertEqual(failed["Google"].values, {"A": 32, "B": 48})
            self.assertEqual(b.values, {"B": 76})
        with patch("monitor.time.monotonic", return_value=620):
            expired = merge(data, fresh, {})
            self.assertEqual(expired["Codex"].values, {"B": 63})
            self.assertEqual(expired["Google"].values, {"A": 32, "B": 63})

    def test_reference_lifetime_is_not_extended_by_idle_refresh_or_partial_retest(self):
        data = {"G1": selector("A","B"), "G2": selector("A","B"),
                "A":{"type":"Vless","id":"first"}, "B":{"type":"Vless","id":"second"}}
        s = Settings(group="G1",route_bindings={**monitor.DEFAULT_ROUTE_BINDINGS,"google":"G1","other":"G2"})
        first = monitor.GroupCheckResult('G1','A',{'A':12,'B':57},None,'')
        merge = monitor.reconcile_group_measurements
        with patch('monitor.time.monotonic',return_value=200):
            data0 = merge(data,{}, {'G1':first},settings=s)
        self.assertEqual(data0['G2'].values.expires,800)
        with patch('monitor.time.monotonic',return_value=700):
            data1 = merge(data,data0, {},settings=s)
            part = first._replace(values={'A':19})
            data2 = merge(data,data1, {'G1':part},settings=s,current_only=True)
        self.assertEqual(data2['G2'].values.expires,800)
        self.assertEqual(data2['G2'].values,{'A':19,'B':57})
        with patch('monitor.time.monotonic',return_value=800):
            data3 = merge(data,data2,{},settings=s)
        self.assertEqual(data3['G2'].values,{'A':19})
        self.assertEqual(data3['G1'].values,{'A':19,'B':57})
        with patch('monitor.time.monotonic',return_value=1301):
            data4 = merge(data,data3,{},settings=s)
        self.assertFalse(data4['G2'].values)
        self.assertFalse(data4['G2'].values.own)

    def test_probe_cache_identity_follows_changed_provider_not_only_node_label(self):
        data = example_data()
        s = Settings(group="Codex 出站")
        coordinator = monitor.ProbeCoordinator(ttl=15)
        with patch.object(Controller, "delay", side_effect=[32, 260, 92]) as probe:
            for index, value in enumerate((32, 32, 260, 92)):
                if index == 2:
                    data["日本 1"]["server"] = "replacement.invalid"
                if index == 3:
                    data["日本 1"]["provider-name"] = "another"
                result = check_groups(s, (s.group,), deepcopy(data), lambda: True, lambda _: None,
                                      coordinator=coordinator, probe_all=False)[s.group]
                self.assertEqual(result.values.get("日本 1"), value)
            self.assertEqual(probe.call_count, 3)

    def test_same_inflight_timeout_is_shared_but_new_call_retries(self):
        api = Mock(s=Settings())
        coordinator = monitor.ProbeCoordinator()
        started, proceed, joined = threading.Event(), threading.Event(), threading.Event()

        def delay(_name):
            started.set()
            proceed.wait(2)
            return None

        api.delay.side_effect = delay
        with monitor.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(coordinator.delay, api, "x")
            self.assertTrue(started.wait(2))
            with coordinator.lock:
                event = next(iter(coordinator.inflight.values()))["event"]
                original_wait = event.wait
            with patch.object(event, "wait", side_effect=lambda: (joined.set(), original_wait(2))[-1]):
                second = pool.submit(coordinator.delay, api, "x")
                self.assertTrue(joined.wait(2))
                proceed.set()
                self.assertIsNone(first.result(timeout=2))
                self.assertIsNone(second.result(timeout=2))
        api.delay.assert_called_once_with("x")
        api.delay.side_effect = None
        api.delay.return_value = 75
        self.assertEqual(coordinator.delay(api, "x"), 75)

    def test_controller_rejects_bad_snapshot_names_and_envelopes_cleanly(self):
        api = Controller(Settings())
        for raw in (None, {}, [], {"proxies": {"": {"type": "Direct"}}},
                    {"proxies": {"A": {"type": "Vless", "provider-name": []}}},
                    {"proxies": {"bad\x00name": {"type": "Vless"}}},
                    {"proxies": {"bad\nname": {"type": "Vless"}}},
                    {"proxies": {"bad\udf04": {"type": "Vless"}}},
                    {"proxies": {"A": {"type": "Vless", "provider-name": "a\x1fb"}}},
                    {"proxies": {"G": {"type": "Selector", "all": ["A"], "now": "a\rB"}}},
                    {"proxies": {"G": {"type": "Selector", "all": [""]}}}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                api.request = Mock(return_value=Mock(json=Mock(return_value=raw)))
                api.proxies()
        for raw in (None, [], {}, {"rules": [None]}):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                api.request = Mock(return_value=Mock(json=Mock(return_value=raw)))
                api.rules()

    def test_rate_limited_domestic_batch_stops_queued_requests(self):
        api = Mock()
        api.delay.side_effect = monitor.ProbeUnavailable("测试限流", 310)
        with self.assertRaises(monitor.ProbeUnavailable) as caught:
            monitor.probe_domains(api, tuple(f"{i}.example" for i in range(40)))
        self.assertEqual(caught.exception.retry_after, 310)
        self.assertLessEqual(api.delay.call_count, 4)

    def test_cancel_unstarted_domestic_requests_and_do_not_write_partial_result(self):
        cancel = threading.Event()
        api = Mock()

        def delay(*args, **kwargs):
            cancel.set()
            return 58

        api.delay.side_effect = delay
        result = monitor.probe_domains(api, tuple(f"{i}.example" for i in range(40)),
                                       valid=lambda: not cancel.is_set())
        self.assertEqual(result, {})
        self.assertLessEqual(api.delay.call_count, 4)

    def test_replaced_group_rejects_measurements_even_with_a_previous_switch_error(self):
        before = example_data()
        after = deepcopy(before)
        after["日本 1"]["port"] = 10001
        g = "Codex 出站"
        result = monitor.GroupCheckResult(g, "日本 1", {"日本 1": 9}, None, "读回失败", 7)
        updated = monitor.checked_group_results(before, after, {g: result})[g]
        self.assertFalse(updated.values)
        self.assertEqual(updated.retry_after, 7)
        self.assertIn("读回失败", updated.error)

    def test_same_node_is_measured_twice_for_short_intervals(self):
        data = example_data()
        s = Settings(group="Codex 出站", interval=2)
        coordinator = monitor.ProbeCoordinator(ttl=15)
        with patch.object(Controller, "delay", side_effect=[30, 80]) as probe:
            for expected in (30, 80):
                result = check_groups(s, (s.group,), data, lambda: True, lambda _: None,
                                      coordinator=coordinator, probe_all=False)[s.group]
                self.assertEqual(result.values["日本 1"], expected)
            self.assertEqual(probe.call_count, 2)

    def test_high_latency_must_be_remeasured_even_with_a_shared_cache(self):
        settings = Settings(group="G", regions=("日本",))
        data = {"G": selector("日本 A", "日本 B"), "日本 A": {"type": "SS"}, "日本 B": {"type": "SS"}}
        api = Mock(s=settings)
        first = iter([2000, 100])
        api.delay.side_effect = lambda node: next(first) if node == "日本 A" else 500
        api.proxies.return_value = data
        with patch("monitor.Controller", return_value=api):
            result = check_groups(settings, ["G"], data, lambda: True, lambda _: None)["G"]
        self.assertEqual(result.values["日本 A"], 100)
        api.switch.assert_not_called()

    def test_first_bind_respects_reliability_policy_and_live_region(self):
        app = App.__new__(App)
        app.s = Settings()
        app.data = example_data()
        app.data["Claude 出站"] = selector("日本 2", "HK-01")
        app.data["HK-01"] = {"type": "SS"}
        app.save = lambda **changes: setattr(app, "s", replace(app.s, **changes))
        app.ensure_route_policies(tuple(app.data))
        claude, muse = (group_policy(app.s, group) for group in ("Claude 出站", "Muse 出站"))
        self.assertEqual((claude["mode"], claude["interval"], claude["regions"]), ("稳住 IP", 300, ["日本"]))
        self.assertFalse(muse["monitor_enabled"])
        self.assertFalse(claude["auto_switch_enabled"])

    def test_sparse_policy_never_inherits_another_routes_regions_or_identity(self):
        options = load_settings({"group": "Codex 出站", "regions": ["美国"],
                                 "group_policies": {"Claude 出站": {"group": "Codex 出站"}}})
        self.assertEqual(group_policy(options, "Codex 出站")["regions"], ["美国"])
        self.assertEqual(group_policy(options, "Claude 出站")["regions"], [])
        self.assertEqual(group_policy(options, "Claude 出站")["mode"], "稳住 IP")
        self.assertEqual(group_policy(options, "Muse 出站")["regions"], [])

    def test_empty_group_does_not_block_first_card_selection(self):
        app = App.__new__(App)
        app.s = Settings()
        app.group_timing_vars = {"interval": Mock()}
        app._loading_group_timing = False
        self.assertTrue(app.save_group_timing(quiet=True))

    def test_mode_description_uses_selected_group_delta(self):
        app = App.__new__(App)
        app.s = Settings(group="G", group_modes={"G": "速度优先"},
                         group_policies={"G": {"mode": "速度优先", "speed_delta": 411}})
        app.mode_desc_var = Mock()
        app._refresh_mode_desc()
        self.assertIn("411", app.mode_desc_var.set.call_args.args[0])


class StrictRouteTest(unittest.TestCase):
    def test_unknown_cores_invalid_flags_and_inactive_adapters_never_look_enabled(self):
        raw = {"enable": True, "auto-route": True, "auto-detect-interface": True, "stack": "mixed",
               "device": "demo", "dns-mode": "", "dns-hijack": ["any:53"]}
        version = {"version": "v1.19.33", "meta": True}
        for overrides in ({"auto-route": False}, {"enable": False}, {"device": ""},
                          {"strict-route": None}, {"strict-route": "false"}, {"strict-route": 0},
                          {"dns-mode": "native"}, {"dns-mode": "disabled"}, {"dns-mode": "unknown"}):
            with self.subTest(overrides=overrides):
                status = strict_route_state({"tun": {**raw, **overrides}}, version)
                self.assertFalse(status.adjustable)
                self.assertIsNot(status.value, True)
        for meta in (None, {}, {"version": "v1.19.33", "meta": 1}, {"version": "different", "meta": True}):
            state = strict_route_state({"tun": raw}, meta)
            self.assertIsNone(state.value)
            self.assertFalse(state.inferred or state.adjustable)
        remote = Controller(Settings(api="https://example.invalid"))
        with patch.object(remote, "request", side_effect=AssertionError("unwanted network")):
            self.assertFalse(monitor.read_strict_route(remote, {"tun": raw}).adjustable)
        api = Controller(Settings())
        with patch.object(api, "request", side_effect=TimeoutError()):
            self.assertIsNone(monitor.read_strict_route(api, {"tun": raw}).value)
        off = strict_route_state({"tun": {**raw, "strict-route": False}}, version)
        self.assertEqual((off.value, off.adjustable, off.inferred), (False, True, False))

    def test_invalid_runtime_metadata_prevents_inference_and_writes(self):
        tun = {"enable": True, "auto-route": True, "auto-detect-interface": True, "device": "demo",
               "dns-mode": "hijack", "dns-hijack": ["any:53"], "stack": "system"}
        version = {"version": "v1.19.33", "meta": True}
        for item in (float("nan"), set(), float("inf")):
            with self.subTest(item=item):
                state = strict_route_state({"tun": {**tun, "mtu": item}}, version)
                self.assertIsNone(state.value)
                self.assertFalse(state.adjustable or state.inferred)
        known = strict_route_state({"tun": {**tun, "strict-route": True}}, {"meta": True, "version": "other"})
        self.assertIs(known.value, True)
        self.assertFalse(known.adjustable or known.inferred)


class EvidenceTest(unittest.TestCase):
    def test_self_check_preserves_first_observation_without_reusing_first_node(self):
        settings = load_settings({"group": "Codex 出站", "domestic_rules_verified": True,
                                  "domestic_probe_domains": [], "group_policies": {
                                      "Codex 出站": {"mode": "速度优先", "regions": ["日本"]}}})
        data = example_data()
        data["香港 ORIGINAL"] = {"type": "Vless"}
        data[settings.group] = selector("香港 ORIGINAL", "日本 1")
        observations = diagnostics.first_pool_readings(settings, data, "覆写后")
        self.assertNotIn("ORIGINAL", str(observations))
        api = Mock()
        api.proxies.return_value = data
        api.configs.return_value = {"mode": "rule", "tun": {"enable": False}}
        api.rules.return_value = standard_rules(settings)
        api.delay.return_value = 34
        api.service_probe.return_value = monitor.ServiceProbe(200, 30, {}, {})

        def report():
            result = diagnostics.run_diagnostics(
                settings, initial_pools=observations, controller=lambda _: api, port_open=lambda _: True,
                windows_proxy=lambda: {"enabled": True}, log_path=Path("missing-test.log"))
            self.assertIsNone(diagnostics.diagnostic_repair_plan(result))
            return diagnostics.diagnostic_export_payload(result, settings)

        initial = report()
        current = next(x for x in initial["findings"] if x["code"] == "pool.outside")
        self.assertEqual(current["action"], "codex")
        self.assertIn("双击", current["detail"])
        self.assertIn("速度优先", current["detail"])
        data[settings.group]["now"] = "日本 1"
        after = report()
        self.assertNotIn("ORIGINAL", json.dumps(after, ensure_ascii=False))
        detail = next(x["detail"] for x in after["findings"] if x["code"] == "pool.inside")
        self.assertIn("覆写后首次读取时节点不在候选范围内", detail)
        self.assertIn("候选 1 个 · 节点在候选范围内", detail)
        api.switch.assert_not_called()
        api.set_mode.assert_not_called()

    def test_current_pool_is_primary_and_history_only_in_details_and_redacted_export(self):
        group = "Muse 出站"
        s = Settings(group=group, domestic_domains=(), domestic_rules_verified=True)
        data = example_data()
        data["英国 PRIVATE"] = {"type": "Vless"}
        data[group] = selector("英国 PRIVATE", "日本 3")
        s.group_policies[group] = {"regions": ["英国"], "auto_switch_enabled": False, "mode": "稳住 IP"}
        initial = diagnostics.first_pool_readings(s, data, "覆写后")
        s.group_policies[group]["regions"] = ["日本"]
        api = Mock()
        api.proxies.return_value = data
        api.configs.return_value = {"mode": "rule", "tun": {"enable": True, "auto-route": True}}
        api.rules.return_value = standard_rules(s)
        api.delay.return_value = 55
        api.service_probe.return_value = monitor.ServiceProbe(503, 0, {}, {}, "controller")
        def check():
            return diagnostics.run_diagnostics(s, initial_pools=initial, controller=lambda _: api,
                        startup_status={("muse", group): "等待核实当前订阅和选点记录"},
                        windows_proxy=lambda: {}, port_open=lambda _: True, log_path=Path("missing.log"))
        report = check()
        current = next(f for f in report.findings if f.code == "pool.outside")
        self.assertIn("节点不在候选范围内", current.detail)
        self.assertIn("英国", current.detail)
        self.assertIn("日本", current.detail)
        self.assertIn("双击", current.detail)
        self.assertNotIn("候选范围内（", current.detail)
        self.assertIn("节点在候选范围内", current.history)
        self.assertIn("等待核实当前订阅和选点记录", current.detail)
        self.assertNotIn("等待核实", current.history)
        self.assertEqual(report.action, "muse")
        summary = diagnostics.diagnostic_share_summary(report, s)
        self.assertNotIn("PRIVATE", summary)
        self.assertNotIn("首次读取", summary)
        payload = diagnostics.diagnostic_export_payload(report, s)
        self.assertIn("历史对照", next(f["detail"] for f in payload["findings"] if f["code"] == "pool.outside"))
        self.assertNotIn("PRIVATE", json.dumps(payload, ensure_ascii=False))
        muse = next(f for f in report.findings if f.title == "Muse Model API")
        self.assertIn("控制器测速", muse.detail)
        self.assertIn("HTTP 503", muse.detail)
        self.assertIn("复测本组", muse.detail)
        self.assertFalse(muse.retry_after)
        data[group]["now"] = "日本 3"
        self.assertFalse(any(f.history for f in check().findings))
        api.switch.assert_not_called()

    def test_shared_exit_reports_all_related_groups_once_and_unknown_strict_route_is_passive(self):
        s = Settings()
        data = example_data()
        for slot in ("codex", "claude", "muse", "other"):
            data[s.route_bindings[slot]] = selector("日本 0")
        items = leakguard.audit_reliability(s, data, other_target=s.route_bindings["other"])
        self.assertEqual([item.action for item in items], ["claude", "muse"])
        for item in items:
            self.assertIn("Google、Codex", item.detail)
            self.assertIn("其他流量", item.detail)
            self.assertIn("实际出口 IP 未核对", item.detail)
        self.assertIn("Claude", items[1].detail)
        unknown = next(item for item in leakguard.audit_capture({"tun": {"enable": True, "auto-route": True}})
                       if item.code == "leak.tun_strict_route")
        self.assertEqual((unknown.level, unknown.action), ("warning", ""))
        self.assertIn("未返回", unknown.detail)
        self.assertNotIn("已关闭", unknown.detail)

    def test_controller_unavailable_recommends_retry_not_rebinding_or_repair(self):
        api = Mock()
        api.proxies.side_effect = ValueError("控制器返回 HTTP 503: do-not-print")
        report = diagnostics.run_diagnostics(Settings(), controller=lambda _: api)
        self.assertEqual(report.action, "recheck")
        self.assertEqual(report.findings[0].code, "controller.unavailable")
        self.assertNotIn("do-not-print", report.summary())
        self.assertIsNone(diagnostics.diagnostic_repair_plan(report))

    def test_controller_status_is_never_reported_as_a_model_response(self):
        s = Settings(domestic_domains=(), domestic_rules_verified=True)
        api = Controller(s)
        api.proxies = Mock(return_value=example_data())
        api.configs = Mock(return_value={"mode": "rule"})
        api.rules = Mock(return_value=standard_rules(s))
        api.delay = Mock(return_value=50)
        for status, code in ((429, "controller.rate_limit"), (401, "controller.permission"),
                             (503, "probe.unverified"), (200, "probe.delay")):
            api.request = Mock(return_value=Mock(status_code=status, headers={"Retry-After": "88"},
                                              json=lambda: {"delay": 112}))
            report = diagnostics.run_diagnostics(s, controller=lambda _: api, windows_proxy=lambda: {},
                                                 port_open=lambda _: True, log_path=Path("no-such-log"))
            finding = next(f for f in report.findings if f.title == "Claude 订阅入口")
            api_finding = next(f for f in report.findings if f.title == "Anthropic API")
            self.assertEqual(finding.code, code)
            blocked = status in (401, 429)
            self.assertEqual(api_finding.code, "service.skipped" if blocked else code)
            self.assertEqual(api.request.call_count, 2 if blocked else 3)  # including Muse
            if blocked:
                self.assertIn("已跳过", api_finding.detail)
                self.assertFalse(api_finding.retry_after)
                self.assertFalse(any("api.anthropic.com" in str(c) for c in api.request.call_args_list))
            if status == 200:
                self.assertNotIn("HTTP 200", finding.detail)
                self.assertIn("112 ms", finding.detail)
            if status == 429:
                self.assertEqual(finding.retry_after, 88)

    def test_single_probe_exception_does_not_lose_other_findings(self):
        s = Settings(domestic_domains=(), domestic_rules_verified=True)
        api = Mock()
        api.proxies.return_value = example_data()
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(s)
        api.service_probe.side_effect = OSError("do-not-export")
        api.delay.return_value = 10
        report = diagnostics.run_diagnostics(s, controller=lambda _: api, windows_proxy=lambda: {},
                                             port_open=lambda _: True, log_path=Path("no-such-log"))
        self.assertIn("probe.unavailable", {i.code for i in report.findings})
        self.assertIn("Google 通用连通", report.summary())
        self.assertNotIn("do-not-export", report.summary())

    def test_runtime_direct_and_global_direct_take_precedence(self):
        self.assertEqual(leakguard.audit_mode({"mode": "direct"}, {})[0].level, "error")
        self.assertEqual(leakguard.audit_mode({"mode": "global"}, {"GLOBAL": selector("DIRECT")})[0].level,
                         "error")

    def test_path_fingerprint_changes_on_route_selection_but_not_metrics(self):
        data = example_data()
        def key():
            return leakguard.fingerprint_config({"mode": "rule"}, [], Settings().route_bindings, data)

        first = key()
        data["日本 2"]["history"] = [{"delay": 123}]
        self.assertEqual(first, key())
        data["Claude 出站"]["now"] = "DIRECT"
        self.assertNotEqual(first, key())

    def test_port_owner_lookup_only_returns_explicit_local_listener(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            self.assertEqual(egress_probe._loopback_owners({port})[port], main.os.getpid())

    def test_listener_yaml_section_only_and_duplicate_rejected(self):
        with TemporaryDirectory() as name:
            root = Path(name)
            path = root / "config.yaml"
            path.write_text("unrelated: [\nlisteners:\n- name: claude\n  port: 17892\n  type: http\n"
                            "  proxy: A\n  listen: 127.0.0.1\ninvalid: [\n", encoding="utf-8")
            with patch("egress_probe.find_root", return_value=root):
                block = egress_probe._read_listeners()
            self.assertTrue(flclash_setup.listener_matches(block, "claude", 17892, "A"))
            self.assertFalse(flclash_setup.listener_matches(block * 2, "claude", 17892, "A"))
            block[0]["allow-lan"] = True
            self.assertFalse(flclash_setup.listener_matches(block, "claude", 17892, "A"))

    def test_probe_is_blocked_by_bad_owner_group_or_mode(self):
        s = Settings()
        api = Mock()
        data = example_data()
        api.configs.return_value = {"mode": "rule"}
        api.proxies.return_value = data
        api.rules.return_value = standard_rules(s)
        listeners = [{"name": "claude", "port": 17892, "type": "http", "listen": "127.0.0.1",
                      "proxy": "Claude 出站"}]
        with patch("egress_probe._loopback_owners", return_value={9090: 4, 17892: 3}) as owners, \
                patch("egress_probe._read_listeners", return_value=listeners):
            self.assertFalse(egress_probe.verified_routes(s, api)[0])
            owners.return_value[17892] = 4
            self.assertEqual(egress_probe.verified_routes(s, api)[0], {"claude": 17892})
            data["Claude 出站"]["now"] = "DIRECT"
            self.assertFalse(egress_probe.verified_routes(s, api)[0])
            data["Claude 出站"]["now"] = "日本 2"
            api.configs.return_value = {"mode": "global"}
            self.assertFalse(egress_probe.verified_routes(s, api)[0])

    def test_no_echo_on_invalid_input_and_wait_on_rate_limit(self):
        factory = Mock()
        self.assertIsNone(egress_probe.probe_egress(9090, session_factory=factory))
        factory.assert_not_called()
        with patch("egress_probe.probe_egress", return_value=(None, 150)) as send, \
                patch("egress_probe.verified_routes", return_value=(egress_probe.EGRESS_PORTS, "k")):
            results, wait, note = egress_probe.run_verified_check(Settings())
            self.assertEqual((wait, note), (150, ""))
            self.assertEqual(send.call_count, 1)
            self.assertNotIn("muse", results)

    def test_egress_invalidated_between_before_and_after(self):
        with patch("egress_probe.verified_routes", side_effect=[({"claude": 17892}, "a"),
                                                                ({"claude": 17892}, "b")]), \
                patch("egress_probe.probe_egress", return_value=("fingerprint", 0)):
            result, _, note = egress_probe.run_verified_check(Settings())
            self.assertEqual(result, {})
            self.assertIn("丢弃", note)

    def test_second_request_is_stopped_on_first_path_change(self):
        with patch("egress_probe.verified_routes", side_effect=[(egress_probe.EGRESS_PORTS, "a"),
                                                                (egress_probe.EGRESS_PORTS, "b")]), \
                patch("egress_probe.probe_egress", return_value=("fingerprint", 0)) as send:
            result, _, note = egress_probe.run_verified_check(Settings())
            self.assertEqual(result, {})
            self.assertEqual(send.call_count, 1)
            self.assertIn("丢弃", note)

    def test_unknown_group_is_not_a_known_exit(self):
        for kind in ("Selector", "LoadBalance", "URLTest", "Fallback"):
            with self.subTest(kind=kind):
                self.assertEqual(leakguard.resolve_terminal("X", {"X": {"type": kind, "all": []}})[1],
                                 "unknown")

    def test_other_auto_node_rotation_does_not_invalidate_unrelated_evidence(self):
        data = example_data()
        bindings = Settings().route_bindings
        group = bindings["other"]
        data[group] = {**selector("日本 1", "日本 4", "DIRECT"), "type": "URLTest"}
        def key(mode):
            return leakguard.fingerprint_config({"mode": mode}, [], bindings, data)

        first = key("Rule")
        data[group]["now"] = "日本 4"
        self.assertEqual(key("rule"), first)
        data[group]["now"] = "DIRECT"
        self.assertNotEqual(key("rule"), first)
        data[group]["now"] = "日本 4"
        data[group]["all"].remove("DIRECT")
        self.assertNotEqual(key("rule"), first)

    def test_repair_requires_a_current_report_and_confirmed_specific_rule(self):
        issue = diagnostics.Finding("规则", "warning", "待确认", "settings", "route.mismatch")
        self.assertIsNone(diagnostics.diagnostic_repair_plan(diagnostics.DiagnosticReport(datetime.now(), (issue,))))
        api = Mock()
        with self.assertRaises(ValueError):
            diagnostics.require_current_evidence(api, Settings(), "")
        api.set_mode.assert_not_called()
        settings = replace(Settings(), applied_domestic_domains=("old.test",))
        rules = [{"type": "DomainSuffix", "payload": "test", "proxy": "DIRECT"}, *standard_rules(settings)]
        findings = diagnostics.route_rule_findings(settings, rules)
        self.assertEqual(findings["domestic"].code, "route.broader_direct")
        report = diagnostics.DiagnosticReport(datetime.now(), tuple(findings.values()), "fixture")
        self.assertIsNone(diagnostics.diagnostic_repair_plan(report))

    def test_fingerprint_depends_on_order_and_enablement(self):
        rules = [{"type": "DomainSuffix", "payload": "a.test", "proxy": "A"},
                 {"type": "Match", "proxy": "B"}]
        key = leakguard.fingerprint_config({}, rules)
        self.assertNotEqual(key, leakguard.fingerprint_config({}, rules[::-1]))
        rules[0]["extra"] = {"disabled": True}
        self.assertNotEqual(key, leakguard.fingerprint_config({}, rules))

    def test_unreadable_higher_priority_rule_is_not_a_pass_or_repair(self):
        rules = [{"type": "RuleSet", "payload": "custom", "proxy": "DIRECT"},
                 {"type": "DomainSuffix", "payload": "claude.ai", "proxy": "Claude 出站"}]
        settings = Settings(claude_domains=("claude.ai",))
        item = diagnostics.route_rule_findings(settings, rules)["claude"]
        self.assertEqual(item.code, "route.uncertain")
        report = diagnostics.DiagnosticReport(datetime.now(), (item,))
        self.assertIsNone(diagnostics.diagnostic_repair_plan(report))

    def test_missing_domestic_history_is_not_evidence_of_a_stale_rule(self):
        settings = Settings()
        findings = diagnostics.route_rule_findings(settings, standard_rules(settings))
        self.assertEqual(findings["domestic"].code, "route.history_unknown")
        report = diagnostics.DiagnosticReport(datetime.now(), tuple(findings.values()))
        self.assertIsNone(diagnostics.diagnostic_repair_plan(report))
        updated = replace(settings, applied_domestic_domains=("old.test", "api.deepseek.com"))
        rules = [{"type": "DomainSuffix", "payload": "old.test", "proxy": "DIRECT"}, *standard_rules(updated)]
        self.assertEqual(diagnostics.route_rule_findings(updated, rules)["domestic"].code, "route.stale")
        self.assertNotEqual(diagnostics.route_rule_findings(updated, rules[1:])["domestic"].code, "route.stale")

    def test_suffix_and_api_exception_are_checked_separately(self):
        settings = Settings()
        rules = [{"type": "Domain", "payload": "api.anthropic.com", "proxy": "DIRECT"}, *standard_rules(settings)]
        self.assertEqual(diagnostics.route_rule_findings(settings, rules)["claude"].code, "route.mismatch")
        rules[0]["extra"] = {"disabled": True}
        self.assertEqual(diagnostics.route_rule_findings(settings, rules)["claude"].code, "route.ok")

    def test_retained_conflicts_never_trigger_direct_probes_or_automatic_repairs(self):
        raw = {"domestic_domains": ["api.anthropic.com", "googleapis.com"],
               "domestic_probe_domains": ["api.anthropic.com", "googleapis.com"]}
        settings = load_settings(raw)
        conflicts = monitor.route_domain_conflicts(settings)
        self.assertEqual(set(conflicts), {"domestic", "claude", "google"})
        self.assertFalse(monitor.domestic_probe_targets(settings))
        with self.assertRaisesRegex(ValueError, "同时匹配"):
            config_store.restore_candidate(Settings(), json.dumps(raw).encode())
        found = diagnostics.route_rule_findings(settings, standard_rules(settings))
        self.assertEqual(found["claude"].code, "route.conflict")
        self.assertIsNone(diagnostics.diagnostic_repair_plan(
            diagnostics.DiagnosticReport(datetime.now(), tuple(found.values()))))
        self.assertFalse(monitor.route_domain_conflicts(replace(Settings(), domestic_domains=("notanthropic.com",))))

    def test_auto_discovery_skips_remote_and_legacy_malformed_script_is_unverified(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.yaml"
            path.write_text("external-controller: example.org:1234", encoding="utf-8")
            with self.assertRaises(ValueError):
                monitor.discover_controller([("fixture", path)])
        script = main.override_script_text(Settings())
        for source in ("/* MONITOR_DOMESTIC_START */{bad}/* MONITOR_DOMESTIC_END */", script + script,
                       script.replace("MONITOR_CLAUDE_END", "broken-end")):
            self.assertEqual(flclash_setup.inject_legacy_managed_rules(script, source), (script, False))

    def test_first_result_and_partial_result_do_not_claim_stability(self):
        for results in ({"claude": "a"}, {"claude": "a", "muse": "b"}):
            self.assertNotIn("未变化", egress_probe.compare_egress(results, {})[1])
        self.assertIn("Muse", egress_probe.compare_egress({"claude": "a", "muse": None},
                                                          {"claude": "a"})[1])

    def test_reported_delay_comes_from_mihomo_not_controller_roundtrip(self):
        api = Controller(Settings())
        api.request = Mock(return_value=Mock(status_code=200, headers={}, json=lambda: {"delay": 379}))
        result = api.service_probe("node", "https://test.invalid/")
        self.assertEqual(result.delay, 379)


class StorageQualityTest(unittest.TestCase):
    def test_partial_restore_keeps_newer_controls_groups_cooldowns_and_local_extensions(self):
        expires = time.time() + 900
        current = load_settings({
            "group": "原组", "regions": ["日本"], "theme_mode": "light", "paused": True,
            "probe_panel_expanded": True, "probe_panel_schema": 7, "domestic_timeout_ms": 15000,
            "route_bindings": {"claude": "私人组"}, "route_cooldowns": {
                "claude": expires, "claude:kind": "rate_limit"},
            "group_policies": {"私人组": {"interval": 527, "future_local": 4}},
            "future": {"format": 2}, "secret": "fixture",
        })
        backup = {"group": "新组", "route_bindings": {"codex": "代理C"},
                  "future": {"format": 1}, "foreign": 4}
        candidate = config_store.restore_candidate(current, json.dumps(backup).encode())
        self.assertEqual(candidate.group, "新组")
        self.assertEqual(candidate.regions, ())
        self.assertEqual(candidate.route_bindings["codex"], "代理C")
        self.assertEqual(candidate.route_bindings["claude"], "私人组")
        self.assertTrue(candidate.paused)
        self.assertTrue(candidate.probe_panel_expanded)
        self.assertEqual(candidate.probe_panel_schema, 7)
        self.assertEqual(candidate.domestic_timeout_ms, 15000)
        self.assertEqual(candidate.theme_mode, "light")
        self.assertEqual(candidate.route_cooldowns, current.route_cooldowns)
        self.assertEqual(candidate.secret, current.secret)
        self.assertEqual(candidate.extra, {"future": {"format": 2}, "foreign": 4})
        self.assertEqual(group_policy(candidate, "私人组"), group_policy(current, "私人组"))
        self.assertEqual(current.group, "原组")

    def test_restore_merge_avoids_secret_transfer_or_cross_group_policy_transfer(self):
        current = load_settings({"secret": "fixture", "group": "A", "regions": ["日本"],
                                 "group_policies": {"A": {"interval": 100, "auto_switch_enabled": True,
                                                          "custom": ["keep"]}}})
        backup = {"api": "http://127.0.0.1:10000", "group": "B", "group_policies": {
            "A": {"monitor_enabled": True, "interval": 10}, "B": {"interval": 108}}}
        restored = config_store.restore_candidate(current, json.dumps(backup).encode())
        self.assertEqual(restored.secret, "")
        self.assertEqual(restored.regions, ())
        self.assertEqual(group_policy(restored, "A")["custom"], ["keep"])
        self.assertFalse(group_policy(restored, "A")["auto_switch_enabled"])
        self.assertEqual(group_policy(restored, "A")["interval"], 10)

    def test_partial_restore_preserves_cooldown_and_explicit_legacy_regions(self):
        expires = time.time() + 300
        current = load_settings({"group": "X", "regions": ["美国"],
                                 "route_cooldowns": {"claude": expires, "claude:kind": "rate_limit"}})
        source = {"group": "X", "regions": ["日本"], "route_cooldowns": {}}
        candidate = config_store.restore_candidate(current, json.dumps(source).encode())
        self.assertEqual(candidate.regions, ("日本",))
        self.assertEqual(candidate.route_cooldowns, current.route_cooldowns)

    def test_monitor_without_switch_permission_does_not_grant_it(self):
        for policy in ({"monitor_enabled": True}, {"future": 1}, {"interval": 30}):
            options = load_settings({"group_policies": {"自定义": policy}})
            self.assertFalse(group_policy(options, "自定义")["auto_switch_enabled"])
        self.assertFalse(monitor.normalize_group_policy({"monitor_enabled": True},
                                                        {"group": "X"})["auto_switch_enabled"])

    def test_malformed_nested_policies_block_overwrite_instead_of_resetting_neighbors(self):
        for invalid in ({"regions": "US"}, {"regions": [1]}, {"regions": [" "]},
                        {"interval": "later"}, {"interval": True}, {"interval": 0},
                        {"speed_delta": -1}, {"threshold": 0.5}, {"pinned_node": ["wrong"]},
                        {"probe_url": 35}):
            with self.subTest(fields=list(invalid)), self.assertRaises(ValueError):
                load_settings({"group_policies": {"A": {"threshold": 1850, **invalid}}})
        migrated = load_settings({"group_policies": {"A": {"interval": "102", "threshold": 1850}}})
        self.assertEqual(group_policy(migrated, "A")["interval"], 102)
        self.assertEqual(group_policy(migrated, "A")["threshold"], 1850)

    def test_duplicate_keys_or_invalid_settings_never_replace_existing_bytes(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            for data in (b'{"group":"A","group":"B"}', b'{"future":NaN}', b'{"extra":"oops"}',
                         b'{"future":1e900}', b'{"group":"\\ud800"}', b'{"api":"http://127.0.0.1:0"}'):
                with self.subTest(data=data):
                    path.write_bytes(data)
                    with self.assertRaises(ValueError):
                        config_store.write_config_json(path, Settings())
                    self.assertEqual(path.read_bytes(), data)

    def test_quality_time_window_drops_ancient_and_clock_jump_samples(self):
        now = 1_000_000
        old = {"time": now - 72 * 3600, "status": "success", "delay": 61}
        future = {**old, "time": now + 86400}
        fresh = {**old, "time": now, "delay": 2350}
        result = quality_score([old] * 12 + [future] * 6 + [fresh], 500, now=now)
        self.assertEqual(result["count"], 1)
        self.assertIsNone(result["score"])
        self.assertFalse(result["recommend"])
        self.assertFalse(result["stale"])
        self.assertTrue(quality_score([old] * 6, 500, now=now)["stale"])

    def test_stale_only_grade_is_never_recommended_or_rated(self):
        samples = [{"time": 1000, "status": "success", "delay": 60}] * 5
        expired = quality_score(samples, 1000, now=8201)
        self.assertEqual(expired["grade"], "—")
        self.assertEqual(expired["label"], "数据过期")
        self.assertIsNone(expired["score"])
        self.assertFalse(expired["recommend"])

    def test_quality_bom_is_not_corruption(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "quality_history.json"
            sample = {"time": time.time(), "status": "success", "delay": 50, "source": "full"}
            path.write_text(json.dumps({"k": [sample]}), encoding="utf-8-sig")
            history = QualityStore(path).load()
            self.assertIn("k", history.data)
            self.assertTrue(path.exists())
            self.assertFalse(list(path.parent.glob("*.corrupt-*")))

    def test_startup_migration_failure_opens_protected_recovery_instead_of_losing_settings(self):
        with TemporaryDirectory() as directory:
            dest = Path(directory) / "new" / "config.json"
            with patch("main.CONFIG", dest), patch("main.migrate_user_files", side_effect=PermissionError("busy")):
                _settings, failed, warning = main.read_startup_settings()
            self.assertTrue(failed)
            self.assertIn("迁移", warning)
            self.assertIn("恢复", warning)
            self.assertFalse(dest.exists())

    def test_startup_quality_migration_does_not_block_a_readable_configuration(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / "new" / "config.json"
            config_store.write_config_json(dest, Settings(group="G", paused=True))
            quality_path = root / "quality_history.json"
            quality_path.write_bytes(b"{}")
            with patch("main.ROOT", root), patch("main.DEFAULT_CONFIG", dest), \
                    patch("main.CONFIG_DIR", dest.parent), patch("main.CONFIG", dest), \
                    patch("main.shutil.copyfile", side_effect=OSError("locked")):
                options, failed, warning = main.read_startup_settings()
            self.assertFalse(failed)
            self.assertTrue(options.paused)
            self.assertEqual(options.group, "G")
            self.assertIn("质量", warning)
            self.assertEqual(quality_path.read_bytes(), b"{}")

    def test_startup_copy_preserves_newer_file_appearing_during_migration(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            old, dest = root / "old.json", root / "next" / "config.json"
            old.write_bytes(b'{"group":"old"}')
            copier = shutil.copyfile

            def racing_copy(src, temp):
                copier(src, temp)
                dest.write_bytes(b'{"group":"new"}')

            with patch("main.shutil.copyfile", side_effect=racing_copy):
                main.migrate_legacy_file(old, dest)
            self.assertEqual(dest.read_bytes(), b'{"group":"new"}')
            self.assertEqual(old.read_bytes(), b'{"group":"old"}')
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_selector_identity_roundtrip_and_invalid_group_fails_closed(self):
        for group in ("  ", "\x00", "\nA", "x\ry"):
            with self.subTest(group=group), self.assertRaises(ValueError):
                load_settings({"group": group})
            with self.subTest(policy=group), self.assertRaises(ValueError):
                load_settings({"group_policies": {group: {}}})
        cfg = load_settings({"group": " A ", "regions": ["日本"],
                             "group_modes": {" A ": "速度优先"}})
        self.assertEqual(set(cfg.group_policies), {" A "})
        self.assertEqual(group_policy(cfg, " A ")["mode"], "速度优先")
        self.assertEqual(cfg, config_store.restore_candidate(cfg, config_store._encode(cfg)))
        self.assertEqual(load_settings({"group": ""}).group, "")

    def test_repeated_members_are_stable_and_unique_across_group_and_pool(self):
        data = {"组": selector("日本B", "日本A", "日本B", "DIRECT", "其他", "日本A"),
                "日本A": {"type": "Vless"}, "日本B": {"type": "Vmess"},
                "DIRECT": {"type": "Direct"}, "其他": selector("日本A")}
        self.assertEqual(monitor.members(data, "组"), ["日本B", "日本A"])
        pool = monitor.candidate_pool(data, "组", {"mode": "稳住 IP", "regions": ["日本"]})
        self.assertEqual(pool.members, ("日本B", "日本A"))
        self.assertEqual(pool.nodes, pool.members)
        self.assertEqual(pool.state, "inside")

    def test_fast_card_state_agrees_with_full_pool_even_when_group_is_indirect(self):
        data = {"组": selector("日本A", "美国B", "DIRECT", "转接", "未加载"),
                "日本A": {"type": "Vless"}, "日本C": {"type": "Vmess"},
                "美国B": {"type": "Trojan"}, "DIRECT": {"type": "Direct"},
                "转接": selector("日本A")}
        for current in (*data["组"]["all"], "日本C", ""):
            data["组"]["now"] = current
            for mode in monitor.MODES:
                for regions in ((), ("日本",), ("新加坡",), ("美国", "日本")):
                    policy = {"mode": mode, "regions": regions}
                    pool = monitor.candidate_pool(data, "组", policy)
                    self.assertEqual(monitor.pool_state(data, "组", policy), pool.state,
                                     (current, mode, regions))
                    self.assertEqual(monitor.direct_member(data, "组", current), current in pool.members)

    def test_quality_display_cache_observes_age_new_samples_and_changed_identity(self):
        store = QualityStore("never-written.json")
        fingerprint = {"type": "Vless", "server": "example.invalid"}
        key = ("codex", "p", "日本A", "https://example.invalid/probe")
        def score(now, *, threshold=1000, sig="s", fp=fingerprint):
            return store.display_score(*key, threshold, sig, fp, now)
        ok = quality.ProbeResult("success", 270, "full", key[-1])
        with patch("quality.time.time", return_value=100):
            for _ in range(3):
                store.record(*key, ok, "s", fingerprint)
        with patch("quality.quality_score", wraps=quality.quality_score) as calculate:
            first = score(7299)
            self.assertEqual(score(7300), first)
            self.assertEqual(calculate.call_count, 1)
        self.assertTrue(score(7301)["stale"])
        self.assertIsNone(score(7300, sig="s2")["score"])
        self.assertIsNone(score(7300, fp={**fingerprint, "type": "vmess"})["score"])
        self.assertNotEqual(score(7300, threshold=100)["score"], first["score"])
        self.assertEqual(score(7300), first)
        with patch("quality.time.time", return_value=7300):
            store.record(*key, ok, "s", fingerprint)
        self.assertEqual(score(7301)["count"], 4)
        self.assertEqual(score(86500)["count"], 4)
        self.assertEqual(score(86501)["count"], 1)
        store.prune(set())
        self.assertEqual(score(86502)["count"], 0)

    def test_packaged_offline_check_must_not_wake_normal_app_or_touch_settings(self):
        with ExitStack() as stack:
            guarded = [stack.enter_context(patch(name, side_effect=AssertionError("unexpected I/O")))
                       for name in ("main.migrate_user_files", "main.read_startup_settings",
                                    "main.write_config_json", "main.run_single", "main.pystray.Icon",
                                    "main.Controller", "main.messagebox.showerror",
                                    "socket.create_connection", "socket.getaddrinfo")]
            self.assertEqual(main.entry_point(["--offline-check"]), 0)
            self.assertEqual(main.entry_point(["--offline-check", "extra"]), 2)
            with patch("main.override_script_text", side_effect=OSError("missing template")):
                self.assertEqual(main.entry_point(["--offline-check"]), 13)
            with patch("main.tk.Tcl", side_effect=tk.TclError("missing Tcl data")):
                self.assertEqual(main.entry_point(["--offline-check"]), 10)
            with patch("surface_art._brand_source", side_effect=OSError("missing artwork")):
                self.assertEqual(main.entry_point(["--offline-check"]), 18)
            for call in guarded:
                call.assert_not_called()
        with patch("main.run_single", return_value=False) as run, \
                patch("standalone.mode.independent_selected", return_value=False):
            self.assertEqual(main.entry_point([]), 0)
            run.assert_called_once_with()

    def test_legacy_backup_maps_override_only_the_explicit_groups_and_modern_values_win(self):
        current = load_settings({"group": "A", "regions": ["日本"], "group_policies": {
            g: {"regions": ["日本"], "mode": "稳住 IP", "auto_switch_enabled": True,
                "threshold": 743, "future": 8}
            for g in ("A", "B", "C")}})
        raw = {"group": "A", "regions": ["英国"], "group_regions": {"A": ["美国"], "B": []},
               "group_modes": {"A": "速度优先", "B": "阈值切换"},
               "group_policies": {"A": {"mode": "稳住 IP", "interval": 41}}}
        restored = config_store.restore_candidate(current, json.dumps(raw).encode())
        self.assertEqual(restored.regions, ("美国",))
        self.assertEqual(group_policy(restored, "A")["mode"], "稳住 IP")
        self.assertEqual(group_policy(restored, "A")["interval"], 41)
        self.assertEqual(group_policy(restored, "A")["threshold"], 743)
        self.assertEqual(group_policy(restored, "A")["future"], 8)
        self.assertFalse(group_policy(restored, "A")["auto_switch_enabled"])
        self.assertEqual(group_policy(restored, "B")["regions"], [])
        self.assertEqual(group_policy(restored, "B")["mode"], "阈值切换")
        self.assertFalse(group_policy(restored, "B")["auto_switch_enabled"])
        self.assertEqual(group_policy(restored, "C"), group_policy(current, "C"))
        self.assertEqual(group_policy(current, "B")["regions"], ["日本"])
        self.assertEqual(config_store.decode_config(config_store._encode(restored)), restored)

    def test_legacy_backup_on_changed_controller_never_inherits_an_existing_write_permission(self):
        current = load_settings({"group": "A", "secret": "private", "group_policies": {
            g: {"monitor_enabled": True, "auto_switch_enabled": True} for g in ("A", "B")}})
        backup = {"api": "http://127.0.0.1:17001", "group_policies": {
            "B": {"monitor_enabled": True, "auto_switch_enabled": True}}}
        restored = config_store.restore_candidate(current, json.dumps(backup).encode())
        self.assertEqual(restored.secret, "")
        self.assertFalse(group_policy(restored, "A")["auto_switch_enabled"])
        self.assertTrue(group_policy(restored, "B")["auto_switch_enabled"])
        self.assertTrue(group_policy(current, "A")["auto_switch_enabled"])

    def test_invalid_legacy_region_types_must_not_be_coerced_to_string_or_empty(self):
        for values in ([None], [True], [" "], [{"region": "美国"}], [["日本"]], ["a\0b"]):
            for raw in ({"regions": values}, {"group_regions": {"A": values}}):
                with self.subTest(values=values), self.assertRaises(ValueError):
                    load_settings({"group": "A", **raw})

    def test_extension_named_extra_survives_plain_and_colliding_backups(self):
        for extra in ({"extra": {"foo": 1}, "api": "ignored", "bar": 2},
                      {"extra": [1, 2]}, {"extra": "opaque", "paused": True}):
            original = load_settings({"extra": extra})
            clone = config_store.decode_config(config_store._encode(original))
            self.assertEqual(clone, original)
            self.assertEqual(clone.extra, extra)
            self.assertEqual(clone.api, Settings().api)
            self.assertFalse(clone.paused)

    def test_selection_feedback_only_claims_eligible_unique_and_observed_groups(self):
        s = Settings()
        settings = replace(s, group_policies={g: {"regions": ["日本"]} for g in s.known_bindings.values()})
        data = example_data()
        snap = SimpleNamespace(choices={s.route_bindings["google"]: "日本 0"})
        feedback = flclash_setup.selection_feedback(settings, snap, data)
        self.assertIn("已确认保留", feedback)
        self.assertIn("未记录原节点", feedback)
        self.assertIn(monitor.ROUTE_SPECS["codex"]["title"], feedback)
        self.assertNotIn("日本", feedback)
        duplicate = replace(settings, route_bindings={**settings.route_bindings, "codex": s.route_bindings["google"],
                            "claude": "DIRECT", "muse": s.route_bindings["other"]})
        self.assertEqual(flclash_setup.selection_feedback(duplicate, snap, data), "")

    @staticmethod
    def _windows_lock(code):
        error = PermissionError("file in use")
        error.winerror = code
        return error

    def test_windows_brief_locks_retry_both_settings_and_last_good_backup(self):
        with TemporaryDirectory() as name:
            path = Path(name) / "config.json"
            backup = path.with_suffix(".backup.json")
            previous = b'{"group":"before"}'
            path.write_bytes(previous)
            backup.write_bytes(b"{}")
            replace_file = os.replace
            calls = {path: [], backup: []}

            def locked(src, dst):
                attempts = calls[Path(dst)]
                attempts.append(Path(src))
                if len(attempts) <= 3:
                    raise self._windows_lock((5, 32, 33)[len(attempts)-1])
                return replace_file(src, dst)

            with patch("os.replace", side_effect=locked), patch("time.sleep") as wait:
                config_store.write_config_json(path, Settings(group="after"))
            self.assertEqual(config_store.decode_config(path.read_bytes()).group, "after")
            self.assertEqual(backup.read_bytes(), previous)
            self.assertTrue(all(len(paths) == 4 and len(set(paths)) == 1 for paths in calls.values()))
            self.assertEqual(wait.call_count, 6)
            self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_windows_brief_lock_cannot_overwrite_external_edit_during_retry(self):
        with TemporaryDirectory() as name:
            path = Path(name) / "config.json"
            path.write_bytes(b'{"group":"old"}')
            newer = b'{"group":"external edit"}'
            original = os.replace
            count = []

            def interrupt(src, dst):
                if Path(dst) == path:
                    count.append(True)
                    if len(count) == 1:
                        raise self._windows_lock(5)
                return original(src, dst)

            with patch("os.replace", side_effect=interrupt), \
                    patch("time.sleep", side_effect=lambda _: path.write_bytes(newer)), \
                    self.assertRaisesRegex(OSError, "变化|更改|修改"):
                config_store.write_config_json(path, Settings(group="requested"))
            self.assertEqual(path.read_bytes(), newer)
            self.assertEqual(len(count), 1)
            self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_windows_brief_lock_never_overwrites_a_change_during_backup(self):
        with TemporaryDirectory() as name:
            path = Path(name) / "config.json"
            old = b'{"group":"AAA"}'
            new = b'{"group":"BBB"}'
            path.write_bytes(old)
            original = config_store.atomic_write

            def edited(target, data, **kwargs):
                original(target, data, **kwargs)
                if target != path:
                    path.write_bytes(new)

            with patch("config_store.atomic_write", side_effect=edited), self.assertRaises(OSError):
                config_store.write_config_json(path, Settings(group="new"))
            self.assertEqual(path.read_bytes(), new)
            self.assertEqual(path.with_suffix(".backup.json").read_bytes(), old)
            self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_windows_brief_lock_has_a_deadline_and_other_errors_fail_immediately(self):
        with TemporaryDirectory() as name:
            path = Path(name) / "saved.json"
            path.write_bytes(b"current")
            for code in (5, 32, 33, 19, 112):
                with self.subTest(code=code), patch("time.sleep") as wait, \
                        patch("os.replace", side_effect=self._windows_lock(code)) as swap, \
                        self.assertRaises(PermissionError):
                    config_store.atomic_write(path, b"new")
                if code in (5, 32, 33):
                    self.assertGreater(swap.call_count, 1)
                    self.assertLessEqual(sum(call.args[0] for call in wait.call_args_list), 0.15)
                else:
                    wait.assert_not_called()
                    swap.assert_called_once()
                self.assertEqual(path.read_bytes(), b"current")
                self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_windows_brief_lock_startup_read_recovers_or_stays_protected(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            raw = b'{"group":"saved"}'
            path.write_bytes(raw)
            with patch("main.migrate_user_files", return_value=""), patch("main.CONFIG", path), \
                    patch("time.sleep"), patch.object(Path, "read_bytes", side_effect=[self._windows_lock(32), raw]):
                saved, failed, warning = main.read_startup_settings()
                self.assertEqual(saved.group, "saved")
                self.assertFalse(failed or warning)
            with patch("main.migrate_user_files", return_value=""), patch("main.CONFIG", path), \
                    patch("time.sleep"), patch.object(Path, "read_bytes", side_effect=self._windows_lock(5)):
                self.assertTrue(main.read_startup_settings()[1])
                with self.assertRaisesRegex(OSError, "占用|权限"):
                    config_store.write_config_json(path, Settings(group="not applied"))
            self.assertEqual(path.read_bytes(), raw)

    def test_windows_brief_lock_protects_first_install_and_recovery_archive(self):
        with TemporaryDirectory() as folder:
            target = Path(folder) / "config.json"
            original = config_store.atomic_write
            newer = b'{"group":"appeared"}'

            def appeared(path, data, **kwargs):
                path.write_bytes(newer)
                return original(path, data, **kwargs)

            with patch("config_store.atomic_write", side_effect=appeared), self.assertRaises(FileExistsError):
                config_store.write_config_json(target, Settings())
            self.assertEqual(target.read_bytes(), newer)
            with patch("config_store.atomic_write", side_effect=appeared), self.assertRaises(FileExistsError):
                config_store.install_backup(target, Settings(), Settings(group="candidate"))
            files = list(target.parent.glob("config.pre-restore-*"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_bytes(), newer)
            self.assertEqual(target.read_bytes(), newer)
            self.assertFalse(list(target.parent.glob("*.tmp")))

    def test_windows_brief_lock_quality_and_override_files_publish_once(self):
        with TemporaryDirectory() as folder:
            target = Path(folder) / "quality_history.json"
            record = {"time": time.time(), "status": "success", "delay": 70, "source": "full"}
            target.write_text(json.dumps({"k": [record]}), encoding="utf-8")
            js = Path(folder) / "managed.js"
            js.write_bytes(b"previous")
            original = os.replace
            failed = set()

            def lock_once(src, path):
                if path not in failed:
                    failed.add(path)
                    raise self._windows_lock(32)
                return original(src, path)

            history = QualityStore(target).load()
            history.dirty = True
            with patch("os.replace", side_effect=lock_once), patch("time.sleep"):
                history.save()
                flclash_setup.write_atomic(js, "新脚本")
            self.assertEqual(failed, {target, js})
            self.assertFalse(history.dirty)
            self.assertEqual(QualityStore(target).load().data["k"][0]["delay"], 70)
            self.assertEqual(js.read_text("utf-8"), "新脚本")
            self.assertFalse(list(target.parent.glob("*.tmp")))

    def test_recover_from_bad_file_keeps_original_bytes_and_last_good_backup(self):
        with TemporaryDirectory() as name:
            path = Path(name) / "config.json"
            path.write_bytes(b"{bad")
            good = path.with_suffix(".backup.json")
            saved = b'{"future": 4, "group":"A"}'
            good.write_bytes(saved)
            current = Settings(extra={"old_option": "value"})
            candidate = config_store.restore_candidate(current, good.read_bytes())
            archive = config_store.install_backup(path, current, candidate)
            self.assertEqual(archive.read_bytes(), b"{bad")
            self.assertEqual(good.read_bytes(), saved)
            restored = config_store.decode_config(path.read_bytes())
            self.assertEqual(restored.group, "A")
            self.assertEqual(restored.extra, {"old_option": "value", "future": 4})

    def test_duplicate_or_unsafe_bindings_and_irrelevant_backup_rejected(self):
        for bindings in ({"codex": "G", "muse": "G"}, {"claude": "DIRECT"}, {"domestic": "X"},
                         {"other": "A,B"}):
            with self.assertRaises(ValueError):
                load_settings({"route_bindings": bindings})
        with self.assertRaises(ValueError):
            config_store.restore_candidate(Settings(), b'{"unrelated":1}')

    def test_backup_write_failure_does_not_touch_live_file(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_bytes(b"{bad")
            with patch("config_store.atomic_write", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    config_store.install_backup(path, Settings(), Settings(group="A"))
            self.assertEqual(path.read_bytes(), b"{bad")

    def test_release_download_is_bound_to_selected_repo_tag_and_product(self):
        url = "https://github.com/a/b/releases/download/v3.2.0/FlClashMonitor.exe"
        check = update_guard.validate_release_asset
        self.assertEqual(check("a/b", "v3.2.0", "FlClashMonitor.exe", url), url)
        for invalid in (url.replace("a/b", "a/c"), url.replace("3.2", "3.3"),
                        url.replace("Monitor", "Other"), url + "?anything=1"):
            with self.assertRaises(ValueError):
                check("a/b", "v3.2.0", "FlClashMonitor.exe", invalid)

    def test_installer_and_portable_channels_are_not_interchangeable(self):
        response = Mock(status_code=200)
        info = {"tag_name": "v4.0.0", "assets": []}
        for name in ("FlClashMonitor-fake.exe", "FlClashMonitor-Setup-v4.0.0.exe",
                     "FlClashMonitor-Portable-v4.0.0.exe", "FlClashMonitor-Portable-v4.0.1.exe"):
            info["assets"].append({"name": name, "digest": "0" * 64,
                                   "browser_download_url": f"https://github.com/a/b/releases/download/v4.0.0/{name}"})
        response.json.return_value = info
        with patch("monitor._github_get", return_value=response):
            portable = monitor.check_github_update("a/b", "3.1.0", prefer_installer=False)
            installed = monitor.check_github_update("a/b", "3.1.0", prefer_installer=True)
            self.assertEqual(portable.asset_name, "FlClashMonitor-Portable-v4.0.0.exe")
            self.assertEqual(installed.asset_name, "FlClashMonitor-Setup-v4.0.0.exe")
            info["assets"].pop(2)
            self.assertFalse(monitor.check_github_update("a/b", "3.1.0", prefer_installer=False).download_url)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "FlClashMonitor.exe"
            self.assertFalse(update_guard.installed_build(path))
            (path.parent / "unins000.dat").touch()
            self.assertFalse(update_guard.installed_build(path))
            (path.parent / "unins000.exe").touch()
            self.assertTrue(update_guard.installed_build(path))
            self.assertFalse(update_guard.installed_build(path.with_name("FlClashMonitor-Portable-v4.0.0.exe")))

    def test_truncated_oversized_and_cancelled_downloads_keep_existing_file(self):
        response = Mock(status_code=200)
        with TemporaryDirectory() as folder, patch("monitor._github_get", return_value=response) as get:
            dest = Path(folder) / "monitor.exe"
            dest.write_bytes(b"old")
            cancel = threading.Event()
            cancel.set()
            for length, data, token in ((3, [b"x"], None), (2**29, [], None), (0, [], None), (1, [b"x"], cancel)):
                response.headers = {"Content-Length": str(length)}
                response.iter_content.return_value = data
                with self.assertRaises((ValueError, InterruptedError)):
                    monitor.download_update("https://github.com/a/b/test.exe", dest,
                                            expected_digest="0"*64, cancel=token)
                self.assertEqual(dest.read_bytes(), b"old")
                self.assertFalse(dest.with_suffix(".exe.part").exists())
            get.reset_mock()
            with self.assertRaises(ValueError):
                monitor.download_update("https://github.com/a/b/test.exe", dest, expected_size=2**30,
                                        expected_digest="0"*64)
            get.assert_not_called()

    def test_full_history_size_budget_retains_recent_sample_across_groups(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "quality.json"
            store = QualityStore(path, max_bytes=2400)
            for i in range(20):
                for node in ("A", "B", "C", "D", "测试节点"):
                    store.record("codex", "", node, "https://test.invalid",
                                 main.ProbeResult("success", i + 1, "node", ""), "k", {})
            store.save()
            self.assertLessEqual(path.stat().st_size, 2400)
            payload = json.loads(path.read_bytes())
            self.assertEqual(len(payload), 5)
            self.assertTrue(all(v[-1]["delay"] == 20 for v in payload.values()))

    def test_large_quality_history_survives_restart_with_confidence(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "history.json"
            store = QualityStore(path)
            context = ("https://test.invalid", "x" * 64, {"server": "test.invalid"})
            for index in range(1800):
                for i in range(12):
                    store.record("codex", "provider", f"日本 {index}", context[0],
                                 quality.ProbeResult("success", 30 + i, "node", ""), *context[1:])
            store.save()
            self.assertLessEqual(path.stat().st_size, store.max_bytes)
            loaded = QualityStore(path).load()
            self.assertEqual(len(loaded.data), 1800)
            self.assertTrue(all(len(rows) >= 5 for rows in loaded.data.values()))
            for index in (0, 900, 1799):
                score = loaded.score("codex", "provider", f"日本 {index}", context[0], 1500, *context[1:])
                self.assertTrue(score["recommend"])

    def test_mixed_history_retains_timeouts_and_light_samples_never_displace_scores(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "history.json"
            store = QualityStore(path)
            for status in ("timeout", "failed", "success", "success", "success"):
                store.record("a", "b", "c", "url", quality.ProbeResult(
                    status, 10 if status == "success" else None, "node", ""), "sig", {})
            for _ in range(40):
                store.record("a", "b", "c", "url", quality.ProbeResult(
                    "success", 500, "node", ""), "sig", {}, source="light")
            store.save()
            loaded = QualityStore(path).load()
            self.assertEqual([s["status"] for s in loaded.samples("a", "b", "c", "url", "sig", {})],
                             ["timeout", "failed", "success", "success", "success"])
            self.assertEqual(loaded.score("a", "b", "c", "url", 100, "sig", {})["median"], 10)

    def test_oversized_history_is_distinct_from_malformed_data(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "history.json"
            store = QualityStore(path)
            for i in range(20):
                store.record("a", "b", str(i), "url", quality.ProbeResult("success", 99, "node", ""), "s", {})
            store.save()
            loaded = QualityStore(path, max_bytes=1000).load()
            self.assertTrue(loaded.dirty)
            self.assertEqual(len(loaded.data), 20)
            loaded.save()
            self.assertLessEqual(path.stat().st_size, 1000)
            self.assertTrue(QualityStore(path).load().data)
            with path.open("wb") as handle:
                handle.truncate(8 * 1024 * 1024 + 1)
            loaded = QualityStore(path).load()
            self.assertTrue(loaded.save_blocked)
            self.assertTrue(path.exists())
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_failed_history_read_never_overwrites_and_legacy_address_is_migrated(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "history.json"
            fixture = {"server": "node.example.invalid", "type": "Vless", "port": 111}
            key = QualityStore.key("codex", "", "N", "https://example.invalid")
            old = json.dumps({key: [{"time": time.time(), "status": "success", "source": "full",
                                     "signature": "s", "delay": 91, "fingerprint": fixture}]}).encode()
            path.write_bytes(old)
            with patch.object(Path, "read_text", side_effect=PermissionError):
                store = QualityStore(path).load()
            store.record("codex", "", "N", "https://example.invalid",
                         quality.ProbeResult("success", 21, "group", ""), "s", fixture)
            store.save()
            self.assertEqual(path.read_bytes(), old)
            store = QualityStore(path).load()
            store.save()
            self.assertNotIn(fixture["server"].encode(), path.read_bytes())
            loaded = QualityStore(path).load()
            self.assertEqual(loaded.samples("codex", "", "N", "https://example.invalid", "s", fixture)[0]["delay"], 91)

    def test_quality_shard_blocks_a_mixed_or_changed_subscription(self):
        data = example_data()
        group = "Codex 出站"
        s = Settings()
        api = Mock(s=s)
        signature = quality.subscription_signature(data, s.route_bindings)
        changed = {**data, group: selector("DIRECT", "日本 1")}
        api.proxies.return_value = changed
        with self.assertRaises(quality.QualitySnapshotChanged):
            quality.probe_shard(s, [("codex", group)], data, lambda: True, lambda _: api,
                                expected_signature=signature)
        api.group_delay.assert_not_called()
        api.delay_result.assert_not_called()
        api.proxies.side_effect = [data, changed]
        api.group_delay.return_value = {"日本 1": 10}
        with self.assertRaises(quality.QualitySnapshotChanged):
            quality.probe_shard(s, [("codex", group)], data, lambda: True, lambda _: api,
                                expected_signature=signature)
        api.group_delay.assert_called_once()
        api.switch.assert_not_called()

    def test_unauthorized_probe_stops_queued_quality_requests(self):
        data = {f"node-{i}": {"type": "Vless"} for i in range(180)}
        data["Test"] = selector(*data, "DIRECT")
        data["DIRECT"] = {"type": "Direct"}
        api = Mock(s=Settings())
        api.delay_result.side_effect = monitor.ProbeUnavailable("429", 60)
        with self.assertRaises(monitor.ProbeUnavailable):
            quality.probe_shard(Settings(), [("other", "Test")], data, lambda: True, lambda _: api)
        api.group_delay.assert_not_called()
        self.assertLessEqual(api.delay_result.call_count, 8)

    def test_missing_history_is_a_normal_first_launch(self):
        with TemporaryDirectory() as folder:
            store = QualityStore(Path(folder) / "missing.json").load()
            self.assertEqual(store.load_warning, "")

    def test_stale_failed_samples_are_not_current(self):
        self.assertTrue(quality_score([{"time": 1, "status": "failed"}] * 4, 1500, now=9000)["stale"])

    def test_future_policy_fields_remain_intact(self):
        raw = {"group_policies": {"x": {"next": {"value": 8}}}}
        self.assertEqual(load_settings(raw).group_policies["x"]["next"], {"value": 8})

    def test_non_boolean_cannot_enable_automatic_switches(self):
        raw = {"group_policies": {"x": {"auto_switch_enabled": "false"}}}
        with self.assertRaises(ValueError):
            load_settings(raw)

    def test_parseable_invalid_file_is_not_replaced(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_bytes(b"[]")
            with self.assertRaises(ValueError):
                main.write_config_json(path, Settings())
            self.assertEqual(path.read_bytes(), b"[]")


@unittest.skipUnless(shutil.which("powershell"), "requires Windows PowerShell")
class ReleaseUpdateTest(unittest.TestCase):
    repo = "owner/Monitor"
    root = "https://github.com/owner/Monitor/releases"
    setup = "FlClashMonitor-Setup-v4.0.0.exe"
    portable = "FlClashMonitor-Portable-v4.0.0.exe"
    sha1 = "sha256:" + "a" * 64
    sha2 = "sha256:" + "b" * 64

    def setUp(self):
        wrapper = patch.object(monitor, "_GITHUB_API_RETRY_AT", 0.0)
        wrapper.start()
        self.addCleanup(wrapper.stop)
        self.latest = SimpleNamespace(status_code=302, headers={"Location": self.root + "/tag/v4.0.0"})
        self.limited = SimpleNamespace(status_code=403, headers={"X-RateLimit-Remaining": "0",
                                                                 "X-RateLimit-Reset": str(int(time.time()) + 600)})

    def row(self, name, sha="", extra="", prefix="/owner/Monitor/releases/download/v4.0.0/"):
        label = f'<a href="{prefix}{name}">{name}</a>'
        digest = f'<span>{sha}</span><clipboard-copy value="{sha}"></clipboard-copy>' if sha else ""
        return f'<li><div>{label}</div><div>{digest}</div>{extra}</li>'

    def page(self, rows=None):
        if rows is None:
            rows = self.row(self.portable, self.sha1) + self.row(self.setup, self.sha2)
        return SimpleNamespace(status_code=200, text=f"<ul>{rows}</ul>")

    def check(self, install, **kwargs):
        return monitor.check_github_update(self.repo, "3.2.0", prefer_installer=install, **kwargs)

    def test_manual_web_fallback_uses_a_fresh_key_during_rest_cooldown(self):
        with patch.object(monitor, "_GITHUB_API_RETRY_AT", float("inf")), \
                patch.object(monitor.time, "time", return_value=6000), \
                patch.object(monitor, "_github_get", side_effect=[self.latest, self.page()]) as get:
            self.assertEqual(self.check(False).tag, "v4.0.0")
            self.assertEqual(get.call_count, 2)
            self.assertEqual(get.call_args_list[0].args[0], self.root + "/latest?check=100")
            self.assertFalse(get.call_args_list[0].kwargs["allow_redirects"])
            self.assertEqual(get.call_args_list[1].args[0], self.root + "/expanded_assets/v4.0.0")

    def test_startup_reads_only_version_without_rest_or_asset_download(self):
        with patch.object(monitor, "_github_get", return_value=self.latest) as get:
            info = self.check(True, notice_only=True)
            self.assertEqual(info.tag, "v4.0.0")
            self.assertFalse(info.digest or info.download_url)
            get.assert_called_once_with(self.root + "/latest", timeout=10, allow_redirects=False)
            self.assertIsNone(monitor.check_github_update(self.repo, "4.0.0", notice_only=True))
            self.assertEqual(get.call_count, 2)

    def test_exhausted_rest_budget_uses_correct_hash_and_skips_api_until_reset(self):
        calls = [self.limited, self.latest, self.page(), self.latest, self.page()]
        with patch.object(monitor, "_github_get", side_effect=calls) as get:
            installed = self.check(True)
            portable = self.check(False)
            self.assertEqual((installed.asset_name, installed.digest, installed.is_installer),
                             (self.setup, self.sha2, True))
            self.assertEqual((portable.asset_name, portable.digest, portable.is_installer),
                             (self.portable, self.sha1, False))
            self.assertEqual(1, sum(c.args[0].startswith("https://api.") for c in get.call_args_list))
            self.assertGreater(monitor._GITHUB_API_RETRY_AT, time.monotonic())
            for info in (installed, portable):
                self.assertEqual(info.download_url, self.root + "/download/v4.0.0/" + info.asset_name)
                update_guard.validate_release_asset(self.repo, info.tag, info.asset_name, info.download_url)

    def test_retry_after_then_rest_recovers(self):
        wait = SimpleNamespace(status_code=429, headers={"Retry-After": "40"})
        api = Mock(status_code=200, headers={})
        api.json.return_value = {"tag_name": "v3.2.0"}
        with patch.object(monitor, "_github_get", side_effect=[wait, self.latest, self.page(), api]) as get, \
                patch.object(monitor.time, "monotonic", return_value=100.0) as clock:
            self.assertEqual(self.check(False).asset_name, self.portable)
            self.assertEqual(monitor._GITHUB_API_RETRY_AT, 140.0)
            clock.return_value = 141.0
            self.assertIsNone(self.check(False))
            self.assertTrue(get.call_args.args[0].startswith("https://api.github.com/"))

    def test_unavailable_rest_or_timeout_uses_official_assets_page(self):
        for first in (SimpleNamespace(status_code=503), monitor.requests.Timeout()):
            with self.subTest(first=first), patch.object(
                    monitor, "_github_get", side_effect=[first, self.latest, self.page()]):
                self.assertEqual(self.check(False).digest, self.sha1)

    def test_missing_api_digest_is_supplemented_for_exact_name_and_tag_only(self):
        api = Mock(status_code=200, headers={})
        url = self.root + "/download/v4.0.0/" + self.setup
        api.json.return_value = {"tag_name": "v4.0.0", "body": "notes",
                                 "assets": [{"name": self.setup, "browser_download_url": url, "size": 50}]}
        for page, wanted in ((self.page(), self.sha2), (self.page(self.row(self.portable, self.sha1)), "")):
            with patch.object(monitor, "_github_get", side_effect=[api, page]) as get:
                info = self.check(True)
                self.assertEqual((info.digest, info.notes, info.size), (wanted, "notes", 50))
                self.assertEqual(get.call_args.args[0], self.root + "/expanded_assets/v4.0.0")

    def test_reject_cross_repo_host_and_malformed_version_without_next_request(self):
        for url in ("https://example.org/owner/Monitor/releases/tag/v4.0.0",
                    "https://github.com/other/Monitor/releases/tag/v4.0.0",
                    self.root + "/tag/v4.0.0?x=1", self.root + "/tag/v4.0.0-beta", self.root + "/tag/../v4.0.0"):
            reply = SimpleNamespace(status_code=302, headers={"Location": url})
            with self.subTest(url=url), patch.object(monitor, "_github_get", return_value=reply) as get, \
                    self.assertRaises(ValueError):
                self.check(True, notice_only=True)
            self.assertEqual(get.call_count, 1)

    def test_no_other_channel_or_unrelated_row_provides_a_digest(self):
        for rows in (self.row(self.portable, self.sha1),
                     self.row(self.setup, self.sha2, prefix="/other/x/releases/download/v4.0.0/"),
                     self.row(self.setup, self.sha2, prefix="/owner/Monitor/releases/download/v4.1.0/"),
                     self.row("Other-Setup-v4.0.0.exe", self.sha2)):
            with patch.object(monitor, "_github_get", side_effect=[self.latest, self.page(rows)]):
                info = monitor._check_github_web_fallback(self.repo, "3.2.0", 1, prefer_installer=True)
                self.assertFalse(info.download_url or info.digest)
        rows = self.row(self.setup) + self.row(self.portable, self.sha1) + f"<li>{self.sha2}</li>"
        files = update_guard.release_page_assets(self.repo, "v4.0.0", rows)
        self.assertEqual(files, {self.setup: "", self.portable: self.sha1})

    def test_conflicting_or_broken_digest_and_ambiguous_row_block_upgrade(self):
        rows = (self.row(self.setup, self.sha1) + self.row(self.setup, self.sha2),
                self.row(self.setup, self.sha1, extra=f"<span>{self.sha2}</span>"),
                self.row(self.setup, "sha256:bad"),
                self.row(self.setup, self.sha1, extra=self.row(self.portable)[4:-5]))
        for html in rows:
            with self.subTest(length=len(html)), self.assertRaises(ValueError):
                update_guard.release_page_assets(self.repo, "v4.0.0", html)

    def test_broken_release_page_cannot_report_up_to_date(self):
        for bad in (SimpleNamespace(status_code=404), SimpleNamespace(status_code=200, url="https://github.com/login")):
            with patch.object(monitor, "_github_get", return_value=bad), self.assertRaises(ValueError):
                self.check(False, notice_only=True)
        with patch.object(monitor, "_github_get", side_effect=[self.latest, SimpleNamespace(status_code=502)]), \
                self.assertRaises(ValueError):
            monitor._check_github_web_fallback(self.repo, "3.2.0", 1)


class PortableUpgradeTest(unittest.TestCase):
    def test_helper_recovers_old_bytes_without_ever_launching_a_binary(self):
        # Exercise real PowerShell parsing, hashing and File.Replace on test data.
        # Replace all process operations with local fixture functions in advance.
        script = update_guard.upgrade_script_text()
        script = (script.replace("Get-Process ", "Get-FixtureProcess ")
                  .replace("Start-Sleep ", "Invoke-FixtureWait ")
                  .replace("Start-Process ", "Start-FixtureProcess "))
        self.assertNotIn("Start-Process", script)
        fixture = r"""
function Get-FixtureProcess($Id, $ErrorAction) { if ($Scenario -eq 'timeout') { return 1 } }
function Invoke-FixtureWait($Milliseconds) {}
function Start-FixtureProcess($FilePath, $WorkingDirectory, $WindowStyle, [switch]$PassThru, $ArgumentList) {
    $text = [System.IO.File]::ReadAllText($FilePath)
    if ($text -eq 'old' -and $ArgumentList -ne '--update-rolled-back') { throw 'No rollback message' }
    Write-Host "attempt=$text"
    if ($PassThru) {
        if ($Scenario -eq 'launch-error') { throw 'Fixture start failure' }
        $process = [pscustomobject]@{ ExitCode = 1 }
        Add-Member -InputObject $process -MemberType ScriptMethod -Name WaitForExit -Value {
            param($ms)
            return $Scenario -eq 'crash'
        }
        return $process
    }
}
"""
        for scenario, code, final, launches in (
            ("timeout", 2, "old", []), ("tampered", 4, "old", []),
            ("missing", 3, "old", ["old"]), ("wrong-digest", 3, "old", ["old"]),
            ("launch-error", 3, "old", ["new", "old"]), ("crash", 3, "old", ["new", "old"]),
            ("success", 0, "new", ["new"]),
        ):
            with self.subTest(scenario=scenario), TemporaryDirectory() as directory:
                folder = Path(directory)
                target = folder / "existing [test] & space.bin"
                target.write_bytes(b"old")
                installer = folder / "download.bin"
                installer.write_bytes(b"new")
                digest = update_guard.sha256_file(installer)
                if scenario == "missing":
                    installer.unlink()
                script_file = folder / "upgrade.ps1"
                header, body = script.split("\n", 1)
                script_file.write_text(f"{header}\n$Scenario = '{scenario}'\n{fixture}\n{body}", encoding="utf-8-sig")
                result = subprocess.run([
                    "powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                    "-File", str(script_file), "-PidToWait", "1", "-Installer", str(installer),
                    "-Target", str(target), "-ExpectedSha256", "f" * 64 if scenario == "wrong-digest" else digest,
                    "-OriginalSha256", "f" * 64 if scenario == "tampered" else update_guard.sha256_file(target),
                ], capture_output=True, text=True, errors="replace", timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(target.read_bytes().decode(), final)
                self.assertEqual(result.stdout.splitlines(), ["attempt=" + value for value in launches])
                self.assertFalse(list(folder.glob("*.new*")))


class PanelIntegrationTest(unittest.TestCase):
    """Exercise the actual Tk widgets in-process, with no tray, live config, or network."""

    @classmethod
    def setUpClass(cls):
        stack = ExitStack()
        cls.addClassCleanup(cls._release_widgets)
        cls.addClassCleanup(stack.close)
        folder = stack.enter_context(TemporaryDirectory())
        cls.directory = Path(folder)
        cls.file = cls.directory / "config.json"
        for name, value in (("CONFIG", cls.file), ("migrate_user_files", Mock()),
                            ("startup_enabled", Mock(return_value=False)),
                            ("apply_win_titlebar", Mock()), ("read_windows_proxy_state", Mock(return_value={})),
                            ("pystray.Icon", Mock()), ("Controller", Mock()),
                            ("read_startup_profile", Mock(return_value=None)), ("messagebox", Mock())):
            stack.enter_context(patch("main." + name, value))
        stack.enter_context(patch("monitor.Controller.request", side_effect=AssertionError("unexpected network")))
        cls.root = tk.Tk()
        cls.root.withdraw()
        stack.callback(cls.root.destroy)
        cls.app = App(cls.root)
        cls.initial_page = cls.app.active_page
        cls.app.refresh_runtime = Mock()
        cls.app.launch = Mock()
        cls.root.update_idletasks()

    @classmethod
    def _release_widgets(cls):
        # Drop widget cycles on the owning thread before controller pool tests.
        cls.app = cls.root = None
        gc.collect()

    def setUp(self):
        app = self.app
        if hasattr(app, "_motion_clock"):
            app._motion_clock.resume()
            app._motion_clock.set_animation_enabled(True)
        app.s = Settings(group="Codex 出站", domestic_rules_verified=True)
        app._reset_github_account()
        app.busy = app.diagnostic_busy = app.diagnostic_repairing = False
        app.diagnostic_waiting = app.runtime_busy = app.runtime_loading = app.egress_busy = False
        app.closing = app.config_read_failed = app.connection_stale = app.updating = False
        app.override_cancel = app.pending = app.diagnostic_report = None
        app._last_override_evidence = ""
        app._repair_request = app._pending_minimax = None
        app._recovery_focus = ""
        app._recovery_confirming = False
        app._waiting_first_bind = False
        app._cooldown_dirty = app._pause_dirty = False
        app.status.set("")
        app.summary.set("")
        app.rail_state_var.set("")
        app.group.set(app.s.group)
        app.mode_seg.set(monitor.active_mode(app.s))
        app.sort_key, app.descending = "delay", False
        app.cancel = threading.Event()
        app._loading_form = True
        for name, variable in app.fields.items():
            variable.set(getattr(app.s, name))
        app._loading_form = app.dirty = False
        app.egress_last.clear()
        app.egress_next_due = 0
        app.pending_applied_domestic_domains = None
        app.pending_domestic_rules_verified = False
        app.runtime_next_due = app.monitor_retry_at = 0
        app._diagnostic_revision = app.evidence_revision
        app.tray.reset_mock()
        app._tray_started, app._tray_warning = True, False
        app.active_worker_generation = None
        app.last_launch_kind = ""
        app.quality_pending = False
        app._quality_retry = None
        app._quality_blocked_until = 0
        app._quality_cache = None
        app.quality_signature = ""
        app._quality_layout = None
        app.quality_last_full_scan = None
        app.quality_progress = {"completed": 0, "total": 0, "current": ""}
        app.quality_store = QualityStore(self.directory / "quality_history.json")
        app.quality_history = app.quality_store.data
        app.quality_next_due = time.monotonic() + 120
        app.domestic_next_due = app.domestic_retry_until = 0
        app.logs.clear()
        app.events = queue.Queue()
        app.root.update_idletasks()
        # A patched child of a shared Mock can keep old calls and side effects
        # after restoration. Each case owns its answers, including cancellation.
        dialogs = patch.object(main, "messagebox", Mock())
        dialogs.start()
        self.addCleanup(dialogs.stop)
        main.Controller.reset_mock(return_value=True, side_effect=True)
        app.launch.reset_mock()
        app.refresh_runtime.reset_mock()
        app.route_next_due.clear()
        app.group_retry_until.clear()
        app.route_results.clear()
        app.watch.reset()
        app._watch_degraded = False
        app._home_runtime_read = 0
        app._reset_subscriptions()
        app._home_failed_runtime = False
        app._home_proxy = None
        app._home_exit_note = app._home_measuring = ""
        app.home.surface.slot = "claude"
        app.home.surface.expanded = False
        app.home.surface.tools = False
        app.home.surface.hover = app.home.surface.pressed = app.home.surface.focus_key = ""
        app.domestic_health.clear()
        app.data = {}
        app.runtime = {"mode": "rule"}
        app.live_rules = standard_rules(app.s)
        app.live_other_target = app.s.route_bindings["other"]
        app.leak_fingerprint = ""
        app.update_live_route_conflicts()
        app.apply_node_snapshot(example_data())
        app._refresh_group_timing()
        app._refresh_domestic_probe_vars()
        for slot in ("domestic", "codex", "claude", "muse"):
            getattr(app, slot + "_domains_var").set(", ".join(getattr(app.s, slot + "_domains")))
        app.select_page(0)
        app.refresh_route_settings()
        self.file.write_text('{"group":"Codex 出站"}', encoding="utf-8")
        # The shared Tk fixture replaces the settings file before each case.
        app._config_revision = main.config_revision(self.file)
        app._next_config_poll = 0

    def drain_events(self):
        count = 0
        while not self.app.events.empty():
            self.app._handle_event(self.app.events.get_nowait())
            count += 1
            self.assertLess(count, 100)
        return count

    def _apps(self, *, installed=True, issue=""):
        from app_rules import Registry
        from app_routes import AppState, expected_rules
        import app_routes_ui
        app, pane = self.app, self.app.app_routes
        pane.close()
        pane.state = None
        pane._drafts.clear()
        pane._conflicts.clear()
        pane._scope = None
        pane._clear()
        self.addCleanup(pane.close)
        saved = Registry.new(1).change("Browser.exe", "muse") if installed else None
        state = AppState((1, "script", 2, 26), (), "fixture", "test",
                         "strict" if installed else "off", saved,
                         expected_rules(main.override_script_text(app.s), saved) if installed else ())
        for name, value in (("threading", SimpleNamespace(Thread=immediate_thread)),
                            ("find_root", Mock(return_value=self.directory)),
                            ("running_apps", Mock(return_value=("Browser.exe", "Demo.exe"))),
                            ("_read", Mock(return_value=(state, issue)))):
            handle = patch.object(app_routes_ui, name, value)
            handle.start()
            self.addCleanup(handle.stop)
        return app, pane, state

    def test_apps_entry_stays_available_for_direct_and_auto_maintained_other_groups(self):
        app, pane, _ = self._apps()
        for target in ("DIRECT", "自动选择"):
            app.data["自动选择"] = {**selector("日本 1"), "type": "URLTest"}
            with patch.object(app, "active_other_target", return_value=target):
                app.focus_route("other")
            self.drain_events()
            self.assertTrue(pane.expanded)
            self.assertIn("1 个应用", pane.summary.cget("text"))
            self.assertEqual(len(pane.table.get_children()), 1)
            app.focus_route("google")
            self.assertFalse(pane.expanded)
            self.assertFalse(pane.names)

    def test_apps_cancel_initial_setup_and_quick_file_choice_never_touch_real_flclash(self):
        app, pane, _ = self._apps(installed=False)
        pane.open()
        self.drain_events()
        with patch("app_routes_ui.filedialog.askopenfilename", return_value="C:/测试/Example.exe"):
            pane.browse()
        self.assertEqual(pane.name.get(), "Example.exe")
        pane.channel.set("Codex 国际")
        pane.priority.set("应用优先")
        previous = self.file.read_bytes()
        main.messagebox.askyesno.return_value = False
        with patch("main.stop_flclash") as stop, patch("main.change_override") as override:
            pane.submit()
        self.assertEqual(main.messagebox.askyesno.call_count, 1, pane.summary.cget("text"))
        self.assertIn("按需进程识别", main.messagebox.askyesno.call_args.args[1])
        self.assertEqual(main.messagebox.askyesno.call_args.kwargs["default"], "no")
        self.assertIsNone(app.override_cancel)
        self.assertEqual(previous, self.file.read_bytes())
        stop.assert_not_called()
        override.assert_not_called()

    def test_apps_online_submit_and_follow_update_the_visible_table_immediately(self):
        app, pane, state = self._apps()
        app.focus_route("other")
        self.drain_events()
        row = pane.table.get_children()[0]
        pane.table.selection_set(row)
        pane._choose()
        self.assertEqual(pane.name.get(), "Browser.exe")
        self.assertEqual(pane.channel.get(), "Muse / Meta")
        pane.channel.set("Claude")
        pane.priority.set("应用优先")
        from app_routes import LiveResult

        def apply(_root, _api, before, target, **_):
            return LiveResult(replace(before, saved=target), None)

        with patch("app_routes_ui.apply_live", side_effect=apply) as publish, patch.object(app, "configure_override") as bootstrap:
            pane.submit()
            pane.submit()
            self.assertTrue(app.runtime_busy, pane.summary.cget("text"))
            self.assertEqual(publish.call_count, 1)
            self.drain_events()
            self.assertFalse(app.runtime_busy)
            self.assertEqual(pane.state.saved, state.saved.change("Browser.exe", "claude", True))
            row = pane.table.get_children()[0]
            self.assertEqual(pane.table.set(row, "channel"), "Claude")
            self.assertEqual(pane.table.set(row, "priority"), "应用优先")
            self.assertIn("新连接", pane.summary.cget("text"))
            pane.channel.set("跟随原规则")
            pane.describe()
            pane.submit()
            self.drain_events()
            self.assertEqual(publish.call_count, 2)
            self.assertFalse(pane.table.get_children())
            self.assertIn("Browser.exe 已恢复跟随原规则", pane.summary.cget("text"))
            bootstrap.assert_not_called()
        main.messagebox.askyesno.assert_not_called()

    def test_apps_unknown_or_late_state_does_not_overwrite_another_form(self):
        app, pane, state = self._apps()
        pane.open()
        ticket = pane.ticket
        pane.close()
        self.drain_events()
        self.assertIsNone(pane.state)
        pane.open()
        self.drain_events()
        pane.accept(ticket, app.s, None, "过期响应", (), "")
        self.assertEqual(pane.state, state)
        pane.name.set("Demo.exe")
        pane.pick()
        pane.channel.set("直连")
        with patch("app_routes_ui.apply_live", side_effect=ValueError("do-not-log.exe")):
            pane.submit()
            self.drain_events()
        self.assertNotIn("do-not-log.exe", pane.summary.cget("text"))
        self.assertEqual(pane.state.saved, state.saved)
        self.assertFalse(pane.writing or app.runtime_busy)

    def test_apps_sync_action_recovers_last_saved_state_instead_of_unsubmitted_selection(self):
        from app_routes import REPAIR
        app, pane, state = self._apps(issue=REPAIR)
        pane.open()
        self.drain_events()
        pane.name.set("Example.exe")
        pane.channel.set("直连")
        from app_routes import LiveResult
        with patch("app_routes_ui.apply_live", return_value=LiveResult(state, None)) as publish:
            pane.submit()
            self.drain_events()
            self.assertEqual(publish.call_args.args[3], state.saved)
            self.assertTrue(publish.call_args.kwargs["repair"])
        self.assertFalse(app.runtime_busy)
        self.assertEqual(pane.issue, "")

    def test_apps_typed_name_does_not_discard_channel_or_priority_and_unconfirmed_disconnect_is_inert(self):
        from app_routes import LiveResult
        app, pane, state = self._apps()
        pane.open()
        self.drain_events()
        pane.channel.set("Claude")
        pane.priority.set("应用优先")
        pane.edited_choice()
        pane.name.set("Example.exe")
        pane._match_typed()
        self.assertEqual((pane.channel.get(), pane.priority.get()), ("Claude", "应用优先"))
        after = replace(state, saved=state.saved.change("Example.exe", "claude", True))
        previous = SimpleNamespace(identities=(("old", "test"),), name="Example.exe", valid=lambda _: True)
        with patch("app_routes_ui.apply_live", return_value=LiveResult(after, previous)):
            pane.submit()
            self.drain_events()
        self.assertTrue(pane.disconnect.winfo_manager())
        with patch("app_routes_ui.disconnect_previous") as disconnect, patch("app_routes_ui.messagebox") as ask:
            ask.askyesno.return_value = False
            pane.confirm_disconnect()
            self.assertEqual(ask.askyesno.call_args.kwargs["default"], "no")
            disconnect.assert_not_called()
            self.assertIs(pane.previous, previous)
            ask.askyesno.return_value = True
            disconnect.return_value = "只断开 1 条旧连接"
            pane.confirm_disconnect()
            self.drain_events()
            self.assertEqual(disconnect.call_args.args[-1], previous)
            self.assertIsNone(pane.previous)
            self.assertFalse(app.runtime_busy)
            self.assertIn("只断开", pane.summary.cget("text"))

    def test_apps_confirmation_rechecks_state_and_ignores_stale_offers(self):
        app, pane, state = self._apps()
        pane.open()
        self.drain_events()
        pane.name.set("Browser.exe")
        pane.previous = SimpleNamespace(identities=(("old", "test"),), name="Browser.exe", valid=lambda _: True)
        def change(*args, **kwargs):
            pane.close()
            return True
        with patch("app_routes_ui.disconnect_previous") as close, patch("app_routes_ui.messagebox") as ask:
            ask.askyesno.side_effect = change
            pane.confirm_disconnect()
            close.assert_not_called()
        self.assertFalse(app.runtime_busy)
        self.assertIsNone(pane.previous)

    def test_reselect_timing_is_never_silently_discarded(self):
        app = self.app
        interval = app.group_timing_vars["interval"]
        interval.set("0")
        app.activate_group(app.s.group)
        self.assertEqual(interval.get(), "0")
        self.assertIn("巡检间隔", app.group_timing_state.get())
        interval.set("93")
        app.activate_group(app.s.group)
        self.assertEqual(group_policy(app.s, app.s.group)["interval"], 93)
        self.assertEqual(interval.get(), "93")

    def test_timing_commit_on_backup_and_tray_close(self):
        app = self.app
        path = self.directory / "test-export.json"
        app.group_timing_vars["interval"].set("98")
        with patch("main.filedialog.asksaveasfilename", return_value=str(path)):
            app.backup_config()
        restored = load_settings(json.loads(path.read_text("utf-8")))
        self.assertEqual(group_policy(restored, app.s.group)["interval"], 98)
        app.group_timing_vars["interval"].set("99")
        with patch.object(app.root, "withdraw") as hide:
            app.hide()
            hide.assert_called_once()
        cfg = load_settings(json.loads(self.file.read_text("utf-8")))
        self.assertEqual(group_policy(cfg, app.s.group)["interval"], 99)

    def test_invalid_timing_cancels_exit_and_discard_reverts_tray_form(self):
        app = self.app
        interval = app.group_timing_vars["interval"]
        original = interval.get()
        interval.set("not-a-number")
        main.messagebox.askyesno.return_value = False
        with patch.object(app.root, "destroy") as destroy, patch.object(app, "_release_variable_traces"), \
                patch.object(app, "save_quality_history"), patch.object(app.root, "withdraw") as hide:
            app.exit_app()
            destroy.assert_not_called()
            app.hide()
            hide.assert_not_called()
            self.assertEqual(interval.get(), "not-a-number")
            main.messagebox.askyesno.return_value = True
            app.hide()
            hide.assert_called_once()
        self.assertEqual(interval.get(), original)
        self.assertFalse(app.dirty)

    def test_timing_retry_on_reconnect_does_not_discard_input(self):
        app = self.app
        interval = app.group_timing_vars["interval"]
        interval.set("bad")
        app.accept(("bind_result", app.generation, example_data()))
        self.assertEqual(interval.get(), "bad")
        self.assertEqual(app.s.group, "Codex 出站")

    def test_committed_settings_survive_tray_refresh_error(self):
        app = self.app
        with patch.object(app.tray, "update_menu", side_effect=OSError("tray not ready")):
            app.switch_view_mode("table")
            self.assertEqual(app.s.view_mode, "table")
            cfg = json.loads(self.file.read_text("utf-8"))
            self.assertEqual(cfg["view_mode"], "table")
            self.assertNotIn("设置未保存", app.status.get())
            self.assertTrue(any("系统托盘" in str(row) for row in app.logs))
            self.assertTrue(app.save(view_mode="cards"))

    def test_domestic_only_background_keeps_managed_route_summary(self):
        app = self.app
        app.summary.set("3 路独立巡检")
        app.rail_state_var.set("多组监控中")
        main.Controller.return_value.proxies.return_value = example_data()
        with patch("main.probe_domains", return_value={"example.test": {"ok": True}}) as probe, \
                patch("main.threading.Thread", immediate_thread):
            app.launch_multi(probe_all=False, groups=())
            self.drain_events()
        probe.assert_called_once()
        self.assertNotIn("暂无托管", app.summary.get())
        self.assertIn("example.test", app.domestic_health)
        self.assertFalse(app.busy)
        main.Controller.return_value.proxies.assert_not_called()

    def test_stale_measure_queue_has_explicit_feedback(self):
        app = self.app
        previous = app.generation
        app.busy = True
        app.active_worker_generation = previous
        app.last_launch_kind = "multi"
        app.launch_multi(allow_switch=False)
        self.assertIn("排队", app.status.get())
        app.invalidate()
        app.accept(("done", previous))
        self.assertIsNone(app.pending)
        self.assertIn("测速", app.status.get())
        self.assertIn("取消", app.status.get())

    def test_rebinding_never_queues_a_write_for_another_group(self):
        app = self.app
        app.busy = True
        app.last_launch_kind = "auto_bind"
        app.active_worker_generation = app.generation
        app.manual_node(app.current)
        app.launch.assert_not_called()
        self.assertIsNone(app.pending)
        self.assertIn("连接", app.status.get())
        self.assertNotIn("正在切换", app.status.get())

    def test_queued_auto_bind_survives_refresh_and_explicitly_blocks_other_writes(self):
        app = self.app
        app.busy = True
        app.last_launch_kind = "multi"
        app.active_worker_generation = app.generation
        App.launch(app, "auto_bind", True)
        App.launch(app, "refresh")
        self.assertEqual(app.pending, ("auto_bind", True, app.generation))
        app.manual_node(app.current)
        self.assertEqual(app.pending, ("auto_bind", True, app.generation))
        self.assertIn("连接", app.status.get())

    @staticmethod
    def _card_rows(count):
        return [(f"演示线路 {i}", "日本", "88 ms", "green", "", False, "A92", "优秀") for i in range(count)]

    def test_grid_scale_uses_logical_width_and_bounds_the_drawn_band(self):
        grid = self.app.card_grid
        grid.set_items(self._card_rows(3000), context="large")
        with patch.object(grid.canvas, "winfo_width", return_value=1600), \
                patch.object(grid.canvas, "winfo_height", return_value=600), \
                patch.object(grid, "_scale", 2.0):
            grid._apply_resize()
            self.root.update_idletasks()
            self.assertEqual(grid._cols, 2)
            self.assertLess(len(grid.canvas.find_all()), 140)
            self.assertEqual(grid._index_at(SimpleNamespace(x=15, y=15)), 0)
            self.assertIsNone(grid._index_at(SimpleNamespace(x=800, y=15)))

    def test_grid_scrolling_paints_requested_band_even_during_pending_resize(self):
        grid = self.app.card_grid
        grid.set_items(self._card_rows(600), context="many")
        with patch.object(grid.canvas, "winfo_width", return_value=990), \
                patch.object(grid.canvas, "winfo_height", return_value=315), \
                patch.object(grid.canvas, "canvasy", side_effect=lambda y: y):
            grid._apply_resize()
            self.root.update_idletasks()
            stride = grid._drawn_geometry[6]
            with patch.object(grid, "_resize_job", "pending"), \
                    patch.object(grid.canvas, "canvasy", side_effect=lambda y: y + 80 * stride):
                point = SimpleNamespace(x=15, y=15)
                self.assertIsNone(grid._index_at(point), "unpainted rows must not be clickable")
                grid._scroll("moveto", 0.4)
                self.root.update_idletasks()
                self.assertEqual(grid._index_at(point), 240)
                texts = [grid.canvas.itemcget(obj, "text") for obj in grid.canvas.find_all()
                         if grid.canvas.type(obj) == "text"]
                self.assertIn("演示线路 240", texts)
                self.assertNotIn("演示线路 0", texts)

    def test_grid_rejects_double_click_if_sort_changes_between_clicks(self):
        grid = self.app.card_grid
        rows = self._card_rows(3)
        point = SimpleNamespace(x=15, y=15)
        with patch.object(grid, "_on_switch") as switch:
            grid.set_items(rows, context="sort")
            self.root.update_idletasks()
            grid._on_press(point)
            grid.set_items(rows[::-1], context="sort")
            self.root.update_idletasks()
            grid._on_double(point)
            switch.assert_not_called()
            self.assertIn("重新选择", self.app.status.get())
            grid._on_press(point)
            grid._on_double(point)
            switch.assert_called_once_with(rows[-1][0])

    def test_table_rejects_double_click_if_row_changes_between_clicks(self):
        app = self.app
        point = SimpleNamespace(y=50)
        with patch.object(app.table, "identify_row", side_effect=["A", "B", "C", "C"]), \
                patch.object(app, "manual_node") as switch:
            app._remember_table_press(point)
            app.manual(point)
            switch.assert_not_called()
            app._remember_table_press(point)
            app.manual(point)
            switch.assert_called_once_with("C")

    def test_card_menu_loses_action_on_filtered_or_replaced_rows_with_feedback(self):
        grid = self.app.card_grid
        rows = self._card_rows(2)
        grid.set_items(rows, context="same")
        grid._menu_node = rows[1][0]
        with patch.object(grid, "_on_switch") as switch:
            grid.set_items(rows[:1], context="same")
            grid._menu_switch()
            switch.assert_not_called()
            self.assertIn("重新选择", self.app.status.get())
        grid._menu_node = rows[0][0]
        grid.set_items(rows, context="changed")
        with patch.object(grid, "_on_copy") as copy:
            grid._menu_copy()
            copy.assert_not_called()
            self.assertIn("重新选择", self.app.status.get())

    def test_hidden_table_menu_cannot_switch_a_filtered_row(self):
        app = self.app
        rows = self._card_rows(3)
        app.update_node_table(rows)
        app._table_menu_node = rows[-1][0]
        app.update_node_table(rows[:1])
        self.assertIsNone(app._table_menu_node)
        with patch.object(app, "manual_node") as switch:
            app.table_menu.invoke(0)
            switch.assert_not_called()
        self.assertIn("重新选择", app.status.get())

    def test_feedback_export_and_copy_keep_counts_but_remove_private_route_names(self):
        app = self.app
        settings = replace(app.s, secret="1", domestic_probe_domains=(),
                           route_bindings={**app.s.route_bindings, "claude": "客户甲专线"})
        app.s = settings
        api = Mock()
        live = example_data()
        live.pop("Claude 出站")
        live["客户甲专线"] = selector("我的线路 · 真名 123")
        live["我的线路 · 真名 123"] = {"type": "Vless", "udp": False}
        api.proxies.return_value = live
        api.configs.return_value = {"mode": "rule", "external-controller": "203.0.113.55:9090"}
        api.rules.return_value = standard_rules(settings)
        api.delay.return_value = 112
        api.service_probe.return_value = monitor.ServiceProbe(401, 0, {}, {})
        report = diagnostics.run_diagnostics(settings, controller=lambda _: api, windows_proxy=lambda: {},
                                             port_open=lambda _: True, log_path=Path("mock-missing.log"))
        self.assertIn("我的线路", report.summary())
        app.show_diagnostics(report)
        with patch.object(app.root, "clipboard_clear"), patch.object(app.root, "clipboard_append") as copied:
            app.copy_diagnostics()
        payload = diagnostics.diagnostic_export_payload(report, settings)
        for text in (copied.call_args.args[0], json.dumps(payload, ensure_ascii=False)):
            self.assertNotIn("客户甲", text)
            self.assertNotIn("我的线路", text)
            self.assertNotIn("真名", text)
            self.assertNotIn("203.0.113", text)
            self.assertIn("401", text)
            self.assertIn("112 ms", text)
            self.assertIn("候选", text)
        self.assertIn("service.permission", {entry["code"] for entry in payload["findings"]})
        self.assertEqual(payload["route_bindings"]["domestic"], "DIRECT")
        self.assertNotEqual(payload["route_bindings"]["claude"], settings.route_bindings["claude"])

    def test_diagnostic_alias_masks_credentials_ipv6_and_cookie_fields(self):
        text = diagnostics.redact_text(
            "HTTP 401 2026-12-13 01:23:45 192.0.2.44 [2001:db8::a]:7890 "
            "user@customer.example\nCookie: session=one; second=two\nsecret=1\nToken: top-key", "1")
        self.assertIn("HTTP 401", text)
        self.assertIn("01:23:45", text)
        for forbidden in ("192.0.2", "db8", "user@", "session=one", "second=two", "secret=1", "top-key"):
            self.assertNotIn(forbidden, text)

    def test_cooldown_lifecycle_survives_disk_failure_and_is_not_extended_by_redisplay(self):
        app = self.app
        report = diagnostics.DiagnosticReport(datetime.now(), (
            diagnostics.Finding("Claude", "warning", "请等候", "claude", "service.rate_limit",
                                retry_after=118, cooldown_kind="rate_limit"),))
        original = self.file.read_bytes()
        with patch("main.write_config_json", side_effect=OSError("disk full")):
            app.show_diagnostics(report)
        self.assertGreater(monitor.route_cooldown_remaining(app.s, "claude"), 110)
        self.assertNotIn("Claude 出站", app.managed_group_names(app.data))
        self.assertEqual(self.file.read_bytes(), original)
        self.assertIn("本次运行", app.diagnostic_text.get("1.0", "end"))
        deadline = app.s.route_cooldowns["claude"]
        app.show_diagnostics(app.diagnostic_report)
        self.assertEqual(app.s.route_cooldowns["claude"], deadline)
        self.assertTrue(app.save(paused=True))
        self.assertEqual(config_store.decode_config(self.file.read_bytes()).route_cooldowns["claude"], deadline)

    def test_cooldown_recheck_explains_reason_without_extending_or_probing(self):
        app = self.app
        s = replace(app.s, route_cooldowns={"claude": time.time() + 555, "claude:kind": "spend_cap"},
                    domestic_probe_domains=())
        api = Mock()
        api.proxies.return_value = example_data()
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(s)
        api.delay.return_value = 11
        api.service_probe.return_value = monitor.ServiceProbe(200, 51, {}, {})
        report = diagnostics.run_diagnostics(s, controller=lambda _: api, windows_proxy=lambda: {},
                                             port_open=lambda _: True, log_path=Path("mock-missing.log"))
        paused = [f for f in report.findings if f.code == "service.cooldown" and f.action == "claude"]
        self.assertEqual(len(paused), 2)
        for item in paused:
            self.assertIn("支出上限", item.detail)
            self.assertGreater(item.retry_after, 500)
            self.assertEqual(item.cooldown_kind, "spend_cap")
        self.assertFalse(any(call.args[0] == "日本 2" for call in api.service_probe.call_args_list))

    def test_export_refuses_active_files_backup_and_quality_store(self):
        app = self.app
        app.show_diagnostics(diagnostics.error_report("check"))
        for path in (self.file, self.file.with_suffix(".backup.json"),
                     self.file.with_name("quality_history.json")):
            for method in (app.export_diagnostics, app.export_log, app.backup_config):
                with self.subTest(path=path.name, method=method.__name__):
                    if path == self.file:
                        # Keep the form and on-disk settings identical.
                        config_store.write_config_json(self.file, app.s)
                    elif not path.exists():
                        path.write_bytes(b'{"existing":true}')
                    original = path.read_bytes()
                    with patch("main.filedialog.asksaveasfilename", return_value=str(path)):
                        method()
                    self.assertEqual(path.read_bytes(), original)
                    self.assertIn("其他文件", app.status.get())

    def test_export_dialog_invalidation_preserves_existing_file(self):
        app = self.app
        app.show_diagnostics(diagnostics.error_report("old"))
        path = self.directory / "old-export.json"
        path.write_bytes(b"existing")

        def choose(**kwargs):
            app._invalidate_evidence("changed during file picker")
            return str(path)

        with patch("main.filedialog.asksaveasfilename", side_effect=choose):
            app.export_diagnostics()
        self.assertEqual(path.read_bytes(), b"existing")
        self.assertIn("重新自查", app.status.get())

    def test_export_interruption_preserves_existing_file(self):
        app = self.app
        app.show_diagnostics(diagnostics.error_report("test"))
        path = self.directory / "interrupted.json"
        path.write_bytes(b"existing")
        with patch("main.filedialog.asksaveasfilename", return_value=str(path)), \
                patch("os.replace", side_effect=PermissionError("test")):
            app.export_diagnostics()
        self.assertEqual(path.read_bytes(), b"existing")
        self.assertIn("失败", app.status.get())
        self.assertFalse(list(path.parent.glob(f".{path.name}.*.tmp")))

    def test_diagnostics_clipboard_busy_has_visible_retry_guidance(self):
        app = self.app
        app.show_diagnostics(diagnostics.error_report("test"))
        with patch.object(app.root, "clipboard_clear", side_effect=tk.TclError("busy")):
            app.copy_diagnostics()
        self.assertIn("剪贴板", app.status.get())
        self.assertIn("重试", app.status.get())

    def test_group_retry_survives_subscription_refresh_and_manual_timing_save(self):
        app = self.app
        group = app.s.group
        result = monitor.GroupCheckResult(group, app.current, {}, None, "控制器限流", 245)
        before = time.monotonic()
        app.accept(("multi_result", app.generation, example_data(), {group: result}))
        app.apply_node_snapshot({**example_data(), "新增": {"type": "Vless"}})
        self.assertNotIn(group, app.due_groups())
        app.group_timing_vars["interval"].set("1")
        self.assertTrue(app.save_group_timing())
        with patch("main.time.monotonic", return_value=before + 10):
            self.assertNotIn(group, app.due_groups())
            app._refresh_countdown(before + 10)
            self.assertIn("重试", app.countdown.get())
        with patch("main.time.monotonic", return_value=before + 300):
            self.assertIn(group, app.due_groups())

    def test_probe_retry_skips_early_f5_for_limited_group_only(self):
        app = self.app
        g = app.s.group
        result = monitor.GroupCheckResult(g, app.current, {}, None, "控制器限流", 220)
        app.accept(("multi_result", app.generation, example_data(), {g: result}))
        main.Controller.return_value.proxies.return_value = example_data()
        with patch("main.check_groups", return_value={}) as probe, \
                patch("main.probe_domains", return_value={}), patch("main.threading.Thread", immediate_thread):
            app.launch_multi(allow_switch=False)
            self.drain_events()
        selected = probe.call_args.args[1]
        self.assertNotIn(g, selected)
        self.assertIn("Antigravity 出站", selected)
        self.assertIn("重试", app.status.get())

    def test_multi_snapshot_never_applies_latency_of_replaced_endpoint(self):
        app = self.app
        g, other = app.s.group, app.s.route_bindings["google"]
        before = example_data()
        after = deepcopy(before)
        after["日本 1"]["server"] = "remote-replacement.invalid"
        results = {g: monitor.GroupCheckResult(g, app.current, {app.current: 11}, None, ""),
                   other: monitor.GroupCheckResult(other, "日本 0", {"日本 0": 77}, None, "")}
        main.Controller.return_value.proxies.side_effect = [before, after]
        app.domestic_next_due = time.monotonic() + 100
        with patch("main.check_groups", return_value=results), patch("main.threading.Thread", immediate_thread):
            app.launch_multi(groups=(g, other))
            self.drain_events()
        self.assertNotIn("日本 1", app.values)
        self.assertEqual(app.hero_delay_var.get(), "—")
        self.assertEqual(app.route_results[other].values["日本 0"], 77)
        self.assertEqual(app.data["日本 1"]["server"], "remote-replacement.invalid")
        self.assertTrue(any("变化" in row[-1] for row, _ in app.logs))

    def test_unavailable_controller_keeps_primary_error_and_recovers_route_caption(self):
        app = self.app
        app.select_page(2, settings_section="routes")
        snapshot = dict(app.data)
        self.assertTrue(snapshot)
        app.accept(("error", app.generation, "offline"))
        self.assertIn("尚未同步", app._policy_caption.cget("text"))
        self.assertNotIn("刷新后重试", app.other_route_hint.get())
        primary = app.status.get()
        app.accept(("domestic_error", app.generation, 15))
        self.assertEqual(app.status.get(), primary)
        self.assertGreater(app.domestic_retry_until, time.monotonic())
        app.apply_node_snapshot(snapshot, quiet=True)
        self.assertNotIn("尚未同步", app._policy_caption.cget("text"))
        self.assertFalse(app.connection_stale)

    def test_domestic_worker_failure_does_not_disconnect_the_controller(self):
        app = self.app
        app.summary.set("已连接")
        with patch("main.probe_domains", side_effect=OSError("failure")), \
                patch("main.threading.Thread", immediate_thread):
            app.launch_multi(probe_all=False, groups=())
            self.drain_events()
        self.assertFalse(app.connection_stale)
        self.assertEqual(app.summary.get(), "已连接")
        self.assertGreater(app.domestic_next_due, time.monotonic() + 55)
        self.assertIn("重试", app.status.get())
        self.assertNotIn("其他策略组继续监控", app.status.get())
        self.assertFalse(app.busy)

    def test_runtime_confirmation_does_not_apply_to_a_different_connection(self):
        app = self.app
        app.apply_runtime({"mode": "rule", "tun": {"enable": False}}, {})

        def changed(*args, **kwargs):
            app.s = replace(app.s, api="http://127.0.0.1:12000")
            return True

        main.messagebox.askyesno.side_effect = changed
        with patch("main.threading.Thread", immediate_thread):
            app.set_core_mode("global")
        main.Controller.assert_not_called()
        self.assertFalse(app.runtime_busy)
        self.assertIn("变化", app.status.get())

    def test_restore_confirmation_cannot_discard_a_newer_committed_change(self):
        app = self.app
        source = self.directory / "stale-settings.json"
        source.write_bytes(b'{"group":"New"}')

        def changed(*args, **kwargs):
            self.assertTrue(app.save(paused=True))
            return True

        main.messagebox.askyesno.side_effect = changed
        with patch("main.filedialog.askopenfilename", return_value=str(source)), \
                patch("main.install_backup", return_value=self.file) as install:
            app.restore_config()
        install.assert_not_called()
        self.assertTrue(app.s.paused)
        self.assertIn("变化", app.status.get())

    def test_override_confirmation_does_not_accept_stale_domain_inputs_or_binding(self):
        app = self.app

        def changed(*args, **kwargs):
            app.codex_domains_var.set("other.test")
            return True

        main.messagebox.askyesno.side_effect = changed
        with patch("main.threading.Thread") as thread, patch("main.stop_flclash") as stop:
            app.configure_override()
            thread.assert_not_called()
            stop.assert_not_called()
        self.assertIsNone(app.override_cancel)
        self.assertIn("变化", app.status.get())

    def test_switching_pages_hiding_and_rebinding_remask_secret(self):
        app = self.app
        for operation in ("page", "hide", "bind"):
            app.select_page(2)
            app.reveal.set(True)
            app.secret_entry.configure(show="")
            app.reveal_btn.set_text("隐藏")
            if operation == "page":
                app.select_page(0)
            elif operation == "hide":
                with patch.object(app.root, "withdraw"):
                    app.hide()
            else:
                app.accept(("auto_bound", app.generation, app.s.api, "new-fixture", "demo", example_data(), False))
            self.assertFalse(app.reveal.get(), operation)
            self.assertTrue(app.secret_entry.cget("show"), operation)

    def test_bind_reply_preserves_unsaved_nonconnection_preferences(self):
        app = self.app
        app.fields["url"].set("https://mock.invalid/new")
        app.fields["update_repo"].set("fixture/test")
        app.accept(("auto_bound", app.generation, app.s.api, "new-fixture", "demo", example_data(), False))
        self.assertEqual(app.s.url, "https://mock.invalid/new")
        self.assertEqual(app.s.update_repo, "fixture/test")
        self.assertFalse(app.dirty)
        self.assertIsNone(app.form_timer)

    def test_late_autobind_preserves_new_address_edited_while_searching(self):
        app = self.app
        before = app.s
        main.Controller.return_value.proxies.return_value = example_data()
        with patch("main.discover_controller", return_value=("http://127.0.0.1:9020", "demo", "fixture")), \
                patch("main.threading.Thread", immediate_thread):
            App.launch(app, "auto_bind", False)
            app.fields["api"].set("http://127.0.0.1:9021")
            self.drain_events()
        self.assertEqual(app.fields["api"].get(), "http://127.0.0.1:9021")
        self.assertEqual(app.s, before)
        self.assertTrue(app.dirty)
        self.assertIn("修改", app.status.get())
        self.assertTrue(app.commit_form())

    def test_pending_domain_draft_does_not_silently_disappear_on_exit(self):
        app = self.app
        app.codex_domains_var.set("draft.invalid")
        main.messagebox.askyesno.return_value = False
        with patch.object(app.root, "destroy") as destroy, patch.object(app, "_release_variable_traces"), \
                patch.object(app, "save_quality_history"):
            app.exit_app()
            destroy.assert_not_called()
        self.assertEqual(app.codex_domains_var.get(), "draft.invalid")
        self.assertNotIn("draft.invalid", app.s.codex_domains)
        self.assertFalse(app.closing)
        self.assertIn("域名", main.messagebox.askyesno.call_args.args[1])

    def test_manual_noop_resyncs_pin_after_external_change_without_a_second_put(self):
        app = self.app
        group = app.s.group
        app.ensure_route_policies(tuple(app.data))
        app.save(group_policies={**app.s.group_policies, group: {
            **group_policy(app.s, group), "pinned_node": "日本 1", "regions": ["日本"]}})
        data = example_data()
        data[group] = selector("日本 3", "日本 1")
        app.apply_node_snapshot(data)
        api = main.Controller.return_value
        api.proxies.return_value = data
        with patch("main.threading.Thread", immediate_thread):
            App.launch(app, "manual", "日本 3")
            self.drain_events()
        api.switch.assert_not_called()
        self.assertEqual(group_policy(app.s, group)["pinned_node"], "日本 3")
        self.assertIn("锁定", app.status.get())
        self.assertIn("日本 3", app.status.get())

    def test_manual_disappeared_selector_never_presents_success(self):
        app = self.app
        api = main.Controller.return_value
        api.proxies.return_value = {k: v for k, v in example_data().items() if k != app.s.group}
        with patch("main.threading.Thread", immediate_thread):
            App.launch(app, "manual", "日本 1")
            self.drain_events()
        api.switch.assert_not_called()
        self.assertNotEqual(app.rail_state_var.get(), "已同步")
        self.assertIn("不可用", app.status.get())
        self.assertLess(app.next_node_sync, time.monotonic() + 2)

    def test_rate_limited_domestic_result_respects_controller_backoff_even_after_f5(self):
        app = self.app
        main.Controller.return_value.proxies.return_value = example_data()
        with patch("main.check_groups", return_value={}), patch("main.threading.Thread", immediate_thread), \
                patch("main.probe_domains", side_effect=monitor.ProbeUnavailable("限流", 307)) as probe:
            app.launch_multi(probe_all=False, groups=())
            self.drain_events()
            self.assertGreater(app.domestic_next_due, time.monotonic() + 302)
            self.assertIn("307", app.status.get())
            app.launch_multi(allow_switch=False)
            self.drain_events()
        probe.assert_called_once()
        self.assertFalse(app.connection_stale)

    def test_quality_waits_for_limited_groups_without_blocking_other_monitoring(self):
        app = self.app
        app.group_retry_until[app.s.group] = time.monotonic() + 150
        with patch("main.threading.Thread", immediate_thread), patch("main.probe_shard") as probe:
            app.launch_quality_evaluation()
        probe.assert_not_called()
        self.assertTrue(app.quality_pending)
        self.assertGreater(app.quality_next_due, time.monotonic() + 145)
        self.assertFalse(app.busy)
        self.assertIn("Antigravity 出站", app.due_groups())
        self.assertIn("重试", app.status.get())

    def test_control_release_outside_cancels_and_keyboard_actions_are_available(self):
        clicked = Mock()
        value = tk.BooleanVar(master=self.root)
        button = ui_kit.PillButton(self.root, text="操作", command=clicked)
        chip = ui_kit.FilterChip(self.root, "测试", command=clicked)
        toggle = ui_kit.ToggleSwitch(self.root, value, command=clicked)
        for widget in (button, chip, toggle):
            self.addCleanup(widget.destroy)
        outside = SimpleNamespace(x_root=-100, y_root=-100, num=1)
        button._on_press()
        button._on_leave()
        button._on_click(outside)
        chip._on_click(outside)
        toggle._toggle(outside)
        clicked.assert_not_called()
        self.assertFalse(value.get())
        for widget in (button, chip, toggle, self.app.nav_items[0]):
            self.assertTrue(widget.bind("<space>"))
            self.assertTrue(widget.bind("<Return>"))
        button._on_click()
        chip._on_click()
        toggle._toggle()
        self.assertEqual(clicked.call_count, 3)
        self.assertTrue(value.get())

    def test_reversing_animation_uses_last_displayed_frame_and_skips_late_frames(self):
        var = tk.BooleanVar(self.root)
        toggle = ui_kit.ToggleSwitch(self.root, var)
        self.addCleanup(toggle.destroy)
        toggle.set_animation_enabled(True)
        now = [10.]
        callbacks = {}
        def schedule(ms, fn):
            self.assertIn(ms, range(1, 18))
            token = object()
            callbacks[token] = fn
            return token
        with patch.object(toggle, "winfo_viewable", return_value=True), \
                patch.object(toggle, "after", side_effect=schedule), \
                patch.object(toggle, "after_cancel", side_effect=callbacks.pop), \
                patch("ui_kit.MotionClock._now", side_effect=lambda: now[0]):
            toggle._toggle()
            ids = toggle.find_all()
            now[0] += .055
            callbacks.pop(toggle._animation_job)()
            at = toggle._current
            self.assertTrue(0 < at < 1)
            toggle._toggle()
            self.assertAlmostEqual(toggle._current, at)
            self.assertEqual(len(callbacks), 1)
            now[0] += .4
            callbacks.pop(toggle._animation_job)()
            self.assertEqual(toggle._current, 0.)
            self.assertFalse(var.get() or callbacks or toggle._animating)
            self.assertEqual(toggle.find_all(), ids)
            toggle._toggle()
            toggle.set_animation_enabled(False)
            self.assertEqual(toggle._current, 1.)
            self.assertFalse(callbacks)

    def test_system_motion_change_reaches_detail_tabs_and_dashboard_without_theme_change(self):
        app = self.app
        app.s = replace(app.s, theme_mode="light", reduce_motion=False)
        controls = (app.observation.tabs, app.observation.source_tabs, app.observation.back,
                    app.observation.share, app.nav_items[0], app.mode_seg)
        with patch.object(app.root, "after"), \
                patch("main.system_animations_enabled", side_effect=[True, False, True]):
            for expected in (True, False, True):
                app.sync_system_theme()
                self.assertEqual(app.home.surface._animate, expected)
                self.assertTrue(all(c._animation_enabled == expected for c in controls))
            app.s = replace(app.s, reduce_motion=True)
            app.sync_system_theme()
            self.assertFalse(any(c._animation_enabled for c in controls))
            self.assertFalse(app.home.surface._animate)

    def test_segmented_transition_theme_and_chip_width_remain_stable(self):
        seg = ui_kit.SegmentedControl(self.root, (("a", "手动"), ("b", "自动切换")), value="a")
        self.addCleanup(seg.destroy)
        chip = ui_kit.FilterChip(self.root, "日本")
        self.addCleanup(chip.destroy)
        self.root.update_idletasks()
        rest = chip.winfo_reqwidth()
        chip.set_selected(True)
        self.root.update_idletasks()
        self.assertLessEqual(abs(chip.winfo_reqwidth()-rest), 1)
        self.assertIn("✓", chip.label.cget("text"))
        seg.set_animation_enabled(True)
        with patch.object(seg, "winfo_viewable", return_value=True):
            seg.set("b")
            self.assertTrue(seg._animating)
            seg.apply_theme(ui_kit.THEMES["light"])
            self.assertIsNone(seg._animation_job)
            self.assertEqual(seg._current, 1.)
            self.assertEqual(seg.coords(seg._slider)[0], seg._metrics[1][0])
            seg._move(1)
            self.assertEqual(seg.get(), "a")
            seg._stop_animation()
            self.assertEqual(seg.coords(seg._slider)[0], seg._metrics[0][0])
            seg.set("")
            self.assertIsNone(seg._slider)

    def test_grid_hover_changes_no_more_than_two_faces_and_never_rebuilds_list(self):
        grid = self.app.card_grid
        grid.set_items(self._card_rows(5000), context="hover-5000")
        with patch.object(grid.canvas, "winfo_width", return_value=1080), \
                patch.object(grid.canvas, "winfo_height", return_value=510), \
                patch.object(grid.canvas, "winfo_viewable", return_value=True), \
                patch.object(grid, "_scale", 1.):
            grid._apply_resize()
            self.root.update_idletasks()
            grid.set_animation_enabled(False)
            self.addCleanup(grid.set_animation_enabled, self.app.animations_enabled)
            first = grid.canvas.find_all()
            images = dict(grid.canvas._pixels)
            with patch.object(grid, "_schedule_redraw") as redraw:
                for column in (0, 1, 2, 1):
                    grid._on_motion(SimpleNamespace(x=25+column*360, y=20))
                    self.assertEqual(grid._hover, column)
                    self.assertEqual(sum(value is not images[key] for key, value in grid.canvas._pixels.items()), 1)
                    self.assertEqual(first, grid.canvas.find_all())
                grid._on_leave()
                self.assertEqual(images, grid.canvas._pixels)
                redraw.assert_not_called()

    def test_home_hover_and_press_update_live_parts_without_repainting_the_page(self):
        app = self.app
        app.s.group_policies["Codex 出站"] = {"auto_switch_enabled": True}
        app.select_page(5)
        app._refresh_home()
        home = app.home.surface
        home._unmap(None)
        home.paint(round(912*home.scale), 640)
        def event(key):
            x, y, r, b = home.hits[key]
            return SimpleNamespace(x=(x+r)*home.scale/2, y=(y+b)*home.scale/2)
        original = home.find_all()
        with patch.object(home, "_schedule_paint") as paint, patch.object(home, "focus_set"), \
                patch.object(home, "activate") as activate:
            home._motion(event("pause"))
            self.assertEqual(home.itemcget("switch-label", "text"), "暂停各组")
            home._motion(event("details"))
            self.assertNotEqual(home.itemcget("switch-label", "text"), "暂停各组")
            button = home._faces["quick"][0]
            normal = home._pixels[button]
            home._motion(event("quick"))
            hovered = home._pixels[button]
            self.assertIsNot(hovered, normal)
            home._press(event("quick"))
            self.assertIsNot(hovered, home._pixels[button])
            home._motion(event("pick/muse"))
            home._release(event("pick/muse"))
            activate.assert_not_called()
            home._leave(None)
            self.assertIs(normal, home._pixels[button])
            self.assertEqual(home.find_all(), original)
            paint.assert_not_called()

    def test_large_composite_face_recolors_below_text_without_leaking_items(self):
        canvas = ui_kit.SoftCanvas(self.root)
        self.addCleanup(canvas.destroy)
        colors = ("#eeeeee", "#445566")
        canvas.face("large", (1, 1, 602, 580), 22, colors)
        caption = canvas.create_text(109, 66, text="顶部文字")
        count = len(canvas.find_all())
        self.assertIsNone(canvas._faces["large"][0])
        for index in range(10):
            state = index % 2
            self.assertTrue(canvas.restyle("large", state))
            self.assertEqual(len(canvas.find_all()), count)
            self.assertEqual(canvas.find_all()[-1], caption)
            self.assertEqual(canvas.itemcget(canvas.find_all()[0], "fill"), colors[state])
            self.assertEqual(len(canvas._pixels), 4)
        canvas.face("large", (1, 1, 180, 42), 12, colors)
        self.assertEqual(len(canvas.find_all()), 2)
        self.assertEqual(len(canvas._pixels), 1)
        canvas.delete("all")
        self.assertFalse(canvas._faces or canvas._pixels)

    def test_segment_resize_burst_only_uses_latest_geometry_and_preserves_text_items(self):
        control = ui_kit.SegmentedControl(self.root, (("a", "手动"), ("b", "自动切换")), value="a")
        self.addCleanup(control.destroy)
        old = control.find_all()
        with patch.object(control, "winfo_viewable", return_value=True), \
                patch.object(control, "_draw", wraps=control._draw) as draw:
            for w in range(454, 554):
                control._queue_layout(SimpleNamespace(width=w))
            self.root.update_idletasks()
            self.assertEqual(control._actual, 553)
            draw.assert_called_once()
            self.assertEqual(old, control.find_all())
            self.assertEqual(sum(control._metrics[-1]), 553-control._inset)
            control._queue_layout(SimpleNamespace(width=553))
            self.assertIsNone(control._layout_job)
            control.set("")
            control.set("a")
            self.assertLess(control.find_all().index(control._slider), control.find_all().index(control._labels[0]))

    def test_route_hover_and_unmap_keep_status_and_cancel_motion(self):
        card = ui_kit.RouteStatusCard(self.root, "claude", "Claude", command=Mock())
        self.addCleanup(card.destroy)
        card.set_animation_enabled(True)
        card.apply_theme(ui_kit.THEMES["light"])
        card.set_state(status="等待重试", node="日本 A")
        card.paint(round(242*card.scale), round(97*card.scale))
        ids = card.find_all()
        with patch.object(card, "winfo_viewable", return_value=True):
            card._enter()
            self.assertTrue(card._animating)
            card._stop_animation()
            self.assertEqual(card._current, card._tones())
            self.assertIsNone(card._animation_job)
            self.assertEqual(ids, card.find_all())
            self.assertEqual(card._status, "等待重试")
            card._leave()
            card.apply_theme(ui_kit.THEMES["dark"])
            self.assertIsNone(card._animation_job)
            self.assertEqual(card._current, card._tones())
            self.assertEqual(ids, card.find_all())

    def test_home_mouse_to_keyboard_and_small_reveal_does_not_scroll_past_controls(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        home.paint(round(418*home.scale), 670)
        def target(k):
            a,b,c,d = home.hits[k]
            return SimpleNamespace(x=(a+c)*home.scale/2, y=(b+d)*home.scale/2)
        initial = home.expanded
        with patch.object(home, "focus_set"):
            home._press(target("details"))
            home._release(target("details"))
            self.assertNotEqual(home.expanded, initial)
            self.assertEqual(home.focus_key, "details")
            home._key(SimpleNamespace(keysym="Return", state=0))
            self.assertEqual(home.expanded, initial)
        home.expanded = True
        home.tools = True
        home.paint(round(418*home.scale), 670)
        view = Mock()
        view.canvasy.return_value = 0.
        view.winfo_height.return_value = round(185*home.scale)
        with patch.object(home, "view", view), patch.object(home, "winfo_ismapped", return_value=True):
            home._reveal = "controls"
            home._reveal_details()
            pos = view.yview_moveto.call_args.args[0]*int(home.cget("height"))/home.scale
            top, bottom = home._sections["controls"]
            self.assertGreaterEqual(top, pos)
            self.assertLessEqual(bottom, pos+185)
            view.canvasy.return_value = pos*home.scale
            home._reveal = "controls"
            home._reveal_details()
            view.yview_moveto.assert_called_once()
        home.focus_key = tuple(home.hits)[-1]
        self.assertIsNone(home._key(SimpleNamespace(keysym="Tab", state=0)))
        home.focus_key = tuple(home.hits)[0]
        self.assertIsNone(home._key(SimpleNamespace(keysym="Tab", state=1)))

    def test_press_after_model_change_before_paint_never_locks_a_new_exit(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        home.activate("controls")
        home.paint(round(870*home.scale), 800)
        x,y,r,b = home.hits["lock"]
        event = SimpleNamespace(x=(x+r)*home.scale/2, y=(y+b)*home.scale/2)
        with patch.object(home, "focus_set"), patch.object(app, "toggle_route_node_lock") as lock:
            newer = deepcopy(app.data)
            newer["Claude 出站"] = selector("日本 4", "日本 2")
            app.apply_node_snapshot(newer)
            home._press(event)
            home._release(event)
            lock.assert_not_called()
            home.paint(round(870*home.scale), 800)
            home._press(event)
            app._refresh_home()
            home._release(event)
            lock.assert_called_once_with("claude")

    def test_home_retest_event_remembers_its_original_group_after_view_changes(self):
        app = self.app
        app.select_page(5)
        group = app.s.route_bindings["codex"]
        sample = monitor.GroupCheckResult(group, "日本 1", {"日本 1": 71}, None, "")
        app.home.surface.activate("pick/muse")
        app.accept(("multi_result", app.generation, app.data, {group: sample}, "", False, 0, 0, "codex"))
        self.assertIn("Codex", app.status.get())
        self.assertIn("71 ms", app.status.get())
        self.assertNotIn("Muse", app.status.get())
        self.assertEqual(app.home.surface.slot, "muse")

    def test_rejected_toggle_does_not_animate_to_an_uncommitted_state(self):
        value = tk.BooleanVar(master=self.root)
        toggle = ui_kit.ToggleSwitch(self.root, value, command=lambda: value.set(False))
        self.addCleanup(toggle.destroy)
        toggle.set_animation_enabled(True)
        with patch.object(toggle, "winfo_viewable", return_value=True), patch.object(toggle, "after") as schedule:
            toggle._toggle()
            self.assertFalse(value.get())
            self.assertFalse(toggle._animating)
            schedule.assert_not_called()

    def test_switch_animation_stops_on_external_refresh_or_disable(self):
        value = tk.BooleanVar(master=self.root)
        toggle = ui_kit.ToggleSwitch(self.root, value)
        self.addCleanup(toggle.destroy)
        toggle.set_animation_enabled(True)
        with patch.object(toggle, "winfo_viewable", return_value=True):
            toggle._toggle()
            self.assertTrue(toggle._animating)
            value.set(False)
            self.assertFalse(toggle._animating)
            self.assertIsNone(toggle._animation_job)
            toggle._toggle()
            toggle.set_enabled(False)
            self.assertFalse(toggle._animating)
            self.assertIsNone(toggle._animation_job)

    def test_diagnostic_preempts_bulk_read_only_quality_scan_and_ignores_stale_reply(self):
        app = self.app
        app.busy, app.last_launch_kind = True, "quality"
        token = app.cancel
        old = app.active_worker_generation = app.generation
        result = diagnostics.error_report("已完成本轮检查")
        with patch.object(app.root, "deiconify"), patch.object(app.root, "lift"), \
                patch("main.threading.Thread", immediate_thread), \
                patch("main.run_diagnostics", return_value=result) as run:
            app.start_diagnostics()
            app.start_diagnostics()
            self.drain_events()
            run.assert_called_once()
        self.assertTrue(token.is_set())
        self.assertTrue(app.quality_pending)
        self.assertFalse(app.diagnostic_busy or app.diagnostic_waiting)
        self.assertIs(app.diagnostic_report, result)
        app.accept(("quality_changed", old, {}))
        app.accept(("done", old))
        self.assertTrue(app.data)
        self.assertIs(app.diagnostic_report, result)

    def test_diagnostic_queued_behind_a_write_does_not_force_window_back_open(self):
        app = self.app
        app.busy, app.last_launch_kind = True, "manual"
        old = app.active_worker_generation = app.generation
        with patch.object(app.root, "deiconify") as show, patch.object(app.root, "lift") as lift, \
                patch("main.threading.Thread", immediate_thread), \
                patch("main.run_diagnostics", return_value=diagnostics.error_report("done")) as run:
            app.start_diagnostics()
            self.assertTrue(app.diagnostic_waiting)
            self.assertIn("等待", app.diagnostic_title.get())
            app.accept(("done", old))
            self.drain_events()
            run.assert_called_once()
            show.assert_called_once()
            lift.assert_called_once()
        self.assertFalse(app.diagnostic_waiting or app.diagnostic_busy)

    def test_automatic_update_notice_is_quiet_and_manual_check_is_explicit(self):
        app = self.app
        version = "v4.7.5"
        name = "FlClashMonitor-Portable-v4.7.5.exe"
        url = f"https://github.com/{app.s.update_repo}/releases/download/{version}/{name}"
        info = monitor.UpdateInfo("4.7.5", version, "sample", name, url, "", False, "a" * 64)
        with patch.object(app.root, "deiconify") as show, patch.object(app.root, "lift"), \
                patch.object(app, "start_upgrade") as start, patch("main.threading.Thread", immediate_thread), \
                patch("main.check_github_update", return_value=info) as check:
            app.check_updates(manual=False)
            self.assertTrue(check.call_args.kwargs["notice_only"])
            self.drain_events()
            self.assertFalse(app.updating)
            start.assert_not_called()
            show.assert_not_called()
            main.messagebox.askyesno.assert_not_called()
            self.assertIn(version, app.update_btn.label.cget("text"))
            main.messagebox.askyesno.return_value = False
            app.check_updates(manual=True)
            self.assertFalse(check.call_args.kwargs["notice_only"])
            self.drain_events()
            start.assert_not_called()
            main.messagebox.askyesno.assert_called_once()
            self.assertFalse(app.update_btn._disabled)
            app._handle_event(("update_checked", True, None, "", app.s.update_repo))
            self.assertNotIn(version, app.update_btn.label.cget("text"))

    def test_github_switch_reads_quota_saves_only_the_preference_and_can_be_disabled(self):
        app = self.app
        self.assertFalse(app.github_enabled.get())
        self.assertFalse(app.github_refresh.winfo_manager())
        generation = app.generation
        state = main.AccountState("ok", 4731, 5000, int(time.time()) + 600)
        with patch("main.github_account", return_value=(state, None)) as query, \
                patch("main.threading.Thread", immediate_thread), patch.object(app, "open_releases") as browser:
            app.github_switch._toggle()
            self.assertTrue(app.s.use_github_cli and app.github_enabled.get())
            self.assertTrue(app.github_refresh._disabled)
            self.assertIn("正在", app.github_status.get())
            app.refresh_github_account()
            self.drain_events()
            self.assertTrue(app.github_refresh.winfo_manager())
            self.assertFalse(app.github_refresh._disabled)
            self.assertIn("4,731 / 5,000", app.github_status.get())
            self.assertIn("重置", app.github_status.get())
            data = json.loads(self.file.read_text("utf8"))
            self.assertIs(data["use_github_cli"], True)
            self.assertNotIn("4731", str(data))
            app.select_page(2)
            query.assert_called_once()
            app._github_checked_at = 0.0
            app.select_page(2, settings_section="connect")
            app.settings_tabs._select("routes")
            self.drain_events()
            query.assert_called_once()
            app.settings_tabs._select("update")
            self.drain_events()
            self.assertEqual(query.call_count, 2)
            app.github_switch._toggle()
            app.refresh_github_account()
            self.assertFalse(app.s.use_github_cli or app.github_refresh.winfo_manager())
            self.assertIn("免登录", app.github_status.get())
            self.assertEqual(query.call_count, 2)
            self.assertIs(json.loads(self.file.read_text("utf8"))["use_github_cli"], False)
            self.assertEqual(app.generation, generation)
            browser.assert_not_called()

    def test_github_failed_save_does_not_provoke_account_access(self):
        app = self.app
        with patch("main.write_config_json", side_effect=PermissionError), patch("main.github_account") as query:
            app.github_switch._toggle()
            self.assertFalse(app.s.use_github_cli or app.github_enabled.get())
            self.assertFalse(app.github_refresh.winfo_manager())
            self.assertIn("未保存", app.status.get())
            query.assert_not_called()

    def test_stale_github_reply_cannot_reenable_account_or_open_confirmation(self):
        app = self.app
        state = main.AccountState("ok", 3727, 5000, int(time.time()) + 3600)
        with patch("main.threading.Thread", immediate_thread), \
                patch("main.github_account", return_value=(state, None)), \
                patch("main.check_github_update", return_value=None) as check:
            app.github_switch._toggle()
            first = app._github_seq
            app.check_updates(manual=True)
            self.assertTrue(check.call_args.kwargs["use_github_cli"])
            self.assertGreater(app._github_seq, first)
            app.github_switch._toggle()
            self.drain_events()
            self.assertFalse(app.updating or app.update_btn._disabled or app.github_enabled.get())
            self.assertNotIn("3,727", app.github_status.get())
            self.assertIn("已忽略", app.status.get())
            main.messagebox.showinfo.assert_not_called()
            main.messagebox.askyesno.assert_not_called()

    def test_github_account_fallback_and_recovery_in_place(self):
        app = self.app
        quota = main.AccountState("ok", 3000, 5000, int(time.time()) + 600)
        exhausted = main.AccountState("limited", 0, 5000, int(time.time()) + 600)
        data = {"tag_name": "v3.0.0", "assets": []}
        with patch("main.threading.Thread", immediate_thread), \
                patch("main.github_account", side_effect=[(exhausted, None), (quota, None)]), \
                patch("monitor.github_account", side_effect=[(main.AccountState("login"), None), (quota, data)]) as cli, \
                patch("monitor._github_latest_metadata", return_value=data) as public, \
                patch("monitor._GITHUB_API_RETRY_AT", 0.0):
            app.github_switch._toggle()
            self.drain_events()
            self.assertIn("0 / 5,000", app.github_status.get())
            app.check_updates(manual=True)
            self.drain_events()
            cli.assert_not_called()
            self.assertIn("免登录", main.messagebox.showinfo.call_args.args[1])
            app.refresh_github_account()
            self.drain_events()
            app.check_updates(manual=True)
            self.drain_events()
            self.assertTrue(app.github_enabled.get())
            self.assertIn("gh auth login", app.github_status.get())
            self.assertEqual(public.call_count, 2)
            app.check_updates(manual=True)
            self.drain_events()
            self.assertIn("3,000", app.github_status.get())
            self.assertNotIn("免登录", main.messagebox.showinfo.call_args.args[1])
            self.assertEqual(public.call_count, 2)
            app.github_switch._toggle()

    def test_github_last_authorized_request_is_not_described_as_anonymous(self):
        app = self.app
        last = main.AccountState("ok", 0, 5000, int(time.time()) + 600)
        self.assertTrue(app.save(use_github_cli=True))
        with patch("main.threading.Thread", immediate_thread), \
                patch("monitor.github_account", return_value=(last, {"tag_name": "v3.0.0"})):
            app.check_updates()
            self.drain_events()
            self.assertNotIn("免登录", main.messagebox.showinfo.call_args.args[1])
            self.assertTrue(app._github_state.cooling)
        self.assertTrue(app.save(use_github_cli=False))

    def test_account_preference_changed_in_confirmation_prevents_install(self):
        app = self.app
        self.assertTrue(app.save(use_github_cli=True))
        app._set_github_state(main.AccountState("ok", 123, 5000, int(time.time()) + 1200))
        info = monitor.UpdateInfo("4.7.5", "v4.7.5", "", "FlClashMonitor.exe",
                                  f"https://github.com/{app.s.update_repo}/releases/download/v4.7.5/FlClashMonitor.exe",
                                  "", False, "b" * 64)
        with patch.object(app.root, "deiconify"), patch.object(app.root, "lift"), \
                patch.object(app, "start_upgrade") as start:
            main.messagebox.askyesno.side_effect = lambda *args, **kw: app.save(use_github_cli=False)
            app._handle_event(("update_checked", True, info, "", app.s.update_repo, app._github_seq))
            start.assert_not_called()
            self.assertIn("账号选项已变化", app.status.get())

    def test_unverified_updates_keep_the_user_in_app_and_never_launch(self):
        app = self.app
        name = "FlClashMonitor-Portable-v4.7.5.exe"
        url = f"https://github.com/{app.s.update_repo}/releases/download/v4.7.5/{name}"
        info = monitor.UpdateInfo("4.7.5", "v4.7.5", "", name, url, "", False)
        with patch.object(app.root, "deiconify"), patch.object(app.root, "lift"), \
                patch.object(app, "open_releases") as browser, patch("main.download_update") as download, \
                patch("main.subprocess.Popen") as run:
            for item, reason in ((info, "SHA-256"), (info._replace(download_url="", asset_name=""), "匹配")):
                app._handle_event(("update_checked", True, item, "", app.s.update_repo))
                self.assertIn(reason, app.status.get())
                self.assertIn(reason, main.messagebox.showwarning.call_args.args[1])
                self.assertFalse(app.updating or app.update_btn._disabled)
                app.start_upgrade(item)
            main.messagebox.askyesno.assert_not_called()
            browser.assert_not_called()
            download.assert_not_called()
            run.assert_not_called()

    def test_web_fallback_offers_in_app_install_on_manual_consent(self):
        app = self.app
        repo = app.s.update_repo
        future = f"v{int(monitor.APP_VERSION.split('.')[0])+1}.0.0"
        name = f"FlClashMonitor-Setup-{future}.exe"
        href = f"/{repo}/releases/download/{future}/{name}"
        sha = "sha256:" + "0" * 64
        responses = [SimpleNamespace(status_code=403, headers={"X-RateLimit-Remaining": "0"}),
                     SimpleNamespace(status_code=302, headers={"Location": f"https://github.com/{repo}/releases/tag/{future}"}),
                     SimpleNamespace(status_code=200, text=f'<li><a href="{href}">{name}</a><span>{sha}</span></li>')]
        with patch.object(app.root, "deiconify"), patch.object(app.root, "lift"), \
                patch.object(app, "open_releases") as browser, patch.object(app, "start_upgrade") as start, \
                patch("main.threading.Thread", immediate_thread), patch("main.sys.frozen", True, create=True), \
                patch("main.installed_build", return_value=True), patch("monitor._GITHUB_API_RETRY_AT", 0.0), \
                patch("monitor._github_get", side_effect=responses):
            main.messagebox.askyesno.return_value = True
            app.check_updates(manual=True)
            self.drain_events()
            start.assert_called_once()
            self.assertEqual(start.call_args.args[0].digest, sha)
            prompt = main.messagebox.askyesno.call_args.args[1]
            self.assertIn("安装版", prompt)
            self.assertIn("SHA-256", prompt)
            self.assertIn(name, prompt)
            browser.assert_not_called()

    def test_manual_update_pipeline_does_not_install_after_repository_change(self):
        app = self.app
        path = self.directory / "FlClashMonitor-Portable-v4.5.6.exe"
        path.write_bytes(b"offline-test")
        info = monitor.UpdateInfo("4.5.6", "v4.5.6", "", path.name,
            f"https://github.com/{app.s.update_repo}/releases/download/v4.5.6/{path.name}",
            "", True, update_guard.sha256_file(path))

        def fake_download(url, dest, progress, **opts):
            progress(6, 12)
            progress(12, 12)
            return path

        with patch("main.threading.Thread", immediate_thread), \
                patch("main.download_update", side_effect=fake_download) as download, \
                patch("main.download_dest", return_value=path), patch.object(app, "apply_upgrade") as apply:
            app.start_upgrade(info)
            self.assertTrue(app.updating)
            app.s = replace(app.s, update_repo="different/fixture")
            self.drain_events()
            download.assert_called_once()
            apply.assert_not_called()
        self.assertFalse(app.updating)
        self.assertFalse(app.update_btn._disabled)
        self.assertFalse(app.update_bar.winfo_manager())
        self.assertIn("仓库", app.status.get())

    def test_unknown_binding_extensions_are_preserved_and_not_treated_as_selectors(self):
        app = self.app
        raw = {"group": app.s.group, "route_bindings": {"next-service": {"future": [1, 2]}}}
        app.s = load_settings(raw)
        app.apply_node_snapshot({**example_data(), "X": {"type": "Vless"}})
        self.assertTrue(app.ensure_route_policies(tuple(app.data)))
        app.activate_group("Claude 出站")
        self.assertEqual(app.s.group, "Claude 出站")
        self.assertTrue(app.save(paused=True))
        loaded = config_store.decode_config(self.file.read_bytes())
        self.assertEqual(loaded.route_bindings["next-service"], {"future": [1, 2]})
        self.assertNotIn("next-service", app.managed_group_names(app.data))
        api = Mock()
        api.proxies.return_value = example_data()
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(app.s)
        api.service_probe.return_value = monitor.ServiceProbe(200, 10, {}, {})
        api.delay.return_value = 32
        report = diagnostics.run_diagnostics(app.s, controller=lambda _: api,
            windows_proxy=lambda: {}, port_open=lambda _: True, log_path=Path("mock-missing.log"))
        self.assertNotIn("next-service", diagnostics.diagnostic_export_payload(report, app.s)["route_bindings"])

    def test_idle_signature_reuse_never_hides_a_subscription_or_live_exit_change(self):
        app = self.app
        data = example_data()
        group = app.s.group
        data["日本 新"] = {"type": "Vmess", "port": 443}
        data[group]["all"].append("日本 新")
        app.apply_node_snapshot(deepcopy(data))
        previous = app.quality_signature
        with patch("quality.hashlib.sha256", wraps=quality.hashlib.sha256) as digest:
            self.assertFalse(app.apply_node_snapshot(deepcopy(data), quiet=True))
            digest.assert_not_called()
        data[group]["now"] = "日本 新"
        self.assertTrue(app.apply_node_snapshot(deepcopy(data), quiet=True))
        self.assertEqual(app.current, "日本 新")
        self.assertEqual(app.quality_signature, previous)
        for field, value in (("port", 890), ("type", "Vless"), ("provider-name", "replaced"),
                             ("server", "another.invalid"), ("testUrl", "https://example.invalid/")):
            data["日本 新"][field] = value
            self.assertTrue(app.apply_node_snapshot(deepcopy(data), quiet=True))
            self.assertNotEqual(app.quality_signature, previous)
            self.assertEqual(app.quality_signature, quality.subscription_signature(data, app.s.route_bindings))
            previous = app.quality_signature
        data[group]["all"].reverse()
        self.assertTrue(app.apply_node_snapshot(data, quiet=True))
        self.assertNotEqual(app.quality_signature, previous)

    def test_dedicated_nested_or_foreign_exit_is_not_reported_as_monitoring(self):
        app = self.app
        s = replace(app.s, domestic_probe_domains=())
        app.s = s
        data = example_data()
        app.runtime = {"mode": "rule"}
        app.live_rules = standard_rules(s)
        group = s.route_bindings["codex"]
        foreign = "日本 0"
        data["嵌套"] = selector(foreign)
        data[group]["all"].append("嵌套")
        for selected in ("嵌套", foreign):
            data[group]["now"] = selected
            app.apply_node_snapshot(deepcopy(data))
            self.assertEqual(app.route_cards["codex"]._status, "请选代理节点")
            api = Mock()
            api.proxies.return_value = data
            api.configs.return_value = app.runtime
            api.rules.return_value = app.live_rules
            api.delay.return_value = 112
            api.service_probe.return_value = monitor.ServiceProbe(401, 0, {}, {})
            report = diagnostics.run_diagnostics(s, controller=lambda _, api=api: api, windows_proxy=lambda: {},
                                                 port_open=lambda _: True, log_path=Path("missing.log"))
            self.assertTrue(any(f.code == "route.unsafe_terminal" and f.action == "codex"
                                for f in report.findings))
            self.assertFalse(any(c.kwargs.get("url") == monitor.ROUTE_SPECS["codex"]["probe_url"]
                                 for c in api.delay.call_args_list))
        data[group]["now"] = "日本 1"
        app.apply_node_snapshot(deepcopy(data))
        self.assertNotEqual(app.route_cards["codex"]._status, "请选代理节点")

    def test_shared_report_retains_metric_counts_not_private_host_or_nested_target(self):
        s = replace(self.app.s, secret="1", domestic_probe_domains=(),
                    group_policies={self.app.s.group: {"regions": ["日本"]}})
        api = Mock()
        api.proxies.return_value = example_data()
        api.configs.return_value = {"mode": "rule", "external-controller": "workstation.intra:9090"}
        api.rules.return_value = [{"type": "Domain", "payload": "api.openai.com",
                                   "proxy": "测试用户「甲」私有池"}, *standard_rules(s)]
        api.delay.return_value = 1
        api.service_probe.return_value = monitor.ServiceProbe(401, 0, {}, {})
        report = diagnostics.run_diagnostics(s, controller=lambda _: api, windows_proxy=lambda: {},
                                             port_open=lambda _: True, log_path=Path("missing.log"))
        self.assertIn("workstation.intra", report.summary())
        self.assertIn("测试用户", report.summary())
        for text in (diagnostics.diagnostic_share_summary(report, s),
                     json.dumps(diagnostics.diagnostic_export_payload(report, s), ensure_ascii=False)):
            self.assertNotIn("workstation", text)
            self.assertNotIn("测试用户", text)
            self.assertNotIn("私有池", text)
            self.assertIn("候选 1 个", text)
            self.assertIn("1 ms", text)
        self.assertNotIn("=1", diagnostics.redact_text("secret=1", s.secret))

    def test_switching_modes_preserves_multi_regions_across_group_and_config_reload(self):
        app = self.app
        app.data["美国 A"] = {"type": "Vless"}
        app.data["香港 A"] = {"type": "Vless"}
        group = app.s.group
        app.data[group]["all"].extend(["美国 A", "香港 A"])
        app.ensure_route_policies(tuple(app.data))
        app.select_mode("速度优先")
        app.render()
        app.select_all(True)
        chosen = app.s.regions
        self.assertEqual(set(chosen), {"美国", "香港", "日本"})
        app.select_mode("稳住 IP")
        self.assertEqual(app.s.regions, chosen)
        self.assertEqual(monitor.candidate_pool(app.data, group, group_policy(app.s, group)).regions, chosen)
        app.activate_group(app.s.route_bindings["google"])
        app.s = config_store.decode_config(self.file.read_bytes())
        app.activate_group(group)
        self.assertEqual(app.s.regions, chosen)
        app.select_mode("阈值切换")
        self.assertEqual(app.s.regions, chosen)
        self.assertEqual(config_store.decode_config(self.file.read_bytes()).regions, chosen)
        # A deliberate toggle supersedes the old preset in every mode.
        app.select_mode("稳住 IP")
        app.on_chip_click("美国")
        app.select_mode("速度优先")
        self.assertEqual(set(app.s.regions), {"日本", "香港"})
        self.assertFalse(group_policy(app.s, group)["auto_switch_enabled"])

    def test_old_hidden_multi_selection_cannot_expand_the_visible_scope(self):
        app = self.app
        group = app.s.group
        policy = dict(mode="稳住 IP", regions=["日本"], previous_multi_regions=["日本", "美国"])
        app.s = replace(app.s, group_policies={group: policy})
        app.select_mode("速度优先")
        self.assertEqual(app.s.regions, ("日本",))
        self.assertNotIn("previous_multi_regions", app.s.group_policies[group])

    def test_previous_worker_done_cannot_steal_idle_state_or_start_waiting_diagnostics(self):
        app = self.app
        app.invalidate()
        app.busy = False
        app.active_worker_generation = None
        app.next_node_sync = 1357
        app.diagnostic_waiting = True
        with patch.object(app, "start_diagnostics") as start:
            app.accept(("done", app.generation - 1))
            start.assert_not_called()
        self.assertEqual(app.next_node_sync, 1357)

    def test_explicit_probe_conflict_and_manual_preemption_have_feedback(self):
        app = self.app
        app.busy, app.last_launch_kind = True, "multi"
        app.active_worker_generation = app.generation
        app.pending = ("refresh", None, app.generation)
        app.status.set("")
        app.launch_multi(allow_switch=False)
        self.assertIn("刷新", app.status.get())
        self.assertEqual(app.pending[0], "refresh")
        app.pending = ("measure", None, app.generation)
        app.manual_node(app.current)
        self.assertIsNone(app.pending)
        self.assertIn("取消排队测速", app.status.get())
        self.assertIn("切换", app.status.get())
        app.launch.assert_called_once_with("manual", app.current)

    def test_restore_prompt_explains_why_unpaired_controller_secret_will_not_be_imported(self):
        app = self.app
        app.s = replace(app.s, secret="active-key")
        backup = self.directory / "legacy-key.json"
        backup.write_text('{"secret":"backup-key","interval":60}')
        with patch("main.filedialog.askopenfilename", return_value=str(backup)):
            main.messagebox.askyesno.return_value = False
            app.restore_config()
        prompt = main.messagebox.askyesno.call_args.args[1]
        self.assertIn("未包含控制器地址", prompt)
        self.assertIn("保留现有密钥", prompt)
        self.assertNotIn("active-key", prompt)
        self.assertNotIn("backup-key", prompt)
        self.assertEqual(app.s.secret, "active-key")

    def test_failed_pause_stops_automatic_writes_for_session_and_retries_storage(self):
        app = self.app
        app.ensure_route_policies(tuple(app.data))
        self.assertFalse(app.s.paused)
        before = self.file.read_bytes()
        token = app.cancel
        with patch("main.write_config_json", side_effect=OSError("read only")):
            app.toggle_pause()
            self.assertTrue(app.s.paused)
            self.assertTrue(token.is_set())
            self.assertIn("本次运行", app.status.get())
            self.assertIn("暂停", app.status.get())
            self.assertEqual(self.file.read_bytes(), before)
            self.assertFalse(app._commit_before_leaving())
        self.assertTrue(app._commit_before_leaving())
        self.assertTrue(config_store.decode_config(self.file.read_bytes()).paused)
        self.assertFalse(app._pause_dirty)
        with patch("main.write_config_json", side_effect=OSError("read only")):
            app.toggle_pause()
        self.assertTrue(app.s.paused)

    def test_unreadable_configuration_exit_does_not_discard_input_without_warning(self):
        app = self.app
        app.config_read_failed = True
        app.fields["api"].set("http://127.0.0.1:13795")
        self.assertTrue(app.dirty)
        main.messagebox.askyesno.return_value = False
        with patch.object(app.root, "destroy") as destroy, patch.object(app, "_release_variable_traces"), \
                patch.object(app, "save_quality_history"), patch("main.write_config_json") as write:
            self.assertFalse(app.exit_app())
            destroy.assert_not_called()
            write.assert_not_called()
            self.assertIn("未能保存", main.messagebox.askyesno.call_args.args[1])
            self.assertEqual(main.messagebox.askyesno.call_args.kwargs["default"], "no")
        if app.form_timer is not None:
            app.root.after_cancel(app.form_timer)
            app.form_timer = None

    def test_same_route_honors_cooldown_before_second_diagnostic_probe(self):
        app = self.app
        s = replace(app.s, domestic_probe_domains=())
        api = Mock()
        api.proxies.return_value = example_data()
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(s)
        api.delay.return_value = 7
        claude = s.route_bindings["claude"]
        muse = s.route_bindings["muse"]
        node = api.proxies.return_value[claude]["now"]
        muse_node = api.proxies.return_value[muse]["now"]
        def service_probe(endpoint, *args, **kwargs):
            if endpoint == node:
                return monitor.ServiceProbe(429, 0, {"Retry-After": "50"}, {}, "controller")
            return monitor.ServiceProbe(200, 10, {}, {}, "controller")
        api.service_probe.side_effect = service_probe
        report = diagnostics.run_diagnostics(s, controller=lambda _: api, windows_proxy=lambda: {},
                                             port_open=lambda _: True, log_path=Path("missing.log"))
        calls = [c.args[0] for c in api.service_probe.call_args_list]
        self.assertEqual(calls.count(node), 1)
        self.assertEqual(calls.count(muse_node), 1)
        self.assertEqual([f.retry_after for f in report.findings if f.action == "claude" and f.retry_after], [50])
        self.assertIn("已跳过", report.summary())
        self.assertTrue(any(f.code == "service.skipped" for f in report.findings))

    def test_diagnostics_recognizes_wrapped_controller_permission_without_echoing_error(self):
        api = Mock()
        api.proxies.side_effect = ValueError("控制器返回 HTTP 403: denied custom.example")
        report = diagnostics.run_diagnostics(self.app.s, controller=lambda _: api)
        self.assertIn("拒绝认证", report.summary())
        self.assertNotIn("custom", report.summary())
        self.assertEqual(report.action, "bind")

    def test_tray_limits_are_utf16_safe_and_status_remains_complete(self):
        app = self.app
        name = "长线路 🚀🇯🇵" * 48
        def check(value, capacity):
            self.assertLess(len(value.encode("utf-16-le")) // 2, capacity)
            self.assertNotIn("\ufffd", value)
            self.assertTrue(value.endswith("…"))
        app.display(name, "gray")
        self.assertEqual(app.status.get(), name)
        check(app.tray.title, 128)
        app._notify_tray(name, name)
        body, title = app.tray.notify.call_args.args
        check(body, 256)
        check(title, 64)
        self.assertEqual(main.tray_text("日本 A", 128), "日本 A")

    def test_tray_failure_cannot_abort_successful_switch_or_exit(self):
        app = self.app
        class BrokenTray:
            title = ""
            icon = None
            def __setattr__(self, name, value):
                raise OSError("tray offline")
            def notify(self, *args):
                raise OSError("tray offline")
            def stop(self):
                raise OSError("tray offline")
            def update_menu(self):
                raise OSError("tray offline")
        data = example_data()
        data[app.s.group] = selector("日本 2", "日本 1")
        info = monitor.SwitchInfo("日本 1", "日本 2", 100, 40, "手动切换")
        with patch.object(app, "tray", BrokenTray()), patch.object(app.root, "destroy") as destroy, \
                patch.object(app, "_release_variable_traces"), patch.object(app, "save_quality_history"), \
                patch.object(app, "_has_domain_draft", return_value=False):
            app.accept(("result", app.generation, data, info, "", True))
            self.assertEqual(app.current, "日本 2")
            self.assertIn("已切换", app.status.get())
            self.assertEqual(app.route_cards["codex"]._node, "日本 2")
            self.assertTrue(any("系统托盘" in str(row) for row in app.logs))
            app.exit_app()
            destroy.assert_called_once()

    def test_tray_start_failure_keeps_monitor_accessible_when_user_declines_exit(self):
        app = self.app
        with patch.object(app.tray, "run_detached", side_effect=OSError("no tray")), \
                patch.object(app.root, "withdraw") as withdraw, patch.object(app, "exit_app") as leave:
            self.assertFalse(app._start_tray())
            try:
                main.messagebox.askyesno.return_value = False
                app.hide()
                withdraw.assert_not_called()
                leave.assert_not_called()
                main.messagebox.askyesno.return_value = True
                app.hide()
                leave.assert_called_once()
            finally:
                app._tray_started = True

    def test_loading_subscription_keeps_quality_until_real_members_are_known(self):
        app = self.app
        live = example_data()
        focused = app.s.group
        node = live[focused]["now"]
        with patch.object(app, "schedule_quality_save"):
            for _ in range(3):
                app.record_quality_values(focused, {node: 75}, source="full")
        before = app.quality_for(focused, node)
        self.assertIsNotNone(before["score"])
        app.apply_node_snapshot({"DIRECT": {"type": "Direct"}}, quiet=True)
        self.assertTrue(app.quality_store.data)
        partial = deepcopy(live)
        partial[focused] = {"type": "Selector", "all": [], "now": ""}
        app.apply_node_snapshot(partial, quiet=True)
        self.assertTrue(app.quality_store.data)
        self.assertIsNone(app.quality_for(focused, node)["score"])
        app.apply_node_snapshot(live, quiet=True)
        self.assertEqual(app.quality_for(focused, node), before)
        replaced = deepcopy(live)
        replaced[focused] = selector("日本 0")
        app.apply_node_snapshot(replaced, quiet=True)
        self.assertFalse(app.quality_store.data)

    def test_delayed_first_subscription_populates_once_never_overrides_cleared_regions(self):
        app = self.app
        app.s = Settings()
        live = example_data()
        loading = deepcopy(live)
        for name in app.s.known_bindings.values():
            if name != "DIRECT":
                loading[name] = {"type": "Selector", "all": [], "now": ""}
        app.accept(("bind_result", app.generation, loading))
        self.assertFalse(app.s.regions)
        codex = app.s.route_bindings["codex"]
        app.activate_group(codex)
        app.select_all(False)
        app.s = config_store.decode_config(self.file.read_bytes())
        app.apply_node_snapshot(live, quiet=True)
        for slot in ("google", "claude", "muse", "other"):
            policy = group_policy(app.s, app.s.route_bindings[slot])
            self.assertEqual(policy["regions"], ["日本"], slot)
            self.assertFalse(policy["auto_switch_enabled"])
        self.assertEqual(group_policy(app.s, codex)["regions"], [])
        self.assertEqual(app.s.regions, ())
        app.apply_node_snapshot(loading, quiet=True)
        app.apply_node_snapshot(live, quiet=True)
        self.assertEqual(group_policy(app.s, codex)["regions"], [])
        self.assertEqual(config_store.decode_config(self.file.read_bytes()).regions, ())
        self.assertFalse(main.Controller.called)

    def test_first_bind_without_selectors_recovers_from_next_read_only_snapshot(self):
        app = self.app
        app.s = Settings()
        app.accept(("bind_result", app.generation, {"DIRECT": {"type": "Direct"}}))
        self.assertEqual(app.s.group, "")
        app.accept(("node_snapshot", app.generation, example_data()))
        self.assertEqual(app.s.group, app.s.route_bindings["google"])
        self.assertEqual(app.s.regions, ("日本",))
        self.assertEqual(app.current, "日本 0")
        self.assertFalse(any(p["auto_switch_enabled"] for p in app.s.group_policies.values()))
        self.assertFalse(main.Controller.called)

    def test_binding_never_strips_whitespace_into_a_different_selector(self):
        app = self.app
        for name in ("同名", " 同名 "):
            app.data[name] = selector("日本 2")
        original = app.s.route_bindings.copy()
        app.route_group_combos["codex"].set(" 同名 ")
        app.bind_route_group("codex")
        self.assertEqual(app.s.route_bindings, original)
        self.assertEqual(app.route_group_combos["codex"].get(), original["codex"])
        self.assertIn("空格", app.status.get())

    def test_route_reassignment_does_not_reuse_confirmation_after_subscription_changes(self):
        app = self.app
        data = example_data()
        data["新绑定"] = selector("日本 2")
        app.apply_node_snapshot(data)
        app.s = replace(app.s, group_policies={"新绑定": {
            "monitor_enabled": True, "auto_switch_enabled": True, "regions": ["日本"]}})
        original = app.s.route_bindings.copy()
        app.route_group_combos["codex"].set("新绑定")
        def replace_subscription(*args, **kwargs):
            changed = deepcopy(data)
            changed["日本 2"]["server"] = "replaced.invalid"
            app.apply_node_snapshot(changed, quiet=True)
            return True
        main.messagebox.askyesno.side_effect = replace_subscription
        app.bind_route_group("codex")
        main.messagebox.askyesno.assert_called_once()
        self.assertEqual(app.s.route_bindings, original)
        self.assertIn("重新确认", app.status.get())

    def test_auto_switch_confirmation_is_bound_to_the_selected_route_and_policy(self):
        app = self.app
        app.ensure_route_policies(tuple(app.data))
        original_group = app.s.route_bindings["claude"]
        app.route_auto_vars["claude"].set(True)
        def change_route(*args, **kwargs):
            app.s = replace(app.s, route_bindings={**app.s.route_bindings, "claude": "候选组"})
            return True
        main.messagebox.askyesno.side_effect = change_route
        app.update_route_policy("claude", "auto_switch_enabled")
        self.assertFalse(group_policy(app.s, original_group)["auto_switch_enabled"])
        self.assertFalse(group_policy(app.s, "候选组")["auto_switch_enabled"])
        self.assertIn("重新确认", app.status.get())

    def test_expired_diagnosis_keeps_real_backoff_but_not_stale_repair_or_shared_results(self):
        app = self.app
        old = app.s
        report = diagnostics.DiagnosticReport(datetime.now(), (
            diagnostics.Finding("规则", "error", "旧规则提示", "settings", "route.mismatch"),
            diagnostics.Finding("Claude", "warning", "收到控制器限流", "claude",
                                "controller.rate_limit", 90, "rate_limit")), evidence="old-fingerprint")
        app.diagnostic_busy = True
        app._handle_event(("diagnostics_done", app.generation - 1, app.runtime_revision, report, old))
        self.assertGreater(monitor.route_cooldown_remaining(app.s, "claude"), 80)
        self.assertFalse(app.diagnostic_report.evidence)
        self.assertNotIn("旧规则提示", app.diagnostic_report.summary())
        self.assertIn("重新自查", app.diagnostic_report.summary())
        self.assertIsNone(diagnostics.diagnostic_repair_plan(app.diagnostic_report))
        with patch.object(app, "_copy_text") as copy, patch("main.filedialog.asksaveasfilename") as ask:
            app.copy_diagnostics()
            app.export_diagnostics()
            copy.assert_not_called()
            ask.assert_not_called()
        app.s = replace(old, api="http://127.0.0.1:8899")
        app._handle_event(("diagnostics_done", app.generation - 1, app.runtime_revision, report, old))
        self.assertNotIn("claude", app.s.route_cooldowns)

    def test_report_can_be_shared_only_while_current_and_file_is_valid_json(self):
        app = self.app
        path = self.directory / "export-test.json"
        stale = diagnostics.DiagnosticReport(datetime.now(), (
            diagnostics.Finding("本轮自查待更新", "warning", "订阅变化", "", "route.result_stale"),))
        with patch("main.filedialog.asksaveasfilename", return_value=path) as ask:
            app.show_diagnostics(stale)
            app.export_diagnostics()
            ask.assert_not_called()
            app.show_diagnostics(diagnostics.error_report("控制器暂时无法读取", "bind"))
            app.export_diagnostics()
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["format"], "flclashmonitor-diagnostics")
        self.assertEqual(saved["findings"][0]["action"], "bind")
        self.assertIn("脱敏报告已导出", app.status.get())

    def test_update_download_error_and_consent_race_release_controls_without_launch(self):
        app = self.app
        info = monitor.UpdateInfo("4.0.0", "v4.0.0", "n" * 550, "FlClashMonitor-Portable-v4.0.0.exe",
            f"https://github.com/{app.s.update_repo}/releases/download/v4.0.0/FlClashMonitor-Portable-v4.0.0.exe",
            "", False, "1" * 64)
        def consent(*args, **kwargs):
            app.s = replace(app.s, update_repo="replacement/repo")
            return True
        origin = app.s.update_repo
        with patch.object(app.root, "deiconify"), patch.object(app.root, "lift"), \
                patch.object(main, "messagebox", Mock(askyesno=Mock(side_effect=consent))), \
                patch.object(app, "start_upgrade") as start:
            app._handle_event(("update_checked", True, info, "", origin))
            start.assert_not_called()
            self.assertIn("仓库已变化", app.status.get())
        app.s = replace(app.s, update_repo=origin)
        with patch("main.threading.Thread", immediate_thread), \
                patch("main.download_update", side_effect=OSError("https://example.invalid/test?token=test")), \
                patch("main.subprocess.Popen") as spawn, patch.object(app, "open_releases") as launch, \
                patch.dict("os.environ", {"LOCALAPPDATA": str(self.directory)}):
            main.messagebox.askyesno.return_value = False
            app.start_upgrade(info)
            self.drain_events()
            self.assertIn("下载更新失败", app.status.get())
            self.assertNotIn("example.invalid", app.status.get())
            self.assertFalse(app.updating)
            self.assertFalse(app.update_bar.winfo_manager())
            self.assertFalse(app.update_btn._disabled)
            spawn.assert_not_called()
            launch.assert_not_called()

    def test_windows_brief_lock_keeps_checkbox_and_view_in_sync_with_disk(self):
        app = self.app
        current = app.s
        real_replace = os.replace
        failed = []
        successful = []

        def transient(src, dst):
            if Path(dst) == self.file:
                if len(failed) == len(successful):
                    failed.append(src)
                    error = PermissionError("busy")
                    error.winerror = 5
                    raise error
                successful.append(src)
            return real_replace(src, dst)

        app.s = replace(current, domestic_domains=("deepseek.com", "a.test", "b.test"),
                        domestic_probe_domains=("a.test",))
        app._refresh_domestic_probe_vars()
        with patch("os.replace", side_effect=transient), patch("time.sleep"):
            app.toggle_domestic_provider("custom")
            self.assertEqual(app.s.domestic_probe_domains, ("a.test", "b.test"))
            app.toggle_domestic_provider("custom")
            self.assertEqual(app.s.domestic_probe_domains, ())
            app.switch_view_mode("table")
            self.assertTrue(app.save(view_mode="cards"))
        self.assertEqual(len(successful), 4)
        self.assertEqual(failed, successful)
        saved = config_store.decode_config(self.file.read_bytes())
        self.assertEqual((saved.domestic_probe_domains, saved.view_mode), ((), "cards"))
        self.assertEqual(saved.domestic_domains, app.s.domestic_domains)

    def test_windows_brief_lock_gives_clear_message_for_persistent_denial(self):
        app = self.app
        old = app.s
        raw = self.file.read_bytes()
        error = PermissionError("busy")
        error.winerror = 5
        with patch("os.replace", side_effect=error), patch("time.sleep"):
            self.assertFalse(app.save(view_mode="table"))
        self.assertEqual(app.s, old)
        self.assertEqual(self.file.read_bytes(), raw)
        self.assertIn("未保存", app.status.get())
        self.assertIn("占用", app.status.get())

    def test_missing_other_binding_blocks_apply_before_stopping_or_confirmation(self):
        app = self.app
        initial = self.file.read_bytes()
        data = example_data()
        data.pop(app.s.route_bindings["other"])
        app.apply_node_snapshot(data)
        main.messagebox.askyesno.return_value = False
        with patch("main.find_root") as root, patch("main.stop_flclash") as stop:
            app.configure_override()
            self.assertIn("其他流量", app.status.get())
            self.assertIn("设置 → 分流", app.status.get())
            main.messagebox.askyesno.assert_not_called()
            self.assertIsNone(app.override_cancel)
            root.assert_not_called()
            stop.assert_not_called()
        self.assertEqual(self.file.read_bytes(), initial)

    def test_missing_other_binding_does_not_block_direct_or_an_explicit_restore(self):
        app = self.app
        data = example_data()
        data.pop(app.s.route_bindings["other"])
        app.apply_node_snapshot(data)
        main.messagebox.askyesno.return_value = False
        with patch("main.stop_flclash") as stop:
            app.configure_override(restore=True)
            main.messagebox.askyesno.assert_called_once()
            app.s = replace(app.s, route_bindings={**app.s.route_bindings, "other": "DIRECT"})
            app.configure_override()
            self.assertEqual(main.messagebox.askyesno.call_count, 2)
            stop.assert_not_called()

    def test_restore_field_failure_clears_old_endpoint_and_blocks_partial_autosave(self):
        app = self.app
        app.runtime = {"mode": "rule"}
        app.leak_fingerprint = "previous"
        app.diagnostic_report = Mock()
        app.egress_last["claude"] = "old"
        app.route_results[app.s.group] = monitor.GroupCheckResult(app.s.group, "日本 1", {}, None, "")
        app.route_evidence["claude"] = "stale"
        candidate = replace(app.s, api="http://127.0.0.1:14671", secret="temporary", paused=True)
        config_store.write_config_json(self.file, candidate)
        previous = self.file.read_bytes()
        with patch.object(app.fields["secret"], "set", side_effect=tk.TclError("private@example.invalid")):
            self.assertFalse(app._activate_preferences(candidate))
        self.assertTrue(app.config_read_failed)
        self.assertTrue(app.connection_stale)
        self.assertFalse(app.runtime or app.data or app.route_results or app.route_evidence)
        self.assertFalse(app.egress_last or app.diagnostic_report or app.leak_fingerprint)
        self.assertIn("重新读取配置", app.status.get())
        self.assertIn("恢复", app.status.get())
        self.assertNotIn("private@", str(app.logs))
        self.assertFalse(app.save(paused=False))
        self.assertEqual(self.file.read_bytes(), previous)
        with patch("main.write_config_json") as writer:
            app.quick_action()
            self.assertFalse(app.config_read_failed)
            self.assertEqual(app.fields["api"].get(), candidate.api)
            self.assertEqual(app.fields["secret"].get(), candidate.secret)
            writer.assert_not_called()

    def test_visual_settings_reuse_quality_summary_but_policy_change_recomputes(self):
        app = self.app
        summary = app.quality_summary()
        with patch.object(app, "_quality_groups", wraps=app._quality_groups) as compute:
            self.assertTrue(app.save(reduce_motion=not app.s.reduce_motion))
            self.assertIs(app.quality_summary(), summary)
            compute.assert_not_called()
            self.assertTrue(app.save(threshold=app.s.threshold + 100))
            self.assertIsNot(app.quality_summary(), summary)
            self.assertTrue(compute.called)

    def test_single_home_retest_preserves_only_display_siblings(self):
        app = self.app
        g, a, b = "Codex 出站", "日本 1", "日本 2"
        data = deepcopy(app.data)
        data[g] = selector(a, b)
        prior = monitor.GroupCheckResult(g, a, {a: 50, b: 160}, None, "")
        app.apply_node_snapshot(data, {g: prior})
        app._home_measuring = "codex"
        partial = monitor.GroupCheckResult(g, a, {a: 81}, None, "")
        try:
            with patch.object(app.watch, "observe", wraps=app.watch.observe) as obs:
                app.accept(("multi_result", app.generation, data, {g: partial}, "", False))
            self.assertEqual(app.route_results[g].values, {a: 81, b: 160})
            self.assertEqual(obs.call_args.args[3][g].values, {a: 81})
            self.assertIn("上次测速", app.status.get())
            self.assertEqual(app.values, {a: 81, b: 160})
            app.apply_node_snapshot(data, {g: partial}, manual=True, current_only=True, degraded=True)
            self.assertEqual(app.route_results[g].values, {a: 81})
            app.apply_node_snapshot(data, {g: prior})
            changed = deepcopy(data)
            changed[b]["server"] = "replacement.invalid"
            app.apply_node_snapshot(changed, {g: partial}, manual=True, current_only=True)
            self.assertEqual(app.route_results[g].values, {a: 81})
        finally:
            app._home_measuring = ""

    def test_settings_recovery_retry_current_without_reverting_to_older_backup(self):
        app = self.app
        app.config_read_failed = True
        app.quick_button.set_text("重新读取配置")
        app.fields["api"].set("http://127.0.0.1:12345")
        main.messagebox.askyesno.return_value = False
        original = self.file.read_bytes()
        with patch("main.write_config_json") as write:
            app.quick_action()
            self.assertTrue(app.config_read_failed)
            self.assertEqual(app.fields["api"].get(), "http://127.0.0.1:12345")
            self.assertEqual(self.file.read_bytes(), original)
            main.messagebox.askyesno.return_value = True
            self.file.write_bytes(b"{broken")
            app.quick_action()
            self.assertTrue(app.config_read_failed)
            self.assertEqual(self.file.read_bytes(), b"{broken")
            self.assertIn("恢复", app.status.get())
            self.file.unlink()
            app.quick_action()
            self.assertTrue(app.config_read_failed)
            self.assertFalse(self.file.exists())
            self.file.with_suffix(".backup.json").write_bytes(b'{"group":"old"}')
            self.file.write_bytes(b'{"group":"recent","paused":true,"unknown_switch":"kept"}')
            app.quick_action()
            self.assertFalse(app.config_read_failed)
            self.assertTrue(app.s.paused)
            self.assertEqual(app.s.group, "recent")
            self.assertEqual(app.group.get(), "recent")
            self.assertEqual(app.s.extra["unknown_switch"], "kept")
            self.assertEqual(app.quick_button.label.cget("text"), "一键自查")
            self.assertIn("重新读取", app.status.get())
            self.assertEqual(self.file.with_suffix(".backup.json").read_bytes(), b'{"group":"old"}')
            write.assert_not_called()

    def test_settings_recovery_busy_file_prompts_for_reread_not_restore(self):
        app = self.app
        app.config_read_failed = True
        before = self.file.read_bytes()
        with patch.object(Path, "read_bytes", side_effect=PermissionError("read lock")), \
                patch("main.install_backup") as install:
            app.quick_action()
            self.assertTrue(app.config_read_failed)
            self.assertIn("重新读取", app.status.get())
            self.assertNotIn("从文件恢复", app.status.get())
            install.assert_not_called()
        self.assertEqual(self.file.read_bytes(), before)
        app.quick_action()
        self.assertFalse(app.config_read_failed)

    def test_settings_recovery_post_commit_errors_do_not_report_unsaved(self):
        app = self.app
        token = app.cancel
        with patch.object(app, "_sync_backup_action", side_effect=OSError("hidden@example.invalid")):
            self.assertTrue(app.save(paused=True))
        self.assertTrue(token.is_set())
        self.assertTrue(app.s.paused)
        self.assertEqual(app.pause_button.label.cget("text"), "恢复各组自动切换")
        self.assertTrue(config_store.decode_config(self.file.read_bytes()).paused)
        self.assertIn("已保存", app.status.get())
        self.assertNotIn("hidden@", str(app.logs))
        with patch.object(app, "_refresh_mode_desc", side_effect=ValueError("private@example.invalid")):
            app.toggle_pause()
        self.assertFalse(app.s.paused)
        self.assertEqual(app.pause_button.label.cget("text"), "暂停各组自动切换")
        self.assertFalse(config_store.decode_config(self.file.read_bytes()).paused)
        self.assertNotIn("private@", str(app.logs))
        with patch.object(app, "update_live_route_conflicts", side_effect=tk.TclError("stale")):
            self.assertTrue(app.save(codex_domains=("example.invalid",)))
        self.assertEqual(app.s.codex_domains, ("example.invalid",))
        self.assertIn("已保存", app.status.get())
        self.assertEqual(app.runtime_next_due, 0)
        self.assertTrue(any("界面" in str(row) for row in app.logs))

    def test_settings_recovery_hide_explains_pending_pause_and_preserves_stop(self):
        app = self.app
        with patch("main.write_config_json", side_effect=PermissionError("read only")), \
                patch.object(app.root, "withdraw") as hide:
            app.toggle_pause()
            self.assertTrue(app._pause_dirty)
            main.messagebox.askyesno.return_value = True
            app.hide()
            hide.assert_called_once()
            note = main.messagebox.askyesno.call_args.args[1]
            self.assertIn("暂停", note)
            self.assertIn("重试", note)
            self.assertNotIn("放弃未保存修改", note)
            self.assertTrue(app._pause_dirty)
            self.assertTrue(app.s.paused)
        self.assertTrue(app._commit_before_leaving())
        self.assertTrue(config_store.decode_config(self.file.read_bytes()).paused)
        self.assertFalse(app._pause_dirty)

    def test_disabled_route_shows_real_exit_and_can_be_viewed_without_enabling(self):
        app = self.app
        data = example_data()
        app.ensure_route_policies(tuple(data))
        for slot in ("muse", "other"):
            target = app.s.route_bindings[slot]
            self.assertFalse(group_policy(app.s, target)["monitor_enabled"])
            old = data[target]["now"]
            fresh = "美国 手动 " + slot
            data[fresh] = {"type": "Vless"}
            data[target] = selector(fresh, old)
            with patch("main.write_config_json", wraps=config_store.write_config_json) as write:
                app.apply_node_snapshot(deepcopy(data), quiet=True)
                write.assert_not_called()
            card = app.route_cards[slot]
            self.assertEqual(card._node, fresh)
            self.assertIn("仅手动测速", card._badges)
            app.focus_route(slot)
            self.assertEqual(app.active_page, 0)
            self.assertTrue(card._selected)
            self.assertEqual(app.current, fresh)
            self.assertNotIn(target, app.due_groups())
            self.assertFalse(group_policy(app.s, target)["auto_switch_enabled"])
            with patch("main.write_config_json") as write:
                data[target]["now"] = old
                app.apply_node_snapshot(deepcopy(data), quiet=True)
                self.assertEqual(app.hero_node_var.get(), old)
                self.assertEqual(card._node, old)
                write.assert_not_called()
        main.Controller.return_value.switch.assert_not_called()

    def test_disabled_route_does_not_keep_poll_error_or_previous_delay(self):
        app = self.app
        group = app.s.group
        disabled = {**group_policy(app.s, group), "monitor_enabled": False, "auto_switch_enabled": False}
        app.ensure_route_policies(tuple(app.data))
        app.values = {app.current: 44}
        app.route_results[group] = monitor.GroupCheckResult(group, app.current, app.values, None, "上一次失败")
        app.update_route_cards()
        self.assertEqual(app.route_cards["codex"]._status, "巡检异常")
        self.assertTrue(app.save(group_policies={**app.s.group_policies, group: disabled}))
        app.render()
        self.assertEqual(app.values, {})
        self.assertNotIn(group, app.route_results)
        self.assertEqual(app.route_cards["codex"]._delay, "—")
        self.assertIn("仅手动测速", app.route_cards["codex"]._badges)
        self.assertNotEqual(app.route_cards["codex"]._status, "巡检异常")

    def test_hidden_scroll_content_has_explicit_width_before_and_after_first_resize(self):
        area = ui_kit.ScrollArea(self.root)
        self.addCleanup(area.destroy)
        def width():
            return int(float(area.canvas.itemcget(area._win_id, "width")))
        self.assertGreater(width(), 0)
        area._schedule_width(SimpleNamespace(width=0))
        self.assertIsNone(area._width_job)
        area._schedule_width(SimpleNamespace(width=358))
        self.assertEqual(width(), 358)
        area._schedule_width(SimpleNamespace(width=598))
        handle = area._width_job
        area._schedule_width(SimpleNamespace(width=812))
        self.assertIsNotNone(handle)
        self.assertEqual(handle, area._width_job)
        area.after_cancel(handle)
        area._apply_width()
        self.assertEqual(width(), 812)
        self.assertEqual(self.root.state(), "withdrawn")

    def test_settings_sections_do_not_change_policies_and_hidden_forms_keep_drafts(self):
        app = self.app
        original = self.file.read_bytes()
        settings = deepcopy(app.s)
        app.select_page(2, settings_section="connect")
        app._show_connection_form(False)
        self.assertFalse(app._connection_form.winfo_manager())
        app._connection_toggle._command()
        self.assertTrue(app._connection_form.winfo_manager())
        app.reveal_btn._command()
        self.assertFalse(app.secret_entry.cget("show"))
        app.settings_tabs._select("routes")
        self.assertTrue(app.secret_entry.cget("show"))
        self.assertFalse(app.reveal.get())
        app._show_domains(False)
        self.assertFalse(app._domain_buttons.winfo_manager())
        app._domain_toggle._command()
        self.assertTrue(app._domain_buttons.winfo_manager())
        old = app.codex_domains_var.get()
        try:
            app.codex_domains_var.set(old + ", placeholder.invalid")
            self.assertTrue(app._has_domain_draft())
            app._show_domains(False)
            for key, cards in app._settings_cards.items():
                app.settings_tabs._select(key)
                self.assertEqual(tuple(app.settings_scroll.inner.pack_slaves()), cards)
                self.assertEqual(app.settings_tabs.get(), key)
                self.assertEqual(app._settings_key, key)
            app._home_action("group-settings", "muse")
            self.assertEqual(app._settings_key, "routes")
            self.assertTrue(app._domain_buttons.winfo_manager())
            self.assertIn("placeholder.invalid", app.codex_domains_var.get())
            self.assertIn("待保存", app.domain_status_var.get())
            self.assertEqual(app.s, settings)
            self.assertEqual(self.file.read_bytes(), original)
            main.Controller.assert_not_called()
        finally:
            app.codex_domains_var.set(old)
            app._show_domains(False)
            app._show_connection_form(False)
            app._show_settings_section("connect")

    def test_settings_switch_cancels_previous_scroll_and_keeps_tab_order(self):
        app = self.app
        app.select_page(2, settings_section="connect")
        scroll = app.settings_scroll
        offsets = []
        for identity, _ in app._policy_rows:
            title = identity.pack_slaves()[0]
            gap = title.pack_info()["padx"][1]
            self.assertGreaterEqual(int(gap), round(10*app.scale))
            offsets.append(title.winfo_reqwidth()+int(gap))
        self.assertEqual(len(set(offsets)), 1)
        for key in ("routes", "appearance", "update", "connect", "update", "backup", "connect"):
            scroll._wheel_remainder = 57
            app.settings_tabs._select(key)
            self.assertEqual(scroll._wheel_remainder, 0)
            self.assertEqual(scroll.canvas.yview()[0], 0)
            self.assertEqual(tuple(scroll.inner.pack_slaves()), app._settings_cards[key])
        self.assertEqual(app.settings_tabs.get(), "connect")

    def test_reopening_log_reuses_rows_but_respects_filter_and_full_deque_rollover(self):
        app = self.app
        app.select_page(1)
        def entry():
            return (tuple(["2026-12-01 01:02:03", "示例", "—", "—", "相同内容"]), "normal")
        app.logs.extend(entry() for _ in range(app.logs.maxlen))
        app._set_log_filter("all")
        table = app.log_table
        keys = table.get_children()
        table.selection_set(keys[7])
        app._show_log_entry()
        app.select_page(2)
        app.select_page(1)
        self.assertEqual(table.get_children(), keys)
        self.assertEqual(table.selection(), (keys[7],))
        app.select_page(2)
        fresh = entry()
        app.logs.append(fresh)
        app.select_page(1)
        self.assertIs(next(iter(app._log_rows.values())), fresh[0])
        app._set_log_filter("error")
        self.assertFalse(table.get_children())
        app.record("示例", "新异常")
        self.assertEqual(len(table.get_children()), 1)
        self.assertIn("新异常", app._log_text)
        app.logs.clear()
        app._set_log_filter("all")
        self.assertFalse(table.get_children())

    def test_diagnostic_action_targets_only_the_relevant_settings_section(self):
        app = self.app
        for code, section in (("route.mismatch", "routes"), ("storage.cooldown", "backup"),
                              ("runtime.mode_global", "connect")):
            report = diagnostics.DiagnosticReport(datetime.now(), (
                diagnostics.Finding("示例", "error", "检查", "settings", code),))
            app.show_diagnostics(report)
            app.diagnostic_next()
            self.assertEqual((app.active_page, app._settings_key), (2, section))

    def test_settings_recovery_has_inline_retry_in_backup_row_until_loaded(self):
        app = self.app
        app.config_read_failed = True
        self.file.write_bytes(b"{broken")
        app.select_page(2)
        self.assertEqual(app._settings_key, "backup")
        self.assertEqual(app.backup_btn.label.cget("text"), "重新读取配置")
        app.backup_config()
        self.assertTrue(app.config_read_failed)
        self.file.write_bytes(b'{"group":"current"}')
        with patch("main.filedialog.asksaveasfilename") as picker:
            app.backup_config()
            picker.assert_not_called()
        self.assertFalse(app.config_read_failed)
        self.assertEqual(app.s.group, "current")
        self.assertEqual(app.backup_btn.label.cget("text"), "导出设置备份")

    def test_settings_recovery_committed_restore_survives_widget_error(self):
        app = self.app
        self.file.with_suffix(".backup.json").write_bytes(b'{"group":"restored","paused":true}')
        with patch.object(app, "_sync_backup_action", side_effect=tk.TclError("stale widget")):
            app.restore_config(automatic=True)
        self.assertTrue(config_store.decode_config(self.file.read_bytes()).paused)
        self.assertEqual(app.s.group, "restored")
        self.assertEqual(app.pause_button.label.cget("text"), "恢复各组自动切换")
        self.assertIn("已保存", app.status.get())
        self.assertIn("刷新", app.status.get())
        self.assertTrue(list(self.file.parent.glob("config.pre-restore-*.json")))

    def test_animation_lifetime_destroy_releases_tk_owners_before_background_gc(self):
        # Never leave a Tk variable for the next controller worker to finalize.
        def exercise(kind, cancel):
            value = tk.BooleanVar(master=self.root)
            if kind == "toggle":
                control = ui_kit.ToggleSwitch(self.root, value)
            elif kind == "chip":
                control = ui_kit.FilterChip(self.root, "区域", command=lambda _: value.set(True))
            else:
                control = ui_kit.NavRailItem(self.root, "A", "测试", command=lambda: value.set(True))
            control.winfo_viewable = lambda: True
            control.set_animation_enabled(True)
            if kind == "toggle":
                control._toggle()
            else:
                control.set_selected(True)
            self.assertIsNotNone(control._animation_job)
            if cancel:
                control.set_animation_enabled(False)
            control.destroy()
            return weakref.ref(value), weakref.ref(control)

        was_enabled = gc.isenabled()
        gc.disable()
        try:
            for kind in ("toggle", "chip", "nav"):
                for cancel in (True, False):
                    with self.subTest(kind=kind, cancel=cancel):
                        value, widget = exercise(kind, cancel)
                        self.assertIsNone(value())
                        self.assertIsNone(widget())
        finally:
            if was_enabled:
                gc.enable()
            gc.collect()

    def test_animation_lifetime_frames_finish_and_theme_change_cancels(self):
        controls = (ui_kit.ToggleSwitch(self.root, tk.BooleanVar(master=self.root)),
                    ui_kit.FilterChip(self.root, "区域"), ui_kit.NavRailItem(self.root, "A", "测试"))
        for control in controls:
            self.addCleanup(control.destroy)
            control.winfo_viewable = lambda: True
            control.set_animation_enabled(True)
            work = []
            now = [0.]

            def next_frame(delay, callback, *args, pending=work):
                self.assertGreater(delay, 0)
                pending.append((delay, callback, args))
                return "test-after"

            with patch.object(control, "after", side_effect=next_frame), \
                    patch("ui_kit.MotionClock._now", side_effect=lambda: now[0]):
                if control is controls[0]:
                    control._toggle()
                else:
                    control.set_selected(True)
                self.assertTrue(work)
                count = 0
                while work:
                    delay, callback, args = work.pop(0)
                    now[0] += delay/1000
                    callback(*args)
                    count += 1
                    self.assertLess(count, 20)
                self.assertGreaterEqual(count, 8)
                self.assertLessEqual(now[0], .28)
                self.assertEqual(control._current, control._goal)
                self.assertIsNone(control._animation_job)
            if control is controls[0]:
                control._toggle()
            else:
                control.set_selected(False)
            self.assertIsNotNone(control._animation_job)
            control.apply_theme(ui_kit.THEMES["light"])
            self.assertIsNone(control._animation_job)

    def test_read_only_group_bind_does_not_advertise_an_active_speed_test(self):
        app = self.app
        group = app.s.group
        policy = dict(group_policy(app.s, group), monitor_enabled=False,auto_switch_enabled=False)
        app.s = replace(app.s, group_policies={**app.s.group_policies,group:policy})
        app.accept(("bind_result", app.generation, example_data()))
        self.assertIn("仅手动测速", app.summary.get())
        self.assertNotIn("正在测速", app.status.get())

    def test_auto_bind_synchronizes_fields_and_each_route_without_external_access(self):
        app = self.app
        app.s = Settings()
        main.Controller.return_value.proxies.return_value = example_data()
        with patch("main.discover_controller", return_value=("http://127.0.0.1:9088", "fixture", "demo")), \
                patch("main.threading.Thread", immediate_thread):
            App.launch(app, "auto_bind", False)
            self.drain_events()
        self.assertFalse(app.busy)
        self.assertEqual(app.s.api, "http://127.0.0.1:9088")
        self.assertEqual(app.s.group, "Antigravity 出站")
        self.assertEqual(app.current, "日本 0")
        self.assertTrue(app.secret_entry.cget("show"))
        self.assertFalse(app.dirty)
        self.assertFalse(group_policy(app.s, "Muse 出站")["monitor_enabled"])
        self.assertEqual(app.route_cards["codex"]._node, "日本 1")

    def test_multi_worker_survives_another_routes_error_and_only_switches_codex(self):
        app = self.app
        live = example_data()
        codex, google = app.s.group, app.s.route_bindings["google"]
        live[codex] = selector("日本 1", "日本 4")
        app.apply_node_snapshot(deepcopy(live))
        app.ensure_route_policies(tuple(live))
        policy = {**group_policy(app.s, codex), "auto_switch_enabled": True, "regions": ["日本"]}
        app.save(group_policies={**app.s.group_policies, codex: policy})
        writes = []

        class TestCore:
            def __init__(self, settings):
                self.s = settings

            def configs(self):
                return {"mode": "rule"}

            def proxies(self):
                return deepcopy(live)

            def rules(self):
                return standard_rules(self.s)

            def delay(self, node, **items):
                if self.s.group == google:
                    raise monitor.ProbeUnavailable("控制器暂时限流", 130)
                return None if node == "日本 1" else 16

            def switch(self, target):
                writes.append((self.s.group, target))
                live[self.s.group]["now"] = target

        app.domestic_next_due = time.monotonic() + 300
        with patch("main.Controller", TestCore), patch("monitor.Controller", TestCore), \
                patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)):
            app.launch_multi(probe_all=False, groups=(google, codex))
            self.drain_events()
            self.assertEqual(writes, [(codex, "日本 4")])
            self.assertEqual(app.route_cards["codex"]._node, "日本 4")
            self.assertEqual(app.current, "日本 4")
            self.assertGreater(app.route_next_due[google], time.monotonic() + 125)
            self.assertIn("部分异常", app.rail_state_var.get())
            app.launch_multi(groups=(codex,), allow_switch=False)
            self.drain_events()
            self.assertEqual(len(writes), 1)
        self.assertFalse(app.busy)
        self.assertEqual(app.route_cards["google"]._node, "日本 0")

    def _fixture_repair_offer(self):
        app = self.app
        group = app.s.route_bindings["google"]
        old, new = "日本 0", "日本 5"
        data = example_data()
        data[new] = {"type": "Vless", "port": 237}
        data[group] = selector(old, new)
        app.s = replace(app.s, group_policies={group: {"regions": ["日本"], "threshold": 300}})
        app.apply_node_snapshot(deepcopy(data))
        app.select_page(5)
        app.home.surface.activate("pick/google")
        api = main.Controller.return_value
        api.s = monitor.settings_for_group(app.s, group)
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(app.s)
        api.proxies.side_effect = lambda: deepcopy(data)
        api.switch.side_effect = lambda target: data[group].update(now=target)
        def checks(s, groups, fresh, *args, **kwargs):
            self.assertFalse(kwargs["allow_switch"])
            self.assertEqual(tuple(groups), (group,))
            node = fresh[group]["now"]
            values = {old: None, new: 30} if node == old else {new: 42}
            return {group: monitor.GroupCheckResult(group, node, values, None, "")}
        return group, data, api, checks

    def test_recovery_offer_targets_only_the_requested_card_and_rechecks_once(self):
        app = self.app
        group, data, api, checks = self._fixture_repair_offer()
        before = app.s
        main.messagebox.askyesno.return_value = True
        with patch("main.threading.Thread", immediate_thread), patch("main.check_groups", side_effect=checks) as scan, \
                patch.object(app, "launch", wraps=App.launch.__get__(app)):
            app.recovery_button._command()
            self.drain_events()
        main.messagebox.askyesno.assert_called_once()
        self.assertEqual(main.messagebox.askyesno.call_args.kwargs["default"], "no")
        self.assertTrue(api.switch.called, (app.status.get(), api.proxies.call_count, api.configs.call_count,
                                            api.rules.call_count, app._repair_blocked()))
        api.switch.assert_called_once_with("日本 5")
        self.assertEqual(scan.call_count, 2)
        self.assertTrue(scan.call_args.kwargs["current_only"])
        self.assertEqual(app.data[group]["now"], "日本 5")
        self.assertEqual(app.data[before.group]["now"], "日本 1")
        self.assertEqual(app.route_results[group].values["日本 5"], 42)
        self.assertEqual(app.s, before)
        self.assertFalse(app.busy or app._recovery_confirming)
        self.assertEqual(data[group]["now"], "日本 5")

    def test_recovery_offer_no_write_if_cancelled_provider_changed_or_rule_lost(self):
        app = self.app
        group, data, api, checks = self._fixture_repair_offer()
        main.messagebox.askyesno.return_value = False
        with patch("main.threading.Thread", immediate_thread), patch("main.check_groups", side_effect=checks), \
                patch.object(app, "launch", wraps=App.launch.__get__(app)):
            app.recover()
            self.drain_events()
            main.messagebox.askyesno.assert_called_once()
            api.switch.assert_not_called()
            main.messagebox.askyesno.side_effect = lambda *a, **kw: data["日本 5"].update(port=238) or True
            app.recover()
            self.drain_events()
            api.switch.assert_not_called()
            main.messagebox.askyesno.side_effect = None
            main.messagebox.askyesno.return_value = True
            api.configs.return_value = {"mode": "global"}
            app.recover()
            self.drain_events()
            api.switch.assert_not_called()
            self.assertEqual(main.messagebox.askyesno.call_count, 3)
            self.assertEqual(app.data[group]["now"], "日本 0")

    def test_recovery_sections_and_cooldown_keep_other_components_untouched(self):
        app = self.app
        app.select_page(5)
        with patch.object(app, "launch_multi") as launch, patch.object(app, "check_updates") as update, \
                patch.object(app, "restore_config") as backup, patch.object(app, "start_diagnostics") as inspect:
            for slot in ("claude", "muse", "google", "codex", "other"):
                app.home.surface.activate("pick/" + slot)
                app.recovery_button._command()
                launch.assert_called_with(probe_all=False, allow_switch=False, only_slot=slot, recovery=True)
            app.open_observation("muse")
            app.recovery_button._command()
            launch.assert_called_with(probe_all=False, allow_switch=False, only_slot="muse", recovery=True)
            app.select_page(2, settings_section="routes")
            app.recovery_button._command()
            inspect.assert_called_once_with(repair_scope="routes")
            app._show_settings_section("update")
            app.recovery_button._command()
            update.assert_called_once_with(manual=True)
            app._show_settings_section("backup")
            app.recovery_button._command()
            backup.assert_called_once()
            app.select_page(1)
            app.recovery_button._command()
            inspect.assert_called_with(repair_scope="diagnostics")
        main.messagebox.askyesno.assert_not_called()
        with patch("main.threading.Thread") as worker:
            app.group_retry_until[app.s.route_bindings["claude"]] = time.monotonic() + 91
            app.recover("claude")
            self.assertIn("冷却", app.status.get())
            worker.assert_not_called()

    def _fixture_minimax(self, selected=("minimax.chat",)):
        app = self.app
        domains = tuple(d for d in monitor.DEFAULT_DOMESTIC_DOMAINS if d != monitor.MINIMAX_API)
        app.s = replace(app.s, domestic_domains=domains, applied_domestic_domains=domains,
                        domestic_probe_domains=selected, probe_panel_expanded=True)
        app.live_rules = standard_rules(app.s)
        app.domestic_domains_var.set(", ".join(domains))
        app._refresh_domestic_probe_vars()
        app._set_probe_panel_visibility()
        api = main.Controller.return_value
        api.configs.return_value = app.runtime
        api.rules.return_value = app.live_rules
        api.proxies.return_value = app.data
        issue = diagnostics.minimax_gap_finding(app.s, app.live_rules)
        report = diagnostics.DiagnosticReport(datetime.now(), (issue,) if issue else (),
                                              diagnostics.current_evidence(api, app.s))
        self.assertFalse(app._repair_draft())
        return report, api

    def test_recovery_partial_label_and_repeated_navigation_stay_in_sync(self):
        app = self.app
        report, _ = self._fixture_minimax()
        chip = app.domestic_probe_chips["minimax"]
        self.assertIn("1/2", chip.label.cget("text"))
        app.s = monitor.with_minimax_rule(app.s)
        app._refresh_domestic_probe_vars()
        self.assertIn("1/3", chip.label.cget("text"))
        app._home_action("manage", "domestic")
        self.assertTrue(app.s.probe_panel_expanded)
        self.assertEqual(app._recovery_target().scope, "domestic")
        app.select_page(3)
        app.show_diagnostics(report)
        app.diagnostic_next()
        self.assertEqual(app.active_page, 0)
        self.assertTrue(app.s.probe_panel_expanded)
        app.focus_route("domestic")
        self.assertFalse(app.s.probe_panel_expanded)

    def test_recovery_unsaved_group_navigation_keeps_original_action(self):
        app = self.app
        app.select_page(0)
        app.open_probe_selector(True)
        with patch.object(app, "save_group_timing", return_value=False):
            app.focus_route("codex")
        self.assertEqual(app._recovery_target().scope, "domestic")
        app.activate_group("missing")
        self.assertEqual(app._recovery_target().scope, "domestic")

    def test_recovery_button_follows_last_saved_group_not_a_previous_card(self):
        app = self.app
        app.select_page(0)
        app._recovery_focus = "google"
        app.s = replace(app.s, group=app.s.route_bindings["codex"])
        self.assertEqual(app._recovery_target().scope, "codex")
        app.s = replace(app.s, group="google")
        self.assertEqual(app._recovery_target().scope, "diagnostics")

    def test_recovery_mode_recheck_keeps_domestic_cooldown(self):
        app = self.app
        report, api = self._fixture_minimax()
        mode = diagnostics.Finding("规则", "warning", "等待", "settings", "runtime.mode_global")
        report = replace(report, findings=(mode,))
        app.select_page(3)
        app.show_diagnostics(report)
        app.domestic_retry_until = time.monotonic() + 88
        main.messagebox.askyesno.return_value = True
        with patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)), \
                patch("main.require_current_evidence"), patch("main.run_diagnostics", return_value=report) as run:
            app.repair_diagnostics()
            self.drain_events()
        api.set_mode.assert_called_once_with("rule")
        self.assertGreater(run.call_args.kwargs["domestic_retry_after"], 85)
        self.assertFalse(run.call_args.kwargs.get("routing_only"))

    def test_recovery_footer_never_applies_optional_minimax_in_a_general_repair(self):
        app = self.app
        report, api = self._fixture_minimax()
        app.select_page(3)
        app.show_diagnostics(report)
        app.domestic_health.clear()
        api.delay.return_value = 75
        with patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)), \
                patch.object(app, "repair_diagnostics") as repair:
            app.recover()
            self.drain_events()
            repair.assert_not_called()
        main.messagebox.askyesno.assert_not_called()
        api.delay.assert_called_once_with("DIRECT", url="https://api.minimax.chat/v1/models",
                                         timeout_ms=15000, expected="200-499")

    def test_recovery_diagnostic_pause_blocks_manual_direct_and_diagnostic_rechecks(self):
        app = self.app
        report, api = self._fixture_minimax()
        pause = diagnostics.Finding("测试", "warning", "暂停", "domestic", "domestic.paused", retry_after=42)
        report = replace(report, findings=(pause,))
        app.show_diagnostics(report)
        deadline = app.domestic_retry_until
        self.assertGreater(deadline, time.monotonic() + 40)
        app.show_diagnostics(report)
        self.assertEqual(deadline, app.domestic_retry_until)
        with patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)), \
                patch("main.run_diagnostics", return_value=report) as run:
            app.recover("domestic")
            self.assertIn("秒后", app.status.get())
            api.delay.assert_not_called()
            app.start_diagnostics()
            self.assertGreater(run.call_args.kwargs["domestic_retry_after"], 0)

    def test_newly_opened_provider_grid_uses_the_visible_width_before_its_first_map(self):
        app = self.app
        saved = app.s
        try:
            app.s = replace(saved, probe_panel_expanded=False)
            app._set_probe_panel_visibility()
            collapsed_width = app.probe_selector_btn.content_width()
            self.assertIn("已选", app.probe_selector_btn.label.cget("text"))
            cell = max(c.winfo_reqwidth() for c in app.domestic_probe_chips.values()) + 6
            with patch.object(app._probe_grid, 'winfo_width', return_value=1), \
                    patch.object(app.route_grid, 'winfo_width', return_value=cell*5):
                app.s = replace(saved, probe_panel_expanded=True)
                app._set_probe_panel_visibility()
                self.assertEqual(app._probe_columns, 5)
                self.assertEqual(app.probe_selector_btn.content_width(), collapsed_width)
                self.assertIn("收起国产测速", app.probe_selector_btn.label.cget("text"))
        finally:
            app.s = saved
            app._set_probe_panel_visibility()

    def test_domestic_panel_distinguishes_empty_first_run_repeat_and_failure(self):
        app = self.app
        app.domestic_health = {}
        app.s = replace(app.s, domestic_probe_domains=())
        app._refresh_domestic_probe_vars()
        bar = app.repair_direct_btn.master
        self.assertFalse(bar.winfo_manager())
        self.assertIn('勾选', app.direct_note.get())
        app.s = replace(app.s, domestic_probe_domains=('deepseek.com',))
        app._refresh_domestic_probe_vars()
        self.assertEqual(bar.winfo_manager(), 'grid')
        self.assertEqual(app.repair_direct_btn.label.cget('text'), '测试已选模型')
        for ok, label in ((True, '重新测速'), (False, '修复并复测')):
            app.domestic_health = {'deepseek.com': {'ok': ok}}
            app._direct_feedback()
            self.assertEqual(app.repair_direct_btn.label.cget('text'), label)
        for width, row in ((250, 1), (900, 0)):
            app._fit_direct_actions(SimpleNamespace(width=width*app.scale))
            self.assertEqual(bar.grid_info()['row'], row)
        app.s = replace(app.s, domestic_probe_domains=())
        app._refresh_domestic_probe_vars()
        self.assertFalse(bar.winfo_manager())
        self.assertFalse(app.repair_minimax_btn.winfo_manager())

    def test_recovery_direct_retest_only_selected_never_opens_override(self):
        app = self.app
        report, api = self._fixture_minimax()
        app.domestic_health = {"minimax.chat": {"ok": False, "detail": "旧结果"}}
        app._direct_feedback()
        self.assertIn("api.minimax.chat", app.direct_note.get())
        self.assertEqual(app.repair_minimax_btn.winfo_manager(), "grid")
        api.delay.return_value = 75
        before = self.file.read_bytes()
        with patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)), patch.object(app, "configure_override") as apply:
            app.repair_direct_btn._command()
            app.repair_direct_btn._command()
            self.drain_events()
            apply.assert_not_called()
        api.delay.assert_called_once_with("DIRECT", url="https://api.minimax.chat/v1/models",
                                         timeout_ms=15000, expected="200-499")
        api.switch.assert_not_called()
        self.assertEqual(app.domestic_health, {"minimax.chat": {"ok": True, "detail": "75 ms"}})
        self.assertIn("1/1 可达", app.status.get())
        self.assertIn("api.minimax.cn 暂无直连规则", app.direct_note.get())
        self.assertEqual(self.file.read_bytes(), before)
        self.assertIsNotNone(diagnostics.diagnostic_repair_plan(report))

    def test_recovery_domestic_timeouts_need_consent_and_respect_explicit_empty(self):
        app = self.app
        _, api = self._fixture_minimax()
        app.domestic_health = {"minimax.chat": {"ok": False}}
        before = app.s
        api.delay.side_effect = [9900, 7800]
        with patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)):
            app.recover("domestic")
            self.drain_events()
            self.assertFalse(app.domestic_health["minimax.chat"]["ok"])
            self.assertIn("15 秒", app.repair_direct_btn.label.cget("text"))
            main.messagebox.askyesno.return_value = False
            app.recover("domestic")
            self.assertEqual(app.s, before)
            self.assertEqual(api.delay.call_count, 1)
            main.messagebox.askyesno.return_value = True
            app.recover("domestic")
            self.drain_events()
            self.assertEqual(app.s, replace(before, domestic_timeout_ms=15000))
            self.assertEqual(app.probe_timeout.get(), "15 秒")
            self.assertTrue(app.domestic_health["minimax.chat"]["ok"])
            app.domestic_retry_until = time.monotonic() + 60
            app.recover("domestic")
            self.assertIn("秒后", app.status.get())
            app.domestic_retry_until = 0
            app.s = replace(app.s, domestic_probe_domains=())
            app.recover("domestic")
            self.assertEqual(api.delay.call_count, 2)
            self.assertEqual(app.s.domestic_probe_domains, ())
            self.assertTrue(app.s.probe_panel_expanded)

    def test_recovery_no_repair_button_for_healthy_or_unrelated_reports(self):
        app = self.app
        app.select_page(3)
        report, _ = self._fixture_minimax()
        app.show_diagnostics(report)
        self.assertEqual(app.diagnostic_repair_btn.winfo_manager(), "pack")
        self.assertEqual(app.diagnostic_repair_btn.label.cget("text"), "修复直连")
        self.assertFalse(app.diagnostic_next_btn.winfo_manager())
        self.assertEqual(app.repair_minimax_btn.label.cget("text"), "核对直连规则…")
        older = replace(report.findings[0], level="info")
        other = diagnostics.Finding("其他线路", "warning", "等待核对", "google", "pool.outside")
        for findings in ((older,), (other, older), ()):
            app.show_diagnostics(replace(report, findings=findings))
            self.assertFalse(app.diagnostic_repair_btn.winfo_manager())
            if len(findings) == 2:
                self.assertEqual(app.diagnostic_next_btn.label.cget("text"), "查看 Google")
            else:
                self.assertIn("未发现异常", app.diagnostic_title.get())
                self.assertFalse(app.diagnostic_next_btn.winfo_manager())
        app.live_rules = standard_rules(Settings())
        app._direct_feedback()
        self.assertFalse(app.repair_minimax_btn.winfo_manager())
        self.assertNotIn("暂无直连规则", app.direct_note.get())
        main.messagebox.askyesno.assert_not_called()

    def test_recovery_minimax_no_upgrade_when_not_selected_including_empty_probes(self):
        app = self.app
        before = self.file.read_bytes()
        for selected in ((), ("deepseek.com",)):
            report, api = self._fixture_minimax(selected=selected)
            app.show_diagnostics(report)
            saved = app.s
            with patch.object(app, "configure_override") as apply, patch.object(app, "start_diagnostics") as run:
                self.assertFalse(app.diagnostic_repair_btn.winfo_manager())
                self.assertFalse(app.repair_minimax_btn.winfo_manager())
                self.assertNotIn("minimax", app.direct_note.get().lower())
                app.recover("minimax")
                app.repair_diagnostics()
                apply.assert_not_called()
                run.assert_not_called()
                api.switch.assert_not_called()
                main.messagebox.askyesno.assert_not_called()
            self.assertEqual(app.s, saved)
            self.assertEqual(app.s.domestic_probe_domains, selected)
            self.assertEqual(self.file.read_bytes(), before)

    def test_recovery_minimax_cancel_stale_and_unsaved_inputs_do_not_change_rules(self):
        app = self.app
        report, api = self._fixture_minimax()
        before = self.file.read_bytes()
        main.messagebox.askyesno.return_value = False
        with patch("main.run_diagnostics", return_value=report) as scan, \
                patch("main.threading.Thread", immediate_thread), patch.object(app, "configure_override") as apply:
            app.repair_minimax_btn._command()
            self.drain_events()
            self.assertTrue(scan.call_args.kwargs["routing_only"])
            main.messagebox.askyesno.assert_called_once()
            self.assertIn("重启 FlClash", main.messagebox.askyesno.call_args.args[1])
            self.assertEqual(main.messagebox.askyesno.call_args.kwargs["default"], "no")
            self.assertFalse(app.diagnostic_repairing)
            main.messagebox.askyesno.side_effect = lambda *a, **kw: setattr(app, "updating", True) or True
            app.repair_diagnostics()
            app.updating = False
            app.fields["update_repo"].set("example/draft")
            app.repair_diagnostics()
            apply.assert_not_called()
            api.set_mode.assert_not_called()
            self.assertEqual(self.file.read_bytes(), before)
            self.assertNotIn(monitor.MINIMAX_API, app.s.domestic_domains)

    def test_recovery_minimax_no_confirmation_on_page_change_or_mismatched_repair_scope(self):
        app = self.app
        report, _ = self._fixture_minimax()
        mismatch = diagnostics.Finding("其他分流", "error", "目标不符", "settings", "route.mismatch")
        with patch("main.run_diagnostics", side_effect=[report, replace(report, findings=(mismatch,))]), \
                patch("main.threading.Thread", immediate_thread), patch.object(app, "configure_override") as apply:
            app.recover("minimax")
            app.select_page(5)
            self.drain_events()
            app.recover("minimax")
            self.drain_events()
            main.messagebox.askyesno.assert_not_called()
            apply.assert_not_called()
            self.assertIsNone(app._repair_request)

    def test_recovery_minimax_preserves_selected_choices_until_success_and_rechecks(self):
        app = self.app
        report, api = self._fixture_minimax(selected=("minimaxi.com",))
        original = app.s
        new_settings = monitor.with_minimax_rule(original)
        main.messagebox.askyesno.return_value = True
        def validate(*args, **kwargs):
            self.assertEqual(kwargs["settings"].domestic_domains, new_settings.domestic_domains)
            self.assertEqual(app.s.domestic_domains, original.domestic_domains)
            api.rules.return_value = standard_rules(new_settings)
            return app.s.api, app.s.secret, app.data
        with patch("main.find_root", return_value=self.directory), \
                patch("main.check_current_profile", return_value=(1, "script", 11, 23)) as profile, \
                patch("main.capture_selections", return_value=(None, "")), \
                patch("main.find_executable", return_value="fixture"), \
                patch("main.stop_flclash", return_value=True) as stop, patch("main.start_flclash") as start, \
                patch("main.offline_lock", return_value=nullcontext()), patch("main.change_override", return_value=True) as change, \
                patch("main.wait_verify", side_effect=validate), \
                patch.object(app, "start_diagnostics") as check, patch("main.threading.Thread", immediate_thread):
            app.show_diagnostics(report)
            app.repair_diagnostics()
            self.drain_events()
            self.assertTrue(profile.call_args.kwargs["managed_only"])
            self.assertTrue(change.call_args.kwargs["managed_only"])
            self.assertIn(monitor.MINIMAX_API, change.call_args.args[1])
            stop.assert_called_once()
            start.assert_called_once()
            check.assert_called_once_with(after_repair=True)
        self.assertEqual(app.s.domestic_domains, new_settings.domestic_domains)
        self.assertEqual(app.s.applied_domestic_domains, new_settings.domestic_domains)
        self.assertEqual(app.s.domestic_probe_domains, original.domestic_probe_domains)
        self.assertIsNone(app._pending_minimax)
        self.assertFalse(app._has_domain_draft())
        self.assertFalse(app.repair_minimax_btn.winfo_manager())
        self.assertEqual(app.s.route_bindings, original.route_bindings)
        self.assertEqual(app.s.group_policies, original.group_policies)

    def test_recovery_minimax_rejects_foreign_template_without_persisting_anything(self):
        app = self.app
        report, _ = self._fixture_minimax()
        before = self.file.read_bytes()
        main.messagebox.askyesno.return_value = True
        with patch("main.find_root", return_value=self.directory), \
                patch("main.check_current_profile", side_effect=main.SetupError("未托管")), \
                patch("main.stop_flclash") as stop, patch("main.start_flclash") as start, \
                patch("main.change_override") as change, patch("main.threading.Thread", immediate_thread):
            app.show_diagnostics(report)
            app.repair_diagnostics()
            self.drain_events()
            stop.assert_not_called()
            start.assert_not_called()
            change.assert_not_called()
        self.assertNotIn(monitor.MINIMAX_API, app.s.domestic_domains)
        self.assertFalse(app.diagnostic_repairing or app.diagnostic_waiting)
        self.assertIsNone(app._pending_minimax)
        self.assertEqual(before, self.file.read_bytes())

    def test_strict_tun_is_optional_confirmed_and_never_persists_through_settings(self):
        app = self.app
        original = self.file.read_bytes()
        api = main.Controller.return_value
        version = {"version": "v1.19.33", "meta": True}
        tun = {"device": "fixture", "enable": True, "auto-route": True, "auto-detect-interface": True,
               "dns-mode": "", "dns-hijack": ["any:53"], "stack": "mixed"}
        runtime = {"mode": "rule", "tun": tun}
        off = strict_route_state(runtime, version)
        enabled = {"mode": "rule", "tun": {**tun, "strict-route": True}}
        on = strict_route_state(enabled, version)
        app.apply_runtime(runtime, {}, strict=off)
        self.assertTrue(app.strict_tun_sw._enabled)
        self.assertIn("推断", app.strict_tun_hint.get())
        def click(value):
            app.strict_tun.set(value)
            app.set_strict_tun()
        with patch("main.threading.Thread", immediate_thread), patch("main.messagebox.askyesno") as confirm:
            confirm.return_value = False
            click(True)
            self.assertIn("整机网络可能短暂中断", confirm.call_args.args[1])
            self.assertEqual(confirm.call_args.kwargs["default"], "no")
            self.assertFalse(app.strict_tun.get())
            main.Controller.assert_not_called()
            def stale(*args, **kwargs):
                app.apply_runtime(enabled, {}, strict=on)
                return True
            confirm.side_effect = stale
            click(True)
            main.Controller.assert_not_called()
            confirm.side_effect = None
            confirm.return_value = True
            api.set_strict_route.return_value = (runtime, off)
            click(False)
            self.assertTrue(app.strict_tun.get())
            self.drain_events()
            self.assertFalse(app.strict_tun.get())
            self.assertTrue(app.tun.get())
            self.assertEqual(api.set_strict_route.call_args.args, (False, on))
            app.apply_runtime({"tun": {"enable": False}}, {})
            self.assertFalse(app.strict_tun_sw._enabled)
            click(True)
            api.set_strict_route.assert_called_once()
            api.set_tun.assert_not_called()
            api.set_mode.assert_not_called()
        self.assertEqual(self.file.read_bytes(), original)

    def test_runtime_controls_confirm_once_and_read_back_instead_of_optimistic_changes(self):
        app = self.app
        api = main.Controller.return_value
        runtime = {"mode": "rule", "tun": {"enable": False}}
        app.apply_runtime(runtime, {})
        main.messagebox.askyesno.return_value = False
        with patch("main.threading.Thread", immediate_thread):
            app.tun.set(True)
            app.set_tun()
            app.set_core_mode("direct")
            self.assertFalse(app.tun.get())
            self.assertEqual(app.runtime_mode_seg.get(), "rule")
            api.set_mode.assert_not_called()
            api.set_tun.assert_not_called()
            main.messagebox.askyesno.return_value = True
            api.set_tun.return_value = {"mode": "rule", "tun": {"enable": True}}
            app.tun.set(True)
            app.set_tun()
            app.set_core_mode("global")
            self.assertTrue(app.runtime_busy)
            self.assertFalse(app.tun.get())
            self.drain_events()
            api.set_tun.assert_called_once_with(True)
            api.set_mode.assert_not_called()
            self.assertTrue(app.tun.get())
            api.set_mode.side_effect = ValueError("control unavailable")
            app.set_core_mode("direct")
            self.drain_events()
            self.assertIn("待核验", app.runtime_status_var.get())
            self.assertEqual(app.runtime_mode_seg.get(), "")
            self.assertIsNone(app._current_tun())
            self.assertFalse(app.runtime_tun_sw._enabled)
            self.assertFalse(app.strict_tun_sw._enabled)
            self.assertFalse(app.runtime_busy)
            api.configs.return_value = {"mode": "global", "tun": {"enable": False}}
            App.refresh_runtime(app, manual=True)
            self.drain_events()
            self.assertEqual(app.runtime_mode_seg.get(), "global")
            self.assertFalse(app._home_failed_runtime)
            self.assertTrue(app.runtime_tun_sw._enabled)
            self.assertFalse(app.tun.get())
            self.assertIsNone(app.live_rules)

    def test_strict_route_readback_failure_marks_home_unconfirmed_and_never_retries(self):
        app = self.app
        api = main.Controller.return_value
        runtime = {"mode": "rule", "tun": {"enable": True, "auto-route": True, "auto-detect-interface": True,
                                          "device": "fixture", "stack": "mixed", "dns-mode": "",
                                          "dns-hijack": ["any:53"]}}
        status = strict_route_state(runtime, {"meta": True, "version": "v1.19.33"})
        app.select_page(5)
        app.apply_runtime(runtime, {}, strict=status)
        app._refresh_home()
        self.assertTrue(app.home.surface.model.connected)
        api.set_strict_route.side_effect = TimeoutError("no readback")
        with patch("main.threading.Thread", immediate_thread), patch("main.messagebox.askyesno", return_value=True):
            app.strict_tun.set(True)
            app.set_strict_tun()
            self.drain_events()
            self.assertTrue(app._home_failed_runtime)
            self.assertFalse(app.home.surface.model.connected)
            self.assertFalse(app.home.surface.model.line("codex").controls)
            self.assertFalse(app.strict_tun_sw._enabled)
            self.assertFalse(app.runtime_tun_sw._enabled)
            self.assertIsNone(app.live_rules)
            self.assertIsNone(app._current_tun())
            app.strict_tun.set(True)
            app.set_strict_tun()
            self.drain_events()
            api.set_strict_route.assert_called_once()
        app.apply_runtime(runtime, {}, strict=status)
        app._refresh_home()
        self.assertTrue(app.home.surface.model.connected)
        self.assertTrue(app.strict_tun_sw._enabled)

    def test_runtime_error_and_old_refresh_never_replace_newer_state(self):
        app = self.app
        with patch("main.threading.Thread", immediate_thread):
            api = main.Controller.return_value
            api.configs.return_value = {"mode": "direct"}
            App.refresh_runtime(app, manual=True)
            app.runtime_revision += 1
            self.drain_events()
            self.assertEqual(app.runtime["mode"], "rule")
            self.assertFalse(app.runtime_loading)
            api.configs.side_effect = OSError("offline")
            App.refresh_runtime(app, manual=True)
            self.drain_events()
            self.assertFalse(app.runtime)
            self.assertIsNone(app.live_rules)
            self.assertIn("读取失败", app.runtime_status_var.get())

    def test_cancelled_application_restores_before_finishing_and_never_writes(self):
        app = self.app
        group = app.s.group
        calls = []

        def fake_stop(exe, token, progress):
            token.set()
            calls.append("stop")
            return True

        with patch("main.find_root", return_value=self.directory), \
                patch("main.find_executable", return_value="fixture"), \
                patch("main.stop_flclash", side_effect=fake_stop), \
                patch("main.start_flclash", side_effect=lambda _: calls.append("restart")), \
                patch("main.offline_lock", return_value=nullcontext()), \
                patch("main.change_override") as change, patch("main.check_current_profile"), \
                patch("main.threading.Thread", immediate_thread):
            app.configure_override(restore=True, confirmed=True)
            self.assertEqual(calls, ["stop", "restart"])
            self.assertEqual(self.drain_events(), 1)
            change.assert_not_called()
        self.assertTrue(app.s.domestic_rules_verified)
        self.assertEqual(app.s.group, group)
        self.assertIn("已取消", app.status.get())
        self.assertIsNone(app.override_cancel)

    def test_legacy_confirmation_rechecks_files_before_stop_and_binds_the_transaction(self):
        app = self.app
        api = main.Controller.return_value
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(app.s)
        api.proxies.return_value = app.data
        current = diagnostics.current_evidence(api, app.s)
        issue = diagnostics.Finding("旧双出站", "error", "旧脚本", "settings", "route.legacy_pair")
        report = diagnostics.DiagnosticReport(datetime.now(), (issue,), current, legacy_upgrade="proof")
        main.messagebox.askyesno.return_value = True
        with patch("main.find_root", return_value=self.directory), \
                patch("main.check_current_profile", return_value=(1, "script", 11, 23)), \
                patch("main.capture_selections", return_value=(None, "")), \
                patch("main.pending_legacy_upgrade", side_effect=["changed", "proof"]) as pending, \
                patch("main.find_executable", return_value="fixture"), \
                patch("main.stop_flclash", return_value=True) as stop, patch("main.start_flclash") as start, \
                patch("main.offline_lock", return_value=nullcontext()), patch("main.change_override") as change, \
                patch("main.wait_verify", return_value=(app.s.api, app.s.secret, app.data)), \
                patch.object(app, "start_diagnostics") as check, patch("main.threading.Thread", immediate_thread):
            app.show_diagnostics(report)
            app.repair_diagnostics()
            self.drain_events()
            pending.assert_called_once()
            stop.assert_not_called()
            change.assert_not_called()
            self.assertIn("未重启", app.status.get())
            app.show_diagnostics(report)
            app.repair_diagnostics()
            self.drain_events()
            self.assertEqual(pending.call_count, 2)
            stop.assert_called_once()
            start.assert_called_once()
            self.assertEqual(change.call_args.kwargs["expected_legacy"], "proof")
            self.assertTrue(change.call_args.kwargs["managed_only"])
            check.assert_called_once_with(after_repair=True)

    def test_stale_override_repair_cannot_stop_or_write_and_unchanged_recheck_is_blocked(self):
        app = self.app
        api = main.Controller.return_value
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(app.s)
        api.proxies.return_value = app.data
        issue = diagnostics.Finding("规则", "warning", "待确认", "settings", "route.mismatch")
        report = diagnostics.DiagnosticReport(datetime.now(), (issue,), "old-evidence")
        app.show_diagnostics(report)
        main.messagebox.askyesno.return_value = True
        with patch("main.find_root", return_value=self.directory), patch("main.stop_flclash") as stop, \
                patch("main.check_current_profile") as profile, patch("main.change_override") as change, \
                patch("main.threading.Thread", immediate_thread):
            app.repair_diagnostics()
            self.drain_events()
            profile.assert_called_once_with(self.directory, restore=False, managed_only=True)
            stop.assert_not_called()
            change.assert_not_called()
        self.assertFalse(app.diagnostic_repairing)
        self.assertFalse(app.diagnostic_waiting)
        self.assertIn("重新自查", app.status.get())
        app._handle_event(("override_written", "old-evidence"))
        app.show_diagnostics(report)
        self.assertEqual(app.diagnostic_report.findings[0].code, "route.repair_unchanged")
        self.assertIsNone(diagnostics.diagnostic_repair_plan(app.diagnostic_report))

    def test_confirmation_dismisses_if_report_changed_while_dialog_open(self):
        app = self.app
        issue = diagnostics.Finding("规则", "warning", "待确认", "settings", "route.mismatch")
        app.show_diagnostics(diagnostics.DiagnosticReport(datetime.now(), (issue,), "fixture"))
        main.messagebox.askyesno.side_effect = lambda *a, **kw: app.show_diagnostics(None) or True
        with patch.object(app, "configure_override") as configure:
            app.repair_diagnostics()
            configure.assert_not_called()
        self.assertFalse(app.diagnostic_repairing)
        self.assertIn("重新自查", app.status.get())

    def test_successful_repair_rechecks_once_and_keeps_the_secret_hidden(self):
        app = self.app
        data = example_data()
        api = main.Controller.return_value
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(app.s)
        api.proxies.return_value = data
        current = diagnostics.current_evidence(api, app.s)
        issue = diagnostics.Finding("规则", "warning", "待确认", "settings", "route.mismatch")
        app.show_diagnostics(diagnostics.DiagnosticReport(datetime.now(), (issue,), current))
        main.messagebox.askyesno.return_value = True
        verified = ("http://127.0.0.1:9088", "fixture", data)
        with patch("main.find_root", return_value=self.directory), \
                patch("main.find_executable", return_value="fixture"), \
                patch("main.stop_flclash", return_value=True), patch("main.start_flclash") as restart, \
                patch("main.offline_lock", return_value=nullcontext()), \
                patch("main.change_override", return_value=True) as change, \
                patch("main.check_current_profile", return_value=(1, "standard", None, 23)), \
                patch("main.wait_verify", return_value=verified), patch.object(app, "start_diagnostics") as check, \
                patch("main.threading.Thread", immediate_thread):
            app.repair_diagnostics()
            self.drain_events()
            check.assert_called_once_with(after_repair=True)
            change.assert_called_once()
            restart.assert_called_once()
            api.set_mode.assert_not_called()
        self.assertTrue(app.secret_entry.cget("show"))
        self.assertEqual(app.s.applied_domestic_domains, app.s.domestic_domains)
        self.assertEqual(app.s.api, verified[0])

    def test_apply_observes_before_stop_and_publishes_latest_status_without_switch(self):
        app = self.app
        group = app.s.route_bindings["other"]
        codex = app.s.group
        data = example_data()
        data["香港 A"] = {"type": "Vless"}
        data[codex] = selector("日本 1", "香港 A")
        app.s = load_settings({"group": group, "group_policies": {
            codex: {"regions": ["日本"], "auto_switch_enabled": False},
            group: {"regions": ["日本"], "monitor_enabled": True}}})
        app.apply_node_snapshot(data)
        live = deepcopy(data)
        live[codex]["now"] = "香港 A"
        api = main.Controller.return_value
        api.configs.return_value = {"mode": "rule"}
        api.rules.return_value = standard_rules(app.s)
        api.proxies.return_value = live
        snapshot = flclash_setup.SelectionSnapshot((1, "standard", None, 26), (), {codex: "日本 1"}, {})
        steps = []

        def capture(*args, **kwargs):
            self.assertTrue(app.switch_lock.locked())
            steps.append("capture")
            return snapshot, ""

        def write(*args, **kwargs):
            self.assertIs(kwargs["selections"], snapshot)
            steps.append("write")
            return True

        with patch("main.find_root", return_value=self.directory), \
                patch("main.find_executable", return_value="fixture"), \
                patch("main.check_current_profile", return_value=snapshot.profile), \
                patch("main.capture_selections", side_effect=capture), \
                patch("main.stop_flclash", side_effect=lambda *_: steps.append("stop") or True), \
                patch("main.start_flclash", side_effect=lambda *_: steps.append("start")), \
                patch("main.offline_lock", return_value=nullcontext()), \
                patch("main.change_override", side_effect=write), \
                patch("main.wait_verify", return_value=(app.s.api, "", data)), \
                patch("main.threading.Thread", immediate_thread):
            app.configure_override(confirmed=True)
            self.drain_events()
        self.assertEqual(steps, ["capture", "stop", "write", "start"])
        self.assertEqual(app.s.group, group)  # Do not silently focus Google after applying.
        self.assertEqual(app.route_cards["codex"]._node, "香港 A")
        self.assertIn("覆写后首次读取时节点不在候选范围内", app.initial_pools[("codex", codex)])
        self.assertIn("不在候选范围内", main.messagebox.showinfo.call_args.args[1])
        self.assertFalse(group_policy(app.s, codex)["auto_switch_enabled"])
        api.switch.assert_not_called()

    def _open_startup_fixture(self, **kwargs):
        from test_startup_regions import ControllerFixture, fixture

        app = self.app
        app.s, data = fixture(**kwargs)
        backend = ControllerFixture(app.s, data)
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.addCleanup(setattr, app, "_startup_regions", None)
        stack.enter_context(patch("main.Controller", backend.connect))
        stack.enter_context(patch("monitor.Controller", backend.connect))
        stack.enter_context(patch("main.threading", SimpleNamespace(Thread=immediate_thread, Event=threading.Event)))
        stack.enter_context(patch.object(app, "_poll_subscriptions"))
        app._reset_connection()
        app._startup_regions = main.StartupRegions(app.s, time.monotonic())
        app.runtime = {"mode": "rule"}
        app.live_rules = standard_rules(app.s)
        app.live_other_target = app.s.route_bindings["other"]
        app.update_live_route_conflicts()
        app.runtime_next_due = app.quality_next_due = time.monotonic() + 120
        app._refresh_group_timing()
        App.launch(app, "refresh")
        self.drain_events()
        app.select_page(5)
        return backend

    def test_startup_returns_only_once_with_no_daily_automation_and_reads_back_every_panel(self):
        app = self.app
        before = self.file.read_bytes()
        backend = self._open_startup_fixture()
        group = app.s.group
        home = app.home.surface
        self.assertEqual(app.hero_node_var.get(), "英国 01")
        self.assertEqual(home.model.automatic, 0)
        self.assertEqual(home.model.startup_groups, 1)
        home.paint(round(920 * home.scale), 720)
        self.assertIn("pause", home.hits)
        self.assertEqual(home._switch_labels[0], "仅启动时选点")
        self.assertIn("自动切换总开关", [home.itemcget(i, "text") for i in home.find_all() if home.type(i) == "text"])
        app._schedule_background()
        self.drain_events()
        self.assertEqual(backend.writes, [(group, "美国 01")])
        self.assertEqual(app.hero_node_var.get(), "美国 01")
        self.assertEqual(app.route_cards["codex"]._node, "美国 01")
        self.assertEqual(home.model.line("codex").node, "美国 01")
        self.assertIn("已回到所选地区", app.summary.get())
        self.assertFalse(group_policy(app.s, group)["monitor_enabled"])
        self.assertFalse(group_policy(app.s, group)["auto_switch_enabled"])
        backend.data[group]["now"] = "英国 01"
        App.launch(app, "sync")
        self.drain_events()
        app._schedule_background()
        self.drain_events()
        self.assertEqual(len(backend.writes), 1)
        self.assertEqual(home.model.line("codex").node, "英国 01")
        self.assertEqual(self.file.read_bytes(), before)

    def test_startup_catches_delayed_core_restore_without_waiting_for_hourly_measurement(self):
        app = self.app
        backend = self._open_startup_fixture(now="美国 01", enabled=True, auto=True)
        group = app.s.group
        app._schedule_background()
        self.drain_events()
        self.assertFalse(backend.writes)
        self.assertLess(app.next_node_sync - time.monotonic(), 2)
        app.route_next_due[group] = time.monotonic() + 3600
        backend.data[group]["now"] = "英国 01"
        App.launch(app, "sync")
        self.drain_events()
        app._schedule_background()
        self.drain_events()
        self.assertEqual(backend.writes, [(group, "美国 01")])
        self.assertEqual(app.route_cards["codex"]._node, "美国 01")
        self.assertGreater(app._next_group_due(group) - time.monotonic(), 3500)

    def test_startup_full_override_rechecks_original_areas_on_a_new_snapshot(self):
        app = self.app
        backend = self._open_startup_fixture()
        group = app.s.group
        app._startup_regions = None
        # This is the verified result event, with no real override or restart.
        app.accept(("bind_result", app.generation, deepcopy(backend.data), True, False))
        self.assertEqual(set(app._startup_regions.remaining), {group})
        self.assertFalse(app._startup_regions.pending)
        self.assertEqual(app.next_node_sync, 0)
        self.assertFalse(backend.writes)
        app.runtime = {"mode": "rule"}
        app.live_rules = standard_rules(app.s)
        app.update_live_route_conflicts()
        app.runtime_next_due = app.quality_next_due = time.monotonic() + 120
        with patch.object(app, "launch", wraps=App.launch.__get__(app)):
            for _ in range(3):
                app._schedule_background()
                self.drain_events()
        self.assertEqual(backend.writes, [(group, "美国 01")])
        self.assertEqual(app.home.surface.model.line("codex").node, "美国 01")
        self.assertFalse(group_policy(app.s, group)["auto_switch_enabled"])

    def test_startup_bind_or_single_rule_repair_is_not_a_new_area_request(self):
        app = self.app
        backend = self._open_startup_fixture()
        for flags in ((), (True, True)):
            app._startup_regions = None
            app.accept(("bind_result", app.generation, deepcopy(backend.data), *flags))
            self.assertIsNone(app._startup_regions)
            self.assertFalse(backend.writes)

    def test_startup_ambiguous_profile_is_visible_and_recovers_in_tray(self):
        from subscription_summary import StartupProfile

        app = self.app
        backend = self._open_startup_fixture()
        group = app.s.group
        app.select_page(0)
        initial = dict(app.initial_pools)
        with patch("main.read_startup_profile", return_value=StartupProfile()):
            App.launch(app, "sync")
            self.drain_events()
            app._schedule_background()
            self.drain_events()
            self.assertFalse(backend.writes)
            status = app._diagnostic_options()["startup_status"][("codex", group)]
            self.assertIn("核实当前订阅", status)
            self.assertNotIn("英国 01", status)
            self.assertEqual(app.initial_pools, initial)
        with patch("main.read_startup_profile", return_value=StartupProfile(1, (1, 2, 3), {})):
            App.launch(app, "sync")
            self.drain_events()
            app._schedule_background()
            self.drain_events()
        self.assertEqual(backend.writes, [(group, "美国 01")])
        self.assertNotIn("startup_status", app._diagnostic_options())
        self.assertEqual(app.initial_pools, initial)

    def test_startup_late_native_manual_choice_in_tray_wins_over_existing_goal(self):
        from subscription_summary import StartupProfile

        app = self.app
        backend = self._open_startup_fixture()
        app.select_page(0)
        for node in ("英国 01", "🇬🇧 London 02"):
            backend.data[app.s.group]["now"] = node
            source = StartupProfile(4, (1, 2, 3), {app.s.group: node})
            with patch("main.read_startup_profile", return_value=source):
                App.launch(app, "sync")
                self.drain_events()
        app._schedule_background()
        self.drain_events()
        self.assertFalse(backend.writes)
        self.assertFalse(backend.queries)
        self.assertEqual(app.route_cards["codex"]._node, "🇬🇧 London 02")

    def test_startup_missed_dispatch_does_not_consume_a_group(self):
        app = self.app
        backend = self._open_startup_fixture()
        with patch.object(app, "launch_multi") as refused:
            app._schedule_background()
            refused.assert_called_once()
            self.assertEqual(app._startup_regions.pending, {app.s.group})
            self.assertIsNone(app._startup_regions.batch)
        app._schedule_background()
        self.drain_events()
        self.assertEqual(backend.writes, [(app.s.group, "美国 01")])

    def test_startup_pause_even_with_no_daily_automation_cancels_this_launch(self):
        app = self.app
        backend = self._open_startup_fixture()
        home = app.home.surface
        home.activate("pause")
        self.assertTrue(app.s.paused)
        home.activate("pause")
        self.assertFalse(app.s.paused)
        app._schedule_background()
        self.drain_events()
        self.assertFalse(backend.writes)
        self.assertFalse(backend.queries)

    def test_failed_pause_then_immediate_resume_does_not_revive_startup(self):
        app = self.app
        with patch("main.selection_origin", return_value=None), patch("main.read_startup_profile", return_value=None):
            backend = self._open_startup_fixture()
        with patch("main.write_config_json", side_effect=OSError("read only")):
            app.toggle_pause()
        self.assertTrue(app.s.paused)
        app.toggle_pause()
        self.assertFalse(app.s.paused)
        app._schedule_background()
        self.drain_events()
        self.assertFalse(backend.queries or backend.writes)

    def test_startup_waits_for_verified_route_and_never_overwrites_manual_choice(self):
        app = self.app
        backend = self._open_startup_fixture()
        app.live_rules = []
        app.update_live_route_conflicts()
        app._schedule_background()
        self.drain_events()
        self.assertFalse(backend.writes)
        self.assertFalse(backend.queries)
        with patch.object(app, "launch", wraps=App.launch.__get__(app)):
            app.manual_node("🇺🇸 US 02")
        self.drain_events()
        self.assertEqual(backend.writes, [(app.s.group, "🇺🇸 US 02")])
        app.live_rules = standard_rules(app.s)
        app.update_live_route_conflicts()
        backend.data[app.s.group]["now"] = "英国 01"
        App.launch(app, "sync")
        self.drain_events()
        app._schedule_background()
        self.drain_events()
        self.assertEqual(len(backend.writes), 1)

    def test_startup_manual_preemption_still_restores_the_other_group(self):
        app = self.app
        backend = self._open_startup_fixture()
        g = app.s.group
        google = app.s.route_bindings["google"]
        app.s.group_policies[google] = dict(regions=["英国"], monitor_enabled=False, auto_switch_enabled=False)
        backend.data[google] = selector("美国 01", "英国 01")
        app._startup_regions = main.StartupRegions(app.s, time.monotonic())
        app.apply_node_snapshot(deepcopy(backend.data))
        scheduled = []
        def postpone(target, **kwargs):
            return SimpleNamespace(start=lambda: scheduled.append(target))
        with patch("main.threading", SimpleNamespace(Thread=postpone, Event=threading.Event)):
            app._schedule_background()
        self.assertEqual(len(scheduled), 1)
        self.assertTrue(app.busy)
        with patch.object(app, "launch", wraps=App.launch.__get__(app)):
            app.manual_node("🇺🇸 US 02")
        scheduled.pop()()
        self.drain_events()
        app._schedule_background()
        self.drain_events()
        self.assertEqual(backend.writes, [(g, "🇺🇸 US 02"), (google, "英国 01")])
        self.assertEqual(app.route_cards["google"]._node, "英国 01")
        self.assertEqual(app.route_cards["codex"]._node, "🇺🇸 US 02")

    def test_confirmed_manual_choice_supersedes_only_a_pending_startup_warning(self):
        app = self.app
        backend = self._open_startup_fixture()
        group = app.s.group
        backend.on_write = lambda *_: None
        app._schedule_background()
        self.drain_events()
        self.assertTrue(app.route_results[group].pending)
        self.assertEqual(app.route_cards["codex"]._node, "英国 01")
        backend.on_write = None
        with patch.object(app, "launch", wraps=App.launch.__get__(app)):
            app.manual_node("🇺🇸 US 02")
        self.drain_events()
        self.assertEqual(backend.writes, [(group, "美国 01"), (group, "🇺🇸 US 02")])
        self.assertEqual(app.route_cards["codex"]._node, "🇺🇸 US 02")
        self.assertIsNone(getattr(app.route_results.get(group), "pending", None))

    def test_startup_keeps_real_exit_separate_from_candidates_in_both_views(self):
        app = self.app
        group = app.s.group
        data = example_data()
        data["香港 1"] = {"type": "Vless"}
        data[group] = selector("香港 1", "日本 1")
        app.s = load_settings({"group": group, "group_policies": {
            group: {"regions": ["日本"], "auto_switch_enabled": False}}})
        before = self.file.read_bytes()
        app.accept(("result", app.generation, data, None, "连接成功", True, group))
        self.assertEqual(app.hero_node_var.get(), "香港 1")
        self.assertEqual(app.route_cards["codex"]._node, "香港 1")
        self.assertIn("不在候选内", app.stats.get())
        self.assertEqual([row[0] for row in app.card_grid._items], ["日本 1"])
        self.assertFalse(any(row[5] for row in app.card_grid._items))
        self.assertEqual(self.file.read_bytes(), before)
        app.launch.assert_not_called()
        app.switch_view_mode("table")
        self.assertEqual(list(app._table_rows), ["日本 1"])
        self.assertFalse(app._table_rows["日本 1"][4])
        data = deepcopy(data)
        data[group]["now"] = "日本 1"
        app.accept(("node_snapshot", app.generation, data))
        self.assertTrue(app._table_rows["日本 1"][4])
        self.assertNotIn("不在候选内", app.stats.get())
        self.assertEqual(app.hero_node_var.get(), "日本 1")

    def test_catalog_reading_visible_across_groups_only_as_an_expiring_reference(self):
        app, data = self.app, example_data()
        group = app.s.group
        app.s = replace(app.s, regions=("日本",), view_mode="table")
        data[group] = selector("日本 3", "日本 1")
        app.accept(("result", app.generation, data, None, "", True, group))
        probe = app.inventory.probe
        probe.labels(app)
        name = "日本 3"
        until = time.monotonic() + 600
        probe.samples[name, "Other"] = (until, 91, "success", app.data[name].get("id"))
        before = dict(app.route_results)
        app.sync_focused_node()
        app.render()
        self.assertEqual(app.hero_delay_var.get(), "参考 91 ms")
        self.assertEqual(app._table_rows[name][1], "参考 91 ms")
        self.assertEqual(app.route_cards["codex"]._delay, "参考 91 ms")
        self.assertNotIn(name, app.values)
        self.assertEqual(app.route_results, before)
        app.switch_view_mode("cards")
        self.assertEqual(next(r[2] for r in app.card_grid._items if r[0] == name), "参考 91 ms")
        app.values[name] = None
        app.render()
        self.assertEqual(next(r[2] for r in app.card_grid._items if r[0] == name), "超时")
        app.values.clear()
        with patch("catalog_probe.time.monotonic", return_value=until+1):
            # A page change can prune results before the next GUI timer fires.
            self.assertFalse(probe.labels(app))
            self.assertIsNone(probe.reference_reader(app))
            self.assertTrue(probe.expire(until+1))
            app.sync_focused_node()
            app.render()
            self.assertFalse(probe.expire(until+2))
        self.assertEqual(app.hero_delay_var.get(), "—")
        self.assertFalse(probe.samples)
        self.assertEqual(app.route_results, before)
        app.launch.assert_not_called()

    def test_cards_and_table_receive_the_same_latest_manual_selection(self):
        app = self.app
        app.s = replace(app.s, regions=("日本",), view_mode="table")
        data = example_data()
        data[app.s.group] = selector("日本 3", "日本 1")
        app.last_launch_kind = "manual"
        info = monitor.SwitchInfo("日本 1", "日本 3", 100, 80, "手动切换")
        app.accept(("result", app.generation, data, info, "", True))
        self.assertEqual(app.hero_node_var.get(), "日本 3")
        self.assertEqual(app.route_cards["codex"]._node, "日本 3")
        self.assertTrue(app._table_rows["日本 3"][4])
        app.switch_view_mode("cards")
        self.assertTrue(next(row[5] for row in app.card_grid._items if row[0] == "日本 3"))

    def test_empty_pool_blocks_outdated_clicks_and_clears_report_without_enabling_auto(self):
        app = self.app
        group = app.s.group
        app.ensure_route_policies(tuple(app.data))
        app.show_diagnostics(diagnostics.error_report("old"))
        app.select_all(False)
        self.assertIsNone(app.diagnostic_report)
        app.select_mode("稳住 IP")
        self.assertEqual(app.s.group_regions[group], [])
        self.assertEqual(app.card_grid._items, [])
        app.manual_node("日本 1")
        app.launch.assert_not_called()
        self.assertIn("候选地区已变化", app.status.get())
        self.assertFalse(group_policy(app.s, group)["auto_switch_enabled"])
        app.on_chip_click("日本")
        app.values["日本 1"] = 0
        app.render()
        self.assertEqual(app.card_grid._items[0][2], "0 ms")

    def test_browsing_does_not_cancel_scheduled_work_or_change_its_deadline(self):
        app = self.app
        app.ensure_route_policies(tuple(app.data))
        for kind in ("multi", "quality", "measure", "sync", "manual"):
            app.busy = True
            app.last_launch_kind = kind
            app.route_next_due["Codex 出站"] = time.monotonic() + 53
            deadlines, token, version = dict(app.route_next_due), app.cancel, app.generation
            app.activate_group("Claude 出站")
            app.activate_group("Codex 出站")
            self.assertEqual(app.route_next_due, deadlines)
            self.assertEqual(app.generation, version)
            self.assertFalse(token.is_set())
        self.assertTrue(app.save(paused=True))
        self.assertTrue(token.is_set())

    def test_initial_view_selects_available_regions_but_keeps_explicit_empty_list(self):
        app = self.app
        app.data["香港 2"] = {"type": "SS"}
        app.data["Test"] = selector("日本 1", "香港 2")
        app.data["GLOBAL"] = selector("日本 1")
        app.activate_group("Test")
        self.assertEqual(set(app.s.regions), {"日本", "香港"})
        app.select_mode("稳住 IP")
        app.select_all(False)
        app.on_chip_click("日本")
        app.on_chip_click("香港")
        self.assertEqual(set(app.s.regions), {"日本", "香港"})
        self.assertFalse(group_policy(app.s, "Test")["auto_switch_enabled"])
        app.activate_group("GLOBAL")
        self.assertEqual(app.s.group, "Test")
        app.activate_group("Codex 出站")
        self.assertEqual(app.s.regions, ())
        app.accept(("bind_result", app.generation, app.data))
        self.assertNotIn("GLOBAL", app.group["values"])
        app.activate_group("Test")
        self.assertEqual(set(app.s.regions), {"日本", "香港"})
        self.assertEqual(group_policy(app.s, "Test")["mode"], "稳住 IP")

    def test_group_switch_and_mode_use_saved_regions_even_on_legacy_data(self):
        app = self.app
        target = "Antigravity 出站"
        app.s = replace(app.s, regions=("美国",), group_regions={target: ["日本", "新加坡"]})
        token = app.cancel
        app.activate_group(target)
        self.assertFalse(token.is_set())
        self.assertEqual(app.s.regions, ("日本", "新加坡"))
        self.assertEqual(app.s.group_regions["Codex 出站"], ["美国"])
        app.s = replace(app.s, regions=("日本", "美国", "英国"))
        app.select_mode("速度优先")
        self.assertEqual(app.s.regions, ("日本", "新加坡"))
        app.select_mode("稳住 IP")
        self.assertEqual(app.s.regions, ("日本", "新加坡"))
        self.assertEqual(group_policy(app.s, "Codex 出站")["regions"], ["美国"])
        self.assertEqual(group_policy(app.s, "Claude 出站")["regions"], [])

    def test_browsing_then_binding_never_silently_enables_automatic_switching(self):
        app = self.app
        app.data["自选"] = selector("日本 2")
        app.activate_group("自选")
        self.assertFalse(group_policy(app.s, "自选")["auto_switch_enabled"])
        before = self.file.read_bytes()
        app.route_group_combos["muse"].set("自选")
        app.bind_route_group("muse")
        self.assertEqual(app.s.route_bindings["muse"], "自选")
        policy = group_policy(app.s, "自选")
        self.assertFalse(policy["auto_switch_enabled"])
        self.assertFalse(policy["monitor_enabled"])
        self.assertEqual(policy["interval"], 300)
        self.assertEqual(policy["mode"], "稳住 IP")
        self.assertEqual(policy["probe_url"], monitor.ROUTE_SPECS["muse"]["probe_url"])
        self.assertEqual(self.file.with_name("config.backup.json").read_bytes(), before)

    def test_reusing_automated_policy_requires_consent_and_declining_preserves_original(self):
        app = self.app
        app.data["old"] = selector("日本 2")
        app.s = replace(app.s, group_policies={"old": {"auto_switch_enabled": True, "monitor_enabled": True}})
        saved = app.s
        main.messagebox.askyesno.return_value = False
        app.route_group_combos["claude"].set("old")
        app.bind_route_group("claude")
        self.assertIs(app.s, saved)
        self.assertEqual(app.route_group_combos["claude"].get(), saved.route_bindings["claude"])
        main.messagebox.askyesno.assert_called_once()

    def test_lock_rejects_direct_cycles_stale_and_nested_group_selection(self):
        app = self.app
        group = app.s.group
        for entry in (selector("DIRECT"), selector(group), selector("Claude 出站"), selector("missing"),
                      {**selector("日本 1"), "type": "URLTest"}):
            app.data[group] = entry
            app.toggle_route_node_lock("codex")
            self.assertFalse(group_policy(app.s, group)["pinned_node"])
        app.data[group] = selector("日本 1")
        app.connection_stale = True
        app.toggle_route_node_lock("codex")
        self.assertFalse(group_policy(app.s, group)["pinned_node"])
        app.connection_stale = False
        app.toggle_route_node_lock("codex")
        self.assertEqual(group_policy(app.s, group)["pinned_node"], "日本 1")
        app.toggle_route_node_lock("codex")
        self.assertFalse(group_policy(app.s, group)["pinned_node"])

    def test_cooldown_card_matches_countdown_fractional_seconds(self):
        app = self.app
        app.activate_group("Claude 出站")
        app.s = replace(app.s, route_cooldowns={"claude": 105.2})
        with patch("monitor.time.time", return_value=100):
            app.update_route_cards()
            app._refresh_countdown(time.monotonic())
        self.assertEqual(app.route_cards["claude"]._delay, "0:06")
        self.assertIn("暂停探测 6 秒", app.countdown.get())

    def test_manual_confirmation_after_navigation_only_pins_its_origin(self):
        app = self.app
        app.ensure_route_policies(tuple(app.data))
        group = app.s.group
        policy = {**group_policy(app.s, group), "pinned_node": "日本 1"}
        app.save(group_policies={**app.s.group_policies, group: policy})
        before, after = example_data(), example_data()
        before[group] = selector("日本 1", "日本 3")
        after[group] = selector("日本 3", "日本 1")
        app.apply_node_snapshot(before)
        api = main.Controller.return_value
        api.proxies.side_effect = [before, before, after]
        with patch("main.threading.Thread", immediate_thread):
            App.launch(app, "manual", "日本 3")
        token = app.cancel
        app.activate_group("Claude 出站")
        while not app.events.empty():
            app._handle_event(app.events.get_nowait())
        api.switch.assert_called_once_with("日本 3")
        self.assertFalse(token.is_set())
        self.assertEqual(group_policy(app.s, group)["pinned_node"], "日本 3")
        self.assertEqual(group_policy(app.s, "Claude 出站")["pinned_node"], "")
        self.assertEqual(app.current, "日本 2")
        self.assertEqual(app.route_cards["codex"]._node, "日本 3")
        self.assertIn("Codex 出站", app.status.get())

    def test_background_measurement_is_preempted_by_manual_choice(self):
        app = self.app
        for mode in ("multi", "sync", "quality", "manual"):
            app.busy, app.last_launch_kind = True, mode
            token = app.cancel
            app.manual_node("日本 1")
            self.assertTrue(token.is_set())
            self.assertFalse(app.busy)
            app.launch.assert_called_with("manual", "日本 1")

    def test_disabled_and_reenabled_other_route_uses_own_schedule(self):
        app = self.app
        group = app.s.route_bindings["other"]
        app.route_auto_vars["other"].set(True)
        app.update_route_policy("other", "auto_switch_enabled")
        self.assertTrue(app.route_monitor_vars["other"].get())
        self.assertIn(group, app.due_groups())
        app.route_monitor_vars["other"].set(False)
        app.update_route_policy("other", "monitor_enabled")
        self.assertFalse(app.route_auto_vars["other"].get())
        self.assertNotIn(group, app.due_groups())

    def test_group_timing_survives_navigation_and_countdown_is_specific(self):
        app = self.app
        app.group_timing_vars["interval"].set("93")
        self.assertTrue(app.save_group_timing())
        app.activate_group("Claude 出站")
        self.assertEqual(app.group_timing_vars["interval"].get(), "300")
        app.activate_group("Codex 出站")
        self.assertEqual(app.group_timing_vars["interval"].get(), "93")
        app._refresh_countdown(app.route_next_due["Codex 出站"] - 63)
        self.assertIn("63 秒", app.countdown.get())
        self.assertIn("Codex", app.countdown.get())

    def test_disabled_group_can_save_interval_without_claiming_scheduled_checks(self):
        app = self.app
        group = app.s.group
        policy = {**group_policy(app.s, group), "monitor_enabled": False, "auto_switch_enabled": False}
        app.s = replace(app.s, group_policies={**app.s.group_policies, group: policy})
        app._refresh_group_timing()
        app.group_timing_vars["interval"].set("94")
        self.assertTrue(app.save_group_timing())
        for update in (False, True):
            if update:
                app._show_timing_state()
            status = app.group_timing_state.get()
            self.assertIn("巡检间隔 94 秒", status)
            self.assertIn("仅手动测速", status)
            self.assertNotIn("每 94 秒", status)
        self.assertFalse(group_policy(app.s, group)["monitor_enabled"])

    def test_legacy_partial_domestic_selections_survive_unrelated_click(self):
        app = self.app
        domains = ("deepseek.com", "kimi.com", "moonshot.cn", "a.test", "b.test")
        app.s = replace(app.s, domestic_domains=domains, domestic_probe_domains=("kimi.com", "a.test"))
        app._refresh_domestic_probe_vars()
        self.assertIn("◐", app.domestic_probe_chips["kimi"].key)
        self.assertIn("1/2", app.domestic_probe_chips["kimi"].label.cget("text"))
        self.assertIn("1/2", app.domestic_probe_chips["custom"].label.cget("text"))
        app.toggle_domestic_provider("deepseek")
        self.assertEqual(app.s.domestic_probe_domains, ("deepseek.com", "kimi.com", "a.test"))
        app.toggle_domestic_provider("custom")
        self.assertIn("b.test", app.s.domestic_probe_domains)
        app.toggle_domestic_provider("custom")
        self.assertNotIn("a.test", app.s.domestic_probe_domains)
        self.assertEqual(app.s.domestic_domains, domains)

    def test_inline_timeout_rejects_old_background_results(self):
        app = self.app
        version = app.generation
        app.probe_timeout.set("15 秒")
        app._change_probe_timeout()
        app.accept(("domestic_result", version, {"old.test": {"ok": True}}))
        self.assertEqual(app.domestic_health, {})
        self.assertEqual(app.s.domestic_timeout_ms, 15000)
        self.assertEqual(config_store.decode_config(self.file.read_bytes()).domestic_timeout_ms, 15000)
        self.assertEqual(app.route_cards["domestic"]._status, "等待测速")
        app.select_domestic_probe_preset("none")
        self.assertEqual(app.route_cards["domestic"]._status, "未选择")

    def test_conflicting_input_and_cancelled_application_do_not_write_anything(self):
        app = self.app
        before = self.file.read_bytes()
        app.domestic_domains_var.set("deepseek.com,api.anthropic.com")
        self.assertIn("域名冲突", app.domain_status_var.get())
        self.assertFalse(app.save_route_domains())
        with patch("main.stop_flclash") as stop, patch("main.find_root") as read:
            app.configure_override()
            main.messagebox.askyesno.assert_not_called()
            app.domestic_domains_var.set("deepseek.com")
            main.messagebox.askyesno.return_value = False
            app.configure_override()
            main.messagebox.askyesno.assert_called_once()
            stop.assert_not_called()
            read.assert_not_called()
        self.assertEqual(self.file.read_bytes(), before)
        self.assertIsNone(app.override_cancel)

    def test_broken_template_and_profile_fail_before_stop(self):
        app = self.app
        with patch("main.stop_flclash") as stop, patch("main.find_root", return_value=self.directory), \
                patch("main.threading.Thread", immediate_thread):
            with patch("main.override_script_text", side_effect=ValueError("模板不可用")):
                app.configure_override(confirmed=True)
            self.assertIsNone(app.override_cancel)
            with patch("main.check_current_profile", side_effect=flclash_setup.SetupError("无订阅")):
                app.configure_override(confirmed=True)
            app._handle_event(app.events.get_nowait())
            self.assertIn("无订阅", app.status.get())
            stop.assert_not_called()

    def test_rule_reorder_invalidates_diagnostics_and_egress(self):
        app = self.app
        app.egress_last = {"claude": "opaque"}
        app.show_diagnostics(diagnostics.error_report("old"))
        revision = app.evidence_revision
        app._handle_event(("runtime_loaded", app.generation, app.runtime_revision, False, app.runtime, {},
                           list(reversed(app.live_rules)), ""))
        self.assertFalse(app.egress_last)
        self.assertIsNone(app.diagnostic_report)
        app._finish_egress(app.generation, revision, {"muse": "old"}, 0, "")
        self.assertFalse(app.egress_last)
        self.assertIn("丢弃", app.egress_note.get())

    def test_core_mode_and_connection_override_cooldown(self):
        app = self.app
        app.s = replace(app.s, route_cooldowns={"claude": time.time() + 200})
        app.update_route_cards()
        self.assertEqual(app.route_cards["claude"]._status, "探测暂停")
        app.runtime = {"mode": "direct"}
        app.update_route_cards()
        self.assertEqual(app.route_cards["claude"]._status, "直连模式")
        app.connection_stale = True
        app.update_route_cards()
        self.assertEqual(app.route_cards["claude"]._status, "状态待同步")

    def test_restore_from_corrupt_file_updates_fields_without_delayed_autosave(self):
        app = self.app
        app.config_read_failed = True
        self.file.write_bytes(b"{corrupted")
        backup = self.directory / "known-good.json"
        config_store.write_config_json(backup, Settings(
            group="Claude 出站", theme_mode="light", reduce_motion=True, view_mode="table",
            api="http://127.0.0.1:1234", domestic_probe_domains=(), probe_panel_expanded=True))
        with patch("main.filedialog.askopenfilename", return_value=str(backup)):
            app.restore_config()
        self.assertFalse(app.config_read_failed)
        self.assertIsNone(app.form_timer)
        self.assertFalse(app.dirty)
        self.assertEqual(app.fields["api"].get(), "http://127.0.0.1:1234")
        self.assertEqual(app.group.get(), "Claude 出站")
        self.assertEqual(app.view_seg.get(), "table")
        self.assertEqual(app.theme_seg.get(), "light")
        self.assertTrue(app.reduce_motion.get())
        self.assertIn("已选 0/", app.domestic_probe_count.get())
        self.assertEqual(app.probe_panel.winfo_manager(), "pack")
        self.assertTrue(any(p.read_bytes() == b"{corrupted" for p in self.directory.glob("config.pre-*.json")))

    def test_damaged_config_rejects_changes_and_restores_controls(self):
        app = self.app
        app.config_read_failed = True
        app.switch_view_mode("table")
        app.set_theme_mode("light")
        app.hide_timeout_var.set(True)
        app.toggle_hide_timeout()
        self.assertEqual(app.view_seg.get(), "cards")
        self.assertEqual(app.settings_view_seg.get(), "cards")
        self.assertFalse(app.hide_timeout_var.get())
        self.assertEqual(app.theme_seg.get(), "system")

    def test_identical_name_with_new_server_drops_measurements_and_evidence(self):
        app = self.app
        app._observe_evidence()
        app.egress_last["claude"] = "before"
        app.route_results[app.s.group] = monitor.GroupCheckResult(
            app.s.group, "日本 1", {"日本 1": 50}, None, "")
        changed = example_data()
        changed["日本 1"]["server"] = "updated.invalid"
        self.assertTrue(app.apply_node_snapshot(changed, quiet=True))
        self.assertEqual(app.values, {})
        self.assertEqual(app.egress_last, {})

    def test_quality_resume_after_failure_never_repeats_successful_batch(self):
        app = self.app
        app.ensure_route_policies(tuple(app.data))
        calls = []

        def probe(s, groups, data, valid, controller, expected_signature, skip_nodes=(), snapshot_guard=None):
            calls.append(tuple(groups))
            self.assertEqual(expected_signature, app.quality_signature)
            self.assertIsNotNone(snapshot_guard)
            if len(calls) == 2:
                raise monitor.ProbeUnavailable("控制器限流", 241)
            return {(route, node): quality.ProbeResult("success", 40, "group", group_policy(s, group)["probe_url"])
                    for route, group in groups for node in monitor.members(data, group)}

        with patch("main.threading.Thread", immediate_thread), patch("main.probe_shard", side_effect=probe):
            app.launch_quality_evaluation()
            while not app.events.empty():
                app._handle_event(app.events.get_nowait())
            self.assertGreater(app.quality_next_due - time.monotonic(), 238)
            self.assertTrue(app.quality_pending)
            self.assertGreater(app._quality_retry[1], 0)
            app.launch_quality_evaluation()
            self.assertEqual(len(calls), 2)
            affected = {group for _, group in calls[1]}
            self.assertTrue(all(app.group_retry_until[g] > time.monotonic()+238 for g in affected))
            self.assertFalse(affected.intersection(g for _,g in calls[0]))
            self.assertTrue(all(app.group_retry_until.get(g,0) <= time.monotonic() for _,g in calls[0]))
            with patch('main.time.monotonic',return_value=app.quality_next_due + 1):
                app.launch_quality_evaluation()
                while not app.events.empty():
                    app._handle_event(app.events.get_nowait())
        self.assertEqual(calls[1], calls[2])
        self.assertEqual(calls.count(calls[0]), 1)
        self.assertFalse(app.quality_pending)
        self.assertIsNone(app._quality_retry)
        self.assertFalse(any(slot in monitor.RELIABILITY_ROUTES for batch in calls for slot, group in batch))

    def test_quality_resumes_same_batch_at_first_unmeasured_node(self):
        app = self.app
        group = app.s.group
        data = {name: {"type": "Vless"} for name in ("N1", "N2", "N3")}
        data[group] = selector("N1", "N2", "N3")
        app.apply_node_snapshot(data)
        api = main.Controller.return_value
        api.s = monitor.settings_for_group(app.s, group)
        api.proxies.return_value = data
        api.group_delay.return_value = {"N1": 11, "N2": 22}
        api.delay_result.side_effect = [monitor.ProbeUnavailable("限流", 120),
                                        quality.ProbeResult("success", 33, "node", api.s.url)]
        with patch("main.threading", SimpleNamespace(Thread=immediate_thread)):
            app.launch_quality_evaluation()
            self.drain_events()
            self.assertEqual(len(app.quality_store.data), 2)
            self.assertTrue(app.quality_pending)
            self.assertEqual(app._quality_retry[2], ("N1", "N2"))
            app.launch_quality_evaluation()
            self.assertEqual(api.delay_result.call_count, 1)
            self.assertGreater(app.group_retry_until[group], time.monotonic()+117)
            with patch('main.time.monotonic',return_value=app.quality_next_due + 1):
                app.launch_quality_evaluation()
                self.drain_events()
        self.assertFalse(app.quality_pending)
        self.assertIsNone(app._quality_retry)
        api.group_delay.assert_called_once()
        self.assertEqual([call.args[0] for call in api.delay_result.call_args_list], ["N3", "N3"])
        self.assertEqual([len(rows) for rows in app.quality_store.data.values()], [1, 1, 1])

    def test_empty_quality_scan_finishes_and_does_not_spin(self):
        app = self.app
        app.data = {"Claude 出站": selector("one"), "one": {"type": "SS"}}
        app.launch_quality_evaluation()
        self.assertFalse(app.busy)
        self.assertGreater(app.quality_next_due, time.monotonic() + 290)

    def test_strategy_toggles_stay_before_the_scrollable_panel_when_reopened(self):
        app = self.app
        app.select_page(0)
        self.root.update_idletasks()
        if app._policy_card.winfo_manager():
            app._toggle_policy_controls()
        regions = app.s.regions
        with patch.object(app.pages[0], "winfo_height", return_value=478):
            for opening in (True, False):
                app._toggle_policy_controls()
                app._fit_controls()
                self.root.update_idletasks()
                self.assertEqual(bool(app._policy_card.winfo_manager()), opening)
                self.assertIs(app.pages[0].pack_slaves()[0], app.route_head)
                for button in (app.policy_toggle, app.app_routes.toggle, app.probe_selector_btn):
                    self.assertIs(button.master, app.route_head)
                self.assertEqual(app.s.regions, regions)

    def test_pending_default_route_has_separate_readable_current_and_target_lines(self):
        card = self.app.route_cards["other"]
        card.set_compact(False, dense=True)
        current, target = "当前：REJECT", "待改为：节点选择"
        card.set_state(status="待应用", status_color="#deab22", node=current+"\n"+target,
                       badges=("当前出口", "待重新应用"))
        card.paint(round(205*card.scale), round(68*card.scale))
        labels = {card.itemcget(key, "text"): card.coords(key)[1]
                  for key in card.find_all() if card.type(key) == "text"}
        self.assertGreater(labels[target], labels[current])
        self.assertNotIn("—", labels)

    def test_resize_and_panels_leave_room_for_nodes(self):
        app = self.app
        app.open_probe_selector(True)
        app.toggle_quality_panel()
        self.root.update_idletasks()
        for width, cols in ((611, 2), (638, 3), (690, 3), (830, 3), (1190, 4)):
            with patch.object(app.route_grid, "winfo_width", return_value=width * app.scale), \
                    patch.object(app.pages[0], "winfo_height", return_value=420):
                app._apply_route_grid_layout()
                app._fit_controls()
            self.assertEqual(app._route_layout_columns, cols)
            cells = set()
            for card in [*app.route_cards.values(), app.quality_card]:
                info = card.grid_info()
                for x in range(info["column"], info["column"] + info["columnspan"]):
                    self.assertNotIn((info["row"], x), cells)
                    cells.add((info["row"], x))
            self.assertEqual(len(cells) % cols, 0)
            self.assertLessEqual(int(app.monitor_controls.canvas.cget("height")), 420 - 110)

    def test_provider_grid_and_node_actions_reflow_on_narrow_displays(self):
        app = self.app
        app.select_page(0)
        app.open_probe_selector(True)
        self.root.update_idletasks()
        chips = tuple(app.domestic_probe_chips.values())
        grid = chips[0].master
        selected = app.s.domestic_probe_domains
        cell = max(c.winfo_reqwidth() for c in chips) + 6
        for cols in (2, 5, 6, 3, 6):
            with patch.object(grid, "winfo_width", return_value=cell * cols):
                app._layout_probe_chips(grid)
            self.assertEqual(app._probe_columns, cols)
            for i, chip in enumerate(chips):
                position = chip.grid_info()
                self.assertEqual((position["row"], position["column"]), divmod(i, cols))
        self.assertEqual(app.s.domestic_probe_domains, selected)
        for width, row in ((280, 1), (2600, 0), (280, 1)):
            app._layout_node_toolbar(SimpleNamespace(width=round(width * app.scale)))
            self.assertEqual(app.view_seg.grid_info()["row"], row)
            self.assertEqual(app._timeout_controls.grid_info()["row"], row)
            self.assertEqual(app.sort_seg.grid_info()["row"], 0)

    def test_short_monitor_keeps_sort_and_view_reachable_without_a_permanent_second_row(self):
        app = self.app
        app.select_page(0)
        self.root.update_idletasks()
        app._short_monitor = True
        with patch.object(app.node_toolbar, "winfo_width", return_value=390):
            app._layout_node_toolbar()
            self.assertTrue(app.view_toggle.winfo_manager())
            self.assertFalse(app.node_actions.winfo_manager())
            app._toggle_toolbar()
            self.assertEqual(app.pages[0].pack_slaves()[:2], [app.route_head, app.node_toolbar])
            self.assertEqual(app.node_actions.grid_info()["row"], 1)
            self.assertTrue(app._toolbar_open)
            app._toggle_policy_controls()
            self.assertFalse(app.node_actions.winfo_manager())
            app._short_monitor = False
            app._layout_node_toolbar()
            self.assertTrue(app.node_actions.winfo_manager())
            self.assertFalse(app.view_toggle.winfo_manager())
            self.assertEqual(app.pages[0].pack_slaves()[:2], [app.route_head, app.monitor_controls])

    def test_toolbar_reflows_and_the_keyboard_sorts_the_card_view(self):
        app = self.app
        self.root.update_idletasks()
        for width, compact in ((950, False), (392, True), (950, False)):
            app._layout_node_toolbar(SimpleNamespace(width=width))
            self.assertEqual(app._toolbar_compact, compact)
            self.assertEqual(app.node_actions.grid_info()["row"], int(compact))
        app.sort_seg.set("delay")
        app.sort_seg._move(1)
        self.assertEqual(app.sort_key, "quality")
        self.assertTrue(app.descending)
        app.sort("delay")
        for combo in (app.group, app.probe_timeout, *app.route_group_combos.values()):
            self.assertTrue(combo.bind("<MouseWheel>"))
        state = SimpleNamespace()
        self.assertEqual([ui_kit.wheel_units(state, value) for value in (40, 40, 40, -120)], [0, 0, -1, 1])

    def test_different_groups_cannot_reuse_stale_card_hits_or_menu_choices(self):
        grid = self.app.card_grid
        grid._drawn_items = (("shared",),)
        grid._menu_node = "shared"
        grid.set_items([], context=("B", "subscription"))
        self.assertIsNone(grid._menu_node)
        self.assertEqual(grid._drawn_items, ())

    def test_automatic_restore_handles_confirm_cancel_and_never_opens_a_file_picker(self):
        app = self.app
        auto = self.file.with_suffix(".backup.json")
        auto.write_bytes(b'{"group":"Before","theme_mode":"light"}')
        app._sync_backup_action()
        before = self.file.read_bytes()
        with patch("main.filedialog.askopenfilename") as picker:
            main.messagebox.askyesno.return_value = False
            app.restore_config(automatic=True)
            self.assertEqual(self.file.read_bytes(), before)
            main.messagebox.askyesno.return_value = True
            app.restore_config(automatic=True)
            picker.assert_not_called()
        self.assertEqual(app.s.group, "Before")
        self.assertEqual(app.theme_seg.get(), "light")
        self.assertTrue(list(self.directory.glob("config.pre-restore-*.json")))
        self.assertEqual(auto.read_bytes(), b'{"group":"Before","theme_mode":"light"}')

    def test_credential_redaction_across_copy_log_and_diagnostic_export(self):
        app = self.app
        app.s = replace(app.s, secret="fixture-credential")
        sample = "https://example.invalid/a?token=inline%2Fa fixture-credential Bearer sample-value secret=sample2"
        app.record("Group", sample)
        report = diagnostics.DiagnosticReport(datetime.now(), (diagnostics.Finding("标题", "warning", sample),))
        app.show_diagnostics(report)
        path = self.directory / "log.txt"
        with patch.object(app.root, "clipboard_clear"), patch.object(app.root, "clipboard_append") as cb, \
                patch("main.filedialog.asksaveasfilename", return_value=path):
            app.copy_diagnostics()
            app.export_log()
        exports = [cb.call_args.args[0], path.read_text("utf-8-sig"),
                   json.dumps(diagnostics.diagnostic_export_payload(report, app.s))]
        for value in exports:
            for fragment in ("example.invalid", "fixture-credential", "sample-value", "sample2"):
                self.assertNotIn(fragment, value)

    def test_source_upgrade_never_launches_an_installer_in_the_project(self):
        app = self.app
        path = self.directory / "FlClashMonitor-Setup-v4.0.0.exe"
        path.write_bytes(b"fixture")
        info = monitor.UpdateInfo("4.0.0", "v4.0.0", "", path.name,
            f"https://github.com/{app.s.update_repo}/releases/download/v4.0.0/{path.name}",
            "", True, update_guard.sha256_file(path))
        with patch("main.subprocess.Popen") as spawn, patch.object(app, "exit_app") as exit_app:
            app.apply_upgrade(info, str(path))
            spawn.assert_not_called()
            exit_app.assert_not_called()
            main.messagebox.showinfo.assert_called_once()
            app._handle_event(("update_checked", True, info, "", "obsolete/repo"))
            main.messagebox.askyesno.assert_not_called()

    def test_home_is_starting_page_and_browsing_is_read_only(self):
        app = self.app
        self.assertEqual(self.initial_page, 5)
        before = deepcopy(app.s)
        contents = self.file.read_bytes()
        with patch.object(app, "launch_multi", side_effect=AssertionError("test")), \
                patch.object(app, "save", side_effect=AssertionError("save")), \
                patch.object(app, "focus_route", side_effect=AssertionError("route")):
            app.select_page(5)
            home = app.home.surface
            self.assertFalse(app.hero_card.winfo_manager())
            for slot in monitor.ROUTE_ORDER:
                home.activate("pick/" + slot)
                self.assertEqual(home.slot, slot)
                self.assertEqual(app.active_page, 5)
            home.activate("pick-other")
            self.assertEqual(home.slot, "other")
            home.activate("observe")
            self.assertEqual(app.active_page, 4)
            self.assertEqual(app.observation.slot, "other")
        self.assertEqual(before, app.s)
        self.assertEqual(contents, self.file.read_bytes())
        main.Controller.assert_not_called()

    def test_brand_icons_follow_the_selected_route_on_home_cards_and_trends(self):
        app = self.app
        home = app.home.surface
        for slot in ("google", "codex", "muse"):
            with self.subTest(slot=slot):
                app.select_page(5)
                home.activate("pick/" + slot)
                with patch("overview.stroke_icon", wraps=ui_kit.stroke_icon) as draw:
                    for width in (358, 636, 940):
                        draw.reset_mock()
                        home.paint(round(width*home.scale), 770)
                        sizes = [round(c.args[4]/home.scale) for c in draw.call_args_list if c.args[1] == slot]
                        self.assertIn(18, sizes, (width, slot))
                        if width >= 640:
                            self.assertIn(28, sizes)
                card = app.route_cards[slot]
                with patch("ui_kit.stroke_icon", wraps=ui_kit.stroke_icon) as draw:
                    card.paint(round(248*home.scale), round(96*home.scale))
                    self.assertIn(slot, [c.args[1] for c in draw.call_args_list if c.args[0] == card])
                with patch("route_insights.stroke_icon", wraps=ui_kit.stroke_icon) as draw:
                    app.open_observation(slot)
                    self.assertEqual(draw.call_args.args[1], slot)
                    self.assertEqual(len(app.observation.route_mark.find_all()), 1)
        main.Controller.assert_not_called()

    def test_home_retest_never_probes_a_sibling_or_switches_on_timeout(self):
        app = self.app
        app.select_page(5)
        main.Controller.return_value.proxies.return_value = deepcopy(app.data)
        before = deepcopy(app.s)
        with patch("main.threading", Mock(wraps=threading, Thread=immediate_thread)), \
                patch("monitor.ProbeCoordinator.delay", return_value=None) as delay, \
                patch("main.probe_domains", side_effect=AssertionError("domestic")), \
                patch("monitor.Controller.switch", side_effect=AssertionError("write")):
            app._home_action("measure", "claude")
            self.assertEqual(app._home_measuring, "claude")
            self.assertTrue(app.busy)
            self.drain_events()
            self.assertFalse(app.busy)
            delay.assert_called_once()
            self.assertEqual(delay.call_args.args[1], "日本 2")
        self.assertEqual(app.s, before)
        self.assertFalse(app._home_measuring)
        self.assertEqual(app.home.surface.model.line("claude").status, "测速未通过")
        self.assertNotIn("codex", {k for k, v in app.watch.trails.items() if v.points})

    def test_home_retest_domestic_does_not_query_proxies_or_other_routes(self):
        app = self.app
        app.select_page(5)
        health = {d: {"ok": True} for d in monitor.domestic_probe_targets(app.s)}
        with patch("main.threading.Thread", side_effect=immediate_thread), \
                patch("main.probe_domains", return_value=health) as probe, \
                patch("main.check_groups", side_effect=AssertionError("other groups")):
            app._home_action("measure", "domestic")
            self.drain_events()
            probe.assert_called_once()
            self.assertEqual(set(probe.call_args.args[1]), set(health))
            main.Controller.return_value.proxies.assert_not_called()
        self.assertEqual(app.home.surface.model.line("domestic").tone, "success")
        self.assertIn("手动", app.home.surface.model.line("domestic").sample)

    def test_home_cooldown_or_busy_cannot_queue_full_scan(self):
        app = self.app
        app.select_page(5)
        with patch.object(app, "launch_multi") as launch:
            app.busy = True
            app._home_action("measure", "claude")
            self.assertIsNone(app.pending)
            app.busy = False
            app.group_retry_until["Claude 出站"] = time.monotonic() + 300
            app._home_action("measure", "claude")
            self.assertEqual(app.home.surface.model.line("claude").status, "探测暂停")
            launch.assert_not_called()

    def test_rail_clarifies_paused_automation_without_hiding_a_controller_error(self):
        app = self.app
        app.s = replace(app.s, paused=False)
        app._set_rail_state("多组监控中", "success")
        app.s = replace(app.s, paused=True)
        app.update_pause_label()
        self.assertEqual(app.rail_state_var.get(), "自动切换已暂停")
        self.assertEqual(app.rail_tone, "muted")
        app.s = replace(app.s, paused=False)
        app.update_pause_label()
        self.assertEqual(app.rail_state_var.get(), "多组监控中")
        self.assertEqual(app.rail_tone, "success")
        app._set_rail_state("连接失败", "danger")
        app.s = replace(app.s, paused=True)
        app.update_pause_label()
        self.assertEqual(app.rail_state_var.get(), "连接失败")
        self.assertEqual(app.rail_tone, "danger")

    def test_home_pause_preserves_monitor_authorizations(self):
        app = self.app
        app.s.group_policies["Codex 出站"] = {"auto_switch_enabled": True, "monitor_enabled": True}
        app.select_page(5)
        self.assertEqual(app.home.surface.model.automatic, 1)
        app.home.surface.activate("pause")
        self.assertTrue(app.home.surface.model.paused)
        self.assertTrue(group_policy(app.s, "Codex 出站")["monitor_enabled"])
        self.assertFalse(group_policy(app.s, "Muse 出站")["auto_switch_enabled"])
        app.home.surface.activate("pause")
        self.assertFalse(app.s.paused)
        self.assertTrue(group_policy(app.s, "Codex 出站")["auto_switch_enabled"])

    def test_home_pause_retains_local_preferences_and_reflects_changes_made_while_paused(self):
        app = self.app
        for slot in ("codex", "other"):
            app.s.group_policies[app.s.route_bindings[slot]] = {
                "monitor_enabled": True, "auto_switch_enabled": True, "regions": ["日本"]}
        home = app.home.surface
        app.select_page(5)
        home.activate("pick/codex")
        self.assertEqual(home.model.automatic, 2)
        home.activate("pause")
        app.select_page(2, settings_section="routes")
        app.refresh_route_settings()
        self.assertIn("首页总开关已暂停", app._policy_caption.cget("text"))
        self.assertTrue(app.route_auto_vars["codex"].get())
        self.assertTrue(app.route_auto_vars["other"].get())
        app.route_auto_vars["other"].set(False)
        app.update_route_policy("other", "auto_switch_enabled")
        app.select_page(5)
        self.assertTrue(home.model.paused)
        self.assertEqual(home.model.automatic, 1)
        self.assertEqual(home.model.line("other").controls.mode, "monitor")
        self.assertEqual(home.model.line("codex").controls.mode, "auto")
        home.paint(round(750*home.scale), 760)
        labels = [home.itemcget(i, "text") for i in home.find_all() if home.type(i) == "text"]
        self.assertIn("已暂停 · 设置", labels)
        home.activate("pause")
        self.assertFalse(home.model.paused)
        self.assertNotIn("已暂停", app._policy_caption.cget("text"))
        self.assertFalse(group_policy(app.s, app.s.route_bindings["other"])["auto_switch_enabled"])
        self.assertTrue(group_policy(app.s, app.s.route_bindings["codex"])["auto_switch_enabled"])
        main.Controller.assert_not_called()

    def test_home_no_eligible_group_offers_setup_without_a_dead_toggle(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        original = self.file.read_bytes()
        for slot, label in (("codex", "设置本组"), ("domestic", "设置分流")):
            home.activate("pick/" + slot)
            home.paint(round(368*home.scale), 780)
            self.assertNotIn("pause", home.hits)
            self.assertIn("configure", home.hits)
            self.assertIsNone(home._switch_position)
            self.assertIn(label, [home.itemcget(i, "text") for i in home.find_all() if home.type(i) == "text"])
            home.activate("configure")
            if slot == "codex":
                self.assertTrue(home.tools)
            else:
                self.assertEqual(app.active_page, 2)
                self.assertEqual(app.settings_tabs.get(), "routes")
        self.assertEqual(original, self.file.read_bytes())
        main.Controller.assert_not_called()

    def test_home_reports_live_path_and_drops_previous_measurement(self):
        app = self.app
        app.select_page(5)
        self._observe_sample("claude", 76)
        row = app.home.surface.model.line("claude")
        self.assertEqual((row.status, row.metric, row.node), ("测速有响应", "76 ms", "日本 2"))
        new = deepcopy(app.data)
        new["Claude 出站"] = selector("日本 3", "日本 2")
        app.apply_node_snapshot(new, quiet=True)
        row = app.home.surface.model.line("claude")
        self.assertEqual((row.node, row.metric), ("日本 3", ""))
        app.accept(("error", app.generation, "offline"))
        self.assertFalse(app.home.surface.model.connected)
        self.assertFalse(app.home.surface.model.line("claude").node)

    def test_home_subscriptions_expand_without_switching_paginate_and_collapse_on_disconnect(self):
        app = self.app
        app.select_page(5)
        before = app.s
        original = self.file.read_bytes()
        surface = app.home.surface
        active = Profile(32, "当前套餐", main.Subscription(1, 4, 1900000000))
        others = tuple(Profile(i, f"候选 {i}", main.Subscription(i, 8, 2000000000+i)) for i in range(1, 7))
        app._home_subscription = Subscriptions(active, others)
        app._refresh_home()
        slot = surface.slot
        def draw(width=962):
            surface.paint(round(width*surface.scale), 760)
            return "\n".join(surface.itemcget(n, "text") for n in surface.find_all() if surface.type(n)=="text")
        def click(key):
            x,y,r,b = surface.hits[key]
            event = SimpleNamespace(x=(x+r)*surface.scale/2, y=(y+b)*surface.scale/2)
            surface._press(event)
            surface._release(event)
        with patch.object(surface, "focus_set"), patch.object(app, "_poll_subscriptions") as poll:
            for width in (358, 590, 1260):
                result = draw(width)
                self.assertIn("当前套餐", result)
                self.assertIn(surface.model.expiry[1][:10], result)
                self.assertNotIn("候选 1", result)
                self.assertIn("subscriptions", surface.hits)
            click("subscriptions")
            poll.assert_called_once()
            for width in (358, 590, 1260):
                result = draw(width)
                self.assertIn("其他代理订阅", result)
                self.assertIn("候选 1", result)
                self.assertIn(surface.model.profiles[1].deadline, result)
                self.assertNotIn("候选 5", result)
                self.assertIn("profiles-next", surface.hits)
                self.assertLessEqual(surface.hits["subscriptions"][3], surface._sections["subscriptions"][1])
            click("profiles-next")
            result = draw()
            self.assertIn("候选 5", result)
            self.assertNotIn("候选 1", result)
            # Auto-scroll covers the whole list, but only its header is a toggle.
            end = surface.hits["subscriptions"][3]
            event = SimpleNamespace(x=46*surface.scale, y=(end+70)*surface.scale)
            self.assertFalse(surface._hit(event))
            surface._press(event)
            surface._release(event)
            self.assertTrue(surface._profiles_open)
            self.assertEqual(surface._profile_page, 1)
            self.assertEqual(surface.focus_key, "profiles-back")
            surface._key(SimpleNamespace(keysym="Return", state=0))
            self.assertIn("候选 1", draw())
            surface._key(SimpleNamespace(keysym="Escape", state=0))
            self.assertNotIn("候选 1", draw())
            self.assertEqual(surface.focus_key, "subscriptions")
            surface._key(SimpleNamespace(keysym="space", state=0))
            self.assertIn("候选 1", draw())
            app._home_subscription = Subscriptions(others[1], (active,))
            app._refresh_home()
            self.assertIn("代理订阅 · 候选 2", draw())
            self.assertEqual(surface.slot, slot)
            self.assertEqual(app.s, before)
            self.assertEqual(self.file.read_bytes(), original)
            main.Controller.assert_not_called()
            app.connection_stale = True
            app._refresh_home()
            self.assertNotIn("当前套餐", draw())
            self.assertNotIn("subscriptions", surface.hits)
            self.assertFalse(surface._profiles_open)

    def test_navigation_does_not_turn_controller_retry_into_a_forced_refresh(self):
        app = self.app
        app.data = {}
        app.connection_stale = app._home_failed_runtime = True
        app.monitor_retry_at = time.monotonic() + 15
        app.launch.reset_mock()
        app.refresh_runtime.reset_mock()
        with patch("main.controller_backoff", return_value=0) as limit:
            for idx in (2, 5, 0, app.inventory.index, 5, 2):
                app.select_page(idx)
            app.launch.assert_not_called()
            app.refresh_runtime.assert_not_called()
            app.monitor_retry_at = 0
            app.select_page(5)
            app.select_page(2)
            app.refresh_runtime.assert_called_once_with(manual=False)
            app.launch.assert_called_once_with("sync")
            app.launch.reset_mock()
            limit.return_value = 5
            app.select_page(app.inventory.index)
            app.launch.assert_not_called()
        # Explicit refresh stays available during automatic backoff.
        app.monitor_retry_at = time.monotonic() + 15
        with patch.object(main, "start_worker", return_value=True) as worker:
            App.refresh_runtime(app, manual=True)
            worker.assert_called_once()
            app.runtime_loading = False
            app._runtime_job = None

    def test_runtime_failure_has_a_stable_caption_and_redacted_detail(self):
        app = self.app
        key = "private-fixture-credential"
        app.s = replace(app.s, secret=key)
        exc = "HTTPConnectionPool(host='127.0.0.1')\nWinError 10061 " + key
        with patch("main.threading.Thread", immediate_thread):
            api = main.Controller.return_value
            api.configs.side_effect = OSError(exc)
            app._home_failed_runtime = False
            for _ in range(3):
                App.refresh_runtime(app, manual=False)
                self.drain_events()
            caption = app.runtime_status_var.get()
            self.assertEqual(len(caption.splitlines()), 2)
            self.assertIn("连不上 FlClash", caption)
            self.assertNotIn("ConnectionPool", caption)
            logs = [row[-1] for row, _ in app.logs if row[1] == "运行状态"]
            self.assertEqual(len(logs), 1)
            self.assertIn("10061", logs[0])
            self.assertNotIn(key, logs[0])
            api.configs.side_effect = TimeoutError("timed out " + key)
            App.refresh_runtime(app, manual=True)
            self.drain_events()
            self.assertIn("超时", app.status.get())
            self.assertNotIn(key, app.status.get())
            api.configs.side_effect = OSError()
            App.refresh_runtime(app)
            self.drain_events()
            self.assertTrue(app._home_failed_runtime)
            self.assertIn("读取失败", app.runtime_status_var.get())
            api.configs.side_effect = None
            api.configs.return_value = {"mode": "direct"}
            App.refresh_runtime(app, manual=True)
            self.drain_events()
            self.assertFalse(app._home_failed_runtime)
            self.assertEqual(app.runtime["mode"], "direct")
            self.assertNotIn("读取失败", app.runtime_status_var.get())

    def test_navigation_keeps_inflight_subscription_and_refreshes_real_changes(self):
        app = self.app
        app.select_page(5)
        app._reset_subscriptions()
        app.connection_stale = app._home_failed_runtime = False
        app.apply_runtime({"mode": "rule"}, {})
        app.runtime_next_due = app._home_runtime_read + 30
        deadline = app._subscription_due = 1234.
        ticket = app._subscription_request = object()
        self.addCleanup(app._reset_subscriptions)
        with patch.object(app, "refresh_runtime") as refresh, \
                patch.object(app, "refresh_route_settings", wraps=app.refresh_route_settings) as route:
            for idx in (0, 2, 5, 2, 0, 5):
                app.select_page(idx, settings_section="connect" if idx == 2 else None)
            self.assertIs(app._subscription_request, ticket)
            self.assertEqual(app._subscription_due, deadline)
            refresh.assert_not_called()
            route.assert_not_called()
            app.select_page(2, settings_section="routes")
            route.assert_called_once()
            app.select_page(0)
            app.runtime_revision += 1
            app.select_page(2)
            refresh.assert_called_once_with(manual=False)
            refresh.reset_mock()
            app.apply_runtime({"mode": "rule"}, {})
            app.runtime_next_due = app._home_runtime_read + 30
            self.assertTrue(app._runtime_fresh_for_settings(app._home_runtime_read + 1))
            self.assertFalse(app._runtime_fresh_for_settings(app._home_runtime_read + 4))
            app.runtime_next_due = 0.
            app.select_page(2)
            refresh.assert_called_once_with(manual=False)

    def test_home_subscription_poll_isolated_from_controller_and_drops_stale_payload(self):
        app = self.app
        app.select_page(5)
        app._reset_subscriptions()
        first = Profile(20, "甲套餐", main.Subscription(1, 11, 1910000000))
        second = Profile(21, "乙套餐", main.Subscription(4, 10, 1930000000))
        with patch.object(app.root, "winfo_ismapped", return_value=False) as mapped, \
                patch("main.read_subscriptions", return_value=Subscriptions(first, (second,))) as read, \
                patch("main.threading.Thread", side_effect=immediate_thread):
            app._poll_subscriptions(11)
            read.assert_not_called()
            mapped.return_value = True
            app._poll_subscriptions(11)
            app._poll_subscriptions(12)
            read.assert_called_once()
            old = app.events.get_nowait()
            self.assertEqual(old[0], "subscriptions")
            app._handle_event(old)
            self.assertEqual(app.home.surface.model.profiles[0].name, "甲套餐")
            app._poll_subscriptions(13)
            read.assert_called_once()
            version = app.evidence_revision
            app.initial_pools[("google", "same group")] = "old"
            read.return_value = Subscriptions(second, (first,))
            app._poll_subscriptions(16.5)
            app._handle_event(app.events.get_nowait())
            self.assertEqual(app.home.surface.model.profiles[0].name, "乙套餐")
            self.assertEqual(app.home.surface.model.fraction, .4)
            self.assertGreater(app.evidence_revision, version)
            self.assertFalse(app.initial_pools)
            app._handle_event(old)
            self.assertEqual(app.home.surface.model.profiles[0].name, "乙套餐")
            read.return_value = Subscriptions(first, (second,))
            app._poll_subscriptions(23)
            event = app.events.get_nowait()
            app.generation += 1
            app._handle_event(event)
            self.assertEqual(app.home.surface.model.profiles[0].name, "乙套餐")
            app._poll_subscriptions(24)
            stale = app.events.get_nowait()
            app._reset_subscriptions()
            app._handle_event(stale)
            app._refresh_home()
            self.assertFalse(app.home.surface.model.profiles)
            main.Controller.assert_not_called()

    def test_home_proxy_quota_is_independent_of_ai_tabs_and_unavailable_has_no_route_totals(self):
        app = self.app
        app.select_page(5)
        surface = app.home.surface

        def visible():
            surface.paint(round(920*surface.scale), 720)
            return " ".join(surface.itemcget(i, "text") for i in surface.find_all() if surface.type(i) == "text")

        active = Profile(5, "套餐甲", main.Subscription(1000, 1200, 1910000000))
        alternate = Profile(7, "套餐乙", main.Subscription(500, 4000, 1988000000))
        app._home_subscription = Subscriptions(active, (alternate,))
        app._refresh_home()
        for slot in monitor.ROUTE_ORDER:
            surface.activate("pick/" + slot)
            text = visible()
            self.assertIn("代理订阅 · 套餐甲", text)
            self.assertIn(datetime.fromtimestamp(active.usage.expires).strftime("%Y-%m-%d"), text)
            self.assertNotIn("套餐乙", text)
            self.assertNotIn(datetime.fromtimestamp(alternate.usage.expires).strftime("%Y-%m-%d"), text)
        app._home_subscription = Subscriptions()
        app._refresh_home()
        text = visible()
        self.assertIn("代理订阅 · 暂未读取", text)
        self.assertNotIn("套餐甲", text)
        self.assertNotIn("已核对规则", text)
        self.assertNotIn("已开启定时测速", text)
        main.Controller.assert_not_called()

    def test_home_missing_deadline_does_not_replace_a_known_subscription_with_rule_counts(self):
        app = self.app
        app.select_page(5)
        app._home_subscription = Subscriptions(Profile(3, "无日期", main.Subscription()))
        app._refresh_home()
        surface = app.home.surface
        surface.paint(round(860*surface.scale), 680)
        text = " ".join(surface.itemcget(i, "text") for i in surface.find_all() if surface.type(i) == "text")
        self.assertIn("无日期", text)
        self.assertIn("未提供", text)
        self.assertIn("订阅日期", text)
        self.assertNotIn("已核对规则", text)
        self.assertNotIn("subscriptions", surface.hits)

    def test_diagnostics_expansion_and_route_shortcuts_are_local_and_keep_deadlines(self):
        app = self.app
        app.select_page(3)
        report = diagnostics.DiagnosticReport(datetime.now(), (
            diagnostics.Finding("运行模式", "ok", "模拟运行状态"),
            diagnostics.Finding("TUN 严格路由", "warning", "未确认", "", "leak.tun_strict_route"),
            diagnostics.Finding("Claude 出口", "warning", "节点复用", "claude", "leak.claude_reused_google"),
            diagnostics.Finding("Muse Model API", "warning", "控制器 HTTP 503", "muse", "probe.unverified"),
            diagnostics.Finding("Muse", "warning", "当前池外", "muse", "pool.outside",
                                history="覆写后首次读取时出口在池内（候选 4 个）"),
            diagnostics.Finding("说明", "info", "只读提示"),
            diagnostics.Finding("Claude", "info", "冷却尚未结束", "claude", "service.cooldown",
                                retry_after=9, cooldown_kind="rate_limit")))
        original = self.file.read_bytes()
        app.show_diagnostics(report)
        def text():
            return app.diagnostic_text.get("1.0", "end")
        compact = text()
        self.assertNotIn("首次读取", compact)
        self.assertNotIn("模拟运行状态", compact)
        self.assertIn("冷却尚未结束", compact)
        self.assertLess(compact.index("当前池外"), compact.index("控制器 HTTP 503"))
        self.assertLess(compact.index("控制器 HTTP 503"), compact.index("严格路由"))
        self.assertTrue(app.diagnostic_text.tag_ranges("home/muse"))
        self.assertTrue(app.diagnostic_text.tag_ranges("route/muse"))
        app.diagnostic_details_btn._command()
        self.assertIn("历史对照", text())
        self.assertIn("模拟运行状态", text())
        self.assertIn("只读提示", text())
        app._toggle_diagnostic_details()
        self.assertEqual(text(), compact)
        self.assertEqual(self.file.read_bytes(), original)
        main.Controller.assert_not_called()
        with patch.object(app, "focus_route") as focus:
            app.diagnostic_next()
            focus.assert_called_once_with("muse")
            app._diagnostic_route("muse", home=True)
            self.assertEqual(app.active_page, 5)
            self.assertEqual(app.home.surface.slot, "muse")
            app.show_diagnostics(None)
            app._diagnostic_route("claude")
            app.diagnostic_next()
            self.assertEqual(focus.call_count, 1)
        self.assertNotIn("当前池外", text())
        self.assertFalse(app.diagnostic_details_btn.winfo_manager())

    def test_home_runtime_replies_are_versioned_clear_after_failure_and_compatible(self):
        app = self.app
        app.select_page(5)
        quota = main.Subscription(1, 4, 1900000000)
        data = ("runtime_loaded", app.generation, app.runtime_revision, False,
                {"mode": "rule", "tun": {"enable": True}}, {"enabled": False}, app.live_rules, "")
        ticket = app._subscription_request = object()
        app._subscription_due = 1000.
        context = (app.generation, app.runtime_revision, app.quality_signature)
        app._handle_event((*data, quota))
        app._handle_event(("subscriptions", ticket, context, Subscriptions()))
        self.assertEqual(app.home.surface.model.fraction, .25)
        self.assertEqual(app.home.surface.model.system, "TUN 开  ·  系统代理 关")
        app._handle_event((data[0], app.generation-1, *data[2:], main.Subscription()))
        self.assertEqual(app.home.surface.model.fraction, .25)
        app._handle_event((*data[:4], None, None, None, "offline"))
        self.assertIsNone(app.home.surface.model.fraction)
        self.assertFalse(app.home.surface.model.connected)
        app._handle_event(data)
        self.assertTrue(app.home.surface.model.connected)
        self.assertIsNone(app.home.surface.model.fraction)

    def test_home_dashboard_keyboard_drag_release_and_issue_focus_are_local(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        self._observe_sample("codex", None)
        home.activate("attention")
        self.assertEqual(home.slot, "codex")
        self.assertEqual(home._reveal, "route")
        home.paint(round(820*home.scale), 650)
        self.assertIn("route", home._sections)
        home._stop_reveal()
        with patch.object(home, "command") as command:
            home.activate("explain")
            command.assert_not_called()
            self.assertEqual(home._reveal, "route")
        home._key(SimpleNamespace(keysym="Right", state=0))
        self.assertEqual(home.slot, "claude")
        def center(key):
            a,b,c,d = home.hits[key]
            return SimpleNamespace(x=(a+c)*home.scale/2, y=(b+d)*home.scale/2)
        with patch.object(home, "focus_set"), patch.object(app, "quick_action") as check:
            home._press(center("quick"))
            home._release(center("pick/muse"))
            check.assert_not_called()
            home._press(center("quick"))
            home._release(center("quick"))
            check.assert_called_once()
            home._press(center("pick/muse"))
            home._release(center("pick/muse"))
            self.assertEqual(home.slot, "muse")
        self.assertEqual(app.s.group, "Codex 出站")
        home.activate("details")
        self.assertTrue(home.expanded)
        home._key(SimpleNamespace(keysym="Escape", state=0))
        self.assertFalse(home.expanded)

    def test_home_entry_only_opens_connection_page(self):
        app = self.app
        app.select_page(5)
        self._observe_sample("claude", 1)
        app.runtime["tun"] = {"enable": False}
        app._home_proxy = False
        app._refresh_home()
        home = app.home.surface
        self.assertEqual(home.model.line("claude").action, "entry")
        local = SimpleNamespace(live=True, port=17899, owned=False, interrupted=False, task="")
        with patch.object(home, "command") as command:
            home.activate("entry")
            command.assert_called_once_with("desk-sources", "claude")
            with patch.object(home, "model", replace(home.model, independent=True)), patch.object(home, "launch", local):
                for interrupted in (False, True):
                    local.interrupted = interrupted
                    home.paint(round(760*home.scale), 640)
                    labels = [home.itemcget(i, "text") for i in home.find_all() if home.type(i) == "text"]
                    self.assertEqual(any("请核对应用代理 127.0.0.1:17899" in t for t in labels), not local.interrupted)
                home.activate("entry")
                command.assert_called_with("desk-sources", "claude")

    def test_home_dashboard_scaling_and_interaction_bounds(self):
        app = self.app
        app.select_page(5)
        surface = app.home.surface
        app.s.group_policies["Codex 出站"] = {"auto_switch_enabled": True}
        app._refresh_home()
        for theme in ("light", "dark"):
            app.apply_theme(theme)
            for width in (342, 398, 489, 553, 555, 574, 575, 619, 620, 769, 1030, 1590):
                px = round(width * surface.scale)
                surface.expanded = width % 2 == 0
                surface.paint(px, 600)
                hits = list(surface.hits.items())
                self.assertTrue({"explain", "pause", "quick", "details", "measure", "observe"} <= surface.hits.keys())
                self.assertTrue(all("pick/" + k in surface.hits for k in monitor.ROUTE_ORDER))
                for i, (key, (x,y,r,b)) in enumerate(hits):
                    self.assertTrue(0 <= x < r <= width+1, (width, key))
                    for other, (a,c,d,e) in hits[:i]:
                        self.assertTrue(r <= a or d <= x or b <= c or e <= y, (width, key, other))
                text = [surface.itemcget(k, "text") for k in surface.find_all() if surface.type(k) == "text"]
                self.assertIn("Claude", text)
                self.assertIn("自动切换总开关", text)
                self.assertIn("复测本组", text)

    def test_home_inline_policy_uses_existing_settings_and_never_selects_a_node(self):
        app = self.app
        app.select_page(5)
        surface = app.home.surface
        original = app.s.group
        surface.activate("pick/other")
        self.assertFalse(surface.model.automatic)
        surface.activate("configure")
        self.assertTrue(surface.tools)
        for mode, monitored, auto in (("monitor", True, False), ("auto", True, True),
                                      ("monitor", True, False), ("manual", False, False)):
            with self.subTest(mode=mode):
                surface.activate("mode/"+mode)
                self.assertEqual(surface.model.line("other").controls.mode, mode)
                self.assertEqual(app.route_monitor_vars["other"].get(), monitored)
                self.assertEqual(app.route_auto_vars["other"].get(), auto)
                self.assertEqual(app.s.group, original)
                self.assertEqual(surface.model.automatic, int(auto))
        saved = config_store.decode_config(self.file.read_bytes())
        self.assertFalse(group_policy(saved, app.s.route_bindings["other"])["monitor_enabled"])
        main.Controller.assert_not_called()

    def test_home_reliability_auto_confirmation_and_pinned_node_are_shared(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        for slot in monitor.RELIABILITY_ROUTES:
            home.activate("pick/" + slot)
            before = deepcopy(app.s)
            main.messagebox.askyesno.return_value = False
            home.activate("mode/auto")
            self.assertEqual(app.s, before)
            self.assertFalse(app.route_auto_vars[slot].get())
            main.messagebox.askyesno.return_value = True
            home.activate("mode/auto")
            self.assertTrue(app.route_auto_vars[slot].get())
            self.assertTrue(app.route_monitor_vars[slot].get())
            self.assertEqual(home.model.line(slot).controls.mode, "auto")
            home.activate("lock")
            self.assertTrue(home.model.line(slot).controls.locked)
            self.assertEqual(group_policy(app.s, app.s.route_bindings[slot])["pinned_node"],
                             app.data[app.s.route_bindings[slot]]["now"])
            home.activate("lock")
            self.assertFalse(home.model.line(slot).controls.locked)
            home.activate("mode/manual")
        self.assertEqual(main.messagebox.askyesno.call_count, 4)

    def test_home_drag_across_updated_group_never_locks_a_different_node(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        home.activate("controls")
        home.paint(round(870*home.scale), 800)
        x,y,r,b=home.hits["lock"]
        event=SimpleNamespace(x=(x+r)*home.scale/2, y=(y+b)*home.scale/2)
        with patch.object(home, "focus_set"), patch.object(app, "toggle_route_node_lock") as lock:
            home._press(event)
            data = deepcopy(app.data)
            data["Claude 出站"] = selector("日本 4", "日本 2")
            app.apply_node_snapshot(data)
            home._release(event)
            lock.assert_not_called()
        self.assertEqual(app.s.group, "Codex 出站")

    def test_home_policy_writes_blocked_during_rules_change_and_on_save_failure(self):
        app = self.app
        app.select_page(5)
        home = app.home.surface
        original = deepcopy(app.s)
        app.live_rules = []
        app.update_live_route_conflicts()
        app.update_route_cards()
        self.assertIsNone(home.model.line("codex").controls)
        home.activate("pick/codex")
        home.activate("mode/manual")
        self.assertEqual(app.s, original)
        app.live_rules = standard_rules(app.s)
        app.update_live_route_conflicts()
        app.update_route_cards()
        with patch("main.write_config_json", side_effect=PermissionError):
            home.activate("mode/manual")
            self.assertTrue(app.route_monitor_vars["codex"].get())
            self.assertEqual(home.model.line("codex").controls.mode, "monitor")
            self.assertEqual(app.s, original)

    def test_home_pause_failure_cannot_resume_silently(self):
        app = self.app
        app.select_page(5)
        with patch("main.write_config_json", side_effect=PermissionError):
            app.toggle_pause()
            self.assertTrue(app.s.paused)
            self.assertTrue(app.home.surface.model.temporary)
            app.toggle_pause()
            self.assertTrue(app.s.paused)
            self.assertIn("恢复失败", app.status.get())

    def test_home_errors_are_attributed_to_retested_group(self):
        app = self.app
        app.select_page(5)
        main.Controller.return_value.proxies.side_effect = OSError("offline")
        with patch("main.threading.Thread", side_effect=immediate_thread), patch.object(app, "record") as log:
            app._home_action("measure", "muse")
            self.drain_events()
            self.assertEqual(log.call_args.args[0], "Muse 出站")
            self.assertIn("Muse 复测失败", app.status.get())

    def test_home_observation_back_returns_to_same_service_without_config_change(self):
        app = self.app
        app.select_page(5)
        app.home.surface.activate("pick/muse")
        app._observe_focused()
        self.assertEqual(app.observation.slot, "muse")
        app.observation._choose("other")
        app._back_to_routes()
        self.assertEqual((app.active_page, app.home.surface.slot, app.s.group), (5, "other", "Codex 出站"))

    def test_observation_copy_is_numeric_allowlist_even_for_private_node_names(self):
        app = self.app
        app.select_page(5)
        data = deepcopy(app.data)
        private = "10.55.0.9 社区节点 私人名称 https://invalid.test/?secret=42"
        data[private] = {"type": "Vless"}
        data["Claude 出站"] = selector(private)
        app.apply_node_snapshot(data)
        self._observe_sample("claude", 123, manual=True)
        self._observe_sample("claude", None, manual=True)
        app.open_observation("claude")
        with patch.object(app, "_copy_text", return_value=True) as copy:
            app.observation._copy_summary()
            body = copy.call_args.args[0]
            self.assertIn("1/2", body)
            self.assertIn("123 ms", body)
            self.assertIn("手动测量 2 轮", body)
            for key in ("10.55", "私人名称", "invalid", "secret", "出站", "日本", "http"):
                self.assertNotIn(key, body)
            app.observation._choose("muse")
            app.observation._copy_summary()
            self.assertNotIn("123 ms", copy.call_args.args[0])

    def test_home_retest_cancelled_before_or_after_current_route_changed(self):
        app = self.app
        app.select_page(5)
        group = app.s.route_bindings["claude"]
        original = deepcopy(app.data)
        original[group] = selector("日本 2", "日本 4")
        for before in (True, False):
            for renamed in (True, False):
                with self.subTest(before=before, renamed=renamed):
                    app.apply_node_snapshot(deepcopy(original))
                    fresh = deepcopy(original)
                    if renamed:
                        fresh[group]["now"] = "日本 4"
                    else:
                        fresh["日本 2"]["server"] = "new.example"
                    main.Controller.return_value.proxies.side_effect = [fresh] if before else [original, fresh]
                    with patch("main.threading", Mock(wraps=threading, Thread=immediate_thread)), \
                            patch("monitor.ProbeCoordinator.delay", return_value=234) as delay:
                        app._home_action("measure", "claude")
                        self.drain_events()
                        self.assertEqual(delay.call_count, 0 if before else 1)
                    self.assertIn("未沿用旧结果", app.status.get())
                    row = app.home.surface.model.line("claude")
                    self.assertEqual(row.node, fresh[group]["now"])
                    self.assertFalse(row.metric)
                    self.assertFalse(app.connection_stale)

    def test_home_subscription_in_flight_does_not_cross_a_new_layout(self):
        app = self.app
        app.select_page(5)
        before = app.quality_signature
        reply = ("runtime_loaded", app.generation, app.runtime_revision, False,
                 {"mode":"rule"}, {"enabled": True}, app.live_rules, "", main.Subscription(1, 2, 1900000000))
        app._handle_event((*reply, before))
        self.assertEqual(app.home.surface.model.fraction, .5)
        newer = deepcopy(app.data)
        newer["日本 2"]["server"] = "new.example"
        app.apply_node_snapshot(newer)
        self.assertNotEqual(app.quality_signature, before)
        self.assertIsNone(app.home.surface.model.fraction)
        app._handle_event((*reply, before))
        self.assertIsNone(app.home.surface.model.fraction)
        self.assertEqual(app.runtime_next_due, 0)
        app._handle_event((*reply, app.quality_signature))
        self.assertEqual(app.home.surface.model.fraction, .5)

    def test_home_settings_shortcut_and_compact_policy_rows(self):
        app = self.app
        app.select_page(5)
        app.home.surface.activate("pick/domestic")
        app.home.surface.activate("configure")
        self.assertEqual(app.active_page, 2)
        app.root.update_idletasks()
        for width, side in ((281, "top"), (342, "top"), (1400, "left"), (390, "top")):
            app._fit_policy_rows(SimpleNamespace(width=round(width*app.scale)))
            for identity, actions in app._policy_rows:
                self.assertEqual(identity.pack_info()["side"], side)
                self.assertEqual(actions.pack_info()["side"], "right" if side=="left" else "top")
                self.assertTrue(all(w.winfo_manager()=="pack" for w in actions.winfo_children()))
            for switches, lock in app._policy_controls:
                if width in (281, 1400):
                    self.assertEqual(switches.pack_info()["side"], "top" if width == 281 else "left")
                    self.assertEqual(lock.pack_info()["side"], "top" if width == 281 else "right")
            self.assertTrue(all(s.winfo_manager() for s in app.route_auto_switches.values()))

    def _observe_sample(self, slot, delay, *, manual=False, error="", degraded=False):
        app = self.app
        group = app.s.route_bindings[slot]
        current = app.data[group]["now"]
        result = monitor.GroupCheckResult(group, current, {current: delay}, None, error)
        app.accept(("multi_result", app.generation, deepcopy(app.data), {group: result},
                    "确认失败" if degraded else "", not manual))

    def test_observer_opening_and_switching_never_change_settings_or_probe(self):
        app = self.app
        before, contents = deepcopy(app.s), self.file.read_bytes()
        with patch.object(app, "save", side_effect=AssertionError("write")), \
                patch.object(app, "launch_multi", side_effect=AssertionError("probe")), \
                patch.object(app, "focus_route", side_effect=AssertionError("change focus")):
            app._observe_focused()
            self.assertEqual(app.observation.slot, "codex")
            self.assertFalse(app.hero_card.winfo_manager())
            for slot in monitor.ROUTE_ORDER:
                app.observation.tabs._select(slot)
                self.assertEqual(app.active_page, 4)
                self.assertEqual(app.observation.slot, slot)
                if slot not in ("claude", "muse", "domestic"):
                    app.observation.source_tabs._select("full")
                    self.assertTrue(app.observation.chart.full)
                    self.assertFalse(app.observation.chart.series.points)
                else:
                    self.assertFalse(app.observation.chart.full)
                    self.assertFalse(app.observation.source_tabs.winfo_manager())
            app._back_to_routes()
        self.assertEqual(app.active_page, 0)
        self.assertTrue(app.hero_card.winfo_manager())
        self.assertEqual(self.file.read_bytes(), contents)
        self.assertEqual(app.s, before)
        app.launch.assert_not_called()
        main.Controller.assert_not_called()

    def test_observer_route_right_click_only_browses_and_card_left_click_is_unchanged(self):
        app = self.app
        current = app.s.group
        self.assertEqual(app.route_cards["claude"]._inspect_route(), "break")
        self.assertEqual((app.active_page, app.observation.slot), (4, "claude"))
        self.assertEqual(app.s.group, current)
        app._back_to_routes()
        with patch.object(app, "focus_route") as focus:
            app.route_cards["claude"]._click()
            focus.assert_called_once_with("claude")

    def test_observer_rounds_are_accepted_once_after_verified_readback(self):
        app = self.app
        app.open_observation("claude")
        for ms in (222, 166, None, 174):
            self._observe_sample("claude", ms)
        self._observe_sample("claude", 92, manual=True)
        self._observe_sample("claude", 71, error="429")
        snap = app.data
        for _ in range(30):
            app.apply_node_snapshot(snap, quiet=True)
            app.render()
        self.assertEqual(app.observation.chart.series.values, (222, 166, None, 174, 92))
        self.assertTrue(app.observation.chart.series.points[-1].manual)
        self.assertFalse(app.quality_store.data)
        self.assertEqual(app.s.group, "Codex 出站")
        self.assertFalse(app.route_cards["codex"]._series.points)
        self.assertIsNone(app.route_cards["claude"]._series)
        self.assertFalse(app.quality_store.dirty)

    def test_observer_degraded_event_waits_for_next_real_snapshot(self):
        app = self.app
        app.open_observation("claude")
        self._observe_sample("claude", 287)
        self._observe_sample("claude", None, degraded=True)
        self.assertTrue(app.observation.chart.held)
        self.assertEqual(app.observation.chart.series.values, (287,))
        self.assertIsNone(app.route_cards["claude"]._series)
        app.apply_node_snapshot(deepcopy(app.data), quiet=True)
        self.assertFalse(app.observation.chart.held)
        self.assertEqual(app.observation.chart.series.values, (287,))
        self.assertEqual(app.route_cards["claude"]._series.values, (287,))

    def test_observer_ignores_discarded_generation_and_survives_disconnect(self):
        app = self.app
        app.open_observation("claude")
        self._observe_sample("claude", 55)
        new = deepcopy(app.data)
        new["Claude 出站"] = selector("日本 1")
        app.accept(("node_snapshot", app.generation-1, new))
        self.assertEqual(app.observation.chart.series.values, (55,))
        app.accept(("error", app.generation, "测试断连"))
        self.assertTrue(app.observation.chart.held)
        self.assertIn("上次", app.observation.heading.cget("text"))
        self.assertIsNone(app.route_cards["claude"]._series)
        app._reset_connection()
        self.assertFalse(app.observation.chart.series.points)
        self.assertFalse(app.watch.trails)

    def test_observer_manual_measurement_and_policy_disable_are_isolated(self):
        app = self.app
        app.open_observation("claude")
        self._observe_sample("claude", 61)
        group = app.s.route_bindings["claude"]
        policy = {**group_policy(app.s, group), "monitor_enabled": False, "auto_switch_enabled": False}
        self.assertTrue(app.save(group_policies={**app.s.group_policies, group: policy}))
        app.render()
        self.assertFalse(app.observation.chart.series.points)
        self._observe_sample("claude", 88, manual=True)
        self.assertEqual(app.observation.chart.series.values, (88,))
        self.assertIn("定时测速已关闭", app.observation.reason.cget("text"))

    def test_observer_external_change_and_return_never_revive_history(self):
        app = self.app
        data = example_data()
        data["Claude 出站"] = selector("日本 2", "日本 1")
        app.apply_node_snapshot(data)
        self._observe_sample("claude", 231)
        app.open_observation("claude")
        for name in ("日本 1", "日本 2"):
            snap = deepcopy(data)
            snap["Claude 出站"]["now"] = name
            app.apply_node_snapshot(snap)
            self.assertFalse(app.observation.chart.series.points)
            self.assertIn(name, app.observation.heading.cget("text"))
        self.assertIn("2 次", app.observation.changes_heading.cget("text"))
        self.assertIn("日本 1", app.observation.changes.cget("text"))
        self.assertEqual(app.s.group, "Codex 出站")

    def test_observer_route_changes_and_domestic_accumulate_independently(self):
        app = self.app
        group = app.s.group
        app.open_observation("domestic")
        targets = monitor.domestic_probe_targets(app.s)
        app.accept(("domestic_result", app.generation, {k: {"ok": i > 0} for i, k in enumerate(targets)}))
        self.assertEqual(app.observation.chart.series.values, (len(targets)-1,))
        self._observe_sample("claude", 422)
        self.assertEqual(app.observation.chart.series.total, len(targets))
        self.assertEqual(app.s.group, group)
        app.observation._choose("claude")
        self.assertEqual(app.observation.chart.series.values, (422,))

    def test_observer_card_grid_and_chart_paint_on_hidden_canvas(self):
        app = self.app
        for n in (450, 322, None, 31, 115):
            self._observe_sample("claude", n)
        app.open_observation("claude")
        chart = app.observation.chart
        card = app.route_cards["claude"]
        for theme in ("light", "dark"):
            app.apply_theme(theme)
            for width in (320, 650, 900):
                chart.paint(width, 285)
                self.assertEqual(len(chart._coords), 5)
                self.assertEqual(chart._coords[2][1], chart._bounds[-1])
                chart._previous()
                self.assertEqual(chart._index, 4)
                chart._previous()
                self.assertEqual(chart._index, 3)
                x, y = chart._coords[2]
                chart._move(SimpleNamespace(x=x, y=y))
                self.assertEqual(chart._index, 2)
                labels = [chart.itemcget(n, "text") for n in chart.find_withtag("cursor")
                          if chart.type(n) == "text"]
                if width > 400:
                    self.assertIn("未响应", " ".join(labels))
                chart._clear()
                self.assertIsNone(chart._index)
            card.paint(377, round(card.scale * 97))
            texts = [card.itemcget(n, "text") for n in card.find_all() if card.type(n) == "text"]
            self.assertIn("Claude", texts)
            self.assertIn("日本 2", texts)
            self.assertTrue(any("115" in s for s in texts))

    def test_observer_chart_resets_cursor_when_data_changes(self):
        app = self.app
        app.open_observation("claude")
        self._observe_sample("claude", 199)
        c = app.observation.chart
        c.paint(655, 284)
        c._focus()
        self.assertEqual(c._index, 0)
        app.observation._choose("muse")
        self.assertFalse(c._coords)
        self.assertIsNone(c._index)
        c.paint(655, 284)
        self.assertFalse(c.find_withtag("cursor"))

    def test_observer_theme_and_narrow_header_reflow_reversible(self):
        app = self.app
        app.hero_node_var.set("冗长节点名称"*40 + "9037")
        with patch.object(app.hero_node_lbl, "winfo_width", return_value=232):
            for size, compact in ((455, True), (1500, False), (455, True), (1500, False)):
                with patch.object(app.hero_card.body, "winfo_width", return_value=size):
                    app._fit_hero()
                    self.assertEqual(app._hero_compact, compact)
                    text = app.hero_node_lbl.cget("text")
                    self.assertIn("…", text)
                    self.assertTrue(text.endswith("9037"))
        for width in (315, 720, 1250):
            app.observation._wrap_text(SimpleNamespace(width=width))
        self.assertLessEqual(app.observation.tabs.winfo_reqwidth(), 1250)

    def test_update_failure_keeps_event_pump_alive(self):
        app = self.app
        app.events.put(("update_downloaded", None, "missing", ""))
        app.events.put(("action", "pause"))
        with patch.object(app, "apply_upgrade", side_effect=ValueError("not exported")), \
                patch.object(app, "_schedule_background"), patch.object(app.root, "after") as after:
            app.tick()
            after.assert_called_with(180, app.tick)
            self.assertNotIn("not exported", app.status.get())
            app.tick()
            self.assertTrue(app.s.paused)


if __name__ == "__main__":
    unittest.main()

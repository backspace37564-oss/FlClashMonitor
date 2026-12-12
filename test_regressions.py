"""Offline regression cases for interaction, configuration, and proxy evidence."""

from dataclasses import replace
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from datetime import datetime
import gc
import json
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


class EvidenceTest(unittest.TestCase):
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
            finding = next(f for f in report.findings if f.title == "Anthropic API")
            self.assertEqual(finding.code, code)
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
        key = lambda: leakguard.fingerprint_config({"mode": "rule"}, [], Settings().route_bindings, data)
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
        key = lambda mode: leakguard.fingerprint_config({"mode": mode}, [], bindings, data)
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
                            ("messagebox", Mock())):
            stack.enter_context(patch("main." + name, value))
        stack.enter_context(patch("monitor.Controller.request", side_effect=AssertionError("unexpected network")))
        cls.root = tk.Tk()
        cls.root.withdraw()
        stack.callback(cls.root.destroy)
        cls.app = App(cls.root)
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
        app.s = Settings(group="Codex 出站", domestic_rules_verified=True)
        app.busy = app.diagnostic_busy = app.diagnostic_repairing = False
        app.diagnostic_waiting = app.runtime_busy = app.runtime_loading = app.egress_busy = False
        app.closing = app.config_read_failed = app.connection_stale = app.updating = False
        app.override_cancel = app.pending = app.diagnostic_report = None
        app._last_override_evidence = ""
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
        app.active_worker_generation = None
        app.last_launch_kind = ""
        app.quality_pending = False
        app._quality_retry = None
        app._quality_blocked_until = 0
        app._quality_cache = None
        app.quality_signature = ""
        app.quality_store = QualityStore(self.directory / "quality_history.json")
        app.quality_history = app.quality_store.data
        app.quality_next_due = time.monotonic() + 120
        app.domestic_next_due = 0
        app.logs.clear()
        app.events = queue.Queue()
        app.root.update_idletasks()
        main.messagebox.reset_mock(return_value=True, side_effect=True)
        main.Controller.reset_mock(return_value=True, side_effect=True)
        app.launch.reset_mock()
        app.refresh_runtime.reset_mock()
        app.route_next_due.clear()
        app.route_results.clear()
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

    def drain_events(self):
        count = 0
        while not self.app.events.empty():
            self.app._handle_event(self.app.events.get_nowait())
            count += 1
            self.assertLess(count, 100)
        return count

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
            self.assertEqual(app.runtime_mode_seg.get(), "rule")
            self.assertFalse(app.runtime_busy)
            api.configs.return_value = {"mode": "global", "tun": {"enable": False}}
            App.refresh_runtime(app, manual=True)
            self.drain_events()
            self.assertEqual(app.runtime_mode_seg.get(), "global")
            self.assertFalse(app.tun.get())
            self.assertIsNone(app.live_rules)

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
        app.activate_group("GLOBAL")
        self.assertEqual(app.s.group, "Test")
        app.activate_group("Codex 出站")
        self.assertEqual(app.s.regions, ())
        app.accept(("bind_result", app.generation, app.data))
        self.assertNotIn("GLOBAL", app.group["values"])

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
        self.assertEqual(app.s.regions, ("日本",))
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

    def test_legacy_partial_domestic_selections_survive_unrelated_click(self):
        app = self.app
        domains = ("deepseek.com", "kimi.com", "moonshot.cn", "a.test", "b.test")
        app.s = replace(app.s, domestic_domains=domains, domestic_probe_domains=("kimi.com", "a.test"))
        app._refresh_domestic_probe_vars()
        self.assertIn("◐", app.domestic_probe_chips["kimi"].key)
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

        def probe(s, groups, data, valid, controller, expected_signature, skip_nodes=()):
            calls.append(tuple(groups))
            self.assertEqual(expected_signature, app.quality_signature)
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
            app._quality_blocked_until = 0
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
            app._quality_blocked_until = 0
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

    def test_resize_and_panels_leave_room_for_nodes(self):
        app = self.app
        app.open_probe_selector(True)
        app.toggle_quality_panel()
        self.root.update_idletasks()
        for width, cols in ((690, 2), (830, 3), (1190, 4)):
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

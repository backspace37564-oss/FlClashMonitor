"""使用回环模拟控制器运行回归测试。"""
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit
from datetime import datetime

import requests
import tkinter as tk
import yaml

from diagnostics import (DiagnosticReport, Finding, diagnostic_repair_plan,
                         retry_after_seconds, run_diagnostics, recent_antigravity_issue)
from flclash_setup import (LABEL, LEGACY_LABELS, ROUTES, SCRIPT_NAME, SetupError, change_override,
                           inject_legacy_managed_rules, matching_flclash_pids, read_preferences, verify_live)
from monitor import _github_get, check_github_update, local_proxy_urls

from monitor import (Controller, Settings, check, discover_controller, is_newer_version,
                     DOMESTIC_HEALTH_DOMAINS, DOMESTIC_PROVIDERS,
                     load_settings, normalize_controller_url, parse_version, parse_yaml_controller, region,
                     GroupCheckResult, ProbeCoordinator, SwitchInfo, check_groups, group_policy,
                     merge_group_currents, normalize_group_policy, reconcile_group_snapshot,
                     settings_for_group, confirm_manual_selection, reconcile_group_measurements,
                     quality_score, ServiceProbe)
from main import (App, ensure_rule_mode, migrate_legacy_file, override_script_text, parse_domain_text,
                  route_group_options, route_policy_support, verify_applied_routes, write_config_json)
from ui_kit import FilterChip, NodeCardGrid, ToggleSwitch
from quality import (ProbeResult, QualityStore, probe_shard, probe_url_hash,
                     quality_score as robust_quality_score, subscription_signature)


class FailoverTest(unittest.TestCase):
    def setUp(self):
        self.current = "JP/01"
        self.delays = {"JP/01":[60], "东京 02":[30], "US-03":[5]}
        self.changes = []
        self.probes = []
        self.config_patches = []
        self.core_mode = "rule"
        self.tun_enabled = True
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass

            def answer(self,obj):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(obj).encode())

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer local-test":
                    self.send_error(401)
                    return
                path = urlsplit(self.path).path
                if path == "/proxies":
                    nodes = {n:{"type":"Vmess"} for n in owner.delays}
                    nodes["选择"] = {"type":"Selector","all":list(nodes),"now":owner.current}
                    self.answer({"proxies":nodes})
                elif path == "/configs":
                    self.answer({
                        "mode": owner.core_mode,
                        "mixed-port": 7890,
                        "tun": {"enable": owner.tun_enabled},
                    })
                elif path == "/rules":
                    self.answer({"rules": [{"type": "Domain", "proxy": "DIRECT"},
                                           {"type": "Match", "proxy": "选择"}]})
                else:
                    name = unquote(path[9:-6])
                    owner.probes.append(name)
                    values = owner.delays[name]
                    self.answer({"delay":values.pop(0) if len(values)>1 else values[0]})

            def do_PUT(self):
                if unquote(self.path) != "/proxies/选择":
                    self.send_error(404)
                    return
                owner.current = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["name"]
                owner.changes.append(owner.current)
                self.answer({})

            def do_PATCH(self):
                if self.headers.get("Authorization") != "Bearer local-test":
                    self.send_error(401)
                    return
                if urlsplit(self.path).path != "/configs":
                    self.send_error(404)
                    return
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.config_patches.append(payload)
                if "mode" in payload:
                    if payload["mode"] not in ("rule", "global", "direct"):
                        self.send_error(400)
                        return
                    owner.core_mode = payload["mode"]
                if "tun" in payload:
                    owner.tun_enabled = bool(payload["tun"].get("enable"))
                self.answer({})
        self.server = ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.settings = Settings(api=f"http://127.0.0.1:{self.server.server_port}", secret="local-test",
                                 group="选择", regions=("日本",))

    def run_check(self, probe_all=True, **opts):
        api = Controller(replace(self.settings,**opts))
        return check(api,api.proxies(),lambda:True,lambda _:None,probe_all=probe_all)

    def test_keep_and_retry(self):
        self.run_check()
        self.delays[self.current] = [0,70]
        self.run_check()
        self.assertEqual(self.changes,[])

    def test_filter_and_recover(self):
        self.delays[self.current] = [1501,0]
        current,values,changed = self.run_check()
        self.assertTrue(changed)
        self.assertEqual(current,"东京 02")
        self.assertNotIn("US-03",values)

    def test_outside_pool(self):
        self.current = "US-03"
        self.run_check(paused=True)
        self.run_check(regions=())
        self.assertFalse(self.changes)
        self.run_check()
        self.assertEqual(self.changes,["东京 02"])

    def test_empty_healthy_pool(self):
        self.delays["JP/01"] = [0]
        self.delays["东京 02"] = [1501]
        self.run_check()
        self.assertFalse(self.changes)

    def test_stable_ip(self):
        mode = {"选择": "稳住 IP"}
        self.delays[self.current] = [2200]
        self.run_check(group_modes=mode, regions=("日本",))
        self.delays[self.current] = [0, 2200]
        self.run_check(group_modes=mode, regions=("日本",))
        self.assertEqual(self.changes, [])
        self.delays[self.current] = [0, 0]
        self.delays["东京 02"] = [0]
        self.run_check(group_modes=mode, regions=("日本",))
        self.assertEqual(self.changes, [])
        self.delays["东京 02"] = [1800]
        self.run_check(group_modes=mode, regions=("日本",))
        self.assertEqual(self.changes, ["东京 02"])
        # 单选切换到另一个国家后，应自动切到该国家节点并稳住
        self.run_check(group_modes=mode, regions=("美国",))
        self.assertEqual(self.current, "US-03")
        self.assertEqual(self.changes, ["东京 02", "US-03"])
        # 未指定地区时回退锁定当前节点所在地区
        self.delays["US-03"] = [2500]
        self.run_check(group_modes=mode, regions=())
        self.assertEqual(self.changes, ["东京 02", "US-03"])

    def test_speed_first(self):
        self.settings = replace(self.settings, speed_delta=0)
        mode = {"选择": "速度优先"}
        self.run_check(group_modes=mode, paused=True)
        self.assertFalse(self.changes)
        self.run_check(group_modes=mode)
        self.assertEqual(self.changes, ["东京 02"])
        self.delays["JP/01"] = [30]
        self.run_check(group_modes=mode)
        self.assertEqual(self.changes, ["东京 02"])
        self.run_check(group_modes=mode, regions=("美国","日本"))
        self.assertEqual(self.current, "US-03")

    def test_quiet_probe(self):
        for mode in ("稳住 IP","阈值切换"):
            with self.subTest(mode=mode):
                self.probes.clear()
                self.run_check(probe_all=False, group_modes={"选择": mode})
                self.assertEqual(self.probes, [self.current])
        self.delays[self.current] = [0,0]
        result = self.run_check(probe_all=False)
        self.assertEqual(self.probes[-3:], ["JP/01","JP/01","东京 02"])
        self.assertEqual((result.switch.old,result.switch.new), ("JP/01","东京 02"))
        self.assertEqual(result.switch.new_delay, 30)

    def test_speed_delta_boundary(self):
        mode = {"选择": "速度优先"}
        self.delays[self.current] = [109]
        result = self.run_check(probe_all=False, group_modes=mode)
        self.assertIsNone(result.switch)
        self.assertIn("东京 02", self.probes)
        self.delays[self.current] = [110]
        result = self.run_check(group_modes=mode)
        self.assertEqual((result.switch.old_delay, result.switch.new_delay), (110,30))
        self.assertIn("80 ms", result.switch.reason)
        self.delays[self.current] = [0,0]
        result = self.run_check(group_modes=mode, speed_delta=5000)
        self.assertEqual(result.current, "JP/01")

    def test_region_aliases(self):
        for name in ("纽约", "SEA-2", "DFW", "ORD", "Virginia", "芝加哥", "NYC01"):
            self.assertEqual(region(name), "美国")
        for name, expected in [("印度尼西亚","印尼"), ("BKK","泰国"), ("Saigon","越南"),
                               ("MNL","菲律宾"), ("Istanbul","土耳其"), ("EZE","阿根廷"),
                               ("ZRH","瑞士"), ("ARN","瑞典"), ("Milan","意大利"),
                               ("MAD","西班牙"), ("GRU","巴西"), ("WAW","波兰"),
                               ("Dublin","爱尔兰"), ("🇲🇽 MX","墨西哥"), ("DXB","阿联酋"),
                               ("SEARCH","其他")]:
            self.assertEqual(region(name), expected)

    def test_config_compatibility(self):
        legacy = {"regions":["日本"], "group":"选择", "future_option":{"v":1}, "paused":True}
        settings = load_settings(legacy)
        self.assertEqual(settings.speed_delta, 80)
        self.assertEqual(settings.regions, ("日本",))
        self.assertEqual(settings.group, "选择")
        self.assertTrue(settings.paused)
        self.assertEqual(settings.theme_mode, "system")
        self.assertFalse(settings.probe_panel_expanded)
        self.assertEqual(settings.route_bindings["domestic"], "DIRECT")
        self.assertEqual(settings.route_bindings["claude"], "Claude 出站")
        self.assertIn("claude.com", settings.claude_domains)
        self.assertIn("deepseek.com", settings.domestic_domains)
        self.assertEqual(load_settings({}), Settings())
        for bad in (-1,5001):
            with self.assertRaises(ValueError):
                load_settings({"speed_delta":bad})

    def test_unknown_options_and_previous_config_are_preserved(self):
        settings = load_settings({"future_option": {"v": 1}, "group": "选择"})
        self.assertEqual(settings.extra["future_option"], {"v": 1})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            path.write_text(json.dumps({"future_option": {"v": 1}, "group": "旧组"}), encoding="utf-8")
            write_config_json(path, settings)
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["future_option"], {"v": 1})
            self.assertNotIn("extra", raw)
            backup = json.loads(path.with_suffix(".backup.json").read_text(encoding="utf-8"))
            self.assertEqual(backup["group"], "旧组")
            self.assertEqual(backup["future_option"], {"v": 1})

    def test_migration_never_overwrites_or_deletes_user_files(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source.json"
            destination = Path(folder) / "dest.json"
            source.write_text('{"group":"old"}', encoding="utf-8")
            migrate_legacy_file(source, destination)
            self.assertEqual(json.loads(destination.read_text())["group"], "old")
            self.assertTrue(source.exists())
            destination.write_text('{"group":"new"}', encoding="utf-8")
            migrate_legacy_file(source, destination)
            self.assertEqual(json.loads(destination.read_text())["group"], "new")

    def test_config_read_failure_blocks_overwrite(self):
        app = App.__new__(App)
        app.config_read_failed = True
        app.s = Settings()
        app.display = Mock()
        self.assertFalse(app.save(interval=30))
        self.assertIn("保护原文件", app.display.call_args.args[0])

    def test_domestic_defaults_upgrade_preserves_customizations(self):
        upgraded = load_settings({
            "domestic_domains": ["DeepSeek.com", " deepseek.com ", "custom-model.cn"],
        })
        self.assertIn("dashscope.aliyuncs.com", upgraded.domestic_domains)
        self.assertIn("xf-yun.com", upgraded.domestic_domains)
        self.assertIn("custom-model.cn", upgraded.domestic_domains)
        self.assertEqual(upgraded.domestic_domains.count("deepseek.com"), 1)
        self.assertEqual(upgraded, load_settings(upgraded.__dict__))
        legacy_removed = load_settings({"domestic_domains": ["kimi.com", "custom-model.cn"]})
        self.assertNotIn("deepseek.com", legacy_removed.domestic_domains)
        self.assertNotIn("moonshot.cn", legacy_removed.domestic_domains)
        self.assertIn("deepseek.com", legacy_removed.domestic_domain_exclusions)
        self.assertIn("dashscope.aliyuncs.com", legacy_removed.domestic_domains)
        removed = load_settings({
            "domestic_domains": ["kimi.com"],
            "domestic_domain_exclusions": ["deepseek.com"],
            "domestic_defaults_version": 2,
        })
        self.assertNotIn("deepseek.com", removed.domestic_domains)
        self.assertEqual(parse_domain_text(" DeepSeek.com;deepseek.com kimi.com "),
                         ("deepseek.com", "kimi.com"))

    def test_probe_panel_upgrade_collapses_once_then_preserves_choice(self):
        self.assertFalse(load_settings({"probe_panel_expanded": True}).probe_panel_expanded)
        self.assertTrue(load_settings({
            "probe_panel_expanded": True, "probe_panel_schema": 1,
        }).probe_panel_expanded)
        self.assertFalse(load_settings({"probe_panel_expanded": "invalid"}).probe_panel_expanded)

    def test_probe_panel_collapsed_has_no_layout_body(self):
        app = App.__new__(App)
        app.s = Settings(probe_panel_expanded=False)
        app.probe_panel = Mock()
        app.probe_selector_btn = Mock()
        app.update_route_cards = Mock()
        app.domestic_probe_selected_count = 2
        app._set_probe_panel_visibility()
        app.probe_panel.pack_forget.assert_called_once_with()
        app.probe_panel.pack.assert_not_called()
        self.assertIn("已选 2", app.probe_selector_btn.set_text.call_args.args[0])
        app.s = replace(app.s, probe_panel_expanded=True)
        app._set_probe_panel_visibility()
        app.probe_panel.pack.assert_called_once_with(fill="x", pady=(2, 0))
        self.assertIn("收起", app.probe_selector_btn.set_text.call_args.args[0])

    def test_group_timing_targets_the_selected_group_and_rejects_bad_input(self):
        app = App.__new__(App)
        app.s = Settings(group="选择", group_policies={"选择": {"interval": 60}})
        app.group_timing_vars = {
            "interval": Mock(get=Mock(return_value="120")),
            "threshold": Mock(get=Mock(return_value="1500")),
            "speed_delta": Mock(get=Mock(return_value="80")),
        }
        app._loading_group_timing = False
        app.group_timing_state = Mock()
        app.display = Mock()
        app._refresh_group_timing = Mock()
        app.route_next_due = {}
        app.next_run = 0
        app.earliest_due = Mock(return_value=123)
        app.save = Mock(side_effect=lambda **updates: setattr(app, "s", replace(app.s, **updates)) or True)
        self.assertTrue(app.save_group_timing())
        self.assertEqual(group_policy(app.s, "选择")["interval"], 120)
        self.assertGreater(app.route_next_due["选择"], 0)
        self.assertEqual(app.next_run, 123)
        self.assertIn("选择", app.display.call_args.args[0])
        self.assertIn("120 秒", app.display.call_args.args[0])
        app.group_timing_vars["interval"].get.return_value = "not-a-number"
        app.save.reset_mock()
        self.assertFalse(app.save_group_timing(quiet=True))
        app.save.assert_not_called()
        self.assertEqual(app.group_timing_vars["interval"].get(), "not-a-number")

    def test_domain_readback_requires_complete_rules_and_no_stale_direct(self):
        app = App.__new__(App)
        app.s = Settings(domestic_domains=("deepseek.com",), domestic_rules_verified=True)
        app.domestic_domains_var = Mock(get=Mock(return_value="deepseek.com"))
        app.codex_domains_var = Mock(get=Mock(return_value=", ".join(app.s.codex_domains)))
        app.claude_domains_var = Mock(get=Mock(return_value=", ".join(app.s.claude_domains)))
        app.muse_domains_var = Mock(get=Mock(return_value=", ".join(app.s.muse_domains)))
        app.domain_status_var = Mock()
        app.domain_status_var.get.return_value = ""
        app.runtime = {"mode": "rule"}
        app.live_rules = [
            {"type": "DomainSuffix", "payload": "deepseek.com", "proxy": "DIRECT"},
            *({"type": "DomainSuffix", "payload": domain, "proxy": "Codex 出站"}
              for domain in app.s.codex_domains),
            *({"type": "DomainSuffix", "payload": domain, "proxy": "Claude 出站"}
              for domain in app.s.claude_domains),
            *({"type": "DomainSuffix", "payload": domain, "proxy": "Muse 出站"}
              for domain in app.s.muse_domains),
            {"type": "GeoSite", "payload": "google", "proxy": "Antigravity 出站"},
            {"type": "Match", "proxy": "🚀 节点选择"},
        ]
        app.update_domain_status()
        self.assertIn("已回读确认", app.domain_status_var.set.call_args.args[0])
        app.live_rules.pop(0)
        app.update_domain_status()
        self.assertIn("重新应用覆写", app.domain_status_var.set.call_args.args[0])
        app.s = replace(app.s, applied_domestic_domains=("old-custom.cn", "deepseek.com"))
        app.live_rules.insert(0, {"type": "DomainSuffix", "payload": "deepseek.com", "proxy": "DIRECT"})
        app.live_rules.insert(0, {"type": "DomainSuffix", "payload": "old-custom.cn", "proxy": "DIRECT"})
        app.update_domain_status()
        self.assertIn("残留", app.domain_status_var.set.call_args.args[0])

    def test_cancel_before_switch(self):
        api = Controller(self.settings)
        cancel = threading.Event()
        self.delays[self.current] = [0,0]
        def progress(message):
            if message == "正在切换":
                cancel.set()
        result = check(api,api.proxies(),lambda: not cancel.is_set(),progress)
        self.assertIsNone(result.switch)
        self.assertEqual(self.changes, [])

    def test_runtime_config_api(self):
        api = Controller(self.settings)
        config = api.configs()
        self.assertEqual((config["mode"], config["mixed-port"], config["tun"]["enable"]),
                         ("rule", 7890, True))
        api.set_mode("global")
        api.set_tun(False)
        self.assertEqual((self.core_mode, self.tun_enabled), ("global", False))
        self.assertEqual(self.config_patches, [{"mode": "global"}, {"tun": {"enable": False}}])
        with self.assertRaises(ValueError):
            api.set_mode("twice")
        with self.assertRaises(ValueError):
            api.set_tun("off")

    def test_group_policies_are_independent(self):
        settings = Settings(
            group="组 A",
            group_policies={
                "组 A": {"mode": "稳住 IP", "regions": ["日本"], "interval": 30,
                       "threshold": 800, "probe_url": "https://google.com/"},
                "组 B": {"mode": "速度优先", "regions": ["美国"], "interval": 90,
                       "threshold": 1200, "probe_url": "https://chatgpt.com/",
                       "pinned_node": "US-01"},
            },
        )
        a, b = settings_for_group(settings, "组 A"), settings_for_group(settings, "组 B")
        self.assertEqual((a.group, a.regions, a.interval, a.threshold),
                         ("组 A", ("日本",), 30, 800))
        self.assertEqual((b.group, b.regions, b.interval, b.threshold),
                         ("组 B", ("美国",), 90, 1200))
        self.assertFalse(a.paused)
        self.assertTrue(b.paused)
        self.assertEqual(group_policy(settings, "组 B")["pinned_node"], "US-01")
        protected = normalize_group_policy({}, {"group": "🚀 节点选择"})
        self.assertFalse(protected["monitor_enabled"])
        self.assertFalse(protected["auto_switch_enabled"])

    def test_shared_probe_cache_deduplicates(self):
        coordinator = ProbeCoordinator(ttl=10)
        calls = []
        api = SimpleNamespace(
            s=Settings(url="https://probe.example/"),
            delay=lambda name: calls.append(name) or 42,
        )
        self.assertEqual(coordinator.delay(api, "node"), 42)
        self.assertEqual(coordinator.delay(api, "node"), 42)
        self.assertEqual(calls, ["node"])

    def test_retry_reprobes_after_timeout(self):
        coordinator = ProbeCoordinator(ttl=10)
        api = SimpleNamespace(s=self.settings, delay=Mock(side_effect=[None, 42]))
        self.assertIsNone(coordinator.delay(api, "node"))
        self.assertEqual(coordinator.delay(api, "node"), 42)
        self.assertEqual(coordinator.delay(api, "node"), 42)
        self.assertEqual(api.delay.call_count, 2)

    def test_manual_measure_cannot_switch_even_if_current_has_failed(self):
        self.delays[self.current] = [0, 0]
        data = Controller(self.settings).proxies()
        results = check_groups(self.settings, ("选择",), data, lambda: True, lambda _: None, allow_switch=False)
        self.assertEqual(results["选择"].current, self.current)
        self.assertEqual(results["选择"].values["东京 02"], 30)
        self.assertEqual(self.probes.count(self.current), 2)
        self.assertFalse(self.changes)
        self.assertFalse(self.config_patches)

    def test_manual_selection_rechecks_stale_controller_without_repeating_the_write(self):
        api = Controller(self.settings)
        before = api.proxies()
        api.switch("东京 02")
        after = api.proxies()
        reader = Mock()
        reader.proxies.side_effect = [before, requests.Timeout(), after]
        data, confirmed = confirm_manual_selection(reader, "选择", "东京 02", before, Mock())
        self.assertTrue(confirmed)
        self.assertEqual(data["选择"]["now"], "东京 02")
        self.assertEqual(self.changes, ["东京 02"])
        reader.switch.assert_not_called()

    def test_manual_noop_still_emits_live_snapshot(self):
        app = App.__new__(App)
        app.s = self.settings
        app.override_cancel = None
        app.busy = False
        app.generation = 0
        app.cancel = threading.Event()
        app.values = {}
        app.events = Mock()
        self.current = "东京 02"
        thread_tools = SimpleNamespace(Thread=lambda target, **_: SimpleNamespace(start=target))
        with patch("main.threading", thread_tools):
            app.launch("manual", "东京 02")
        result = app.events.put.call_args_list[0].args[0]
        self.assertEqual(result[:2], ("result", 0))
        self.assertEqual(result[2]["选择"]["now"], "东京 02")
        self.assertFalse(self.changes)

    def test_live_selection_wins_over_cached_probe_current_without_crossing_groups(self):
        dataset = Controller(self.settings).proxies()
        dataset["Other"] = {**dataset["选择"]}
        dataset["选择"]["now"] = "东京 02"
        first = GroupCheckResult("选择", "JP/01", {"JP/01": 12, "东京 02": 49}, None, "")
        second = GroupCheckResult("Other", "JP/01", {"JP/01": 76}, None, "")
        result = reconcile_group_measurements(dataset, {"选择": first, "Other": second}, {})
        self.assertEqual(result["选择"].current, "东京 02")
        self.assertEqual(result["选择"].values["东京 02"], 49)
        self.assertEqual(result["Other"].current, "JP/01")
        self.assertEqual(result["Other"].values["JP/01"], 76)

    def test_passive_group_probes_use_group_endpoint_without_switching(self):
        proxies = Controller(self.settings).proxies()
        passive_groups = {
            "自动组": {"type": "URLTest", "now": "JP/01"},
            "故障组": {"type": "Fallback", "now": "东京 02"},
            "负载组": {"type": "LoadBalance"},
            "DIRECT": {"type": "Direct"},
        }
        proxies.update(passive_groups)
        self.delays.update({name: [42] for name in passive_groups})
        settings = replace(self.settings, group_policies={
            name: {"monitor_enabled": True, "auto_switch_enabled": True}
            for name in passive_groups
        })
        results = check_groups(settings, passive_groups, proxies, lambda: True, lambda _: None)
        self.assertCountEqual(self.probes, passive_groups)
        self.assertFalse(self.changes)
        for name, item in passive_groups.items():
            self.assertEqual(results[name], GroupCheckResult(name, item.get("now", ""), {name: 42}, None, ""))

    def test_reads_the_live_fallback_group(self):
        self.assertEqual(Controller(self.settings).fallback_target(), "选择")

    def test_global_pause_blocks_an_enabled_route_from_switching(self):
        settings = replace(self.settings, paused=True, group_policies={
            "选择": {"monitor_enabled": True, "auto_switch_enabled": True,
                   "mode": "速度优先", "speed_delta": 0, "regions": ["日本"]},
        })
        proxies = Controller(settings).proxies()
        results = check_groups(settings, ("选择",), proxies, lambda: True, lambda _: None)
        self.assertIn("东京 02", results["选择"].values)
        self.assertIsNone(results["选择"].switch)
        self.assertFalse(self.changes)

    def test_group_result_overrides_stale_card_snapshot(self):
        proxies = {
            "组 A": {"type": "Selector", "now": "旧节点", "all": ["旧节点", "新节点"]},
            "旧节点": {"type": "Socks5"},
            "新节点": {"type": "Socks5"},
        }
        results = {
            "组 A": GroupCheckResult(
                "组 A", "新节点", {"旧节点": 90, "新节点": 40},
                SwitchInfo("旧节点", "新节点", 90, 40, "阈值切换"), "",
            )
        }
        merged = merge_group_currents(proxies, results)
        self.assertEqual(merged["组 A"]["now"], "新节点")
        self.assertEqual(proxies["组 A"]["now"], "旧节点")

        failed = {
            "组 A": GroupCheckResult("组 A", "", {}, None, "controller error")
        }
        self.assertEqual(merge_group_currents(proxies, failed), proxies)

        fresh, error = reconcile_group_snapshot(
            proxies, results, lambda: {
                **proxies,
                "组 A": {**proxies["组 A"], "now": "最终节点"},
            },
        )
        self.assertEqual(fresh["组 A"]["now"], "最终节点")
        self.assertEqual(error, "")

        fallback, error = reconcile_group_snapshot(
            proxies, results, lambda: (_ for _ in ()).throw(RuntimeError("offline")),
        )
        self.assertEqual(fallback["组 A"]["now"], "新节点")
        self.assertIn("回读失败", error)

    def test_names(self):
        for name,expected in [("🇯🇵-02","日本"),("Singapore-01","新加坡"),("Australia","澳大利亚"),
                              ("SanJose04","美国"),("BUSINESS","其他"),("狮城","新加坡")]:
            self.assertEqual(region(name),expected)

    def test_controller_discovery(self):
        self.assertEqual(normalize_controller_url("127.0.0.1:9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url(":9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url("0.0.0.0:9097"), "http://127.0.0.1:9097")
        self.assertEqual(normalize_controller_url("[::]:9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url("https://127.0.0.1:9443/"), "https://127.0.0.1:9443")
        self.assertEqual(normalize_controller_url(""), "")

        api, secret = parse_yaml_controller(
            'mixed-port: 7890\nexternal-controller: "127.0.0.1:9090" # comment\nsecret: \'my-sec #1\'\n'
        )
        self.assertEqual((api, secret), ("http://127.0.0.1:9090", "my-sec #1"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                discover_controller([("missing", root / "none.json")])

            disabled = root / "disabled.json"
            disabled.write_text(json.dumps({"external-controller": "", "secret": "x"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                discover_controller([("FlClash", disabled)])

            cfg_json = root / "config.json"
            cfg_json.write_text(json.dumps({"external-controller": "0.0.0.0:9091", "secret": "s123"}), encoding="utf-8")
            self.assertEqual(
                discover_controller([("FlClash 运行配置", cfg_json)]),
                ("http://127.0.0.1:9091", "s123", "FlClash 运行配置"),
            )

            sp = root / "shared_preferences.json"
            sp.write_text(json.dumps({
                "flutter.config": json.dumps({"patchClashConfig": {"external-controller": ":9092", "secret": "pref-sec"}})
            }), encoding="utf-8")
            self.assertEqual(
                discover_controller([("FlClash 应用偏好", sp)]),
                ("http://127.0.0.1:9092", "pref-sec", "FlClash 应用偏好"),
            )

    def test_version_and_update_repo(self):
        self.assertEqual(parse_version("v1.3.0"), (1, 3, 0))
        self.assertEqual(parse_version("1.10.2"), (1, 10, 2))
        self.assertTrue(is_newer_version("v1.4.0", "1.3.0"))
        self.assertTrue(is_newer_version("1.3.1", "1.3"))
        self.assertFalse(is_newer_version("v1.3.0", "1.3.0"))
        self.assertFalse(is_newer_version("1.2.9", "1.3.0"))
        self.assertEqual(load_settings({"update_repo": "owner/repo"}).update_repo, "owner/repo")
        with self.assertRaises(ValueError):
            load_settings({"update_repo": "not-a-repo"})
        migrated = load_settings({"route_bindings": {"other": "GLOBAL"}})
        self.assertEqual(migrated.route_bindings["other"], "🚀 节点选择")
        protected = load_settings({
            "group_policies": {
                "🚀 节点选择": {"monitor_enabled": True, "auto_switch_enabled": True},
            },
        }).group_policies["🚀 节点选择"]
        self.assertTrue(protected["monitor_enabled"])
        self.assertTrue(protected["auto_switch_enabled"])
        ui_s = load_settings({"theme": "light", "view_mode": "table", "hide_timeout": True})
        self.assertEqual((ui_s.theme, ui_s.view_mode, ui_s.hide_timeout), ("light", "table", True))
        for bad in ({"theme": "blue"}, {"view_mode": "grid"}, {"hide_timeout": "yes"}):
            with self.assertRaises(ValueError):
                load_settings(bad)


class DiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.log = Path(self.temp.name) / "language_server.log"
        self.now = datetime(2026, 12, 7, 15, 10)
        self.settings = Settings(secret="private-test-token", domestic_domains=("deepseek.com",),
                                 domestic_rules_verified=True,
                                 codex_domains=("openai.com",))
        self.api = Mock()
        proxy = {"type": "Vless"}
        select = lambda endpoint: {"type": "Selector", "now": endpoint, "all": [endpoint]}
        self.api.proxies.return_value = {
            "Antigravity 出站": select("日本 A"), "Codex 出站": select("日本 B"),
            "Claude 出站": select("日本 D"), "日本 D": proxy,
            "Muse 出站": select("日本 M"), "日本 M": proxy,
            "🚀 节点选择": select("日本 C"), "日本 A": proxy, "日本 B": proxy, "日本 C": proxy,
            "DIRECT": {"type": "Direct"},
        }
        self.api.configs.return_value = {"mode": "rule", "tun": {"enable": True}, "mixed-port": 7890}
        self.api.rules.return_value = [
            {"type": "DomainSuffix", "payload": "deepseek.com", "proxy": "DIRECT"},
            {"type": "GeoSite", "payload": "google", "proxy": "Antigravity 出站"},
            {"type": "DomainSuffix", "payload": "openai.com", "proxy": "Codex 出站"},
            *({"type": "DomainSuffix", "payload": domain, "proxy": "Claude 出站"}
              for domain in self.settings.claude_domains),
            *({"type": "DomainSuffix", "payload": domain, "proxy": "Muse 出站"}
              for domain in self.settings.muse_domains),
            {"type": "Match", "proxy": "🚀 节点选择"},
        ]
        self.api.service_probe.side_effect = lambda *args, **kwargs: ServiceProbe(200, 32, {}, {})
        self.api.delay.return_value = 80

    def report(self):
        return run_diagnostics(self.settings, controller=lambda _: self.api, log_path=self.log,
                               port_open=lambda _: True, windows_proxy=lambda: {"enabled": False}, now=self.now)

    def test_diagnostics_pass_without_changing_settings_or_nodes(self):
        report = self.report()
        self.assertFalse(report.action)
        self.assertIn("未发现异常", report.headline)
        self.assertIn("模型回复请在 Antigravity", report.summary())
        self.api.delay.assert_any_call("日本 A", url="https://daily-cloudcode-pa.googleapis.com/",
                                      timeout_ms=4000, expected="404")
        self.api.service_probe.assert_any_call("日本 D", "https://claude.ai/",
                                              timeout_ms=4000, expected="200-499")
        self.api.service_probe.assert_any_call("日本 D", "https://api.anthropic.com/",
                                              timeout_ms=4000, expected="200-499")
        self.api.service_probe.assert_any_call("日本 M", "https://api.meta.ai/v1/models",
                                              timeout_ms=4000, expected="200-499")
        self.api.delay.assert_any_call("DIRECT", url="https://deepseek.com/",
                                      timeout_ms=4000, expected="200-499")
        self.assertTrue(all(call[0] in {"proxies", "configs", "rules", "delay", "service_probe"}
                            for call in self.api.mock_calls))

    def test_mixed_match_and_recent_region_errors_are_actionable(self):
        self.log.write_text("W1207 15:09:01 Detected location: CN private-test-token\n", encoding="utf-8")
        self.api.rules.return_value.insert(3, {"type": "MATCH", "proxy": "DIRECT"})
        report = self.report()
        self.assertEqual(report.action, "settings")
        self.assertEqual(report.ordered_findings[0].title, "其他流量规则")
        self.assertIn("当前 MATCH 指向「DIRECT」", report.summary())
        self.assertIn("Google 判定地区为 CN", report.summary())
        self.assertNotIn(self.settings.secret, report.summary())

    def test_domestic_diagnostics_probe_only_selected_domains(self):
        self.settings = replace(
            self.settings,
            domestic_domains=("deepseek.com", "kimi.com"),
            domestic_probe_domains=("deepseek.com",),
        )
        self.api.delay.reset_mock()
        report = self.report()
        self.api.delay.assert_any_call("DIRECT", url="https://deepseek.com/",
                                      timeout_ms=4000, expected="200-499")
        domestic_calls = [call for call in self.api.delay.call_args_list
                          if len(call.args) > 1 and "kimi.com" in str(call.kwargs.get("url", ""))]
        self.assertFalse(domestic_calls)
        self.assertIn("已选择 1/2 个域名", report.summary())
        self.assertEqual(recent_antigravity_issue(self.log, self.now.replace(hour=16)), "")

    def test_auth_failure_with_no_further_reads(self):
        self.api.proxies.side_effect = ValueError("控制器返回 HTTP 401")
        report = self.report()
        self.assertEqual(report.action, "bind")
        self.assertIn("拒绝认证", report.summary())
        self.api.configs.assert_not_called()
        self.api.delay.assert_not_called()

    def test_global_mode_and_broken_service_probe_are_distinct(self):
        self.api.configs.return_value["mode"] = "global"
        self.api.delay.side_effect = lambda name, **opts: None if opts["expected"] == "404" else 32
        report = self.report()
        self.assertIn("六路规则需要规则模式", report.summary())
        status = {item.title: item.level for item in report.findings}
        self.assertEqual(status["Google 通用连通"], "ok")
        self.assertEqual(status["Antigravity 服务入口"], "warning")
        self.api.rules.assert_not_called()

    def test_apply_verifies_running_rules_instead_of_only_listener_ports(self):
        verify_applied_routes(self.api, self.settings)
        self.api.rules.return_value[-1]["proxy"] = "DIRECT"
        with self.assertRaisesRegex(SetupError, "其他流量规则未通过核验"):
            verify_applied_routes(self.api, self.settings)


class OverrideTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = Path(__file__).with_name("installer").joinpath(SCRIPT_NAME).read_text(encoding="utf-8-sig")
        self.db = self.root / "database.sqlite"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                PRAGMA user_version=23;
                CREATE TABLE profiles (id INTEGER PRIMARY KEY, type TEXT, extend_type TEXT, script_id INTEGER);
                CREATE TABLE scripts (id INTEGER PRIMARY KEY, label TEXT, last_update_time INTEGER);
                INSERT INTO profiles VALUES (1, 'url', 'script', 11), (2, 'file', 'standard', NULL);
                INSERT INTO scripts VALUES (11, 'Original', 100);
            """)
        (self.root / "scripts").mkdir()
        self.old_script = self.root / "scripts" / "11.js"
        self.old_script.write_text("const main = (config) => config;", encoding="utf-8")
        (self.root / "profiles").mkdir()
        (self.root / "profiles" / "1.yaml").write_text("proxies: []", encoding="utf-8")
        self.prefs = self.root / "shared_preferences.json"
        self.prefs.write_text(json.dumps({"flutter.config": json.dumps({
            "currentProfileId": 1,
            "patchClashConfig": {"external-controller": "", "secret": "", "mixed-port": 7999},
        }), "unrelated": 42}), encoding="utf-8")

    def profiles(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT * FROM profiles ORDER BY id").fetchall()

    @patch("flclash_setup.port_listening", return_value=False)
    def test_install_retry_restore(self, _):
        for version in (23, 26):
            with self.subTest(schema=version):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute(f"PRAGMA user_version={version}")
                    # From schema 26 the script association governs execution.
                    db.execute("UPDATE profiles SET extend_type=? WHERE id=1",
                               ("standard" if version == 26 else "script",))
                before = self.profiles()
                change_override(self.root, self.source)
                installed = self.profiles()
                self.assertEqual(installed[1], before[1])
                managed = self.root / "scripts" / f"{installed[0][3]}.js"
                rendered = managed.read_text(encoding="utf-8")
                self.assertIn(self.old_script.read_text(encoding="utf-8"), rendered)
                self.assertIn(self.source, rendered)
                prefs, _, controller = read_preferences(self.root)
                self.assertEqual(prefs["unrelated"], 42)
                self.assertEqual(controller["mixed-port"], 7999)
                self.assertEqual(controller["external-controller"], "127.0.0.1:9090")
                self.assertEqual(len(controller["secret"]), 32)

                change_override(self.root, self.source)
                self.assertEqual(self.profiles(), installed)
                self.assertEqual(read_preferences(self.root)[2], controller)
                change_override(self.root, "", restore=True)
                self.assertEqual(self.profiles(), before)
                self.assertEqual(self.old_script.read_text(encoding="utf-8"), "const main = (config) => config;")

    @patch("flclash_setup.port_listening", return_value=False)
    def test_reapply_updates_managed_script_and_accepts_legacy_label(self, _):
        change_override(self.root, self.source)
        installed = self.profiles()
        script_id = installed[0][3]
        managed = self.root / "scripts" / f"{script_id}.js"
        first = managed.read_text(encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE scripts SET label=? WHERE id=?", (LEGACY_LABELS[0], script_id))

        updated_source = self.source + "\n// 更新版本标记\n"
        change_override(self.root, updated_source)
        second = managed.read_text(encoding="utf-8")
        self.assertNotEqual(second, first)
        self.assertIn("// 更新版本标记", second)
        self.assertEqual(self.profiles(), installed)
        with closing(sqlite3.connect(self.db)) as db:
            label = db.execute("SELECT label FROM scripts WHERE id=?", (script_id,)).fetchone()[0]
        self.assertEqual(label, LABEL)

    @patch("flclash_setup.port_listening", return_value=True)
    def test_busy_port_preserves_profile(self, _):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        with self.assertRaisesRegex(SetupError, "17890"):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), prefs)

    def test_unknown_db_never_modified(self):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(SetupError, "数据格式"):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), prefs)

    def test_process_matching_requires_exact_executable_path(self):
        expected = self.root / "FlClash.exe"
        other = self.root / "Other" / "FlClash.exe"
        second_other = self.root / "Second" / "FlClash.exe"
        rows = {"flclash.exe": {10, 11, 12}, "flclashcore.exe": {20}}
        paths = {10: expected, 11: other, 12: second_other}
        self.assertEqual(matching_flclash_pids(
            expected, rows, lambda pid: paths[pid]
        ), (10,))
        with self.assertRaisesRegex(SetupError, "多个"):
            matching_flclash_pids(
                expected, {"flclash.exe": {10, 12}},
                lambda pid: expected,
            )

    @patch("flclash_setup.port_listening", return_value=False)
    def test_failed_preferences_write_rolls_back(self, _):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        from flclash_setup import write_atomic

        def fail_preferences(path, value):
            if path == self.prefs and value != prefs.decode("utf-8"):
                raise PermissionError("fixture")
            write_atomic(path, value)

        with patch("flclash_setup.write_atomic", side_effect=fail_preferences):
            with self.assertRaises(PermissionError):
                change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), prefs)
        self.assertEqual(list(self.old_script.parent.iterdir()), [self.old_script])

    @patch("flclash_setup.port_listening", return_value=True)
    @patch("flclash_setup.Controller")
    def test_live_checks_both_groups_and_ports(self, controller, port):
        controller.return_value.proxies.return_value = {
            **{group: {"type": "Selector", "all": ["Test"], "now": "Test"} for _, group, _ in ROUTES},
            "Test": {"type": "Socks5"},
        }
        config = {"external-controller": "127.0.0.1:9090", "secret": "fixture",
                  "listeners": [
                      dict(name=name, port=number, type="http", listen="127.0.0.1",
                           **({"rule": "codex-routing"} if name == "codex" else {"proxy": group}))
                      for name, group, number in ROUTES
                  ]}
        (self.root / "config.yaml").write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        self.assertEqual(verify_live(self.root)[:2], ("http://127.0.0.1:9090", "fixture"))
        port.side_effect = lambda number: number == 17890
        with self.assertRaisesRegex(SetupError, "17891.*启动"):
            verify_live(self.root)


class UpdateTest(unittest.TestCase):
    @patch("monitor.local_proxy_urls", return_value=("http://127.0.0.1:7890", "http://127.0.0.1:17890"))
    @patch("monitor.requests.Session")
    def test_proxy_refused_falls_back_to_direct(self, factory, _):
        sessions = []

        def session():
            context = Mock()
            sessions.append(context)
            wrapper = Mock()
            wrapper.__enter__ = Mock(return_value=context)
            wrapper.__exit__ = Mock(return_value=False)
            if len(sessions) < 4:
                context.get.side_effect = requests.exceptions.ProxyError("WinError 10061")
            return wrapper

        factory.side_effect = session
        self.assertIs(_github_get("https://api.github.com/"), sessions[-1].get.return_value)
        self.assertEqual([s.trust_env for s in sessions], [True, False, False, False])
        self.assertEqual([s.get.call_args.kwargs["proxies"] for s in sessions],
                         [None, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
                          {"http": "http://127.0.0.1:17890", "https": "http://127.0.0.1:17890"}, None])

    def test_reads_distinct_proxy_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("port: 8877\nmixed-port: 9988\nexternal-controller: 127.0.0.1:9090\n")
            urls = local_proxy_urls([("fixture", config)])
            self.assertEqual(urls[:2], ("http://127.0.0.1:9988", "http://127.0.0.1:8877"))
            self.assertNotIn("http://127.0.0.1:9090", urls)

    @patch("monitor._github_get")
    def test_api_connection_failure_falls_back_to_release_page(self, get):
        get.side_effect = [
            requests.ConnectionError(),
            SimpleNamespace(status_code=200, url="https://github.com/owner/repo/releases/tag/v1.4.0"),
            SimpleNamespace(status_code=200,
                            text='<a href="/owner/repo/releases/download/v1.4.0/FlClashMonitor-Setup-v1.4.0.exe">'),
        ]
        info = check_github_update("owner/repo", "1.3.0")
        self.assertTrue(info.is_installer)
        self.assertEqual(info.asset_name, "FlClashMonitor-Setup-v1.4.0.exe")

    def test_route_override_contains_three_way_rules(self):
        settings = Settings(
            route_bindings={
                "google": "Google Group",
                "codex": "Codex Group",
                "domestic": "DIRECT",
                "other": "DIRECT",
            },
            domestic_domains=("deepseek.com", "kimi.com"),
            codex_domains=("openai.com", "chatgpt.com"),
        )
        script = override_script_text(settings)
        self.assertIn('const googleTarget = /* MONITOR_GOOGLE_TARGET */"Google Group"', script)
        self.assertIn('const codexTarget = /* MONITOR_CODEX_TARGET */"Codex Group"', script)
        self.assertIn('const otherTarget = /* MONITOR_OTHER_TARGET */"DIRECT"', script)
        self.assertIn("DOMAIN-SUFFIX,${domain},DIRECT", script)
        self.assertIn("PROCESS-NAME,cc-switch.exe", script)
        self.assertIn("GEOSITE,google", script)
        self.assertIn("previousManagedRules.includes", script)
        self.assertIn('subRules[domesticStateKey] = [...managedRules, "MATCH,DIRECT"]', script)
        self.assertNotIn('!/^DOMAIN-KEYWORD,google,/', script)

    def test_legacy_override_migration_uses_only_marked_rules(self):
        old = override_script_text(Settings(
            route_bindings={"google": "Old Google", "codex": "Old Codex",
                            "domestic": "DIRECT", "other": "Other"},
            domestic_domains=("removed.cn",),
        ))
        updated, verified = inject_legacy_managed_rules(
            override_script_text(Settings(domestic_domains=("deepseek.com",))), old
        )
        self.assertTrue(verified)
        self.assertIn('DOMAIN-SUFFIX,removed.cn,DIRECT', updated)
        self.assertIn('DOMAIN-KEYWORD,google,Old Google', updated)
        _, verified = inject_legacy_managed_rules(
            override_script_text(Settings()), "function main(config) { return config; }"
        )
        self.assertFalse(verified)

    def test_probe_selection_does_not_change_direct_routes(self):
        app = App.__new__(App)
        app.s = Settings(domestic_domains=("deepseek.com", "kimi.com"), domestic_probe_domains=())
        app.domestic_probe_vars = {key: Mock() for key, _label, _domains in DOMESTIC_PROVIDERS}
        for var in app.domestic_probe_vars.values():
            var.get.return_value = False
        app.domestic_probe_vars["deepseek"].get.return_value = True
        app.custom_probe_var = Mock(get=Mock(return_value=False))
        app.custom_probe_domains = ()
        app.domestic_next_due = 1
        app.domestic_health = {"old": {}}
        app._refresh_domestic_probe_vars = Mock()
        app.update_route_cards = Mock()
        app.display = Mock()
        app.save = Mock(side_effect=lambda **updates: setattr(app, "s", replace(app.s, **updates)) or True)
        self.assertTrue(app.save_domestic_probe_selection())
        self.assertEqual(app.s.domestic_domains, ("deepseek.com", "kimi.com"))
        self.assertEqual(app.s.domestic_probe_domains, ("deepseek.com",))
        script = override_script_text(app.s)
        self.assertIn('"deepseek.com"', script)
        self.assertIn('"kimi.com"', script)
        app._save_probe_domains = Mock(return_value=True)
        app.select_domestic_probe_preset("all")
        self.assertEqual(set(app._save_probe_domains.call_args.args[0]), {"deepseek.com", "kimi.com"})
        app.select_domestic_probe_preset("recommended")
        self.assertEqual(set(app._save_probe_domains.call_args.args[0]),
                         set(DOMESTIC_HEALTH_DOMAINS) & {"deepseek.com", "kimi.com"})
        app.select_domestic_probe_preset("none")
        self.assertEqual(app._save_probe_domains.call_args.args[0], ())

    def test_probe_selection_save_failure_restores_committed_state(self):
        app = App.__new__(App)
        app.s = Settings(domestic_domains=("deepseek.com",), domestic_probe_domains=("deepseek.com",))
        app.save = Mock(return_value=False)
        app._refresh_domestic_probe_vars = Mock()
        app.display = Mock()
        self.assertFalse(app._save_probe_domains(set()))
        self.assertEqual(app.s.domestic_domains, ("deepseek.com",))
        self.assertEqual(app.s.domestic_probe_domains, ("deepseek.com",))
        self.assertIn("已恢复上次勾选", app.display.call_args.args[0])

    def test_claude_override_has_independent_group_listener_and_rules(self):
        script = override_script_text(Settings())
        self.assertIn('const claudeTarget = /* MONITOR_CLAUDE_TARGET */"Claude 出站"', script)
        self.assertIn('port: 17892, proxy: claudeTarget, "allow-lan": false', script)
        codex_subrules = script.split("const codexSubRules", 1)[1].split("];", 1)[0]
        self.assertNotIn("namedClaudeRules", codex_subrules)
        managed = script.split("const managedRules", 1)[1]
        self.assertIn("...namedClaudeRules", managed)
        for domain in ("anthropic.com", "claude.ai", "claude.com", "claudeusercontent.com"):
            self.assertIn(f'"{domain}"', script)

    def test_muse_override_is_independent_and_local_only(self):
        script = override_script_text(Settings())
        self.assertIn('const museTarget = /* MONITOR_MUSE_TARGET */"Muse 出站"', script)
        self.assertIn('port: 17893, proxy: museTarget, "allow-lan": false', script)
        self.assertIn('"api.meta.ai"', script)
        self.assertIn('"dev.meta.ai"', script)
        self.assertIn('"muse.ai"', script)
        self.assertNotIn("useapi.net", script)
        codex_subrules = script.split("const codexSubRules", 1)[1].split("];", 1)[0]
        self.assertNotIn("namedMuseRules", codex_subrules)

    def test_reliability_defaults_are_conservative(self):
        claude = group_policy(Settings(), "Claude 出站")
        muse = group_policy(Settings(), "Muse 出站")
        self.assertEqual((claude["interval"], claude["mode"]), (300, "稳住 IP"))
        self.assertFalse(claude["auto_switch_enabled"])
        self.assertEqual((muse["interval"], muse["mode"]), (300, "稳住 IP"))
        self.assertFalse(muse["monitor_enabled"])
        self.assertFalse(muse["auto_switch_enabled"])

    def test_retry_after_parser_supports_ms_seconds_and_invalid(self):
        self.assertEqual(retry_after_seconds({"retry-after-ms": "2500"}), 2)
        self.assertEqual(retry_after_seconds({"retry-after": "3"}), 3)
        self.assertEqual(retry_after_seconds({"retry-after": "invalid"}), 0)

class ReliabilityDiagnosticsTest(DiagnosticsTest):
    def test_rate_limit_and_spend_cap_have_distinct_cooldowns(self):
        self.api.service_probe.side_effect = lambda *args, **kwargs: ServiceProbe(
            429, 10, {"retry-after-ms": "2500"}, {"error": {"details": {}}}
        )
        report = self.report()
        limited = next(item for item in report.findings if item.code == "service.rate_limit")
        self.assertEqual(limited.retry_after, 2)
        self.api.service_probe.side_effect = lambda *args, **kwargs: ServiceProbe(
            429, 10, {}, {"error": {"details": {"error_code": "enforced_spend_limit_reached"}}}
        )
        report = self.report()
        limited = next(item for item in report.findings if item.code == "service.spend_limit")
        self.assertEqual(limited.retry_after, 3600)
        self.api.service_probe.side_effect = lambda *args, **kwargs: ServiceProbe(403, 10, {}, {})
        report = self.report()
        permission = next(item for item in report.findings if item.code == "service.permission")
        self.assertEqual(permission.retry_after, 0)

    def test_cooldown_skips_service_probe(self):
        self.settings = replace(
            self.settings,
            route_cooldowns={"claude": datetime.now().timestamp() + 60},
        )
        self.api.service_probe.reset_mock()
        report = self.report()
        self.assertTrue(any(item.code == "service.cooldown" for item in report.findings))
        self.assertFalse(any("claude.ai" in str(call) for call in self.api.service_probe.call_args_list))

    def test_quality_requires_samples_and_handles_failures_and_jitter(self):
        for count in (0, 1, 2):
            self.assertIsNone(quality_score([100] * count, 1500)["score"])
        good = quality_score([100, 100, 100, 100, 100], 1500)
        jitter = quality_score([50, 500, 100, 1000, None], 1500)
        failed = quality_score([None, None, None], 1500)
        self.assertGreaterEqual(good["score"], 85)
        self.assertLess(jitter["score"], good["score"])
        self.assertEqual(failed["score"], 0)
        self.assertEqual(failed["grade"], "D")
        self.assertGreater(quality_score([100, 100, 100], 1500)["score"],
                           quality_score([100, 100, 100], 100)["score"])

    def test_quality_history_prunes_removed_subscription_nodes(self):
        app = App.__new__(App)
        app.s = Settings(group="选择", route_bindings={"other": "选择"})
        app.quality_store = QualityStore(Path(tempfile.mkdtemp()) / "quality.json").load()
        app.quality_history = app.quality_store.data
        app.quality_signature = "test-signature"
        app.data = {
            "选择": {"type": "Selector", "all": ["日本", "旧节点"], "now": "日本"},
            "日本": {"type": "Vless"}, "旧节点": {"type": "Vless"},
        }
        app.schedule_quality_save = Mock()
        app.record_quality_values("选择", {"日本": 100, "旧节点": 200}, source="full")
        app.record_quality_values("选择", {"日本": 110, "旧节点": None}, source="full")
        app.record_quality_values("选择", {"日本": 120, "旧节点": 300}, source="full")
        self.assertIsNotNone(app.quality_for("选择", "日本")["score"])
        app.data = {
            "选择": {"type": "Selector", "all": ["日本"], "now": "日本"},
            "日本": {"type": "Vless"},
        }
        app.prune_quality_history(app.data)
        self.assertTrue(any("日本" in key for key in app.quality_history))
        self.assertFalse(any("旧节点" in key for key in app.quality_history))
        self.assertGreater(app.quality_summary()["score"], 0)

    def test_full_quality_evaluation_is_read_only_and_ignores_regions(self):
        app = App.__new__(App)
        app.busy = False
        app.override_cancel = None
        app.runtime_busy = False
        app.s = Settings(group="选择", route_bindings={"other": "选择"})
        app.generation = 1
        app.cancel = threading.Event()
        app.display = Mock()
        app.events = Mock()
        app.managed_group_names = Mock(return_value=("选择",))
        app.quality_pending = False
        app.quality_skip_count = 0
        data = {
            "选择": {"type": "Selector", "all": ["日本"], "now": "日本"},
            "日本": {"type": "Vless"},
        }
        app.data = data
        app.quality_signature = subscription_signature(data, app.s.route_bindings)
        app.quality_store = QualityStore(Path(tempfile.mkdtemp()) / "quality-full.json").load()
        app.quality_history = app.quality_store.data
        results = {("other", "日本"): ProbeResult("success", 100, "group", "https://example.com/")}

        class ImmediateThread:
            def __init__(self, target, daemon):
                self.target = target
            def start(self):
                self.target()

        with patch("main.probe_shard", return_value=results) as checks, \
                patch("main.threading.Thread", ImmediateThread):
            app.launch_quality_evaluation()
        options = checks.call_args
        self.assertEqual(options.args[1], [("other", "选择")])
        self.assertEqual(options.args[2], data)
        self.assertEqual(app.events.put.call_args_list[-2].args[0][0], "quality_result")
        self.assertEqual(app.events.put.call_args_list[-1].args[0][0], "done")

    def test_repair_plan_uses_structured_codes_only(self):
        cases = {
            "runtime.mode_global": "rule_mode",
            "runtime.mode_direct": "rule_mode",
            "route.mismatch": "override",
            "route.incomplete": "override",
            "route.stale": "override",
            "route.other_mismatch": "override",
            "runtime.capture_disabled": None,
            "runtime.unknown": None,
            "route.unconfigured": None,
            "route.read_error": None,
            "": None,
        }
        for code, expected in cases.items():
            with self.subTest(code=code):
                report = DiagnosticReport(datetime.now(), (
                    Finding("运行模式", "warning", "全局模式，含描述性文字", "settings", code),
                ))
                plan = diagnostic_repair_plan(report)
                self.assertEqual(plan.kind if plan else None, expected)

    def test_rule_mode_repair_runs_once_and_rechecks_without_override(self):
        app = App.__new__(App)
        app.diagnostic_report = DiagnosticReport(datetime.now(), (
            Finding("运行模式", "warning", "全局模式", "settings", "runtime.mode_global"),
        ))
        app.diagnostic_busy = False
        app.diagnostic_repairing = False
        app.override_cancel = None
        app.root = Mock()
        app.s = Settings()
        app.generation, app.runtime_revision = 3, 4
        app.quick_button = Mock()
        app._set_diagnostic_selection_enabled = Mock()
        app.show_diagnostics = Mock()
        app.configure_override = Mock()
        app.events = Mock()
        checked = DiagnosticReport(datetime.now(), ())

        class ImmediateThread:
            def __init__(self, target, daemon):
                self.target = target
            def start(self):
                self.target()

        with patch("main.messagebox.askyesno", return_value=True) as confirm, \
                patch("main.Controller") as controller, \
                patch("main.run_diagnostics", return_value=checked) as recheck, \
                patch("main.threading.Thread", ImmediateThread):
            app.repair_diagnostics()
            app.repair_diagnostics()
        confirm.assert_called_once()
        controller.return_value.set_mode.assert_called_once_with("rule")
        recheck.assert_called_once_with(app.s)
        app.configure_override.assert_not_called()
        self.assertEqual(app.events.put.call_args.args[0][0], "diagnostics_done")

    def test_override_repair_has_one_confirmation_and_no_duplicate_write(self):
        app = App.__new__(App)
        app.diagnostic_report = DiagnosticReport(datetime.now(), (
            Finding("国产模型直连规则", "warning", "待核验", "settings", "route.stale"),
        ))
        app.diagnostic_busy = False
        app.diagnostic_repairing = False
        app.diagnostic_waiting = False
        app.override_cancel = None
        app.root = Mock()
        app._set_diagnostic_selection_enabled = Mock()
        app.configure_override = Mock(side_effect=lambda confirmed: setattr(app, "override_cancel", object()))
        with patch("main.messagebox.askyesno", return_value=True) as confirm:
            app.repair_diagnostics()
            app.repair_diagnostics()
        confirm.assert_called_once()
        app.configure_override.assert_called_once_with(confirmed=True)
        self.assertTrue(app.diagnostic_repairing)
        self.assertTrue(app.diagnostic_waiting)

    def test_other_route_can_select_auto_groups_and_direct(self):
        proxies = {
            "选择组": {"type": "Selector"},
            "自动组": {"type": "URLTest"},
            "故障组": {"type": "Fallback"},
            "负载组": {"type": "LoadBalance"},
            "节点": {"type": "Socks5"},
            "GLOBAL": {"type": "Selector"},
        }
        self.assertEqual(
            route_group_options(proxies, "other"),
            ("选择组", "自动组", "故障组", "负载组", "DIRECT"),
        )
        self.assertEqual(route_group_options(proxies, "codex"), ("选择组",))

    def test_route_override_switches_global_mode_to_rule(self):
        controller = Mock()
        controller.configs.return_value = {"mode": "global"}
        controller.set_mode.return_value = {"mode": "rule"}
        self.assertEqual(ensure_rule_mode(controller), {"mode": "rule"})
        controller.set_mode.assert_called_once_with("rule")

        controller.reset_mock()
        controller.configs.return_value = {"mode": "rule"}
        self.assertEqual(ensure_rule_mode(controller), {"mode": "rule"})
        controller.set_mode.assert_not_called()


class OtherRouteTest(unittest.TestCase):
    def setUp(self):
        self.app = App.__new__(App)
        self.app.s = Settings(route_bindings={"other": "其他组"})
        self.app.runtime = {}
        self.app.runtime_loading = False
        self.app.live_other_target = ""
        self.app.data = {
            "其他组": {"type": "Selector", "all": ["日本-01"], "now": "日本-01"},
            "日本-01": {"type": "Vless"},
            "DIRECT": {"type": "Direct"},
        }
        self.app.route_monitor_vars = {"other": Mock()}
        self.app.route_auto_vars = {"other": Mock()}
        self.app.route_next_due = {}
        self.app.refresh_route_settings = Mock()
        self.app.render = Mock()
        self.app.display = Mock()
        self.app.save = Mock(side_effect=self.save)

    def save(self, **updates):
        self.app.s = replace(self.app.s, **updates)
        return True

    def test_selector_keeps_independent_switch_states_and_schedule(self):
        app = self.app
        self.assertEqual(app.managed_group_names(app.data), ())
        app.route_auto_vars["other"].get.return_value = True
        app.update_route_policy("other", "auto_switch_enabled")
        policy = group_policy(app.s, "其他组")
        self.assertTrue(policy["auto_switch_enabled"])
        self.assertTrue(policy["monitor_enabled"])
        self.assertEqual(policy["regions"], ["日本"])
        self.assertEqual(app.due_groups(), ("其他组",))

        app.route_auto_vars["other"].get.return_value = False
        app.update_route_policy("other", "auto_switch_enabled")
        self.assertTrue(group_policy(app.s, "其他组")["monitor_enabled"])
        self.assertFalse(group_policy(app.s, "其他组")["auto_switch_enabled"])
        app.route_monitor_vars["other"].get.return_value = False
        app.update_route_policy("other", "monitor_enabled")
        self.assertEqual(app.due_groups(), ())

    def test_domestic_card_opens_quick_probe_selector(self):
        app = self.app
        app.open_probe_selector = Mock()
        app.focus_route("domestic")
        app.open_probe_selector.assert_called_once_with()

    def test_automatic_and_direct_groups_allow_monitor_only(self):
        app = self.app
        for name, kind in (("其他组", "URLTest"), ("其他组", "Fallback"),
                           ("其他组", "LoadBalance"), ("DIRECT", "Direct")):
            with self.subTest(kind=kind):
                app.s = replace(app.s, route_bindings={"other": name}, group_policies={})
                app.data[name]["type"] = kind
                self.assertEqual(route_policy_support(app.data, "other", name), (True, False))
                app.update_route_policy("other", "auto_switch_enabled")
                self.assertEqual(app.s.group_policies, {})
                app.route_monitor_vars["other"].get.return_value = True
                app.update_route_policy("other", "monitor_enabled")
                self.assertEqual(app.due_groups(), (name,))
                self.assertFalse(group_policy(app.s, name)["auto_switch_enabled"])
                app.route_monitor_vars["other"].get.return_value = False
                app.update_route_policy("other", "monitor_enabled")
                self.assertEqual(app.due_groups(), ())

    def test_auto_group_card_uses_current_snapshot_and_measured_delay(self):
        app = self.app
        app.data["其他组"].update(type="URLTest", now="日本-01")
        app.s = replace(app.s, group_policies={"其他组": {"monitor_enabled": True}})
        app.route_cards = {slot: Mock() for slot in ("google", "codex", "claude", "muse", "domestic", "other")}
        app.domestic_health = {}
        app.route_results = {"其他组": GroupCheckResult("其他组", "旧节点", {"其他组": 42}, None, "")}
        app.update_route_cards()
        state = app.route_cards["other"].set_state.call_args.kwargs
        self.assertEqual((state["node"], state["delay"]), ("日本-01", "42 ms"))

    def test_pending_binding_does_not_schedule_a_different_fallback_group(self):
        app = self.app
        app.runtime = {"mode": "rule"}
        app.live_other_target = "其他组"
        app.s = Settings(route_bindings={"other": "DIRECT"}, group_policies={
            "DIRECT": {"monitor_enabled": True},
        })
        self.assertEqual(app.due_groups(), ())
        app.route_cards = {slot: Mock() for slot in ("google", "codex", "claude", "muse", "domestic", "other")}
        app.domestic_health = {}
        app.route_results = {"DIRECT": GroupCheckResult("DIRECT", "DIRECT", {"DIRECT": 12}, None, "")}
        app.update_route_cards()
        state = app.route_cards["other"].set_state.call_args.kwargs
        self.assertEqual(state["status"], "待应用")
        self.assertEqual(state["node"], "当前：其他组 → 日本-01\n待改为：DIRECT")
        self.assertEqual(state["delay"], "—")
        self.assertEqual(state["badges"], ("当前出口", "待重新应用"))
        self.assertFalse(state["selected"])

    def test_other_direct_card_recovers_when_live_target_matches(self):
        app = self.app
        app.runtime = {"mode": "rule"}
        app.live_other_target = "DIRECT"
        app.s = Settings(route_bindings={"other": "DIRECT"}, group_policies={
            "DIRECT": {"monitor_enabled": True},
        })
        app.route_cards = {slot: Mock() for slot in ("google", "codex", "claude", "muse", "domestic", "other")}
        app.domestic_health = {}
        app.route_results = {"DIRECT": GroupCheckResult("DIRECT", "DIRECT", {"DIRECT": 12}, None, "")}
        app.update_route_cards()
        state = app.route_cards["other"].set_state.call_args.kwargs
        self.assertEqual((state["status"], state["node"], state["delay"]),
                         ("直连监控", "DIRECT", "12 ms"))
        self.assertEqual(state["badges"], ("不自动代理",))

    def test_settings_refresh_enables_selector_switches_without_forcing_off(self):
        app = self.app
        app.s = replace(app.s, route_bindings={
            "google": "Google Group", "codex": "Codex Group", "other": "其他组",
        }, group_policies={
            "其他组": {"monitor_enabled": True, "auto_switch_enabled": True, "regions": ["日本"]},
        })
        app.data.update({
            "Google Group": {"type": "Selector", "all": ["日本-01"], "now": "日本-01"},
            "Codex Group": {"type": "Selector", "all": ["日本-01"], "now": "日本-01"},
        })

        class Combo(dict):
            value = ""

            def get(self):
                return self.value

            def set(self, value):
                self.value = value

        app.route_group_combos = {slot: Combo(values=()) for slot in ("google", "codex", "claude", "muse", "other")}
        app.route_monitor_vars = {slot: Mock() for slot in app.route_group_combos}
        app.route_auto_vars = {slot: Mock() for slot in app.route_group_combos}
        for var in app.route_monitor_vars.values():
            var.get.return_value = False
        for var in app.route_auto_vars.values():
            var.get.return_value = False
        app.route_monitor_vars["other"].get.return_value = True
        app.route_auto_vars["other"].get.return_value = True
        app.route_monitor_switches = {slot: Mock() for slot in app.route_group_combos}
        app.route_auto_switches = {slot: Mock() for slot in app.route_group_combos}
        app.route_lock_buttons = {slot: Mock() for slot in app.route_group_combos}
        app.other_route_hint = Mock()
        app.other_route_hint.get.return_value = ""
        App.refresh_route_settings(app)
        app.route_monitor_switches["other"].set_enabled.assert_called_with(True)
        app.route_auto_switches["other"].set_enabled.assert_called_with(True)
        app.route_monitor_vars["other"].set.assert_not_called()
        app.route_auto_vars["other"].set.assert_not_called()

    def test_toggle_switch_click_respects_enabled_state(self):
        switch = ToggleSwitch.__new__(ToggleSwitch)
        switch._var = Mock()
        switch._var.get.return_value = False
        switch._command = Mock()
        switch._enabled = False
        ToggleSwitch._toggle(switch)
        switch._var.set.assert_not_called()
        switch._command.assert_not_called()
        switch._enabled = True
        switch._stop_animation = Mock()
        switch._animation_enabled = False
        ToggleSwitch._toggle(switch)
        switch._var.set.assert_called_once_with(True)
        switch._command.assert_called_once_with()


class QualityEngineTest(unittest.TestCase):
    def sample_data(self):
        return {
            "A": {"type": "Selector", "all": ["n1", "n2"], "now": "n1"},
            "B": {"type": "Selector", "all": ["n1"], "now": "n1"},
            "n1": {"type": "Vless"}, "n2": {"type": "Vless"},
        }

    def test_group_probe_deduplicates_union(self):
        data = self.sample_data()
        api = Mock()
        api.s = SimpleNamespace(url="https://example.com/", threshold=1500)
        api.group_delay.return_value = {"n1": 100, "n2": 200}
        results = probe_shard(Settings(), [("other", "A"), ("codex", "B")], data,
                              lambda: True, lambda _settings: api)
        self.assertEqual(len(results), 3)
        api.group_delay.assert_called_once()
        api.delay_result.assert_not_called()
        self.assertEqual(results[("other", "n1")].source, "group")
        self.assertEqual(results[("codex", "n1")].delay, 100)

    def test_missing_nodes_are_filled_and_transport_is_not_a_sample(self):
        data = self.sample_data()
        api = Mock()
        api.s = SimpleNamespace(url="https://example.com/", threshold=1500)
        api.group_delay.return_value = {"n1": 100}
        api.delay_result.side_effect = [
            ProbeResult("success", 220, "node", "https://example.com/"),
        ]
        results = probe_shard(Settings(), [("other", "A"), ("codex", "B")], data,
                              lambda: True, lambda _settings: api)
        self.assertEqual(results[("other", "n2")].source, "node")
        api.delay_result.assert_called_once()
        with tempfile.TemporaryDirectory() as folder:
            store = QualityStore(Path(folder) / "quality.json").load()
            store.record("other", "", "n2", "https://example.com/",
                         ProbeResult("skipped", None, "node", "https://example.com/"),
                         "sig", {}, source="full")
            self.assertEqual(store.data, {})

    def test_group_failure_falls_back_to_node_results(self):
        data = self.sample_data()
        api = Mock()
        api.s = SimpleNamespace(url="https://example.com/", threshold=1500)
        api.group_delay.side_effect = requests.Timeout()
        api.delay_result.side_effect = lambda node, url: (
            ProbeResult("timeout" if node == "n1" else "success",
                        None if node == "n1" else 200, "node", url)
        )
        results = probe_shard(Settings(), [("other", "A")], data, lambda: True, lambda _settings: api)
        self.assertEqual(results[("other", "n1")].status, "timeout")
        self.assertEqual(results[("other", "n2")].status, "success")

    def test_quality_store_separates_light_and_persists_without_secret(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "quality.json"
            store = QualityStore(path).load()
            fingerprint = {"server": "example", "port": 443, "type": "Vless", "provider": "p"}
            for delay in (100, 120, 140):
                store.record("other", "p", "n1", "https://example.com/",
                             ProbeResult("success", delay, "group", "https://example.com/"),
                             "sig", fingerprint, source="full")
            for _ in range(5):
                store.record("other", "p", "n1", "https://example.com/",
                             ProbeResult("success", 1, "light", "https://example.com/"),
                             "sig", fingerprint, source="light")
            store.save()
            self.assertNotIn("secret", path.read_text(encoding="utf-8"))
            loaded = QualityStore(path).load()
            result = loaded.score("other", "p", "n1", "https://example.com/", 1500,
                                  "sig", fingerprint)
            self.assertEqual(result["count"], 3)
            self.assertNotEqual(result["median"], 1)

    def test_robust_score_confidence_gates_and_stale(self):
        samples = [{"status": "success", "delay": 100, "time": 100} for _ in range(3)]
        self.assertEqual(robust_quality_score(samples, 1500)["label"], "暂定")
        self.assertEqual(robust_quality_score(samples + samples[:2], 1500)["grade"], "A")
        failures = [{"status": "success" if index < 3 else "failed",
                     "delay": 100 if index else None, "time": 100} for index in range(5)]
        self.assertFalse(robust_quality_score(failures, 1500)["recommend"])
        self.assertEqual(robust_quality_score(
            [{"status": "failed", "delay": None, "time": 100} for _ in range(3)], 1500
        )["label"], "不可用")
        self.assertTrue(robust_quality_score(samples, 1500, now=10000)["stale"])
        self.assertEqual(probe_url_hash("https://example.com/?token=a"),
                         probe_url_hash("https://example.com/?token=b"))


class WindowLayoutTest(unittest.TestCase):
    def test_filter_chip_rapid_changes_keep_one_animation_job(self):
        root = tk.Tk()
        root.withdraw()
        chip = FilterChip(root, "DeepSeek")
        chip.winfo_viewable = Mock(return_value=True)
        chip.after = Mock(return_value="animation-job")
        chip.after_cancel = Mock()
        chip.set_animation_enabled(True)
        for _ in range(10):
            chip.set_selected(not chip._selected)
        self.assertEqual(chip.after_cancel.call_count, 9)
        self.assertEqual(chip.after.call_count, 10)
        chip.set_animation_enabled(False)
        chip.after.reset_mock()
        chip.set_selected(not chip._selected)
        chip.after.assert_not_called()
        self.assertIn("✓" if chip._selected else "DeepSeek", chip.label.cget("text"))
        root.destroy()

    def test_click_uses_displayed_grid_items_during_a_deferred_redraw(self):
        switch = Mock()
        grid = SimpleNamespace(_drawn_items=(("已绘制",),), _items=[("待重绘",)],
                               _index_at=lambda _: 0, _on_switch=switch)
        NodeCardGrid._on_double(grid, Mock())
        switch.assert_called_once_with("已绘制")

    def test_root_layout_uses_native_pack_without_windows_message_hook(self):
        main_source = (Path(__file__).resolve().parent / "main.py").read_text(encoding="utf-8")
        ui_source = (Path(__file__).resolve().parent / "ui_kit.py").read_text(encoding="utf-8")
        self.assertIn('self.outer.pack(fill="both", expand=True)', main_source)
        for removed in ("WindowResize", "_layout_window", "MonitorWindowLayout", "SetWindowSubclass"):
            self.assertNotIn(removed, main_source)
            self.assertNotIn(removed, ui_source)

    def test_node_grid_coalesces_resize_storm_to_one_trailing_redraw(self):
        grid = NodeCardGrid.__new__(NodeCardGrid)
        grid._canvas_size = None
        grid._resize_job = None
        grid._redraw_job = None
        grid._cols = 3
        grid._schedule_redraw = Mock()
        grid.canvas = Mock()
        grid.canvas.winfo_width.return_value = 999
        pending = {}

        def after(_delay, callback):
            pending["callback"] = callback
            return "resize-job"

        grid.after = Mock(side_effect=after)
        grid.after_cancel = Mock(side_effect=lambda _job: pending.pop("callback", None))
        for width in range(700, 800):
            NodeCardGrid._schedule_resize(grid, SimpleNamespace(width=width, height=500))
        self.assertEqual(len(pending), 1)
        self.assertEqual(grid.after.call_count, 100)
        self.assertEqual(grid.after_cancel.call_count, 99)
        pending.pop("callback")()
        self.assertIsNone(grid._resize_job)
        self.assertEqual(grid._cols, 3)
        grid._schedule_redraw.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()


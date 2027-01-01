"""使用回环模拟控制器运行回归测试。"""
import json
import hashlib
import gc
import math
import random
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import unittest
from contextlib import closing
from dataclasses import asdict, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit
from datetime import datetime

import flclash_setup
import requests
import tkinter as tk
import yaml

from diagnostics import (DiagnosticReport, Finding, diagnostic_repair_plan,
                         diagnostic_export_payload, retry_after_seconds, run_diagnostics,
                         recent_antigravity_issue)
from flclash_setup import (LABEL, LEGACY_LABELS, LISTENER_SLOT, ROUTES, SCRIPT_NAME, SetupError,
                           capture_selections, change_override, check_current_profile, inject_legacy_managed_rules,
                           matching_flclash_pids, read_preferences, selection_feedback, verify_live)
from monitor import _github_get, check_github_update, local_proxy_urls, read_strict_route

from monitor import (Controller, Settings, check, discover_controller, is_newer_version,
                     DOMESTIC_HEALTH_DOMAINS, DOMESTIC_PROVIDERS,
                     load_settings, normalize_controller_url, parse_version, parse_yaml_controller, region,
                     GroupCheckResult, ProbeCoordinator, SwitchInfo, check_groups, group_policy,
                     merge_group_currents, normalize_group_policy, reconcile_group_snapshot,
                     settings_for_group, confirm_manual_selection, reconcile_group_measurements,
                     quality_score, quality_grade, ServiceProbe, normalize_cooldowns,
                     route_cooldown_remaining, validated)
from main import (App, ensure_rule_mode, migrate_legacy_file, override_script_text, parse_domain_text,
                  route_group_options, route_policy_support, verify_applied_routes, write_config_json)
from ui_kit import FilterChip, NodeCardGrid, ToggleSwitch
from quality import (ProbeResult, QualityStore, grade_for_score, probe_shard, probe_url_hash,
                     quality_score as robust_quality_score, subscription_signature)
from update_guard import (download_dest, safe_asset_name, sha256_file, upgrade_script_text,
                          validate_download_url, verify_file_digest)
from leakguard import (audit_capture, audit_match, audit_reliability, fingerprint_config,
                       resolve_terminal, static_advisories)
from egress_probe import compare_egress, probe_egress


class WindowsProxyBarTest(unittest.TestCase):
    def test_state_is_never_owned_by_address_alone(self):
        from system_proxy import describe
        self.assertEqual(describe({},7890)[1], 'unknown')
        self.assertEqual(describe({'enabled':False},7890)[1], 'enable')
        for state in ({'enabled':False,'pac':True},{'enabled':True,'server':'127.0.0.1:7891'},
                      {'enabled':True,'server':'other:7890'},{'enabled':True,'pac':True}):
            self.assertEqual(describe(state,7890)[1],'external')
        ours={'enabled':True,'server':'127.0.0.1:7890'}
        self.assertEqual(describe(ours,7890)[1],'disable')
        self.assertEqual(describe(ours,7890,True)[1],'release')

    def test_lease_rollback_if_core_lost_or_windows_changed(self):
        import system_proxy as sp
        from standalone.test_independent import Registry
        from standalone.proxy import Lease
        original = {'enabled':False,'server':'old.invalid:1'}
        reg=Registry()
        with tempfile.TemporaryDirectory() as root:
            lease=Lease(root,reg)
            with patch.object(sp,'verified_owner',side_effect=[44,ValueError()]), \
                 patch.object(sp,'read_windows_proxy_state',return_value=original):
                def guard(tag):
                    self.assertEqual(tag, hashlib.sha256(lease.path.read_bytes()).hexdigest())
                    self.assertEqual(reg.read(), reg.original)
                protection = Mock(side_effect=guard)
                with self.assertRaisesRegex(sp.Problem,'已还原'):
                    sp.change(Settings(),lease,'enable',7890,original,protection)
                protection.assert_called_once()
            self.assertFalse(lease.path.exists())
            self.assertEqual(reg.read(),reg.original)
            with patch.object(sp, 'verified_owner', return_value=44), \
                 patch.object(sp, 'read_windows_proxy_state', return_value=original), \
                 patch.object(lease, 'acquire', wraps=lease.acquire) as acquire:
                with self.assertRaisesRegex(sp.Problem, '还原保护'):
                    sp.change(Settings(), lease, 'enable', 7890, original, None)
                acquire.assert_not_called()
            self.assertFalse(lease.path.exists())
            self.assertEqual(reg.read(), reg.original)
            with patch.object(sp,'verified_owner',return_value=44), \
                 patch.object(sp,'read_windows_proxy_state',return_value=dict(original,pac=True)):
                with self.assertRaisesRegex(sp.Problem,'状态已变化'):
                    sp.change(Settings(),lease,'enable',7890,original,None)
            self.assertFalse(lease.path.exists())


class ProviderMembersTest(unittest.TestCase):
    def setUp(self):
        self.api = Controller(Settings(group="G"))
        self.names = ["Inline", "Tokyo #1", "Conflict", "Ignored", "Direct", "Group", "Bad"]
        self.providers = {"local file": {"vehicleType": "File", "proxies": [
            {"name": "Tokyo #1", "type": "WireGuard"},
            {"name": "Inline", "type": "Vless"},
            {"name": "Conflict", "type": "Vless"},
            {"name": "Hidden", "type": "WireGuard"},
            {"name": "Direct", "type": "DIRECT"},
            {"name": "Group", "type": "Selector", "all": ["Inline"]},
            {"name": "Bad", "type": "WireGuard", "provider-name": "other"},
            {"name": ["malformed"], "type": "WireGuard"},
        ]}, "other": {"proxies": [{"name": "Conflict", "type": "WireGuard"}]},
            "default": {"vehicleType": "Compatible", "proxies": [{"name": "Ignored", "type": "Http"}]}}
        self.api.request = Mock(side_effect=self.response)

    def response(self, method, path, **kwargs):
        self.assertEqual(method, "GET")
        if path == "/proxies":
            result = {"proxies": {"G": {"type": "Selector", "all": self.names, "now": "Inline"},
                                  "Inline": {"type": "Http"}}}
        elif path == "/providers/proxies":
            if isinstance(self.providers, Exception):
                raise self.providers
            result = {"providers": self.providers}
        else:
            result = {"delay": 43}
        return Mock(status_code=200, headers={}, json=lambda: result)

    def test_provider_membership_and_probe_routes_are_snapshot_scoped(self):
        from monitor import members
        rows = self.api.proxies()
        self.assertEqual(members(rows, "G"), ["Inline", "Tokyo #1"])
        self.assertEqual(set(rows), {"G", "Inline", "Tokyo #1"})
        self.assertEqual(rows["Inline"]["type"], "Http")
        self.assertEqual(rows["Tokyo #1"]["provider-name"], "local file")
        self.assertEqual(region("Tokyo #1"), "日本")
        expected = "/providers/proxies/local%20file/Tokyo%20%231/healthcheck"
        self.assertEqual(self.api.delay("Tokyo #1"), 43)
        self.assertEqual(self.api.request.call_args.args[1], expected)
        self.assertEqual(self.api.service_probe("Tokyo #1", "http://check.invalid").delay, 43)
        self.assertEqual(self.api.request.call_args.args[1], expected)
        self.assertEqual(self.api.delay("Inline"), 43)
        self.assertEqual(self.api.request.call_args.args[1], "/proxies/Inline/delay")
        for bad in (requests.Timeout(), ValueError(), None, [], {}):
            self.providers = bad
            self.assertEqual(members(self.api.proxies(), "G"), ["Inline"])
            self.assertEqual(self.api._delay_path("Tokyo #1"), "/proxies/Tokyo%20%231/delay")

    def test_no_extra_fetch_for_inline_groups(self):
        self.names = ["Inline"]
        self.api.proxies()
        self.assertEqual(self.api.request.call_count, 1)

    def test_quality_fallback_keeps_provider_identity(self):
        from quality import probe_shard
        rows = self.api.proxies()
        clone = Controller(self.api.s)
        clone.request = self.api.request
        probe_shard(self.api.s, [("google", "G")], rows, lambda: True, lambda s: clone)
        self.assertIn("/providers/proxies/local%20file/Tokyo%20%231/healthcheck",
                      [call.args[1] for call in clone.request.call_args_list])


class FailoverTest(unittest.TestCase):
    def setUp(self):
        self.current = "JP/01"
        self.delays = {"JP/01":[60], "东京 02":[30], "US-03":[5]}
        self.changes = []
        self.probes = []
        self.config_patches = []
        self.core_mode = "rule"
        self.tun_enabled = True
        self.tun_fields = {}
        self.core_version = "v1.19.33"
        self.reject_strict = False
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
                        "tun": {"enable": owner.tun_enabled, **owner.tun_fields},
                    })
                elif path == "/version":
                    self.answer({"meta": True, "version": owner.core_version})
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
                    # The bundled core treats a missing enable as false and
                    # omits strict-route on GET when it is disabled.
                    owner.tun_enabled = bool(payload["tun"].get("enable"))
                    if not owner.reject_strict and "strict-route" in payload["tun"]:
                        if payload["tun"]["strict-route"]:
                            owner.tun_fields["strict-route"] = True
                        else:
                            owner.tun_fields.pop("strict-route", None)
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

    def test_outside_pool_beats_latency_in_all_modes_on_first_silent_check(self):
        for mode in ("速度优先", "稳住 IP", "阈值切换"):
            with self.subTest(mode=mode):
                self.current = "US-03"  # 5 ms, faster than every allowed node.
                self.changes.clear()
                options = {"group_modes": {"选择": mode}, "speed_delta": 500}
                result = self.run_check(probe_all=False, **options)
                self.assertEqual(self.changes, ["东京 02"])
                self.assertEqual(result.current, "东京 02")
                self.assertIn("候选", result.switch.reason)
                self.run_check(probe_all=False, **options)
                self.assertEqual(self.changes, ["东京 02"])

    def test_empty_stable_selection_does_not_adopt_startup_region(self):
        self.delays[self.current] = [0, 0]
        self.run_check(group_modes={"选择": "稳住 IP"}, regions=(), group_regions={"选择": []})
        self.assertFalse(self.changes)
        self.assertNotIn("东京 02", self.probes)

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
        # 当前节点越界时，只在已选地区内寻找替代
        self.run_check(group_modes=mode, regions=("美国",))
        self.assertEqual(self.current, "US-03")
        self.assertEqual(self.changes, ["东京 02", "US-03"])
        # 清空地区后不自动补选
        self.delays["US-03"] = [2500]
        self.run_check(group_modes=mode, regions=())
        self.assertEqual(self.changes, ["东京 02", "US-03"])

    def test_stable_ip_prefers_current_region_even_when_listed_second(self):
        choices = dict(group_modes={"选择": "稳住 IP"}, regions=("美国", "日本"))
        self.delays["JP/01"] = [0, 2100]
        self.run_check(**choices)
        self.assertEqual(self.changes, [])
        self.assertEqual(self.probes.count("JP/01"), 2)
        self.delays["JP/01"] = [0, 0]
        self.run_check(**choices)
        self.assertEqual(self.changes, ["东京 02"])
        self.delays["东京 02"] = [0, 0]
        self.run_check(**choices)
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

    def test_strict_route_round_trip_preserves_adapter_and_rechecks_omitted_false(self):
        self.tun_fields = {"auto-route": True, "auto-detect-interface": True, "device": "test",
                           "dns-mode": "", "dns-hijack": ["any:53"], "stack": "mixed"}
        api = Controller(self.settings)
        state = read_strict_route(api, api.configs())
        self.assertEqual((state.value, state.inferred, state.adjustable), (False, True, True))
        initial = dict(self.tun_fields)
        for target in (True, False):
            data, state = api.set_strict_route(target, state, cancelled=lambda: False)
            self.assertTrue(data["tun"]["enable"])
            self.assertTrue(data["tun"]["auto-route"])
            self.assertEqual((state.value, state.inferred), (target, not target))
        self.assertEqual(self.config_patches, [{"tun": {"enable": True, "strict-route": target}}
                                               for target in (True, False)])
        self.assertEqual(initial, self.tun_fields)
        self.assertEqual(self.changes, [])

    def test_strict_route_stale_cancelled_or_unknown_is_never_written_and_mismatch_is_not_retried(self):
        self.tun_fields = {"auto-route": True, "auto-detect-interface": True, "device": "test",
                           "dns-mode": "hijack", "dns-hijack": ["any:53"], "stack": "mixed"}
        api = Controller(self.settings)
        state = read_strict_route(api, api.configs())
        for change in ({"device": "other"}, {"auto-route": False}, {"strict-route": True}, {"stack": "system"}):
            with patch.dict(self.tun_fields, change), self.assertRaises(ValueError):
                api.set_strict_route(True, state, cancelled=lambda: False)
        for target in (False, None, "true", 1, True):
            with self.assertRaises(ValueError):
                api.set_strict_route(target, state, cancelled=lambda: target is True)
        self.core_version = "unverified"
        self.assertFalse(read_strict_route(api, api.configs()).adjustable)
        with self.assertRaises(ValueError):
            api.set_strict_route(True, state, cancelled=lambda: False)
        self.assertEqual(self.config_patches, [])
        self.core_version = "v1.19.33"
        self.reject_strict = True
        with self.assertRaisesRegex(ValueError, "未能确认"):
            api.set_strict_route(True, state, cancelled=lambda: False)
        self.assertEqual(len(self.config_patches), 1)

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
        app.data = Controller(app.s).proxies()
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
        def select(endpoint):
            return {"type": "Selector", "now": endpoint, "all": [endpoint]}

        self.api.proxies.return_value = {
            "Antigravity 出站": select("日本 A"), "Codex 出站": select("日本 B"),
            "Claude 出站": select("日本 D"), "日本 D": proxy,
            "Muse 出站": select("日本 M"), "日本 M": proxy,
            "🚀 节点选择": select("日本 C"), "日本 A": proxy, "日本 B": proxy, "日本 C": proxy,
            "DIRECT": {"type": "Direct"},
        }
        self.api.configs.return_value = {
            "mode": "rule", "mixed-port": 7890, "ipv6": False,
            "find-process-mode": "strict",
            "tun": {"enable": True, "strict-route": True,
                    "dns-hijack": ["any:53", "tcp://any:53"]},
            "dns": {"ipv6": False},
        }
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

    def test_alternate_controller_warning(self):
        self.api.configs.return_value = {
            **self.api.configs.return_value,
            "external-controller-unix": "/tmp/flclash.sock",
        }
        report = run_diagnostics(
            self.settings, controller=Mock(return_value=self.api),
            windows_proxy=lambda: {"enabled": True}, port_open=lambda port: True,
            log_path=self.log, now=self.now,
        )
        self.assertTrue(any(item.code == "runtime.alternate_controller"
                            for item in report.findings))

    def test_nonloopback_controller_warning(self):
        self.api.configs.return_value = {
            **self.api.configs.return_value,
            "external-controller": "0.0.0.0:9090",
        }
        report = run_diagnostics(
            self.settings, controller=Mock(return_value=self.api),
            windows_proxy=lambda: {"enabled": True}, port_open=lambda port: True,
            log_path=self.log, now=self.now,
        )
        self.assertTrue(any(item.code == "runtime.controller_nonloopback"
                            for item in report.findings))

    def test_export_allowlist_redacts_secret(self):
        settings = Settings(secret="private-test-token")
        report = DiagnosticReport(datetime.now(), (
            Finding("标题 private-test-token", "error", "详情 private-test-token",
                    "claude", "service.rate_limit", retry_after=60,
                    cooldown_kind="rate_limit"),
        ))
        payload = diagnostic_export_payload(report, settings)
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("private-test-token", text)
        self.assertNotIn("secret", text)
        self.assertEqual(payload["findings"][0]["code"], "service.rate_limit")
        self.assertEqual(payload["findings"][0]["retry_after"], 60)
        self.assertIn("route_bindings", payload)

    def test_verified_omitted_strict_is_optional_not_a_repair_or_an_outage(self):
        self.api.s = self.settings
        self.api.request.return_value.json.return_value = {"meta": True, "version": "v1.19.33"}
        self.api.configs.return_value["tun"] = {
            "enable": True, "auto-route": True, "auto-detect-interface": True, "device": "test",
            "stack": "mixed", "dns-mode": "", "dns-hijack": ["any:53"]}
        report = self.report()
        entry = next(item for item in report.findings if item.code == "leak.tun_strict_route")
        self.assertEqual((entry.level, entry.action), ("info", ""))
        self.assertIn("推断未开启", entry.detail)
        self.assertNotIn(entry, report.important_findings)
        self.assertIn("严格路由", report.summary())
        self.assertIsNone(diagnostic_repair_plan(report))
        self.api.request.assert_called_once_with("GET", "/version", timeout=1.5)
        self.api.patch_configs.assert_not_called()

    def test_tun_notice_survives_export_and_distinguishes_missing_fields(self):
        self.api.configs.return_value["tun"] = {"enable": True, "auto-route": True,
                                                "dns-hijack": ["any:53"]}
        report = self.report()
        items = {f["code"]: f for f in diagnostic_export_payload(report, self.settings)["findings"]}
        self.assertIn("未返回", items["leak.tun_strict_route"]["detail"])
        self.assertIn("TCP 53", items["leak.dns_hijack_tcp"]["detail"])
        self.assertEqual(items["leak.dns_hijack_tcp"]["level"], "info")
        self.assertEqual(items["leak.tun_strict_route"]["level"], "warning")
        self.assertNotIn("[URL]", items["leak.dns_hijack_tcp"]["detail"])
        self.assertNotIn("leak.dns_hijack_udp", items)
        self.assertIsNone(diagnostic_repair_plan(report))

    def test_export_redacts_urls(self):
        report = DiagnosticReport(datetime.now(), (
            Finding("订阅", "warning", "订阅 https://example.com/sub?token=abc 失败",
                    "settings", "route.read_error"),
        ))
        text = json.dumps(diagnostic_export_payload(report, Settings()), ensure_ascii=False)
        self.assertNotIn("token=abc", text)
        self.assertNotIn("https://example.com", text)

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

    def test_mixed_case_mode_and_changed_rules_rechecked_at_end(self):
        self.api.configs.return_value["mode"] = "Rule"
        report = self.report()
        self.assertTrue(report.evidence)
        self.assertNotIn("route.result_stale", {item.code for item in report.findings})
        verify_applied_routes(self.api, self.settings)
        self.api.set_mode.assert_not_called()
        rules = self.api.rules.return_value
        self.api.rules.side_effect = [rules, list(reversed(rules))]
        changed = self.report()
        self.assertFalse(changed.evidence)
        self.assertEqual(changed.findings[0].code, "route.result_stale")
        self.assertIsNone(diagnostic_repair_plan(changed))

    def test_apply_verifies_running_rules_instead_of_only_listener_ports(self):
        verify_applied_routes(self.api, self.settings)
        self.api.rules.return_value[-1]["proxy"] = "DIRECT"
        with self.assertRaisesRegex(SetupError, "其他流量规则未通过核验"):
            verify_applied_routes(self.api, self.settings)


    def test_missing_history_never_masks_wrong_domestic_target(self):
        self.api.rules.return_value[0]["proxy"] = "Codex 出站"
        with self.assertRaises(SetupError):
            verify_applied_routes(self.api, replace(self.settings, domestic_rules_verified=False))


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

    def local_provider_fixture(self):
        self.old_script.write_text(
            'const id = "LocalTest"; providers[id] = {type: "file", path: "./Private/lab.yaml"};',
            encoding="utf-8")
        source = self.root / "Private" / "lab.yaml"
        source.parent.mkdir()
        source.write_text("proxies: []", encoding="utf-8")
        cache = self.root / "profiles" / "providers" / "1" / "proxies" / ("1" * 32)
        cache.parent.mkdir(parents=True)
        (self.root / "config.yaml").write_text(yaml.safe_dump({
            "external-controller": "127.0.0.1:9090", "secret": "fixture",
            "proxy-providers": {"LocalTest": {"type": "file", "path": str(cache)}}
        }), encoding="utf-8")
        return Settings(api="http://127.0.0.1:9090", secret="fixture"), source, cache

    def test_reconnect_file_removes_only_temporary_entry_after_failed_refresh(self):
        import local_provider as lp
        settings, source, cache = self.local_provider_fixture()
        plan = lp.resolve(settings, self.root)
        original = source.read_bytes()
        def refresh(verb, path, **options):
            self.assertEqual((verb, path), ("PUT", "/providers/proxies/LocalTest"))
            self.assertTrue(cache.samefile(source))
            raise OSError("controller unavailable")
        with patch.object(lp, "available", return_value=set()), patch.object(lp.Controller, "request", side_effect=refresh):
            with self.assertRaisesRegex(OSError, "controller unavailable"):
                lp.reconnect(settings, plan, root=self.root)
        self.assertFalse(cache.exists())
        self.assertEqual(source.read_bytes(), original)

    def test_reconnect_file_rechecks_identity_and_refuses_existing_paths(self):
        import local_provider as lp
        settings, source, cache = self.local_provider_fixture()
        plan = lp.resolve(settings, self.root)
        source.write_text("proxies: [] # changed", encoding="utf-8")
        self.assertNotEqual(plan.token, lp.resolve(settings, self.root).token)
        with patch.object(lp, "available", return_value=set()), patch.object(lp.os, "link") as link:
            with self.assertRaises(lp.Unavailable):
                lp.reconnect(settings, plan, root=self.root)
            link.assert_not_called()
        cache.write_bytes(b"other owner")
        with self.assertRaises(lp.Unavailable):
            lp.resolve(settings, self.root)
        self.assertEqual(cache.read_bytes(), b"other owner")
        self.assertFalse(lp.plain_path(self.root, self.root / ".." / "private"))
        self.assertFalse(lp.plain_path(self.root, source.with_name("lab.yaml:alt")))

    def test_reconnect_file_rejects_other_controllers_and_unrelated_files(self):
        import local_provider as lp
        settings, source, cache = self.local_provider_fixture()
        with self.assertRaises(lp.Unavailable):
            lp.resolve(Settings(api=settings.api, secret="different"), self.root)
        self.old_script.write_text('providers["LocalTest"] = {type: "file", path: "./../lab.yaml"};',
                                   encoding="utf-8")
        with self.assertRaises(lp.Unavailable):
            lp.resolve(settings, self.root)
        self.assertFalse(cache.exists())

    def selection_fixture(self, version=26):
        self.original_choices = {"Codex 出站": "旧选择", "🚀 节点选择": "保留 🎯", "其他": "日本 9"}
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(f"PRAGMA user_version={version}")
            db.execute("ALTER TABLE profiles ADD COLUMN selected_map TEXT DEFAULT '{}'")
            db.execute("UPDATE profiles SET selected_map=? WHERE id=1", (json.dumps(self.original_choices),))
        prefs, config, patch_config = read_preferences(self.root)
        patch_config.update({"external-controller": "127.0.0.1:9090", "secret": "fixture"})
        prefs["flutter.config"] = json.dumps(config)
        self.prefs.write_text(json.dumps(prefs), encoding="utf-8")
        self.opts = Settings(secret="fixture", group_policies={
            group: {"regions": ["日本"], "auto_switch_enabled": False} for _, group, _ in ROUTES
        })
        self.live = {"日本 A": {"type": "Vless"}, "香港 A": {"type": "Vless"}, "日本 B": {"type": "SS"}}
        self.live.update({group: {"type": "Selector", "all": ["香港 A", "日本 B", "日本 A"], "now": "日本 A"}
                          for _, group, _ in ROUTES})
        self.live["🚀 节点选择"] = {"type": "Selector", "all": ["日本 A"], "now": "日本 A"}
        self.api = Mock()
        self.api.proxies.return_value = self.live

    def legacy_fixture(self, schema=23, *, wrapped=True):
        self.selection_fixture(schema)
        self.raw_file = self.root / "profiles" / "1.yaml"
        self.runtime = self.root / "config.yaml"
        self.listeners = [dict(name=name, proxy=group, port=port, type="http", listen="127.0.0.1")
                          for name, group, port in ROUTES[:2]]
        self.config = {"external-controller": "127.0.0.1:9090", "secret": "fixture",
                       "listeners": self.listeners, "sub-rules": None}
        self.initial = {"proxies": [{"name": "日本 A"}, {"name": "日本 B"}],
                        "proxy-groups": [{"type": "select", "name": "🚀 节点选择", "proxies": ["日本 B"]}],
                        "rules": ["RULE-SET,subscription,DIRECT", "MATCH,🚀 节点选择"]}
        self.raw_file.write_text(json.dumps(self.initial), encoding="utf-8")
        self.runtime.write_text(yaml.safe_dump(self.config), encoding="utf-8")
        source = "function main(c) {\n  c.listeners=" + json.dumps(self.listeners) + ";\n  return c;\n}"
        self.old_script.write_text(source, encoding="utf-8-sig", newline="\r\n")
        self.original_bytes = self.old_script.read_bytes()
        self.template = override_script_text(self.opts)
        # Recreate the previous release's wrapper before recognizing the fixture.
        if wrapped:
            change_override(self.root, self.template)
            self.managed = self.root / "scripts" / f"{self.profiles()[0][3]}.js"
        stock = patch.object(flclash_setup, "_OLD_ROUTING_TEMPLATES", {flclash_setup._digest(source)})
        stock.start()
        self.addCleanup(stock.stop)
        self.proof = flclash_setup.pending_legacy_upgrade(self.root, self.opts) if wrapped else ""
        if wrapped:
            self.assertTrue(self.proof)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_legacy_managed_pair_migrates_once_preserves_choices_and_restores(self, _):
        self.legacy_fixture()
        self.assertIn("const monitorPrevious", self.managed.read_text(encoding="utf-8"))
        del self.live["Claude 出站"], self.live["Muse 出站"]
        selection = self.grab()
        self.assertEqual(set(selection.choices), {"Antigravity 出站", "Codex 出站"})
        self.assertTrue(change_override(self.root, self.template, managed_only=True, selections=selection,
                                        expected_profile=selection.profile, expected_legacy=self.proof))
        migrated = self.managed.read_text(encoding="utf-8")
        self.assertTrue(flclash_setup.managed_copy_unchanged(migrated))
        self.assertNotIn("const monitorPrevious", migrated)
        self.assertIn("codex-routing", migrated)
        self.assertEqual(self.old_script.read_bytes(), self.original_bytes)
        self.assertEqual(self.saved_selections(), {**self.original_choices, **selection.choices})
        self.assertFalse(flclash_setup.pending_legacy_upgrade(self.root, self.opts))
        change_override(self.root, self.template, managed_only=True, selections=self.grab())
        self.assertEqual(self.managed.read_text(encoding="utf-8"), migrated)
        change_override(self.root, "", restore=True)
        self.assertEqual(self.profiles()[0][2:4], ("script", 11))
        self.assertFalse(self.managed.exists())
        self.assertEqual(self.old_script.read_bytes(), self.original_bytes)
        self.assertEqual(self.saved_selections(), self.original_choices)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_legacy_initial_apply_and_modified_original_are_distinct(self, _):
        self.legacy_fixture(26, wrapped=False)
        change_override(self.root, self.template)
        path = self.root / "scripts" / f"{self.profiles()[0][3]}.js"
        self.assertNotIn("const monitorPrevious", path.read_text(encoding="utf-8"))
        self.old_script.write_bytes(self.original_bytes + b"\r\n// local changes")
        change_override(self.root, self.template)
        custom = path.read_text(encoding="utf-8")
        self.assertIn("const monitorPrevious", custom)
        self.assertIn("// local changes", custom)
        self.assertFalse(flclash_setup.pending_legacy_upgrade(self.root, self.opts))
        change_override(self.root, "", restore=True)
        self.assertEqual(self.old_script.read_bytes(), self.original_bytes + b"\r\n// local changes")

    @patch("flclash_setup.port_listening", return_value=False)
    def test_legacy_upgrade_requires_current_subscription_and_original_file(self, _):
        self.legacy_fixture(26)
        before = self.managed.read_bytes(), self.profiles(), self.prefs.read_bytes()
        for path in (self.raw_file, self.old_script, self.managed):
            with self.subTest(path=path.name):
                saved = path.read_bytes()
                path.write_bytes(saved + (b"\n# changed" if path == self.raw_file else b"\n// changed"))
                with self.assertRaises(SetupError):
                    change_override(self.root, self.template, managed_only=True, expected_legacy=self.proof)
                self.assertTrue(path.read_bytes().endswith(b"changed"))
                path.write_bytes(saved)
                self.assertEqual(before, (self.managed.read_bytes(), self.profiles(), self.prefs.read_bytes()))

    @patch("flclash_setup.port_listening", return_value=False)
    def test_legacy_upgrade_rejects_own_ports_rules_and_invalid_input_before_restart(self, _):
        self.legacy_fixture()
        before = self.managed.read_bytes()
        for extra in ({"listeners": [{"port": "17891"}]}, {"listeners": [{"name": "muse", "port": 8890}]},
                      {"listeners": "broken"}, {"mixed-port": 17893}, {"sub-rules": {"codex-routing": []}},
                      {"sub-rules": {"monitor-domestic-routing": []}}, {"proxies": []}):
            with self.subTest(key=next(iter(extra))):
                self.raw_file.write_text(json.dumps({**self.initial, **extra}), encoding="utf-8")
                with self.assertRaises(SetupError):
                    check_current_profile(self.root)
                with self.assertRaises(SetupError):
                    change_override(self.root, self.template, managed_only=True, expected_legacy=self.proof)
                self.assertEqual(before, self.managed.read_bytes())
        change_override(self.root, "", restore=True)
        self.assertEqual(self.profiles()[0][3], 11)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_legacy_proof_requires_local_matching_controller_and_exact_pair(self, _):
        self.legacy_fixture()
        with patch("flclash_setup.find_root", return_value=self.root):
            for opts in (replace(self.opts, secret=""), replace(self.opts, secret="wrong"),
                         replace(self.opts, api="http://127.0.0.1:9092"),
                         replace(self.opts, api="http://example.com:9090")):
                self.assertFalse(flclash_setup.legacy_upgrade_evidence(opts))
            for extra in ({"allow-lan": True}, {"listen": "0.0.0.0"}, {"proxy": "DIRECT"},
                          {"rule": "custom"}, {"users": []}, {"port": "17891"}):
                config = {**self.config, "listeners": [self.listeners[0], {**self.listeners[1], **extra}]}
                self.runtime.write_text(yaml.safe_dump(config), encoding="utf-8")
                self.assertFalse(flclash_setup.legacy_upgrade_evidence(self.opts))
            for sub in ([], {"codex-routing": []}, "wrong"):
                self.runtime.write_text(yaml.safe_dump({**self.config, "sub-rules": sub}), encoding="utf-8")
                self.assertFalse(flclash_setup.legacy_upgrade_evidence(self.opts))
            self.runtime.write_text("listeners: [", encoding="utf-8")
            self.assertFalse(flclash_setup.legacy_upgrade_evidence(self.opts))

    @patch("flclash_setup.port_listening", return_value=False)
    def test_legacy_javascript_replay_and_live_verification_agree(self, _):
        self.legacy_fixture()
        def render():
            return NodeOverrideTest.run_node(self, self.managed.read_text(encoding="utf-8"), self.initial)
        self.assertEqual(render()["listeners"], self.listeners)
        with self.assertRaisesRegex(SetupError, "旧双出站"):
            verify_live(self.root, self.opts.route_bindings, settings=self.opts)
        change_override(self.root, self.template, managed_only=True, expected_legacy=self.proof)
        result = render()
        self.assertEqual([item["port"] for item in result["listeners"]], [port for _, _, port in ROUTES])
        self.assertTrue(all(item["allow-lan"] is False for item in result["listeners"]))
        self.assertEqual(result["rules"][-2:], self.initial["rules"])
        self.assertEqual(len(result["proxy-groups"]), 5)
        self.runtime.write_text(yaml.safe_dump({**self.config, **result}), encoding="utf-8")
        with patch("flclash_setup.Controller", return_value=self.api), \
                patch("flclash_setup.port_listening", return_value=True):
            self.assertEqual(verify_live(self.root, self.opts.route_bindings, settings=self.opts)[2], self.live)
        result["sub-rules"]["codex-routing"][-1] = "MATCH,DIRECT"
        self.runtime.write_text(yaml.safe_dump({**self.config, **result}), encoding="utf-8")
        with self.assertRaisesRegex(SetupError, "兜底组"):
            verify_live(self.root, self.opts.route_bindings, settings=self.opts)

    def grab(self):
        state = check_current_profile(self.root)
        snapshot, note = capture_selections(self.root, self.opts, state, controller=lambda _: self.api)
        self.assertFalse(note)
        self.api.switch.assert_not_called()
        self.api.delay.assert_not_called()
        return snapshot

    def apply_snapshot(self, snapshot):
        change_override(self.root, override_script_text(self.opts), expected_profile=snapshot.profile,
                        selections=snapshot)

    def saved_selections(self):
        return json.loads(self.profiles()[0][-1])

    def set_choices(self, choices):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET selected_map=? WHERE id=1", (json.dumps(choices),))

    @patch("flclash_setup.port_listening", return_value=False)
    def test_reapply_preserves_per_route_choices_and_restore_respects_user_changes(self, _):
        self.selection_fixture()
        foreign = self.profiles()[1]
        before = (self.root / "profiles" / "1.yaml").read_bytes()
        self.live["Claude 出站"]["now"] = "日本 B"
        self.live["Muse 出站"]["now"] = "香港 A"
        initial = self.grab()
        self.assertEqual(initial.choices, {"Claude 出站": "日本 B", "Codex 出站": "日本 A",
                                          "Antigravity 出站": "日本 A"})
        self.apply_snapshot(initial)
        expected = {**self.original_choices, **initial.choices}
        self.assertEqual(self.saved_selections(), expected)
        managed = self.root / "scripts" / f"{self.profiles()[0][3]}.js"
        self.assertNotIn("旧选择", managed.read_text(encoding="utf-8"))
        self.assertNotIn("日本 A", managed.read_text(encoding="utf-8"))
        for _round in range(3):
            # Recreate a selector with the foreign first choice and emulate
            # FlClash's profile ForceSet followed by Mihomo selection fallback.
            saved = self.saved_selections()
            for group in initial.choices:
                nodes = self.live[group]["all"]
                self.live[group]["now"] = saved.get(group) if saved.get(group) in nodes else nodes[0]
                self.assertEqual(self.live[group]["now"], expected[group])
            self.apply_snapshot(self.grab())
            self.assertEqual(self.saved_selections(), expected)
        self.live["Codex 出站"]["now"] = "日本 B"
        self.apply_snapshot(self.grab())
        self.assertEqual(self.saved_selections()["Codex 出站"], "日本 B")
        self.assertEqual(len(list(self.root.glob("flclashmonitor-selection-*.json"))), 1)
        # An independent selection in FlClash after the last apply wins.
        self.set_choices({**self.saved_selections(), "Claude 出站": "新选择"})
        change_override(self.root, "", restore=True)
        self.assertEqual(self.saved_selections(), {**self.original_choices, "Claude 出站": "新选择"})
        self.assertEqual(self.profiles()[1], foreign)
        self.assertFalse(list(self.root.glob("flclashmonitor-selection-*.json")))
        self.assertEqual((self.root / "profiles" / "1.yaml").read_bytes(), before)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_selection_scope_and_mismatch_are_reported_without_guessing(self, _):
        self.selection_fixture(23)
        self.live["Muse 出站"]["now"] = "香港 A"
        self.live["Claude 出站"]["type"] = "URLTest"
        self.opts.group_policies["Antigravity 出站"]["pinned_node"] = "日本 B"
        self.opts.group_policies["🚀 节点选择"] = {"regions": ["日本"]}
        snapshot = self.grab()
        self.assertEqual(snapshot.choices, {"Codex 出站": "日本 A"})
        self.apply_snapshot(snapshot)
        self.assertEqual(self.saved_selections(), {**self.original_choices, **snapshot.choices})
        self.live["Codex 出站"]["now"] = "香港 A"
        text = selection_feedback(self.opts, snapshot, self.live)
        self.assertIn("不在候选范围内", text)
        self.assertNotIn("已确认保留", text)
        self.assertNotIn("香港 A", text)
        change_override(self.root, "", restore=True)
        self.assertEqual(self.saved_selections(), self.original_choices)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_selected_map_and_profile_changes_abort_before_script_write(self, _):
        self.selection_fixture()
        first = self.grab()
        second = {**self.original_choices, "Codex 出站": "刚刚手选"}
        self.set_choices(second)
        with self.assertRaises(SetupError):
            self.apply_snapshot(first)
        self.assertEqual(self.saved_selections(), second)
        fresh = self.grab()
        (self.root / "profiles" / "1.yaml").write_text("proxies: [changed]", encoding="utf-8")
        with self.assertRaises(SetupError):
            self.apply_snapshot(fresh)
        self.assertEqual(self.profiles()[0][3], 11)
        self.assertEqual(list((self.root / "scripts").glob("*.js")), [self.old_script])
        self.assertFalse(list(self.root.glob("flclashmonitor-selection-*.json")))

    @patch("flclash_setup.port_listening", return_value=False)
    def test_only_identical_staged_backup_is_reused_after_interruption(self, _):
        self.selection_fixture()
        self.apply_snapshot(self.grab())
        first = next(self.root.glob("flclashmonitor-selection-*.json"))
        previous = first.read_bytes()
        self.live["Codex 出站"]["now"] = "日本 B"
        self.apply_snapshot(self.grab())
        self.assertFalse(first.exists())
        self.live["Codex 出站"]["now"] = "日本 A"
        snapshot = self.grab()
        first.write_bytes(b"unrelated")
        before = self.profiles()
        with self.assertRaisesRegex(SetupError, "备份文件内容不符"):
            self.apply_snapshot(snapshot)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(first.read_bytes(), b"unrelated")
        first.write_bytes(previous)
        self.apply_snapshot(snapshot)
        self.assertEqual(first.read_bytes(), previous)
        self.assertEqual(self.saved_selections()["Codex 出站"], "日本 A")
        self.assertEqual(len(list(self.root.glob("flclashmonitor-selection-*.json"))), 1)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_original_script_markers_do_not_own_saved_selections(self, _):
        self.selection_fixture()
        self.old_script.write_text(
            'const custom = /* MONITOR_CODEX_TARGET */"其他"/* MONITOR_CODEX_TARGET_END */;\n'
            'const main = (config) => config;', encoding="utf-8")
        self.apply_snapshot(self.grab())
        self.assertEqual(self.saved_selections()["Codex 出站"], "日本 A")
        change_override(self.root, "", restore=True)
        self.assertEqual(self.saved_selections(), self.original_choices)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_same_choice_saved_by_client_on_exit_is_not_an_ownership_conflict(self, _):
        self.selection_fixture()
        snapshot = self.grab()
        chosen = {**self.original_choices, "Codex 出站": "日本 A", "其他": "另一个选择"}
        self.set_choices(chosen)
        self.apply_snapshot(snapshot)
        self.assertEqual(self.saved_selections(), {**chosen, **snapshot.choices})
        change_override(self.root, "", restore=True)
        self.assertEqual(self.saved_selections(), chosen)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_bad_selection_backup_blocks_reapply_but_restore_can_detach_safely(self, _):
        self.selection_fixture()
        self.apply_snapshot(self.grab())
        choices = self.saved_selections()
        backup = next(self.root.glob("flclashmonitor-selection-*.json"))
        backup.write_text('{"其他": ["fake", "untrusted"]}', encoding="utf-8")
        with self.assertRaisesRegex(SetupError, "启动选点备份"):
            check_current_profile(self.root)
        state = check_current_profile(self.root, restore=True)
        self.assertFalse(change_override(self.root, "", restore=True, expected_profile=state))
        self.assertEqual(self.profiles()[0][3], 11)
        self.assertEqual(self.saved_selections(), choices)
        self.assertTrue(backup.exists())

    @patch("flclash_setup.port_listening", return_value=False)
    def test_selection_transaction_rollback_on_late_db_failure(self, _):
        self.selection_fixture()
        self.apply_snapshot(self.grab())
        before = self.profiles()
        managed = self.root / "scripts" / f"{before[0][3]}.js"
        body = managed.read_bytes()
        backups = list(self.root.glob("flclashmonitor-selection-*.json"))
        self.live["Codex 出站"]["now"] = "日本 B"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER reject_script BEFORE UPDATE ON scripts "
                       "BEGIN SELECT RAISE(ABORT, 'synthetic error'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.apply_snapshot(self.grab())
        self.assertEqual(before, self.profiles())
        self.assertEqual(body, managed.read_bytes())
        self.assertEqual(list(self.root.glob("flclashmonitor-selection-*.json")), backups)

    def test_missing_other_binding_rechecked_on_fresh_controller_before_stop(self):
        self.selection_fixture()
        state = check_current_profile(self.root)
        other = self.opts.route_bindings["other"]
        del self.live[other]
        old = self.profiles()
        with self.assertRaisesRegex(SetupError, "其他流量"):
            capture_selections(self.root, self.opts, state, controller=lambda _: self.api)
        for kind in ("Selector", "URLTest", "LoadBalance", "Fallback"):
            self.live[other] = {"type": kind, "all": ["日本 A"], "now": "日本 A"}
            snap, note = capture_selections(self.root, self.opts, state, controller=lambda _: self.api)
            self.assertTrue(snap and not note)
            self.assertNotIn(other, snap.choices)
        self.assertEqual(self.profiles(), old)

    def test_selection_capture_is_read_only_and_never_normalizes_corrupt_json(self):
        self.selection_fixture()
        state = check_current_profile(self.root)
        for raw in ('{"A":"ok","A":"dup"}', '{"A": 10}', '[]', 'null', '{', None):
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute("UPDATE profiles SET selected_map=? WHERE id=1", (raw,))
            snap, note = capture_selections(self.root, self.opts, state, controller=lambda _: self.api)
            self.assertIsNone(snap)
            self.assertTrue(note)
            self.assertEqual(self.profiles()[0][-1], raw)
        self.set_choices(self.original_choices)
        for options in (replace(self.opts, api="http://127.0.0.1:9091"), replace(self.opts, secret="other")):
            snap, note = capture_selections(self.root, options, state, controller=lambda _: self.api)
            self.assertIsNone(snap)
            self.assertNotIn("fixture", note)
        self.api.proxies.assert_not_called()

    @patch("flclash_setup.port_listening", return_value=False)
    def test_install_retry_restore(self, _):
        for version in (23, 26, 27):
            with self.subTest(schema=version):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute(f"PRAGMA user_version={version}")
                    # From schema 26 the script association governs execution.
                    db.execute("UPDATE profiles SET extend_type=? WHERE id=1",
                               ("standard" if version in (26, 27) else "script",))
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
                self.assertEqual(managed.read_text(encoding="utf-8").count(
                    self.old_script.read_text(encoding="utf-8")), 1)
                self.assertEqual(read_preferences(self.root)[2], controller)
                change_override(self.root, "", restore=True)
                self.assertEqual(self.profiles(), before)
                self.assertFalse(managed.exists())
                self.assertEqual(self.old_script.read_text(encoding="utf-8"), "const main = (config) => config;")

    @patch("flclash_setup.port_listening", return_value=False)
    def test_repair_requires_our_own_existing_override_at_preflight_and_write(self, _):
        original = self.profiles()
        with self.assertRaisesRegex(SetupError, "没有可确认"):
            check_current_profile(self.root, managed_only=True)
        with self.assertRaisesRegex(SetupError, "没有可确认"):
            change_override(self.root, self.source, managed_only=True)
        self.assertEqual(original, self.profiles())
        change_override(self.root, self.source)
        managed = check_current_profile(self.root, managed_only=True)
        change_override(self.root, self.source, managed_only=True, expected_profile=managed)
        self.assertEqual(self.profiles()[0][3], managed[2])

    @patch("flclash_setup.port_listening", return_value=False)
    def test_external_changes_block_reapply_before_stopping_and_survive_restore(self, _):
        before = self.profiles()
        change_override(self.root, self.source)
        managed = self.root / "scripts" / f"{self.profiles()[0][3]}.js"
        edited = managed.read_bytes() + b"\n// user modification"
        managed.write_bytes(edited)
        with self.assertRaisesRegex(SetupError, "外部修改"):
            check_current_profile(self.root)
        with self.assertRaisesRegex(SetupError, "外部修改"):
            change_override(self.root, self.source)
        check_current_profile(self.root, restore=True)
        change_override(self.root, "", restore=True)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(managed.read_bytes(), edited)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_restore_keeps_files_and_rows_referenced_by_other_profiles(self, _):
        change_override(self.root, self.source)
        sid = self.profiles()[0][3]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET extend_type='script', script_id=? WHERE id=2", (sid,))
        with self.assertRaisesRegex(SetupError, "共用"):
            change_override(self.root, self.source)
        change_override(self.root, "", restore=True)
        self.assertTrue((self.root / "scripts" / f"{sid}.js").is_file())
        self.assertEqual(self.profiles()[1][3], sid)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM scripts WHERE id=?", (sid,)).fetchone())

    @patch("flclash_setup.port_listening", return_value=False)
    def test_rebuilding_routes_retains_external_file_provider_in_all_selectors(self, _):
        original = """function main(cfg) {
          cfg['proxy-providers'].lab = {type:'file',path:'./local.yaml'};
          cfg['proxy-groups'].find(g => g.name === '🚀 节点选择').use = ['lab'];
          return cfg;
        }"""
        self.old_script.write_text(original, encoding="utf-8")
        for index in range(3):
            change_override(self.root, self.source + f"\n// pass {index}\n")
            script_id = self.profiles()[0][3]
            saved = (self.root / "scripts" / f"{script_id}.js").read_text("utf-8")
            result = NodeOverrideTest.run_node(self, saved, NodeOverrideTest.base_config(self))
            self.assertEqual(result["proxy-providers"]["lab"]["path"], "./local.yaml")
            expected = {"Antigravity 出站", "Codex 出站", "Claude 出站", "Muse 出站", "🚀 节点选择"}
            self.assertEqual({g["name"] for g in result["proxy-groups"] if g.get("use", []).count("lab") == 1},
                             expected)
            self.assertEqual(self.old_script.read_text("utf-8"), original)
        change_override(self.root, "", restore=True)
        self.assertEqual(self.profiles()[0][3], 11)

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

    @patch("flclash_setup.port_listening", return_value=False)
    def test_existing_controller_fields_survive_custom_local_ports(self, ports):
        for address, secret in (("", "fixture"), ("127.0.0.1:9517", "")):
            prefs = json.loads(self.prefs.read_bytes())
            config = json.loads(prefs["flutter.config"])
            config["patchClashConfig"].update({"external-controller": address, "secret": secret})
            prefs["flutter.config"] = json.dumps(config)
            self.prefs.write_text(json.dumps(prefs), encoding="utf-8")
            change_override(self.root, self.source)
            result = read_preferences(self.root)[2]
            self.assertEqual(result["external-controller"], address or "127.0.0.1:9090")
            ports.assert_any_call(9517 if address else 9090)
            if secret:
                self.assertEqual(result["secret"], secret)
            else:
                self.assertEqual(len(result["secret"]), 32)

    def test_profile_swap_before_write_never_modifies_the_new_subscription(self):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        with self.assertRaisesRegex(SetupError, "关联已变化"):
            change_override(self.root, self.source, expected_profile=(2, "standard", None, 23))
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
    def test_settings_recovery_handles_transient_preference_read_and_script_cleanup(self, _):
        before = self.profiles(), self.prefs.read_bytes()
        original_read, original_unlink = Path.read_bytes, Path.unlink
        denied = []

        def read(path):
            if path == self.prefs and "read" not in denied:
                denied.append("read")
                busy = PermissionError("transient read")
                busy.winerror = 32
                raise busy
            return original_read(path)

        def unlink(path, *args, **kwargs):
            if path.suffix == ".js" and "delete" not in denied:
                denied.append("delete")
                busy = PermissionError("transient delete")
                busy.winerror = 5
                raise busy
            return original_unlink(path, *args, **kwargs)

        class FailCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("late failure")

        connect = sqlite3.connect

        def db(*args, **kwargs):
            return connect(*args, factory=FailCommit, **kwargs)

        with patch("flclash_setup.sqlite3.connect", db), patch.object(Path, "read_bytes", read), \
                patch.object(Path, "unlink", unlink), patch("time.sleep"), \
                self.assertRaisesRegex(sqlite3.OperationalError, "late failure"):
            change_override(self.root, self.source)
        self.assertEqual(denied, ["read", "delete"])
        self.assertEqual((self.profiles(), self.prefs.read_bytes()), before)
        self.assertEqual(list(self.old_script.parent.iterdir()), [self.old_script])

    @patch("flclash_setup.port_listening", return_value=False)
    def test_locked_preferences_do_not_leave_an_orphan_override(self, _):
        from flclash_setup import write_atomic

        baseline, old = self.profiles(), self.prefs.read_bytes()

        def deny_preferences(path, payload, **kwargs):
            if path == self.prefs:
                raise PermissionError("preferences locked")
            write_atomic(path, payload, **kwargs)

        with patch("flclash_setup.write_atomic", side_effect=deny_preferences), \
                self.assertRaises(PermissionError):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), baseline)
        self.assertEqual(self.prefs.read_bytes(), old)
        self.assertEqual(list(self.old_script.parent.iterdir()), [self.old_script])

    @patch("flclash_setup.port_listening", return_value=False)
    def test_rollback_restores_exact_managed_bytes_including_bom_and_crlf(self, _):
        self.selection_fixture()
        self.apply_snapshot(self.grab())
        before = self.profiles()
        script = self.root / "scripts" / f"{before[0][3]}.js"
        raw = b"\xef\xbb\xbf" + script.read_bytes().replace(b"\n", b"\r\n")
        script.write_bytes(raw)
        self.live["Codex 出站"]["now"] = "日本 B"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER deny_update BEFORE UPDATE ON scripts "
                       "BEGIN SELECT RAISE(ABORT, 'reject script update'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.apply_snapshot(self.grab())
        self.assertEqual(self.profiles(), before)
        self.assertEqual(script.read_bytes(), raw)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_secondary_rollback_failure_preserves_selection_backup_and_warns(self, _):
        from flclash_setup import write_atomic

        self.selection_fixture()
        self.apply_snapshot(self.grab())
        before = self.profiles()
        script = self.root / "scripts" / f"{before[0][3]}.js"
        self.live["Codex 出站"]["now"] = "日本 B"
        writes = []

        def write_once(path, payload, **kwargs):
            if path == script:
                if writes:
                    raise PermissionError("rollback failed")
                writes.append(path)
            write_atomic(path, payload, **kwargs)

        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TRIGGER deny_update BEFORE UPDATE ON scripts "
                       "BEGIN SELECT RAISE(ABORT, 'reject script update'); END")
        with patch("flclash_setup.write_atomic", side_effect=write_once), \
                self.assertRaisesRegex(SetupError, "未能完整还原"):
            self.apply_snapshot(self.grab())
        self.assertEqual(self.profiles(), before)
        self.assertEqual(len(list(self.root.glob("flclashmonitor-selection-*.json"))), 2)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_late_commit_failure_reverts_existing_preferences_and_script_independently(self, _):
        from flclash_setup import write_atomic

        class FailCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("late fixture failure")

        connect = sqlite3.connect
        before = self.profiles()
        raw = b" " + self.prefs.read_bytes() + b"\r\n"
        self.prefs.write_bytes(raw)
        def fail_rollback(path, value, **kwargs):
            if path == self.prefs and isinstance(value, bytes):
                raise PermissionError("locked after preference change")
            write_atomic(path, value, **kwargs)
        def db(*args, **kwargs):
            return connect(*args, factory=FailCommit, **kwargs)

        with patch("flclash_setup.sqlite3.connect", db), self.assertRaises(sqlite3.OperationalError):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), raw)
        self.assertEqual(list(self.old_script.parent.iterdir()), [self.old_script])
        with patch("flclash_setup.sqlite3.connect", db), patch("flclash_setup.write_atomic", fail_rollback), \
                self.assertRaisesRegex(SetupError, "未能完整还原FlClash 偏好设置"):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(list(self.old_script.parent.iterdir()), [self.old_script])

    @patch("flclash_setup.port_listening", return_value=False)
    def test_failed_preferences_write_rolls_back(self, _):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        from flclash_setup import write_atomic

        def fail_preferences(path, value, **kwargs):
            if path == self.prefs and value != prefs.decode("utf-8"):
                raise PermissionError("fixture")
            write_atomic(path, value, **kwargs)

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
        port.side_effect = lambda number, **_: number in (9090, 17890)
        with self.assertRaisesRegex(SetupError, "17891.*启动"):
            verify_live(self.root)


class UpdateTest(unittest.TestCase):
    @patch("monitor.requests.utils.get_environ_proxies", return_value={"https": "http://127.0.0.1:9988"})
    @patch("monitor.local_proxy_urls")
    @patch("monitor.requests.Session")
    def test_proxy_refusal_never_uses_ai_ports_or_direct(self, factory, local, env):
        session = factory.return_value.__enter__.return_value
        session.get.side_effect = requests.exceptions.ProxyError("WinError 10061")
        with self.assertRaises(requests.exceptions.ProxyError):
            _github_get("https://api.github.com/")
        local.assert_not_called()
        session.get.assert_called_once()
        self.assertFalse(session.trust_env)
        self.assertEqual(session.get.call_args.kwargs["proxies"]["https"], "http://127.0.0.1:9988")
        env.return_value = {}
        local.return_value = ("http://127.0.0.1:7890",)
        with self.assertRaises(requests.exceptions.ProxyError):
            _github_get("https://api.github.com/")
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(session.get.call_args.kwargs["proxies"]["https"], "http://127.0.0.1:7890")
        local.return_value = ()
        session.get.side_effect = None
        self.assertIs(_github_get("https://api.github.com/"), session.get.return_value)
        self.assertIsNone(session.get.call_args.kwargs["proxies"])

    def test_reads_distinct_proxy_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("port: 8877\nmixed-port: 9988\nexternal-controller: 127.0.0.1:9090\n")
            urls = local_proxy_urls([("fixture", config)])
            self.assertEqual(urls[:2], ("http://127.0.0.1:9988", "http://127.0.0.1:8877"))
            self.assertNotIn("http://127.0.0.1:9090", urls)
            config.write_text("port: 17890\nmixed-port: 17891\n")
            self.assertEqual(local_proxy_urls([("fixture", config)]), ())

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
        self.assertNotIn("PROCESS-NAME,cc-switch.exe", script)
        self.assertNotIn("DOMAIN-KEYWORD,google", script)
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
        self.assertEqual(retry_after_seconds({"retry-after-ms": "2500"}), 3)
        self.assertEqual(retry_after_seconds({"retry-after": "3"}), 3)
        self.assertEqual(retry_after_seconds({"retry-after": "7200"}), 7200)
        self.assertEqual(retry_after_seconds({"retry-after": "999999"}), 86400)
        self.assertEqual(retry_after_seconds({"retry-after": "invalid"}), 0)

class ReliabilityDiagnosticsTest(DiagnosticsTest):
    def old_pair_report(self, proof="", active=(17890, 17891)):
        self.api.proxies.return_value.pop("Claude 出站", None)
        self.api.proxies.return_value.pop("Muse 出站", None)
        self.api.rules.return_value = [
            {"type": "RuleSet", "payload": "user", "proxy": "DIRECT"},
            {"type": "Match", "proxy": "🚀 节点选择"},
        ]
        with patch("diagnostics.legacy_upgrade_evidence", return_value=proof):
            return run_diagnostics(self.settings, controller=lambda _: self.api, log_path=self.log,
                                   port_open=active.__contains__, windows_proxy=lambda: {"enabled": False},
                                   now=self.now)

    def test_ambiguous_rules_show_only_aggregates_without_enabling_a_repair(self):
        client = Controller(self.settings)
        token = "not-in-report"
        def entry(host, path):
            return {"metadata": {"host": host, "sourceIP": "192.0.2.5", "process": token}, "chains": path}
        snapshot = {"connections": [
            entry("DAILY-cloudcode-pa.googleapis.com.", [token, "🚀 节点选择"]),
            entry("aicode.googleapis.com", [token, "🚀 节点选择"]),
            entry("api.openai.com", [token, "Codex 出站"]),
            entry("x.openai.com", [token, "🚀 节点选择"]),
            entry("private.deepseek.com", ["DIRECT"]),
            entry("notopenai.com", ["DIRECT"]), entry("api.openai.com.example", ["DIRECT"]),
            entry("deepseek.com", ["DIRECT", "🚀 节点选择"]),
            entry("api.openai.com", ["Unknown Group"]), entry("example.com", [token]),
            entry("api.openai.com", [None]), entry(None, ["DIRECT"]), None, [],
        ]}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(snapshot).encode()
        response._content_consumed = True
        self.api.active_route_counts = client.active_route_counts
        with patch.object(client, "request", return_value=response) as request:
            report = self.old_pair_report()
        request.assert_called_once_with("GET", "/connections", timeout=1.5, stream=True)
        notes = [i.detail for i in report.findings if i.code == "route.uncertain"]
        self.assertTrue(any("其他流量组 2 条" in note for note in notes))
        self.assertTrue(any("Codex 组 1 条、其他流量组 1 条" in note for note in notes))
        self.assertTrue(any("直连 1 条" in note for note in notes))
        self.assertIsNone(diagnostic_repair_plan(report))
        exported = report.summary() + json.dumps(diagnostic_export_payload(report, self.settings))
        for value in (token, "private.deepseek.com", "192.0.2.5", "x.openai.com"):
            self.assertNotIn(value, exported)

    def test_observation_is_optional_local_bounded_and_skipped_for_decidable_rules(self):
        self.api.active_route_counts = Mock()
        self.report()
        self.api.active_route_counts.assert_not_called()
        remote = Controller(replace(self.settings, api="http://example.org:9090"))
        with patch.object(remote, "request") as request:
            self.assertEqual(remote.active_route_counts({"codex": ("openai.com",)}), {})
            request.assert_not_called()
        client = Controller(self.settings)
        self.api.active_route_counts = client.active_route_counts
        for body in (b"invalid", b"[]", b'{"connections":[{}]}', b"x" * (2 * 1024 * 1024 + 1)):
            response = requests.Response()
            response.status_code = 200
            response._content = body
            response._content_consumed = True
            with patch.object(client, "request", return_value=response):
                report = self.old_pair_report()
            self.assertNotIn("现有连接中", report.summary())
            self.assertIn("route.uncertain", {f.code for f in report.findings})
        with patch.object(client, "request", side_effect=requests.Timeout("private failure")):
            report = self.old_pair_report("private-proof")
        self.assertTrue(report.legacy_upgrade)
        self.assertNotIn("private failure", report.summary())

    def test_diagnostics_recognize_only_a_proven_old_pair_and_omit_private_proof(self):
        report = self.old_pair_report("private-proof")
        self.assertTrue(any(f.code == "route.uncertain" for f in report.findings))
        self.assertEqual(report.ordered_findings[0].code, "route.legacy_pair")
        self.assertNotIn("route.unsupported", {f.code for f in report.findings})
        plan = diagnostic_repair_plan(report)
        self.assertEqual(plan.kind, "override")
        self.assertIn("旧双出站", plan.summary)
        self.assertIn("重启 FlClash", plan.detail)
        self.assertIsNone(diagnostic_repair_plan(replace(report, legacy_upgrade="")))
        self.assertNotIn("private-proof", report.summary() + repr(report))
        self.assertNotIn("private-proof", json.dumps(diagnostic_export_payload(report, self.settings)))
        self.api.switch.assert_not_called()
        for code in ("route.conflict", "route.read_error", "route.unsafe_terminal", "route.unsupported",
                     "route.result_stale", "route.incomplete", "route.repair_unchanged"):
            changed = replace(report, findings=report.findings + (Finding("blocked", "error", "", code=code),))
            self.assertIsNone(diagnostic_repair_plan(changed), code)

    def test_missing_groups_or_port_counts_do_not_prove_legacy_ownership(self):
        for proof, ports in (("", (17890, 17891)), ("proof", (17890, 17891, 17892)), ("proof", (17891,))):
            report = self.old_pair_report(proof, ports)
            self.assertFalse(report.legacy_upgrade)
            self.assertIn("route.unsupported", {f.code for f in report.findings})
            self.assertIsNone(diagnostic_repair_plan(report))
        self.api.proxies.return_value["Codex 出站"]["type"] = "URLTest"
        self.assertFalse(self.old_pair_report("proof").legacy_upgrade)

    def test_legacy_upgrade_discarded_when_live_selection_changes_while_checking(self):
        with patch("diagnostics.require_current_evidence", side_effect=ValueError("changed")):
            report = self.old_pair_report("proof")
        self.assertFalse(report.legacy_upgrade)
        self.assertFalse(report.evidence)
        self.assertEqual(report.findings[0].code, "route.result_stale")
        self.assertIsNone(diagnostic_repair_plan(report))

    def test_rate_limit_and_spend_cap_have_distinct_cooldowns(self):
        self.api.service_probe.side_effect = lambda *args, **kwargs: ServiceProbe(
            429, 10, {"retry-after-ms": "2500"}, {"error": {"details": {}}}
        )
        report = self.report()
        limited = next(item for item in report.findings if item.code == "service.rate_limit")
        self.assertEqual(limited.retry_after, 3)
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
            "route.incomplete": None,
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
                ), "fixture-evidence")
                plan = diagnostic_repair_plan(report)
                self.assertEqual(plan.kind if plan else None, expected)

    def test_rule_mode_repair_runs_once_and_rechecks_without_override(self):
        app = App.__new__(App)
        app.diagnostic_report = DiagnosticReport(datetime.now(), (
            Finding("运行模式", "warning", "全局模式", "settings", "runtime.mode_global"),
        ), "fixture-evidence")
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
                patch("main.require_current_evidence") as evidence, \
                patch("main.run_diagnostics", return_value=checked) as recheck, \
                patch("main.threading.Thread", ImmediateThread):
            app.repair_diagnostics()
            app.repair_diagnostics()
        confirm.assert_called_once()
        evidence.assert_called_once_with(controller.return_value, app.s, "fixture-evidence")
        controller.return_value.set_mode.assert_called_once_with("rule")
        recheck.assert_called_once_with(app.s, initial_pools={})
        app.configure_override.assert_not_called()
        self.assertEqual(app.events.put.call_args.args[0][0], "diagnostics_done")

    def test_override_repair_has_one_confirmation_and_no_duplicate_write(self):
        app = App.__new__(App)
        app.diagnostic_report = DiagnosticReport(datetime.now(), (
            Finding("国产模型直连规则", "warning", "待核验", "settings", "route.stale"),
        ), "fixture-evidence")
        app.diagnostic_busy = False
        app.diagnostic_repairing = False
        app.diagnostic_waiting = False
        app.override_cancel = None
        app.root = Mock()
        app._set_diagnostic_selection_enabled = Mock()
        app.configure_override = Mock(side_effect=lambda **_: setattr(app, "override_cancel", object()))
        with patch("main.messagebox.askyesno", return_value=True) as confirm:
            app.repair_diagnostics()
            app.repair_diagnostics()
        confirm.assert_called_once()
        app.configure_override.assert_called_once_with(confirmed=True, repair_evidence="fixture-evidence")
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
        self.app.connection_stale = False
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
        switch._cancel_job = Mock()
        switch._to = Mock()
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
    def test_contour_assets_have_alpha_antialiasing_at_five_device_scales(self):
        import surface_art as art
        for zoom in (1., 1.25, 1.5, 1.75, 2.):
            w, h, r = round(220*zoom), round(46*zoom), round(17*zoom)
            surface = art.round_rect(w, h, r, "#789abc", "#123456", 1)
            alpha = surface.getchannel("A")
            self.assertEqual(alpha.getpixel((w//2, h//2)), 255)
            self.assertLess(alpha.getpixel((0, 0)), 8)
            self.assertGreater(len(alpha.crop((0, 0, r, r)).getcolors(256)), 8)
            self.assertEqual(alpha.crop((0, 0, r, r)).tobytes(),
                             art.corner(r, 1, "#789abc", "#123456", 0).getchannel("A").tobytes())
            for name in ("power", "google", "codex", "claude", "muse", "domestic", "other",
                         "home", "routes", "history", "watch", "check", "settings"):
                icon = art.icon(name, round(18*zoom), "#123456").getchannel("A")
                self.assertGreater(len(icon.getcolors(256)), 12, name)

    def test_history_graph_timeout_is_a_gap_and_never_a_zero_sample(self):
        import surface_art as art
        missing = art.sparkline(110, 40, (55, None, 55), 1., 100, 0, False,
                                "#3261cf", "#ffcccc", "#b30000")
        alpha = missing.getchannel("A")
        self.assertIsNone(alpha.crop((20, 0, 40, 40)).getbbox())
        self.assertIsNone(alpha.crop((70, 0, 90, 40)).getbbox())
        self.assertIsNotNone(alpha.crop((50, 28, 60, 40)).getbbox())
        self.assertIsNotNone(alpha.crop((0, 9, 12, 26)).getbbox())
        self.assertIsNotNone(alpha.crop((98, 9, 110, 26)).getbbox())

    def test_text_remains_readable_on_primary_and_secondary_surfaces(self):
        from ui_kit import THEMES
        def adjusted_luminance(color):
            channels = (int(color[i:i+2], 16)/255 for i in (1, 3, 5))
            linear = (v/12.92 if v <= .04045 else ((v+.055)/1.055)**2.4 for v in channels)
            return .05 + sum(v*c for v, c in zip(linear, (.2126, .7152, .0722), strict=True))
        for p in THEMES.values():
            for fg, bg in (("text", "card"), ("muted", "rail"), ("muted", "card_alt"), ("muted", "card"),
                           ("subtle", "card"), ("success", "card"), ("warn", "card"), ("danger", "card"),
                           ("primary_fg", "primary"), ("on_primary_container", "primary_container"),
                           ("active_badge_fg", "active_badge_bg")):
                a, b = sorted((adjusted_luminance(p[fg]), adjusted_luminance(p[bg])))
                self.assertGreaterEqual(b/a, 4.5, (p["name"], fg, bg))

    def test_filter_chip_rapid_changes_keep_one_animation_job(self):
        root = tk.Tk()
        # Tk interpreters must be finalized on the thread that created them.
        # Mocked animation callbacks can form cycles even after destroy().
        self.addCleanup(gc.collect)
        self.addCleanup(root.destroy)
        root.withdraw()
        chip = FilterChip(root, "DeepSeek")
        chip.winfo_viewable = Mock(return_value=True)
        chip.after = Mock(return_value="animation-job")
        chip.after_cancel = Mock()
        chip.set_animation_enabled(True)
        now = [1.]
        with patch("ui_kit.MotionClock._now", side_effect=lambda: now[0]):
            # A reversal before the first visible frame should cancel the
            # pending animation without scheduling a no-op return trip.
            chip.set_selected(True)
            chip.set_selected(False)
            self.assertEqual(chip.after_cancel.call_count, 1)
            self.assertEqual(chip.after.call_count, 1)
            self.assertFalse(chip._animating)
            self.assertIsNone(chip._animation_job)
            chip.after_cancel.reset_mock()
            chip.after.reset_mock()
            for _ in range(10):
                chip.set_selected(not chip._selected)
                now[0] += .017
                chip.after.call_args.args[1]()
                self.assertEqual(chip._animation_job, "animation-job")
                self.assertEqual(chip.label.cget("text").startswith("✓"), chip._selected)
        self.assertEqual(chip.after_cancel.call_count, 9)
        self.assertEqual(chip.after.call_count, 20)
        chip.set_animation_enabled(False)
        self.assertEqual(chip.after_cancel.call_count, 10)
        self.assertEqual(chip._current, chip._goal)
        chip.after.reset_mock()
        chip.set_selected(not chip._selected)
        chip.after.assert_not_called()
        self.assertIn("✓" if chip._selected else "DeepSeek", chip.label.cget("text"))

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
        self.assertEqual(grid.after.call_count, 1)
        grid.after_cancel.assert_not_called()
        self.assertEqual(grid._canvas_size, (799, 500))
        pending.pop("callback")()
        self.assertIsNone(grid._resize_job)
        self.assertEqual(grid._cols, 3)
        grid._schedule_redraw.assert_called_once_with()
        # The next frame must still be delivered while resizing continues.
        grid.canvas.winfo_width.return_value = 650
        grid._schedule_resize(SimpleNamespace(width=650, height=500))
        pending.pop("callback")()
        self.assertEqual(grid._cols, 2)
        self.assertEqual(grid._schedule_redraw.call_count, 2)


class OverrideRenderTest(unittest.TestCase):
    def test_custom_domains_all_injected(self):
        settings = replace(
            Settings(),
            domestic_domains=("custom.direct.test",),
            codex_domains=("custom.codex.test",),
            claude_domains=("custom.claude.test",),
            muse_domains=("custom.muse.test",),
        )
        script = override_script_text(settings)
        for domain in ("custom.direct.test", "custom.codex.test",
                       "custom.claude.test", "custom.muse.test"):
            self.assertIn(domain, script)
        self.assertNotIn("api.meta.ai", script)
        self.assertNotIn("claude.ai", script)
        self.assertNotIn("chatgpt.com", script)

    def test_marker_missing_rejected(self):
        source = (Path(__file__).with_name("installer") / SCRIPT_NAME).read_text(encoding="utf-8-sig")
        bad = source.replace("/* MONITOR_MUSE_START */", "/* MONITOR_MUSE_MISSING */", 1)
        with patch.object(Path, "read_text", return_value=bad):
            with self.assertRaises(ValueError):
                override_script_text(Settings())

    def test_marker_duplicate_rejected(self):
        source = (Path(__file__).with_name("installer") / SCRIPT_NAME).read_text(encoding="utf-8-sig")
        block = re.search(r"/\* MONITOR_MUSE_START \*/.*?/\* MONITOR_MUSE_END \*/",
                          source, flags=re.S).group(0)
        bad = source.replace(block, block + "\n" + block, 1)
        with patch.object(Path, "read_text", return_value=bad):
            with self.assertRaises(ValueError):
                override_script_text(Settings())


class VerifyLiveBindingTest(unittest.TestCase):
    def write_config(self, root, groups):
        listeners = []
        for name, _group, port in ROUTES:
            item = dict(name=name, port=port, type="http", listen="127.0.0.1")
            if name == "codex":
                item["rule"] = "codex-routing"
            else:
                item["proxy"] = groups[name]
            listeners.append(item)
        config = {"external-controller": "127.0.0.1:9090", "secret": "fixture",
                  "listeners": listeners}
        (root / "config.yaml").write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")

    def proxies(self, groups):
        data = {group: {"type": "Selector", "all": ["Test"], "now": "Test"}
                for group in groups.values()}
        data["Test"] = {"type": "Socks5"}
        return data

    def test_custom_bindings_matrix(self):
        bindings = {"google": "G", "codex": "C", "claude": "CL", "muse": "MU"}
        groups = {"antigravity": "G", "codex": "C", "claude": "CL", "muse": "MU"}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_config(root, groups)
            with patch("flclash_setup.Controller") as controller, \
                    patch("flclash_setup.port_listening", return_value=True):
                controller.return_value.proxies.return_value = self.proxies(groups)
                self.assertEqual(verify_live(root, bindings=bindings)[:2],
                                 ("http://127.0.0.1:9090", "fixture"))
                for name in LISTENER_SLOT:
                    with self.subTest(listener=name):
                        wrong = dict(groups)
                        wrong[name] = "Wrong"
                        self.write_config(root, wrong)
                        if name == "codex":
                            config = yaml.safe_load((root / "config.yaml").read_text(encoding="utf-8"))
                            for item in config["listeners"]:
                                if item["name"] == "codex":
                                    item["rule"] = "wrong-routing"
                            (root / "config.yaml").write_text(
                                yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
                        with self.assertRaises(SetupError):
                            verify_live(root, bindings=bindings)
                self.write_config(root, groups)
                with self.assertRaises(SetupError):
                    verify_live(root, bindings={**bindings, "claude": ""})

    def test_misordered_codex_subrules_fail_before_controller_call(self):
        settings = Settings()
        groups = {name: group for name, group, _port in ROUTES}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_config(root, groups)
            path = root / "config.yaml"
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
            config["external-controller"] = "127.0.0.1:9123"
            config["sub-rules"] = {"codex-routing": ["MATCH,DIRECT", "MATCH,Codex 出站"]}
            path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
            with patch("flclash_setup.Controller") as api, patch("flclash_setup.port_listening", return_value=True):
                with self.assertRaisesRegex(SetupError, "分流顺序"):
                    verify_live(root, settings=settings)
                api.assert_not_called()
                config["sub-rules"]["codex-routing"] = [
                    *(f"DOMAIN-SUFFIX,{domain},DIRECT" for domain in settings.domestic_domains),
                    *(f"DOMAIN-SUFFIX,{domain},Codex 出站" for domain in settings.codex_domains),
                    "GEOSITE,google,Antigravity 出站", "MATCH,Codex 出站",
                ]
                path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
                api.return_value.proxies.return_value = self.proxies(groups)
                self.assertEqual(verify_live(root, settings=settings)[0], "http://127.0.0.1:9123")

    def test_default_bindings_pass(self):
        groups = {name: group for name, group, _port in ROUTES}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.write_config(root, groups)
            with patch("flclash_setup.Controller") as controller, \
                    patch("flclash_setup.port_listening", return_value=True):
                controller.return_value.proxies.return_value = self.proxies(groups)
                self.assertEqual(verify_live(root)[:2], ("http://127.0.0.1:9090", "fixture"))


class ConfigWriteGuardTest(unittest.TestCase):
    def test_corrupted_config_preserves_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            backup = path.with_suffix(".backup.json")
            path.write_text("{bad", encoding="utf-8")
            backup.write_text('{"old": true}', encoding="utf-8")
            before, backup_before = path.read_bytes(), backup.read_bytes()
            with self.assertRaisesRegex(ValueError, "config.backup.json"):
                write_config_json(path, Settings())
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(backup.read_bytes(), backup_before)

    def test_success_backs_up_old_parseable(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            old = '{"group": "Old", "future_option": {"v": 1}}'
            path.write_text(old, encoding="utf-8")
            write_config_json(path, Settings(group="New", extra={"future_option": {"v": 1}}))
            self.assertEqual(path.with_suffix(".backup.json").read_text(encoding="utf-8"), old)
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["group"], "New")
            self.assertEqual(raw["future_option"], {"v": 1})


class CooldownTest(unittest.TestCase):
    def test_normalize_prunes_expired_and_orphan(self):
        raw = {"claude": 1001, "claude:kind": "rate_limit",
               "muse": 999, "muse:kind": "spend_cap",
               "orphan:kind": "rate_limit", "bad": "x"}
        self.assertEqual(normalize_cooldowns(raw, now=1000),
                         {"claude": 1001, "claude:kind": "rate_limit"})

    def test_validated_rejects_invalid_cooldown(self):
        for value in ("x", None, True, -1, math.nan, math.inf):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validated(Settings(route_cooldowns={"claude": value}))
        with self.assertRaises(ValueError):
            validated(Settings(route_cooldowns={"claude:kind": "unknown"}))

    def test_load_sanitizes_derived_cooldowns(self):
        settings = load_settings({"route_cooldowns": {
            "claude": "x", "muse": time.time() + 60, "muse:kind": "spend_cap",
        }})
        self.assertNotIn("claude", settings.route_cooldowns)
        self.assertIn("muse", settings.route_cooldowns)
        self.assertEqual(route_cooldown_remaining(
            Settings(route_cooldowns={"claude": "x"}), "claude"), 0)

    def diagnostic_app(self, cooldowns):
        app = App.__new__(App)
        app.s = Settings(route_cooldowns=cooldowns)
        app.save = Mock()
        app.diagnostic_title = Mock()
        app.diagnostic_copy_btn = Mock()
        app.diagnostic_export_btn = Mock()
        app.diagnostic_next_btn = Mock()
        app.diagnostic_repair_btn = Mock()
        app.diagnostic_text = Mock()
        app.diagnostic_busy = False
        app.diagnostic_repairing = False
        return app

    def test_show_diagnostics_only_extends_cooldown(self):
        report = DiagnosticReport(datetime.now(), (
            Finding("Claude", "warning", "limited", "claude", "service.rate_limit",
                    retry_after=60, cooldown_kind="rate_limit"),
        ))
        app = self.diagnostic_app({"claude": time.time() + 300, "claude:kind": "spend_cap"})
        app.show_diagnostics(report)
        app.save.assert_not_called()
        app = self.diagnostic_app({"claude": time.time() + 10, "claude:kind": "rate_limit"})
        app.show_diagnostics(report)
        app.save.assert_called_once()
        saved = app.save.call_args.kwargs["route_cooldowns"]
        self.assertGreater(saved["claude"], time.time() + 50)


class ReliabilityProbeTest(unittest.TestCase):
    def test_reliability_paused_only_current(self):
        settings = Settings(
            group="Claude 出站",
            route_bindings={"claude": "Claude 出站"},
            group_policies={"Claude 出站": {"monitor_enabled": True,
                                            "auto_switch_enabled": False,
                                            "regions": ["其他"]}},
        )
        s = settings_for_group(settings, "Claude 出站")
        proxies = {"Claude 出站": {"type": "Selector", "all": ["A", "B"], "now": "A"},
                   "A": {"type": "Vmess"}, "B": {"type": "Vmess"}}
        calls = []
        api = SimpleNamespace(s=s, delay=lambda node: calls.append(node) or None,
                              switch=Mock(), proxies=Mock())
        check(api, proxies, lambda: True, lambda message: None,
              probe_all=False, allow_switch=True)
        self.assertEqual(calls, ["A", "A"])
        api.switch.assert_not_called()

    def test_normal_measure_still_probes_pool(self):
        settings = Settings(
            group="其他组",
            route_bindings={"other": "其他组"},
            group_policies={"其他组": {"monitor_enabled": True,
                                       "auto_switch_enabled": True,
                                       "regions": ["其他"]}},
        )
        s = settings_for_group(settings, "其他组")
        proxies = {"其他组": {"type": "Selector", "all": ["A", "B"], "now": "A"},
                   "A": {"type": "Vmess"}, "B": {"type": "Vmess"}}
        calls = []
        api = SimpleNamespace(s=s, delay=lambda node: calls.append(node) or None,
                              switch=Mock(), proxies=Mock())
        check(api, proxies, lambda: True, lambda message: None,
              probe_all=False, allow_switch=False)
        self.assertEqual(calls, ["A", "A", "B"])
        api.switch.assert_not_called()


class NodeOverrideTest(unittest.TestCase):
    def run_node(self, script, config):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        code = (
            "const fs=require('fs');"
            "const source=fs.readFileSync(0,'utf8');"
            "const main=new Function(source+'; return main;')();"
            "const config=JSON.parse(process.argv[process.argv.length-1]);"
            "process.stdout.write(JSON.stringify(main(config)));"
        )
        proc = subprocess.run(
            [node, "-e", code, json.dumps(config, ensure_ascii=False)],
            input=script, capture_output=True, text=True, encoding="utf-8", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def base_config(self):
        return {
            "proxies": [{"name": "N1"}],
            "proxy-providers": {"provider": {}},
            "proxy-groups": [{"name": "User Group", "type": "select", "proxies": ["N1"]},
                             {"name": "🚀 节点选择", "type": "select", "proxies": ["N1"]}],
            "rules": ["DOMAIN-SUFFIX,example.com,User Group", "MATCH,User Group"],
            "listeners": [{"name": "user", "port": 7890, "type": "http"}],
            "sub-rules": {},
        }

    def test_application_override_precedence_repeatability_and_listener_isolation(self):
        from app_rules import Registry
        app = Registry.new(52)
        template = override_script_text(Settings())
        script = app.enable(template, "off")
        config = self.base_config()
        config["rule-providers"] = {"external": {"type": "inline", "behavior": "domain", "payload": ["a.com"]}}
        regular = self.run_node(template, config)
        result = self.run_node(script, config)
        self.assertEqual(result, self.run_node(script, result))
        self.assertEqual(result["listeners"], regular["listeners"])
        self.assertEqual(result["sub-rules"]["codex-routing"], regular["sub-rules"]["codex-routing"])
        self.assertEqual(result["proxy-groups"], regular["proxy-groups"])
        self.assertEqual(len(result["rule-providers"]), 13)
        self.assertEqual(result["rule-providers"]["external"], config["rule-providers"]["external"])
        self.assertEqual(regular["rule-providers"], config["rule-providers"])
        rules = result["rules"]
        direct = rules.index("DOMAIN-SUFFIX,api.minimax.cn,DIRECT")
        chat = rules.index("DOMAIN-SUFFIX,chatgpt.com,Codex 出站")
        codex = rules.index("PROCESS-NAME,codex.exe,Codex 出站")
        sub = rules.index("DOMAIN-SUFFIX,example.com,User Group")
        targets = Settings().route_bindings
        for name, first, slot in app.groups():
            index = rules.index("RULE-SET," + name + "," + targets.get(slot, "DIRECT"))
            self.assertTrue(direct < index < chat if first else codex < index < sub)
            self.assertEqual(result["rule-providers"][name], {
                "type": "file", "behavior": "classical", "format": "text", "path": app.paths()[name],
            })

    def test_application_rule_provider_collision_and_disappeared_target_never_replace_user_data(self):
        from app_rules import Registry
        app = Registry.new(15)
        script = app.enable(override_script_text(Settings()), "missing")
        config = self.base_config()
        foreign = next(app.groups())[0]
        config["rule-providers"] = {foreign: {"type": "http", "url": "https://proxy.invalid/"}}
        result = self.run_node(script, config)
        self.assertEqual(result["rule-providers"], config["rule-providers"])
        self.assertFalse(any("FMApp-" in r for r in result["rules"]))
        config = self.base_config()
        config["proxy-groups"] = config["proxy-groups"][:1]
        result = self.run_node(script, config)
        self.assertFalse(any("FMApp-" in r for r in result["rules"]))
        self.assertIn("MATCH,User Group", result["rules"])

    def test_existing_selector_options_and_filters_survive_repeated_application(self):
        config = self.base_config()
        saved = {"name": "Claude 出站", "type": "select", "use": ["provider"], "filter": "JP",
                 "exclude-filter": "experimental", "icon": "local.png"}
        config["proxy-groups"].append(saved)
        script = override_script_text(Settings())
        first = self.run_node(script, config)
        self.assertEqual([g for g in first["proxy-groups"] if g["name"] == saved["name"]], [saved])
        self.assertEqual(self.run_node(script, first), first)

    def test_custom_listener_and_group_collisions_preserve_the_whole_input(self):
        script = override_script_text(Settings())
        for section, collision in (
            ("listeners", {"name": "claude", "port": 18888, "type": "http"}),
            ("listeners", {"name": "custom", "port": "17893", "type": "http"}),
            ("proxy-groups", {"name": "Codex 出站", "type": "url-test"}),
            ("proxies", {"name": "Muse 出站"}),
        ):
            config = self.base_config()
            config[section].append(collision)
            self.assertEqual(self.run_node(script, config), config)
        config = self.base_config()
        config["mixed-port"] = 17891
        self.assertEqual(self.run_node(script, config), config)

    def test_unrelated_listener_with_stale_marker_is_not_replaced(self):
        script = override_script_text(Settings())
        for patch_fields in ({"proxy": "User Group"}, {"authentication": ["fixture"]}, {"allow-lan": True}):
            config = self.run_node(script, self.base_config())
            next(item for item in config["listeners"] if item["name"] == "claude").update(patch_fields)
            self.assertEqual(self.run_node(script, config), config)

    def test_missing_other_binding_preserves_fallback_when_subscription_drops_group(self):
        config = self.base_config()
        config["rules"][-1] = "MATCH,User Group"
        config["proxy-groups"] = [group for group in config["proxy-groups"] if group["name"] == "User Group"]
        script = override_script_text(Settings())
        for fallback in ("MATCH,User Group", None):
            if fallback is None:
                config["rules"].pop()
            out = self.run_node(script, config)
            self.assertEqual([s for s in out["rules"] if s.startswith("MATCH,")], [fallback] if fallback else [])
            self.assertIn("codex-routing", out["sub-rules"])
            self.assertEqual(self.run_node(script, out), out)

    def test_missing_other_binding_accepts_only_direct_or_an_existing_supported_group(self):
        basic = Settings()
        for kind in ("select", "url-test", "fallback", "load-balance", "relay", "DIRECT"):
            config = self.base_config()
            target = "DIRECT" if kind == "DIRECT" else "保留 原组"
            if kind != "DIRECT":
                config["proxy-groups"].append({"name": target, "type": kind, "proxies": ["N1"]})
            config["rules"][-1] = "MATCH,User Group"
            settings = replace(basic, route_bindings={**basic.route_bindings, "other": target})
            result = self.run_node(override_script_text(settings), config)
            self.assertEqual(result["rules"][-1], "MATCH," + ("User Group" if kind == "relay" else target))
            self.assertEqual(result["proxy-groups"][:len(config["proxy-groups"])], config["proxy-groups"])

    def test_previous_override_can_mutate_input_without_returning_it(self):
        from flclash_setup import merged_script
        source = merged_script(1, "script", 11, "function main(config) { config.mine = 42; }",
                               override_script_text(Settings()))
        output = self.run_node(source, self.base_config())
        self.assertEqual(output["mine"], 42)
        self.assertIn("codex-routing", output["sub-rules"])

    def test_custom_rules_order_and_user_group(self):
        settings = replace(
            Settings(),
            route_bindings={"google": "G", "codex": "C", "claude": "CL",
                            "muse": "MU", "other": "O"},
            domestic_domains=("direct.test",),
            codex_domains=("codex.test",),
            claude_domains=("claude.test",),
            muse_domains=("muse.test",),
        )
        config = self.base_config()
        config["proxy-groups"].append({"name": "O", "type": "select", "proxies": ["N1"]})
        out = self.run_node(override_script_text(settings), config)
        rules = out["rules"]
        self.assertIn("DOMAIN-SUFFIX,muse.test,MU", rules)
        self.assertIn("DOMAIN-SUFFIX,claude.test,CL", rules)
        self.assertIn("DOMAIN-SUFFIX,direct.test,DIRECT", rules)
        self.assertIn("GEOSITE,google,G", rules)
        self.assertIn("MATCH,O", rules)
        self.assertFalse(any("DOMAIN-KEYWORD,google" in rule for rule in rules))
        self.assertFalse(any("cc-switch.exe" in rule for rule in rules))
        self.assertLess(rules.index("DOMAIN-SUFFIX,muse.test,MU"),
                        rules.index("GEOSITE,google,G"))
        self.assertLess(rules.index("DOMAIN-SUFFIX,claude.test,CL"),
                        rules.index("GEOSITE,google,G"))
        self.assertIn("User Group", [group["name"] for group in out["proxy-groups"]])
        self.assertIn("DOMAIN-SUFFIX,example.com,User Group", rules)
        for listener in out["listeners"]:
            if listener["name"] in {"antigravity", "codex", "claude", "muse"}:
                self.assertIs(listener.get("allow-lan"), False)
        codex_sub = out["sub-rules"]["codex-routing"]
        self.assertLess(codex_sub.index("DOMAIN-SUFFIX,codex.test,C"),
                        codex_sub.index("GEOSITE,google,G"))

    def test_idempotent_and_removed_domain_cleanup(self):
        first = replace(Settings(), domestic_domains=("old.direct.test",))
        second = replace(Settings(), domestic_domains=("new.direct.test",))
        config = self.base_config()
        out1 = self.run_node(override_script_text(first), config)
        out2 = self.run_node(override_script_text(second), out1)
        out3 = self.run_node(override_script_text(second), out2)
        self.assertEqual(out2, out3)
        self.assertIn("DOMAIN-SUFFIX,new.direct.test,DIRECT", out2["rules"])
        self.assertNotIn("DOMAIN-SUFFIX,old.direct.test,DIRECT", out2["rules"])
        self.assertIn("User Group", [group["name"] for group in out2["proxy-groups"]])

    def test_user_rules_with_different_target_preserved(self):
        config = self.base_config()
        user_rules = [
            "DOMAIN-KEYWORD,google,User Group",
            "PROCESS-NAME,cc-switch.exe,User Group",
            "DOMAIN-SUFFIX,deepseek.com,User Group",
        ]
        config["rules"] = user_rules + config["rules"]
        out = self.run_node(override_script_text(Settings()), config)
        for rule in user_rules:
            self.assertIn(rule, out["rules"])


class QualityCompatibilityTest(unittest.TestCase):
    def test_grade_alias(self):
        for score in (0, 54, 55, 69, 70, 84, 85, 100):
            self.assertEqual(quality_grade(score), grade_for_score(score))

    def test_adapter_matches_robust_score(self):
        samples = [100, 100, 100, 100, 100]
        converted = [{"status": "success", "delay": value, "time": 0} for value in samples]
        adapter = quality_score(samples, 1500)
        robust = robust_quality_score(converted, 1500)
        for key in ("score", "grade", "count"):
            self.assertEqual(adapter[key], robust[key])

    def test_light_samples_not_persisted(self):
        app = App.__new__(App)
        app.quality_store = Mock()
        app.record_quality_values("G", {"N": 100}, source="light")
        app.quality_store.record.assert_not_called()

    def test_corrupt_history_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "quality_history.json"
            path.write_text("{bad", encoding="utf-8")
            store = QualityStore(path).load()
            self.assertEqual(store.data, {})
            self.assertFalse(path.exists())
            self.assertTrue(list(Path(folder).glob("quality_history.json.corrupt-*")))
            self.assertIn("损坏副本", store.load_warning)


class RepairWhitelistTest(unittest.TestCase):
    def test_non_repairable_codes(self):
        for code in ("service.permission", "service.rate_limit", "service.spend_limit",
                     "service.transient", "route.read_error", "runtime.capture_disabled"):
            with self.subTest(code=code):
                report = DiagnosticReport(datetime.now(), (
                    Finding("item", "warning", "detail", "claude", code),
                ), "fixture-evidence")
                self.assertIsNone(diagnostic_repair_plan(report))

    def test_repairable_codes(self):
        report = DiagnosticReport(datetime.now(), (
            Finding("item", "error", "detail", "settings", "route.mismatch"),
        ), "fixture-evidence")
        self.assertEqual(diagnostic_repair_plan(report).kind, "override")
        report = DiagnosticReport(datetime.now(), (
            Finding("item", "warning", "detail", "settings", "runtime.mode_global"),
        ), "fixture-evidence")
        self.assertEqual(diagnostic_repair_plan(report).kind, "rule_mode")


class DocumentationConsistencyTest(unittest.TestCase):
    def test_instructions_match_visible_controls_and_scope(self):
        for name in ("README.md", "installer/使用说明.md"):
            text = (Path(__file__).parent / name).read_text("utf-8-sig")
            for label in ("自动切换总开关", "本组自动切换", "定时测速", "稳定优先", "超限切换",
                          "TUN 严格路由（可选）", "关（推断）", "只查分流", "一键开启保护", "重新检测", "撤销",
                          "代理订阅", "策略组", "测试连接", "应用分流", "核验 30 秒", "检查应用分流",
                          "定位当前", "恢复筛选", "本组巡检", "完整自查", "自查与修复",
                          "一键修复", "修复并复测", "修复直连", "修复分流", "核对直连规则…",
                          "api.minimax.cn", "api.minimax.io", "重评节点", "重试更新", "刷新显示",
                          "修复连接", "恢复设置…", "重启 FlClash",
                          "待加入", "撤销勾选", "应用多订阅到 FlClash", "临时单独使用", "恢复之前组合",
                          "仅本次切换", "复制这条", "跟随最新",
                          "测试已选模型", "重新测速", "国产测速",
                          "仅启动时选点", "只勾选美国", "日常换点", "最多发起一次", "地区按节点名称识别"):
                self.assertIn(label, text, (name, label))
            for obsolete in ("「补齐 MiniMax", "「连接与设置」", "「线路与托管」", "「自动执行」", "「测试并刷新」",
                             "「还原当前订阅覆写」", "「一键修复并复查」", "「稳住 IP」"):
                self.assertNotIn(obsolete, text, (name, obsolete))

    def test_six_routes_and_central_config(self):
        readme = Path(__file__).with_name("README.md").read_text(encoding="utf-8")
        guide = (Path(__file__).with_name("installer") / "使用说明.md").read_text(encoding="utf-8")
        self.assertIn("六个去向", readme)
        self.assertIn("六个去向", guide)
        self.assertNotIn("五个代理去向", readme)
        self.assertNotIn("四个去向", guide)
        self.assertIn(r"%APPDATA%\FlClashMonitor", guide)
        self.assertNotIn(r"%LOCALAPPDATA%\FlClashMonitor\config.json", guide)


class CharacterizationTest(unittest.TestCase):
    def test_config_migration_idempotent(self):
        settings = Settings(group="G", extra={"future_option": {"x": 1}},
                            route_cooldowns={"claude": time.time() + 60,
                                             "claude:kind": "rate_limit"})
        raw = asdict(settings)
        extra = raw.pop("extra")
        raw = {**extra, **raw}
        first = load_settings(raw)
        second = load_settings(asdict(first))
        self.assertEqual(first, second)
        self.assertEqual(second.extra["future_option"], {"x": 1})

    def test_config_random_mutations_never_crash(self):
        rng = random.Random(20261212)
        base = asdict(Settings())
        values = [None, "x", 123, -1, True, [], {}, math.nan, math.inf, "  "]
        for _ in range(200):
            raw = dict(base)
            key = rng.choice(list(raw))
            action = rng.randrange(3)
            if action == 0:
                raw[key] = rng.choice(values)
            elif action == 1:
                del raw[key]
            else:
                raw[key] = rng.choice(values)
                raw["unknown_nested"] = {"a": [1, {"b": rng.choice(values)}]}
            try:
                settings = load_settings(raw)
            except (ValueError, TypeError):
                continue
            self.assertIsInstance(settings, Settings)

    def test_override_render_deterministic(self):
        self.assertEqual(override_script_text(Settings()), override_script_text(Settings()))
        custom = replace(Settings(), muse_domains=("muse.test",), claude_domains=("claude.test"))
        self.assertEqual(override_script_text(custom), override_script_text(custom))

    def test_extra_cannot_override_known_fields(self):
        settings = load_settings({
            "api": "http://127.0.0.1:9090",
            "extra": {"api": "http://evil.example", "update_repo": "evil/repo"},
        })
        self.assertEqual(settings.api, "http://127.0.0.1:9090")
        self.assertEqual(settings.extra["api"], "http://evil.example")


class UpdateGuardTest(unittest.TestCase):
    def test_asset_name_whitelist(self):
        self.assertEqual(safe_asset_name("FlClashMonitor-Setup-v3.0.0.exe"),
                         "FlClashMonitor-Setup-v3.0.0.exe")
        for name in ("../x.exe", "x/y.exe", "x.exe;rm", "x.txt", "a" * 101, "..exe",
                     "CON.exe", "nul.EXE", "COM1.exe", "a.exe\n", "a.exe ", "a\x00.exe"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    safe_asset_name(name)

    def test_download_dest_within_tmp(self):
        with tempfile.TemporaryDirectory() as folder:
            dest = download_dest(folder, "setup.exe")
            self.assertEqual(dest.parent, Path(folder).resolve())
            self.assertEqual(dest.suffix, ".exe")

    def test_url_whitelist(self):
        for url in ("https://github.com/o/r/releases/download/v1/a.exe",
                    "https://objects.githubusercontent.com/github-production/a.exe",
                    "https://GITHUB.COM/o/r/releases/download/v1/a.exe"):
            self.assertEqual(validate_download_url(url), url)
        for url in ("http://github.com/a.exe", "https://evil.com/a.exe",
                    "https://user@github.com/a.exe", "https://github.com.evil.com/a.exe",
                    "https://github.com:8443/a.exe", "https://github.com\n.evil/a.exe",
                    "https://github.com\\@evil/a.exe", "https://@github.com/a.exe",
                    "https://github.com./a.exe", "https://github.com/o/%2e%2e/a.exe"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_download_url(url)

    def test_digest_verify(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.exe"
            path.write_bytes(b"payload")
            digest = sha256_file(path)
            self.assertEqual(verify_file_digest(path, "sha256:" + digest), digest)
            self.assertEqual(verify_file_digest(path, digest.upper()), digest)
            with self.assertRaises(ValueError):
                verify_file_digest(path, "0" * 64)

    def test_upgrade_script_parameterized(self):
        script = upgrade_script_text()
        self.assertIn("param([int]$PidToWait, [string]$Installer, [string]$Target, [string]$ExpectedSha256, [string]$OriginalSha256, [string]$StatePath, [string]$Generation, [string]$Tag)", script)
        self.assertIn("Write-UpgradeState", script)
        self.assertIn("Copy-Item -LiteralPath $Installer -Destination $TempFile", script)
        self.assertIn("Security.Cryptography.SHA256", script)
        self.assertLess(script.index("Test-MonitorBinary $TempFile $ExpectedSha256"),
                        script.index("[System.IO.File]::Replace"))
        self.assertNotIn("Copy-Item -LiteralPath $Installer -Destination $Target", script)
        self.assertNotIn("'{", script)

    def test_download_update_verifies_digest(self):
        from monitor import download_update
        response = SimpleNamespace(
            status_code=200, headers={}, close=lambda: None,
            iter_content=lambda chunk_size: [b"payload"],
        )
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "a.exe"
            digest = hashlib.sha256(b"payload").hexdigest()
            with patch("monitor._github_get", return_value=response):
                download_update("https://github.com/o/r/a.exe", dest, expected_digest=digest)
            self.assertEqual(dest.read_bytes(), b"payload")
            with patch("monitor._github_get", return_value=response):
                with self.assertRaises(ValueError):
                    download_update("https://github.com/o/r/a.exe", dest, expected_digest="0" * 64)
            self.assertFalse(dest.with_suffix(".exe.part").exists())

    def test_download_requires_digest(self):
        from monitor import download_update
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                download_update("https://github.com/o/r/a.exe", Path(folder) / "a.exe")

    def test_download_size_mismatch_rejected(self):
        from monitor import download_update
        response = SimpleNamespace(status_code=200, headers={}, close=lambda: None,
                                   iter_content=lambda chunk_size: [b"payload"])
        digest = hashlib.sha256(b"payload").hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            with patch("monitor._github_get", return_value=response):
                with self.assertRaises(ValueError):
                    download_update("https://github.com/o/r/a.exe", Path(folder) / "a.exe",
                                    expected_digest=digest, expected_size=999)

    def test_download_redirect_revalidated(self):
        from monitor import download_update
        digest = hashlib.sha256(b"payload").hexdigest()
        redirect = SimpleNamespace(status_code=302, headers={"Location": "http://evil/a.exe"},
                                   close=lambda: None)
        with tempfile.TemporaryDirectory() as folder:
            with patch("monitor._github_get", return_value=redirect) as getter:
                with self.assertRaises(ValueError):
                    download_update("https://github.com/o/r/a.exe", Path(folder) / "a.exe",
                                    expected_digest=digest)
                self.assertEqual(getter.call_count, 1)
        ok_redirect = SimpleNamespace(
            status_code=302,
            headers={"Location": "https://objects.githubusercontent.com/github-production/a.exe"},
            close=lambda: None,
        )
        final = SimpleNamespace(status_code=200, headers={}, close=lambda: None,
                                iter_content=lambda chunk_size: [b"payload"])
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "a.exe"
            with patch("monitor._github_get", side_effect=[ok_redirect, final]):
                download_update("https://github.com/o/r/a.exe", dest, expected_digest=digest)
            self.assertEqual(dest.read_bytes(), b"payload")


class BackupRestoreTest(unittest.TestCase):
    def make_app(self):
        app = App.__new__(App)
        app.root = Mock()
        app.s = Settings(group="Old")
        app.commit_form = Mock(return_value=True)
        app.refresh_route_settings = Mock()
        app.render = Mock()
        app.display = Mock()

        def save(**updates):
            app.s = replace(app.s, **updates)
            return True

        app.save = Mock(side_effect=save)
        return app

    def test_backup_and_restore_roundtrip(self):
        app = self.make_app()
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.json"
            backup = Path(folder) / "backup.json"
            write_config_json(backup, Settings(group="New", extra={"future": 1}))
            with patch("main.CONFIG", config), \
                    patch("main.filedialog.askopenfilename", return_value=str(backup)), \
                    patch("main.messagebox.askyesno", return_value=True):
                app.restore_config()
            self.assertEqual(app.s.group, "New")
            self.assertEqual(app.s.extra["future"], 1)
            self.assertTrue(list(Path(folder).glob("config.pre-restore-*.json")))

    def test_backup_writes_parseable_config(self):
        app = self.make_app()
        with tempfile.TemporaryDirectory() as folder:
            backup = Path(folder) / "backup.json"
            with patch("main.filedialog.asksaveasfilename", return_value=str(backup)):
                app.backup_config()
            self.assertEqual(load_settings(json.loads(backup.read_text(encoding="utf-8"))).group,
                             "Old")

    def test_restore_preserves_user_deletions(self):
        app = self.make_app()
        app.s = replace(app.s, domestic_domains=("deepseek.com",),
                        domestic_domain_exclusions=("kimi.com",))
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / "config.json"
            backup = Path(folder) / "backup.json"
            write_config_json(backup, Settings(group="New",
                                               domestic_domains=("deepseek.com", "kimi.com")))
            with patch("main.CONFIG", config), \
                    patch("main.filedialog.askopenfilename", return_value=str(backup)), \
                    patch("main.messagebox.askyesno", return_value=True):
                app.restore_config()
            self.assertNotIn("kimi.com", app.s.domestic_domains)
            self.assertIn("kimi.com", app.s.domestic_domain_exclusions)

    def test_restore_cancel_and_invalid_do_not_save(self):
        app = self.make_app()
        with tempfile.TemporaryDirectory() as folder:
            backup = Path(folder) / "backup.json"
            write_config_json(backup, Settings(group="New"))
            with patch("main.filedialog.askopenfilename", return_value=str(backup)), \
                    patch("main.messagebox.askyesno", return_value=False):
                app.restore_config()
            app.save.assert_not_called()
            backup.write_text("{bad", encoding="utf-8")
            with patch("main.filedialog.askopenfilename", return_value=str(backup)):
                app.restore_config()
            app.save.assert_not_called()


class LeakGuardTest(unittest.TestCase):
    def proxies(self):
        return {
            "Claude 出站": {"type": "Selector", "now": "日本 D", "all": ["日本 D"]},
            "Muse 出站": {"type": "Selector", "now": "日本 M", "all": ["日本 M"]},
            "Antigravity 出站": {"type": "Selector", "now": "日本 A", "all": ["日本 A"]},
            "Codex 出站": {"type": "Selector", "now": "日本 B", "all": ["日本 B"]},
            "日本 D": {"type": "Vless"}, "日本 M": {"type": "Vless"},
            "日本 A": {"type": "Vless"}, "日本 B": {"type": "Vless"},
            "DIRECT": {"type": "Direct"},
        }

    def test_resolve_terminal(self):
        proxies = self.proxies()
        self.assertEqual(resolve_terminal("Claude 出站", proxies), ("日本 D", "node"))
        proxies["Claude 出站"]["now"] = "DIRECT"
        self.assertEqual(resolve_terminal("Claude 出站", proxies), ("DIRECT", "direct"))
        proxies["Claude 出站"]["now"] = "REJECT"
        self.assertEqual(resolve_terminal("Claude 出站", proxies)[1], "blocked")
        proxies["Claude 出站"]["now"] = "Claude 出站"
        self.assertEqual(resolve_terminal("Claude 出站", proxies)[1], "loop")

    def test_audit_capture(self):
        runtime = {"tun": {"enable": True}, "ipv6": True, "dns": {"ipv6": True}}
        codes = {item.code for item in audit_capture(runtime)}
        self.assertIn("leak.tun_strict_route", codes)
        self.assertIn("leak.dns_hijack_udp", codes)
        self.assertIn("leak.dns_hijack_tcp", codes)
        self.assertIn("leak.ipv6_core", codes)
        self.assertIn("leak.ipv6_dns", codes)
        safe = {"tun": {"enable": True, "strict-route": True,
                        "dns-hijack": ["any:53", "tcp://any:53"]},
                "ipv6": False, "dns": {"ipv6": False}}
        self.assertEqual(audit_capture(safe), [])
        self.assertEqual(audit_capture({"tun": {"enable": False}}), [])

    def test_dns_wildcards_malformed_fields_and_manual_routes(self):
        for raw in (["any:53"], "any:53", [" udp://0.0.0.0:53 "], ["tcp://[::]:53"]):
            with self.subTest(raw=raw):
                items = audit_capture({"tun": {"enable": True, "strict-route": True, "dns-hijack": raw}})
                self.assertEqual([item.level for item in items], ["info"])
                self.assertFalse(items[0].action)
        for raw in ([], ["10.0.0.1:53"], ["any:5353"], [None], {}, 1, None):
            with self.subTest(raw=raw):
                items = audit_capture({"tun": {"enable": True, "auto-route": False, "dns-hijack": raw}})
                self.assertEqual(items[0].level, "info")
                self.assertEqual([item.level for item in items[1:]], ["warning", "warning"])
        self.assertEqual(audit_capture({"tun": {"enable": True, "strict-route": True,
                                               "dns-hijack": ["[::]:53", "tcp://0.0.0.0:53"]}}), [])

    def test_audit_match(self):
        proxies = self.proxies()
        rules = [{"type": "Match", "proxy": "DIRECT"}]
        self.assertEqual(audit_match(rules, proxies)[0].code, "leak.match_direct")
        rules = [{"type": "Match", "proxy": "Claude 出站"}]
        self.assertEqual(audit_match(rules, proxies), [])
        proxies["Claude 出站"]["now"] = "DIRECT"
        self.assertEqual(audit_match(rules, proxies)[0].code, "leak.match_direct")

    def test_audit_reliability(self):
        settings = Settings()
        proxies = self.proxies()
        self.assertEqual(audit_reliability(settings, proxies), [])
        proxies["Claude 出站"]["now"] = "DIRECT"
        codes = {item.code for item in audit_reliability(settings, proxies)}
        self.assertIn("leak.claude_direct", codes)
        proxies["Claude 出站"]["now"] = "日本 A"
        codes = {item.code for item in audit_reliability(settings, proxies)}
        self.assertIn("leak.claude_reused_google", codes)
        proxies["Claude 出站"]["now"] = "日本 D"
        proxies["日本 D"]["udp"] = False
        codes = {item.code for item in audit_reliability(settings, proxies)}
        self.assertIn("leak.claude_udp_hint", codes)

    def test_static_advisories_are_unverified(self):
        items = static_advisories()
        self.assertTrue(all(item.level == "info" for item in items))
        self.assertTrue(all(item.evidence_layer == "external" for item in items))

    def test_fingerprint_stable_and_sensitive(self):
        runtime = {"mode": "rule", "tun": {"enable": True}, "dns": {"ipv6": False}}
        rules = [{"type": "Match", "proxy": "G"}]
        first = fingerprint_config(runtime, rules)
        self.assertEqual(first, fingerprint_config(dict(runtime), list(rules)))
        self.assertNotEqual(first, fingerprint_config({**runtime, "ipv6": True}, rules))
        self.assertNotEqual(first, fingerprint_config(runtime, [{"type": "Match", "proxy": "DIRECT"}]))


class EgressProbeTest(unittest.TestCase):
    def fake_session(self, ip="1.1.1.1"):
        session = Mock()
        session.get.return_value = Mock(status_code=200, headers={})
        session.get.return_value.iter_content.return_value = [b'{"ip":"' + ip.encode() + b'"}']
        return session

    def test_probe_returns_fingerprint_not_ip(self):
        session = self.fake_session()
        result = probe_egress(17892, session_factory=lambda: session)
        self.assertEqual(len(result), 16)
        self.assertNotIn("1.1.1.1", result)
        kwargs = session.get.call_args.kwargs
        self.assertEqual(kwargs["proxies"]["https"], "http://127.0.0.1:17892")
        self.assertFalse(kwargs["allow_redirects"])

    def test_probe_discards_reserved_or_non_public_addresses(self):
        for ip in ("203.0.113.7", "192.168.1.1", "127.0.0.1", "100.64.0.1", "224.0.0.1", "::1"):
            session = self.fake_session(ip)
            self.assertIsNone(probe_egress(17892, session_factory=lambda current=session: current))

    def test_probe_failure_is_skipped(self):
        session = Mock()
        session.get.side_effect = requests.Timeout("timeout")
        self.assertIsNone(probe_egress(17892, session_factory=lambda: session))

    def test_probe_rejects_redirect_auth_rate_limit_and_bad_body(self):
        for status in (302, 401, 403, 429):
            session = Mock()
            session.get.return_value = Mock(status_code=status, headers={})
            self.assertIsNone(probe_egress(17892, session_factory=lambda current=session: current))
        session = Mock()
        session.get.return_value = Mock(status_code=200)
        session.get.return_value.iter_content.return_value = [b'{"ip":"not-an-ip"}']
        self.assertIsNone(probe_egress(17892, session_factory=lambda: session))
        session = Mock()
        session.get.return_value = Mock(status_code=200)
        session.get.return_value.iter_content.return_value = [b"x" * 1000] * 5
        self.assertIsNone(probe_egress(17892, session_factory=lambda: session))

    def test_probe_fingerprint_is_salted(self):
        session = self.fake_session()
        result = probe_egress(17892, session_factory=lambda: session)
        plain = hashlib.sha256(b"1.1.1.1").hexdigest()[:16]
        self.assertNotEqual(result, plain)

    def test_probe_meta_retry_and_headers(self):
        session = Mock()
        session.get.return_value = Mock(status_code=429, headers={"Retry-After": "120"})
        fingerprint, retry = probe_egress(17892, session_factory=lambda: session, return_meta=True)
        self.assertIsNone(fingerprint)
        self.assertEqual(retry, 120)
        session = self.fake_session()
        probe_egress(17892, session_factory=lambda: session)
        headers = session.get.call_args.kwargs["headers"]
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("Cookie", headers)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])

    def test_compare_egress(self):
        self.assertEqual(compare_egress({}, {})[0], "skipped")
        self.assertEqual(compare_egress({"claude": "a"}, {"claude": "b"})[0], "changed")
        self.assertEqual(compare_egress({"claude": "a", "muse": "a"}, {})[0], "same")
        self.assertEqual(compare_egress({"claude": "a"}, {})[0], "partial")


def load_tests(loader, tests, pattern):
    import test_app_routes
    import test_app_traffic
    import test_network_care
    import test_github_cli
    import test_observations
    import test_overview
    import test_regressions
    import test_recovery
    import test_startup_regions
    import test_desktop_views
    tests.addTests(loader.loadTestsFromModule(test_desktop_views))
    tests.addTests(loader.loadTestsFromModule(test_app_routes))
    tests.addTests(loader.loadTestsFromModule(test_app_traffic))
    tests.addTests(loader.loadTestsFromModule(test_network_care))
    tests.addTests(loader.loadTestsFromModule(test_github_cli))
    tests.addTests(loader.loadTestsFromModule(test_regressions))
    tests.addTests(loader.loadTestsFromModule(test_recovery))
    tests.addTests(loader.loadTestsFromModule(test_startup_regions))
    tests.addTests(loader.loadTestsFromModule(test_observations))
    tests.addTests(loader.loadTestsFromModule(test_overview))
    return tests


if __name__ == "__main__":
    unittest.main()


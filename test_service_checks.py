"""Pure controller snapshots for scoped diagnostics. No desktop, sockets or real log reads."""
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

import diagnostics as d
from monitor import ProbeScopeChanged, ProbeUnavailable, ServiceProbe, Settings
from service_evidence import merge_service_reports, merged_checks, report_checks


NOW = datetime(2026, 12, 27, 21, 53)
AT = NOW.timestamp()


def selector(*nodes):
    return dict(type="Selector", now=nodes[0], all=list(nodes))


class ServiceChecks(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(url="https://custom.invalid/secret", paused=True,
                                 domestic_domains=("deepseek.com", "minimax.cn", "xf-yun.com"),
                                 domestic_probe_domains=("minimax.cn", "xf-yun.com", "unused.invalid"),
                                 domestic_rules_verified=True, domestic_timeout_ms=6000)
        self.bindings = self.settings.route_bindings
        self.data = {"DIRECT": {"type": "Direct"}, "日本 A": {"type": "Vless"}, "日本 B": {"type": "Vless"}}
        for slot, group in self.bindings.items():
            if slot != "domestic":
                self.data[group] = selector("日本 A", "日本 B")
                self.settings.group_policies[group] = dict(probe_url="http://custom.invalid/",
                                                           monitor_enabled=False, pinned_node="日本 A")
        self.rules = [dict(type="DomainSuffix", payload=host, proxy=self.bindings[slot])
                      for slot in ("domestic", "codex", "claude", "muse")
                      for host in getattr(self.settings, slot + "_domains")]
        self.rules.extend([dict(type="GeoSite", payload="google", proxy=self.bindings["google"]),
                           dict(type="Match", proxy=self.bindings["other"])])
        self.api = Mock(spec=["configs", "rules", "proxies", "delay", "service_probe", "switch",
                              "independent_controller", "owner"])
        self.api.configs.return_value = {"mode": "rule"}
        self.api.rules.return_value = self.rules
        self.api.proxies.return_value = self.data
        self.api.delay.return_value = 35
        self.api.service_probe.return_value = ServiceProbe(200, 30, {}, {}, "controller")
        self.log = Mock()
        self.log.open.side_effect = FileNotFoundError
        self.proxy = Mock(return_value={})
        self.port = Mock(return_value=True)

    def scan(self, slot="", **options):
        report = d.run_diagnostics(self.settings, service_slot=slot, controller=lambda _: self.api,
                                   windows_proxy=self.proxy, port_open=self.port, log_path=self.log,
                                   now=NOW, **options)
        self.api.switch.assert_not_called()
        return report

    def test_manual_google_skips_generic_and_uses_current_nested_leaf(self):
        self.data[self.bindings["google"]] = selector("子组")
        self.data["子组"] = selector("日本 B")
        report = self.scan("google")
        self.api.delay.assert_called_once_with("日本 B", url="https://daily-cloudcode-pa.googleapis.com/",
                                               expected="404", timeout_ms=4000)
        self.api.service_probe.assert_not_called()
        self.proxy.assert_not_called()
        self.port.assert_not_called()
        self.log.open.assert_called_once()
        self.assertEqual(report.service_slot, "google")
        self.assertIn("Antigravity", report_checks(report, AT)["google"].entry)
        self.assertEqual(report.expired().service_slot, "google")
        self.assertIn("入口检查", d.diagnostic_share_summary(report, self.settings))
        self.assertIsNone(d.diagnostic_repair_plan(report))
        self.assertTrue(self.settings.paused)
        self.assertEqual(self.settings.group_policies[self.bindings["google"]]["pinned_node"], "日本 A")

    def test_full_check_separates_generic_delay_and_service_even_on_same_leaf(self):
        for generic_ok in (True, False):
            self.api.delay.side_effect = lambda _, url, **kw: (
                11 if ("gstatic" in url) == generic_ok or "chatgpt" in url else None)
            report = self.scan()
            cards = report_checks(report, AT)
            self.assertEqual("未通过" in cards["google"].entry, generic_ok)
            self.assertEqual("通用测速通过" in cards["other"].entry, generic_ok)
            self.assertIn("ChatGPT 网页测速通过", cards["codex"].entry)
            self.assertEqual(report.service_slot, "")
            self.assertIn("Google 通用连通", report.summary())
            self.assertNotIn("custom.invalid", str(self.api.delay.call_args_list))

    def test_codex_checks_api_rules_without_network_call_to_api(self):
        for first, expected in ((None, "service.codex_rules"),
                                (dict(type="Domain", payload="api.openai.com", proxy="DIRECT"),
                                 "service.route_unknown"),
                                (dict(type="RuleSet", payload="opaque", proxy="DIRECT"), "service.route_unknown")):
            self.api.rules.return_value = [first, *self.rules] if first else self.rules
            report = self.scan("codex")
            self.assertIn(expected, {f.code for f in report.findings})
            self.api.delay.assert_called_once_with("日本 A", url="https://chatgpt.com/robots.txt",
                                                   expected="200-499", timeout_ms=4000)
            self.api.delay.reset_mock()
            self.api.service_probe.assert_not_called()
            self.log.open.assert_not_called()
            self.assertEqual(set(report_checks(report, AT)), {"codex"})
            self.assertIn("未证实", report_checks(report, AT)["codex"].model)

    def test_manual_claude_and_muse_keep_targets_order_and_policy(self):
        claude = self.scan("claude")
        self.assertEqual(self.api.service_probe.call_args_list, [
            call("日本 A", "https://claude.ai/", timeout_ms=4000, expected="200-499"),
            call("日本 A", "https://api.anthropic.com/", timeout_ms=4000, expected="200-499")])
        self.assertIn("指定节点测速通过", report_checks(claude, AT)["claude"].entry)
        self.api.service_probe.reset_mock()
        self.scan("muse")
        self.api.service_probe.assert_called_once_with("日本 A", "https://api.meta.ai/v1/models",
                                                       timeout_ms=4000, expected="200-499")
        self.log.open.assert_not_called()
        self.api.delay.assert_not_called()

    def test_controller_denial_and_service_response_stay_distinct(self):
        for status, code in ((401, "controller.permission"), (403, "controller.permission"),
                             (429, "controller.rate_limit")):
            self.api.service_probe.return_value = ServiceProbe(status, 0, {"Retry-After": "37"}, {}, "controller")
            report = self.scan("claude")
            self.api.service_probe.assert_called_once()
            self.api.service_probe.reset_mock()
            self.assertIn("service.skipped", {f.code for f in report.findings})
            self.assertEqual(next(f.retry_after for f in report.findings if f.code == code),
                             37 if status == 429 else 0)
            self.assertIn("控制器", report_checks(report, AT)["claude"].entry)
        self.api.service_probe.side_effect = [ServiceProbe(200, 33, {}, {}),
                                              ServiceProbe(429, 0, {}, {"error": {"details": {
                                                  "error_code": "enforced_spend_limit_reached"}}})]
        card = report_checks(self.scan("claude"), AT)["claude"]
        self.assertIn("部分入口", card.entry)
        self.assertIn("额度", card.entry)
        self.assertIn("未证实", card.model)

    def test_active_cooldown_is_neither_bypassed_nor_extended(self):
        self.settings = replace(self.settings, route_cooldowns={"muse": datetime.now().timestamp() + 120})
        report = self.scan("muse")
        self.api.service_probe.assert_not_called()
        self.assertIn("冷却", report_checks(report, AT)["muse"].entry)
        self.assertIn("本次未测速", report.headline)
        self.assertFalse(any(f.retry_after and f.code != "service.cooldown" for f in report.findings))

    def test_domestic_selected_direct_only_and_controller_backoff(self):
        self.scan("domestic")
        self.api.delay.assert_has_calls([
            call("DIRECT", url="https://api.minimax.cn/v1/models", expected="200-499", timeout_ms=6000),
            call("DIRECT", url="https://spark-api-open.xf-yun.com/v1/chat/completions",
                 expected="200-499", timeout_ms=6000)], any_order=True)
        self.assertEqual(self.api.delay.call_count, 2)
        self.api.delay.reset_mock()
        self.assertIn("冷却", report_checks(self.scan("domestic", domestic_retry_after=8), AT)["domestic"].entry)
        self.api.delay.assert_not_called()
        self.api.delay.side_effect = ProbeUnavailable("private", 20)
        report = self.scan("domestic")
        self.assertIn("控制器暂停", report_checks(report, AT)["domestic"].entry)
        self.assertNotIn("private", report.summary())

    def test_domestic_no_selection_conflicting_or_bad_address_never_calls_delay(self):
        for names, selected, code in ((("deepseek.com",), (), "domestic.unselected"),
                                      (("chatgpt.com",), ("chatgpt.com",), "domestic.conflict"),
                                      (("127.0.0.1",), ("127.0.0.1",), "domestic.invalid"),
                                      (("host.invalid@internal.local",), ("host.invalid@internal.local",), "domestic.invalid")):
            self.settings = replace(self.settings, domestic_domains=names, domestic_probe_domains=selected)
            report = self.scan("domestic")
            self.assertIn(code, {f.code for f in report.findings})
            self.api.delay.assert_not_called()
            self.api.service_probe.assert_not_called()

    def test_unsupported_input_and_routing_only_never_expand_scope(self):
        for slot in ("other", "unknown", "https://example.invalid", None, []):
            with self.assertRaises(ValueError):
                self.scan(slot)
        self.api.proxies.assert_not_called()
        report = self.scan("google", routing_only=True)
        self.assertTrue(report.routing_only)
        self.assertFalse(report.service_slot)
        self.assertFalse(report_checks(report, AT))
        self.api.delay.assert_not_called()
        self.api.service_probe.assert_not_called()
        self.log.open.assert_not_called()

    def test_missing_or_changed_exit_never_yields_a_fresh_success(self):
        self.data[self.bindings["codex"]]["now"] = "失效节点"
        report = self.scan("codex")
        self.assertIn("未确认当前节点", report_checks(report, AT)["codex"].entry)
        self.api.delay.assert_not_called()
        self.data[self.bindings["codex"]]["now"] = "日本 A"
        updated = dict(self.data)
        updated[self.bindings["codex"]] = selector("日本 B", "日本 A")
        self.api.proxies.side_effect = [self.data, updated]
        report = self.scan("codex")
        self.assertTrue(report.stale)
        self.assertFalse(report_checks(report, AT))

    def test_independent_owner_checked_before_during_and_after_probe(self):
        self.api.independent_controller = True
        self.api.owner = None
        report = self.scan("muse")
        self.assertTrue(report.independent)
        self.assertEqual(report.service_slot, "muse")
        self.assertFalse(report.evidence)
        self.api.proxies.assert_not_called()
        owner = SimpleNamespace(owned=Mock(return_value=True), live=SimpleNamespace(failed=False))
        self.api.owner = owner
        self.assertTrue(self.scan("muse").evidence)
        self.assertEqual(owner.owned.call_count, 2)
        self.api.service_probe.reset_mock()

        def detach(*args, **kwargs):
            self.api.owner = None
            return ServiceProbe(200, 17, {}, {}, "controller")

        self.api.service_probe.side_effect = detach
        report = self.scan("claude")
        self.api.service_probe.assert_called_once()
        self.assertTrue(report.stale)
        self.assertFalse(report_checks(report, AT))

    def test_probe_scope_changed_stops_second_endpoint_even_if_leaf_returns(self):
        self.api.service_probe.side_effect = ProbeScopeChanged("private")
        report = self.scan("claude")
        self.api.service_probe.assert_called_once()
        self.assertTrue(report.stale)
        self.assertNotIn("private", report.summary())
        self.assertFalse(report_checks(report, AT))

    def test_control_error_keeps_scope_without_granting_repair(self):
        self.api.proxies.side_effect = ValueError("控制器返回 HTTP 503")
        report = self.scan("codex")
        self.assertEqual(report.service_slot, "codex")
        self.assertFalse(report_checks(report, AT))
        self.api.proxies.side_effect = None
        self.api.configs.return_value = {"mode": "global"}
        report = self.scan("codex")
        self.assertNotIn("service.codex_rules", {f.code for f in report.findings})
        self.assertIsNone(d.diagnostic_repair_plan(report))

    def test_full_manual_and_routes_preserve_other_cards_and_original_report(self):
        full = self.scan()
        saved = full.summary()
        original = merge_service_reports({}, full, AT)
        self.assertEqual(set(original), set(d.ROUTE_ORDER))
        self.api.delay.return_value = None
        single = replace(self.scan("codex"), time=NOW + timedelta(seconds=100))
        current = merge_service_reports(original, single, AT + 100)
        routes = replace(self.scan(routing_only=True), time=NOW + timedelta(seconds=150))
        after = merge_service_reports(current, routes, AT + 150)
        self.assertEqual(after, current)
        self.assertFalse(report_checks(routes, AT + 150))
        self.assertEqual(saved, full.summary())
        self.assertIn("测速通过", merged_checks(original, AT)["codex"].entry)
        self.assertIn("未通过", merged_checks(after, AT + 150)["codex"].entry)
        self.assertEqual(set(merged_checks(after, AT + 901)), {"codex"})
        self.assertFalse(merged_checks(after, AT + 1001))
        self.assertNotIn("日本 A", repr(after))
        self.assertNotIn("minimax.cn", repr(after))
        # A slower, earlier full report cannot replace a newer single result.
        self.assertEqual(merge_service_reports(after, full, AT + 150), after)

    def test_manual_first_then_routes_then_full_replaces_only_current_evidence(self):
        self.api.delay.return_value = None
        first = merge_service_reports({}, self.scan("google"), AT)
        second = merge_service_reports(first, self.scan("muse"), AT)
        self.assertEqual(set(second), {"google", "muse"})
        self.assertEqual(merge_service_reports(second, self.scan(routing_only=True), AT), second)
        self.api.delay.return_value = 12
        full = merge_service_reports(second, self.scan(), AT)
        self.assertEqual(set(full), set(d.ROUTE_ORDER))
        self.assertIn("测速通过", merged_checks(full, AT)["google"].entry)

    def test_scope_change_or_nested_path_change_drops_prior_cards(self):
        self.data[self.bindings["google"]] = selector("子组 A", "子组 B")
        self.data["子组 A"] = self.data["子组 B"] = selector("日本 B")
        report = self.scan("google")
        original = merge_service_reports({}, report, AT)
        self.data[self.bindings["google"]]["now"] = "子组 B"
        routes = self.scan(routing_only=True)
        self.assertEqual(routes.evidence, report.evidence)
        self.assertNotEqual(routes.evidence.path_key, report.evidence.path_key)
        self.assertFalse(merge_service_reports(original, routes, AT))
        for stale in (report.expired(), replace(report, evidence=""),
                      replace(report, independent=True, routing_only=True)):
            self.assertFalse(merge_service_reports(original, stale, AT))

    def test_log_is_independently_aged_and_private_details_never_retained(self):
        event = d.Finding("private", "warning", "private", code="model.limited",
                          observed_at=NOW - timedelta(seconds=850), service_slot="google")
        report = self.scan("google")
        report = replace(report, findings=(*report.findings, event))
        merged = merge_service_reports({}, report, AT)
        self.assertIn("受限", merged_checks(merged, AT)["google"].model)
        self.assertNotIn("private", repr(merged))
        self.assertIn("未证实", merged_checks(merged, AT + 51)["google"].model)
        self.assertFalse(merged_checks(merged, AT - 1))

    def test_log_precision_at_the_profile_boundary_and_normal_age_limit(self):
        self.log.open.side_effect = None
        for stamp, expected in (("21:52:59", False), ("21:52:59.500000", False), ("21:52:59.501", True)):
            with self.subTest(stamp=stamp):
                line = f"E1227 {stamp} LOCATION_NOT_ELIGIBLE".encode()
                self.log.stat.return_value.st_size = len(line)
                self.log.open.return_value = BytesIO(line)
                report = self.scan("google", model_log_after=AT - .5)
                self.assertEqual(any(f.code == "model.region" for f in report.findings), expected)
                self.assertEqual("地区限制" in report_checks(report, AT)["google"].model, expected)
                self.assertNotIn("地区限制", report_checks(report, AT + 900)["google"].model)


if __name__ == "__main__":
    unittest.main()

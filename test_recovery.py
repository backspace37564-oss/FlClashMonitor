"""Scoped recovery and MiniMax regression tests. All controllers are local doubles."""
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from diagnostics import (DiagnosticReport, Finding, diagnostic_repair_plan, minimax_gap_finding,
                         route_rule_findings, run_diagnostics)
from monitor import (DEFAULT_DOMESTIC_DOMAINS, MINIMAX_API, GroupCheckResult, ProbeUnavailable, Settings,
                     domestic_probe_targets, domestic_probe_url, load_settings, minimax_rule_missing,
                     probe_domains, with_minimax_rule)
from recovery import can_offer, choose_offer, offer_current, target_for
from test_regressions import example_data, selector, standard_rules

OLD = tuple(d for d in DEFAULT_DOMESTIC_DOMAINS if d != MINIMAX_API)


class DomesticApiTest(unittest.TestCase):
    def test_spark_checks_the_api_entry_without_changing_the_direct_suffix(self):
        target = "https://spark-api-open.xf-yun.com/v1/chat/completions"
        self.assertIn("xf-yun.com", DEFAULT_DOMESTIC_DOMAINS)
        self.assertEqual(domestic_probe_url("xf-yun.com"), target)
        self.assertEqual(domestic_probe_url("spark-api-open.xf-yun.com"), target)
        self.assertEqual(domestic_probe_url("xf-yun.com.example"), "https://xf-yun.com.example/")
        api = Mock()
        api.delay.return_value = 35
        result = probe_domains(api, ["xf-yun.com"])
        self.assertTrue(result["xf-yun.com"]["ok"])
        self.assertEqual(api.delay.call_args.kwargs["url"], target)
        self.assertEqual(api.delay.call_args.args, ("DIRECT",))

    def test_mini_reaches_api_hosts_without_keys_and_ignores_lookalikes(self):
        for domain in ("minimax.chat", "minimaxi.com", "minimax.cn"):
            host = "api." + domain
            self.assertEqual(domestic_probe_url(domain), f"https://{host}/v1/models")
            self.assertEqual(domestic_probe_url(host), f"https://{host}/v1/models")
        for other in ("minimax.io", "minimax.cn.example", "myminimax.chat", "kimi.com"):
            self.assertEqual(domestic_probe_url(other), "https://" + other + "/")
        api = Mock()
        api.delay.side_effect = lambda _name, *, url, **kwargs: None if url == "https://minimax.chat/" else 75
        result = probe_domains(api, ["minimax.chat", "minimax.chat", "minimaxi.com", MINIMAX_API])
        self.assertTrue(all(v["ok"] for v in result.values()))
        self.assertEqual(api.delay.call_count, 3)
        for call in api.delay.call_args_list:
            self.assertEqual(call.args, ("DIRECT",))
            self.assertEqual(set(call.kwargs), {"url", "timeout_ms", "expected"})
            self.assertEqual(call.kwargs["expected"], "200-499")
            self.assertTrue(call.kwargs["url"].endswith("/v1/models"))
        api.switch.assert_not_called()

    def test_failed_domain_cannot_be_hidden_by_other_host_or_a_non_delay(self):
        api = Mock()
        for value in (0, -1, True, None, "100"):
            api.delay.side_effect = lambda *a, **kw: value if "minimax.chat" in kw["url"] else 10
            health = probe_domains(api, ("minimax.chat", "minimaxi.com"))
            self.assertFalse(health["minimax.chat"]["ok"])
            self.assertTrue(health["minimaxi.com"]["ok"])

    def test_extended_wait_is_scoped_and_does_not_fake_a_pass_or_retry_limits(self):
        api = Mock()
        api.delay.side_effect = lambda *a, **kw: 9500 if "minimax" in kw["url"] else 60
        health = probe_domains(api, ("minimax.chat", "deepseek.com"), 4000, extend=("minimax.chat",))
        self.assertEqual({c.kwargs["url"]: c.kwargs["timeout_ms"] for c in api.delay.call_args_list},
                         {"https://api.minimax.chat/v1/models": 15000, "https://deepseek.com/": 4000})
        late = health["minimax.chat"]
        self.assertFalse(late["ok"])
        self.assertEqual(late["suggested_timeout_ms"], 15000)
        api.delay.reset_mock()
        api.delay.side_effect = ProbeUnavailable("controller paused", 45)
        with self.assertRaises(ProbeUnavailable):
            probe_domains(api, ("minimax.chat",), 15000, extend=("minimax.chat",))
        self.assertEqual(api.delay.call_count, 1)
        self.assertEqual(api.delay.call_args.kwargs["timeout_ms"], 30000)

    def test_update_preserves_old_lists_and_adding_new_host_changes_only_domains(self):
        for selected in ([], ["minimaxi.com"], ["minimax.chat", "minimaxi.com"], ["custom.test"]):
            previous = load_settings(dict(domestic_domains=["minimaxi.com", "minimax.chat", "custom.test"],
                                          domestic_domain_exclusions=["kimi.com"], domestic_defaults_version=2,
                                          domestic_probe_domains=selected, unknown="future", domestic_timeout_ms=30000))
            self.assertEqual(previous.domestic_domains, ("minimaxi.com", "minimax.chat", "custom.test"))
            self.assertTrue(minimax_rule_missing(previous))
            current = with_minimax_rule(previous)
            self.assertEqual(current.domestic_domains, (*previous.domestic_domains, MINIMAX_API))
            self.assertEqual(replace(current, domestic_domains=previous.domestic_domains), previous)
            self.assertEqual(domestic_probe_targets(current), tuple(selected))
            self.assertEqual(load_settings(current.__dict__), current)
            self.assertFalse(minimax_rule_missing(current))
            with self.assertRaises(ValueError):
                with_minimax_rule(current)
        self.assertIn(MINIMAX_API, load_settings({}).domestic_domains)
        self.assertNotIn("minimax.io", DEFAULT_DOMESTIC_DOMAINS)

    def test_custom_exclusion_and_rule_ownership_win(self):
        old = Settings(domestic_domains=OLD, domestic_probe_domains=("minimax.chat",))
        for cfg in (replace(old, domestic_domains=("deepseek.com",)),
                    replace(old, domestic_domains=(*OLD, "minimax.cn")),
                    replace(old, domestic_domain_exclusions=(MINIMAX_API,)),
                    replace(old, domestic_domain_exclusions=("minimax.cn",))):
            self.assertFalse(minimax_rule_missing(cfg))
            self.assertIsNone(minimax_gap_finding(cfg, ()))
            with self.assertRaises(ValueError):
                with_minimax_rule(cfg)
        other = replace(old, codex_domains=("minimax.cn",))
        self.assertEqual(minimax_gap_finding(other, ()).code, "route.conflict")
        with self.assertRaises(ValueError):
            with_minimax_rule(other)

    def test_diagnostics_surface_a_rule_gap_without_overstating_a_probe(self):
        s = Settings(domestic_domains=OLD, domestic_probe_domains=("minimax.chat",), domestic_rules_verified=True)
        rules = standard_rules(s)
        missing = minimax_gap_finding(s, rules)
        self.assertEqual((missing.code, missing.action, missing.level), ("domestic.minimax_missing", "domestic", "warning"))
        self.assertIsNone(minimax_gap_finding(replace(s, domestic_probe_domains=()), rules))
        self.assertIsNone(minimax_gap_finding(s, standard_rules(Settings())))
        report = DiagnosticReport(datetime.now(), (missing,), "state")
        self.assertEqual(diagnostic_repair_plan(report).kind, "minimax")
        self.assertIsNone(diagnostic_repair_plan(replace(report, evidence="")))
        for code in ("route.conflict", "route.uncertain", "route.read_error", "route.result_stale",
                     "runtime.alternate_controller", "route.unsafe_terminal"):
            blocked = replace(report, findings=(missing, Finding("规则", "warning", "待核对", code=code)))
            self.assertIsNone(diagnostic_repair_plan(blocked))
        self.assertEqual(route_rule_findings(s, rules)["domestic"].level, "ok")
        rules.insert(0, {"type": "Domain", "payload": "api.minimax.chat", "proxy": "Codex 出站"})
        self.assertEqual(route_rule_findings(s, rules)["domestic"].code, "route.mismatch")

    def test_only_actionable_findings_can_propose_a_change_even_with_unrelated_warnings(self):
        unrelated = Finding("其他", "warning", "出口待核对", code="pool.outside")
        for code in ("domestic.minimax_missing", "route.mismatch", "route.legacy_pair",
                     "runtime.mode_global", "runtime.mode_direct"):
            for level in ("ok", "info"):
                with self.subTest(code=code, level=level):
                    advisory = Finding("规则", level, "说明", "domestic", code)
                    report = DiagnosticReport(datetime.now(), (advisory,), "current", legacy_upgrade="present")
                    self.assertIsNone(diagnostic_repair_plan(report))
                    self.assertIsNone(diagnostic_repair_plan(replace(report, findings=(unrelated, advisory))))

    def test_no_minimax_action_for_unselected_already_direct_or_uncertain_routes(self):
        s = Settings(domestic_domains=OLD, domestic_probe_domains=("minimax.chat",), domestic_rules_verified=True)
        rules = standard_rules(s)
        for selected in ((), ("deepseek.com",)):
            self.assertIsNone(minimax_gap_finding(replace(s, domestic_probe_domains=selected), rules))
        for extra in ({"type":"Domain","payload":MINIMAX_API,"proxy":"DIRECT"},
                      {"type":"DomainSuffix","payload":"minimax.cn","proxy":"DIRECT"},
                      {"type":"Match","payload":"","proxy":"DIRECT"}):
            self.assertIsNone(minimax_gap_finding(s, [extra, *rules]))
        self.assertIsNone(minimax_gap_finding(s, []))
        uncertain = minimax_gap_finding(s, [{"type":"RuleSet", "payload":"custom", "proxy":"proxy"}, *rules])
        self.assertEqual(uncertain.level, "info")
        self.assertIsNone(diagnostic_repair_plan(DiagnosticReport(datetime.now(), (uncertain,), "ok")))

    def test_diagnostic_and_manual_probe_use_identical_urls_and_routing_only_has_no_delays(self):
        settings = Settings(domestic_domains=OLD, domestic_rules_verified=True,
                            domestic_probe_domains=("minimax.chat", "minimaxi.com"))
        api = Mock()
        api.configs.return_value = {"mode": "rule", "tun": {"enable": True, "strict-route": True}}
        api.rules.return_value = standard_rules(settings)
        api.proxies.return_value = example_data()
        api.connections.return_value = []
        api.delay.side_effect = lambda *a, **kw: None if "minimaxi.com" in kw.get("url", "") else 80
        args = dict(controller=lambda _: api, windows_proxy=lambda: {}, port_open=lambda _: True,
                    log_path=Path("missing-log-fixture"))
        with patch("diagnostics.legacy_upgrade_evidence", return_value=""):
            first = run_diagnostics(settings, routing_only=True, **args)
            api.delay.assert_not_called()
            api.service_probe.assert_not_called()
            self.assertTrue(any(x.code == "domestic.minimax_missing" for x in first.findings))
            from monitor import ServiceProbe
            api.service_probe.return_value = ServiceProbe(200, 26, {}, {})
            report = run_diagnostics(settings, **args)
        selected = {c.kwargs["url"] for c in api.delay.call_args_list if c.args[0] == "DIRECT"}
        self.assertEqual(selected, {domestic_probe_url(s) for s in settings.domestic_probe_domains})
        self.assertTrue(any(x.code == "domestic.probe_failed" and x.action == "domestic" and
                            "api.minimaxi.com" in x.title for x in report.findings))
        self.assertTrue(any(x.code == "domestic.probe_ok" and "api.minimax.chat" in x.title for x in report.findings))
        api.switch.assert_not_called()


    def test_direct_delay_outside_the_actual_probe_limit_is_invalid(self):
        api = Mock()
        api.delay.return_value = 16000
        for extend in ((), ("minimax.chat",)):
            item = probe_domains(api, ("minimax.chat",), 4000, extend=extend)["minimax.chat"]
            self.assertFalse(item["ok"])
            self.assertNotIn("suggested_timeout_ms", item)

    def test_diagnostic_panel_backoff_shared_without_a_new_probe(self):
        settings = Settings(domestic_domains=OLD, domestic_rules_verified=True, domestic_probe_domains=OLD)
        api = Mock()
        api.configs.return_value = {"mode": "rule", "tun": {"enable": True, "strict-route": True}}
        api.rules.return_value = standard_rules(settings)
        api.proxies.return_value = example_data()
        api.connections.return_value = []

        def limited(endpoint, **kw):
            if endpoint == "DIRECT":
                raise ProbeUnavailable("throttled", 45)
            return 100

        api.delay.side_effect = limited
        args = dict(controller=lambda _: api, windows_proxy=lambda: {}, port_open=lambda _: True,
                    log_path=Path("missing-log-fixture"))
        with patch("diagnostics.legacy_upgrade_evidence", return_value=""):
            report = run_diagnostics(settings, **args)
            pauses = [item for item in report.findings if item.code == "domestic.paused"]
            self.assertTrue(pauses)
            self.assertTrue(all(item.retry_after == 45 for item in pauses))
            self.assertLessEqual(sum(c.args[0] == "DIRECT" for c in api.delay.call_args_list), 4)
            api.delay.reset_mock()
            report = run_diagnostics(settings, domestic_retry_after=42, **args)
            self.assertTrue(any(item.code == "domestic.cooldown" and not item.retry_after for item in report.findings))
            self.assertTrue(api.delay.called)
            self.assertFalse(any(c.args[0] == "DIRECT" for c in api.delay.call_args_list))
            api.switch.assert_not_called()


class RecoveryDecisionTest(unittest.TestCase):
    def setUp(self):
        self.data = example_data()
        self.settings = Settings(group_policies={"Codex 出站": {"regions": ["日本"], "threshold": 300}})
        self.group = self.settings.route_bindings["codex"]
        self.data[self.group] = selector("日本 1", "日本 2", "日本 3", "日本 4", "香港 A")
        self.data["香港 A"] = {"type": "SS"}
        self.sample = GroupCheckResult(self.group, "日本 1",
                                       {"日本 1": None, "日本 2": 21, "日本 3": 30, "日本 4": 46, "香港 A": 10}, None, "")

    def test_recovery_targets_are_page_and_group_specific(self):
        base = dict(settings_section="connect", home="muse", trend="codex", group="google",
                    direct_open=False, quality_open=False, read_failed=False)
        for page, expected in enumerate(("google", "diagnostics", "connect", "diagnostics", "codex", "muse")):
            self.assertEqual(target_for(page, **base).scope, expected)
        for key in ("routes", "appearance", "update", "backup"):
            self.assertEqual(target_for(2, **dict(base, settings_section=key)).scope, key)
        self.assertEqual(target_for(0, **dict(base, direct_open=True)).scope, "domestic")
        self.assertEqual(target_for(0, **dict(base, quality_open=True)).scope, "quality")
        self.assertEqual(target_for(5, **dict(base, read_failed=True)).scope, "config")

    def test_proposal_uses_only_fresh_measurements_in_a_single_unlocked_group(self):
        result = choose_offer(self.settings, self.data, "codex", self.sample)
        self.assertEqual((result.target, result.delay), ("日本 4", 46))
        self.assertTrue(offer_current(result, self.settings, self.data))
        for modified in (self.sample._replace(values={"日本 1": 90, "日本 4": 70}),
                         self.sample._replace(values={"日本 1": None, "日本 4": 700}),
                         self.sample._replace(values={"日本 4": 100}), self.sample._replace(error="network"),
                         self.sample._replace(retry_after=30)):
            self.assertIsNone(choose_offer(self.settings, self.data, "codex", modified))
        self.data["日本 4"]["port"] = 9999
        self.assertFalse(offer_current(result, self.settings, self.data))

    def test_protected_locked_shared_or_moved_routes_are_never_candidates(self):
        result = choose_offer(self.settings, self.data, "codex", self.sample)
        for name in ("claude", "muse", "domestic"):
            self.assertFalse(can_offer(self.settings, self.data, name))
        for settings in (replace(self.settings, paused=True),
                         replace(self.settings, group_policies={self.group: {"pinned_node": "日本 1"}}),
                         replace(self.settings, route_bindings={**self.settings.route_bindings, "other": self.group})):
            self.assertFalse(offer_current(result, settings, self.data))
            self.assertIsNone(choose_offer(settings, self.data, "codex", self.sample))
        self.data[self.group]["now"] = "日本 3"
        self.assertFalse(offer_current(result, self.settings, self.data))

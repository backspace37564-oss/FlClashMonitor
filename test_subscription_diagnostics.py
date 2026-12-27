"""The self-check must distinguish missing nodes from load restrictions without writing."""
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import classic_multisub as multi
import diagnostics
import main
from test_classic_multisub import AMAZON, EXTRA, MAIN, ClassicStoreFixture
import test_service_checks as services


class SubscriptionChecks(ClassicStoreFixture):
    def setUp(self):
        super().setUp()
        self.rewritten((EXTRA, AMAZON))
        self.status = multi.HydrationStatus(MAIN, multi._endpoint_key(self.settings), (
            multi.FileLoad("一毛机场", EXTRA, 22, 22), multi.FileLoad("AMAZON", AMAZON, 10, 10)))
        self.service = services.ServiceChecks()
        self.service.setUp()
        self.service.settings = self.settings
        self.service.api.provider_rows = Mock(return_value=self.live)
        self.service.api.request = Mock(side_effect=AssertionError("unexpected HTTP call"))

    def scan(self, **kw):
        return self.service.scan(subscription_status=self.status, routing_only=True, **kw)

    def entry(self, report):
        return next(f for f in report.findings if f.code.startswith("subscriptions."))

    def test_explicitly_empty_uses_current_counts_and_never_writes_in_diagnostics(self):
        before = self.snapshot()
        for row in self.live.values():
            row["updatedAt"] = "0001-01-01T00:00:00Z"
        with patch.object(multi, "_reload_file", side_effect=AssertionError("no writes")) as write:
            report = self.scan()
        write.assert_not_called()
        self.service.api.request.assert_not_called()
        self.assertTrue(self.snapshot() == before)
        finding = self.entry(report)
        self.assertEqual((finding.level, finding.action), ("warning", "hydrate"))
        self.assertIn("0 / 32", finding.detail)
        self.assertNotIn("AMAZON", finding.detail)
        self.assertNotIn("一毛机场", str(diagnostics.diagnostic_export_payload(report, self.settings)))
        self.assertEqual(report.subscription_profile, MAIN)
        self.assertIsNone(report.expired("已切换").subscription_profile)

    def test_one_short_and_one_loaded_do_not_suggest_overwriting(self):
        self.hydrate()
        self.live["AMAZON"]["proxies"] = self.live["AMAZON"]["proxies"][:1]
        entry = self.entry(self.scan())
        self.assertEqual((entry.level, entry.action), ("warning", "subscriptions"))
        self.assertIn("23 / 32", entry.detail)
        self.assertIn("过滤", entry.detail)
        self.assertNotIn("补载附加来源", entry.detail)

    def test_recovered_source_reports_success_no_persistent_repair_button(self):
        self.hydrate()
        entry = self.entry(self.scan())
        self.assertEqual((entry.level, entry.action), ("ok", ""))
        self.assertIn("32 / 32", entry.detail)

    def test_wrong_profile_or_endpoint_never_offers_hydration(self):
        self.status = multi.HydrationStatus(EXTRA, self.status.endpoint, self.status.sources)
        self.assertNotEqual(self.entry(self.scan()).action, "hydrate")
        self.status = multi.HydrationStatus(MAIN, b"other session", self.status.sources)
        self.assertFalse(any(f.action == "hydrate" for f in self.scan().findings))
        self.service.api.provider_rows.assert_not_called()

    def test_scoped_service_does_not_inspect_other_sources(self):
        report = self.service.scan("google", subscription_status=self.status)
        self.assertFalse(any(f.code.startswith("subscriptions.") for f in report.findings))
        self.service.api.provider_rows.assert_not_called()

    def test_only_current_profile_can_run_existing_one_click_repair(self):
        action = diagnostics.Finding("附加来源", "warning", "空", "hydrate", "subscriptions.empty")
        report = diagnostics.DiagnosticReport(datetime.now(), (action,), subscription_profile=MAIN)
        app = SimpleNamespace(_shareable_diagnostics=lambda: True, diagnostic_report=report,
                              select_page=Mock(), launch=Mock(), display=Mock(), independent=False,
                              s=self.settings, data={"group": {}}, _subscription_identity=MAIN,
                              _hydration=SimpleNamespace(status=self.status))
        main.App.diagnostic_next(app)
        app.select_page.assert_called_once_with(6)
        app.launch.assert_called_once_with("refresh")
        app.launch.reset_mock()
        app._subscription_identity = EXTRA
        main.App.diagnostic_next(app)
        app.launch.assert_not_called()

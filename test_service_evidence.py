"""Home service evidence without a Tk interpreter, controller or user files."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from diagnostics import DiagnosticReport, Finding, _antigravity_event, run_diagnostics
from monitor import ROUTE_ORDER, ServiceProbe, Settings
from overview import Dashboard, HomePage
from overview_state import Line, Overview
from service_evidence import Check, aggregate, report_checks
from traffic_panel import Meter, Reading, Samples, _snapshot, connection_lines
from ui_kit import PaintSurface, ScrollArea, THEMES


NOW = datetime(2026, 1, 1, 0, 2, tzinfo=timezone.utc)


def connection(host, age=10, **metadata):
    return dict(metadata=dict(host=host, **metadata), rule="DomainSuffix",
                start=(NOW-timedelta(seconds=age)).isoformat(), download=2048, upload=150,
                chains=["private-node", Settings().route_bindings["codex"]])


class ConnectionsTest(unittest.TestCase):
    def rows(self, *items, settings=None):
        return dict(zip(ROUTE_ORDER, aggregate(list(items), settings or Settings(), NOW.timestamp())))

    def test_suffix_process_route_and_active_bytes(self):
        rows = self.rows(connection("API.OPENAI.COM.", process="codex.exe"),
                         dict(connection("", 61, process="CODEX.EXE"), chains=["DIRECT"], rule="Match"),
                         connection("fakeopenai.com"), connection("openai.com.example"),
                         connection("api.deepseek.com", process="codex.exe"))
        codex = rows["codex"]
        self.assertEqual((codex.active, codex.recent, codex.process, codex.download), (2, 1, 2, 4096))
        self.assertEqual((codex.matched, codex.different), (1, 1))
        self.assertEqual(dict(codex.routes), {"直连": 1, "Codex": 1})
        self.assertEqual(dict(codex.rules), {"域名": 1, "兜底": 1})
        self.assertEqual((rows["domestic"].active, rows["domestic"].process), (1, 0))
        self.assertEqual(rows["other"].active, 0)
        self.assertNotIn("private-node", repr(rows))
        self.assertNotIn("openai.com", repr(rows))

    def test_shared_relay_and_nested_chain_cannot_prove_destination(self):
        settings = replace(Settings(), codex_domains=("relay.invalid",), claude_domains=("relay.invalid",))
        rows = self.rows(connection("api.relay.invalid", process="codex.exe"), settings=settings)
        for slot in ("codex", "claude"):
            self.assertEqual((rows[slot].active, rows[slot].ambiguous), (0, 1))
        groups = settings.known_bindings
        rows = self.rows(dict(connection("claude.ai"), download=None, start="unknown",
                              rule="secret-name", chains=["private-node", groups["codex"], groups["claude"]]))
        self.assertIsNone(rows["claude"].download)
        self.assertEqual(rows["claude"].routes, ())
        self.assertEqual(rows["claude"].recent, 0)
        self.assertNotIn("secret-name", repr(rows))

    def test_dedicated_port_requires_matching_listener_and_snapshot_is_bounded(self):
        rows = self.rows(connection("", inboundPort=17892, inboundName="claude", type="HTTP"),
                         connection("", inboundPort=17892, inboundName="mixed", type="HTTP"),
                         connection("", inboundPort=17892, inboundName="claude", type="Tun"),
                         connection("www.gstatic.com"))
        self.assertEqual((rows["claude"].active, rows["claude"].dedicated), (1, 1))
        self.assertEqual(rows["google"].active, 0)
        repeat = dict(connection("claude.ai"), id="same")
        self.assertEqual(self.rows(repeat, repeat), {})
        self.assertEqual(self.rows(repeat, None), {})
        self.assertEqual(aggregate([{}]*4097, Settings(), NOW.timestamp()), ())

    def test_single_read_and_card_selection(self):
        class Local:
            calls = 0

            def _connection_data(self):
                self.calls += 1
                return dict(downloadTotal=8000, uploadTotal=9000, connections=[
                    connection("chatgpt.com"), connection("unattributed.invalid")])

        local, samples = Local(), Samples()
        with patch("traffic_panel.time.time", return_value=NOW.timestamp()):
            samples.append(10, _snapshot(local, Settings()))
        self.assertEqual(local.calls, 1)
        self.assertEqual(samples.reading.totals, (8000, 9000, 2))
        for narrow in (True, False):
            line = " ".join(connection_lines(NS(name="Codex", slot="codex"), samples.reading, narrow))
            self.assertIn("活动 1", line)
            self.assertIn("匹配域名 1 · 进程 0", line)
            self.assertIn("命中 域名 1", line)
            self.assertIn("2.0 KiB", line)
            other = connection_lines(NS(name="Claude", slot="claude"), samples.reading, narrow)
            self.assertIn("未看到", other[0])
        with patch.object(local, "_connection_data", return_value=dict(
                downloadTotal=8000, uploadTotal=9000, connections=[])):
            idle = _snapshot(local, Settings())
        samples.append(12, idle)
        row = NS(name="Codex", slot="codex")
        closed = " ".join(connection_lines(row, samples.reading, False))
        self.assertIn("当前无匹配 · 2 秒前看到 1 条", closed)
        self.assertIn("当时累计", closed)
        for at in range(14, 73, 2):
            samples.append(at, idle)
        self.assertIn("未看到", connection_lines(row, samples.reading, False)[0])
        samples.append(74, None)
        self.assertFalse(samples.reading.services)


class EvidenceTest(unittest.TestCase):
    @staticmethod
    def report(code):
        return DiagnosticReport(NOW, (Finding("private", "warning", "private", code=code,
                                              service_slot="claude"),), "fingerprint")

    def test_entry_never_proves_business_success(self):
        for code, label in (("controller.rate_limit", "控制器限流"), ("probe.unverified", "控制器未确认"),
                            ("service.rate_limit", "服务限流"), ("service.unreachable", "服务入口不可达"),
                            ("service.permission", "拒绝访问"), ("service.transient", "服务端暂时异常"),
                            ("service.spend_limit", "额度"), ("service.reachable", "入口有响应"),
                            ("probe.delay", "测速通过")):
            card = report_checks(self.report(code), NOW.timestamp())["claude"]
            self.assertIn(label, card.entry)
            self.assertIn("未证实", card.model)
            self.assertNotIn("private", repr(card))

    def test_report_is_scoped_and_expires(self):
        report = self.report("service.rate_limit")
        for old in (report.expired(), replace(report, routing_only=True), replace(report, evidence="")):
            self.assertFalse(report_checks(old, NOW.timestamp()))
        for offset in (-10, 901):
            self.assertFalse(report_checks(report, NOW.timestamp()+offset))

    def test_full_scan_maps_actual_endpoints_and_excludes_google_generic_check(self):
        from test_regressions import example_data, standard_rules
        settings = Settings(domestic_domains=(), domestic_rules_verified=True)
        api = Mock()
        api.proxies.return_value = example_data()
        api.rules.return_value = standard_rules(settings)
        api.configs.return_value = {"mode": "rule"}
        api.delay.side_effect = lambda _, url, **kw: -1 if "gstatic" in url else 27
        statuses = {"https://claude.ai/": 200, "https://api.anthropic.com/": 429,
                    "https://api.meta.ai/v1/models": 0}
        api.service_probe.side_effect = lambda _, url, **kw: ServiceProbe(statuses[url], 30, {}, {})
        path = Mock()
        path.open.side_effect = FileNotFoundError
        report = run_diagnostics(settings, controller=lambda _: api, windows_proxy=dict, port_open=lambda _: True,
                                 log_path=path, now=NOW)
        cards = report_checks(report, NOW.timestamp())
        self.assertIn("部分入口 · 服务限流", cards["claude"].entry)
        self.assertIn("服务入口不可达", cards["muse"].entry)
        self.assertIn("测速通过", cards["google"].entry)
        self.assertIn("未通过", cards["other"].entry)
        self.assertTrue(all("未证实" in card.model for card in cards.values()))

    @staticmethod
    def event(text):
        data = text.encode()
        path = Mock()
        path.stat.return_value.st_size = len(data)
        path.open.return_value = BytesIO(data)
        return _antigravity_event(path, NOW)

    def test_model_log_is_bounded_redacted_and_independently_aged(self):
        event = self.event("E1231 23:58:52 GenerateContent HTTP 429 token=private\n"
                           "I0101 00:01:01 GenerateContent prompt=finishReason:STOP")
        self.assertEqual(event.code, "model.limited")
        self.assertNotIn("private", repr(event))
        report = DiagnosticReport(NOW, (event,), "fp")
        card = report_checks(report, NOW.timestamp())["google"]
        self.assertIn("23:58", card.model)
        self.assertIn("受限", card.model)
        self.assertIn("尚无", card.entry)
        self.assertIn("未证实", report_checks(report, NOW.timestamp()+800)["google"].model)
        self.assertIsNone(self.event("I1231 23:30:00 GenerateContent finishReason:STOP"))
        self.assertIsNone(self.event("I0101 00:00:00 unrelated HTTP 429"))
        self.assertEqual(self.event("I0101 00:01:01 GenerateContent finishReason:STOP").code, "model.finished")
        self.assertEqual(self.event("W0101 00:01:01 Detected location: CN").code, "model.location")
        self.assertEqual(self.event("E0101 00:01:01 LOCATION_NOT_ELIGIBLE").code, "model.region")

    def test_checks_refresh_without_starting_traffic_and_clear_on_rebind(self):
        surface = NS(winfo_viewable=lambda: True, traffic_mode="off", traffic=Reading(), _schedule_paint=Mock())
        app = NS(home=NS(surface=surface), views=NS(values={"traffic": "off"}), active_page=5,
                 connection_stale=False, config_read_failed=False, runtime_busy=False, independent=False,
                 diagnostic_report=self.report("service.rate_limit"), _shareable_diagnostics=Mock(return_value=True))
        meter = Meter()
        with patch("traffic_panel.time.time", return_value=NOW.timestamp()), patch("traffic_panel.threading.Thread") as worker:
            meter.poll(app)
            self.assertIn("claude", surface.service_checks)
            meter.poll(app)
            surface._schedule_paint.assert_called_once()
            app._shareable_diagnostics.return_value = False
            meter.poll(app)
            self.assertEqual(surface.service_checks, {})
            worker.assert_not_called()


class HomeTest(unittest.TestCase):
    def setUp(self):
        self.callback = Mock()
        with patch.object(PaintSurface, "__init__", return_value=None), patch.object(Dashboard, "bind"), \
                patch("overview.system_animations_enabled", return_value=False):
            home = self.home = Dashboard(None, Mock(), open_rescue=self.callback)
        home._palette, home._faces, home.scale = THEMES["light"], {}, 1.5
        home.find_all = Mock(return_value=())
        home.cget = Mock(return_value=660)
        home.measure = lambda text, font: len(text)*10
        for method in ("_text", "_icon", "_dot", "_box", "create_line", "stamp", "delete", "configure",
                       "_schedule_paint", "face", "focus_set", "itemconfigure", "restyle"):
            setattr(home, method, Mock())
        lines = tuple(Line(key, "muted", "等待测速", "") for key in ROUTE_ORDER)
        usage = ("未提供", "", "muted")
        home.model = Overview(lines, True, False, "1 分钟", 1, "已连接", "", usage, usage, None, "检查")

    def test_bound_action_needs_no_constructor_change(self):
        class App:
            open_rescue = Mock()

            def home_action(self, key, slot):
                pass

        app = App()
        with patch.object(ScrollArea, "__init__", return_value=None), patch("overview.Dashboard") as dashboard:
            page = HomePage.__new__(HomePage)
            page.inner, page.canvas = object(), object()
            page.__init__(None, app.home_action)
        self.assertIs(dashboard.call_args.kwargs["open_rescue"], app.open_rescue)

    def test_rescue_visible_online_and_offline_with_keyboard_and_pointer(self):
        home = self.home
        for state in (None, NS(live=False, sources=0, recovery=False, draft=False, task="")):
            home.launch = state
            for width in (342, 490, 820):
                home.paint(round(width*home.scale), 720)
                left, top, right, bottom = home.hits["rescue"]
                self.assertTrue(0 <= left < right <= width)
                for key, (a, b, c, d) in home.hits.items():
                    if key != "rescue":
                        self.assertTrue(right <= a or left >= c or bottom <= b or top >= d, key)
                event = NS(x=(left+right)*home.scale/2, y=(top+bottom)*home.scale/2)
                home._press(event)
                home._release(event)
                self.callback.assert_called_once_with()
                self.callback.reset_mock()
                home.focus_key = "rescue"
                home._key(NS(keysym="Return", state=0))
                self.callback.assert_called_once_with()
                self.callback.reset_mock()
        home.command.assert_not_called()

    def test_repaint_updates_selected_card_without_crossing_services(self):
        home = self.home
        home.traffic_mode = "rates"
        home.slot = "claude"
        home.paint(1152, 720)
        home.service_checks = {"claude": Check("服务限流", "warn")}
        home.traffic = Reading(note="正在等待")
        for key in ("claude", "codex"):
            home._text.reset_mock()
            home.slot = key
            home.paint(1152, 720)
            rendered = [call.args[2] for call in home._text.call_args_list]
            self.assertEqual("服务限流" in rendered, key == "claude")
            self.assertIn("同域中转无法按模型名区分流量。", rendered)


if __name__ == "__main__":
    unittest.main()

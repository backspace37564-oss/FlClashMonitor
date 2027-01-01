import unittest
from unittest.mock import Mock, patch

from main import App
from ui_kit import RouteStatusCard


class CompactRouteTests(unittest.TestCase):
    def setUp(self):
        app = self.app = App.__new__(App)
        app.scale = 1
        app.pages = [Mock()]
        app.pages[0].winfo_height.return_value = 476
        app.route_head = Mock()
        app.route_head.winfo_reqheight.return_value = 0
        app._route_head_gap = 0
        app.node_toolbar = Mock()
        app.node_toolbar.winfo_reqheight.return_value = 35
        app._toolbar_gap = 4
        app._route_dense = False
        app._route_layout_columns = 0
        app._route_top_inset = 5
        app._controls_focus = None
        app._queue_controls_size = Mock()
        app.route_grid = Mock()
        app.route_cards = {i: Mock() for i in range(6)}
        app.quality_card = Mock()
        app.app_routes = Mock(expanded=False)
        app._policy_card, app.quality_panel, app.probe_panel = Mock(), Mock(), Mock()
        for panel in (app._policy_card, app.quality_panel, app.probe_panel):
            panel.winfo_manager.return_value = ''
        app.group_head, app.region_head, app.policy_toggle = Mock(), Mock(), Mock()
        app.monitor_controls = Mock()
        self.area = app.monitor_controls
        self.area.canvas.cget.return_value = '370'
        self.area.canvas.configure.side_effect = lambda *, height: setattr(self.area.canvas.cget, 'return_value', str(height))
        self.area.inner.winfo_reqheight.return_value = 800

    def test_three_rows_and_column_breakpoints(self):
        app = self.app
        app._fit_controls()
        self.area.canvas.configure.assert_called_with(height=221)
        for width, columns in ((617, 2), (618, 3), (690, 3), (717, 3), (1190, 4), (717, 3)):
            app.route_grid.winfo_width.return_value = width
            app._apply_route_grid_layout()
            self.assertEqual(app._route_layout_columns, columns)
            app.quality_card.set_compact.assert_called_with(columns < 4, dense=True)
        self.area.inner.winfo_reqheight.return_value = 217
        app._fit_controls()
        self.area.canvas.configure.assert_called_with(height=217)
        self.area.canvas.yview_moveto.assert_called_with(0)
        app.pages[0].winfo_height.return_value = 740
        app._fit_controls()
        app.route_cards[0].set_compact.assert_called_with(False, dense=False)

    def test_wrapped_search_keeps_six_services_and_two_node_rows_in_view(self):
        app = self.app
        app._route_layout_columns = 3
        app.route_head.winfo_reqheight.return_value = 26
        app._route_head_gap = 4
        app.pages[0].winfo_height.return_value = 506
        app.node_toolbar.winfo_reqheight.return_value = 72
        self.area.inner.winfo_reqheight.return_value = 214
        app._fit_controls()
        app._queue_controls_size.assert_called_once_with()
        app._fit_controls()  # The second pass runs after Tk settles the dense card heights.
        self.area.canvas.configure.assert_called_with(height=214)
        self.area.canvas.yview_moveto.assert_called_with(0)
        app.pages[0].winfo_height.return_value = 430
        app._fit_controls()
        self.assertLessEqual(self.area.canvas.configure.call_args.kwargs['height'], 430-30-72-4-74-71)

    def test_scaled_overview_never_shows_a_sliver_of_quality(self):
        app = self.app
        app.scale = 1.25
        app._route_layout_columns = 3
        self.area.inner.winfo_reqheight.return_value = 230
        for room, expected in ((281, 177), (379, 177), (410, 177), (411, 230), (512, 230)):
            app.pages[0].winfo_height.return_value = room + 39
            app._fit_controls()
            self.assertEqual(int(self.area.canvas.cget("height")), expected, room)
        app.pages[0].winfo_height.return_value = 379 + 39
        app.quality_panel.winfo_manager.return_value = "pack"
        app._fit_controls()
        self.assertGreater(int(self.area.canvas.cget("height")), 177)

    def test_patrol_summary_preserves_every_count_when_shortened(self):
        app = self.app
        app.summary = Mock()
        app._set_patrol_summary(5, 2, 1, 3, 0)
        full, short, narrow = app._route_summary_widths
        app.summary.set.assert_called_with("5 路独立巡检 · 2 次切换 · 1 个异常 · 3 组待确认")
        self.assertLess(len(narrow), len(short))
        self.assertLess(len(short), len(full))
        self.assertEqual(narrow, "巡检5 切换2 异常1 待定3")
        app._set_patrol_summary(0, 0, 0, 0, 2)
        app.summary.set.assert_called_with("2 组等待重试")
        self.assertEqual(app._route_summary_widths, ())

    def test_offline_copy_follows_the_current_mode_and_connection(self):
        app = self.app
        app.s, app.backend = Mock(paused=True), Mock(core=None)
        app.data, app.connection_stale, app.connection_loss = {}, False, ""
        self.assertIn("FlClash", app._backup_summary())
        self.assertIn("尚未同步", app._policy_summary())
        app.data = {"group": {}}
        self.assertIn("总开关", app._policy_summary())
        app.independent = True
        self.assertNotIn("FlClash", app._backup_summary())
        self.assertIn("保留现有订阅", app._backup_summary())
        label = app._policy_caption = Mock()
        app._refresh_policy_caption()
        self.assertIn("连接与订阅", label.configure.call_args.kwargs["text"])
        label.cget.return_value = app._policy_summary()
        app._refresh_policy_caption()
        label.configure.assert_called_once()
        app.backend.core = object()
        app._refresh_policy_caption()
        self.assertIn("总开关", label.configure.call_args.kwargs["text"])
        app.s.paused = False
        self.assertNotIn("已暂停", app._policy_summary())

    def test_backup_receipt_describes_the_exported_copy(self):
        app = self.app
        app.s, app.root = Mock(secret="session"), Mock()
        app.save_group_timing = app.commit_form = Mock(return_value=True)
        app.display = Mock()
        with patch("main.filedialog.asksaveasfilename", return_value="backup.json"), \
                patch("main.export_settings") as export:
            for secret in ("", "key"):
                saved = Mock(secret=secret)
                app._persisted = Mock(return_value=saved)
                app.backup_config()
                self.assertIs(export.call_args.args[2], saved)
                text = app.display.call_args.args[0]
                self.assertEqual("含控制器密钥" in text, bool(secret))
                self.assertNotIn("session", text)

    def test_first_open_measures_wrapped_providers_before_scrolling_to_actions(self):
        app = self.app
        app._route_dense = True
        app._controls_focus = app.probe_panel
        app.probe_panel.master = self.area.inner
        app.probe_panel.winfo_manager.return_value = 'pack'
        app.probe_panel.winfo_y.return_value = 216
        self.area.inner.winfo_reqheight.return_value = 401
        app._fit_controls()
        self.area.canvas.yview_moveto.assert_not_called()
        app._queue_controls_size.assert_called_once_with()
        self.area.inner.winfo_reqheight.return_value = 439
        app._fit_controls()
        self.area.canvas.yview_moveto.assert_called_once_with((439 - 292) / 439)
        self.assertIsNone(app._controls_focus)

    def test_wrapped_toolbar_and_dense_card_sizes(self):
        app = self.app
        for scale in (1, 1.5, 2):
            app.scale = scale
            app.node_toolbar.winfo_reqheight.return_value = round(70 * scale)
            app._fit_controls()
            height = self.area.canvas.configure.call_args.kwargs['height']
            self.assertGreaterEqual(476 - 4 - round(70 * scale) - height, round(64 * scale) + 10)
            card = Mock(scale=scale, _compact=False, _dense=False)
            for compact, dense, size in ((False, True, 68), (True, True, 34),
                                         (True, False, 46), (False, False, 97)):
                RouteStatusCard.set_compact(card, compact, dense=dense)
                card.configure.assert_called_with(height=round(size * scale))

    def test_regions_reveal_then_fold_without_destroying_inputs(self):
        app = self.app
        app._show_regions()
        app._fit_controls()
        app._policy_card.pack.assert_called_once()
        self.assertIs(app._controls_focus, app.region_head)
        self.area.canvas.yview_moveto.assert_not_called()
        app._policy_card.winfo_manager.return_value = 'pack'
        app.region_head.master = self.area.inner
        app.region_head.winfo_y.return_value = 450
        app._fit_controls()
        self.area.canvas.configure.assert_called_with(height=292)
        self.area.canvas.yview_moveto.assert_called_with(444 / 800)
        app._toggle_policy_controls()
        app._policy_card.pack_forget.assert_called_once()
        app._policy_card.destroy.assert_not_called()
        app.policy_toggle.focus_set.assert_called_once()
        self.area.canvas.yview_moveto.assert_called_with(0)

    def test_policy_button_focuses_visible_group_after_layout(self):
        app = self.app
        app.group = Mock()
        app.group.winfo_viewable.return_value = True
        app._toggle_policy_controls()
        app._fit_controls()
        app.group.focus_set.assert_not_called()
        app._policy_card.winfo_manager.return_value = 'pack'
        app.group_head.master = self.area.inner
        app.group_head.winfo_y.return_value = 220
        app._fit_controls()
        app.group.focus_set.assert_called_once()
        self.assertIsNone(app._controls_focus)

"""Offline Windows layout regressions. No Tk interpreter or controller."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, call, patch

from inventory_grid import CardBrowser, Entry
from main import App
from monitor import ROUTE_ORDER
from overview import Dashboard
from overview_state import Line, Overview, ProfileLine
from traffic_panel import Reading
from ui_kit import CardFrame, NodeCardGrid, PaintSurface, ScrollArea, THEMES


class ResizeTests(unittest.TestCase):
    def test_wheel_preserves_direction_reverses_and_yields_to_an_explicit_jump(self):
        area = self.surface(ScrollArea)
        area._wheel_job, area._scroll_motion = None, True
        area.canvas = Mock()
        area.canvas.winfo_height.return_value = 240
        area.canvas.bbox.return_value = (0,0,500,1200)
        area.canvas.yview.return_value = (.4,.6)
        area.scroll_delta(-120)
        self.assertAlmostEqual(area._wheel_target,.42)
        area.scroll_delta(-120)
        self.assertAlmostEqual(area._wheel_target,.44)
        area.scroll_delta(120)
        self.assertAlmostEqual(area._wheel_target,.38)
        area.canvas.yview.return_value = (0.,.2)
        area._wheel_frame()
        area.canvas.yview_moveto.assert_not_called()
        self.assertIsNone(area._wheel_job)
        area.scroll_delta(-120)
        area.set_animation_enabled(False)
        self.assertIsNone(area._wheel_job)
        area.scroll_delta(-120)
        area.canvas.yview_scroll.assert_called_once_with(1,"units")

    def test_scroll_focus_reveals_only_out_of_view_controls(self):
        area = self.surface(ScrollArea)
        area._wheel_job = None
        area.canvas, area.tk = Mock(), Mock()
        area.canvas.winfo_height.return_value = 240
        area.canvas.winfo_rooty.return_value = 50
        area.canvas.bbox.return_value = (0,0,500,1200)
        area.canvas.yview.return_value = (0.,.2)
        control = Mock()
        area.tk.call.return_value = str(control)
        control.winfo_height.return_value = 32
        control.winfo_rooty.return_value = 130
        area._reveal_focus(control)
        area.canvas.yview_moveto.assert_not_called()
        control.winfo_rooty.return_value = 450
        area._reveal_focus(control)
        area.canvas.yview_moveto.assert_called_once_with((400+32-240+10)/1200)

    def surface(self, cls):
        view = cls.__new__(cls)
        view._scheduled = None
        view._painted_size = None
        view._paint_dirty = True
        view.winfo_viewable = Mock(return_value=True)
        view.winfo_width = Mock(return_value=860)
        view.winfo_height = Mock(return_value=640)
        view.after = Mock(return_value="timer")
        view.after_idle = Mock(return_value="idle")
        view.after_cancel = Mock()
        view.paint = Mock()
        return view

    def test_home_height_feedback_and_latest_data_during_drag(self):
        home = self.surface(Dashboard)
        home._schedule_paint()
        home._flush_paint()
        home._resized(NS(width=860, height=790))
        self.assertIsNone(home._scheduled)
        for width in (861, 900, 934):
            home._resized(NS(width=width, height=790))
        home._schedule_paint()
        home.after.assert_not_called()
        self.assertEqual(home.after_idle.call_count, 2)
        home.winfo_width.return_value = 934
        home.winfo_height.return_value = 790
        home._flush_paint()
        self.assertEqual(home.paint.call_args_list, [call(860, 640), call(934, 790)])

    def test_height_sensitive_canvas_and_reversed_drag(self):
        canvas = self.surface(PaintSurface)
        canvas._flush_paint()
        canvas._resized(NS(width=861, height=640))
        canvas._resized(NS(width=860, height=640))
        canvas._flush_paint()
        canvas.paint.assert_called_once()
        canvas._resized(NS(width=860, height=700))
        canvas.winfo_height.return_value = 700
        canvas._flush_paint()
        canvas.paint.assert_called_with(860, 700)
        canvas._resized(NS(width=865, height=700))
        canvas._schedule_paint()
        canvas._flush_paint()
        self.assertEqual(canvas.paint.call_count, 3)
        canvas._resized(NS(width=870, height=700))
        canvas._stop_pending()
        canvas.after_cancel.assert_called_once_with("timer")
        self.assertIsNone(canvas._scheduled)

    def test_moving_inner_window_does_not_relayout_controls(self):
        area = ScrollArea.__new__(ScrollArea)
        area._inner_size = area._scrollregion_job = None
        area.winfo_viewable = Mock(return_value=True)
        area.after_idle = Mock()
        app = App.__new__(App)
        app._controls_sizes, app.root = {}, Mock()
        for y in (0, -48, -95):
            event = NS(widget=area, width=780, height=900, y=y)
            app._controls_size_job = area._scrollregion_job = None
            app._queue_controls_size(event)
            area._sync_scrollregion(event)
        app.root.after.assert_called_once()
        area.after_idle.assert_called_once()
        event.height += 120
        app._queue_controls_size(event)
        area._sync_scrollregion(event)
        self.assertEqual((app.root.after.call_count, area.after_idle.call_count), (2, 2))

    def test_wide_shallow_panel_allocates_only_corners(self):
        panel = CardFrame.__new__(CardFrame)
        panel._panel_style = ("#ffffff", "#101010", "#aaaaaa", "")
        panel._panel_focus = False
        panel._panel_key = None
        panel._parts, panel.coords = (), Mock()
        panel._radius, panel._panel_scale = 17, 1.5
        panel.delete, panel.stamp, panel.create_rectangle = Mock(), Mock(), Mock()
        panel.create_rectangle.side_effect = range(1, 15)
        panel.stamp.side_effect = range(20, 28)
        for width in (920, 940, 940):
            panel._redraw_panel(NS(width=width, height=108))
        self.assertEqual(panel.stamp.call_count, 4)
        self.assertEqual(panel.create_rectangle.call_count, 7)
        panel.coords.assert_called_with(23, 914, 82)
        panel.delete.assert_called_once_with("all")
        self.assertEqual({c.args[2].__name__ for c in panel.stamp.call_args_list}, {"corner"})
        panel._panel_style = ("#222222", "#666666", "#101010", "")
        panel._redraw_panel(NS(width=940, height=108))
        self.assertEqual(panel.stamp.call_count, 8)
        self.assertEqual(panel.stamp.call_args.args[5], "#222222")

    def test_route_layout_only_queues_for_a_breakpoint(self):
        app = App.__new__(App)
        app.root = Mock()
        app.scale, app._route_layout_columns, app._route_layout_job = 1.5, 3, None
        for width in (927, 1030, 1050, 1200, 1574):
            app._schedule_route_grid_layout(NS(width=width))
        app.root.after_idle.assert_not_called()
        for width in (1575, 1580, 926):
            app._schedule_route_grid_layout(NS(width=width))
        app.root.after_idle.assert_called_once_with(app._apply_route_grid_layout)

    def test_short_summary_keeps_pause_visible_and_cannot_replace_a_newer_message(self):
        app = App.__new__(App)
        app.scale, app._hero_ink_pending, app._hero_compact = 1, False, False
        app.hero_card, app.hero_right = Mock(), Mock()
        app.hero_card.body.winfo_width.return_value = 650
        app.hero_right.winfo_reqwidth.return_value = 300
        app.hero_node_lbl, app.hero_sub_lbl = Mock(), Mock()
        app.hero_node_lbl.winfo_width.return_value = 250
        app.hero_node_var, app.summary = Mock(), Mock()
        app.hero_node_var.get.return_value = '日本 01'
        app._measure_hero = lambda font, text: 10 * len(text)
        full = '反重力 · 超限切换 · 已同步 · 自动切换已暂停 · 候选：日本'
        short = '反重力 · 自动切换暂停 · 候选：日本'
        app._route_summary_widths = (full, short, '反重力 · 自动切换暂停')
        for size, text, wanted in ((230, full, short), (460, full, full), (230, '当前出口待确认', '当前出口待确认')):
            app.hero_sub_lbl.winfo_width.return_value = size
            app.summary.get.return_value = text
            app._fit_hero()
            app.hero_sub_lbl.configure.assert_called_with(text=wanted)

    def test_latency_update_is_not_lost_behind_a_pending_resize(self):
        app = App.__new__(App)
        app._hero_ink_pending, app._hero_labels_job = False, None
        app.root, app.hero_card, app._set_latency_ink = Mock(), Mock(), Mock()
        app.hero_card.body.winfo_width.return_value = 1
        app._queue_hero(NS(width=1080))
        app._fit_hero()
        app._set_latency_ink.assert_not_called()
        app._queue_hero(NS(width=1081))
        app._queue_hero("delay", "", "write")
        app._fit_hero()
        app._set_latency_ink.assert_called_once()
        app.root.after_idle.assert_not_called()


class HomeTests(unittest.TestCase):
    def setUp(self):
        with patch.object(PaintSurface, "__init__", return_value=None), patch.object(Dashboard, "bind"), \
                patch("overview.system_animations_enabled", return_value=False):
            home = self.home = Dashboard(None, Mock())
        home._palette, home._faces, home.scale = THEMES["light"], {}, 1.5
        home._hero, home._detail = Mock(return_value=253), Mock(return_value=205)
        home.find_all = Mock(return_value=())
        home.cget = Mock(return_value=660)
        home.measure = lambda text, font: len(text) * 10
        for method in ("_text", "_icon", "_dot", "_box", "create_line", "stamp", "delete", "configure",
                       "_schedule_paint", "face", "focus_set", "itemconfigure", "restyle"):
            setattr(home, method, Mock())
        lines = tuple(Line(key, "muted", "等待测速", "") for key in ROUTE_ORDER)
        profile = ProfileLine("展示名称", "", "", "muted", "", "muted", False)
        usage = ("未提供", "", "muted")
        home.model = Overview(lines, True, False, "1 分钟", 1, "已连接", "", usage, usage, None,
                              "检查", profiles=(profile,), independent=True)
        home.launch = NS(live=True, owned=False, interrupted=False, task="", port=1234)
        home.traffic_mode = "graph"

    def test_classic_ignores_cached_launch_and_press_cannot_cross_modes(self):
        home = self.home
        home.paint(1020, 650)
        left, top, right, bottom = home.hits['desk-stop']
        event = NS(x=(left+right)*home.scale/2, y=(top+bottom)*home.scale/2)
        home._press(event)
        home.model = replace(home.model, independent=False)
        home._release(event)
        home.activate('desk-stop')
        home.command.assert_not_called()
        home.paint(1020, 650)
        self.assertFalse(any(k.startswith('desk-') for k in home.hits))
        self.assertIn('traffic-toggle', home.hits)
        home.launch.live = False
        home.paint(1020, 650)
        self.assertFalse(any(k.startswith('desk-') for k in home.hits))

    def test_focus_tracks_the_visible_tab_and_density_only_tracks_the_viewport(self):
        home = self.home
        home.hits = {k: (0,0,10,10) for k in ('pick/google', 'pick/codex', 'rescue')}
        home._move_focus, home.activate = Mock(), Mock()
        home._key(NS(keysym='Left', state=0))
        home.activate.assert_not_called()
        home.focus_key = 'pick/google'
        home._key(NS(keysym='Right', state=0))
        home.activate.assert_called_once_with('pick/codex')
        home.viewport_changed(NS(height=640))
        home.viewport_changed(NS(height=641))
        home._schedule_paint.assert_called_once()
        self.assertEqual(home._size_key(800, 300), home._size_key(800, 1200))

    def test_toolbar_and_profile_have_independent_hits_and_same_destination(self):
        home = self.home
        for width in (360, 620, 920):
            home.paint(round(width * home.scale), 720)
            self.assertLess(home.hits["desk-sources"][3], home.hits["desk-profile"][1])
            for key in ("desk-sources", "desk-profile"):
                left, top, right, bottom = home.hits[key]
                event = NS(x=(left+right)*home.scale/2, y=(top+bottom)*home.scale/2)
                self.assertEqual(home._hit(event), key)
                home._press(event)
                home._release(event)
                home.command.assert_called_once_with("desk-sources", home.slot)
                home.command.reset_mock()

    def test_only_reading_changes_then_full_repaint_on_status_change(self):
        home = self.home
        home.paint(1300, 720)
        hits = home.hits
        home.traffic = Reading((20, 30, 2), (4, 5), ((1, 4, 5),), "")
        home.paint(1300, 850)
        home._hero.assert_called_once()
        self.assertIs(home.hits, hits)
        home.delete.assert_called_with("traffic-reading")
        self.assertEqual(home.stamp.call_args.kwargs["tags"], "traffic-reading")
        self.assertIn("4 B/s", [c.args[2] for c in home._text.call_args_list])
        home.pressed = home.hover = "desk-profile"
        home._pressed_view = home._shown_actions[home.pressed]
        home.traffic = Reading()
        home.model = replace(home.model, profiles=())
        home.paint(1300, 850)
        self.assertEqual(home._hero.call_count, 2)
        self.assertNotIn("desk-profile", home.hits)
        self.assertEqual((home.hover, home.pressed), ("", ""))
        self.assertIsNone(home._pressed_view)


class GridTests(unittest.TestCase):
    def setUp(self):
        grid = self.grid = NodeCardGrid.__new__(NodeCardGrid)
        canvas = grid.canvas = Mock()
        canvas._faces = {}
        canvas.winfo_width.return_value = 960
        canvas.winfo_height.return_value = 180
        canvas.canvasy.side_effect = lambda y: self.top + y
        canvas.canvasx.side_effect = lambda x: x
        self.top = 0
        grid._scale, grid._palette = 1, THEMES["dark"]
        grid._bg_key = "bg"
        grid._drawn_items, grid._drawn_rows = (), range(0)
        grid._drawn_geometry = grid._resize_job = grid._menu_node = None
        grid._item_context, grid._hover, grid._viewport_changed = "group", -1, False
        grid._measure_state = grid._measure_title = grid._measure_area = grid._measure_delay = len
        grid._title_font = grid._small_font = grid._small_bold = grid._delay_font = "font"
        grid._schedule_redraw = Mock()
        grid._items = [(str(i), "日本", "68 ms", "gray", "", False, "", "") for i in range(600)]
        grid._redraw()
        canvas.reset_mock()

    def test_scroll_reuses_overlap_and_evicts_invisible_hits(self):
        grid = self.grid
        stride = grid._drawn_geometry[6]
        self.top = 3
        grid._redraw()
        grid.canvas.face.assert_not_called()
        grid.canvas.delete.assert_not_called()
        self.top = 2 * stride + grid._drawn_geometry[2]
        grid._redraw()
        self.assertEqual([c.args[0] for c in grid.canvas.face.call_args_list], list(range(12, 18)))
        self.assertEqual(grid.canvas.delete.call_args_list,
                         [call(f"face/{i}", f"node/{i}") for i in range(3)])
        point = NS(x=20, y=20)
        self.assertEqual(grid._index_at(point), 6)
        self.top = 90 * stride
        self.assertIsNone(grid._index_at(point))
        grid._resize_job = "pending"
        grid._scroll("moveto", .45)
        grid._redraw()
        self.assertEqual(grid._index_at(point), 270)

    def test_changed_cell_only_then_source_and_theme_invalidate(self):
        grid = self.grid
        changed = list(grid._items)
        changed[1] = ("1", "日本", "超时", "gray", "上次节点", False, "", "")
        grid.set_items(changed, context="group")
        self.assertEqual(grid._drawn_items[1][2], "68 ms")
        grid._redraw()
        grid.canvas.delete.assert_called_once_with("face/1", "node/1")
        grid.canvas.face.assert_called_once()
        self.assertEqual(grid.canvas.face.call_args.args[0], 1)
        grid.sources = {"1": "另一来源"}
        grid.set_items(changed, context="group")
        grid._redraw()
        self.assertIn("1 · 另一来源", [c.kwargs["text"] for c in grid.canvas.create_text.call_args_list])
        grid.scrollbar = Mock()
        with patch("tkinter.Frame.configure"):
            grid.apply_theme(THEMES["light"])
        grid._redraw()
        self.assertEqual(grid.canvas.face.call_args.args[3][0], THEMES["light"]["card"])

    def test_reflow_preserves_top_node_and_scaled_margins(self):
        grid = self.grid
        self.top = 5 + 20 * 71
        grid.canvas.winfo_width.return_value = 820
        grid._redraw()
        grid.canvas.yview_moveto.assert_called_once_with((5 + 30 * 71) / grid._drawn_geometry[-1])
        for scale in (1, 1.25, 1.5, 2):
            grid._scale = scale
            grid.canvas.winfo_width.return_value = round(820 * scale)
            grid.canvas.winfo_height.return_value = 90
            width, height, margin, gap, cell, row, _, cols, *_ = grid._geometry()
            self.assertEqual((margin, gap, row), tuple(round(n * scale) for n in (5, 7, 64)))
            self.assertEqual((height, cols, 2 * margin + 2 * cell + gap), (90, 2, width))

    def test_status_refresh_during_double_click_cannot_switch_to_reordered_node(self):
        grid = self.grid
        grid._on_switch, grid._on_stale = Mock(), Mock()
        point = NS(x=15, y=15)
        grid._on_press(point)
        grid.set_items(grid._items[::-1], context="group")
        grid._redraw()
        grid._on_double(point)
        grid._on_stale.assert_called_once()
        grid._on_switch.assert_not_called()
        grid._on_press(point)
        grid._on_double(point)
        grid._on_switch.assert_called_once_with("599")

    def test_inventory_reuses_index_but_updates_bounds_and_status(self):
        view = CardBrowser.__new__(CardBrowser)
        head = Entry((1, None), "分组", "", "", None, "open", True, False, False)
        nodes = tuple(replace(head, token=(1, i), state="可切换") for i in range(1200))
        view.scale, view._compact, view._palette = 1, False, THEMES["dark"]
        view.sections, view.empty = (), ""
        view._layout_key = view._locate = view.cursor_token = view._context = None
        view.hover = None
        view._keyboard = False
        view.canvasy, view.find_all = Mock(return_value=0), Mock(return_value=())
        view.configure, view._schedule_paint, view._tile = Mock(), Mock(), Mock()
        view.present(((head, nodes),), False, 1, "")
        view.paint(720, 250)
        index = view._positions
        view._tile.reset_mock()
        view.paint(780, 250)
        self.assertIs(view._positions, index)
        self.assertEqual(view._tile.call_args_list[1].args[3], 256)
        view._tile.reset_mock()
        view.canvasy.return_value = 1
        view.paint(780, 250)
        view._tile.assert_not_called()
        view.canvasy.return_value = 41 + 380 * 76
        view.paint(780, 250)
        self.assertEqual(view._tile.call_args_list[0].args[0].token, (1, 1140))
        view.yview_moveto = Mock()
        view.paint(520, 250)
        self.assertIsNot(view._positions, index)
        view.yview_moveto.assert_called_once()
        view.canvasy.return_value = 0
        view.present(((head, (replace(nodes[0], delay=45),)),), False, 1, "")
        view.paint(520, 250)
        self.assertEqual(view._tile.call_args.args[0].delay, 45)
        self.assertNotIn(nodes[-1].token, view._positions)


class PageWidgets(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def test_inventory_feedback_uses_the_complete_opaque_target(self):
        from ui_kit import SwitchFeedbackView, SwitchTarget
        grid = CardBrowser(self.root, True, Mock())
        grid.set_animation_enabled(False)
        head = Entry((1, None), '来源', '', '', None, 'open', True, False, False)
        rows = tuple(replace(head, token=(i, 'A'), name='A', state='可切换') for i in (1, 2))
        targets = {r.token: SwitchTarget('independent', 7, 8, r.token[0]) for r in rows}
        grid.present(((head, rows),), False, 7, '', targets=targets)
        grid.paint(820, 350)
        view = SwitchFeedbackView(3, targets[2, 'A'], 'switching')
        self.assertTrue(grid.set_switch_feedback(view))
        self.assertEqual(grid._feedback_layer.bounds, tuple(v*grid.scale for v in grid.targets[2, 'A']))
        self.assertFalse(grid.set_switch_feedback(replace(view, target=replace(view.target, session_id=8))))
        self.assertTrue(grid.set_switch_feedback(replace(view, phase='confirmed')))
        self.assertFalse(grid.clear_switch_feedback(2))
        self.assertTrue(grid.clear_switch_feedback(3))
        self.assertFalse(grid.find_withtag('switch-effect'))

    def test_classic_actions_stay_outside_the_list_and_can_collapse(self):
        from subscription_strip import ClassicSources
        from test_classic_source_actions import catalog
        from main import App
        app = NS(rail=self.root, page_host=self.root, nav_items=[], pages=[], _bg_frames=[],
                 _themed_widgets=[], _muted_labels=[], _text_labels=[], _card_frames=[],
                 _wrap_text=App._wrap_text, _button_row=App._button_row, palette=THEMES['dark'],
                 apply_classic_multisub=Mock(), configure_override=Mock(), override_cancel=None)
        editor = ClassicSources(app)
        editor._show_multisub(catalog(True, True))
        editor._resize_page(NS(height=round(514 * editor.strip.scale)))
        self.root.update_idletasks()
        self.assertIs(editor.footer.master, editor.area.master)
        self.assertEqual(editor.footer.pack_info()['side'], 'bottom')
        self.assertLess(editor.footer.winfo_reqheight()/editor.strip.scale, 145)
        self.assertFalse(editor.multisub_summary.winfo_manager())
        self.assertTrue(editor.strip.compact)
        editor._toggle_details()
        self.assertEqual(editor.multisub_summary.winfo_manager(), 'pack')
        self.assertEqual(editor.apply_state.reason_code, 'unchanged')

    def test_home_draws_both_themes_and_only_bound_feedback_without_mapping_window(self):
        from ui_kit import ACCENTS, SwitchFeedbackView, SwitchTarget, palette_for
        from landing import Launch
        home = Dashboard(self.root, Mock())
        home.set_animation_enabled(False)
        lines = tuple(Line(key, 'muted', '等待测速', '') for key in ROUTE_ORDER)
        usage = ('未提供', '', 'muted')
        model = Overview(lines, True, False, '不足 1 分钟', 0, '已连接', '', usage, usage, None, '自查')
        home.present(model)
        for base in THEMES.values():
            for accent in ACCENTS:
                home.apply_theme(palette_for(base, accent))
                for logical in (330, 405, 514, 660):
                    home.viewport_changed(NS(height=round(logical*home.scale)))
                    home.paint(round(630*home.scale), round(logical*home.scale))
                    self.assertIn('pick/' + home.slot, home.hits)
                    self.assertLess(home.hits['pick/' + home.slot][3], logical)
                    self.assertFalse(any(key.startswith('desk-') for key in home.hits))
        target = SwitchTarget('classic', 1, 1, 8)
        home.bind_switch_target(target)
        view = SwitchFeedbackView(1, target, 'switching')
        self.assertFalse(home.set_switch_feedback(replace(view, target=replace(target, node_id=9))))
        self.assertTrue(home.set_switch_feedback(view))
        self.assertTrue(home.find_withtag('switch-effect'))
        home.set_session_revision(2)
        self.assertFalse(home.find_withtag('switch-effect'))
        launch = Launch((), 2, 85, 52, (('日本', 52),), 'A', '用量', .4, '', '', False,
                        0, False, False, True, selected_sources=1)
        home.set_launch(launch)
        self.assertIsNone(home.launch)
        home.present(replace(model, independent=True, connected=False))
        home.set_launch(launch, revision=2)
        home.viewport_changed(NS(height=round(410*home.scale)))
        home.paint(round(660*home.scale), 400)
        texts = [home.itemcget(i, 'text') for i in home.find_all() if home.type(i) == 'text']
        self.assertTrue(any('勾选待应用' in t for t in texts))
        self.assertIn('已选 1/2 个来源 · 52/85 个节点', texts)
        home.set_launch(replace(launch, selected_sources=None), revision=2)
        home.paint(round(660*home.scale), 400)
        texts = [home.itemcget(i, 'text') for i in home.find_all() if home.type(i) == 'text']
        self.assertIn('共 2 个来源 · 已选 52/85 个节点', texts)
        self.assertIn('desk-connect', home.hits)
        self.assertFalse(self.root.winfo_ismapped())

    def test_held_and_expired_titles_never_report_current_selection(self):
        from route_insights import trend_title
        self.assertEqual(trend_title('claude', ('G', 'A'), held=True, expired=False), '上次记录 · A')
        self.assertEqual(trend_title('claude', (), held=True, expired=False), '等待确认当前出口')
        self.assertIn('历史记录', trend_title('claude', ('A',), held=False, expired=True))
        self.assertEqual(trend_title('domestic', (), held=True, expired=True), '国产模型 · 直连')

    def test_primary_and_secondary_text_meet_the_page_contrast_floor(self):
        from ui_kit import ACCENTS, palette_for

        def light(value):
            channels = (int(value[i:i+2], 16)/255 for i in (1, 3, 5))
            return sum(w * (c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4)
                       for w, c in zip((.2126, .7152, .0722), channels))

        for base in THEMES.values():
            for accent in ACCENTS:
                p = palette_for(base, accent)
                pairs = [(fg, bg) for fg in ('text', 'muted', 'on_primary_container', 'warn')
                         for bg in ('card', 'card_alt', 'card_hover', 'active_card', 'primary_container')]
                pairs += [('primary_fg', bg) for bg in ('primary', 'primary_hover', 'primary_pressed')]
                for fg, bg in pairs:
                    a, b = sorted((light(p[fg]), light(p[bg])))
                    self.assertGreaterEqual((b+.05)/(a+.05), 4.67, (base['name'], accent, fg, bg))

    def test_inventory_feedback_in_table_preserves_focus_and_excludes_other_sources(self):
        from tkinter import ttk
        from all_nodes import AllNodes
        from ui_kit import SwitchFeedbackView, SwitchTarget
        pane = AllNodes.__new__(AllNodes)
        pane.app = NS(views=NS(values={'view': 'table'}))
        pane.cards = CardBrowser(self.root, True, Mock())
        pane.cards.set_animation_enabled(False)
        pane._session = lambda: (3, 'group')
        pane._id_context = (*pane._session(), ())
        pane.table = ttk.Treeview(self.root, columns=('state',))
        pane.tokens = {(i, 'A'): Entry((i, 'A'), 'A', '', '', None, '已选', True, False, False)
                       for i in (1, 2)}
        pane._table_ids = {t: pane.table.insert('', 'end', values=('已选',)) for t in pane.tokens}
        pane.table.focus(pane._table_ids[1, 'A'])
        targets = {t: SwitchTarget('independent', 3, 7, t[0]) for t in pane.tokens}
        pane.bind_switch_targets(targets)
        view = SwitchFeedbackView(5, targets[2, 'A'], 'switching')
        self.assertTrue(pane.set_switch_feedback(view))
        self.assertEqual(pane.table.set(pane._table_ids[2, 'A'], 'state'), '切换中')
        self.assertEqual(pane.table.set(pane._table_ids[1, 'A'], 'state'), '已选')
        self.assertTrue(pane.set_switch_feedback(replace(view, phase='confirmed')))
        self.assertEqual(pane.table.focus(), pane._table_ids[1, 'A'])
        self.assertFalse(pane.clear_switch_feedback(4))
        self.assertTrue(pane.clear_switch_feedback(5))
        self.assertEqual(pane.table.set(pane._table_ids[2, 'A'], 'state'), '已选')

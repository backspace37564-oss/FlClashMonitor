"""Rendering budgets measured with real Tcl image names and Canvas item IDs."""
import itertools
import math
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

from desk_preferences import ACCENTS, palette_for
import surface_art as art
import ui_kit as ui
from observations import Point, Series
from route_insights import HistoryChart
from test_motion import HiddenTk


def luminance(color):
    rgb = [int(color[i:i+2], 16)/255 for i in (1, 3, 5)]
    linear = [c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4 for c in rgb]
    return .05+sum(a*b for a, b in zip(linear, (.2126, .7152, .0722)))


def contrast(a, b):
    lo, hi = sorted((luminance(a), luminance(b)))
    return hi/lo


class PaletteTests(unittest.TestCase):
    def test_large_corners_share_one_render_and_live_frames_bypass_the_cache(self):
        args = (42, 1, "#fafafa", "#334455", "#eeeeee", "#bbbbbb")
        corners = art._corner(*args)
        self.assertIs(corners, art._corner(*args))
        transient = art._corner(*args, cache=False)
        self.assertIsNot(transient, corners)
        for first, second in zip(corners, transient):
            self.assertEqual(first.tobytes(), second.tobytes())
        self.assertLessEqual(art._large_corner.cache_info().maxsize, 16)

    def test_trend_single_reading_and_timeout_keep_coordinates_in_a_wide_chart(self):
        def layer(values):
            return art.sparkline(1500, 300, values, 2, 100, 0, False, "#3366ee", "#eeaa22", "#ee2222")
        lone = layer((50,))
        self.assertEqual(lone.size, (1500, 300))
        for actual, expected in zip(lone.getpixel((750, 150)), (51, 102, 238, 255)):
            self.assertAlmostEqual(actual, expected, delta=2)
        self.assertIsNone(layer(()).getbbox())
        gaps = layer((100, None, 100))
        for actual, expected in zip(gaps.getpixel((750, 290)), (238, 34, 34, 255)):
            self.assertAlmostEqual(actual, expected, delta=2)
        self.assertEqual(gaps.getpixel((750, 10))[3], 0)

    def test_static_and_animated_contrast(self):
        for base, name in itertools.product(ui.THEMES.values(), ACCENTS):
            p = palette_for(base, name)
            self.assertIsNot(p["status_inks"], base["status_inks"])
            self.assertEqual(p["status_inks"], dict(zip(
                ("gray", "#219b67", "#deab22", "#db4444"),
                (p["muted"], p["success"], p["warn"], p["danger"]))))
            inks = [p[key] for key in ("text", "muted", "subtle", "chart", "success", "warn", "info",
                                        "danger", "border_strong", "on_primary_container", "active_badge_fg")]
            inks.extend(p["region_inks"])
            inks.extend(ui.accent_for(key, p) for key in ui.RouteStatusCard.ACCENTS)
            faces = [p[key] for key in ("bg", "card", "card_alt", "card_hover", "input_bg", "rail", "glass",
                                         "primary_container", "active_card", "tree_sel", "card_elevated",
                                         "warn_bg", "danger_bg", "info_bg", "success_bg")]
            faces.extend(ui.mix_color(face, p["text"], .04) for face in tuple(faces))
            # Check the darkest/lightest actual ink and surface at every
            # sampled transition. All other pairs are bracketed by those.
            dark = p["name"] == "dark"
            worst_ink, worst_face = (min, max) if dark else (max, min)
            ink = worst_ink(inks, key=luminance)
            face = worst_face(faces, key=luminance)
            self.assertGreaterEqual(contrast(ink, face), 4.67, (name, ink, face))
            self.assertGreaterEqual(contrast(p["success"], p["switch_thumb"]), 4.67)
            for start, end in itertools.combinations(("primary", "primary_hover", "primary_pressed", "success"), 2):
                for i in range(256):
                    fill = ui.mix_color(p[start], p[end], i/255)
                    self.assertGreaterEqual(contrast(fill, p["primary_fg"]), 4.67, (name, fill))
            for start, end in (("card", "card_hover"), ("card_alt", "primary_container"),
                               ("rail", "primary_container"), ("input_bg", "active_card"),
                               ("card_hover", "active_card"), ("card_hover", "primary_container")):
                for i in range(256):
                    bg = ui.mix_color(p[start], p[end], i/255)
                    fg = ui.mix_color(p["muted"], p["text"], i/255)
                    self.assertGreaterEqual(min(contrast(fg, bg), contrast(ink, bg)), 4.67)


class RenderBudgetTests(HiddenTk):
    def test_page_swap_reuses_one_noninteractive_cover_and_settles_geometry(self):
        host = self.visible(tk.Frame(self.root))
        host.pack()
        child = self.visible(tk.Frame(host))
        child.pack()
        swap = ui.PageSwap()
        events = []
        original = tuple(self.root.tk.call("image", "names"))
        for _ in range(3):
            with swap.hold(host):
                cover, = host.place_slaves()
                self.assertEqual(cover.cget("background"), "")
                self.assertFalse(self.root.tk.getboolean(cover.cget("takefocus")))
                self.assertEqual(host.pack_slaves(), [child])
                with swap.hold(child):
                    self.assertEqual(child.place_slaves(), [])
                    host.after_idle(lambda: events.append(bool(host.place_slaves())))
            self.assertEqual(host.place_slaves(), [])
        self.assertEqual(events, [True, True, True])
        self.assertEqual(host.winfo_children(), [child, cover])
        self.assertEqual(tuple(self.root.tk.call("image", "names")), original)

    def test_page_swap_skips_hidden_or_unchanged_pages_and_recovers_from_error(self):
        host = tk.Frame(self.root)
        swap = ui.PageSwap()
        with swap.hold(host):
            self.assertFalse(host.winfo_children())
        self.visible(host)
        with swap.hold(host, enabled=False):
            self.assertFalse(host.winfo_children())
        with self.assertRaisesRegex(ValueError, "layout failed"):
            with swap.hold(host):
                raise ValueError("layout failed")
        self.assertFalse(host.place_slaves())
        with swap.hold(host):
            self.assertEqual(len(host.place_slaves()), 1)
        self.assertFalse(host.place_slaves())

    def test_navigation_batches_layout_and_only_uncovers_the_last_request(self):
        swap = ui.PageSwap()
        host = self.visible(tk.Frame(self.root))
        host.pack()
        self.root.update_idletasks()
        events = []
        with swap.hold(host, defer=True):
            cover, = host.place_slaves()
            host.after_idle(lambda: events.append("paint"))
        self.assertFalse(events)
        self.assertFalse(swap._busy)
        first = swap._pending[host]
        with swap.hold(host, defer=True):
            self.assertEqual(host.place_slaves(), [cover])
        self.assertNotEqual(first, swap._pending[host])
        self.assertFalse(events)
        # No nested update() may dispatch another click or an unrelated
        # network callback in the layout phase.
        timer = host.after(0, lambda: events.append("timer"))
        self.root.update_idletasks()
        self.assertEqual(events, ["paint"])
        self.assertFalse(host.place_slaves())
        self.assertFalse(swap._pending)
        host.after_cancel(timer)

    def test_failed_redirect_releases_pending_cover_without_a_timer(self):
        swap = ui.PageSwap()
        host = self.visible(tk.Frame(self.root))
        host.pack()
        with swap.hold(host, defer=True):
            pass
        with self.assertRaises(ValueError):
            with swap.hold(host, defer=True):
                raise ValueError("redirect")
        self.assertFalse(host.place_slaves())
        self.assertFalse(swap._pending)
        self.assertFalse(swap._busy)

    def test_only_latest_destination_repairs_children_after_layout(self):
        swap = ui.PageSwap()
        host = self.visible(tk.Frame(self.root))
        host.pack()
        self.root.update_idletasks()
        events = []
        with swap.hold(host, defer=True) as ready:
            ready.append(lambda: events.append("stale"))
        with swap.hold(host, defer=True) as ready:
            host.after_idle(lambda: host.after_idle(lambda: events.append("mapped")))
            ready.append(lambda: events.append(("repair", bool(host.place_slaves()))))
        self.root.update_idletasks()
        self.assertEqual(events, ["mapped", ("repair", True)])
        self.assertFalse(host.place_slaves())

    def test_destroy_cancels_deferred_paint(self):
        swap = ui.PageSwap()
        host = self.visible(tk.Frame(self.root))
        with swap.hold(host, defer=True) as ready:
            ready.append(lambda: self.fail("ran a destroyed page"))
        token = swap._pending[host]
        host.destroy()
        self.assertNotIn(token, self.root.tk.call("after", "info"))
        self.root.update_idletasks()
        self.assertFalse(swap._covers or swap._pending)

    def test_page_swap_paints_final_size_before_reveal_and_preserves_other_timers(self):
        swap = ui.PageSwap()
        host = self.visible(tk.Frame(self.root))
        paints = []

        class Probe(ui.PaintSurface):
            def paint(self, width, height):
                paints.append((self, width, bool(host.place_slaves())))

        chart = self.visible(Probe(host, 100))
        sibling = self.visible(Probe(self.root, 100))
        stale = Probe(host, 100)
        gone = Probe(host, 100)
        gone.destroy()
        sibling._resized(SimpleNamespace(width=200, height=100))
        outside_job = sibling._scheduled
        self.assertIsNotNone(outside_job)
        with swap.hold(host):
            chart._resized(SimpleNamespace(width=300, height=100))
            self.assertIsNotNone(chart._scheduled)
            chart.winfo_width = lambda: 520
            stale._schedule_paint()
            self.visible(stale)  # ancestor became visible without a child Map
        self.assertCountEqual(paints, [(chart, 520, True), (stale, 1, True)])
        self.assertIsNone(chart._scheduled)
        self.assertEqual(sibling._scheduled, outside_job)
        with swap.hold(host):
            pass
        self.assertEqual(len(paints), 2)
        chart._resized(SimpleNamespace(width=521, height=100))
        self.root.update_idletasks()
        self.assertIsNotNone(chart._scheduled)
        self.assertEqual(len(paints), 2)

    def test_trend_reuses_canvas_until_palette_series_or_width_changes(self):
        chart = self.visible(HistoryChart(self.root))
        chart.winfo_width = lambda: round(890*chart.scale)
        chart.winfo_height = lambda: round(284*chart.scale)
        chart.winfo_id()
        chart.set_data(Series((Point(1, 42),)), False, False)
        self.root.update_idletasks()
        original = chart.find_all()
        self.assertTrue(original)
        chart.event_generate("<Unmap>")
        chart.event_generate("<Map>")
        self.root.update_idletasks()
        self.assertEqual(chart.find_all(), original)
        chart.winfo_viewable = lambda: False
        chart.set_data(Series((Point(1, 42), Point(2, None))), False, False)
        self.assertIsNone(chart._scheduled)
        self.visible(chart)
        chart.event_generate("<Map>")
        self.root.update_idletasks()
        self.assertNotEqual(chart.find_all(), original)
        self.assertEqual(len(chart._coords), 2)
        chart.winfo_width = lambda: round(730*chart.scale)
        chart.event_generate("<Map>")
        self.root.update_idletasks()
        self.assertEqual(chart._painted_size, (chart.winfo_width(), chart.winfo_height()))
        prior = chart.find_all()
        chart.apply_theme(ui.THEMES["light"])
        self.root.update_idletasks()
        self.assertNotEqual(prior, chart.find_all())

    def test_full_width_fields_share_a_bounded_number_of_tiles_without_forcing_width(self):
        style = ttk.Style(self.root)
        self.addCleanup(self.root.tk.call, "tk", "scaling", self.root.tk.call("tk", "scaling"))
        for scale in (1, 1.25, 2):
            self.root.tk.call("tk", "scaling", 96*scale/72)
            ui.configure_ttk_style(self.root, "light")
            field = style.layout("TEntry")[0][0]
            self.assertEqual(style.layout("TCombobox")[0][0], field)
            images = self.root._field_sets[field]
            inset = max(6, round(9*self.root.winfo_fpixels("1i")/96)) + 1
            for image in images[:4]:
                w, h = image.width()-2*inset, image.height()-2*inset
                self.assertLessEqual(math.ceil(1440/w)*math.ceil(48/h), 12)
                self.assertLessEqual(w*h, 32768)
            for control in (ttk.Entry(self.root, width=1, show="*"),
                            ttk.Combobox(self.root, state="readonly", width=3)):
                self.assertLess(control.winfo_reqwidth(), 150*scale)
                self.assertLess(control.winfo_reqheight(), 56*scale)
                control.destroy()
            ui.configure_ttk_style(self.root, "light")
            self.assertIs(images, self.root._field_sets[field])

    def test_root_lifecycle_events_do_not_repeat_for_descendants(self):
        frame = tk.Frame(self.root)
        frame.winfo_id()
        events = []
        for widget in (self.root, frame):
            ui.bind_widget_event(widget, "<<LocalLifecycle>>", lambda e: events.append(e.widget))
        frame.event_generate("<<LocalLifecycle>>")
        self.root.event_generate("<<LocalLifecycle>>")
        self.assertEqual(events, [frame, self.root])

    def test_scroll_area_reentry_fits_first_frame_but_resize_stays_coalesced(self):
        area = ui.ScrollArea(self.root)
        area._schedule_width(SimpleNamespace(width=800))
        area._schedule_width(SimpleNamespace(width=730))
        self.assertIsNotNone(area._width_job)
        self.assertEqual(area._applied_width, 800)
        area._pause_layout()
        self.assertIsNone(area._width_job)
        area._resume_layout(SimpleNamespace(width=610))
        self.assertIsNone(area._width_job)
        self.assertEqual(area._applied_width, 610)
        self.assertEqual(int(area.canvas.itemcget(area._win_id, "width")), 610)

    def test_actual_ttk_state_maps(self):
        style = ttk.Style(self.root)
        for theme, accent in itertools.product(ui.THEMES, ACCENTS):
            self.root._desktop_accent = accent
            p = ui.configure_ttk_style(self.root, theme)
            for widget, bg in (("Treeview", "background"), ("TEntry", "fieldbackground"),
                               ("TCombobox", "fieldbackground")):
                for state in (("selected",), ("disabled",), ("readonly", "focus"), ("selected", "disabled")):
                    fg = style.lookup(widget, "foreground", state)
                    face = style.lookup(widget, bg, state)
                    self.assertGreaterEqual(contrast(fg, face), 4.67, (theme, widget, state, fg, face))
                if widget != "Treeview":
                    for state in (("focus",), ("disabled",), ("readonly",)):
                        self.assertGreaterEqual(contrast(style.lookup(widget, "selectforeground", state),
                                                         style.lookup(widget, "selectbackground", state)), 4.67)
            for prefix, surface in (("", "bg"), ("Card.", "card"), ("Inset.", "card_alt")):
                for direction in ("Vertical", "Horizontal"):
                    widget = prefix+direction+".TScrollbar"
                    bar = ttk.Scrollbar(self.root, style=widget, orient=direction.lower())
                    self.root.update_idletasks()
                    thickness = bar.winfo_reqwidth() if direction == "Vertical" else bar.winfo_reqheight()
                    self.assertEqual(thickness, 8, (theme, widget))
                    bar.set(0., 1.)
                    self.assertTrue(bar.instate(("disabled",)))
                    for prop in ("background", "lightcolor", "darkcolor"):
                        self.assertEqual(style.lookup(widget, prop, ("disabled",)), p[surface])
                        for state in (("!disabled",), ("active",), ("pressed",)):
                            self.assertGreaterEqual(contrast(style.lookup(widget, prop, state),
                                                             style.lookup(widget, "troughcolor", state)), 3.)
                    bar.set(.1, .6)
                    self.assertFalse(bar.instate(("disabled",)))
                    bar.destroy()
            self.assertEqual(p["accent"], accent)

    def test_interpreters_cache_and_teardown(self):
        root2 = self.new_root()
        a, b = ui.SoftCanvas(self.root), ui.SoftCanvas(root2)
        top = tk.Toplevel(self.root)
        top.withdraw()
        c = ui.SoftCanvas(top)
        self.assertIs(a._art, c._art)
        self.assertIsNot(a._art, b._art)
        args = ("warn", 20, "#222222")
        handle = a._art.get(a, art.icon, args)
        self.assertIs(handle, c._art.get(c, art.icon, args))
        self.assertIsNot(handle, b._art.get(b, art.icon, args))
        self.assertIs(handle.tk, a.tk)
        with self.assertRaises(ValueError):
            a._art.get(b, art.icon, args)
        top.destroy()
        self.assertIs(handle, a._art.get(a, art.icon, args))
        isolated = tk.Tk()
        isolated.withdraw()
        isolated.update_idletasks()
        canvas = ui.SoftCanvas(isolated)
        cache = canvas._art
        canvas.stamp(0, 0, art.icon, *args)
        isolated.destroy()
        self.assertFalse(cache.images)
        self.assertEqual(cache.pixels, 0)

    def test_static_asset_survives_resize_storm_and_dpi_changes(self):
        c = ui.SoftCanvas(self.root)
        pool = c._art
        args = ("check", 22, "#123456")
        hero = pool.get(c, art.icon, args)
        for w in range(260, 550):
            pool.get(c, art.round_rect, (w, 37, 12, "#abcdee", "#556677", 1))
        self.assertIs(hero, pool.get(c, art.icon, args))
        self.assertLessEqual(pool.pixels, 3_600_000)
        self.assertLessEqual(len(pool.images), 340)
        c.scale = 1.25
        self.assertIsNot(hero, pool.get(c, art.icon, args))
        c._palette = ui.THEMES["light"]
        old = pool.get(c, art.icon, args)
        c._palette = palette_for(c._palette, "iris")
        self.assertIsNot(old, pool.get(c, art.icon, args))

    def test_default_geometry_and_optional_noninteractive_edges(self):
        panel = ui.CardFrame(self.root)
        panel._panel_style = ("#201f22", "#403e46", "#111113", "")
        for scale in (1., 1.25, 1.5, 2.):
            panel._panel_scale = scale
            for width in range(940, 980):
                panel._redraw_panel(type("Size", (), {"width": width, "height": 106})())
            kinds = [panel.type(item) for item in panel.find_all()]
            self.assertEqual((kinds.count("image"), kinds.count("rectangle")), (4, 7))
            self.assertEqual(panel.coords(panel._parts[-1]), [979-round(17*scale), 106-round(17*scale)])
        panel.delete("all")
        ui.draw_rounded_rect(panel, 0, 0, 920, 140, 16, fill="#211f22", outline="#45454a",
                             stretch=True, top_highlight="#ffffff", inner_outline="#aabbcc")
        lines = [i for i in panel.find_all() if panel.type(i) == "line"]
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(panel.itemcget(i, "state") == "disabled" for i in lines))
        self.assertFalse(panel._faces)

    def test_highlight_and_inner_outline_are_independent(self):
        args = (120, 58, 18, "#212121", "#323232", 1)
        normal = art.round_rect(*args)
        glow = art.round_rect(*args, top_highlight="#abcdef")
        self.assertEqual(glow.getpixel((60, 1)), (171, 205, 239, 255))
        self.assertEqual(glow.getpixel((60, 2)), normal.getpixel((60, 2)))
        self.assertEqual(glow.crop((0, 40, 120, 58)).tobytes(), normal.crop((0, 40, 120, 58)).tobytes())
        selected = art.round_rect(*args, top_highlight="#abcdef", inner_outline="#010203")
        self.assertEqual(selected.getpixel((1, 24)), (1, 2, 3, 255))
        self.assertEqual(selected.getpixel((60, 2)), (171, 205, 239, 255))
        self.assertEqual(len({art.icon(key, 22, "#123456").tobytes()
                              for key in ("warn", "check", "danger")}), 3)

    def test_route_frames_never_allocate_or_rebuild(self):
        card = ui.RouteStatusCard(self.root, "claude", "Claude")
        card.set_state(status="已连接", node="日本 01", badges=("已锁定",))
        for w, h in ((240, 97), (640, 216), (990, 280)):
            card.paint(w, h)
            before = tuple(card._art.images), card._art.pixels, card.find_all()
            with patch.object(ui.ImageTk, "PhotoImage", side_effect=AssertionError("per-frame raster")), \
                    patch.object(card, "_schedule_paint", side_effect=AssertionError("repaint")):
                for i in range(200):
                    card._frame((ui.mix_color("#212324", "#343637", i/200), "#a6c8ff"))
                card.paint(w, h)
            self.assertEqual(before, (tuple(card._art.images), card._art.pixels, card.find_all()))

    def test_interactive_controls_retain_item_ids(self):
        controls = (ui.ToggleSwitch(self.root, tk.BooleanVar(self.root)),
                    ui.SegmentedControl(self.root, (("a", "首页"), ("b", "全部节点")), value="a"))
        for control in controls:
            ids, keys = control.find_all(), tuple(control._art.images)
            for i in range(100):
                control._frame(i/100)
            self.assertEqual((control.find_all(), tuple(control._art.images)), (ids, keys))
        self.assertEqual(controls[0].coords(controls[0]._thumb)[0], round(18*.99)+3)

    def test_no_create_polygon_and_true_5x_aa_edges(self):
        with patch.object(tk.Canvas, "create_polygon", side_effect=AssertionError("jagged polygon")):
            p = palette_for(ui.THEMES["light"], "indigo")
            seg = ui.SegmentedControl(self.root, (("a", "全部"), ("b", "节点切换"), ("c", "仅异常")), value="a")
            seg.apply_theme(p)
            seg._layout(seg.winfo_reqwidth())
            seg._frame(0.5)
            btn = ui.PillButton(self.root, text="导出文本", variant="primary")
            btn.apply_theme(p)
            btn._redraw_panel(type("E", (), {"width": int(btn.cget("width")), "height": int(btn.cget("height"))})())
            btn._draw_check(0.5)
            chip = ui.FilterChip(self.root, "DeepSeek")
            chip.apply_theme(p)
            chip.set_selected(True)
            sw = ui.ToggleSwitch(self.root, tk.BooleanVar(self.root))
            sw.apply_theme(p)
            sw._stretch_px = 3.
            sw._frame(0.5)
            card = ui.RouteStatusCard(self.root, "claude", "Claude")
            card.paint(320, 120)
            tm = ui.ToastManager(self.root, p)
            tm.toast.draw(ui._Notice("k", "已复制", "success", "", ("撤销", lambda: None), 1, 2000), p, 340)
            for w in (seg, btn, chip, sw, card):
                w.destroy()
            tm.destroy()
        for sample in (
            art.round_rect(96, 32, 11, "#2f57c6", "#1d41a8", 1),
            art.raised_pill(84, 30, 8, "#fdfdfc", "#d0d7e3", "#ffffff", "#101828"),
            art.check_stroke(14, "#ffffff", 0.6),
        ):
            semi = sum(1 for a in sample.getchannel("A").tobytes() if 0 < a < 255)
            self.assertGreater(semi, 20)

    def test_thousand_live_frames_never_bloat_pool_or_allocate(self):
        p = palette_for(ui.THEMES["light"], "indigo")
        sw = ui.ToggleSwitch(self.root, tk.BooleanVar(self.root))
        sw.apply_theme(p)
        seg = ui.SegmentedControl(self.root, (("a", "全部"), ("b", "节点切换"), ("c", "仅异常")), value="a")
        seg.apply_theme(p)
        seg._layout(seg.winfo_reqwidth())
        seg._slide = (0., 2., seg._geometry_at(0.), seg._geometry_at(2.))
        btn = ui.PillButton(self.root, text="导出文本", variant="primary")
        btn.apply_theme(p)
        btn._feedback, btn._feedback_text = "confirm", "已导出"
        btn._refresh(False)
        btn._layout_caption(type("E", (), {"width": 120, "height": 34})())
        btn._art.get(btn, art.check_stroke, (btn._mark_size, btn._current[1], 1.))
        pool = sw._art
        before = (len(pool.images), pool.pixels)
        with patch.object(ui.ImageTk, "PhotoImage", side_effect=AssertionError("per-frame PhotoImage")):
            for i in range(1, 350):
                t = i / 350
                sw._tint = t
                sw._stretch_px = 3. * (1. - abs(2 * t - 1.))
                sw._frame(t)
                seg._frame(2. * t)
                btn._draw_check(t)
        self.assertEqual((len(pool.images), pool.pixels), before)
        for w in (sw, seg, btn):
            w.destroy()

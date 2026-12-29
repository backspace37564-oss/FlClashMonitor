"""Rendering budgets measured with real Tcl image names and Canvas item IDs."""
import itertools
import tkinter as tk
from tkinter import ttk
import unittest
from unittest.mock import patch

from desk_preferences import ACCENTS, palette_for
import surface_art as art
import ui_kit as ui
from test_motion import HiddenTk


def luminance(color):
    rgb = [int(color[i:i+2], 16)/255 for i in (1, 3, 5)]
    linear = [c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4 for c in rgb]
    return .05+sum(a*b for a, b in zip(linear, (.2126, .7152, .0722)))


def contrast(a, b):
    lo, hi = sorted((luminance(a), luminance(b)))
    return hi/lo


class PaletteTests(unittest.TestCase):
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
            for widget in ("Vertical.TScrollbar", "Card.Vertical.TScrollbar"):
                for state in (("disabled",), ("active",), ("pressed",)):
                    self.assertGreaterEqual(contrast(style.lookup(widget, "background", state),
                                                     style.lookup(widget, "troughcolor", state)), 4.67)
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

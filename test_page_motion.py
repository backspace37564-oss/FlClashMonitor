"""Deterministic page entrance tests on the project's withdrawn Tk fixture."""

import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from page_motion import PageMotion, panel_ease
from test_motion import HiddenTk
from ui_kit import PageSwap, ScrollArea


class PanelEasingTests(unittest.TestCase):
    def test_css_time_axis_and_monotone_travel(self):
        self.assertAlmostEqual(panel_ease(.275), .7775)  # parametric midpoint
        samples = [panel_ease(i / 100) for i in range(101)]
        self.assertEqual(samples, sorted(samples))
        self.assertAlmostEqual(samples[0], 0)
        self.assertAlmostEqual(samples[-1], 1)


class PageMotionTests(HiddenTk):
    def setUp(self):
        super().setUp()
        self.swap = PageSwap()
        self.motion = PageMotion(self.root, self.swap)
        self.host = self.visible(tk.Frame(self.root))
        self.host.place(width=800, height=500)
        self.body = self.surface(self.host)
        self.root.update_idletasks()
        self.addCleanup(self.motion.finish)

    def surface(self, parent):
        viewport = self.visible(tk.Frame(parent))
        viewport.pack(fill="both", expand=True)
        body = self.visible(tk.Frame(viewport))
        self.motion.mount(body)
        return body

    def enter(self, body, *, enabled=True, scale=1):
        with self.motion.hold(self.host, body, enabled=enabled, scale=scale) as enter:
            enter()

    @staticmethod
    def x(body):
        return int(body.place_info()["x"])

    def test_first_position_is_covered_then_one_shared_clock_moves_only_x(self):
        with self.motion.hold(self.host, self.body, enabled=True, scale=1.25) as enter:
            self.assertEqual(len(self.host.place_slaves()), 1)
            enter()
            self.assertEqual(self.x(self.body), 21)
            self.assertIsNone(self.clock._timer)
            self.now += .5  # a slow first layout must not consume the tween
        self.assertFalse(self.host.place_slaves())
        geometry = self.body.place_info()
        geometry.pop("x")
        offsets = []
        for _ in range(5):
            self.step(.025)
            frame = self.body.place_info()
            offsets.append(int(frame.pop("x")))
            self.assertEqual(frame, geometry)
        self.assertGreater(len(set(offsets)), 3)
        self.assertEqual(offsets, sorted(offsets, reverse=True))
        self.step(.2)
        self.assertEqual(self.x(self.body), 0)
        self.assertIsNone(self.clock._timer)

    def test_second_surface_replaces_first_without_cancelling_scroll(self):
        nested = self.surface(self.body)
        self.root.update_idletasks()
        self.clock.tween(nested, "scroll", 0, 1, duration=1, frame=lambda _: None)
        self.enter(self.body)
        self.step(.04)
        self.enter(nested)
        self.assertEqual((self.x(self.body), self.x(nested)), (0, 17))
        self.step(.04)
        self.assertLess(self.x(nested), 17)
        self.motion.before_hide(self.body)
        self.assertEqual(self.x(nested), 0)
        self.assertIsNotNone(self.clock._lookup((nested, "scroll")))
        self.step(1)
        self.assertIsNone(self.clock._timer)

    def test_hidden_reduced_or_unresolved_navigation_stays_at_rest(self):
        self.enter(self.body, enabled=False)
        self.assertIsNone(self.clock._timer)
        with self.motion.hold(self.host, self.body, enabled=True, scale=1):
            pass  # independent mode deferred or redirected to the same page
        self.assertIsNone(self.clock._timer)
        self.enter(self.body)
        self.step(.03)
        self.clock.set_animation_enabled(False)
        self.assertEqual(self.x(self.body), 0)
        self.enter(self.body)
        self.assertIsNone(self.clock._timer)
        self.clock.set_animation_enabled(True)
        self.body.winfo_viewable = lambda: False
        self.enter(self.body)
        self.assertEqual(self.x(self.body), 0)
        self.assertIsNone(self.clock._timer)

    def test_pointer_handoff_preserves_the_pressed_target_and_other_bindings(self):
        self.root.bind("<Motion>", lambda _: None, add="+")
        original = self.root.bind("<Motion>")
        child = self.visible(tk.Button(self.body))
        self.enter(self.body)
        self.motion._input(SimpleNamespace(widget=child, type=tk.EventType.ButtonPress, num=1))
        self.step(.33)
        self.assertEqual(self.x(self.body), 17)
        self.assertIsNone(self.clock._timer)
        self.motion._release(SimpleNamespace(widget=child, type=tk.EventType.ButtonRelease))
        self.assertEqual(self.x(self.body), 0)
        self.assertEqual(self.root.bind("<Motion>"), original)
        combo = ttk.Combobox(self.body)
        self.enter(self.body)
        self.motion._input(SimpleNamespace(widget=combo, type=tk.EventType.ButtonPress, num=1))
        self.assertEqual(self.x(self.body), 0)
        self.assertEqual(self.root.bind("<Motion>"), original)

    def test_cover_crossing_is_not_input_and_stale_press_is_released(self):
        button = self.visible(tk.Button(self.body))
        self.enter(self.body)
        x, y = self.motion._pointer
        crossing = SimpleNamespace(widget=self.body.master, type=tk.EventType.Enter, x_root=x, y_root=y)
        self.motion._input(crossing)
        self.assertEqual(self.x(self.body), 17)
        crossing.x_root += 1
        self.motion._input(crossing)
        self.assertEqual(self.x(self.body), 0)
        self.enter(self.body)
        self.motion._input(SimpleNamespace(widget=button, type=tk.EventType.ButtonPress, num=1))
        button.destroy()
        self.step(.03)
        self.assertEqual(self.x(self.body), 0)
        self.assertIsNone(self.clock._timer)

    def test_unmapped_canvas_window_is_invalidated_in_place_under_the_cover(self):
        area = ScrollArea(self.body)
        area.pack(fill="both", expand=True)
        combo = ttk.Combobox(area.inner)
        combo.pack()
        self.motion.prepare_page(self.body, showing=False)
        binding = combo.bind("<Down>")
        self.assertTrue(binding)
        canvas = self.visible(area.canvas)
        canvas.configure(scrollregion=(0, 0, 800, 2400))
        canvas.yview_moveto(.25)
        self.root.update_idletasks()
        before = canvas.yview()
        item = area._win_id
        point = canvas.coords(item)
        self.assertFalse(area.inner.winfo_ismapped())
        with patch.object(canvas, "coords", wraps=canvas.coords) as coords:
            with self.motion.hold(self.host, self.body, enabled=True, scale=1):
                self.motion.prepare_page(self.body, showing=True)
                coords.assert_called_with(item, *point)
                self.assertTrue(self.host.place_slaves())
        self.assertEqual(combo.bind("<Down>"), binding)
        self.assertEqual(canvas.coords(item), point)
        self.assertEqual(canvas.yview(), before)

    def test_destroyed_during_initial_layout_never_starts_a_tween(self):
        with self.motion.hold(self.host, self.body, enabled=True, scale=1) as enter:
            enter()
            self.root.after_idle(self.body.destroy)
        self.assertFalse(self.body.winfo_exists())
        self.assertFalse(self.host.place_slaves())
        self.assertIsNone(self.clock._timer)

    def test_unmap_and_exception_restore_the_viewport(self):
        self.enter(self.body)
        self.motion._unmapped(SimpleNamespace(widget=self.root))
        self.assertEqual(self.x(self.body), 0)
        with self.assertRaisesRegex(RuntimeError, "layout"):
            with self.motion.hold(self.host, self.body, enabled=True, scale=1) as enter:
                enter()
                raise RuntimeError("layout")
        self.assertEqual(self.x(self.body), 0)
        self.assertFalse(self.host.place_slaves())
        self.assertIsNone(self.clock._timer)

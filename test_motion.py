"""Tk integration tests. No window is ever mapped by this suite."""
import gc
import threading
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ui_kit as ui


class HiddenTk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(gc.collect)

    def setUp(self):
        self.root = self.new_root()
        self.clock = ui.MotionClock.for_widget(self.root)
        self.now = 10.
        # Drive both the animation frames and notification expiry in tests.
        for source in ("ui_kit._clock", "ui_kit.MotionClock._now"):
            timer = patch(source, side_effect=lambda: self.now)
            timer.start()
            self.addCleanup(timer.stop)

    def new_root(self):
        root = tk.Tk()
        root.withdraw()
        root.update_idletasks()
        self.addCleanup(root.destroy)
        self.addCleanup(root.update_idletasks)
        return root

    def visible(self, widget):
        # Exercise the mapped code paths on real canvases without deiconifying.
        widget.winfo_viewable = lambda: True
        return widget

    def step(self, elapsed):
        self.now += elapsed
        self.assertIsNotNone(self.clock._timer)
        epoch = self.clock._epoch
        # Take this Tcl job out of the queue exactly as the event loop would.
        self.clock._host.after_cancel(self.clock._timer)
        self.clock._tick(epoch)


class ClockTests(HiddenTk):
    def test_one_timer_per_interpreter_and_host_transfer(self):
        top = tk.Toplevel(self.root)
        top.withdraw()
        other = self.new_root()
        a = self.visible(tk.Frame(self.root))
        b = self.visible(tk.Frame(top))
        self.assertIs(ui.MotionClock.for_widget(b), self.clock)
        self.assertIsNot(ui.MotionClock.for_widget(other), self.clock)
        with self.assertRaises(ValueError):
            self.clock.pulse(other, "wrong", lambda _: None)
        baseline = set(self.root.tk.call("after", "info"))
        self.clock.pulse(a, "a", lambda _: None)
        self.clock.pulse(b, "b", lambda _: None)
        self.assertEqual(set(self.root.tk.call("after", "info"))-baseline, {self.clock._timer})
        a.destroy()
        self.assertIs(self.clock._host, b)
        self.assertEqual(len(self.clock._jobs), 1)
        top.destroy()
        self.assertIsNone(self.clock._timer)
        self.assertEqual(set(self.root.tk.call("after", "info")), baseline)

    def test_real_tcl_dispatch_skips_delayed_frames(self):
        child = self.visible(tk.Frame(self.root))
        calls = []
        self.clock.tween(child, "x", 10, 42, duration=.19, frame=calls.append)
        self.now += 1
        # Fire the actual Tcl command without a nested update or a visible window.
        token = self.clock._timer
        command = self.root.tk.call("after", "info", token)[0]
        self.root.tk.call("after", "cancel", token)
        self.root.tk.call(command)
        self.assertEqual(calls, [42])
        self.assertIsNone(self.clock._timer)

    def test_callback_retargets_cancels_and_destroys(self):
        a, b = [self.visible(tk.Frame(self.root)) for _ in range(2)]
        seen = []
        def redirect(value):
            self.assertIsNone(self.clock._timer)
            b.destroy()
            self.clock.cancel(a, "repeat")
            self.clock.tween(a, "base", value, 7, duration=.1, frame=seen.append)
        self.clock.tween(a, "base", 0., 1., frame=redirect)
        self.clock.pulse(a, "repeat", lambda _: seen.append("stale"))
        self.clock.pulse(b, "doomed", lambda _: seen.append("destroyed"))
        self.step(.02)
        self.assertEqual(seen, [])
        self.assertEqual(len(self.clock._jobs), 1)
        self.step(.2)
        self.assertEqual(seen, [7])
        self.assertIsNone(self.clock._timer)

    def test_error_is_reported_and_sibling_completes(self):
        a = self.visible(tk.Frame(self.root))
        self.root.report_callback_exception = Mock()
        sibling = Mock()
        self.clock.pulse(a, "bad", Mock(side_effect=ValueError("paint error")))
        self.clock.tween(a, "ok", 0, 1, frame=sibling)
        self.step(.02)
        self.root.report_callback_exception.assert_called_once()
        self.step(.2)
        sibling.assert_called_with(1)
        self.assertIsNone(self.clock._timer)

    def test_unmap_and_dequeued_callback_cannot_replay(self):
        a = self.visible(tk.Frame(self.root))
        seen = []
        self.clock.tween(a, "normal", 1, 3, frame=seen.append)
        old = self.clock._epoch
        a.winfo_viewable = lambda: False
        self.clock._unmapped(SimpleNamespace(widget=a))
        self.clock._tick(old)
        self.assertEqual(seen, [])
        self.assertIsNone(self.clock._timer)
        self.visible(a)
        self.clock._mapped(SimpleNamespace(widget=a))
        self.clock._tick(old)
        self.assertEqual(seen, [3])
        self.assertIsNone(self.clock._timer)

    def test_window_unmap_stops_only_its_own_children(self):
        a = self.visible(tk.Frame(self.root))
        top = tk.Toplevel(self.root)
        top.withdraw()
        b = self.visible(tk.Frame(top))
        output = []
        self.clock.tween(a, "base", 0., 1., frame=output.append)
        self.clock.tween(b, "base", 0., 2., frame=output.append)
        self.clock._unmapped(SimpleNamespace(widget=self.root))
        self.assertIs(self.clock._host, b)
        self.step(.3)
        self.assertEqual(output, [2.])
        self.clock._mapped(SimpleNamespace(widget=a))
        self.assertEqual(output, [2., 1.])

    def test_visibility_rechecked_even_if_unmap_is_late(self):
        a = self.visible(tk.Frame(self.root))
        frame = Mock()
        self.clock.tween(a, "slide", 0., 1., frame=frame)
        a.winfo_viewable = lambda: False
        self.step(.02)
        frame.assert_not_called()
        self.assertFalse(self.clock._jobs)
        self.clock.cancel(a)
        self.visible(a)
        self.clock._mapped(SimpleNamespace(widget=a))
        frame.assert_not_called()

    def test_suspend_and_reduce_preserve_business_deadlines(self):
        a = self.visible(tk.Frame(self.root))
        deadline = self.root.after(60000, lambda: None)
        calls = []
        self.clock.tween(a, "base", 0., 1., frame=calls.append)
        self.clock.tween(a, "overscan", 0., 2., restore=False, frame=calls.append)
        old = self.clock._epoch
        self.clock.suspend()
        self.clock._tick(old)
        self.assertEqual(calls, [])
        self.assertFalse(self.clock._jobs)
        self.clock.resume()
        self.assertEqual(calls, [1.])
        self.clock.tween(a, "base", 1., 5., frame=calls.append)
        old = self.clock._epoch
        self.clock.reduce_motion = True
        self.clock._tick(old)
        self.assertEqual(calls, [1., 5.])
        self.assertIn(deadline, self.root.tk.call("after", "info"))
        self.assertIsNone(self.clock._timer)
        self.root.after_cancel(deadline)

    def test_legacy_reversal_settle_and_paint(self):
        chip = self.visible(ui.FilterChip(self.root, "区域"))
        chip.set_animation_enabled(True)
        chip.set_selected(True)
        chip.set_selected(False)
        self.assertFalse(chip._animating)
        chip.set_selected(True)
        self.step(.03)
        current = chip._current
        chip.set_selected(False)
        self.assertEqual(chip._current, current)
        with patch.object(chip, "_frame", wraps=chip._frame) as draw:
            chip.cancel_motion(settle=True, paint=False)
            draw.assert_not_called()
            self.assertEqual(chip._current, chip._goal)
            chip.cancel_motion(settle=True, paint=True)
            draw.assert_called_once_with(chip._goal)
        chip.set_selected(True)
        chip.set_animation_enabled(False)
        self.assertEqual(chip._current, chip._goal)
        self.assertIsNone(chip._animation_job)
        self.assertTrue(chip.label.cget("text").startswith("✓"))

    def test_thread_guard_precedes_any_tcl_access(self):
        errors = []
        def worker():
            for method in (lambda: ui.MotionClock.for_widget(self.root), self.clock.suspend,
                           lambda: self.clock.cancel(self.root), lambda: self.clock.pulse(self.root, "x", print)):
                try:
                    method()
                except RuntimeError as exc:
                    errors.append(str(exc))
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(errors, ["Tk motion is confined to the main thread"]*4)

    def test_interpolators_and_curves(self):
        for curve in (ui.ease_out_cubic, ui.ease_out_quint):
            points = [curve(n/100) for n in range(-10, 111)]
            self.assertEqual(points, sorted(points))
            self.assertEqual((points[0], points[-1]), (0., 1.))
        self.assertLessEqual(max(ui.ease_out_back_soft(i/1000) for i in range(1001)), 1.03)
        self.assertEqual([ui.pulse_wave(t) for t in (0., .5, 1.)], [0., 1., 0.])
        sample = ui.interpolate_fields(ui.interpolate_number, ui.mix_color)
        self.assertEqual(sample((1, "#000000"), (3, "#ffffff"), .5), (2., "#808080"))
        self.assertEqual(ui.mix_color("#000000", "#ffffff", 1.03), "#ffffff")

    def test_navigation_focus_uses_display_order_without_activating_a_page(self):
        rail = tk.Frame(self.root)
        opened = Mock()
        first, second, third = [self.visible(ui.NavRailItem(rail, "home", title, opened))
                                for title in ("设置", "首页", "策略组")]
        for item in (second, third, first):
            item.pack()
            item.focus_set = Mock()
            self.assertFalse(self.root.tk.getboolean(item.pill.cget("takefocus")))
        second._focus_neighbor(SimpleNamespace(keysym="Down"))
        third.focus_set.assert_called_once_with()
        third._focus_neighbor(SimpleNamespace(keysym="End"))
        first.focus_set.assert_called_once_with()
        first._focus_neighbor(SimpleNamespace(keysym="Home"))
        second.focus_set.assert_called_once_with()
        opened.assert_not_called()
        first._focused = True
        nav = ui.NavRail(rail, (first, second, third))
        nav._selected = 1
        third.focus_set.reset_mock()
        nav.select(2, animate=False)
        third.focus_set.assert_called_once_with()
        nav.destroy()

    def test_settings_tab_press_has_feedback_and_dragging_out_does_not_select(self):
        action = Mock()
        tabs = ui.SegmentedControl(self.root, (("c", "连接"), ("r", "分流")),
                                   value="c", command=action, focus_on_click=True)
        tabs.focus_set = Mock()
        x, w = tabs._metrics[1]
        event = SimpleNamespace(x=x+w//2, y=8)
        tabs._press(event)
        self.assertEqual(tabs.itemcget(tabs._labels[1], "fill"), tabs._palette["chart"])
        tabs._release(SimpleNamespace(x=-1))
        self.assertEqual(tabs.get(), "c")
        tabs.focus_set.assert_not_called()
        action.assert_not_called()
        tabs._press(event)
        tabs._release(event)
        tabs.focus_set.assert_called_once_with()
        action.assert_called_once_with("r")
        self.assertIsNone(tabs._pressed)

    def test_nav_coalesces_layout_in_existing_gutter(self):
        rail = self.visible(tk.Frame(self.root, width=82))
        children = [self.visible(ui.NavRailItem(rail, "home", title)) for title in ("首页", "日志")]
        for i, child in enumerate(children):
            child.winfo_height = lambda: 36
            child.winfo_rooty = lambda i=i: 50*i
        nav = ui.NavRail(rail, children)
        nav.set_animation_enabled(True)
        nav.select(0)
        self.root.update_idletasks()
        nav.select(1)
        token = nav._layout
        for _ in range(80):
            nav.relayout()
        self.assertEqual(nav._layout, token)
        self.root.update_idletasks()
        self.step(.11)
        self.assertTrue(18 < nav._position+rail.winfo_rooty() < 68)
        self.step(.17)
        self.assertEqual(nav._position, 68-rail.winfo_rooty())
        # A layout change moves the selected label immediately, without
        # showing the marker at another page for the duration of a tween.
        children[1].winfo_rooty = lambda: 104
        nav.relayout()
        self.root.update_idletasks()
        self.assertEqual(nav._position, 122-rail.winfo_rooty())
        self.assertIsNone(self.clock._lookup((rail, "rail")))
        nav.select(0, animate=False)
        nav.relayout()
        self.root.update_idletasks()
        self.assertEqual(nav._position, 18-rail.winfo_rooty())
        self.assertIsNone(self.clock._lookup((rail, "rail")))
        self.assertEqual(nav.track.type(nav._bar), "image")
        self.assertGreaterEqual(int(nav.track.place_info()["width"]), 4)
        self.assertLessEqual(int(nav.track.place_info()["x"])+nav._thickness, 10)
        self.assertEqual(int(rail.cget("width")), 82)
        nav.relayout()
        nav.destroy()
        self.assertIsNone(nav._layout)
        self.assertFalse(self.clock._jobs)

    def test_reveal_reverses_and_reduced_motion_finishes_immediately(self):
        panel = self.visible(ui.RevealPanel(self.root))
        tk.Label(panel.body, text="详情", height=4).pack()
        self.root.update_idletasks()
        panel.set_animation_enabled(True)
        panel.set_open(True)
        self.step(.06)
        panel.winfo_height = lambda: panel._height
        panel.set_open(False)
        panel.set_animation_enabled(False)
        self.assertFalse(panel.body.winfo_manager())
        self.assertIsNone(self.clock._timer)
        panel.set_open(True)
        self.assertEqual(panel.body.winfo_manager(), "pack")
        self.assertIsNone(self.clock._timer)

"""Deterministic page entrance tests on the project's withdrawn Tk fixture."""

import tkinter as tk
from tkinter import ttk
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from page_motion import PageMotion, panel_ease
from page_deck import PageDeck
from test_motion import HiddenTk
from ui_kit import PageSwap, PillButton, ScrollArea, SectionScroll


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
        self.assertEqual(self.x(self.body), 0)
        self.assertIsNone(self.clock._timer)

    def test_long_press_cannot_strand_the_page_when_the_binding_consumes_release(self):
        for action in ("destroy", "unmap", "release"):
            button = self.visible(tk.Button(self.body))
            button.bind("<ButtonRelease-1>", lambda e: "break")
            original = button.bindtags()
            self.enter(self.body)
            self.motion._input(SimpleNamespace(widget=button, type=tk.EventType.ButtonPress, num=1))
            self.step(.4)
            self.assertEqual(self.x(self.body), 17)
            self.assertIsNone(self.clock._timer)
            if action == "destroy":
                button.destroy()
            elif action == "unmap":
                # The withdrawn fixture has never mapped this child. Force
                # creation of its native window for Tcl's generated event.
                button.winfo_id()
                button.event_generate("<Unmap>")
            else:
                # The fixture has no visible X/Windows target for a physical
                # release. Execute the private tag's hook before the widget.
                self.motion._defer_release(SimpleNamespace(widget=button))
                self.assertEqual(self.x(self.body), 17)
            self.root.update_idletasks()
            if button.winfo_exists():
                self.assertEqual(button.bindtags(), original)
            self.assertIsNone(self.motion._pressed)
            self.assertIsNone(self.motion._release_job)
            self.assertEqual(self.x(self.body), 0)

    def test_restore_pending_width_before_showing_a_resized_scroll_area(self):
        area = ScrollArea(self.body)
        canvas = self.visible(area.canvas)
        area._applied_width = 801
        after = []
        with patch.object(area.canvas_window, "winfo_ismapped", return_value=True), \
                patch.object(canvas, "winfo_width", return_value=694):
            self.motion.prepare_page(self.body, showing=True, after_layout=after)
            area._schedule_width(SimpleNamespace(width=700))
            self.assertIsNotNone(area._width_job)
            self.assertEqual(area._applied_width, 801)
            after[0]()
            self.assertEqual(area._applied_width, 694)
            self.assertIsNone(area._width_job)
            self.assertEqual(int(canvas.itemcget(area._win_id, "width")), 694)
            area.destroy()
            after[0]()

    def test_busy_pulse_resumes_only_while_still_requested(self):
        label = self.visible(tk.Label(self.body))
        values = []
        self.clock.pulse(label, "busy", values.append)
        self.clock.suspend()
        self.assertIsNone(self.clock._timer)
        self.clock.resume()
        self.step(.07)
        self.assertGreater(values[-1], 0)
        self.clock.suspend()
        self.clock.cancel(label, "busy")
        self.clock.resume()
        self.assertIsNone(self.clock._timer)

    def test_reveal_flushes_latest_state_without_waking_an_inactive_section(self):
        deck = PageDeck(self.body, on_reveal=self.clock.resume_panel)
        page = self.visible(tk.Frame(self.body))
        label = self.visible(tk.Label(page))
        other = self.visible(tk.Frame(page))
        values, pulses, hidden = [], [], []
        deck.mark_hidden(other, True)
        self.clock.pulse(label, "busy", pulses.append)
        deck.mark_hidden(page, True)
        self.step(.08)
        self.assertFalse(pulses)
        for end in (1, 2):
            self.clock.tween(label, "status", 0, end, frame=values.append)
        self.clock.tween(other, "status", 0, 3, frame=hidden.append)
        self.assertIsNone(self.clock._timer)
        deck.reveal(page)
        self.root.update_idletasks()
        self.assertEqual(values, [2])
        self.assertFalse(hidden)
        self.step(.05)
        self.assertTrue(pulses)
        self.clock.cancel(label, "busy")
        deck.reveal(other)
        self.root.update_idletasks()
        self.assertEqual(hidden, [3])
        self.assertIsNone(self.clock._timer)

    def test_reveal_respects_reduced_motion_and_canceled_pulses(self):
        deck = PageDeck(self.body, on_reveal=self.clock.resume_panel)
        panel = self.visible(tk.Frame(self.body))
        deck.mark_hidden(panel, True)
        values = []
        self.clock.pulse(panel, "gone", lambda t: self.fail("canceled pulse"))
        self.clock.cancel(panel, "gone")
        self.clock.pulse(panel, "busy", values.append)
        self.clock.set_animation_enabled(False)
        deck.reveal(panel)
        deck.reveal(panel)
        self.root.update_idletasks()
        self.assertEqual(values, [0])
        self.assertIsNone(self.clock._timer)

    def test_preserve_live_page_through_layout_without_caching_pixels_or_running_timers(self):
        deck = PageDeck(self.body)
        previous = self.visible(tk.Frame(self.body))
        previous.place(x=0, y=0, width=300, height=200)
        self.root.update_idletasks()
        deck.layers[previous] = 1
        observed = []
        alarm = self.root.after(0, lambda: observed.append("timer"))
        self.addCleanup(self.root.after_cancel, alarm)
        images = self.root.tk.call("image", "names")
        with self.swap.hold(self.host, front=deck.front(previous), defer=True) as ready:
            deck.hide(previous)
            self.root.after_idle(lambda: observed.append("layout"))
            ready.append(lambda: observed.append(self.x(previous)))
        self.assertEqual(observed, ["layout", 0])
        self.assertLess(self.x(previous), 0)
        self.assertEqual(images, self.root.tk.call("image", "names"))
        self.assertFalse(self.swap._covers or self.swap._busy or self.swap._pending)

    def test_same_button_state_keeps_feedback_but_command_updates(self):
        button = PillButton(self.body, text="Save")
        action = lambda: None
        with patch.object(button, "_layout_caption", wraps=button._layout_caption) as layout:
            button.configure(state="normal", command=action)
            layout.assert_not_called()
            self.assertIs(button._command, action)
            button.configure(state="disabled")
            self.assertTrue(button._disabled)
            self.assertTrue(layout.called)
            layout.reset_mock()
            button.configure(state="disabled")
            layout.assert_not_called()

    def test_switch_then_destroy_cancels_pending_height_adjustment(self):
        area = SectionScroll(self.body, PageDeck(self.body))
        a, b = tk.Frame(area.inner), tk.Frame(area.inner)
        area.show((a,))
        first = area._fit_job
        area.show((b,))
        last = area._fit_job
        self.assertIsNotNone(last)
        self.assertNotIn(first, self.root.tk.call("after", "info"))
        area.destroy()
        self.assertNotIn(last, self.root.tk.call("after", "info"))

    def test_section_scroll_positions_survive_a_short_tab_and_immediate_reversals(self):
        area = SectionScroll(self.body, PageDeck(self.body))
        area.place(width=480, height=220)
        first = tk.Frame(area.inner, width=450, height=820)
        second = tk.Frame(area.add_section(), width=400, height=1140)
        short = tk.Frame(area.add_section(), width=400, height=90)
        for card, offset in ((first, 136), (second, 304), (short, 0)):
            area.show((card,))
            self.root.update_idletasks()
            area._set_scrollregion((0, 0, 472, area.inner.winfo_reqheight()))
            area.jump(offset / area.inner.winfo_reqheight())
            self.assertEqual(round(area.canvas.canvasy(0)), offset)
        for card, expected in ((first, 136), (second, 304), (short, 0), (second, 304)):
            area._wheel_remainder = 87
            area.show((card,))
            self.assertEqual(round(area.canvas.canvasy(0)), expected)
            self.assertEqual(area._wheel_remainder, 0)
        area.show((first,), from_top=True)
        self.assertEqual(area.canvas.canvasy(0), 0)
        area.show((second,))
        self.assertEqual(round(area.canvas.canvasy(0)), 304)
        area.show((second,), from_top=True)
        self.assertEqual(area.canvas.canvasy(0), 0)

    def test_form_reveal_moves_only_the_excess_and_never_moves_a_parked_view(self):
        area = self.visible(ScrollArea(self.body))
        canvas = area.canvas
        field = self.visible(tk.Label(area.inner))
        save = self.visible(tk.Button(area.inner))
        with patch.object(canvas, "winfo_height", return_value=400), \
                patch.object(canvas, "winfo_rooty", return_value=100), \
                patch.object(canvas, "bbox", return_value=(0, 0, 504, 1000)), \
                patch.object(canvas, "yview", return_value=(.1, .5)), \
                patch.object(canvas, "yview_moveto") as move, \
                patch.object(field, "winfo_rooty", return_value=331), \
                patch.object(save, "winfo_rooty", return_value=612), \
                patch.object(save, "winfo_height", return_value=30):
            area.reveal(field, through=save)
            self.assertAlmostEqual(move.call_args.args[0], .252)
            move.reset_mock()
            with patch.object(save, "winfo_rooty", return_value=451):
                area.reveal(field, through=save)
            with patch("ui_kit.parked", return_value=True):
                area.reveal(field, through=save)
            move.assert_not_called()

    def test_section_changes_measure_the_right_card_and_never_replace_the_canvas_window(self):
        area = SectionScroll(self.body, PageDeck(self.body))
        area.pack(fill="both", expand=True)
        first = area.inner
        second = area.add_section()
        mode = tk.Frame(first, width=200, height=47)
        connection = tk.Frame(first, width=200, height=163)
        update = tk.Frame(first, width=200, height=302)
        policy = tk.Frame(second, width=200, height=117)
        for cards in ((mode, connection), (update, mode), (policy,), (mode, connection)):
            area.show(cards)
            self.root.update_idletasks()
            self.assertIs(area.inner, cards[0].master)
            self.assertEqual(tuple(area.inner.pack_slaves()), cards)
            self.assertEqual(str(area.canvas.itemcget(area._win_id, 'window')), str(area.canvas_window))
            self.assertEqual(area.canvas_window.winfo_reqheight(), area.inner.winfo_reqheight())
            self.assertEqual(area.canvas_window.winfo_reqheight(), sum(c.winfo_reqheight()+12 for c in cards))
        self.visible(area.canvas)
        with patch.object(area.canvas_window, 'winfo_ismapped', return_value=True), \
                patch.object(area.inner, 'winfo_ismapped', return_value=False), \
                patch.object(area.canvas, 'coords', wraps=area.canvas.coords) as coords:
            self.motion.prepare_page(self.body, showing=True)
            coords.assert_not_called()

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

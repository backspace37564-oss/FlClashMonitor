"""Operation isolation, priority, keyboard ownership and virtual identity."""
from dataclasses import FrozenInstanceError, asdict
import json
import pickle
import tkinter as tk
from types import SimpleNamespace as Event
import unittest
from unittest.mock import Mock, patch

from inventory_grid import CardBrowser, Entry
from test_motion import HiddenTk
from test_render_budget import contrast
import ui_kit as ui


class ButtonTests(HiddenTk):
    def test_busy_layers_debounce_and_result_serials(self):
        run = Mock()
        b = self.visible(ui.PillButton(self.root, "保存设置", run, "primary"))
        b.set_animation_enabled(True)
        size = b.cget("width"), b.cget("height")
        self.assertTrue(b.set_busy(1, "正在保存"))
        b._on_click()
        run.assert_not_called()
        self.assertTrue(b.flash_confirm(1, "✓ 已保存 ✔"))
        self.assertEqual(b._feedback_text, "已保存")
        b._layout_caption(Event(width=120, height=40))
        self.assertEqual(b.itemcget(b._message, "text"), "已保存")
        self.assertEqual(b.itemcget(b._mark, "state"), "disabled")
        self.assertEqual(b.find_withtag("confirm-stroke"), (b._mark,))
        self.assertEqual(b.type(b._mark), "image")
        self.assertEqual(b._stroke, 0.)
        self.step(.07)
        progress = b._stroke
        self.assertTrue(0 < progress < 1)
        b._layout_caption(Event(width=130, height=38))
        self.assertEqual(b._stroke, progress)
        self.step(.20)
        self.assertEqual(b._stroke, 1.)
        serial = b._sequence
        b.configure(state="disabled", text="重新核对并保存")
        self.assertEqual((b.cget("width"), b.cget("height")), size)
        self.assertTrue(b.set_busy(2))
        b._expire(1, serial)
        self.assertFalse(b.flash_error(1, "旧错误"))
        self.assertFalse(b.clear_feedback(1))
        self.assertEqual(b._feedback, "busy")
        self.assertTrue(b.flash_error(2, "写入失败"))
        deadline = b._deadline
        b._expire(2, b._sequence)
        self.assertNotIn(deadline, self.root.tk.call("after", "info"))
        self.assertEqual(b.label.cget("text"), "重新核对并保存")
        self.assertTrue(b._disabled)
        self.assertEqual(b._feedback, "")
        self.assertFalse(b.set_busy(1))
        self.assertFalse(b.flash_confirm(2, "迟到"))
        b._on_click()
        run.assert_not_called()
        b.configure(state="normal")
        b._on_click()
        run.assert_called_once()

    def test_fixed_press_and_tone_polarity(self):
        b = ui.PillButton(self.root, "连接", variant="primary")
        b.set_animation_enabled(False)
        for base in ui.THEMES.values():
            for name in ui.ACCENTS:
                p = ui.palette_for(base, name)
                b.apply_theme(p)
                b._on_enter()
                area = (b.cget("width"), b.cget("height"))
                y = b.coords(b._caption)[1]
                b._on_press()
                self.assertEqual(b.coords(b._caption)[1], y+1)
                self.assertEqual(b._current, (p["primary_pressed"], p["primary_fg"]))
                self.assertGreaterEqual(contrast(*b._current), 4.67)
                b._on_click()
                self.assertEqual(b.coords(b._caption)[1], y)
                self.assertEqual((b.cget("width"), b.cget("height")), area)

    def test_reduced_motion_still_has_one_feedback_deadline(self):
        b = self.visible(ui.PillButton(self.root, "复制"))
        b.set_animation_enabled(False)
        b.flash_confirm(1, "已复制")
        first = b._deadline
        self.assertIn(first, self.root.tk.call("after", "info"))
        b.flash_confirm(2, "再次复制")
        self.assertNotIn(first, self.root.tk.call("after", "info"))
        self.assertIsNone(self.clock._timer)
        deadline = b._deadline
        b.destroy()
        self.assertNotIn(deadline, self.root.tk.call("after", "info"))

    def test_hidden_button_flash_creates_zero_timers(self):
        b = ui.PillButton(self.root, "复制")
        b.set_animation_enabled(True)
        before = set(self.root.tk.call("after", "info"))
        self.assertTrue(b.set_busy(1, "复制中"))
        self.assertTrue(b.flash_confirm(1, "已复制"))
        self.assertIsNone(b._deadline)
        self.assertEqual(b._feedback, "")
        self.assertIsNone(b._op_id)
        self.assertEqual(set(self.root.tk.call("after", "info")), before)
        self.assertTrue(b.flash_error(2, "失败"))
        self.assertIsNone(b._deadline)
        self.assertEqual(set(self.root.tk.call("after", "info")), before)


class ToastTests(HiddenTk):
    def manager(self):
        self.visible(self.root)
        manager = ui.ToastManager(self.root)
        self.addCleanup(manager.destroy)
        manager.set_animation_enabled(True)
        return manager

    def test_confirmed_retry_retires_only_its_previous_noninteractive_failure(self):
        m = self.manager()
        self.assertTrue(m.show("local/start", "启动失败", tone="error", op_id=10))
        self.assertFalse(m.clear_resolved_error("local/stop", 11))
        self.assertFalse(m.clear_resolved_error("local/start", 9))
        self.assertFalse(m.clear_resolved_error("local/start", 10))
        self.assertFalse(m.show("local/refresh", "订阅更新失败", tone="error", op_id=11))
        self.assertTrue(m.clear_resolved_error("local/start", 12))
        self.assertEqual(m.current.key, "local/refresh")
        self.assertFalse(m.show("local/start", "启动失败", tone="error", op_id=13))
        self.assertTrue(m.clear_resolved_error("local/start", 14))
        m.dismiss()
        self.assertIsNone(m.current)
        self.assertTrue(m.show("local/start", "有待恢复的设置", tone="error", op_id=17,
                               action=("恢复", Mock())))
        self.assertFalse(m.clear_resolved_error("local/start", 18))

    def test_priority_queue_update_and_escape_order(self):
        m = self.manager()
        widget = m.toast
        m.show("copy", "已复制", tone="success")
        self.assertTrue(m.show("restore", "尚未恢复", tone="warn", action=("复查", Mock()), op_id=3))
        self.assertFalse(m.show("load", "已刷新"))
        self.assertTrue(m.show("save", "保存失败", tone="error"))
        self.assertFalse(m.show("update", "已刷新"))
        self.assertFalse(m.show("save", "普通状态刷新"))
        self.assertTrue(m.update("save", detail="需要核对"))
        self.assertIs(widget, m.toast)
        self.assertIsNone(m._timer)
        self.assertFalse(m.dismiss_if_unconsumed(consumed=True))
        self.assertEqual(m.current.key, "save")
        self.assertTrue(m.dismiss_if_unconsumed())
        self.assertEqual(m.current.key, "restore")
        self.assertFalse(m.update("restore", op_id=2, message="过期"))
        self.assertTrue(m.dismiss_if_unconsumed())
        self.assertFalse(m.dismiss_if_unconsumed())

    def test_mouse_only_action_and_stale_press(self):
        m = self.manager()
        action = Mock()
        with patch.object(m.toast, "focus_set") as focus, patch.object(m.toast, "grab_set") as grab:
            m.show("care", "等待核对", action=("核实", action))
            t = m.toast
            self.assertFalse(self.root.tk.getboolean(t.cget("takefocus")))
            x, y, r, b = t._action_box
            event = Event(x=(x+r)//2, y=(y+b)//2)
            t._press(event)
            m.update("care", message="重新核对")
            t._release(event)
            action.assert_not_called()
            t._press(event)
            t._release(event)
            action.assert_called_once_with()
            focus.assert_not_called()
            grab.assert_not_called()
            self.assertIsNone(m.current)

    def test_hide_pauses_remaining_and_stale_timeout_is_inert(self):
        m = self.manager()
        m.show("copy", "已复制", tone="success", timeout_ms=2000)
        serial = m._serial
        self.now += .45
        m._unmap(Event(widget=self.root))
        self.assertIsNone(m._timer)
        self.assertIsNone(self.clock._timer)
        self.now += 300
        m._expire(serial)
        self.assertAlmostEqual(m.remaining_ms, 1550)
        m.pause("hover")
        m._map(Event(widget=self.root))
        self.assertIsNone(m._timer)
        m.resume("hover")
        self.assertIsNotNone(m._timer)
        self.assertAlmostEqual(m.remaining_ms, 1550)
        m.set_animation_enabled(False)
        self.assertIsNone(self.clock._timer)
        self.assertIsNotNone(m._timer)
        m._stop()
        m._expire(m._serial)
        self.assertIsNone(m.current)

    def test_hover_pause_persists_across_queued_toast_promotion(self):
        m = self.manager()
        m.show("first", "第一条警告", tone="warn", timeout_ms=2500)
        m.show("second", "第二条警告", tone="warn", timeout_ms=2500)
        m.pause("hover")
        self.assertIsNone(m._timer)
        self.assertTrue(m.dismiss(key="first"))
        self.assertIsNotNone(m.current)
        self.assertEqual(m.current.key, "second")
        self.assertIn("hover", m._paused)
        self.assertIsNone(m._timer)
        m.resume("hover")
        self.assertIsNotNone(m._timer)
        self.assertTrue(m.dismiss(key="second"))
        self.assertNotIn("hover", m._paused)


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        self.store = ui.SwitchFeedbackStore()
        self.target = ui.SwitchTarget("classic", 7, 11, 19)
        self.secret = "unpublishable-source-token"
        self.receipt = self.make(1)
        self.evidence = dict(source_token=(self.secret,), generation=3, session=(7, self.secret), version=1)

    def make(self, op_id):
        return ui.InternalSwitchReceipt(op_id, self.target, source_token=(self.secret,),
                                        generation=3, session=(7, self.secret), launch_kind="manual")

    def resolve(self, receipt, **changes):
        args = dict(self.evidence, read_at=ui._clock())
        args.update(changes)
        return self.store.resolve(receipt, **args)

    def test_five_phases_require_readback_and_matching_snapshot(self):
        events = []
        unsubscribe = self.store.subscribe(lambda op, view: events.append((op, view.phase if view else None)))
        self.assertEqual(self.store.begin(self.receipt).phase, "switching")
        for changes in (dict(session=()), dict(generation=4), dict(source_token=("new",)),
                        dict(read_at=self.receipt.started_at-1), dict(observed=ui.SwitchTarget("classic", 9, 11, 19))):
            self.assertIsNone(self.resolve(self.receipt, **changes))
        self.assertEqual(self.resolve(self.receipt).phase, "pending_verify")
        self.assertIsNone(self.resolve(self.receipt, observed=self.target))
        # An exception on write is superseded by a later, positive readback.
        view = self.resolve(self.receipt, observed=self.target, failed=True, version=2)
        self.assertEqual(view.phase, "confirmed")
        self.assertIsNone(self.resolve(self.receipt, failed=True, version=3))
        second = self.make(2)
        self.store.begin(second)
        self.assertEqual(self.resolve(second, failed=True).phase, "failed")
        third = self.make(3)
        self.store.begin(third)
        self.assertEqual(self.resolve(third, saved=False, observed=self.target).phase, "partial_saved")
        self.assertFalse(self.store.clear(2))
        self.assertTrue(self.store.clear(3))
        self.assertEqual(events, [(1, "switching"), (1, "pending_verify"), (1, "confirmed"), (1, None),
                                  (2, "switching"), (2, "failed"), (2, None), (3, "switching"),
                                  (3, "partial_saved"), (3, None)])
        unsubscribe()
        with self.assertRaises(ValueError):
            self.store.clear(None)

    def test_private_receipt_cannot_be_projected_or_pickled(self):
        view = self.store.begin(self.receipt)
        self.assertNotIn(self.secret, repr(self.receipt)+repr(view)+json.dumps(asdict(view))+repr(self.store))
        with self.assertRaises(TypeError):
            pickle.dumps(self.receipt)
        with self.assertRaises(TypeError):
            asdict(self.receipt)
        with self.assertRaises(AttributeError):
            self.receipt.launch_kind = "other"
        with self.assertRaises(FrozenInstanceError):
            view.phase = "confirmed"
        with self.assertRaises(ValueError):
            ui.SwitchTarget("classic", 1, 2, self.secret)
        self.assertEqual(set(asdict(view)), {"operation_id", "target", "phase"})

    def test_late_result_from_replaced_session_is_ignored_even_if_it_echoes_its_evidence(self):
        self.store.begin(self.receipt)
        other = ui.SwitchTarget("classic", 8, 11, 19)
        new = ui.InternalSwitchReceipt(2, other, source_token=("new",), generation=4,
                                        session=(8,), launch_kind="manual")
        self.store.begin(new)
        self.assertIsNone(self.resolve(self.receipt, observed=self.target))
        self.assertIsNone(self.store.view(1))
        self.assertEqual(self.store.view(2).target, other)

    def test_old_operation_and_identity_collision_never_replace_new(self):
        self.store.begin(self.receipt)
        replacement = self.make(2)
        self.store.begin(replacement)
        self.assertIsNone(self.resolve(self.receipt, observed=self.target))
        self.assertIsNone(self.resolve(self.make(2), observed=self.target))
        self.assertIsNone(self.store.begin(self.receipt))
        self.assertEqual(self.store.view(2).phase, "switching")


class VirtualFeedbackTests(HiddenTk):
    def test_bounded_sweep_and_stable_selection(self):
        card = self.visible(ui.RouteStatusCard(self.root, "codex", "Codex"))
        card.set_animation_enabled(True)
        card.paint(350, 140)
        target = ui.SwitchTarget("classic", 1, 2, 3)
        view = ui.SwitchFeedbackView(7, target, "switching")
        self.assertFalse(card.set_switch_feedback(view))
        card.bind_switch_target(target)
        self.assertTrue(card.set_switch_feedback(view))
        self.step(.06)
        self.assertTrue(card.set_switch_feedback(ui.SwitchFeedbackView(7, target, "confirmed")))
        layer = card._feedback_layer
        x, y, r, b = layer.bounds
        for _ in range(12):
            self.step(.02)
            x1, y1, x2, y2 = card.bbox(layer._sweep)
            self.assertTrue(x < x1 < x2 < r and y < y1 < y2 < b)
            self.assertEqual(card.type(layer._sweep), "image")
        self.step(.041)
        self.assertIsNone(self.clock._timer)
        self.assertEqual(card.itemcget(layer._sweep, "state"), "hidden")
        self.assertEqual(layer.view.phase, "confirmed")
        self.assertFalse(card.clear_switch_feedback(6))
        self.assertTrue(card.clear_switch_feedback(7))
        self.assertFalse(card.find_withtag("switch-effect"))

    def test_six_hundred_rows_release_sweep_and_never_replay(self):
        grid = ui.NodeCardGrid(self.root)
        c = self.visible(grid.canvas)
        grid.set_animation_enabled(True)
        c.winfo_width, c.winfo_height = lambda: 920, lambda: 210
        targets = [ui.SwitchTarget("classic", 1, 3, i) for i in range(600)]
        rows = [(f"节点 {i}", "日本", "65 ms", "gray", "", False, "", "") for i in range(600)]
        grid.set_items(rows, context="profile", targets=targets)
        self.root.update_idletasks()
        layer = grid._feedback_layer
        grid.set_switch_feedback(ui.SwitchFeedbackView(1, targets[0], "confirmed"))
        self.step(.05)
        self.assertIsNotNone(layer.path)
        for n in (10, 30, 45, 80, 70, 40, 20):
            grid._scroll("moveto", n/100)
            self.root.update_idletasks()
            self.assertFalse(c.find_withtag("switch-effect"))
            self.assertIsNone(layer.path)
            self.assertNotIn(0, c._faces)
            self.assertLessEqual(len(c._faces), 21)
            self.assertLessEqual(len(c._pixels), 63)
            self.assertFalse(self.clock._jobs)
        grid.reveal("节点 0")
        self.root.update_idletasks()
        self.assertIn(0, c._faces)
        self.assertEqual(layer.view.phase, "confirmed")
        self.assertFalse(self.clock._jobs)
        grid.set_items(rows, context="other")
        self.root.update_idletasks()
        self.assertIsNone(layer.view)

    def test_wheel_accumulates_and_yields_to_real_scrollbar(self):
        canvas = self.visible(tk.Canvas(self.root))
        canvas.yview = Mock(return_value=(.4, .6))
        canvas.winfo_height = lambda: 240
        invalidated = Mock()
        wheel = ui.WheelMotion(canvas, invalidate=invalidated)
        wheel.set_animation_enabled(True)
        seen = []
        def move(fraction):
            seen.append(wheel.programmatic)
            wheel.observe(fraction, fraction+.2)
            canvas.yview.return_value = fraction, fraction+.2
        canvas.yview_moveto = move
        wheel.push(-60)
        self.assertIsNone(wheel._wheel_job)
        wheel.push(-60)
        wheel.push(-120)
        self.assertAlmostEqual(wheel._wheel_target, .44)
        self.step(.016)
        self.assertEqual(seen, [True])
        self.assertFalse(wheel.programmatic)
        self.assertIsNotNone(wheel._wheel_job)
        wheel.push(120)
        self.assertAlmostEqual(wheel._wheel_target, canvas.yview()[0]-.02)
        wheel.takeover()
        self.assertIsNone(self.clock._timer)
        wheel.push(120)
        wheel.jump(.3)
        self.assertEqual(canvas.yview()[0], .3)
        self.assertIsNone(wheel._wheel_job)
        self.assertTrue(invalidated.called)

    def test_inventory_keeps_overlap_and_releases_evicted_images(self):
        browser = CardBrowser(self.root, False, Mock())
        browser.scale = 1
        offset = 0
        browser.canvasy = lambda y: offset+y
        head = Entry((1, None), "来源", "600", "", None, "open", True, False, False)
        nodes = tuple(Entry((1, i), str(i), "来源", "日本", 45, "可切换", True, False, False)
                      for i in range(600))
        browser.present(((head, nodes),), False, 1, "")
        browser.paint(740, 230)
        initial = dict(browser._tags)
        offset = 130
        browser.paint(740, 230)
        overlap = browser._tags.keys() & initial.keys()
        self.assertTrue(overlap)
        self.assertTrue(all(initial[k] == browser._tags[k] for k in overlap))
        for offset in range(700, 13000, 800):
            browser.paint(740, 230)
            self.assertEqual(set(browser._faces), set(browser._tags.values()))
            self.assertLess(len(browser._pixels), 100)
        for tag in initial.values():
            self.assertFalse(browser.find_withtag(f"tile/{tag}"))
            self.assertFalse(browser.find_withtag(f"face/{tag}"))

    def test_scrolling_invalidates_candidates_and_navigation_takes_over(self):
        browser = CardBrowser(self.root, False, Mock())
        self.visible(browser)
        browser.set_animation_enabled(True)
        browser.yview = lambda: (.2, .4)
        browser.winfo_height = lambda: 200
        browser.hover, browser.down, browser._last_click = "old", "old", "old"
        browser._wheel(Event(delta=-120))
        self.assertEqual((browser.hover, browser.down, browser._last_click), (None, None, None))
        with patch.object(browser, "focus_set"):
            browser.locate((1, 1))
        self.assertIsNone(self.clock._timer)
        grid = ui.NodeCardGrid(self.root)
        grid._pressed_key = ("group", "old")
        grid._menu_node = "old"
        grid._scroll("moveto", .7)
        self.assertEqual(grid._pressed_key, (None, None))
        self.assertIsNone(grid._menu_node)

    def test_overview_slide_respects_visibility_reduce_motion_and_continues(self):
        from overview import Dashboard
        surface = Dashboard(self.root, Mock())
        surface._tab_item = surface.create_text(0, 0, text="")
        surface._tab_target = (200, 10)
        surface._slide_from = (0.0, 40.0)
        surface._animate = False
        surface.winfo_ismapped = lambda: True
        surface._step_slide()
        self.assertIsNone(surface._slide_job)
        self.assertIsNone(surface._slide_from)
        self.assertIsNone(self.clock._timer)
        self.assertEqual(surface.coords(surface._tab_item), [200.0, 10.0])

        surface._animate = True
        surface.winfo_ismapped = lambda: False
        surface._slide_from = (0.0, 40.0)
        surface._step_slide()
        self.assertIsNone(surface._slide_job)
        self.assertIsNone(self.clock._timer)

        surface.winfo_ismapped = lambda: True
        self.visible(surface)
        with patch("overview.time.monotonic", side_effect=[100.0, 100.09]):
            surface._slide_from = (100.0, 40.0)
            surface._step_slide()
            surface._slide_frame(140.0)
            self.assertEqual(surface._slide_from, (100.0, 140.0))
            surface._step_slide()
            self.assertEqual(surface.coords(surface._tab_item), [140.0, 10.0])
        surface._stop_slide()

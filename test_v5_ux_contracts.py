"""Isolated, withdrawn Tk integration and real temporary catalog transactions."""
import gc
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import tkinter as tk
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import classic_multisub
import main
import test_classic_resident as classic
import test_network_rescue as rescue_tests
import ui_kit as ui
from inventory_grid import Entry
from network_rescue import Advice
from overview_state import viewport_density
from standalone import capture_center
from standalone.desktop import Desktop
from subscription_summary import Profile, Subscription, profile_label
from test_render_budget import contrast


class ResidentMarkerTests(classic.ResidentFixture):
    def test_only_residency_changes_and_no_restart_or_active_provider_rewrite(self):
        state = self.apply_pins(local=(classic.EXTRA, classic.AMAZON))
        plan = state.make_plan((classic.EXTRA, classic.AMAZON), keep_private=state.keep_private,
                               flatten_private=state.flatten_private, resident_ids=())
        before = self.originals()
        active = self.scoped(classic.MAIN).read_bytes()
        with patch("flclash_setup.stop_flclash", side_effect=AssertionError("must not stop")):
            classic_multisub.cancel_resident_marker(self.root, plan, classic.TEMPLATE, valid=lambda: True)
        after = self.activate(classic.MAIN)
        self.assertFalse(after.resident.pins)
        self.assertEqual(after.extra_profile_ids, state.extra_profile_ids)
        self.assertEqual(before, self.originals())
        self.assertEqual(active, self.scoped(classic.MAIN).read_bytes())
        with self.assertRaises(ValueError):
            classic_multisub.cancel_resident_marker(self.root, plan, classic.TEMPLATE, valid=lambda: True)

    def test_marker_rejects_combination_change(self):
        state = self.apply_pins(local=(classic.EXTRA,))
        plan = state.make_plan((classic.EXTRA,), resident_ids=())
        before = self.snapshot()
        with self.assertRaises(ValueError):
            classic_multisub.cancel_resident_marker(self.root, plan, classic.TEMPLATE, valid=lambda: True)
        self.assertEqual(self.snapshot(), before)


class UXContracts(unittest.TestCase):
    def test_profile_id_survives_insert_remove_reorder_and_reload(self):
        def labels(ids):
            return {i: profile_label(Profile(i, "同名", Subscription(), False)) for i in ids}
        start = labels([101, 202, 303])
        for ids in ([303, 101, 202], [99, 202, 303], [101, 303], [101, 202, 303]):
            for i, text in labels(ids).items():
                if i in start:
                    self.assertEqual(text, start[i])
                    self.assertIn(str(i), text)

    def test_all_inventory_text_roles_meet_contrast_floor(self):
        for theme in ui.THEMES.values():
            for accent in ui.ACCENTS:
                colors = ui.palette_for(theme, accent)
                inks = {"text", "muted", "on_primary_container"}
                for delay in (None, 0, 125, 500, 900):
                    row = Entry((1, "n"), "n", "s", "地区", delay, "", True, False, False)
                    inks.add(row.meter_ink)
                for ink in inks:
                    for bg in ("card", "card_alt", "card_hover", "active_card"):
                        self.assertGreaterEqual(contrast(colors[ink], colors[bg]), 4.67, (accent, ink, bg))

    def test_mode_switch_keep_is_default_path_and_does_not_apply(self):
        a = main.App.__new__(main.App)
        a.closing = a.downloading_update = False
        a.inventory = NS(dirty=True, index=7, apply=Mock())
        a.app_routes = NS(has_draft=True, writing=False)
        a.source_hub = NS(has_draft=True)
        a.override_cancel = None
        a._choose_mode_drafts = Mock(return_value="keep")
        seen = []
        a.exit_app = lambda **kw: seen.append((a._mode_draft_choice, kw))
        a.switch_client_mode()
        self.assertEqual(seen, [("keep", {"change_mode": True})])
        self.assertTrue(a.inventory.dirty)
        a.inventory.apply.assert_not_called()
        self.assertIsNone(a._mode_draft_choice)
        a._choose_mode_drafts.return_value = "return"
        a.select_page = Mock()
        a.switch_client_mode()
        self.assertEqual(len(seen), 1)
        a.select_page.assert_called_once_with(7)

    def test_encrypted_drafts_restore_once_into_the_original_mode(self):
        from app_routes_ui import _RuleEdit
        def app():
            a = Desktop.__new__(Desktop)
            a.app_routes = NS(has_draft=False, _drafts={}, _conflicts={})
            a.strip = NS(has_draft=False, action_bar=NS(pending={}))
            a.inventory = NS(dirty=False)
            a.toasts = Mock()
            return a
        with TemporaryDirectory() as directory, patch.object(main, "CONFIG", Path(directory) / "monitor.json"):
            a = app()
            key = ((7, 9, 55, "provider-canary"), "node-canary")
            a.inventory = NS(dirty=True, _selection_edits={key: True}, ids=[7])
            a.strip.has_draft = True
            a.strip.action_bar.pending[7] = (False, object())
            scope = (True, "hidden-controller", 55)
            a.app_routes = NS(has_draft=True, _remember_edit=Mock(), edited=False, _conflicts={},
                              _drafts={scope: _RuleEdit("x.exe", ("other", False), ((0, "google"),))})
            a._store_mode_drafts()
            self.assertNotIn(b"canary", a._mode_draft_path().read_bytes())
            self.assertNotEqual(a._mode_draft_path(), main.App.__new__(main.App)._mode_draft_path())
            new = app()
            new._restore_mode_drafts()
            self.assertTrue(new.inventory.dirty)
            self.assertEqual(new.inventory._selection_edits, {key: True})
            self.assertEqual(new.app_routes._drafts, a.app_routes._drafts)
            self.assertEqual(new.strip.action_bar.pending, {7: (False, None)})
            self.assertFalse(new._mode_draft_path().read_bytes())

    def test_escape_modal_editor_preview_and_toast_in_order(self):
        a = Desktop.__new__(Desktop)
        a.root, a.toasts = Mock(), Mock()
        a.inventory = NS(index=7)
        a.active_page, a._switch_offer, a.editing_id = 6, object(), 3
        a._cancel_switch = Mock(return_value="break")
        a._escape()
        a._cancel_switch.assert_not_called()
        a.root.grab_current.return_value = None
        a._escape()
        a._cancel_switch.assert_called_once()
        a._switch_offer, a._close_more = None, Mock()
        a._escape()
        a._close_more.assert_called_once()
        a.editing_id, a.local_task, a.cache_options, a.show_import = None, "", [], False
        a._capture_open = False
        a._return_to_primary = Mock(side_effect=["break", None])
        a._escape()
        a.toasts.dismiss_if_unconsumed.assert_not_called()
        a._escape()
        a.toasts.dismiss_if_unconsumed.assert_called_once()

    def test_ctrl_enter_has_exactly_one_page_owner(self):
        a = Desktop.__new__(Desktop)
        a.closing, a.root = False, Mock()
        a.root.grab_current.return_value = None
        a.inventory = NS(index=7, apply_key=Mock(return_value="break"))
        a.source_hub = Mock()
        for a.active_page in (0, 5, 6, 7):
            self.assertEqual(a._primary_shortcut(NS(state=4)), "break")
        a.inventory.apply_key.assert_called_once()
        a.source_hub._apply_multisub.assert_not_called()

    def test_capture_history_is_read_only_with_independent_return(self):
        a = Desktop.__new__(Desktop)
        a.backend = NS(core=None, sources=NS(active=True))
        a.local_task = a.local_kind = ""
        a.runtime_busy = a._handoff_pending = False
        a._capture_open = True
        peer = NS(tun=False, service_owned=False, ports=(), verified=(), pid=0, identity=None)
        old = capture_center.CaptureState(peer, 0, False, None, "off", 0, False, False, True,
                                          0, "private-registry", "", "valid", record_kind="valid")
        a._capture_readout = capture_center.CaptureReadout().accept(old, 0)
        a._invalidate_capture("TUN", "PAC")
        a._capture_unknown = ("PAC",)
        status = a.capture_status()
        self.assertIn("只读", status["summary"])
        self.assertEqual(status["differences"], (("TUN", "已变化"), ("PAC", "读取失败 / 未知")))
        self.assertNotIn("private-registry", repr(status))
        for widget in ("capture_diff", "capture_detail", "capture_hint", "center_port_btn", "keep_btn",
                       "handoff_btn", "capture_refresh_btn", "archive_btn"):
            setattr(a, widget, Mock())
        a.render_capture_center()
        a.keep_btn.configure.assert_called_once_with(state="normal")
        a.archive_btn.configure.assert_called_once_with(state="disabled")
        a.handoff_btn.configure.assert_called_once_with(state="disabled")
        a._inspect_capture = Mock()
        a._capture_action("keep")
        a._inspect_capture.assert_called_once()
        self.assertIs(a._capture_state, old)

    def test_180_seconds_and_changed_environment_have_different_receipts(self):
        fixture = rescue_tests.PanelTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        p = fixture.p
        p.present(Advice("当前节点", "历史结果", "检查", "google"))
        self.assertEqual(p.projection(p.shown_at + 179.99).status, "current")
        p.shown_at -= 180
        p.expired()
        self.assertIn("180 秒", p.advice.title)
        self.assertEqual(p.projection().status, "expired")
        self.assertFalse(p.projection().can_apply)
        self.assertTrue(p.projection().can_recheck)
        fixture.a.data["G"]["now"] = "different"
        p.expired()
        self.assertIn("旧环境", p.advice.title)
        self.assertEqual(p.projection().status, "old_environment")
        self.assertFalse(any(view.can_apply for view in p.history_views()))


class WithdrawnLayout(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gc.collect)
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.addCleanup(self.root.update_idletasks)
        self.root.tk.call("tk", "scaling", 120 / 72)

    def test_unmap_stops_visual_timers_but_keeps_business_callback(self):
        a = main.App.__new__(main.App)
        a.root = root = self.root
        a._motion_clock = ui.MotionClock.for_widget(root)
        a.toasts = ui.ToastManager(root)
        a._visual_hidden = False
        a._theme_job = root.after(4000, lambda: None)
        a.import_job = root.after(1000, lambda: None)
        a._tick_job = root.after(180, lambda: None)
        a._unmap_visuals(NS(widget=tk.Frame(root)))
        self.assertFalse(a._visual_hidden)
        a._unmap_visuals(NS(widget=root))
        self.assertTrue(a._visual_hidden)
        self.assertIsNone(a._motion_clock._timer)
        self.assertIsNone(a.toasts._timer)
        self.assertIsNone(a._theme_job)
        self.assertIsNone(a.import_job)
        self.assertIn(a._tick_job, root.tk.call("after", "info"))

    def _layout(self, independent):
        from standalone.test_layout import Backend, Registry
        import flclash_setup
        folder = Path(self.enterContext(TemporaryDirectory()))
        for name, value in (("CONFIG_DIR", folder), ("CONFIG", folder / "monitor.json")):
            self.enterContext(patch.object(main, name, value))
        for target in ("main.apply_win_titlebar", "main.pystray.Icon", "main.App._start_tray",
                       "main.App.refresh_runtime", "main.App.launch", "main.App.launch_multi",
                       "main.messagebox", "main.startup_enabled", "system_proxy.ProxyBar.refresh"):
            self.enterContext(patch(target, return_value=False))
        self.enterContext(patch("main.system_animations_enabled", return_value=False))
        self.enterContext(patch("main.initial_work_area", return_value=(0, 0, 1024, 720)))
        self.enterContext(patch("main.resolved_theme", return_value="dark"))
        self.enterContext(patch("main.detect_system_theme", return_value="dark"))
        self.enterContext(patch("monitor.detect_system_theme", return_value="dark"))
        if independent:
            backend = Backend(folder, Registry())
            self.enterContext(patch.object(flclash_setup, "local_backend", backend))
            self.enterContext(patch("standalone.desktop.windows_tun.elevated", return_value=False))
            app = Desktop(self.root, backend)
        else:
            app = main.App(self.root)
        def _cleanup_app():
            import gc
            app.closing = True
            for job_attr in ("_tick_job", "_theme_job", "import_job", "_hero_labels_job",
                             "_status_wrap_job", "_controls_size_job", "_region_wrap_job", "_route_layout_job"):
                token = getattr(app, job_attr, None)
                if token is not None:
                    try:
                        self.root.after_cancel(token)
                    except tk.TclError:
                        pass
            if hasattr(app, "toasts"):
                app.toasts.destroy()
            gc.collect()
        self.addCleanup(_cleanup_app)
        self.root.update_idletasks()
        self.assertEqual(self.root.state(), "withdrawn")
        width, height, *_ = main.monitor_window_geometry((0, 0, 1024, 720), 1.25)
        self.assertEqual(viewport_density(height, 1.25), 1)
        self.assertLessEqual(width + 40 * 1.25, 1024)
        self.assertEqual(len(app.nav_rail.items), len(app.pages))
        app.select_page(5)
        surface = app.home.surface
        surface.viewport_changed(NS(height=round(514 * surface.scale)))
        self.assertEqual(surface._density, 1)
        self.assertEqual(surface.model.independent, independent)
        self.assertEqual(surface._session_revision, app._session_revision())
        self.assertEqual(surface._effective_launch() is not None, independent)
        app.select_page(6)
        if independent:
            bar = app.strip.action_bar or app.strip.attach_standalone(app)
            bar._density(round(514 * app.strip.scale))
        else:
            bar = app.source_hub
            bar._resize_page(NS(height=round(514 * bar.strip.scale)))
        self.root.update_idletasks()
        self.assertTrue(bar.strip.compact)
        self.assertEqual(bar.footer.pack_info()["side"], "bottom")
        self.assertLess(bar.footer.winfo_reqheight() / bar.strip.scale, 170)
        self.assertTrue(app._motion_clock._suspended)
        self.assertIsNone(app._theme_job)
        app._map_visuals(NS(widget=self.root))
        self.assertFalse(app._motion_clock._suspended)
        self.assertIsNotNone(app._theme_job)
        app._unmap_visuals(NS(widget=self.root))
        self.assertIsNone(app._theme_job)
        self.assertIsNone(app._motion_clock._timer)
        self.assertIn(app._tick_job, self.root.tk.call("after", "info"))

    def test_classic_1024_720_125_percent(self):
        self._layout(False)

    def test_independent_1024_720_125_percent(self):
        self._layout(True)

    def test_log_page_seamless_divider_and_toast_restore_progress(self):
        from tkinter import ttk
        folder = Path(self.enterContext(TemporaryDirectory()))
        for name, value in (("CONFIG_DIR", folder), ("CONFIG", folder / "monitor.json")):
            self.enterContext(patch.object(main, name, value))
        for target in ("main.apply_win_titlebar", "main.pystray.Icon", "main.App._start_tray",
                       "main.App.refresh_runtime", "main.App.launch", "main.App.launch_multi",
                       "main.messagebox", "main.startup_enabled", "system_proxy.ProxyBar.refresh"):
            self.enterContext(patch(target, return_value=False))
        self.enterContext(patch("main.system_animations_enabled", return_value=True))
        self.enterContext(patch("main.resolved_theme", return_value="light"))
        self.enterContext(patch("main.detect_system_theme", return_value="light"))
        self.enterContext(patch("monitor.detect_system_theme", return_value="light"))
        app = main.App(self.root)
        def _cleanup():
            app.closing = True
            for job_attr in ("_tick_job", "_theme_job", "import_job", "_hero_labels_job",
                             "_status_wrap_job", "_controls_size_job", "_region_wrap_job", "_route_layout_job"):
                tok = getattr(app, job_attr, None)
                if tok:
                    try:
                        self.root.after_cancel(tok)
                    except tk.TclError:
                        pass
            app.toasts.destroy()
        self.addCleanup(_cleanup)
        # Verify CardFrame table_inset and seamless full-width divider geometry
        self.assertGreaterEqual(app.log_card.inset_x, 7)
        self.assertGreaterEqual(app.log_card.inset_y, 8)
        pi = app.log_divider.place_info()
        ext = app.log_card.inset_x - 1
        self.assertEqual(int(float(pi["x"])), -ext)
        self.assertEqual(int(float(pi["width"])), 2 * ext)
        self.assertEqual(ttk.Style(self.root).layout("Card.Treeview"), [("Treeview.treearea", {"sticky": "nswe"})])
        # Verify repeated Map/Unmap keeps at most one _theme_job and restores toast progress animation
        self.root.winfo_viewable = lambda: True
        app._map_visuals(NS(widget=self.root))
        first_job = app._theme_job
        self.assertIsNotNone(first_job)
        app._map_visuals(NS(widget=self.root))
        self.assertEqual(app._theme_job, first_job)
        app.toasts.show("restore", "已复制日志", tone="success", timeout_ms=2600)
        app._unmap_visuals(NS(widget=self.root))
        self.assertIsNone(app._motion_clock._lookup((self.root, app.toasts)))
        app._map_visuals(NS(widget=self.root))
        self.assertIsNotNone(app.toasts._timer)
        self.assertIsNotNone(app._motion_clock._lookup((self.root, app.toasts)))
        # DeepSeek P1/P2 regressions: ToastManager._scale initialized before first _render & NavRail._bar refreshes on theme change
        fresh_tm = ui.ToastManager(self.root, managed=True)
        self.assertGreaterEqual(fresh_tm._scale, 1.0)
        fresh_tm._cancel_visuals()
        fresh_tm.destroy()
        app.nav_rail._thickness, app.nav_rail._length = 5, 26
        app.nav_rail._bar = app.nav_rail.track.surface(None, (0, 0, 5, 26), 2, app.palette["chart"])
        old_handle = app.nav_rail.track._pixels[app.nav_rail._bar]
        app.nav_rail.apply_theme(ui.THEMES["dark"])
        self.assertIsNot(app.nav_rail.track._pixels[app.nav_rail._bar], old_handle)

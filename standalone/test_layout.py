"""Noninteractive layout unit test. No mainloop, tray, live endpoints or window presentation."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import tempfile
import tkinter as tk
import unittest
from unittest.mock import Mock, patch

import main
import flclash_setup
from .desktop import Desktop
from .backend import Backend
from .sources import Problem
from .test_independent import Registry


class RecoveryRetry(unittest.TestCase):
    def make_app(self):
        app = object.__new__(Desktop)
        app.backend = SimpleNamespace(
            core=SimpleNamespace(child=SimpleNamespace(pid=77)),
            lease=SimpleNamespace(path=SimpleNamespace(exists=lambda: True, read_bytes=lambda: b"lease")),
            disconnect=Mock(),
        )
        app.local_task = app.local_kind = ""
        app.connection_loss = "本机代理内核已停止。"
        app.recovery_terminal = ""
        app.import_job = None
        app.status = Mock()
        app._local_view = Mock()
        app._recovery_retries = 0
        app._recovery_exhausted = False
        app._recovery_auto = False
        app._recovery_generation = None
        return app

    def test_connection_loss_backoff_is_capped_and_generation_scoped(self):
        app = self.make_app()
        now = 1000.0
        with patch("standalone.desktop.time.monotonic", return_value=now):
            app._handle_event(("independent", "stop", None, Problem("restore failed")))
            self.assertEqual(app.next_check, now + 15)
            for expected in (30, 60):
                app._recovery_auto = True
                app._handle_event(("independent", "stop", None, Problem("restore failed")))
                self.assertEqual(app.next_check, now + expected)
            app._recovery_auto = True
            app._handle_event(("independent", "stop", None, Problem("restore failed")))
            self.assertEqual(app._recovery_retries, 3)
            self.assertTrue(app._recovery_exhausted)
            self.assertEqual(app.next_check, float("inf"))
            self.assertIn("原设置备份仍保留", app.recovery_terminal)
            self.assertIn("重试断开", app.recovery_terminal)
            app.next_check = 0
            app._work = Mock()
            app._schedule_background()
            app._work.assert_not_called()
            self.assertEqual(app.next_check, float("inf"))

    def test_manual_retry_resets_counter_and_terminal_state(self):
        app = self.make_app()
        app._reset_recovery()
        app._recovery_retries = 3
        app._recovery_exhausted = True
        app.recovery_terminal = "自动还原未完成"
        app.next_check = float("inf")
        app.config_read_failed = False
        app.app_routes = SimpleNamespace(writing=False)
        app.runtime_busy = False
        app.invalidate = Mock()
        app._work = Mock()
        app._toggle()
        self.assertEqual(app._recovery_retries, 0)
        self.assertFalse(app._recovery_exhausted)
        self.assertEqual(app.recovery_terminal, "")
        app._work.assert_called_once()
        self.assertEqual(app._work.call_args.args[:2], ("stop", "正在断开"))

    def test_destroy_cancels_pending_import_after_callback(self):
        app = object.__new__(Desktop)
        app.root = Mock()
        app.import_job = "after#import"
        app.app_routes = None
        app._variable_traces = []
        Desktop._release_variable_traces(app)
        self.assertIsNone(app.import_job)
        app.root.after_cancel.assert_called_once_with("after#import")


class Layout(unittest.TestCase):
    def test_frame_fits_work_area_with_bottom_or_side_taskbar(self):
        for area,scale in (((0,0,1024,720),1),((60,0,1366,768),1.25),((0,60,1920,1080),1.5)):
            w,h,x,y = main.monitor_window_geometry(area,scale)
            self.assertGreaterEqual(x,area[0])
            self.assertGreaterEqual(y,area[1])
            self.assertLessEqual(x+w+round(14*scale),area[2])
            self.assertLessEqual(y+h+round(40*scale),area[3])

    def test_session_and_preferences(self):
        with ExitStack() as stack:
            folder=Path(stack.enter_context(tempfile.TemporaryDirectory()))
            for key,val in (('CONFIG_DIR',folder),('CONFIG',folder/'monitor.json')):
                stack.enter_context(patch.object(main,key,val))
            stack.enter_context(patch.object(main,'apply_win_titlebar'))
            stack.enter_context(patch.object(main,'startup_enabled',return_value=False))
            stack.enter_context(patch.object(main.pystray,'Icon'))
            stack.enter_context(patch.object(Desktop,'_start_tray'))
            stack.enter_context(patch.object(Desktop,'refresh_runtime'))
            stack.enter_context(patch.object(Desktop,'launch_multi'))
            stack.enter_context(patch.object(Desktop,'launch'))
            stack.enter_context(patch.object(main,'messagebox'))
            b=Backend(folder,Registry())
            stack.enter_context(patch.object(flclash_setup,'local_backend',b))
            self.addCleanup(b.disconnect)
            br=tk.Tk()
            br.withdraw()
            try:
                app=Desktop(br,b)
                self.assertEqual(app.active_page,6)
                self.assertEqual(len(app.nav_items),len(app.pages))
                self.assertEqual(len(app.pages),7)
                self.assertFalse(app.source_card.winfo_manager())
                self.assertFalse(app.connect_btn.master.winfo_manager())
                self.assertTrue(app.add_card.winfo_manager())
                self.assertTrue(app.probe_btn._disabled)
                self.assertEqual(app.quick_button.label.cget('text'),'连接与订阅')
                for combo in (app.profiles,app.cache_choice):
                    self.assertTrue(combo.bind('<MouseWheel>'))
                for idx,title in ((0,'线路与节点'),(3,'自查与修复'),(4,'测速趋势'),(5,'首页')):
                    app.select_page(idx)
                    self.assertEqual(app.active_page,6)
                    self.assertIn(title,app.local_feedback.cget('text'))
                    self.assertIn('先导入',app.local_feedback.cget('text'))
                with patch.object(app,'retry_config_read') as retry:
                    app.config_read_failed=True
                    app.quick_action()
                    retry.assert_called_once_with()
                    app.config_read_failed=False
                fixture=folder/'input.yaml'
                fixture.write_text('proxies:\n - {name: UK-A, type: http, server: 127.0.0.1, port: 2}\n')
                p=b.add('Fixture',file=fixture)
                app._handle_event(('independent','add',p,''))
                self.assertEqual(app.profiles.current(),0)
                self.assertEqual(app.source_title.cget('text'),'已选订阅')
                self.assertTrue(app.source_card.winfo_manager())
                self.assertTrue(app.connect_btn.master.winfo_manager())
                app.select_page(0)
                self.assertIn('请先连接',app.local_feedback.cget('text'))
                self.assertNotIn('先导入',app.local_feedback.cget('text'))
                with patch('standalone.desktop.messagebox.askyesno',return_value=False):
                    app._toggle()
                self.assertIsNone(b.core)
                self.assertFalse(app.local_task)
                params=b.connect(app.s,dedicated=False)
                app._handle_event(('independent','start',(*params,''),''))
                self.assertEqual(app.active_page,6)
                self.assertTrue(app._live())
                self.assertFalse(app.probe_btn._disabled)
                self.assertFalse(app.add_card.winfo_manager())
                self.assertEqual(app.source_title.cget('text'),'正在使用的订阅')
                with patch('standalone.desktop.filedialog.askopenfilename') as choose:
                    app._import_file()
                    choose.assert_not_called()
                self.assertEqual(len(app.data[params[0].group]['all']),1)
                self.assertNotIn(params[0].secret,main.CONFIG.read_text(encoding='utf8'))
                # Simulate a lost controller while its process still exists. A failed
                # system proxy restore must never leave the old endpoint usable.
                with patch.object(b.core,'owned',return_value=False), \
                        patch.object(b,'disconnect',side_effect=Problem('还原失败')):
                    app.next_check=0
                    app._schedule_background()
                    pending=app.events.get(timeout=5)
                    self.assertEqual(pending[:2],('independent','stop'))
                    app._handle_event(pending)
                self.assertFalse(app._live())
                self.assertFalse(app.connect_btn._disabled)
                self.assertEqual(app.connect_btn.label.cget('text'),'重试断开')
                self.assertTrue(app.routes_btn._disabled)
                self.assertTrue(app.proxy_btn._disabled)
                self.assertIn('尚未确认',app.local_feedback.cget('text'))
                self.assertIn('已中断',app.local_title.cget('text'))
                app.select_page(2)
                app.next_check=0
                app._schedule_background()
                app._handle_event(app.events.get(timeout=5))
                self.assertEqual(app.active_page,2)
                self.assertIsNone(b.core)
                self.assertFalse(app.connection_loss)
                self.assertIn('端口',app.local_feedback.cget('text'))
                params=b.connect(app.s,dedicated=False)
                app._handle_event(('independent','start',(*params,''),''))
                self.assertTrue(app._live())
                for theme in ('light','dark'):
                    app.apply_theme(theme)
                    for page in (0,1,2,3,4,5,6):
                        app.select_page(page)
                        self.assertEqual(app.active_page,page)
                self.assertEqual(br.state(),'withdrawn')
                b.core.close()
                app.next_check=0
                app._schedule_background()
                app._handle_event(app.events.get(timeout=5))
                self.assertIn('内核已停止',app.local_feedback.cget('text'))
                self.assertIsNone(b.core)
                self.assertFalse(app._live())
                self.assertTrue(app.add_card.winfo_manager())
                self.assertTrue(app.probe_btn._disabled)
                self.assertEqual(app.hero_node_var.get(),'本机代理未连接')
                self.assertEqual(app.source_title.cget('text'),'已选订阅')
                # Access to settings and the update controls must survive a disconnect.
                for section in ('connect', 'update', 'connect', 'update'):
                    app.select_page(2, settings_section=section)
                    self.assertEqual(app.active_page, 2)
                    self.assertEqual(app._settings_key, section)
                    self.assertEqual(app.mode_button.winfo_manager(), 'pack')
                self.assertEqual(app.update_btn.winfo_manager(), 'pack')
                with patch('main.check_github_update', return_value=None) as lookup, \
                        patch('main.threading.Thread') as thread:
                    thread.side_effect = lambda **kw: type('Synchronous', (), {
                        'start': staticmethod(kw['target'])})()
                    app.check_updates()
                    self.assertTrue(lookup.called)
                    self.assertEqual(lookup.call_args.args[1], main.APP_VERSION)
                self.assertNotIn(params[0].secret, main.CONFIG.read_text(encoding='utf8'))
                app._release_variable_traces()
            finally:
                b.disconnect()
                br.destroy()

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
    def test_empty_star_home_shows_imports_but_does_not_hide_a_recovery_or_saved_preference(self):
        app = object.__new__(Desktop)
        sources = SimpleNamespace(active=None, items=[], recovery_required=False)
        app.backend = SimpleNamespace(sources=sources)
        app.views = SimpleNamespace(values={'dashboard': 'orbit'})
        app._first_page = Mock(return_value=5)
        self.assertEqual(app._opening_page(''), 5)
        self.assertEqual(app._opening_page('待核对'), 6)
        sources.recovery_required = True
        self.assertEqual(app._opening_page(''), 6)
        sources.recovery_required = False
        for layout in ('native', 'classic'):
            app.views.values['dashboard'] = layout
            self.assertEqual(app._opening_page(''), 6)
        app.views.values['dashboard'] = 'orbit'
        app._first_page.return_value = 6
        self.assertEqual(app._opening_page(''), 6)
        sources.items = [{'id': 1}]
        app._first_page.return_value = 5
        self.assertEqual(app._opening_page(''), 6)
        sources.active = sources.items[0]
        for choice in (0, 5, 6, 7):
            app._first_page.return_value = choice
            self.assertEqual(app._opening_page(''), choice)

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
        app.rail_state_var = app.countdown = Mock()
        app._local_view = Mock()
        app.active_page = 2
        app.display = Mock()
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
            self.assertIn('尚未确认', app.display.call_args.args[0])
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
        # Finalize Tk cycles here, before a subsequent HTTP worker triggers GC.
        import gc
        self.addCleanup(gc.collect)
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
                from .engine import local_controller_scope
                self.enterContext(local_controller_scope())
                app=Desktop(br,b)
                if getattr(app, '_startup_update_job', None):
                    br.after_cancel(app._startup_update_job)
                    app._startup_update_job = None
                self.assertEqual(app.active_page,5)
                # The first visit must not take the update form apart just
                # to append the mode selector or recreate a backup card.
                for name in ('update', 'backup'):
                    cards = app._settings_cards[name]
                    self.assertEqual(tuple(cards[0].master.pack_slaves()), cards)
                self.assertFalse(app.home.surface.launch.sources)
                app.home.surface.activate('desk-sources')
                self.assertEqual(app.active_page, 6)
                self.assertEqual(len(app.nav_items),len(app.pages))
                self.assertEqual(len(app.pages),8)
                self.assertEqual(app.inventory.index,7)
                texts = [str(w.cget('text')) for w in app._text_labels if isinstance(w,tk.Label)]
                self.assertIn('首页默认服务',texts)
                self.assertIn('首页顺序',texts)
                self.assertFalse([t for t in texts if '.!frame' in t])
                self.assertTrue(app.set_view_option('gesture','single'))
                self.assertEqual(app.rail_state_var.get(), '未连接')
                self.assertEqual(app.rail_lamp.cget('foreground'), app.palette['muted'])
                self.assertEqual(app.lamp.cget('foreground'), app.palette['status_inks']['gray'])
                self.assertTrue(app.inventory.cards.single)
                self.assertTrue(app.set_view_option('focus','google'))
                self.assertEqual(app.home.surface.slot,'google')
                self.assertTrue(app.set_view_option('reset'))
                self.assertFalse(app.inventory.cards.single)
                self.assertEqual(app.home.surface.slot,'claude')
                self.assertFalse(app.source_card.winfo_manager())
                self.assertFalse(app.connect_btn.master.winfo_manager())
                self.assertTrue(app.add_card.winfo_manager())
                self.assertTrue(app.probe_btn._disabled)
                self.assertEqual(app.quick_button.label.cget('text'),'连接与订阅')
                for combo in (app.profiles,app.cache_choice):
                    self.assertTrue(combo.bind('<MouseWheel>'))
                app.select_page(5)
                self.assertEqual(app.active_page,5)
                self.assertFalse(app.home.surface.launch.live)
                self.assertFalse(app.home.surface.launch.sources)
                app.home.surface.activate('desk-sources')
                self.assertEqual(app.active_page,6)
                app.select_page(3)
                self.assertEqual(app.active_page, 3)
                self.assertTrue(app.offline_check.winfo_manager())
                self.assertFalse(app.pages[3].winfo_manager())
                app._handle_event(app.events.get(timeout=30))
                self.assertEqual([i.code for i in app.offline_check.issues], ['catalog.empty'])
                app.offline_check.follow('sources')
                self.assertEqual(app.active_page, 6)
                for idx,title in ((0,'策略组'),(4,'测速趋势')):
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
                self.assertEqual(app.active_page, 0)
                self.assertTrue(app.group_plan.winfo_manager())
                self.assertFalse(app.pages[0].winfo_manager())
                self.assertFalse(app.routes_btn._disabled)
                self.assertIn('未连接',app.group_plan.note.cget('text'))
                group = app.s.route_bindings['codex']
                app.group_plan.open_group(group)
                self.assertIn('英国', app.group_plan.chips)
                app.group_plan.change('英国')
                self.assertEqual(app.s.group_regions[group], ['英国'])
                self.assertTrue(app.group_plan.chips['英国']._selected)
                self.assertIsNone(app.backend.core)
                app._refresh_shortcut()
                self.assertEqual(app.local_kind, 'preflight')
                app._handle_event(app.events.get(timeout=30))
                self.assertFalse(app.offline_check.issues)
                self.assertIn('未发现异常', app.offline_check.summary.cget('text'))
                app.select_page(0)
                app.group_plan.pick('codex')
                self.assertEqual(app.active_page, app.inventory.index)
                self.assertFalse(app.group_plan.winfo_manager())
                self.assertEqual(app.inventory._route(), app.s.route_bindings['codex'])
                self.assertIn('预选',app.inventory.target.get())
                app.inventory.switch((p['id'], 'UK-A'))
                self.assertEqual(app.local_kind, 'preselect')
                app._handle_event(app.events.get(timeout=30))
                self.assertEqual(b.sources.picks, {app.s.route_bindings['codex']:'UK-A'})
                self.assertEqual(app.inventory._preferred_token, (p['id'], 'UK-A'))
                self.assertIn('已为', app.inventory.hint.cget('text'))
                app.inventory.locate()
                self.assertFalse(app.inventory.dirty)
                app.inventory.clear_filters()
                app.select_page(6)
                with patch('standalone.desktop.messagebox.askyesno',return_value=False):
                    app._toggle()
                self.assertIsNone(b.core)
                self.assertFalse(app.local_task)
                with patch('standalone.desktop.filedialog.askopenfilename',return_value=(str(fixture),str(folder/'absent.yaml'))):
                    app._import_file()
                    app._handle_event(app.events.get(timeout=10))
                self.assertEqual(len(b.sources.items),2)
                self.assertIn('第 2 项失败', app.local_feedback.cget('text'))
                self.assertEqual(b.sources.active['id'],p['id'])
                reviewed = app._review()
                self.assertNotEqual(reviewed['id'],p['id'])
                self.assertIn('使用此订阅',app.usage_label.cget('text'))
                b.sources.delete(reviewed)
                app._local_view()
                b.add('Fixture',file=fixture)
                app.select_page(app.inventory.index)
                pane=app.inventory
                self.assertTrue(pane.cards.winfo_manager())
                self.assertTrue(pane.priority_btn.winfo_manager())
                self.assertFalse(pane.source_priority.winfo_manager())
                draft=(tuple(pane.ids),dict(pane.skip),pane.dirty)
                pane.toggle_priority()
                self.assertTrue(pane.source_priority.winfo_manager())
                pane.toggle_priority()
                self.assertFalse(pane.source_priority.winfo_manager())
                self.assertEqual((tuple(pane.ids),dict(pane.skip),pane.dirty),draft)
                self.assertTrue(app.set_view_option('view','list'))
                self.assertTrue(pane.table_host.winfo_manager())
                self.assertEqual(len(pane.groups),2)
                self.assertEqual(len(set(g[1] for g in pane.groups)),2)
                # Pending 90 ms search must narrow a whole-subscription click too.
                active_id = pane.ids[0]
                untouched = pane.groups[0][0] if pane.groups[0][0] != active_id else pane.groups[1][0]
                active_label = next(label for k,label,_ in pane.groups if k == active_id)
                pane.query.set(active_label)
                pane.toggle_token((untouched,None))
                self.assertFalse(pane.dirty)
                self.assertNotIn(untouched,pane.ids)
                pane.clear_filters()
                token=pane.shown[0]
                pane._pending_click=(token,pane._id_context)
                before=app.generation
                app.generation+=1
                self.assertFalse(pane._fresh(token))
                self.assertIsNone(pane._pending_click)
                app.generation=before
                pane.refresh()
                self.assertEqual(len(pane.ids),1)
                pane.mark(True)
                original=b.sources.selected
                self.assertTrue(pane.dirty)
                pane.show_plans()
                pane.plan_name.insert(0,'双订阅')
                pane.save_plan()
                self.assertEqual(b.sources.selected,original)
                self.assertEqual(len(app.views.plans['双订阅']),2)
                pane.refresh(reset=True)
                draft = tuple(pane.ids)
                with patch("all_nodes.messagebox.askyesno", return_value=False) as decline:
                    pane.load_plan()
                decline.assert_called_once()
                self.assertEqual(tuple(pane.ids), draft)
                self.assertEqual(b.sources.selected, original)
                with patch("all_nodes.messagebox.askyesno", return_value=True) as accept:
                    pane.load_plan()
                accept.assert_called_once()
                self.assertTrue(pane.dirty)
                self.assertEqual(b.sources.selected,original)
                self.assertTrue(pane.plan_name.bind('<Control-Return>'))
                self.assertTrue(pane.table.bind('<Control-Return>'))
                pane.refresh(reset=True)
                unticked = next(label for key,label,_ in pane.groups if key not in original)
                pane.query.set(unticked)
                self.assertIsNotNone(pane.job)
                pane.mark(True)
                self.assertEqual(len(pane.shown),1)
                self.assertIsNone(pane.job)
                pane.clear_filters()
                self.assertTrue(pane.dirty)
                self.assertEqual(len(pane.shown),2)
                pane.show_plans()
                app.select_page(6)
                app.profiles.current(0)
                app._use()
                app._work('select','test',lambda: self.fail('draft replaced'))
                self.assertIn('未保存',app.local_feedback.cget('text'))
                self.assertFalse(app.local_task)
                app.select_page(pane.index)

                self.assertEqual(len(pane.ids),2)
                self.assertNotEqual(tuple(pane.ids),b.sources.selected)
                app.status.set('当前勾选 · 1 个来源')
                pane.apply()
                app._handle_event(app.events.get(timeout=5))
                self.assertEqual(len(b.sources.selected),2)
                self.assertFalse(pane.dirty)
                self.assertIn('2 个来源', app.status.get())
                self.assertIn('连接后生效', app.status.get())
                app.select_page(5)
                self.assertIn('2 个来源', app.status.get())
                app.select_page(pane.index)
                pane.query.set(' · 2')
                pane.refresh()
                self.assertEqual(len(pane.shown),1)
                row = pane.shown[0]
                pane.table.focus(next(iid for iid, key in pane.lookup.items() if key == row))
                for dirty in (True, False):
                    pane.toggle(pane.table.focus())
                    self.assertEqual(pane.lookup.get(pane.table.focus()), row)
                    self.assertEqual(pane.dirty, dirty)
                pane.mark(False)
                self.assertEqual(len(pane.ids),1)
                pane.undo_btn._command()
                self.assertEqual(len(pane.ids),2)
                pane.query.set('')
                app.select_page(6)
                app.profiles.current(0)
                app._use()
                app._use_selected()
                app._handle_event(app.events.get(timeout=5))
                self.assertEqual(b.sources.selected,(p['id'],))
                self.assertFalse(b.sources.mix)
                self.assertIn('1 个来源', app.status.get())
                self.assertNotIn('点击卡片', app.status.get())
                params=b.connect(app.s,dedicated=False)
                app.local_kind, app.local_task = 'start', '正在连接'
                app.select_page(0)
                self.assertEqual(app._after_start_page, 0)
                app.select_page(6)
                self.assertIsNone(app._after_start_page)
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
                # Persisting a verified selection must not invalidate the live receipt
                # or its return action. This uses the controller's actual selector.
                group = params[0].group
                node = app.data[group]['now']
                self.assertIn(node, app.data[group]['all'])
                session = app._session_revision()
                b.sources.remember({group: node})
                self.assertEqual(session, app._session_revision())
                self.assertEqual(b.sources.picks[group], node)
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
                self.assertFalse(app.hero_card.winfo_manager())
                app.next_check=0
                app._schedule_background()
                app._handle_event(app.events.get(timeout=5))
                self.assertEqual(app.active_page,2)
                self.assertIsNone(b.core)
                self.assertFalse(app.connection_loss)
                self.assertEqual(app.local_check_btn.label.cget('text'), '本地自查')
                self.assertTrue(app.idle_runtime.winfo_manager())
                self.assertFalse(app.runtime_controls.winfo_manager())
                self.assertIn('端口',app.local_feedback.cget('text'))
                params=b.connect(app.s,dedicated=False)
                self.assertFalse(app.hero_card.winfo_manager())
                self.assertEqual(app.rail_lamp.cget('foreground'),app.palette['muted'])
                app.local_kind, app.local_task = 'start', '正在连接'
                # Core published but bind_result still pending: latest request wins.
                app.select_page(4)
                app.select_page(0)
                self.assertEqual(app.active_page, 2)
                self.assertEqual(app._after_start_page, 0)
                app._handle_event(('independent','start',(*params,''),''))
                self.assertTrue(app._live())
                self.assertEqual(app.active_page, 0)
                self.assertFalse(app.idle_runtime.winfo_manager())
                self.assertTrue(app.runtime_controls.winfo_manager())
                self.assertIsNone(app._after_start_page)
                app.display('未能保存个人偏好', '#db4444')
                for theme in ('light','dark'):
                    app.apply_theme(theme)
                    self.assertEqual(app.rail_lamp.cget('foreground'), app.palette['success'])
                    self.assertEqual(app.status_label.cget('foreground'), app.palette['danger'])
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
                self.assertFalse(app.add_card.winfo_manager())
                app._toggle_import()
                self.assertTrue(app.add_card.winfo_manager())
                self.assertTrue(app.probe_btn._disabled)
                self.assertEqual(app.hero_node_var.get(),'本机代理未连接')
                self.assertEqual(app.source_title.cget('text'),'已选订阅')
                # Access to settings and the update controls must survive a disconnect.
                for section in ('connect', 'update', 'connect', 'update'):
                    app.select_page(2, settings_section=section)
                    self.assertEqual(app.active_page, 2)
                    self.assertEqual(app._settings_key, section)
                    button = app.mode_button if section == 'connect' else app.update_mode_button
                    self.assertEqual(button.winfo_manager(), 'pack')
                    self.assertTrue(str(button).startswith(str(app.settings_scroll.inner) + '.'))
                    self.assertEqual(button._command, app.switch_client_mode)
                self.assertIsNot(app.mode_button, app.update_mode_button)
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
                br.update_idletasks()
                br.destroy()

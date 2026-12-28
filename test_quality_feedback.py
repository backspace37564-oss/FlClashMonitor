"""Regressions for the independent application's per-target log and recovery signal."""
from collections import deque
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from unittest.mock import Mock, patch

import main
import monitor
from quality import ProbeResult, quality_url_hash
from quality_feedback import Batch, History, LIMIT, Scan


class HealthLog(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.history = History(self.folder)

    def test_aggregate_only_bounded_reload_and_clear(self):
        self.history.append('start', 'ok')
        self.history.append('quality','error',True,False,Batch(('google','other'),0,19,33,0))
        self.history.append('runtime','unknown')
        for field in ('https://private.example?key=secret','private-name'):
            self.assertIsNone(self.history.append(field,'ok'))
            self.assertIsNone(self.history.append('runtime',field))
            self.assertIsNone(self.history.append('quality','error',True,False,Batch((field,),0,1,2,0)))
        self.assertNotIn('private',self.history.path.read_text())
        again = History(self.folder)
        self.assertEqual(again.rows(),self.history.rows())
        self.assertIn('超时 19',again.rows()[1][0][-1])
        self.assertIn('TUN 开',again.rows()[1][0][-1])
        self.assertEqual(again.rows()[1][1],'error')
        for i in range(LIMIT):
            again.append('stop','ok')
        self.assertEqual(len(History(self.folder).rows()),LIMIT)
        again.clear()
        self.assertEqual(History(self.folder).rows(),[])

    def test_bad_input_never_echoed_and_io_failure_is_not_fatal(self):
        self.history.path.write_bytes(b'[[1800000000,"start","ok",0,1,["url"],[1,2,3,4]],null,{}]')
        self.assertFalse(History(self.folder).rows())
        self.history.path.write_bytes(b'['*50000)
        self.assertFalse(History(self.folder).saved)
        with patch('quality_feedback.atomic_write',side_effect=PermissionError):
            self.assertIsNotNone(self.history.append('take','error'))
            self.assertFalse(self.history.saved)

    def test_legacy_and_new_capture_rows_keep_the_seven_field_format(self):
        import json
        legacy = [[1800000000,'start','conflict',-1,-1,[],[]],
                  [1800000001,'take','error',0,0,[],[]]]
        self.history.path.write_text(json.dumps(legacy))
        history = History(self.folder)
        for action, state in (('start','offline_unverified'), ('take','pac_active'),
                              ('handoff','external_owner'), ('rollback','handoff_pending'),
                              ('keep','ok'), ('archive','ok'), ('elevate','uac_declined')):
            self.assertIsNotNone(history.append(action,state))
        self.assertIsNone(history.append('take','https://private.invalid/?secret'))
        self.assertIsNone(history.append('handoff',{'secret':1}))
        rows = json.loads(history.path.read_bytes())
        self.assertEqual(rows[:2],legacy)
        self.assertTrue(all(len(row) == 7 for row in rows))
        self.assertNotIn('private',repr(rows))
        again = History(self.folder)
        self.assertEqual(history.rows(),again.rows())
        self.assertIn('PAC',again.rows()[3][0][-1])
        self.assertIn('接管中心',again.rows()[5][0][-1])
        self.assertEqual(again.rows()[-1][1],'error')

    def test_same_totals_are_not_the_same_target_or_members(self):
        scan = Scan()
        scan.add('google','a','failed')
        scan.add('other','b','failed')
        self.assertEqual(len(scan.finish_batch()),2)
        scan.add('codex','a','failed')
        scan.finish_batch()
        self.assertEqual(len(scan.batches),3)
        self.assertTrue(all(b.none_reachable for b in scan.batches))


    def test_only_current_review_cause_survives_no_raw_detail(self):
        from types import SimpleNamespace
        from network_rescue import Advice, RescuePanel
        p = object.__new__(RescuePanel)
        p.app = SimpleNamespace(closing=False, _health_history=self.history)
        p.observe = p.present = Mock()
        p.advice = None
        p.state = lambda: 23
        for stamp in (22,23):
            token = p.task = object()
            p.finish(token, stamp, True, Advice('private-name', 'https://private.example/', evidence='cross_only'))
        new = History(self.folder)
        self.assertEqual(len(new.rows()),1)
        self.assertIn('仅对照目标',new.rows()[0][0][-1])
        self.assertNotIn('private',new.path.read_text())

    def test_desktop_log_page_survives_restart_and_clear(self):
        import gc
        import tkinter as tk
        from contextlib import ExitStack
        from standalone.backend import Backend
        from standalone.desktop import Desktop
        from standalone.test_independent import Registry
        self.addCleanup(gc.collect)
        for attempt in range(3):
            with ExitStack() as stack:
                b = Backend(self.folder, Registry())
                stack.callback(b.disconnect)
                stack.enter_context(patch.object(main,'CONFIG_DIR',self.folder))
                stack.enter_context(patch.object(main,'CONFIG',self.folder/'monitor.json'))
                stack.enter_context(patch.object(main,'apply_win_titlebar'))
                stack.enter_context(patch.object(main,'startup_enabled',return_value=False))
                stack.enter_context(patch.object(main.pystray,'Icon'))
                stack.enter_context(patch('flclash_setup.local_backend',b))
                for name in ('_start_tray','refresh_runtime','launch_multi','launch'):
                    stack.enter_context(patch.object(Desktop,name))
                root=tk.Tk()
                root.withdraw()
                stack.callback(root.destroy)
                a=Desktop(root,b)
                stack.callback(a._release_variable_traces)
                if attempt == 0:
                    a._health_event('quality','error',Batch(('google','other'),0,19,33,0))
                a.select_page(1)
                root.update_idletasks()
                rows = [a.log_table.item(r,'values') for r in a.log_table.get_children()]
                metrics = [r for r in rows if r[1]=='质量评估']
                self.assertEqual(len(metrics), int(attempt!=2))
                if attempt==1:
                    self.assertIn('0/52',metrics[0][3])
                    a.record('启动检查','未连通 63，跳过 0')
                    self.assertIn('nodes', a.log_table.cget('displaycolumns'))
                    self.assertIn('Google', metrics[0][2])
                    self.assertIn('latency', a.log_table.cget('displaycolumns'))
                    a.log_table.selection_set(a.log_table.get_children()[0])
                    a._show_log_entry()
                    self.assertIn('未连通 63', a.log_detail.get('1.0', 'end'))
                    a.record('核对','下一条记录', normal=True)
                    self.assertIn('未连通 63', a.log_detail.get('1.0', 'end'))
                    a.display('启动失败', '#db4444')
                    rail = a.rail_lamp.cget('foreground')
                    with patch.object(a, '_copy_text', return_value=True) as copy:
                        a._copy_log_entry()
                        self.assertIn('未连通 63',copy.call_args.args[0])
                    self.assertEqual(a.status_label.cget('foreground'), a.palette['status_inks']['#219b67'])
                    self.assertEqual(a.rail_lamp.cget('foreground'), rail)
                    a.status.set('点击查看详情')
                    self.assertEqual(a.status_label.cget('foreground'), a.palette['status_inks']['gray'])
                    self.assertEqual(a.rail_lamp.cget('foreground'), rail)
                    self.assertTrue(a.latest_log_btn.winfo_manager())
                    self.assertIn('已选', a.log_detail.get('1.0', 'end'))
                    self.assertEqual(a._follow_log(), 'break')
                    self.assertFalse(a.log_table.selection())
                    self.assertFalse(a.latest_log_btn.winfo_manager())
                    self.assertIn('下一条记录', a.log_detail.get('1.0', 'end'))
                    a.record('核对', '这是最新一条', normal=True)
                    self.assertIn('这是最新一条', a.log_detail.get('1.0', 'end'))
                    a._set_log_filter('switch')
                    self.assertNotIn('未连通 63', a.log_detail.get('1.0', 'end'))
                    self.assertTrue(a.copy_log_btn._disabled)
                    a._set_log_filter('all')
                    a.clear_log()
                    self.assertFalse(a.log_table.get_children())
                    self.assertIn('暂无记录', a.log_detail.get('1.0','end'))
                    self.assertTrue(a.copy_log_btn._disabled)
                if attempt == 2:
                    a.record('核对订阅', '来源没有变化', normal=True)
                    columns = a.log_table.cget('displaycolumns')
                    self.assertNotIn('nodes', columns)
                    self.assertNotIn('latency', columns)
                    self.assertIn('来源没有变化', a.log_detail.get('1.0','end'))


class FullScanFeedback(TestCase):
    def setUp(self):
        a = self.app = main.App.__new__(main.App)
        a.independent = True
        a._health_history = History(Path(self.enterContext(TemporaryDirectory())))
        a.s = monitor.Settings(group='G', route_bindings={'google':'G','other':'O','codex':'C'},
                               group_policies={'G':{'monitor_enabled':True},'O':{'monitor_enabled':False}})
        a.logs = deque(maxlen=200)
        a.active_page = 0
        a.root, a.display, a.render, a.rescue = Mock(), Mock(), Mock(), Mock()
        a.quality_store, a.schedule_quality_save, a._quality_backoff = Mock(), Mock(), Mock()
        a._home_runtime_read, a._home_proxy = time.monotonic(), True
        a.runtime = {'tun':{'enable':False}}
        a.quality_signature = 'sig'
        a.quality_skip_count = 0
        a.data = {'private-'+str(i):{'type':'Vless'} for i in range(52)}

    def batch(self, slots=('google','other'), success=0, completed=1, total=1, signature='sig',
              status=None, error='', indices=None):
        url = 'https://private.invalid?secret=do-not-store'
        readings = {}
        for slot in slots:
            for i in (range(52) if indices is None else indices):
                outcome = status or ('success' if i<success else 'timeout' if i<19 else 'failed')
                readings[slot,'private-'+str(i)] = ProbeResult(outcome, 3203 if outcome=='success' else None, 'node',url)
        self.app._accept_quality_batch(signature,readings,completed,total,quality_url_hash(url),error,())

    def test_all_failed_shared_target_is_not_a_green_success_or_double_counted(self):
        a = self.app
        self.batch(total=2)
        a.rescue.request.assert_not_called()
        self.batch(('codex',),1,2,2)
        text,color = a.display.call_args.args
        self.assertIn('Google/其他流量 0/52',text)
        self.assertIn('Codex 1/52',text)
        self.assertIn('Ctrl+F8',text)
        self.assertEqual(color,'#db4444')
        a.rescue.request.assert_called_once_with('google',automatic=True)
        self.assertEqual(len(a.logs),2)
        self.assertNotIn('private',repr(a.logs) + a._health_history.path.read_text())
        self.assertEqual(a.quality_store.record.call_count,156)
        a._refresh_log_table = Mock()
        a.clear_log()
        self.assertFalse(a.logs)
        self.assertFalse(History(a._health_history.path.parent).rows())

    def test_disabled_paused_mixed_and_outdated_scans_do_not_launch_diagnostics(self):
        a = self.app
        self.batch(signature='old')
        self.assertFalse(a.logs)
        self.batch(('other',))
        a._quality_scan = Scan()
        self.batch(('google',),success=1)
        a.s = replace(a.s,paused=True)
        a._quality_scan = Scan()
        self.batch(('google',))
        a.rescue.request.assert_not_called()

    def test_one_of_52_only_reviews_a_failed_current_node_on_that_route(self):
        a = self.app
        a.data['G'] = {'now':'private-0'}
        a.data['C'] = {'now':'private-7'}
        self.batch(('google',), success=1, total=2)
        self.batch(('codex',), success=1, completed=2, total=2)
        a.rescue.request.assert_called_once_with('codex', automatic=True)
        self.assertIn('1/52', a.display.call_args.args[0])
        self.assertIn('可达节点很少', a.logs[-1][0][-1])
        self.assertEqual(a.logs[-1][1], 'error')
        a.rescue.request.reset_mock()
        a._quality_scan = Scan()
        self.batch(('codex',), success=1, total=2)
        a.data['C']['now'] = 'private-0'
        self.batch(('google',), success=1, completed=2, total=2)
        a.rescue.request.assert_not_called()

    def test_small_or_skipped_scans_are_not_sparse_and_review_is_scoped(self):
        self.assertFalse(Batch(('google',), 1, 0, 8, 0).sparse)
        self.assertFalse(Batch(('google',), 1, 50, 0, 1).sparse)
        self.assertTrue(Batch(('google',), 1, 9, 0, 0).sparse)
        h = self.app._health_history
        h.append('review','current_failed',slot='codex')
        self.assertIsNone(h.append('review','current_failed',slot='private-0'))
        self.assertEqual(History(h.path.parent).rows()[0][0][2], 'Codex')

    def test_partial_result_is_neither_a_timeout_nor_a_complete_batch(self):
        a = self.app
        self.batch(completed=0,error='busy',indices=range(5))
        a.rescue.request.assert_not_called()
        self.batch(indices=range(5,52),status='skipped')
        a.rescue.request.assert_not_called()
        self.assertIn('0/52',a.display.call_args.args[0])
        self.assertIn('跳过 47',a.logs[-1][0][-1])
        self.assertEqual(a.display.call_args.args[1],'#deab22')

from dataclasses import replace
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, get_ident
import time
from types import SimpleNamespace as NS
from unittest import TestCase, mock

from monitor import GroupCheckResult, Settings
from network_watch import identify, Watch, Network
from network_rescue import Advice, RescuePanel, _AdviceButton, button_layout, failed_slot, sample, baseline


class LocalNetwork(TestCase):
    def test_empty_and_tunnel_are_not_wifi_identifiers(self):
        self.assertIsNone(identify(None, None))
        self.assertEqual(identify([(0,) * 14], None), Network('', False))
        rows = [(0, 0, 0, 12, 3, 4, 0, 0, 0, 9)]
        self.assertEqual(identify(rows, []), Network('', True))
        keys = [identify(rows, [(3, 6, n, 2, 12, 3)]).key for n in (1111, 2222)]
        self.assertNotEqual(keys[0], keys[1])
        self.assertTrue(all(len(k) == 64 for k in keys))

    def test_change_recheck_no_repeat_or_stale_quiet_preference(self):
        with TemporaryDirectory() as home:
            path = Path(home)/'quiet.json'
            w = Watch(path)
            first, second = Network('a'*64, True), Network('b'*64, True)
            self.assertFalse(w.poll(0, lambda: first))
            w.toggle()
            self.assertTrue(w.muted)
            self.assertFalse(w.poll(10, lambda: Network('', True)))
            self.assertFalse(w.poll(20, lambda: first))
            self.assertTrue(w.muted)
            self.assertFalse(w.poll(30, lambda: second))
            self.assertFalse(w.poll(31, lambda: second))
            self.assertTrue(w.poll(32, lambda: second))
            self.assertFalse(w.muted)
            self.assertFalse(w.poll(42, lambda: second))
            self.assertEqual(w.poll(90, lambda: second), '恢复运行')
            self.assertFalse(w.poll(91, lambda: second))
            loaded = Watch(path)
            loaded.poll(0, lambda: first)
            self.assertTrue(loaded.muted)
            loaded.toggle()
            self.assertFalse(Watch(path).quiet)


class Rescue(TestCase):
    def setUp(self):
        self.s = replace(Settings(), route_bindings={'google':'G', 'codex':'C'})
        self.r = GroupCheckResult('G','US01',{'US01':None,'US02':None},None,'')

    def test_paused_or_disabled_does_not_request_automatic_first_aid(self):
        for s in (replace(self.s, paused=True),
                  replace(self.s, group_policies={'G': {'monitor_enabled':False}})):
            self.assertFalse(failed_slot(s, {'G': self.r}))

    def test_distinguish_failures(self):
        self.assertEqual(failed_slot(self.s, {'G':self.r}),'google')
        for fields in ({'retry_after':20}, {'error':'controller'}, {'values':{}}, {'switch':True},
                       {'values':{'US01':None}}, {'values':{'US01':1,'US02':None}}):
            self.assertFalse(failed_slot(self.s, {'G':self.r._replace(**fields)}))
        self.assertFalse(failed_slot(self.s, {'Claude':self.r}))

    def test_borrowed_readings_never_override_real_failures(self):
        from monitor import _DisplaySamples
        data = _DisplaySamples(lambda n: ('source', n), self.r.values, {'UK03':12}, {}, 10)
        self.assertEqual(failed_slot(self.s, {'G':self.r._replace(values=data)}), 'google')
        data.own.clear()
        self.assertEqual(failed_slot(self.s, {'G':self.r._replace(values=data)}), '')

    def test_quality_subject_follow_and_last(self):
        from main import App
        a = NS(_quality_options=(('group', 4), ('one', 'two')), quality_select=mock.Mock(),
               update_route_cards=mock.Mock())
        for i, expected in ((2,'two'), (1,'one'), (0, None)):
            a.quality_select.current.return_value = i
            App._choose_quality_subject(a)
            self.assertEqual(a._quality_subject, (('group', 4), expected) if expected else None)

    def test_alternate_only_with_verified_control_success(self):
        from standalone.startup_review import NoConnection
        from probe_recheck import RecheckResult
        for status, label, target in [('recovered','Cloudflare',''), ('cross_only','Fake',''),
                                     ('cross_only','Apple','Apple')]:
            result = RecheckResult(status, cross=((label, 'success'),))
            self.assertEqual(NoConnection('', result).alternate, target)

    def test_cancelled_delivery(self):
        p = object.__new__(RescuePanel)
        p.app = NS(closing=False)
        p.observe = mock.Mock()
        p.task = token = object()
        p.state = lambda: 2
        p.present = mock.Mock()
        p.finish(object(), 2, False, Advice('test', 'ignored'))
        p.present.assert_not_called()
        p.finish(token, 1, False, Advice('test', 'ignored'))
        self.assertEqual(p.present.call_args.args[0].action, 'retry')

    @mock.patch('network_rescue.read_windows_proxy_state', return_value={'enabled':False})
    @mock.patch('network_rescue.recheck_failures')
    def test_bad_local_tun_shape_does_not_report_an_exit_or_write(self, probe, _):
        source = mock.Mock(backend=object())
        for value in (None, 'bad', {}, {'enable':0}):
            source.controller.return_value.configs.return_value = {'mode':'rule','tun':value}
            item = sample(self.s, {}, 'google', source, lambda: True, False)
            self.assertEqual((item.action, item.evidence),('capture','tun_unknown'))
        probe.assert_not_called()
        source.controller.return_value.switch.assert_not_called()

    def test_external_tun_blocks_probes(self):
        for conflict in (True, None):
            source = NS(backend=object())
            self.assertEqual(sample(self.s, {}, 'google', source, lambda: True, conflict).action,'capture')

    @mock.patch('network_rescue.read_windows_proxy_state', return_value={'enabled':False})
    @mock.patch('network_rescue.recheck_failures')
    def test_only_eligible_nodes_and_no_auto_switch(self, check, state):
        source = mock.Mock(backend=None)
        source.controller.return_value.configs.return_value = {'mode':'rule'}
        check.return_value = NS(text=lambda:'partial', status='cross_only')
        data = {'G':{'all':['US01','UK02'],'now':'US01'},'US01':{'type':'VLESS'},'UK02':{'type':'VLESS'}}
        answer = sample(self.s, data, 'google', source, lambda: True, False)
        self.assertEqual(answer.action,'diagnostics')
        self.assertEqual(tuple(check.call_args.kwargs['names']), ('US01',))
        source.controller.return_value.switch.assert_not_called()
        for status in ('outdated', 'cancelled'):
            check.return_value = NS(status=status)
            self.assertIsNone(sample(self.s, data, 'google', source, lambda: True, False))

    @mock.patch('network_rescue.read_windows_proxy_state', return_value={'enabled':False})
    @mock.patch('network_rescue.recheck_failures')
    def test_recovery_title_describes_the_current_node_only_with_evidence(self, check, state):
        from probe_recheck import RecheckResult
        source = mock.Mock(backend=None)
        source.controller.return_value.configs.return_value = {'mode':'rule'}
        data = {'G':{'all':['US01','US02'],'now':'US01'},'US01':{'type':'VLESS'},'US02':{'type':'VLESS'}}
        for outcome, caption in [('success','当前节点有响应'), ('timeout','当前节点未连通'),
                                 ('failed','当前节点未连通'), ('','当前节点未确认')]:
            check.return_value = RecheckResult('recovered', current_status=outcome)
            answer = sample(self.s, data, 'google', source, lambda: True, False)
            self.assertIn(caption, answer.title)
            self.assertEqual(answer.action, 'diagnostics' if outcome == 'success' else 'google')
        source.controller.return_value.switch.assert_not_called()

    def test_local_dns_error_does_not_probe_or_reset(self):
        with mock.patch('socket.getaddrinfo', side_effect=OSError), mock.patch('requests.Session') as req:
            self.assertIn('DNS',baseline())
            req.assert_not_called()

    def test_cancel_between_dns_and_https(self):
        valid = mock.Mock(side_effect=[True, False])
        with mock.patch('socket.getaddrinfo'), mock.patch('requests.Session') as req:
            self.assertIsNone(baseline(valid))
            req.assert_not_called()


class PanelTests(TestCase):
    """Exercise panel state and dispatch without a Tk interpreter or live network."""

    def setUp(self):
        self.net = Network('a'*64, True)
        self.other = Network('b'*64, True)
        self.read = self.enterContext(mock.patch('network_rescue.current_network', return_value=self.net))
        self.write = self.enterContext(mock.patch('network_watch.atomic_write'))
        self.enterContext(mock.patch('network_rescue.review', side_effect=AssertionError('unexpected review')))
        self.enterContext(mock.patch('network_rescue.messagebox.askyesno', return_value=False))
        self.a = a = NS(
            s=replace(Settings(), group='G', route_bindings={'google':'G', 'codex':'C'}),
            data={'G':{'now':'US01'}, 'C':{'now':'UK02'}}, quality_signature='q',
            generation=0, evidence_revision=0, runtime_revision=0, connection_stale=False,
            closing=False, config_read_failed=False, independent=False, local_task='', busy=False,
            app_routes=NS(writing=False), root=object(), group_retry_until={}, route_next_due={},
            _repair_blocked=lambda: a.busy, _restore_blocked=lambda: False, _repair_draft=lambda: False,
            _has_inventory_draft=lambda: False, route_for_group=lambda group: 'google',
            record=mock.Mock(), display=mock.Mock(), events=Queue(), _new_probe_session=mock.Mock(),
            _invalidate_evidence=mock.Mock(), proxy_bar=mock.Mock(), managed_group_names=lambda data: ('G',),
            launch_multi=mock.Mock(), recover=mock.Mock(), select_page=mock.Mock(), _toggle=mock.Mock(),
            _shareable_diagnostics=lambda: False, _open_network_care=mock.Mock(), active_page=1)
        self.p = p = object.__new__(RescuePanel)
        p.app, p.card = a, mock.Mock()
        p.slot = p.revalidate = p.pref_key = ''
        p.task = p.pending = p.advice = p.stamp = p._layout = None
        p.automatic = p.confirming = False
        p.network_epoch = p.next_auto = 0
        p.watch = Watch(mock.Mock(read_text=mock.Mock(return_value='[]')), uptime=lambda: 0)
        p.watch.poll(time.monotonic(), self.read)
        p.head, p.bar, p.detail = mock.Mock(), mock.Mock(), mock.Mock()
        p._history_open = False
        p.history_button = mock.Mock(content_width=mock.Mock(return_value=68))
        p.head.winfo_reqwidth.return_value = 300
        p.card.body.winfo_width.return_value = 640
        p.act, p.repeat, p.pref, p.hide = (mock.Mock(content_width=mock.Mock(return_value=w))
                                         for w in (164, 68, 164, 68))

    def independent(self):
        a = self.a
        a.independent = True
        a.backend = NS(core=None, sources=NS(active={'id':'source'}, revision=1, recovery_required=False))
        a._live = lambda: a.backend.core is not None
        a._capture_open = False

    def test_standby_assistance_opens_only_the_failed_groups_offline_editor(self):
        from standalone import pair_policy
        self.independent()
        a,p = self.a,self.p
        a.inventory = mock.Mock()
        tag = 'b'*64
        a.s = replace(a.s, group_policies={'C':{'ssh_pair':tag}})
        p.start_failed(pair_policy.issue('C',tag))
        self.assertEqual(p.advice.action, 'standby')
        p.apply()
        a.inventory.pick_offline.assert_called_once_with('C')
        a._toggle.assert_not_called()
        a.launch_multi.assert_not_called()
        self.assertEqual(a.s.group_policies['C']['ssh_pair'],tag)

    def test_standby_assistance_does_not_follow_a_changed_binding(self):
        from standalone import pair_policy
        self.independent()
        a,p = self.a,self.p
        a.inventory = mock.Mock()
        a.s = replace(a.s, group_policies={'G':{'ssh_pair':'b'*64}})
        p.start_failed(pair_policy.issue('G','a'*64))
        self.assertIsNone(p.advice)
        p.start_failed(pair_policy.issue('G','b'*64))
        a.s = replace(a.s, group_policies={})
        p.apply()
        a.inventory.pick_offline.assert_not_called()
        a._toggle.assert_not_called()

    def test_layout_at_small_work_area_and_high_dpi(self):
        from main import monitor_window_geometry
        for scale in (1, 1.25, 1.5, 1.75, 2, 2.5, 3):
            w, h, *_ = monitor_window_geometry((0, 0, 1024, 768 - round(40*scale)), scale)
            rail = 82 if w/scale < 565 else 127 if w/scale < 716 else 182
            body = w - round(rail*scale) - (18 if w/scale < 716 else 32) - 22
            widths = [round(n * 13 * scale) + 20 for n in (6, 2, 6, 2)]
            cols = button_layout(body, widths)
            self.assertLessEqual(sum(max(widths[i::cols]) for i in range(cols)) + 5*(cols-1), body)
            self.assertGreaterEqual(cols, 2)
            self.assertGreater(h, 0)
        self.assertEqual(button_layout(260, [164, 68, 68, 164]), 1)
        self.assertEqual(button_layout(260, [164, 68, 164, 68]), 2)

    def test_resize_wrap_and_preference_refresh_without_new_advice(self):
        p = self.p
        p.present(Advice('title', 'details'))
        self.assertEqual(p.bar.grid.call_args.kwargs['row'], 1)
        p.layout(1000)
        self.assertEqual(p.bar.grid.call_args.kwargs['row'], 0)
        p.layout(310)
        self.assertEqual(p.hide.grid.call_args.kwargs['row'], 1)
        self.assertEqual(p.pref.grid.call_args.kwargs['row'], 1)
        p.detail.configure.assert_called_with(wraplength=304)
        p.bar.grid.reset_mock()
        p.layout(310)
        p.bar.grid.assert_not_called()
        self.read.return_value = Network('', True)
        p.observe(time.monotonic(), force=True)
        p.pref.grid_forget.assert_called_once()
        self.read.return_value = self.net
        p.observe(time.monotonic(), force=True)
        self.assertEqual(p.pref_key, self.net.key)
        p.pref.set_text.assert_called_with('本网络静默')

    def test_mouse_release_cannot_authorize_a_different_result(self):
        b = object.__new__(_AdviceButton)
        b._pressed_target, b._target = 'old', lambda: 'new'
        b._refresh, b._command = mock.Mock(), mock.Mock()
        b._disabled = False
        b._on_click(NS(num=1))
        b._command.assert_not_called()
        b._on_click()  # Keyboard activation still works.
        b._command.assert_called_once()

    def test_mute_closes_only_automatic_and_manual_can_unmute(self):
        p = self.p
        p.present(Advice('自动', '详细'), automatic=True)
        p.preference()
        self.assertIsNone(p.advice)
        self.assertTrue(p.watch.muted)
        p.present(Advice('自动', '详细'), automatic=True)
        self.assertIsNone(p.advice)
        p.present(Advice('手动', '详细'))
        p.pref.set_text.assert_called_with('恢复自动提示')
        p.preference()
        self.assertFalse(p.watch.muted)
        p.preference()
        self.assertEqual(p.advice.title, '手动')

    def test_cannot_mute_another_network_or_overwrite_on_error(self):
        p = self.p
        p.present(Advice('手动', '详细'))
        self.write.side_effect = OSError
        p.preference()
        self.assertFalse(p.watch.muted)
        self.write.reset_mock()
        self.read.return_value = self.other
        p.preference()
        self.assertFalse(p.watch.muted)
        self.assertFalse(p.pref_key)
        self.write.assert_not_called()

    def test_handover_before_pending_dispatch_and_offline_capture_refresh(self):
        self.independent()
        p, a = self.p, self.a
        a._capture_open = True
        a.render_capture_center = mock.Mock()
        a._inspect_capture = mock.Mock()
        a.busy = True
        p.request('google', automatic=True)
        self.assertIsNotNone(p.pending)
        a.busy = False
        self.read.return_value = self.other
        now = time.monotonic() + 9
        p.tick(now)
        self.assertIsNone(p.pending)
        self.assertIsNone(p.advice)
        p.tick(now + 2)
        a.render_capture_center.assert_called_once()
        a._inspect_capture.assert_called_once()
        a._invalidate_evidence.assert_called_once()
        self.assertEqual(p.next_auto, 0)

    def test_resume_before_event_delivery_drops_result_and_refreshes_once(self):
        p, a = self.p, self.a
        p.task = token = object()
        p.present(Advice('检查中', '', '', ''))
        p.watch.last -= 40
        p.finish(token, p.stamp, False, Advice('旧结论', ''))
        self.assertEqual(p.advice.action, 'retry')
        p.tick(time.monotonic())
        p.tick(time.monotonic())
        a._new_probe_session.assert_called_once()
        self.assertIn('G', a.route_next_due)
        self.assertNotIn('旧结论', str(a.record.call_args_list))

    def test_real_worker_delivers_only_through_queue_and_manual_request_joins_auto(self):
        p, a = self.p, self.a
        p.watch.quiet = [self.net.key]
        owner = get_ident()
        worker_ids = []
        released = Event()

        def work(valid):
            worker_ids.append(get_ident())
            if released.wait(3) and valid():
                return Advice('复查完成', '结果')

        self.addCleanup(released.set)
        p.start(work, True)
        token = p.task
        p.request()
        p.repeat_check()
        self.assertIs(p.task, token)
        p.repeat.configure.assert_called_with(state='disabled')
        released.set()
        kind, *args = a.events.get(timeout=3)
        self.assertEqual(kind, 'rescue_result')
        self.assertNotEqual(worker_ids, [owner])
        self.assertEqual(len(worker_ids), 1)
        a.record.assert_not_called()
        p.finish(*args)
        self.assertEqual(p.advice.title, '复查完成')
        self.assertFalse(p.automatic)
        p.repeat.configure.assert_called_with(state='normal')

    def test_close_ignores_queued_result_and_never_reopens(self):
        p, a = self.p, self.a
        p.start(lambda valid: Advice('旧结果', ''), False)
        kind, *args = a.events.get(timeout=3)
        p.close()
        self.assertEqual(kind, 'rescue_result')
        p.finish(*args)
        self.assertIsNone(p.advice)
        a.record.assert_not_called()
        p.card.pack_forget.assert_called_once()

    def test_replaced_core_root_releases_ui_before_old_worker_completes(self):
        self.independent()
        p, a = self.p, self.a
        a.backend.engine_root = 'old'
        with mock.patch('network_rescue.threading.Thread') as thread:
            work = mock.Mock()
            p.start(work, False)
            a.backend.engine_root = 'new'
            p.tick(time.monotonic())
            self.assertIsNone(p.task)
            self.assertEqual(p.advice.action, 'retry')
            p.repeat.configure.assert_called_with(state='normal')
            thread.call_args.kwargs['target']()
            work.assert_not_called()
            self.assertTrue(a.events.empty())

    def test_close_before_worker_start_and_start_failure_unlock_repeat(self):
        p, a = self.p, self.a
        work = mock.Mock()
        with mock.patch('network_rescue.threading.Thread') as thread:
            p.start(work, False)
            p.close()
            thread.call_args.kwargs['target']()
            work.assert_not_called()
            self.assertTrue(a.events.empty())
            thread.return_value.start.side_effect = RuntimeError
            p.start(work, False)
        self.assertIsNone(p.task)
        self.assertEqual(p.advice.action, 'log')
        p.repeat.configure.assert_called_with(state='normal')

    def test_repeat_uses_original_group_and_preserves_cooldown(self):
        p, a = self.p, self.a
        p.slot = 'codex'
        p.present(Advice('复查', ''))
        a.group_retry_until['C'] = time.monotonic() + 60
        p.repeat_check()
        self.assertEqual(p.advice.action, 'log')
        self.assertEqual(p.slot, 'codex')
        self.assertIsNone(p.task)
        p.repeat.configure.assert_called_with(state='normal')

    def test_muted_or_paused_queue_cannot_issue_probes(self):
        p, a = self.p, self.a
        with mock.patch.object(p, 'start') as start:
            p.watch.quiet = [self.net.key]
            p.request('google', automatic=True)
            self.assertIsNone(p.pending)
            self.assertFalse(p.next_auto)
            p.watch.quiet = []
            a.busy = True
            p.request('google', automatic=True)
            self.assertIsNotNone(p.pending)
            a.s = replace(a.s, paused=True)
            a.busy = False
            p.run_pending()
            self.assertIsNone(p.pending)
            start.assert_not_called()
            p.request('google')
            start.assert_called_once()

    def test_unrelated_revision_keeps_evidence_and_identity_change_preserves_redacted_history(self):
        p = self.p
        p.present(Advice('当前节点未连通', '原始详情 https://example.invalid/?token=hidden', '复查本组',
                         'google', 'current_failed'))
        self.a.evidence_revision += 1
        p.tick(time.monotonic())
        self.assertEqual(p.advice.action, 'google')
        self.a.data['G']['now'] = 'US02'
        p.tick(time.monotonic())
        self.assertEqual(p.advice.action, 'retry')
        self.assertEqual(p.projection().status, 'old_environment')
        self.assertIn('当前节点未连通', p.advice.detail)
        self.assertIn('原始详情', p.advice.detail)
        self.assertNotIn('hidden', p.advice.detail)

    def test_controller_wait_stops_dispatch_before_configs(self):
        p = self.p
        with mock.patch('network_rescue.review_wait', return_value=60), \
                mock.patch('network_rescue.controller_backoff', side_effect=[60, 0]), \
                mock.patch.object(p, 'start') as start:
            p.request()
            self.assertEqual(p.advice.action, 'connect')
            p.repeat_check()
            self.assertEqual(p.advice.action, 'log')
            start.assert_not_called()

    def test_expired_alternate_and_changed_tun_cannot_apply(self):
        p, a = self.p, self.a
        self.independent()
        p.start_failed(NS(conflict=False, alternate='Apple'))
        p.shown_at -= 181
        p.apply()
        a._toggle.assert_not_called()
        self.assertEqual(p.advice.action, 'retry')
        a.runtime = {'mode':'rule', 'tun':{'enable':False}}
        p.present(Advice('基础网络', '', '检查接管', 'capture'))
        a.runtime['tun']['enable'] = True
        p.apply()
        self.assertEqual(p.advice.action, 'retry')

    def test_resume_without_route_evidence_rejects_old_callback(self):
        p, a = self.p, self.a
        p.task = token = object()
        p.present(Advice('检查中', '', '', ''))
        self.read.return_value = None
        p.watch.last -= 40
        p.finish(token, p.stamp, False, Advice('旧结论', ''))
        self.assertIsNone(p.task)
        self.assertEqual(p.advice.action, 'retry')
        self.assertNotIn('旧结论', str(a.record.call_args_list))
        self.assertFalse(p.pref_key)

    def test_successful_confirmation_starts_only_one_baseline(self):
        p, a = self.p, self.a
        p.present(Advice('检查', '', '基础网络', 'baseline'))
        with mock.patch('network_rescue.messagebox.askyesno', return_value=True), \
                mock.patch('network_rescue.baseline', return_value='完成') as check:
            p.apply()
            p.apply()
            _, *args = a.events.get(timeout=3)
            check.assert_called_once()
        p.finish(*args)
        self.assertEqual(p.advice.action, 'capture')
        self.assertEqual(p.advice.detail, '完成')

    def test_queued_group_does_not_run_after_rebinding(self):
        p, a = self.p, self.a
        a.busy = True
        p.request('google', automatic=True)
        a.s.route_bindings['google'] = 'C'
        a.busy = False
        p.run_pending()
        self.assertIsNone(p.pending)
        self.assertIsNone(p.task)
        self.assertIsNone(p.advice)

    def test_new_node_or_source_cannot_consume_old_action(self):
        p, a = self.p, self.a
        p.slot = 'google'
        p.present(Advice('结果', '', '复查本组', 'google'))
        a.data['G']['now'] = 'US02'
        p.apply()
        self.assertEqual(p.advice.action, 'retry')
        a.launch_multi.assert_not_called()
        self.independent()
        p.present(Advice('结果', '', '换目标重试', 'alternate/Apple'))
        a.backend.sources.revision += 1
        p.apply()
        a._toggle.assert_not_called()
        self.assertEqual(p.advice.action, 'retry')

    def test_stale_suggestion_retires_while_card_idle(self):
        p, a = self.p, self.a
        p.present(Advice('结果', ''))
        a.connection_stale = True
        p.tick(time.monotonic())
        self.assertEqual(p.advice.action, 'retry')
        p.close()
        p.present(Advice('结果', ''), automatic=True)
        a.evidence_revision += 1
        p.tick(time.monotonic())
        self.assertIsNotNone(p.advice)
        a.s = replace(a.s, secret='another-controller')
        p.tick(time.monotonic())
        self.assertIsNone(p.advice)

    def test_changed_or_closed_during_confirmation_cannot_issue_request(self):
        p, a = self.p, self.a
        for change in (p.close, lambda: setattr(a, 'runtime', {'mode': 'global'}),
                       lambda: setattr(self.read, 'return_value', self.other)):
            p.present(Advice('检查', '', '基础网络', 'baseline'))
            with mock.patch('network_rescue.messagebox.askyesno', side_effect=lambda *args, **kw: change() or True), \
                    mock.patch.object(p, 'start') as start:
                p.apply()
                start.assert_not_called()
                self.assertFalse(p.confirming)

    def test_group_action_is_measurement_only_and_busy_does_not_lose_card(self):
        p, a = self.p, self.a
        p.slot = 'codex'
        p.present(Advice('结果', '', '复查本组', 'codex'))
        a.busy = True
        p.apply()
        self.assertEqual(p.advice.action, 'codex')
        a.busy = False
        p.apply()
        a.launch_multi.assert_called_once_with(probe_all=False, allow_switch=False, only_slot='codex')
        a.recover.assert_not_called()

    def test_capture_without_report_and_catalog_restore_from_log_page(self):
        p, a = self.p, self.a
        p.present(Advice('结果', '', '检查接管', 'capture'))
        p.apply()
        a.select_page.assert_called_once_with(2, settings_section='connect')
        a._open_network_care.assert_not_called()
        self.independent()
        a.backend.sources.recovery_required = True
        a.select_page.side_effect = lambda i: setattr(a, 'active_page', i)
        p.request()
        self.assertEqual(p.advice.action, 'restore')
        p.apply()
        self.assertEqual(a.active_page, 6)
        a.recover.assert_called_once_with('connect')

    def test_all_failed_panel_summarizes_without_claiming_every_node_timed_out(self):
        from standalone.startup_review import NoConnection
        self.independent()
        failure = NoConnection('超时 0，未连通 63，跳过 0', tested=63)
        self.p.start_failed(failure)
        self.assertIn('63 个节点', self.p.advice.title)
        self.assertNotIn('超时', self.p.advice.title)
        self.assertNotIn('跳过', self.p.advice.detail)
        self.assertEqual(self.p.advice.action, 'baseline')
        self.assertIn('未连通 63', str(failure))
        self.p.start_failed(NoConnection('', locked=True, tested=1))
        self.assertIn('锁定节点', self.p.advice.title)
        self.a._toggle.assert_not_called()

    def test_group_no_reply_has_a_scoped_manual_retry(self):
        from standalone.startup_review import NoConnection
        self.independent()
        self.p.start_failed(NoConnection('', unreported=True))
        self.assertEqual(self.p.advice.action,'individual')
        self.a._toggle.assert_not_called()
        self.p.apply()
        self.a._toggle.assert_called_once_with(system=False, individual=True)

    def test_port_only_retry_preserves_draft_and_never_toggles_running_core(self):
        p, a = self.p, self.a
        self.independent()
        p.start_failed(NS(conflict=False, alternate='Apple'))
        a._repair_draft = lambda: True
        p.apply()
        a._toggle.assert_not_called()
        a._repair_draft = lambda: False
        p.apply()
        a._toggle.assert_called_once_with(system=False, alternate='Apple')
        p.request()
        self.assertEqual(p.advice.action, 'reconnect')
        a.backend.core = object()
        p.apply()
        self.assertEqual(a._toggle.call_count, 1)
        self.assertEqual(p.advice.action, 'retry')

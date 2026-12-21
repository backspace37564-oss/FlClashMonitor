"""Headless checks for both diagnostic views and the private-core repair transaction."""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock, patch

import diagnostics as d
import main
import monitor
from standalone.desktop import Desktop
from standalone.engine import LocalController
from standalone.live import LiveRules, encoded
from standalone.sources import Problem
from test_regressions import example_data, immediate_thread, standard_rules


def panel(cls, settings):
    app = cls.__new__(cls)
    app.s = settings
    app.root = Mock()
    app.events = Queue()
    app.switch_lock = threading.Lock()
    app.cancel = threading.Event()
    app.active_page = 3
    app.generation = app.runtime_revision = app.evidence_revision = app._diagnostic_revision = 1
    app.diagnostic_report = app.override_cancel = app.pending = app._repair_comparison = None
    app.diagnostic_busy = app.diagnostic_waiting = app.diagnostic_repairing = False
    app.busy = app.closing = app.connection_stale = app._home_failed_runtime = False
    app.runtime_busy = app.egress_busy = app.updating = app.config_read_failed = False
    app.downloading_update = app.changing_live = app._recovery_confirming = False
    app.local_task = app.connection_loss = app.leak_fingerprint = ''
    app.domestic_retry_until = 0
    app.app_routes = SimpleNamespace(writing=False)
    app.inventory = SimpleNamespace(dirty=False)
    app.data = example_data()
    app.runtime = {'mode': 'rule', 'tun': {'enable': True, 'strict-route': False}}
    app.live_rules = standard_rules(settings)
    app.domestic_health = {}
    app.route_results = {}
    app.ready = False
    for name in ('display', '_set_quick', '_set_diagnostic_selection_enabled', 'diagnostic_title',
                 'diagnostic_copy_btn', 'diagnostic_export_btn', 'diagnostic_details_btn',
                 '_diagnostic_title_label', 'diagnostic_next_btn', 'diagnostic_repair_btn',
                 'diagnostic_text', '_copy_text', 'update_route_cards', 'update_domain_status',
                 'update_live_route_conflicts', '_refresh_domestic_probe_vars', 'update_pause_label',
                 '_refresh_tray_menu', '_sync_backup_action', '_refresh_mode_desc', 'select_page'):
        setattr(app, name, Mock())
    return app


def text_of(app):
    return ''.join(call.args[1] for call in app.diagnostic_text.insert.call_args_list)


def report():
    return d.DiagnosticReport(datetime.now(), (
        d.Finding('旧规则', 'error', '原分流明细', 'settings', 'route.mismatch'),
        d.Finding('旧线路', 'warning', '原节点', 'claude', 'controller.rate_limit', 90, 'rate_limit'),
        d.Finding('直连', 'warning', '限流', 'domestic', 'domestic.paused', 42),
        d.Finding('严格路由', 'warning', '请核对', '', 'leak.tun_strict_route'),
        d.Finding('检查范围', 'info', '此前检查范围', history='原记录'),
    ), 'proof', private_names=(('private', 'alias'),), legacy_upgrade='legacy',
        protection=Mock(), review='上次复查', routing_only=True)


class ReportLifecycle(unittest.TestCase):
    def setUp(self):
        self.write = self.enterContext(patch('main.write_config_json'))
        self.ask = self.enterContext(patch('main.messagebox.askyesno'))
        self.picker = self.enterContext(patch('main.filedialog.asksaveasfilename'))

    def assert_inert(self, app, old):
        self.assertTrue(old.stale)
        self.assertFalse(old.evidence or old.legacy_upgrade or old.protection or old.private_names)
        self.assertFalse(any(item.action or item.retry_after or item.cooldown_kind for item in old.findings))
        self.assertIsNone(d.diagnostic_repair_plan(old))
        self.assertFalse(d.diagnostic_next_action(old) or app._shareable_diagnostics())
        for share in (d.diagnostic_share_summary, d.diagnostic_export_payload):
            with self.assertRaises(ValueError):
                share(old, app.s)
        app.diagnostic_copy_btn.configure.assert_called_with(state='disabled')
        app.diagnostic_export_btn.configure.assert_called_with(state='disabled')
        app.copy_diagnostics()
        app.export_diagnostics()
        app.repair_diagnostics()
        app.diagnostic_next()
        app._diagnostic_route('claude')
        app._open_network_care(offer=True)
        self.ask.assert_not_called()
        self.picker.assert_not_called()
        app._copy_text.assert_not_called()
        app.select_page.assert_not_called()

    def test_refresh_retains_expandable_readout_until_controller_reset_or_new_check(self):
        for cls in (main.App, Desktop):
            with self.subTest(mode=cls.__name__):
                app = panel(cls, monitor.Settings())
                app._observe_evidence()
                app.show_diagnostics(report())
                limits = app.domestic_retry_until, app.s.route_cooldowns.copy()
                app.egress_last = {'claude': 'opaque'}
                app.live_rules.reverse()
                app._observe_evidence()
                self.assertFalse(app.egress_last or app.diagnostic_report)
                self.assertIn('只读', app.diagnostic_title.set.call_args.args[0])
                self.assert_inert(app, app._diagnostic_snapshot)
                app.diagnostic_text.insert.reset_mock()
                app._toggle_diagnostic_details()
                app.live_rules.reverse()
                app._observe_evidence()
                app._render_diagnostic_text()
                self.assertIn('此前检查范围', text_of(app))
                self.assertIn('原记录', text_of(app))
                self.assertIn('上次复查', text_of(app))
                self.assertNotIn('route-link', str(app.diagnostic_text.insert.call_args_list))
                self.assertEqual(limits, (app.domestic_retry_until, app.s.route_cooldowns))
                app.show_diagnostics(d.error_report('本次检查'))
                self.assertIsNone(app._diagnostic_snapshot)
                self.assertTrue(app._shareable_diagnostics())
                app._invalidate_evidence('changed')
                app.s = replace(app.s, secret='different')
                app._invalidate_evidence('new controller')
                self.assertIsNone(app._diagnostic_snapshot)

    def test_late_result_keeps_same_binding_backoff_once_without_repair_or_auto_retry(self):
        for cls in (main.App, Desktop):
            app = panel(cls, monitor.Settings())
            app.start_diagnostics = Mock()
            app.diagnostic_busy = app.diagnostic_repairing = True
            app._repair_request = ('diagnostics', ())
            event = ('diagnostics_done', 0, 1, report(), app.s)
            app._handle_event(event)
            self.assertIn('原分流明细', text_of(app))
            self.assert_inert(app, app.diagnostic_report)
            self.assertGreater(app.domestic_retry_until, 0)
            self.assertGreater(monitor.route_cooldown_remaining(app.s, 'claude'), 80)
            limits = app.domestic_retry_until, app.s.route_cooldowns.copy()
            app._handle_event(event)
            app.show_diagnostics(app.diagnostic_report)
            self.assertEqual(limits, (app.domestic_retry_until, app.s.route_cooldowns))
            app.start_diagnostics.assert_not_called()
            self.assertFalse(app.diagnostic_repairing or app.diagnostic_busy or app._repair_request)

    def test_cross_controller_drops_details_even_with_matching_counters(self):
        for cls in (main.App, Desktop):
            for change in (dict(api='http://127.0.0.1:8812'), dict(secret='new')):
                app = panel(cls, monitor.Settings())
                app.diagnostic_busy = True
                app._handle_event(('diagnostics_done', 1, 1, report(), replace(app.s, **change)))
                self.assert_inert(app, app.diagnostic_report)
                self.assertNotIn('原分流明细', text_of(app))
                self.assertNotIn('上次复查', text_of(app))
                self.assertFalse(app.domestic_retry_until or app.s.route_cooldowns)
        self.write.assert_not_called()

    def test_changed_targets_and_existing_countdown_do_not_create_deadlines(self):
        app = panel(main.App, monitor.Settings())
        app.diagnostic_busy = True
        before = replace(app.s, route_bindings={**app.s.route_bindings, 'claude': 'other'},
                         domestic_probe_domains=())
        extra = d.Finding('等待', 'info', '原倒计时', 'muse', 'service.cooldown', 88)
        old = replace(report(), findings=(*report().findings, extra))
        app._handle_event(('diagnostics_done', 0, 1, old, before))
        self.assertFalse(app.domestic_retry_until or app.s.route_cooldowns)
        self.write.assert_not_called()

    def test_invalidation_during_file_dialog_never_writes(self):
        app = panel(main.App, monitor.Settings())
        app.show_diagnostics(d.error_report('readable'))
        self.picker.side_effect = lambda **kw: app._invalidate_evidence('changed') or 'ignored.json'
        with patch('main.write_user_export') as write:
            app.export_diagnostics()
            write.assert_not_called()

    def test_footer_on_history_runs_only_fresh_read_in_original_scope(self):
        for cls in (main.App, Desktop):
            app = panel(cls, monitor.Settings())
            app.backend = SimpleNamespace(sources=SimpleNamespace(recovery_required=False))
            app.show_diagnostics(report())
            app._expire_diagnostics('policy changed')
            app.start_diagnostics = Mock()
            app.recover('diagnostics')
            app.start_diagnostics.assert_called_once_with(routing_only=True)
            self.ask.assert_not_called()

    def test_strict_route_still_requires_separate_default_no_confirmation(self):
        from test_network_care import read, runtime
        for cls in (main.App, Desktop):
            app = panel(cls, monitor.Settings())
            app.runtime = runtime(**{'strict-route': False})
            app._strict_route = read(app.runtime)
            app.protection = Mock(checking=False)
            self.ask.return_value = False
            app._request_runtime_change('strict', True)
            self.assertEqual(self.ask.call_args.kwargs['default'], 'no')
            self.assertIn('严格路由', self.ask.call_args.args[1])
            self.assertFalse(app.runtime_busy or app._strict_route.value)
        self.assertEqual(self.ask.call_count, 2)
        self.write.assert_not_called()

    def test_classic_confirmation_still_uses_managed_override(self):
        app = panel(main.App, monitor.Settings())
        app.configure_override = Mock()
        app.show_diagnostics(report())
        app.repair_diagnostics()
        self.assertIn('重启 FlClash', self.ask.call_args.args[1])
        app.configure_override.assert_called_once_with(confirmed=True, repair_evidence='proof')


class IndependentRepair(unittest.TestCase):
    def setUp(self):
        for module in ('main', 'standalone.desktop'):
            self.enterContext(patch(module + '.threading', SimpleNamespace(Thread=immediate_thread,
                                                                          Event=threading.Event)))
        self.ask = self.enterContext(patch('main.messagebox.askyesno', return_value=True))
        self.write = self.enterContext(patch('main.write_config_json'))
        self.enterContext(patch('standalone.windows_tun.other_tun', return_value=False))
        self.enterContext(patch('standalone.windows_tun.elevated', return_value=True))
        for name in ('main.Controller', 'main.stop_flclash', 'main.start_flclash', 'main.change_override',
                     'main.find_root', 'diagnostics.legacy_upgrade_evidence', 'flclash_setup.find_client_root'):
            forbidden = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(forbidden.assert_not_called)
        self.scan = self.enterContext(patch('main.run_diagnostics', side_effect=self.offline_scan))
        self.app = app = panel(Desktop, monitor.Settings(secret='private-test-secret'))
        app.configure_override = Mock()
        app._apply_live_rules = Mock()
        self.api = api = Mock(independent_controller=True)
        api.proxies.return_value = app.data
        api.configs.side_effect = lambda: app.runtime
        api.rules.side_effect = lambda: app.live_rules
        api.active_route_counts.return_value = {}
        self.live = live = SimpleNamespace(lock=threading.RLock(), failed=False, settings=app.s,
                                           change=Mock(side_effect=self.apply_rules))
        api.owner = self.core = SimpleNamespace(settings=app.s, api=api, live=live,
                                                alive=lambda: True, owned=Mock(return_value=True))
        app.backend = SimpleNamespace(core=self.core, sources=SimpleNamespace(recovery_required=False))
        self.addCleanup(app.configure_override.assert_not_called)
        self.addCleanup(app._apply_live_rules.assert_not_called)
        self.addCleanup(api.set_tun.assert_not_called)
        self.addCleanup(api.patch_configs.assert_not_called)

    def offline_scan(self, settings, *, controller, **options):
        self.assertIs(controller, LocalController)
        return d.run_diagnostics(settings, controller=lambda _: self.api, windows_proxy=dict,
                                 port_open=lambda _: True, log_path=Path('missing-diagnostic-test-log'), **options)

    def apply_rules(self, settings):
        self.assertTrue(self.app.switch_lock.locked())
        self.assertFalse(self.app.diagnostic_waiting)
        self.live.settings = self.core.settings = settings
        self.app.live_rules = standard_rules(settings)

    def diagnose(self, kind='override'):
        app = self.app
        if kind == 'override':
            app.live_rules[-1]['proxy'] = 'DIRECT'
        elif kind == 'minimax':
            app.s = replace(app.s, domestic_domains=('minimax.chat',), domestic_probe_domains=('minimax.chat',))
            self.core.settings = self.live.settings = app.s
            app.domestic_domains_var = Mock()
            app.domestic_domains_var.get.return_value = 'minimax.chat'
            app.live_rules = standard_rules(app.s)
        else:
            app.runtime['mode'] = 'global'
        original = self.offline_scan(app.s, **app._diagnostic_options('routes'))
        self.assertEqual(d.diagnostic_repair_plan(original).kind, kind)
        app.show_diagnostics(original)
        return original

    def drain(self):
        app = self.app
        while not app.events.empty():
            app._handle_event(app.events.get_nowait())
        self.assertFalse(app.diagnostic_waiting or app.diagnostic_repairing or app.diagnostic_busy
                         or app.local_task or app.runtime_busy or app.changing_live or app._repair_comparison)

    def test_background_refresh_defers_one_confirmation_and_never_auto_confirms(self):
        app = self.app
        self.diagnose()
        app.busy, app.last_launch_kind = True, 'quality'
        app.root.after.reset_mock()
        app.repair_diagnostics()
        app.repair_diagnostics()
        self.ask.assert_not_called()
        app.root.after.assert_called_once()
        _, callback, *args = app.root.after.call_args.args
        app.busy = False
        self.ask.return_value = False
        callback(*args)
        self.drain()
        self.ask.assert_called_once()
        self.live.change.assert_not_called()

    def test_replaced_report_cancels_any_delayed_repair(self):
        app = self.app
        self.diagnose()
        app.busy, app.last_launch_kind = True, 'quality'
        app.repair_diagnostics()
        _, callback, *args = app.root.after.call_args.args
        app.busy, app.diagnostic_report = False, None
        callback(*args)
        self.assertIsNone(app._waiting_repair)
        self.ask.assert_not_called()
        self.live.change.assert_not_called()

    def test_live_repair_and_same_scope_comparison(self):
        self.diagnose()
        self.app.repair_diagnostics()
        self.ask.assert_not_called()
        self.drain()
        self.assertEqual(self.ask.call_count, 1)
        self.assertEqual(self.ask.call_args.kwargs['default'], 'no')
        self.assertNotIn('FlClash', self.ask.call_args.args[1])
        self.live.change.assert_called_once_with(self.app.s)
        self.assertEqual(self.scan.call_count, 1)
        self.assertTrue(self.scan.call_args.kwargs['routing_only'])
        self.assertIn('5 → 6', self.app.diagnostic_report.review)
        self.assertTrue(self.app._shareable_diagnostics())
        self.api.service_probe.assert_not_called()
        self.api.delay.assert_not_called()
        self.api.set_mode.assert_not_called()
        self.write.assert_not_called()

    def test_missing_managed_domains_are_repairable_only_in_private_core(self):
        issue = d.Finding('域名', 'warning', '漏项', 'settings', 'route.incomplete')
        before = replace(report(), findings=(issue,))
        self.assertIsNone(d.diagnostic_repair_plan(before))
        self.assertEqual(d.diagnostic_repair_plan(before, independent=True).kind, 'override')
        for code in ('route.uncertain', 'route.legacy_pair', 'route.read_error', 'route.unsafe_terminal'):
            blocked = replace(before, findings=(issue, replace(issue, code=code)))
            self.assertIsNone(d.diagnostic_repair_plan(blocked, independent=True))

    def test_unowned_controller_never_falls_back_to_raw_requests(self):
        self.api.owner = None
        result = self.offline_scan(self.app.s, **self.app._diagnostic_options('routes'))
        self.assertFalse(result.evidence)
        self.assertNotIn('FlClash', result.summary())
        self.api.proxies.assert_not_called()

    def test_probe_scope_and_real_domestic_pause_survive_full_recheck(self):
        before = self.diagnose()
        self.app.show_diagnostics(replace(before, routing_only=False))
        self.app.domestic_retry_until = time.monotonic() + 90
        self.api.delay.return_value = 100
        self.api.service_probe.return_value = monitor.ServiceProbe(200, 30, {}, {})
        self.app.repair_diagnostics()
        self.drain()
        self.assertFalse(self.app.diagnostic_report.routing_only)
        self.assertGreater(self.scan.call_args.kwargs['domestic_retry_after'], 80)
        self.assertTrue(self.api.service_probe.called)
        self.assertFalse(any(c.args[0] == 'DIRECT' for c in self.api.delay.call_args_list))

    def test_evidence_lost_at_end_of_scan_keeps_readout_and_no_repair(self):
        self.api.rules.side_effect = [self.app.live_rules, self.app.live_rules[::-1]]
        self.app.start_diagnostics(repair_scope='routes')
        self.drain()
        current = self.app.diagnostic_report
        self.assertTrue(current.stale)
        self.assertFalse(current.evidence or current.action or self.app._shareable_diagnostics())
        self.assertTrue(any(i.code == 'route.ok' for i in current.findings))
        self.assertFalse(any(i.action or i.retry_after for i in current.findings))
        self.ask.assert_not_called()
        self.live.change.assert_not_called()

    def test_duplicate_completion_does_not_consume_next_scan_with_same_counters(self):
        app = self.app
        app.start_diagnostics(routing_only=True)
        first = app.events.get_nowait()
        app._handle_event(first)
        app.start_diagnostics(routing_only=True)
        app._handle_event(first)
        self.assertTrue(app.diagnostic_busy)
        self.assertIsNone(app.diagnostic_report)
        self.drain()
        self.assertTrue(app._shareable_diagnostics())

    def test_minimax_persists_after_verified_apply_without_second_write(self):
        self.diagnose('minimax')
        app = self.app
        app.repair_diagnostics()
        app._handle_event(app.events.get_nowait())
        self.live.change.assert_called_once()
        self.assertFalse(app._shareable_diagnostics())
        self.write.assert_not_called()
        self.assertNotIn(monitor.MINIMAX_API, app.s.domestic_domains)
        self.drain()
        self.assertIn(monitor.MINIMAX_API, app.s.domestic_domains)
        self.assertEqual(app.s.domestic_probe_domains, ('minimax.chat',))
        self.assertEqual(app.s.applied_domestic_domains, app.s.domestic_domains)
        self.assertEqual(self.write.call_count, 1)
        self.assertFalse(self.write.call_args.args[1].secret)
        self.assertIn('直连规则复查', app.diagnostic_report.review)
        self.assertIn('明确直连', app.diagnostic_report.review)
        self.assertEqual(self.live.change.call_count, 1)

    def test_mode_only_uses_owned_api_and_rechecks(self):
        self.diagnose('rule_mode')
        self.api.set_mode.side_effect = lambda mode: self.app.runtime.update(mode=mode)
        self.app.repair_diagnostics()
        self.drain()
        self.api.set_mode.assert_called_once_with('rule')
        self.live.change.assert_not_called()
        self.assertIn('全局代理 → 规则分流', self.app.diagnostic_report.review)

    def test_cancel_preserves_report(self):
        original = self.diagnose()
        self.ask.return_value = False
        self.app.repair_diagnostics()
        self.drain()
        self.assertIs(self.app.diagnostic_report, original)
        self.live.change.assert_not_called()
        self.scan.assert_not_called()

    def test_drift_before_or_during_confirmation_aborts(self):
        self.diagnose()
        self.app.live_rules.reverse()
        self.app.repair_diagnostics()
        self.drain()
        self.ask.assert_not_called()
        self.assertFalse(self.app._shareable_diagnostics())
        self.app.live_rules.reverse()
        self.diagnose()
        self.ask.side_effect = lambda *a, **kw: self.app.live_rules.reverse() or True
        self.app.repair_diagnostics()
        self.drain()
        self.ask.assert_called_once()
        self.live.change.assert_not_called()
        self.scan.assert_not_called()
        self.write.assert_not_called()

    def test_unknown_owner_and_unsaved_inventory_never_write(self):
        self.diagnose()
        self.app.inventory.dirty = True
        self.app.repair_diagnostics()
        self.drain()
        self.app.inventory.dirty = False
        self.core.owned.return_value = None
        self.app.repair_diagnostics()
        self.drain()
        self.ask.assert_not_called()
        self.live.change.assert_not_called()

    def test_failed_apply_does_not_persist_or_echo_error(self):
        self.diagnose('minimax')
        self.live.change.side_effect = Problem(self.app.s.secret)
        self.app.repair_diagnostics()
        self.drain()
        self.write.assert_not_called()
        self.scan.assert_not_called()
        self.assertNotIn(self.app.s.secret, self.app.display.call_args.args[0])
        self.assertFalse(self.app._shareable_diagnostics())

    def test_provider_refresh_failure_runs_live_rules_rollback_before_completion(self):
        self.diagnose('minimax')
        live = self.live
        live.root = self.core.root = Path('unused')
        self.core.expected, self.core.listeners = ('old',), []
        live.core, live.raw = self.core, self.api
        live.make_rules = Mock(return_value=(('new',), []))
        live.verify = Mock()
        live.file = Mock(return_value='unused')
        live.refresh = Mock(side_effect=[Problem('failed'), None])
        live.change.side_effect = lambda candidate: LiveRules.change(live, candidate)
        with patch('standalone.live.app_rules.load_registry'), patch('standalone.live.atomic') as write:
            self.app.repair_diagnostics()
            self.drain()
        self.assertEqual(len(write.call_args_list), 2)
        self.assertIn(monitor.MINIMAX_API.encode(), write.call_args_list[0].args[1])
        self.assertEqual(write.call_args.args[1], encoded(self.app.s, 'domestic'))
        self.assertEqual(self.core.expected, ('old',))
        self.assertFalse(live.failed)
        self.assertEqual(live.verify.call_count, 2)
        self.write.assert_not_called()

    def test_storage_failure_does_not_claim_success_or_repeat_write(self):
        self.diagnose('minimax')
        self.write.side_effect = PermissionError
        self.app.repair_diagnostics()
        self.drain()
        self.live.change.assert_called_once()
        self.scan.assert_not_called()
        self.assertIn('未能保存', self.app.display.call_args.args[0])
        self.assertNotIn(monitor.MINIMAX_API, self.app.s.domestic_domains)

    def test_unchanged_rules_do_not_offer_repeated_repair(self):
        self.diagnose()
        self.live.change.side_effect = None
        self.app.repair_diagnostics()
        self.drain()
        current = self.app.diagnostic_report
        self.assertIn('仍有项目', current.review)
        self.assertIsNone(d.diagnostic_repair_plan(current))
        self.app.repair_diagnostics()
        self.live.change.assert_called_once()

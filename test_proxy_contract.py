"""Windows unit tests. No Tk window, process, registry or proxy I/O."""
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import app_routes_ui
import flclash_setup
import main
import system_proxy as sp
import traffic_watch
from app_rules import AppRuleError
from standalone import desktop
from standalone.backend import Backend
from standalone.engine import Core


class ProxyContract(unittest.TestCase):
    def setUp(self):
        self.b = b = Backend.__new__(Backend)
        b.lease = Mock()
        b._lease_tag = None
        b.root = b.engine_root = Path('fixture')
        b.core = c = Core.__new__(Core)
        c.child = NS(pid=42, poll=Mock(return_value=None))
        c.control, c.port = 9090, 7890
        c.settings = NS(api='http://127.0.0.1:9090', secret='fixture')
        c.live = NS(root=b.engine_root, failed=False)
        c.api = NS(owner=c)
        table = patch('standalone.engine._loopback_owners', return_value={9090: 42, 7890: 42})
        self.owners = table.start()
        self.addCleanup(table.stop)

    def test_editor_and_sampler_use_verified_core(self):
        b = self.b
        before = app_routes_ui.Controller, traffic_watch.Controller
        def check(*, factory, event_name):
            factory(Mock())
            for get in (app_routes_ui.Controller, traffic_watch.Controller):
                s = b.core.settings
                self.assertIs(get(s), b.core.api)
                with self.assertRaises(AppRuleError):
                    get(NS(api=s.api, secret='stale'))
                with patch.object(b.core, 'owned', return_value=False):
                    with self.assertRaises(AppRuleError):
                        get(s)
        with patch.object(desktop, 'Backend', return_value=b), patch.object(b, 'disconnect'), \
                patch.object(desktop, 'Desktop'), patch.object(main, 'run_single', check), \
                patch.object(main, 'CONFIG'), patch.object(main, 'CONFIG_DIR'), \
                patch.object(flclash_setup, 'local_backend', None):
            desktop.run(Path('fixture'))
        self.assertEqual(before, (app_routes_ui.Controller, traffic_watch.Controller))

    def test_post_acquire_uncertainty_releases_only_our_tag(self):
        b = self.b
        b.guard = False
        b.lease.acquire.side_effect = lambda port, prepare: prepare('A')
        b.lease.release.return_value = ''
        b.lease.path.exists.return_value = False
        with patch.object(b.core, 'owned', side_effect=[True, True, False]):
            with self.assertRaises(sp.Problem):
                b.take_proxy()
        b.lease.release.assert_called_once_with('A')
        self.assertIsNone(b._lease_tag)

    def test_inconclusive_is_never_permission(self):
        for table in (None, {9090: 42, 7890: None}):
            self.owners.return_value = table
            self.assertIsNone(self.b.core.owned(distinguish_failure=True))
            with self.assertRaises(sp.Problem):
                self.b.take_proxy()
        self.b.lease.acquire.assert_not_called()
        self.owners.return_value = {9090: None, 7890: 7}
        self.assertIs(self.b.core.owned(distinguish_failure=True), False)

    def test_bounded_retry_and_manual_recheck(self):
        a = desktop.Desktop.__new__(desktop.Desktop)
        a.backend, a.local_task, a.connection_loss = self.b, '', ''
        a.next_check = a._port_misses = 0
        a.active_page, a.data = 5, None
        a.display, a.invalidate, a.app_routes, a._work = Mock(), Mock(), Mock(), Mock()
        a.rail_state_var = Mock()
        a.s = self.b.core.settings
        self.owners.side_effect = OSError()
        with patch('standalone.desktop.time.monotonic', return_value=0) as now, \
                patch.object(main.App, '_schedule_background'):
            for at, due in ((0, 3), (3, 9), (9, 24), (24, float('inf')), (90, float('inf'))):
                now.return_value = at
                a._schedule_background()
                self.assertEqual(a.next_check, due)
                self.assertFalse(a._live())
            self.assertEqual(self.owners.call_count, 4)
            self.assertEqual(a.rail_tone, 'warn')
            self.owners.side_effect = None
            a.refresh_runtime(manual=True)
            a._schedule_background()
            self.assertTrue(a._live())
            self.assertEqual(a.rail_tone, 'success')
        a._work.assert_not_called()
        self.b.lease.release.assert_not_called()

    def test_classic_generation(self):
        bar = sp.ProxyBar.__new__(sp.ProxyBar)
        bar.app, bar.lease = NS(independent=False), self.b.lease
        bar.busy, bar.guard, bar.lease_tag = False, None, None
        self.assertTrue(bar.close())
        bar.lease.release.assert_not_called()
        bar.lease_tag = 'A'
        bar.lease.path.exists.return_value = True
        bar.lease.release.return_value = ''
        self.assertTrue(bar.close())
        bar.lease.release.assert_called_once_with('A')
        with self.assertRaises(sp.LeaseChanged):
            sp.change(None, bar.lease, 'release', 0, {}, None, tag='A')

    def test_enable_rollback_uses_new_tag(self):
        lease = self.b.lease
        lease.acquire.side_effect = lambda port, launch: launch('new')
        lease.path.exists.side_effect = [True, False]
        lease.release.return_value = ''
        state = {'enabled': False}
        with patch.object(sp, 'verified_owner', side_effect=[42, OSError()]), \
                patch.object(sp, 'read_windows_proxy_state', return_value=state), \
                self.assertRaises(sp.Problem):
            sp.change(None, lease, 'enable', 7890, state, Mock(), tag='old')
        lease.release.assert_called_once_with('new')

    def test_owned_port_survives_replaced_lease(self):
        b = self.b
        b._lease_tag = 'old'
        b.lease.path.exists.return_value = True
        b.lease.release.return_value = ''
        b.lease.registry.read.return_value = {'ProxyServer':['127.0.0.1:7890',1], 'ProxyEnable':[1,4]}
        bar = sp.ProxyBar.__new__(sp.ProxyBar)
        bar.app = NS(independent=True, local_task='', app_routes=NS(writing=False), backend=b)
        bar.busy = False
        self.assertFalse(bar.close())
        with self.assertRaises(sp.Problem):
            b._disconnect()
        self.assertIsNotNone(b.core)
        b.lease.registry.read.return_value = {'ProxyServer':['127.0.0.1:8890',1], 'ProxyEnable':[1,4]}
        self.assertTrue(bar.close())
        b.lease.release.assert_called_once_with('old')

    def test_timeout_preserves_process_and_runtime_for_retry(self):
        from subprocess import TimeoutExpired
        core = self.b.core
        core.job = Mock()
        core.clear_runtime = Mock()
        core.child.terminate, core.child.kill = Mock(), Mock()
        core.child.wait = Mock(side_effect=TimeoutExpired('core',4))
        with self.assertRaises(sp.Problem):
            core.close()
        self.assertTrue(core.alive())
        core.job.assert_not_called()
        core.clear_runtime.assert_not_called()
        core.child.poll.return_value = 0
        core.close()
        core.clear_runtime.assert_called_once()
        self.assertIsNone(core.child)

    def test_exit_keeps_window_until_restored(self):
        a = desktop.Desktop.__new__(desktop.Desktop)
        a.backend, a.local_task = self.b, ''
        a.root, a.tray, a.display = Mock(), Mock(), Mock()
        a.app_routes = NS(writing=False, watch=Mock())
        a.override_cancel = a.quality_save_job = None
        a.config_read_failed = a.closing = False
        a._has_inventory_draft = a._has_domain_draft = Mock(return_value=False)
        a._commit_before_leaving = Mock(return_value=True)
        a.invalidate, a.save_quality_history, a._release_variable_traces = Mock(), Mock(), Mock()
        a.proxy_bar = sp.ProxyBar.__new__(sp.ProxyBar)
        a.proxy_bar.busy, a.proxy_bar.app = False, a
        self.b._lease_tag = 'A'
        self.b.lease.release.side_effect = [PermissionError(), '']
        self.b.lease.path.exists.return_value = False
        self.assertFalse(a.exit_app())
        self.assertEqual(self.b._lease_tag, 'A')
        a.root.destroy.assert_not_called()
        a.tray.stop.assert_not_called()
        a.exit_app()
        a.root.destroy.assert_called_once_with()
        self.assertIsNone(self.b._lease_tag)
        self.b.release_proxy()
        self.assertEqual(self.b.lease.release.call_count, 2)

"""TUN startup must not silently abandon or reacquire a previous system proxy."""
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from standalone.desktop import Desktop


class Resume(TestCase):
    def setUp(self):
        app = self.app = Desktop.__new__(Desktop)
        app.backend = SimpleNamespace(core=None, sources=SimpleNamespace(active=True), lease=Mock())
        app._resume_proxy = app._resume_tun = app.advanced_capture = False
        app._home_failed_runtime = app.config_read_failed = app.connection_stale = False
        app.runtime_busy = app.closing = False
        app.local_task = app.local_kind = ''
        app.root = Mock()
        app.select_page = app.display = Mock()
        app._local_view = Mock()
        app._capture_blocked = Mock(return_value=False)
        app._live = Mock(return_value=True)
        app._request_runtime_change = Mock()
        app._toggle = Mock(side_effect=self.connect)
        self.enterContext(patch('standalone.windows_tun.elevated', return_value=True))

    def connect(self, system):
        self.app.local_kind = 'start'
        self.app.local_task = 'start'

    def test_lost_owner_rejects_tun_without_any_patch(self):
        import monitor
        from standalone.engine import LocalController,Controller
        api=LocalController(monitor.Settings(api='http://127.0.0.1:1'))
        with patch.object(Controller,'patch_configs') as write:
            for value in (True,False):
                with self.assertRaisesRegex(ValueError, '归属'):
                    api.set_tun(value)
            write.assert_not_called()

    def test_exit_confirmation_only_commits_for_actual_closing(self):
        for closing in (False,True):
            app=self.app
            app.closing=False
            app.backend.core=core=object()
            app._restore_blocked=Mock(return_value=False)
            app.exit_app=Mock(side_effect=lambda: setattr(app,'closing',closing))
            ticket=Mock()
            app._elevation_ready((core,ticket),'')
            ticket.finish.assert_called_once_with(closing)
            if not closing:
                self.assertIn('已取消权限交接',app.display.call_args.args[0])

    def test_restart_decision_is_single_use_with_actual_windows_events(self):
        from standalone.windows_tun import RestartDecision
        from standalone.backend import _kernel
        from uuid import uuid4
        kernel=_kernel()
        for accepted in (False,True):
            name='Local\\RouteWatchLab.'+uuid4().hex
            handle=kernel.CreateEventW(None,True,False,name)
            self.assertTrue(handle)
            observer=kernel.OpenEventW(0x00100000,False,name)
            self.assertTrue(observer)
            self.addCleanup(kernel.CloseHandle,observer)
            decision=RestartDecision(kernel,handle)
            decision.finish(accepted)
            decision.finish(not accepted)
            self.assertEqual(kernel.WaitForSingleObject(observer,0),0 if accepted else 258)

    def test_restore_confirmed_proxy_first_in_both_modes(self):
        app = self.app
        for advanced in (True,False):
            for system in (True,False):
                app.advanced_capture = advanced
                app.resume_tun(system)
                app._toggle.assert_called_once_with(system=system)
                self.assertEqual((app._resume_tun,app._resume_proxy),(True,system))
                app._toggle.reset_mock()
                app.local_task = app.local_kind = ''

    def test_late_callback_must_not_disconnect_or_inherit_another_start(self):
        app = self.app
        app.local_kind = 'start'
        app.local_task = 'connecting'
        app.resume_tun(True)
        app._tun_button()
        app.local_task = ''
        app.backend.core = object()
        app.resume_tun(True)
        app._toggle.assert_not_called()
        self.assertFalse(app._resume_tun)

    def test_declined_start_discards_both_intents(self):
        app = self.app
        app._toggle.side_effect = None
        app.resume_tun(True)
        self.assertFalse(app._resume_tun or app._resume_proxy)

    def test_owner_must_still_match_after_late_read(self):
        app = self.app
        app.backend.core = core = SimpleNamespace(port=17899)
        app.runtime = {}
        owns = app.backend.lease.owns
        owns.return_value = True
        app._offer_tun(core, require_proxy=True)
        resume = app.root.after.call_args.args[1]
        app.runtime = {'tun':{'enable':False}}
        owns.return_value = False
        resume()
        app._request_runtime_change.assert_not_called()
        owns.side_effect = OSError('registry read denied')
        resume()
        app._request_runtime_change.assert_not_called()
        app.backend.lease.acquire.assert_not_called()

    def test_read_timeout_does_not_drop_or_reclaim_previous_lease(self):
        app = self.app
        app.backend.core = core = SimpleNamespace(port=17899)
        app.runtime = {}
        app.backend.lease.owns.return_value = True
        app._offer_tun(core, 35, require_proxy=True)
        app._request_runtime_change.assert_not_called()
        app.backend.lease.release.assert_not_called()
        app.backend.lease.acquire.assert_not_called()
        app.root.after.assert_not_called()

    def test_verified_connection_only_offers_tun(self):
        app = self.app
        app.backend.core = core = SimpleNamespace(port=17899)
        app.runtime = {'tun':{'enable':False}}
        app.backend.lease.owns.return_value = True
        app._offer_tun(core, require_proxy=True)
        app._request_runtime_change.assert_called_once_with('tun',True)
        app.backend.lease.release.assert_not_called()

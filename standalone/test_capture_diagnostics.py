"""Capture journal regressions without a window, OS proxy, controller or subprocess."""
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from quality_feedback import History
from standalone import desktop, windows_tun
from standalone.capture_errors import CaptureProblem
from standalone.engine import TunReadbackError
from standalone.sources import Problem
from standalone.startup_review import NoConnection
from standalone.takeover import Capture


class CaptureDiagnostics(TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(TemporaryDirectory()))
        self.api = Mock()
        self.api.configs.return_value = {'tun':{'enable':False}}
        self.core = SimpleNamespace(api=self.api, owned=Mock(return_value=True), port=18001)
        self.registry = Mock()
        self.registry.read.return_value = {}
        self.backend = SimpleNamespace(root=root, core=self.core, take_proxy=Mock(),
            lease=SimpleNamespace(path=root/'unused.bin', registry=self.registry),
            sources=SimpleNamespace(recovery_required=False, backup_warning=''))
        self.capture = self.core.capture = Capture(self.backend, self.core)
        self.external = self.enterContext(patch.object(windows_tun, 'other_tun', return_value=False))
        self.app = app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.switch_lock, app.events = self.backend, Lock(), Queue()
        app.active_page, app.runtime_revision, app.local_task = 6, 0, ''
        app._port_misses = 0
        app.config_read_failed = app.downloading_update = app.diagnostic_waiting = False
        app.runtime_busy = app.changing_live = app.closing = False
        app.app_routes = SimpleNamespace(writing=False)
        app._restore_blocked = Mock(return_value=False)
        app.import_job = app.cancel = None
        app._health_history, app.logs = History(root), []
        for name in ('display','_local_view','invalidate','refresh_runtime','proxy_bar','status','exit_app'):
            setattr(app, name, Mock())
        def run_inline(run, **kwargs):
            run()
            return True
        self.enterContext(patch.object(desktop.main, 'start_worker', run_inline))

    def work(self, kind, action):
        self.app._work(kind, '核对', action)
        event = self.app.events.get_nowait()
        self.app._handle_event(event)
        return event

    def events(self):
        return [(row[1],row[2]) for row in History(self.root).records]

    def test_take_reasons_pass_through_worker_and_allow_fresh_retry(self):
        for value in (True, None):
            self.external.return_value = value
            self.work('take',self.capture.proxy)
        self.external.return_value = False
        for raw in ({'AutoConfigURL':['private.invalid',1]}, {'ProxyEnable':[1,4]}):
            self.registry.read.return_value = raw
            self.work('take',self.capture.proxy)
        self.registry.read.return_value = {}
        self.api.configs.return_value = {'tun':{'enable':1}}
        self.work('take',self.capture.proxy)
        self.api.configs.return_value = {'tun':{'enable':False}}
        self.core.owned.return_value = False
        self.work('take',self.capture.proxy)
        self.core.owned.return_value = True
        (self.root/'capture-handoff.bin').write_bytes(b'pending')
        self.work('take',self.capture.proxy)
        self.backend.take_proxy.assert_not_called()
        self.api.set_tun.assert_not_called()
        self.registry.write.assert_not_called()
        self.assertEqual(self.events(), [('take',state) for state in (
            'external_tun','external_unknown','pac_active','external_proxy','tun_unknown',
            'local_owner','handoff_pending')])
        self.assertNotIn('private.invalid',repr(self.app.logs))
        self.assertIn('还给 FlClash',self.app._local_view.call_args.args[0])

    def test_unknown_error_and_permission_do_not_persist_any_private_detail(self):
        for exc, expected in ((PermissionError('private.invalid'), 'capture_denied'),
                              (TimeoutError('private.invalid'), 'capture_timeout'),
                              (Problem('private.invalid'), 'proxy_unknown')):
            exc.health_state = 'https://private.invalid'
            event = self.work('take', Mock(side_effect=exc))
            self.assertNotIn('private.invalid',repr(event))
            self.assertNotIn('private.invalid',repr(self.app.logs))
            self.assertEqual(self.events()[-1], ('take',expected))
            self.assertIn('重新核对',event[-1])
        self.assertNotIn('private.invalid',self.app._health_history.path.read_text())

    def test_return_warning_is_not_logged_or_displayed_as_success(self):
        self.work('release', lambda: '已保留外部修改。')
        self.assertEqual(self.events(), [('release','lease_changed')])
        self.assertEqual(self.app.display.call_args.args[1], '#deab22')
        self.work('release', lambda: '')
        self.assertEqual(self.events()[-1], ('release','ok'))

    def test_failed_authorization_does_not_trigger_exit_or_another_request(self):
        self.work('elevate', Mock(side_effect=CaptureProblem('uac_declined','未获得授权。')))
        self.assertEqual(self.events(),[('elevate','uac_declined')])
        self.app.exit_app.assert_not_called()
        self.assertIn('再点',self.app._local_view.call_args.args[0])

    def test_tun_transport_error_is_safe_and_not_repeated(self):
        from unittest.mock import PropertyMock
        from monitor import Controller, Settings
        from standalone.engine import LocalController
        api = LocalController(Settings())
        with patch.object(LocalController, 'owner', new_callable=PropertyMock, return_value=self.core), \
                patch.object(Controller,'patch_configs',side_effect=TimeoutError('private-url')) as write:
            with self.assertRaises(ValueError) as caught:
                api.set_tun(False)
            self.assertEqual(caught.exception.health_state, 'capture_timeout')
            self.assertNotIn('private-url', str(caught.exception))
            write.assert_called_once()

    def test_denied_tun_enable_does_not_retry_or_expose_response(self):
        from unittest.mock import PropertyMock
        from monitor import Controller, ControllerHTTPError, Settings
        from standalone.engine import LocalController
        api = LocalController(Settings())
        with (patch.object(LocalController,'owner',new_callable=PropertyMock,return_value=self.core),
              patch.object(windows_tun,'elevated',return_value=True),
              patch.object(Controller,'patch_configs',side_effect=ControllerHTTPError(403)) as write):
            with self.assertRaises(ValueError) as caught:
                api.set_tun(True)
            self.assertEqual(caught.exception.health_state, 'denied')
            write.assert_called_once()
            self.backend.take_proxy.assert_not_called()

    def test_failed_tun_switch_retains_recovery_state_for_runtime_event(self):
        with patch.object(self.capture,'_lease',side_effect=[True,False]), \
                patch.object(self.capture,'_release'), patch.object(self.capture,'_recover_proxy',return_value=True):
            with self.assertRaises(CaptureProblem) as caught:
                with self.capture.enabling_tun():
                    raise TunReadbackError('切换结果未知。', unknown=True)
        self.assertEqual(caught.exception.health_state,'tun_unknown')
        self.assertEqual(caught.exception.recovery,'restored')
        self.assertIn('已恢复原系统代理',str(caught.exception))

    def test_tun_readback_code_survives_reversible_transition(self):
        self.api.configs.return_value = {'tun':{'enable':True}}
        self.api.set_tun.side_effect = TunReadbackError('未确认关闭。')
        self.work('take', self.capture.proxy)
        self.assertEqual(self.events(), [('take','tun_mismatch'),('rollback','restored')])
        self.api.set_tun.assert_called_once_with(False)
        self.backend.take_proxy.assert_not_called()

    def test_explicit_recheck_logs_only_failure_and_can_refresh_to_verified(self):
        from standalone.capture_center import CaptureState
        from dataclasses import replace
        peer = windows_tun.FlClash(tun=None,check_state='denied')
        snapshot = CaptureState(peer, self.core.port, True, False, 'off', 0, False, False, True,
                                id(self.core), 'fixture', '', '')
        self.work('capture_check',lambda:snapshot)
        self.assertEqual(self.events(), [('capture_check','denied')])
        verified = replace(snapshot,external=windows_tun.FlClash(
            32, 9090, True, (7890,), (7890,), 'private-id', born=1, service_owned=True))
        self.work('capture_check',lambda:verified)
        self.assertTrue(self.app.capture_status()['can_handoff'])
        self.assertEqual(self.events(), [('capture_check','denied')])
        self.assertNotIn('private-id',self.app._health_history.path.read_text())

    def test_handoff_failure_keeps_fresh_snapshot_and_return_action(self):
        snapshot = SimpleNamespace(session=id(self.core),record='pending',external=SimpleNamespace(tun=None))
        failure = desktop._capture_failure('handoff', CaptureProblem(
            'external_write','未确认暂停。请到接管中心核对。',recovery='handoff_pending'))
        self.work('handoff', lambda:(snapshot,failure))
        self.assertIs(self.app._capture_state,snapshot)
        self.assertTrue(self.app._handoff_pending)
        self.assertEqual(self.events(), [('handoff','external_write'),('rollback','handoff_pending')])
        snapshot.record = ''
        self.work('keep', lambda:(snapshot,'已还原。'))
        self.assertFalse(self.app._handoff_pending)
        self.assertEqual(self.events()[-1], ('keep','ok'))

    def test_start_distinguishes_live_port_from_failed_optional_proxy(self):
        for external, result in ((False,'ok'),(True,'started_external'),(None,'started_unverified')):
            self.core.external_tun = external
            self.core.proxy_requested = False
            self.assertEqual(list(desktop._start_events(self.core)), [('start',result)])
            self.core.proxy_requested = True
            self.core.proxy_failure = desktop._capture_failure('take', CaptureProblem('pac_active','已有 PAC。'))
            self.assertEqual(list(desktop._start_events(self.core)), [('start',result),('take','pac_active')])
        self.core.proxy_failure = None
        self.assertEqual(list(desktop._start_events(self.core))[-1], ('take','ok'))

    def test_no_connection_preserves_rescue_contract_and_external_tristate(self):
        from standalone.test_independent import ColdStartHealth
        fixture = ColdStartHealth()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with patch('standalone.backend.startup_delays',return_value=({},'')):
            for external,state in ((True,'offline_external'),(None,'offline_unverified')):
                with patch.object(windows_tun,'other_tun',return_value=external), self.assertRaises(NoConnection) as failure:
                    fixture.backend.connect(fixture.settings)
                self.assertEqual(failure.exception.code, 'no_connection')
                self.assertTrue(failure.exception.conflict)
                self.assertEqual(failure.exception.health_state, state)
        self.assertEqual(NoConnection('核对').health_state,'offline')

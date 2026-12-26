"""Independent runtime readback, permission and mixed-provider regressions."""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock,patch,PropertyMock

import diagnostics
import flclash_setup
import main
import monitor
import catalog_probe
from leakguard import fingerprint_config
from standalone import windows_tun, test_live
from standalone.engine import GROUPS, LocalController, Controller as ClassicController
from standalone.desktop import Desktop
from standalone.sources import Problem
from quality import ProbeResult, subscription_signature


class Runtime(unittest.TestCase):
    def test_actual_mixed_core_and_desktop_have_same_diagnostic_evidence(self):
        live=test_live.Switching('test_change_and_reconnect')
        self.addCleanup(live.doCleanups)
        live.setUp()
        ids=[i['id'] for i in live.b.sources.items]
        live.b.mix_sources(ids,{},live.s)
        api=live.core.api
        app=Desktop.__new__(Desktop)
        settings=live.s
        with patch.object(windows_tun,'other_tun',return_value=True), \
             patch.object(windows_tun,'elevated',return_value=False):
            opts=app._diagnostic_options('routes')
            self.assertTrue(opts['routing_only'])
            report=diagnostics.run_diagnostics(settings,**opts)
            self.assertIn('independent.tun_conflict',[v.code for v in report.findings])
            self.assertIn('independent.tun_permission',[v.code for v in report.findings])
            for _ in range(2):
                expected=fingerprint_config(api.configs(),api.rules(),settings.route_bindings,api.proxies())
                self.assertEqual(report.evidence,expected)
            self.assertGreater(api.delay('US-test 〔2〕',url=settings.url),0)
            self.assertEqual(app._diagnostic_options()['controller'],LocalController)
            self.assertTrue(monitor.read_strict_route(api,api.configs()).can_prepare)
            with self.assertRaisesRegex(ValueError,'管理员'):
                api.set_tun(True)
        self.assertFalse(api.configs()['tun']['enable'])

    def test_tun_confirmation_and_late_read_use_one_write(self):
        core=Mock()
        api=LocalController(monitor.Settings())
        self.enterContext(patch.object(LocalController,'owner',new_callable=PropertyMock,return_value=core))
        self.enterContext(patch.object(windows_tun,'elevated',return_value=True))
        conflict=self.enterContext(patch.object(windows_tun,'other_tun',return_value=True))
        write=self.enterContext(patch.object(ClassicController,'patch_configs',return_value={'tun':{'enable':False}}))
        with self.assertRaisesRegex(ValueError,'FlClash'):
            api.set_tun(True)
        write.assert_not_called()
        # An existing connection can always turn TUN off.
        self.assertFalse(api.set_tun(False)['tun']['enable'])
        write.reset_mock()
        conflict.return_value=False
        with patch.object(api,'configs',side_effect=[{'tun':{'enable':False}},{'tun':{'enable':True}}]):
            self.assertTrue(api.set_tun(True)['tun']['enable'])
        write.assert_called_once_with({'tun':{'enable':True}})

    def test_changed_owner_invalidates_even_a_positive_late_read(self):
        core = Mock()
        api = LocalController(monitor.Settings())
        owner = self.enterContext(patch.object(LocalController, 'owner', new_callable=PropertyMock,
                                               return_value=core))
        def read():
            owner.return_value = Mock()
            return {'tun': {'enable': False}}
        with patch.object(ClassicController, 'patch_configs', return_value={}) as write, \
                patch.object(api, 'configs', side_effect=read) as reread, patch('standalone.engine.time.sleep'):
            with self.assertRaisesRegex(ValueError, '连接已变化'):
                api.set_tun(False)
            write.assert_called_once()
            reread.assert_called_once()

    def test_readback_distinguishes_malformed_and_opposite_without_second_write(self):
        from standalone.engine import TunReadbackError
        api = LocalController(monitor.Settings())
        self.enterContext(patch.object(LocalController, 'owner', new_callable=PropertyMock, return_value=Mock()))
        self.enterContext(patch('standalone.engine.time.sleep'))
        for value, expected in (({}, 'tun_unknown'), ({'tun': 'x'}, 'tun_unknown'),
                                ({'tun': {'enable': 0}}, 'tun_unknown'),
                                ({'tun': {'enable': True}}, 'tun_mismatch')):
            with patch.object(ClassicController, 'patch_configs', return_value=value) as write, \
                    patch.object(api, 'configs', return_value=value) as read:
                with self.assertRaises(TunReadbackError) as caught:
                    api.set_tun(False)
                self.assertEqual(caught.exception.health_state, expected)
                self.assertIn('接管中心', str(caught.exception))
                write.assert_called_once()
                self.assertEqual(read.call_count, 3)

    def test_tun_message_is_not_a_raw_log(self):
        with tempfile.TemporaryDirectory() as path:
            root=Path(path)
            (root/'mihomo.log').write_bytes(b'Start TUN listening error: Access is denied. example-secret')
            message=windows_tun.failure_message(root)
            self.assertIn('Windows',message)
            self.assertNotIn('example-secret',message)

    def test_uac_decline_preserves_connection(self):
        app=Mock()
        app._live.return_value=True
        for field in ('_restore_blocked','_has_inventory_draft','_has_domain_draft'):
            getattr(app,field).return_value=False
        app.override_cancel=None
        app.file_source.busy=app.proxy_bar.busy=False
        app.inventory.geo.stop=None
        app.app_routes.writing=False
        app._external_tun=app.closing=app.updating=app.downloading_update=False
        app.diagnostic_waiting=app.config_read_failed=False
        app.local_task=''
        app.backend.core.capture.before_elevation.return_value=True
        def complete(kind, title, action):
            self.assertEqual(kind, 'elevate')
            try:
                core, error = action(), ''
            except Problem as exc:
                core, error = None, str(exc)
            Desktop._elevation_ready(app,core,error)
        app._work.side_effect = complete
        with patch.object(windows_tun,'elevated',return_value=False), \
             patch('tkinter.messagebox.askyesno',side_effect=[False,True,True]), \
             patch.object(windows_tun,'request_restart',side_effect=[Problem('cancelled'),None]) as restart:
            Desktop._request_runtime_change(app,'tun',True)
            restart.assert_not_called()
            Desktop._request_runtime_change(app,'tun',True)
            app.exit_app.assert_not_called()
            app.backend.disconnect.assert_not_called()
            Desktop._request_runtime_change(app,'tun',True)
            app.exit_app.assert_called_once_with()
            self.assertEqual(restart.call_args.args,(True,))

    def test_probe_timeout_does_not_raise_switch_threshold_or_override_explicit_budget(self):
        api=LocalController(monitor.Settings(threshold=1500))
        with patch.object(LocalController,'owner',new_callable=PropertyMock,return_value=Mock()), \
             patch.object(ClassicController,'delay_result') as call:
            api.delay_result('A')
            self.assertEqual(call.call_args.kwargs['timeout_ms'],6500)
            self.assertEqual(api.s.threshold,1500)
            api.delay_result('A',timeout_ms=8100)
            self.assertEqual(call.call_args.kwargs['timeout_ms'],8100)

    def test_retry_is_scoped_to_same_visible_members_and_url(self):
        s=monitor.Settings(group=GROUPS[0])
        data={n:{'type':'Http'} for n in 'abcdef'}
        data[s.group]={'type':'Selector','all':list(data),'now':'c'}
        job=catalog_probe.Job(1,subscription_signature(data,s.route_bindings),s.group,'google',
                              frozenset('bcde'),threading.Event(),source=Mock())
        result=Mock()
        bad=ProbeResult('timeout',None,'node',s.url)
        good=replace(bad,status='success',delay=5)
        with patch.object(windows_tun,'other_tun',return_value=False),patch('catalog_probe.probe_shard',
                side_effect=[{('google',n):bad for n in job.names},{('google','c'):good}]) as probes:
            catalog_probe.worker(result,job,s,data,threading.Event())
        self.assertEqual(probes.call_count,2)
        calls=probes.call_args_list
        self.assertEqual(calls[0].args[0],calls[1].args[0])
        self.assertEqual(calls[1].kwargs['only_nodes'],['c','b','d'])
        value=result.put.call_args_list[-2].args[0]
        self.assertEqual(value[2],'finished')
        self.assertEqual(value[3]['c'],good)
        self.assertEqual(value[3]['b'],bad)

    def test_stale_readout_keeps_no_actions(self):
        app=Desktop.__new__(Desktop)
        app.s=monitor.Settings()
        app.runtime={'mode':'rule'}
        app.live_rules=[]
        app.data={'x':{'type':'Http'}}
        app.leak_fingerprint='old'
        app.diagnostic_busy=False
        app.diagnostic_title=Mock()
        app._render_diagnostic_text=Mock()
        app.show_diagnostics=Mock()
        old=app.diagnostic_report=diagnostics.error_report('previous')
        app._observe_evidence()
        self.assertIsNone(app.diagnostic_report)
        self.assertFalse(app._shareable_diagnostics())
        app._render_diagnostic_text.assert_called_once_with(snapshot=old)

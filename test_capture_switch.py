"""Isolated transition tests. The registry here is in memory."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from standalone.backend import Backend
from standalone.proxy import Lease
from standalone.sources import Problem
from standalone.takeover import Capture, describe, prefer_advanced, set_advanced
from standalone.test_independent import Registry


class TransitionTests(TestCase):
    def setUp(self):
        b = self.backend = Backend.__new__(Backend)
        b.root = Path(self.enterContext(TemporaryDirectory()))
        b.lease = Lease(b.root, Registry())
        b.guard = False
        b._lease_tag = None
        self.tun = False
        self.exclusive = []
        self.external = self.enterContext(patch('standalone.windows_tun.other_tun', return_value=False))
        self.core = b.core = SimpleNamespace(port=17001, owned=lambda: True,
            api=SimpleNamespace(configs=self.configs,set_tun=self.write))
        self.capture = self.core.capture = Capture(b, b.core)

    def configs(self):
        return {'tun': {'enable': self.tun}}

    def write(self,target):
        self.exclusive.append((target,self.backend.lease.owns(self.core.port)))
        self.tun = target
        return self.configs()

    def test_elevation_checks_the_latest_owner_and_never_releases_early(self):
        self.assertFalse(self.capture.before_elevation())
        self.capture.proxy()
        self.assertTrue(self.capture.before_elevation())
        for state in (None,True):
            self.external.return_value=state
            with self.assertRaises(Problem):
                self.capture.before_elevation()
            self.assertTrue(self.backend.lease.owns(self.core.port))
        self.external.return_value=False
        self.backend.lease.registry.values['AutoConfigURL']=['new',1]
        with self.assertRaises(Problem):
            self.capture.before_elevation()
        self.assertEqual(self.exclusive, [])

    def test_transfer_both_ways_and_release(self):
        self.capture.port_only_selected = True
        self.capture.proxy()
        self.assertFalse(self.capture.port_only_selected)
        with self.capture.enabling_tun():
            self.write(True)
        self.assertFalse(self.backend.lease.path.exists())
        self.capture.proxy(expected_tun=True)
        self.assertEqual(self.exclusive, [(True,False),(False,False)])
        self.assertTrue(self.backend.lease.owns(self.core.port))
        self.capture.port_only()
        self.assertTrue(self.capture.port_only_selected)
        self.assertFalse(self.tun)
        reg = self.backend.lease.registry
        self.assertEqual(reg.original,reg.values)

    def test_unconfirmed_tun_attempt_cannot_be_mistaken_for_a_chosen_local_port(self):
        self.capture.port_only_selected = True
        with self.assertRaises(Problem), self.capture.enabling_tun():
            raise Problem('取消本次切换')
        self.assertFalse(self.capture.port_only_selected)

    def test_advanced_explicit_and_no_automatic_change(self):
        self.capture.proxy()
        set_advanced(self.backend.root, True)
        c = Capture(self.backend,self.core)
        self.assertTrue(c.advanced)
        with c.enabling_tun():
            self.write(True)
        self.assertTrue(self.backend.lease.owns(self.core.port))
        self.assertIn('同时',describe(True,True))
        self.backend.release_proxy()
        c.proxy()
        self.assertTrue(self.tun)
        c.port_only()
        self.assertFalse(self.tun)
        set_advanced(self.backend.root,False)
        self.assertFalse(prefer_advanced(self.backend.root))

    def test_tun_failure_with_known_off_rolls_back(self):
        self.capture.proxy()
        with self.assertRaisesRegex(Problem,'已恢复原系统代理'):
            with self.capture.enabling_tun():
                raise ValueError('拒绝')
        self.assertTrue(self.backend.lease.owns(self.core.port))

    def test_lost_response_does_not_double_capture(self):
        self.capture.proxy()
        with self.assertRaisesRegex(Problem,'待核对'):
            with self.capture.enabling_tun():
                self.write(True)
                raise OSError('lost')
        self.assertFalse(self.backend.lease.path.exists())
        self.assertTrue(self.tun)

    def test_rollback_system_failure_and_do_not_overwrite_pac(self):
        self.tun=True
        self.backend.lease.registry.fail='ProxyEnable'
        with self.assertRaisesRegex(Problem,'已恢复原 TUN'):
            self.capture.proxy()
        self.assertTrue(self.tun)
        self.backend.lease.registry.values['AutoConfigURL']=['pac',1]
        with self.assertRaisesRegex(Problem,'PAC'):
            self.capture.proxy()
        self.assertTrue(self.tun)

    def test_tun_off_lost_reply_compensates_only_if_definitely_off(self):
        for changed in (True, False):
            with self.subTest(changed=changed):
                self.tun = True
                self.exclusive.clear()
                def lost(target):
                    if target or changed:
                        self.write(target)
                    raise OSError('lost response')
                self.core.api.set_tun = lost
                with self.assertRaisesRegex(Problem, '已恢复原 TUN' if changed else '原 TUN 仍开启'):
                    self.capture.proxy()
                self.assertTrue(self.tun)
                self.assertEqual(self.exclusive, [(False,False),(True,False)] if changed else [])
                self.assertFalse(self.backend.lease.path.exists())

    def test_unknown_tun_after_lost_reply_never_writes_again(self):
        self.tun = True
        def lost(target):
            self.write(target)
            self.core.api.configs = lambda: {}
            raise OSError('lost response')
        self.core.api.set_tun = lost
        with self.assertRaisesRegex(Problem, '未确认恢复'):
            self.capture.proxy()
        self.assertEqual(self.exclusive, [(False,False)])
        self.assertFalse(self.backend.lease.path.exists())

    def test_partial_release_resumes_only_our_own_acknowledged_writes(self):
        reg = self.backend.lease.registry
        for name in ('ProxyEnable','ProxyOverride','ProxyServer'):
            with self.subTest(name=name):
                self.capture.proxy()
                tag = self.backend._lease_tag
                reg.fail = name
                with self.assertRaisesRegex(Problem, '已恢复原系统代理'):
                    with self.capture.enabling_tun():
                        self.fail('never start TUN on an incomplete release')
                self.assertTrue(self.backend.lease.owns(self.core.port))
                self.assertEqual(self.backend._lease_tag, tag)
                self.assertFalse(self.tun)
                self.assertEqual(self.backend.release_proxy(), '')
                self.assertEqual(reg.values,reg.original)

    def test_partial_release_does_not_resume_with_changed_state(self):
        reg = self.backend.lease.registry
        self.capture.proxy()
        original = reg.write
        for conflict in ('pac','external','lost','unknown','owner'):
            with self.subTest(conflict=conflict):
                def fail(name, value):
                    if name != 'ProxyOverride':
                        return original(name,value)
                    if conflict == 'pac':
                        reg.values['AutoConfigURL'] = ['new',1]
                    elif conflict == 'external':
                        self.external.return_value = True
                    elif conflict == 'lost':
                        original(name,value)
                    elif conflict == 'unknown':
                        self.core.api.configs = lambda: {}
                    else:
                        self.backend.core = None
                    raise OSError('interrupted')
                with patch.object(reg,'write',fail), self.assertRaisesRegex(Problem,'可能直连'):
                    with self.capture.enabling_tun():
                        self.fail('unsafe reactivation')
                self.assertTrue(self.backend.lease.path.exists())
                self.assertEqual(reg.values['ProxyEnable'],[0,4])
                if conflict == 'pac':
                    self.assertEqual(reg.values['AutoConfigURL'],['new',1])
                    reg.values['AutoConfigURL'] = None
                self.external.return_value = False
                self.core.api.configs = self.configs
                self.backend.core = self.core
                self.assertEqual(self.backend.release_proxy(),'')
                self.assertEqual(reg.values,reg.original)
                self.capture.proxy()

    def test_plain_disconnect_never_reactivates_a_partially_released_proxy(self):
        self.capture.proxy()
        reg = self.backend.lease.registry
        reg.fail = 'ProxyOverride'
        with self.assertRaises(OSError):
            self.backend.release_proxy()
        self.assertEqual(reg.values['ProxyEnable'],[0,4])
        self.assertEqual(self.backend.release_proxy(),'')
        self.assertEqual(reg.values,reg.original)

    def test_tun_only_lost_confirmation_identifies_the_actual_state(self):
        for enabled in (True,False):
            with self.subTest(enabled=enabled):
                self.tun = False
                with self.assertRaisesRegex(Problem,'TUN 已开启' if enabled else 'TUN 未开启'):
                    with self.capture.enabling_tun():
                        self.tun = enabled
                        raise OSError('lost reply')
                self.assertFalse(self.backend.lease.path.exists())

    def test_external_tun_starting_during_acquire_releases_only_our_lease(self):
        take = self.backend.take_proxy
        def changed():
            take()
            self.external.return_value = True
        self.backend.take_proxy = changed
        with self.assertRaisesRegex(Problem, '外部 TUN'):
            self.capture.proxy()
        reg = self.backend.lease.registry
        self.assertEqual(reg.original, reg.values)
        self.assertFalse(self.backend.lease.path.exists())
        self.assertEqual(self.exclusive, [])

    def test_foreign_lease_substituted_after_acquire_is_never_released(self):
        take = self.backend.take_proxy
        def changed():
            take()
            self.backend.lease.path.write_bytes(b'foreign')
        self.backend.take_proxy = changed
        with self.assertRaisesRegex(Problem, '归属'):
            self.capture.proxy()
        self.assertEqual(self.backend.lease.path.read_bytes(),b'foreign')
        self.assertTrue(self.backend.lease.owns(self.core.port))

    def test_existing_proxy_with_lost_off_reply_uses_readback(self):
        self.capture.proxy()
        self.tun = True
        def lost(target):
            self.write(target)
            raise OSError('lost response')
        self.core.api.set_tun = lost
        self.capture.proxy()
        self.assertEqual(self.exclusive, [(False,True)])
        self.assertFalse(self.tun)
        self.assertTrue(self.backend.lease.owns(self.core.port))

    def test_port_only_needs_confirmed_tun_shutdown_before_releasing_proxy(self):
        self.capture.proxy()
        self.tun = True
        def lost(target):
            self.write(target)
            raise OSError('lost response')
        self.core.api.set_tun = lost
        with patch.object(self.core.api,'configs',side_effect=[self.configs(),{}]):
            with self.assertRaisesRegex(Problem,'未确认 TUN 已关闭'):
                self.capture.port_only()
        self.assertTrue(self.backend.lease.owns(self.core.port))
        self.tun = True
        self.capture.port_only()
        self.assertEqual(self.exclusive, [(False,True),(False,True)])
        self.assertFalse(self.backend.lease.path.exists())

    def test_port_only_interrupted_registry_write_has_an_actionable_message(self):
        self.capture.proxy()
        self.backend.lease.registry.fail = 'ProxyOverride'
        with self.assertRaisesRegex(Problem,'重试断开'):
            self.capture.port_only()
        self.assertTrue(self.backend.lease.path.exists())
        self.assertEqual(self.backend.release_proxy(),'')

    def test_pac_appears_after_take_or_before_recovery(self):
        reg = self.backend.lease.registry
        self.tun = True
        take = self.backend.take_proxy
        def changed():
            take()
            reg.values['AutoConfigURL'] = ['new',1]
        self.backend.take_proxy = changed
        with self.assertRaisesRegex(Problem, '未确认恢复'):
            self.capture.proxy()
        self.assertEqual(self.exclusive, [(False,False)])
        self.assertEqual(reg.values['AutoConfigURL'], ['new',1])
        self.assertTrue(self.backend.lease.path.exists())

    def test_external_tun_during_proxy_recovery_does_not_keep_dual_capture(self):
        self.capture.proxy()
        take = self.backend.take_proxy
        def changed():
            take()
            self.external.return_value = True
        self.backend.take_proxy = changed
        with self.assertRaisesRegex(Problem, '待核对'):
            with self.capture.enabling_tun():
                raise OSError('lost')
        reg = self.backend.lease.registry
        self.assertEqual(reg.values, reg.original)
        self.assertFalse(self.backend.lease.path.exists())

    def test_foreign_or_unknown_tun_never_touched(self):
        for state in (True,None):
            self.external.return_value=state
            with self.assertRaisesRegex(Problem,'FlClash'):
                self.capture.proxy()
            self.assertFalse(self.backend.lease.path.exists())
        self.assertFalse(self.exclusive)

    def test_expired_session_or_changed_registry_does_not_take_over(self):
        self.capture.proxy()
        self.backend.lease.registry.values['ProxyOverride']=['external',1]
        with self.assertRaisesRegex(Problem,'归属'):
            with self.capture.enabling_tun():
                self.fail('write')
        self.backend.core=None
        with self.assertRaisesRegex(Problem,'变化'):
            self.capture.proxy()

    def test_shared_label_distinguishes_external_pac_and_dual_capture(self):
        from standalone.takeover import status_for
        app = SimpleNamespace(_home_proxy=False, _home_pac=True)
        self.assertIn('外部 PAC', status_for(app,False,False,False))
        app._home_proxy, app._home_pac = True, False
        self.assertIn('外部系统代理', status_for(app,True,False,False))
        self.assertIn('同时开启', status_for(app,True,True,True))
        self.assertIn('待核对', status_for(app,False,False,True))

    def test_status_is_not_a_guess(self):
        self.assertIn('待核对',describe(None,False))
        self.assertNotIn('仅',describe(True,False))
        self.assertIn('待核对',describe(False,False,True))
        with self.assertRaisesRegex(Problem,'变化'):
            self.capture.proxy(expected_tun=True)

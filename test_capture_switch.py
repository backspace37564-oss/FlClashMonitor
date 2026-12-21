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
        self.capture.proxy()
        with self.capture.enabling_tun():
            self.write(True)
        self.assertFalse(self.backend.lease.path.exists())
        self.capture.proxy(expected_tun=True)
        self.assertEqual(self.exclusive, [(True,False),(False,False)])
        self.assertTrue(self.backend.lease.owns(self.core.port))
        self.capture.port_only()
        self.assertFalse(self.tun)
        reg = self.backend.lease.registry
        self.assertEqual(reg.original,reg.values)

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

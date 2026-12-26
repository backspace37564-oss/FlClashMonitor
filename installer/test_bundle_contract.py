import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from installer.verify_bundle import MODULES, check_versions


class BundleContract(unittest.TestCase):
    def test_desktop_modules_are_checked(self):
        required = {'standalone.group_plan', 'standalone.policy_scope', 'standalone.takeover',
                    'standalone.offline_check', 'standalone.preflight', 'network_rescue', 'network_watch',
                    'probe_recheck', 'service_evidence', 'source_priority', 'standalone.capture_center',
                    'standalone.source_groups', 'standalone.subscription_update', 'standalone.startup_review',
                    'standalone.probe_copies', 'standalone.session_pairs', 'standalone.pair_policy',
                    'standalone.pair_tools', 'standalone.startup_health', 'quality_feedback'}
        self.assertFalse(required.difference(MODULES))

    def test_version_must_match_both_product_and_setup_before_writing_hashes(self):
        with TemporaryDirectory() as folder, patch('installer.verify_bundle.ROOT', Path(folder)):
            (Path(folder) / 'monitor.py').write_text('APP_VERSION = "4.4.1"\n', 'utf-8')
            with patch('installer.verify_bundle.setup_version', return_value=(4, 3, 2, 0)) as read:
                with self.assertRaisesRegex(ValueError, 'APP_VERSION'):
                    check_versions('4.3.2', 'setup.exe')
                read.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'Setup EXE'):
                    check_versions('4.4.1', 'setup.exe')
                read.return_value = (4, 4, 1, 0)
                check_versions('4.4.1', 'setup.exe')

    def test_lab_stamp_tracks_resources_and_signed_target(self):
        with patch.object(Path, 'mkdir'):
            from standalone.build import lab_target_digest
        with TemporaryDirectory() as folder:
            assets = Path(folder) / 'assets'
            assets.mkdir()
            routes = assets / 'routes.json'
            routes.write_bytes(b'{}')
            apk = Path(folder) / 'run.apk'
            apk.write_bytes(b'first')
            stamp = hashlib.sha256(b'fixture')

            def current():
                return lab_target_digest(stamp, assets, apk)

            original = current()
            self.assertEqual(original, current())
            routes.write_bytes(b'[]')
            self.assertNotEqual(original, current())
            routes.write_bytes(b'{}')
            self.assertEqual(original, current())
            apk.write_bytes(b'second')
            self.assertNotEqual(original, current())

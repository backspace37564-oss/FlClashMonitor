import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from installer.verify_bundle import MODULES, application_version, check_versions, verify_release


class BundleContract(unittest.TestCase):
    def test_dashboard_requires_local_assets_and_checked_runtime(self):
        from installer.orbit_build import WEB_FILES, unpack_sdk
        root = Path(__file__).resolve().parents[1] / 'assets' / 'dashboard'
        for name in WEB_FILES:
            self.assertGreater((root / name).stat().st_size, 0)
        markup = (root / 'index.html').read_text('utf-8')
        for rule in ("default-src 'none'", "script-src 'self'", "connect-src 'none'", "form-action 'none'"):
            self.assertIn(rule, markup)
        with TemporaryDirectory() as folder:
            fake = Path(folder) / 'wrong.nupkg'
            fake.write_bytes(b'not an SDK')
            destination = Path(folder) / 'payload'
            with self.assertRaises(ValueError):
                unpack_sdk(fake, destination)
            self.assertFalse(destination.exists())

    def test_release_sources_match(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(application_version(), '5.2.0')
        setup = (root / 'installer' / 'FlClashMonitor.iss').read_text('utf-8-sig')
        self.assertEqual([line for line in setup.splitlines() if line.startswith('#define MyAppVersion ')],
                         ['#define MyAppVersion "5.2.0"'])

    def test_desktop_modules_are_checked(self):
        required = {'standalone.group_plan', 'standalone.policy_scope', 'standalone.takeover',
                    'standalone.offline_check', 'standalone.preflight', 'network_rescue', 'network_watch',
                    'probe_recheck', 'service_evidence', 'source_priority', 'standalone.capture_center',
                    'standalone.source_groups', 'standalone.subscription_update', 'standalone.startup_review',
                    'standalone.probe_copies', 'standalone.session_pairs', 'standalone.pair_policy',
                    'standalone.pair_tools', 'standalone.startup_health', 'quality_feedback',
                    'standalone.capture_errors', 'standalone.resident', 'switching',
                    'resident_sources', 'resident_priority', 'priority_feedback', 'flclash_runtime',
                    'classic_region_sources', 'flclash_tray', 'windows_listeners',
                    'orbit_home', 'orbit_art', 'orbit_chart', 'orbit_picker', 'orbit_panels',
                    'orbit_protocol', 'orbit_view', 'motion_timing', 'page_motion', 'page_deck'}
        self.assertFalse(required.difference(MODULES))

    def test_version_must_match_both_product_and_setup_before_writing_hashes(self):
        with TemporaryDirectory() as folder, patch('installer.verify_bundle.ROOT', Path(folder)):
            (Path(folder) / 'monitor.py').write_text('APP_VERSION = "5.0.1"\n', 'utf-8')
            with patch('installer.verify_bundle.setup_version', return_value=(4, 3, 2, 0)) as read:
                with self.assertRaisesRegex(ValueError, 'APP_VERSION'):
                    check_versions('4.3.2', 'setup.exe')
                read.assert_not_called()
                with self.assertRaisesRegex(ValueError, 'Setup EXE'):
                    check_versions('5.0.1', 'setup.exe')
                read.return_value = (5, 0, 1, 0)
                check_versions('5.0.1', 'setup.exe')

    def test_invalid_windows_version_stops_the_build(self):
        with TemporaryDirectory() as folder, patch('installer.verify_bundle.ROOT', Path(folder)):
            source = Path(folder) / 'monitor.py'
            for text in ('', '5.0', '5.0.0beta', '5.0.65536'):
                with self.subTest(text=text):
                    source.write_text(f'APP_VERSION = "{text}"\n', 'utf-8')
                    with self.assertRaisesRegex(ValueError, 'APP_VERSION'):
                        application_version()
            source.write_text('APP_VERSION = "5.0.0"\n' * 2, 'utf-8')
            with self.assertRaisesRegex(ValueError, 'APP_VERSION'):
                application_version()

    def test_portable_metadata_must_agree_before_writing_hashes(self):
        with TemporaryDirectory() as folder, patch('installer.verify_bundle.ROOT', Path(folder)):
            root = Path(folder)
            (root / 'monitor.py').write_text('APP_VERSION = "5.0.1"\n', 'utf-8')
            (root / 'release').mkdir()
            with patch('installer.verify_bundle.setup_version', side_effect=[
                    (5, 0, 1, 0), (4, 6, 0, 0)]) as read:
                with self.assertRaisesRegex(ValueError, 'Portable EXE'):
                    verify_release(root / 'FlClashMonitor.exe', '5.0.1')
                self.assertEqual([c.args[0].name for c in read.call_args_list],
                                 ['FlClashMonitor-Setup-v5.0.1.exe', 'FlClashMonitor-Portable-v5.0.1.exe'])
            self.assertFalse(list((root / 'release').glob('*SHA256*')))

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

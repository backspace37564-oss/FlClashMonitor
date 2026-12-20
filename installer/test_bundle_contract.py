import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from installer.verify_bundle import MODULES


class BundleContract(unittest.TestCase):
    def test_desktop_modules_are_checked(self):
        required = {'standalone.group_plan', 'standalone.policy_scope',
                    'standalone.offline_check', 'standalone.preflight'}
        self.assertFalse(required.difference(MODULES))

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

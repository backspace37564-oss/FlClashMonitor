"""File vehicle recovery when a Windows filesystem rejects hard links."""
import errno
import os
from urllib.parse import unquote
from unittest.mock import patch

import yaml

from test_classic_multisub import ClassicStoreFixture, AMAZON


class TemporaryFiles(ClassicStoreFixture):
    def setUp(self):
        super().setUp()
        self.rewritten((AMAZON,))
        self.name = "AMAZON"
        self.cache = self.caches[self.name]
        self.source = self.sources[self.name]
        self.api.request.side_effect = self.reload_copy

    def reload_copy(self, method, path, *, timeout):
        self.assertEqual((method, unquote(path)), ("PUT", "/providers/proxies/AMAZON"))
        self.assertFalse(self.cache.samefile(self.source))
        self.assertEqual(self.cache.read_bytes(), self.source.read_bytes())
        self.live[self.name]["proxies"] = yaml.safe_load(self.cache.read_bytes())["proxies"]

    def test_cross_device_and_unsupported_fs_use_short_lived_verified_copy(self):
        for reason in (errno.EXDEV, errno.ENOTSUP):
            self.live[self.name]["proxies"].clear()
            with patch.object(os, "link", side_effect=OSError(reason, "unsupported")):
                result = self.hydrate()
            self.assertEqual(result.hydrated, {self.name: 10}, result.summary())
            self.assertFalse(self.cache.exists())
            self.assertEqual(len(yaml.safe_load(self.source.read_bytes())["proxies"]), 10)

    def test_no_copy_on_access_denied_and_no_put_if_source_changes(self):
        with patch.object(os, "link", side_effect=PermissionError(errno.EACCES, "denied")):
            self.assertTrue(self.hydrate().failed)
        self.assertFalse(self.cache.exists())
        self.api.request.assert_not_called()
        def change(source, cache):
            source.write_bytes(b"configuration was replaced")
            raise OSError(errno.EXDEV, "unsupported")
        with patch.object(os, "link", side_effect=change):
            self.assertTrue(self.hydrate().failed)
        self.api.request.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_failure_while_putting_a_copy_removes_only_our_file(self):
        self.api.request.side_effect = OSError("controller offline")
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            self.assertTrue(self.hydrate().failed)
        self.assertEqual(self.api.request.call_count, 1)
        self.assertFalse(self.cache.exists())
        self.assertTrue(self.source.exists())

    def test_unrelated_file_at_cache_location_is_not_removed(self):
        # Simulate another process replacing the cache immediately after link.
        def race(source, cache):
            cache.write_bytes(b"foreign")
        with patch.object(os, "link", side_effect=race):
            self.assertTrue(self.hydrate().failed)
        self.api.request.assert_not_called()
        self.assertEqual(self.cache.read_bytes(), b"foreign")

    def test_copy_creation_never_clobbers_a_racing_file(self):
        def race(source, cache):
            cache.write_bytes(b"another program owns this")
            raise OSError(errno.EXDEV, "unsupported")
        with patch.object(os, "link", side_effect=race):
            self.assertTrue(self.hydrate().failed)
        self.api.request.assert_not_called()
        self.assertEqual(self.cache.read_bytes(), b"another program owns this")

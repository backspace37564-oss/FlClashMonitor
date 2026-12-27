"""Applied-profile reader contract observed on official Windows clients."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import egress_probe
import flclash_runtime as runtime
import flclash_setup as setup
import monitor
from standalone import flcache


class AppliedRecord(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name).absolute()
        self.legacy = root / "config.yaml"
        self.legacy.write_bytes(b"listeners:\n  - name: former\n")
        (root / "accepted").mkdir()
        self.manifest = root / "accepted.json"
        self.generation = "a132abcd" * 4
        self.body = root / "accepted" / (self.generation + ".body")
        self.port = 51701
        cfg = {"currentProfileId": 27, "patchClashConfig": {
            "mixed-port": self.port, "external-controller": setup.CONTROLLER, "secret": "fixture"}}
        (root / "shared_preferences.json").write_text(setup.encode_preferences({}, cfg), encoding="utf8")
        self.cache = root / "profiles" / "providers" / "27" / "proxies" / ("b" * 32)
        self.cache.parent.mkdir(parents=True)
        self.cache.write_bytes(b"proxies: []\n")
        self.profile = (f"mixed-port: {self.port}\nlisteners:\n  - name: current\n"
                        f"proxy-providers:\n  Local:\n    type: file\n    path: '{self.cache}'\n").encode()
        self.raw = self.profile + b"secret: different\n" + b"\xff" * 81
        self.body.write_bytes(self.raw)
        start = len(self.profile)
        self.meta = {"version": 1, "outcome": "accepted",
                     "body": {"generation": self.generation, "len": len(self.raw),
                              "sha256": hashlib.sha256(self.raw).hexdigest(),
                              "sections": [
                                  {"kind": "profile", "offset": 0, "len": start, "name": ""},
                                  {"kind": "module", "offset": start, "len": 18, "name": "test"},
                                  {"kind": "resource", "offset": start+18, "len": 81, "name": "binary"}]},
                     "settings": {"controller": {"address": setup.CONTROLLER}},
                     "recipe": {"source": {"path": str(root / "profiles" / "27.yaml")},
                                "providers": str(self.cache.parent.parent)}}
        self.publish()

    def publish(self):
        self.manifest.write_text(json.dumps(self.meta), encoding="utf8")

    def load(self):
        return runtime.read(self.root, runtime.revision(self.root))

    def test_profile_bytes_exclude_script_and_binary_resources(self):
        revision = runtime.revision(self.root)
        raw = self.load()
        self.assertEqual(raw, self.profile)
        self.assertEqual(setup.runtime_controller(self.root, raw.decode(), revision=revision),
                         ("http://" + setup.CONTROLLER, "fixture"))
        self.assertEqual(setup.runtime_controller(self.root, raw.decode()), ("", ""))
        with patch.object(egress_probe, "find_root", return_value=self.root):
            self.assertEqual(egress_probe._read_listeners(), [{"name": "current"}])
        self.assertEqual(len(flcache.file_choices(self.root, 27)), 1)
        with self.assertRaises(ValueError):
            runtime.read(self.root, revision, profile=26)
        with self.assertRaises(ValueError):
            runtime.read(self.root, revision, profile=27, script=1)

    def test_selection_changes_do_not_invalidate_file_evidence(self):
        revision = runtime.revision(self.root)
        self.meta["selection"] = {"choice": "another"}
        self.publish()
        self.assertEqual(runtime.revision(self.root), revision)
        self.meta["settings"]["controller"]["address"] = "127.0.0.1:9001"
        self.publish()
        self.assertNotEqual(runtime.revision(self.root), revision)
        with self.assertRaises(ValueError):
            runtime.read(self.root, revision)

    def test_streamed_body_with_changed_resource_gap_is_still_valid(self):
        # Concord may keep unused bytes before an empty missing-resource section.
        self.meta["body"]["sections"][2].update(offset=len(self.raw), len=0, missing="changed")
        self.publish()
        self.assertEqual(self.load(), self.profile)
        self.body.write_bytes(self.raw[:-1] + b"0")
        with self.assertRaises(ValueError):
            self.load()

    def test_hash_and_slice_cross_chunk_boundary(self):
        data = b"x" * (1024 * 1024 - 5) + self.profile + b"\xff" * 30
        self.body.write_bytes(data)
        self.meta["body"].update(
            len=len(data), sha256=hashlib.sha256(data).hexdigest(), sections=[
                {"kind": "module", "offset": 0, "len": 1024 * 1024 - 5},
                {"kind": "profile", "offset": 1024 * 1024 - 5, "len": len(self.profile)},
                {"kind": "resource", "offset": len(data)-30, "len": 30}])
        self.publish()
        self.assertEqual(self.load(), self.profile)

    def test_gap_does_not_make_a_following_overlap_valid(self):
        start = len(self.profile)
        self.meta["body"]["sections"][1].update(offset=start+8, len=2)
        last = self.meta["body"]["sections"][2]
        for offset in (start+9, start+4):
            with self.subTest(offset=offset):
                last.update(offset=offset, len=1)
                self.publish()
                with self.assertRaises(ValueError):
                    self.load()
        last.update(offset=start+10, len=1)
        self.publish()
        self.assertEqual(self.load(), self.profile)

    def test_recipe_less_native_body_is_only_evidence_for_discovery(self):
        del self.meta['recipe']
        self.publish()
        self.assertEqual(setup.applied_host(self.root)[-1], self.port)
        with self.assertRaises(ValueError):
            self.load()
        with self.assertRaises(ValueError):
            runtime.read(self.root, runtime.revision(self.root), profile=27)

    def test_missing_header_keeps_legacy_client_compatible(self):
        self.manifest.unlink()
        self.assertEqual(self.load(), self.legacy.read_bytes())
        self.assertTrue(runtime.exists(self.root))
        self.legacy.unlink()
        self.assertFalse(runtime.exists(self.root))

    def test_invalid_header_does_not_authorize_old_yaml(self):
        for value in ("", "null", "1", "{}", '{"version":1,"version":1}', "[]"):
            with self.subTest(value=value):
                self.manifest.write_text(value, encoding="utf8")
                with self.assertRaises(ValueError):
                    self.load()
        self.manifest.write_text('{"version":1,' + json.dumps(self.meta)[1:], encoding="utf8")
        with self.assertRaises(ValueError):
            self.load()
        old = deepcopy(self.meta)
        for key, bad in (("version", True), ("version", 2), ("outcome", {"fallback": {"reason": "bad"}}),
                         ("body", None), ("recipe", {}), ("settings", [])):
            with self.subTest(key=key):
                self.meta = {**old, key: bad}
                self.publish()
                with self.assertRaises(ValueError):
                    self.load()

    def test_invalid_path_or_section_rejected_before_reading_any_yaml(self):
        old = deepcopy(self.meta)
        for target, key, value in (
                ("body", "generation", "../outside"), ("body", "generation", "F"*32),
                ("body", "len", -1), ("body", "len", True), ("body", "sha256", "bad"),
                ("body", "sections", []), ("recipe", "providers", str(self.root)),
                ("recipe", "script", str(self.root / "unmanaged" / "1.js")),
                ("recipe", "source", {"path": str(self.root / "profiles" / ".." / "27.yaml")}),
                ("section", "kind", "profile"), ("section", "kind", "unknown"),
                ("section", "offset", True), ("section", "offset", -10), ("section", "offset", 1),
                ("section", "len", -4), ("section", "len", len(self.raw)+1)):
            with self.subTest(target=target, key=key, value=value):
                self.meta = deepcopy(old)
                where = self.meta["body"]["sections"][1] if target == "section" else self.meta[target]
                where[key] = value
                self.publish()
                with self.assertRaises(ValueError):
                    self.load()

    def test_controller_discovery_skips_stale_legacy_yaml(self):
        root = self.root / "com.follow" / "clash"
        root.mkdir(parents=True)
        env = dict(APPDATA=str(self.root), LOCALAPPDATA=str(self.root))
        with patch.dict(os.environ, env):
            def paths():
                return [path for _, path in monitor.default_controller_candidates() if path.parent == root]
            self.assertIn(root / "config.yaml", paths())
            (root / "accepted.json").write_text("{}", encoding="utf8")
            self.assertEqual(paths(), [root / "shared_preferences.json"])

    def test_disabled_controller_no_credential_fallback_for_local_import(self):
        for controller in (None, {}, {"address": ""}, {"address": "203.0.113.1:9090"}):
            self.meta["settings"]["controller"] = controller
            self.publish()
            rev = runtime.revision(self.root)
            self.assertEqual(runtime.read(self.root, rev), self.profile)
            self.assertEqual(setup.runtime_controller(self.root, self.profile.decode(), revision=rev), ("", ""))
            self.assertEqual(len(flcache.file_choices(self.root, 27)), 1)

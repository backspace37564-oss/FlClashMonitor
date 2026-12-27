"""Controller and update discovery against disposable FlClash stores only."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import flclash_setup as setup
import monitor
import test_host_controller as host


class RuntimeDiscovery(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).absolute()
        self.enterContext(patch.dict(os.environ, APPDATA=str(base), LOCALAPPDATA=str(base / "local")))
        self.env_proxies = self.enterContext(patch.object(
            monitor.requests.utils, "get_environ_proxies", return_value={}))
        self.root = root = base / "com.follow" / "clash"
        (root / "accepted").mkdir(parents=True)
        # A previous installation left both forms of legacy configuration behind.
        (root / "config.yaml").write_text(
            "external-controller: 127.0.0.1:9900\nsecret: old\nmixed-port: 7900\n", encoding="utf-8")
        (root / "config.json").write_text(json.dumps({
            "external-controller": "127.0.0.1:9902", "secret": "old", "port": 7902}), encoding="utf-8")
        self.address = "127.0.0.1:9901"
        self.port = 51701
        self.preferences(self.port)
        generation = "a132abcd" * 4
        self.body = root / "accepted" / f"{generation}.body"
        raw = f"mixed-port: {self.port}\nmode: rule\n".encode()
        self.body.write_bytes(raw)
        self.header = root / "accepted.json"
        self.meta = {
            "version": 1, "outcome": "accepted",
            "body": {"generation": generation, "len": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                     "sections": [{"kind": "profile", "name": "", "offset": 0, "len": len(raw)}]},
            "settings": {"controller": {"address": self.address}},
            "recipe": {"source": {"path": str(root / "profiles" / "27.yaml")},
                       "providers": str(root / "profiles" / "providers" / "27")},
        }
        self.publish()

    def preferences(self, port, profile=27):
        cfg = {"currentProfileId": profile, "patchClashConfig": {
            "mixed-port": port, "external-controller": self.address, "secret": "fixture"}}
        (self.root / "shared_preferences.json").write_text(setup.encode_preferences({}, cfg), encoding="utf-8")

    def publish(self):
        self.header.write_text(json.dumps(self.meta), encoding="utf-8")

    def proxies(self):
        return monitor._github_proxies("https://api.github.com/rate_limit")

    def assert_controller(self):
        api, secret, source = monitor.discover_controller()
        self.assertEqual((api, secret), ("http://" + self.address, "fixture"))
        self.assertIn("FlClash", source)

    def assert_no_controller(self):
        with self.assertRaises((ValueError, FileNotFoundError)):
            monitor.discover_controller()

    def test_confirmed_controller_and_mixed_port_win_over_legacy_files(self):
        self.assert_controller()
        self.assertEqual(self.proxies(), (f"http://127.0.0.1:{self.port}",))

    def test_native_apply_without_recipe_can_still_discover_local_services(self):
        del self.meta["recipe"]
        self.publish()
        self.assert_controller()
        self.assertEqual(self.proxies(), (f"http://127.0.0.1:{self.port}",))

    def test_disabled_or_conflicting_controller_never_uses_saved_credentials(self):
        for controller in ({}, {"address": ""}, {"address": "127.0.0.1:9444"},
                           {"address": "203.0.113.1:9090"}):
            with self.subTest(controller=controller):
                self.meta["settings"]["controller"] = controller
                self.publish()
                self.assertEqual(self.proxies(), (None,))
                self.assert_no_controller()

    def test_invalid_or_fallback_header_cannot_reactivate_preferences_or_old_files(self):
        for value in ("{", json.dumps({**self.meta, "version": 2}),
                      json.dumps({"version": 1, "outcome": {"fallback": {"reason": "unavailable"}},
                                  "settings": self.meta["settings"]})):
            with self.subTest(header=value[:30]):
                self.header.write_text(value, encoding="utf-8")
                self.assertEqual(self.proxies(), (None,))
                self.assert_no_controller()

    def test_changed_body_is_not_evidence_for_either_endpoint(self):
        self.body.write_bytes(self.body.read_bytes().replace(b"rule", b"Rule"))
        self.assertEqual(self.proxies(), (None,))
        self.assert_no_controller()

    def test_pending_profile_switch_does_not_reuse_previous_endpoints(self):
        self.preferences(self.port, profile=28)
        self.assertEqual(self.proxies(), (None,))
        self.assert_no_controller()

    def test_hot_mixed_port_patch_takes_effect_without_replacing_the_body(self):
        with self.subTest(stage="before"):
            self.assert_controller()
            self.assertEqual(self.proxies(), (f"http://127.0.0.1:{self.port}",))
        port = self.port + 1
        self.meta["settings"]["general"] = {"mixedPort": port}
        self.publish()
        with self.subTest(stage="preferences pending"):
            self.assertEqual(self.proxies(), (None,))
            self.assert_no_controller()
        self.preferences(port)
        with self.subTest(stage="confirmed"):
            self.assertEqual(self.proxies(), (f"http://127.0.0.1:{port}",))
            self.assert_controller()

    def test_invalid_hot_port_does_not_fall_back_to_valid_body_port(self):
        for port in (-1, 65536, True, str(self.port)):
            with self.subTest(port=port):
                self.meta["settings"]["general"] = {"mixedPort": port}
                self.publish()
                self.assertEqual(self.proxies(), (None,))
                self.assert_no_controller()

    def test_disabled_or_dedicated_port_never_retries_via_previous_proxy(self):
        for port in (0, 17890, 17891, 17892, 17893):
            with self.subTest(port=port):
                self.meta["settings"]["general"] = {"mixedPort": port}
                self.publish()
                self.preferences(port)
                self.assertEqual(self.proxies(), (None,))

    def test_explicit_proxy_still_has_priority(self):
        chosen = "http://127.0.0.1:8181"
        self.env_proxies.return_value = {"https": chosen}
        self.assertEqual(self.proxies(), (chosen,))


class LegacyDiscovery(host.ClassicStoreFixture):
    # Reuse the disposable 0.9.6 store and fake File API without inheriting its tests.
    preferences = host.HostController.preferences
    runtime_fields = host.HostController.runtime_fields

    def setUp(self):
        super().setUp()
        self.raw = host.HostController.split_store(self)
        self.fields = {**host.HOST, "external-controller": "127.0.0.1:9901"}
        self.preferences(self.fields)
        self.settings = replace(self.settings, api="http://" + self.fields["external-controller"])

    def test_double_blank_yaml_allows_matching_custom_loopback_controller(self):
        expected = self.settings.api, self.settings.secret
        candidates = [("FlClash 运行配置", self.runtime), ("FlClash 应用偏好", self.prefs)]
        self.assertEqual(monitor.discover_controller(candidates)[:2], expected)
        self.assertEqual(setup.runtime_controller(self.root, self.raw, profile=host.MAIN), expected)
        result = self.hydrate(profile_id=host.MAIN)
        self.assertEqual(result.hydrated, host.COUNTS, result)
        self.assertTrue(self.api.configs.called)

    def test_custom_port_still_requires_matching_api_secret_and_mixed_port(self):
        for change in ({"external-controller": "127.0.0.1:9902"}, {"secret": "rotated"},
                       {"mixed-port": host.PORT + 1}):
            with self.subTest(change=change):
                self.preferences({**self.fields, **change})
                host.HostController.refused(self)
        self.preferences(self.fields)
        self.api.configs.return_value = {"mixed-port": host.PORT + 1}
        host.HostController.refused(self, configs=True)

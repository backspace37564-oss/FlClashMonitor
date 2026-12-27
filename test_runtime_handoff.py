"""Classic discovery and egress handoffs using disposable stores and an in-memory API."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import classic_multisub as multi
import egress_probe as egress
import flclash_runtime as runtime
import flclash_setup as setup
import monitor


class RuntimeHandoff(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).absolute()
        self.enterContext(patch.dict(os.environ, APPDATA=str(base / "old"), LOCALAPPDATA=str(base / "local")))
        self.old, self.root = [base / name / "com.follow" / "clash" for name in ("old", "local")]
        self.old.mkdir(parents=True)
        (self.root / "accepted").mkdir(parents=True)
        (self.root / "database.sqlite").touch()
        self.header = self.root / "accepted.json"
        self.legacy = self.root / "config.yaml"
        self.settings = monitor.Settings(api="http://127.0.0.1:9901", secret="fixture")
        self.preferences()
        self.listeners = "listeners:\n" + "".join(
            f"  - {{name: {slot}, port: {port}, type: http, listen: 127.0.0.1, "
            f"proxy: '{self.settings.route_bindings[slot]}'}}\n" for slot, port in egress.EGRESS_PORTS.items())
        self.publish()

    def preferences(self, profile=27, port=51701, address="127.0.0.1:9901", secret="fixture"):
        cfg = {"currentProfileId": profile, "patchClashConfig": {
            "mixed-port": port, "external-controller": address, "secret": secret}}
        (self.root / "shared_preferences.json").write_text(setup.encode_preferences({}, cfg), encoding="utf8")

    def publish(self, profile=27, generation="a"):
        data = (f"mixed-port: 51701\n{self.listeners}proxies:\n"
                f"  - {{name: Japan, type: trojan, server: {generation}.invalid, port: 443}}\n").encode()
        name = generation * 32
        (self.root / "accepted" / f"{name}.body").write_bytes(data)
        self.meta = {"version": 1, "outcome": "accepted",
                     "settings": {"controller": {"address": "127.0.0.1:9901"}},
                     "recipe": {"source": {"path": str(self.root / "profiles" / f"{profile}.yaml")},
                                "providers": str(self.root / "profiles" / "providers" / str(profile))},
                     "body": {"generation": name, "len": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                              "sections": [{"kind": "profile", "offset": 0, "len": len(data)}]}}
        self.update_header()

    def update_header(self):
        self.header.write_text(json.dumps(self.meta), encoding="utf8")

    def assert_host(self, address="127.0.0.1:9901", port=51701):
        self.assertEqual(monitor.discover_controller()[:2], ("http://" + address, "fixture"))
        self.assertEqual(monitor.local_proxy_urls(), (f"http://127.0.0.1:{port}",))

    def assert_unconfirmed(self):
        with self.assertRaises(ValueError):
            monitor.discover_controller()
        self.assertEqual(monitor.local_proxy_urls(), ())

    def test_roaming_remnants_do_not_override_local_store(self):
        (self.old / "config.yaml").write_text(
            "external-controller: 127.0.0.1:9900\nsecret: stale\nmixed-port: 7900\n", encoding="utf8")
        for complete in (False, True):
            if complete:
                (self.old / "database.sqlite").touch()
                (self.old / "shared_preferences.json").write_text("{}", encoding="utf8")
            self.assertEqual(setup.find_client_root(), self.root)
            self.assert_host()
        self.header.write_text("{}", encoding="utf8")
        self.assert_unconfirmed()

    def test_split_legacy_pending_port_refuses_both_until_confirmed(self):
        self.header.unlink()
        raw = "external-controller: ''\nsecret: ''\nmixed-port: 51701\n"
        self.legacy.write_text(raw, encoding="utf8")
        self.assert_host()
        self.preferences(port=51702, address="127.0.0.1:9911")
        (self.root / "config.json").write_text('{"port": 7777, "external-controller": "127.0.0.1:9901"}')
        self.assert_unconfirmed()
        self.legacy.write_text(raw.replace("51701", "51702"), encoding="utf8")
        self.assert_host("127.0.0.1:9911", 51702)

    def test_explicit_legacy_and_preferences_only_still_work(self):
        self.header.unlink()
        self.legacy.write_text("external-controller: 127.0.0.1:9810\nsecret: fixture\nmixed-port: 7900\n")
        self.assert_host("127.0.0.1:9810", 7900)
        with self.legacy.open("a", encoding="utf8") as stream:
            stream.write("port: 7901\n")
        self.assertEqual(monitor.local_proxy_urls(), ("http://127.0.0.1:7900", "http://127.0.0.1:7901"))
        self.legacy.unlink()
        self.assertEqual(monitor.discover_controller()[:2], (self.settings.api, self.settings.secret))

    def test_runtime_replaced_before_or_during_legacy_read(self):
        self.header.unlink()
        self.legacy.write_bytes(b"mode: rule\n")
        stamp = runtime.revision(self.root)
        self.legacy.write_bytes(b"mode: global\n")
        with self.assertRaises(ValueError):
            runtime.read(self.root, stamp)
        stamp = runtime.revision(self.root)
        original = multi._read

        def publish_after_read(path):
            data = original(path)
            if path == self.legacy:
                self.update_header()
            return data

        with patch.object(multi, "_read", side_effect=publish_after_read):
            with self.assertRaises(ValueError):
                runtime.read(self.root, stamp)
        self.assert_host()

    def test_one_discovery_pass_never_retries_an_unconfirmed_header_via_preferences(self):
        self.legacy.write_text("mixed-port: 7900\n", encoding="utf8")
        paths = [("fixture", self.root / f) for f in ("config.yaml", "accepted.json", "shared_preferences.json")]
        self.preferences(profile=28)
        with patch.object(runtime, "read", wraps=runtime.read) as read:
            self.assertEqual(monitor.local_proxy_urls(paths), ())
            self.assertEqual(read.call_count, 1)
        self.publish(28, "b")
        self.assert_host()

    def test_profile_switch_during_body_read_invalidates_implicit_owner(self):
        stamp = runtime.revision(self.root)
        original = setup.read_preferences

        def changed(root):
            snapshot = original(root)
            self.preferences(profile=28)
            return snapshot

        with patch.object(setup, "read_preferences", side_effect=changed):
            with self.assertRaises(ValueError):
                runtime.read(self.root, stamp)
        self.assert_unconfirmed()

    def fake_checks(self):
        api = Mock()
        api.configs.return_value = {"mode": "rule", "mixed-port": 51701}
        data = {"Japan": {"type": "Trojan", "provider-name": ""}}
        for group in self.settings.route_bindings.values():
            data[group] = {"type": "Selector", "all": ["Japan"], "now": "Japan"}
        api.proxies.return_value = data
        api.rules.return_value = []
        self.enterContext(patch.object(egress, "Controller", return_value=api))
        self.enterContext(patch.object(egress, "_loopback_owners", return_value={9901: 8, 17892: 8, 17893: 8}))
        self.enterContext(patch.object(egress, "route_rule_findings",
                                       return_value={slot: Mock(level="ok") for slot in egress.EGRESS_PORTS}))
        self.echo = self.enterContext(patch.object(egress, "probe_egress", return_value=("sample", 0)))
        return api

    def test_unchanged_body_verified_once_and_selection_updates_are_harmless(self):
        self.fake_checks()

        def change_selection(*args, **kwargs):
            self.meta["selection"] = {"group": "Japan"}
            self.update_header()
            return "sample", 0

        self.echo.side_effect = change_selection
        with patch.object(runtime, "read", wraps=runtime.read) as read:
            results, _, note = egress.run_verified_check(self.settings)
        self.assertEqual(set(results), set(egress.EGRESS_PORTS), note)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(self.echo.call_count, 2)

    def test_profile_switch_or_reload_drops_both_even_with_identical_live_names(self):
        self.fake_checks()
        for profile in (28, 27):
            self.echo.reset_mock()
            self.preferences()
            self.publish()

            def change(*args, **kwargs):
                self.preferences(profile)
                self.publish(profile, "b")
                return "sample", 0

            self.echo.side_effect = change
            self.assertFalse(egress.run_verified_check(self.settings)[0])
            self.echo.assert_called_once()

    def test_hot_port_change_and_credential_rotation_stop_the_probe(self):
        api = self.fake_checks()
        api.configs.return_value["mixed-port"] = 51702
        self.assertFalse(egress.run_verified_check(self.settings)[0])
        self.echo.assert_not_called()
        api.configs.return_value["mixed-port"] = 51701
        api.configs.reset_mock()
        self.preferences(address="127.0.0.1:9911")
        self.assertFalse(egress.run_verified_check(self.settings)[0])
        self.meta["settings"]["controller"]["address"] = "127.0.0.1:9911"
        self.update_header()
        self.assertFalse(egress.run_verified_check(self.settings)[0])
        api.configs.assert_not_called()
        self.echo.assert_not_called()
        self.publish()
        self.preferences()

        def rotate(*args, **kwargs):
            self.preferences(secret="changed")
            return "sample", 0

        self.echo.side_effect = rotate
        self.assertFalse(egress.run_verified_check(self.settings)[0])
        self.echo.assert_called_once()

    def test_legacy_selection_switch_and_independent_backend(self):
        self.fake_checks()
        self.header.unlink()
        self.legacy.write_text("external-controller: 127.0.0.1:9901\nsecret: fixture\n" + self.listeners,
                               encoding="utf8")
        rows = egress._read_listeners()

        def switch(*args, **kwargs):
            self.preferences(profile=28)
            return "sample", 0

        self.echo.side_effect = switch
        self.assertFalse(egress.run_verified_check(self.settings)[0])
        self.echo.assert_called_once()
        backend = Mock()
        backend.listeners.return_value = rows
        with patch.object(setup, "local_backend", backend), patch.object(runtime, "read") as read:
            self.assertEqual(len(egress.run_verified_check(self.settings)[0]), 2)
            read.assert_not_called()


if __name__ == "__main__":
    unittest.main()

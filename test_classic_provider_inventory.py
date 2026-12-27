"""Disposable Classic store, real override JS and an isolated loopback-only Mihomo."""
from contextlib import contextmanager, ExitStack
import os
import secrets
import subprocess
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import yaml

import all_nodes
import classic_multisub
from egress_probe import _loopback_owners
from file_ops import retry_if_busy
from monitor import Controller, Settings, members
from standalone.engine import BINARY, GROUPS, available, protect
import test_classic_multisub as fixtures


@unittest.skipUnless(os.name == "nt" and BINARY.is_file(), "Requires the bundled Windows core")
class ClassicProviderInventory(fixtures.ClassicStoreFixture):
    def setUp(self):
        super().setUp()
        # The five selectors all start with the same 53 inline nodes.
        config = self.config
        names = [n["name"] for n in config["proxies"]]
        config.pop("proxy-providers")
        config["proxy-groups"] = [{"name": g, "type": "select", "proxies": list(names)} for g in GROUPS]
        self.profile(fixtures.MAIN).write_bytes(yaml.safe_dump(config).encode())
        wg = self.root / fixtures.PRIVATE["TokyoLocalWG"]["path"]
        wg.write_bytes(yaml.safe_dump({"proxies": [
            dict(fixtures.nodes(1)[0], name="Tokyo-Private"), dict(fixtures.nodes(1)[0], name="Excluded")
        ]}).encode())
        self.directory = self.root / "profiles" / "providers" / str(fixtures.MAIN) / "proxies"
        self.directory.mkdir(parents=True)

    def write_config(self, keep):
        self.apply((fixtures.EXTRA, fixtures.AMAZON), keep=keep)
        output = fixtures.run_node(self, self.source(), self.config)
        providers = output["proxy-providers"]
        # Reproduce FlClash's rewrite. Do not start the template's listeners,
        # route any traffic or use the user's proxy, DNS or TUN configuration.
        for i, entry in enumerate(providers.values(), 1):
            entry["path"] = str(self.directory / f"{i:032x}")
        port = available()
        self.assertTrue(port)
        endpoint = f"127.0.0.1:{port}"
        settings = Settings(api="http://" + endpoint, secret=secrets.token_hex(16))
        config = {k: output[k] for k in ("proxies", "proxy-groups", "proxy-providers")}
        config.update({"external-controller": endpoint, "secret": settings.secret, "allow-lan": False,
                       "log-level": "silent", "rules": ["MATCH,REJECT"]})
        path = self.root / "config.yaml"
        path.write_bytes(yaml.safe_dump(config, allow_unicode=True).encode())
        return settings, port, set(providers)

    @contextmanager
    def start_core(self, settings, port, providers):
        with ExitStack() as stack:
            # On Windows a job closing before its child exits can leave the
            # private core's database locked during temporary store cleanup.
            stack.callback(retry_if_busy, lambda: (self.root / "cache.db").unlink(missing_ok=True))
            child = subprocess.Popen([BINARY, "-d", self.root, "-f", self.root / "config.yaml"], cwd=self.root,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                stack.callback(protect(child))
            finally:
                stack.callback(child.wait, 5)
                stack.callback(child.terminate)
            api = Controller(settings)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and child.poll() is None:
                if _loopback_owners({port}).get(port) == child.pid:
                    rows = api.provider_rows()
                    if providers <= rows.keys():
                        for name in providers:
                            self.assertEqual(rows[name]["vehicleType"], "File")
                            self.assertEqual(rows[name]["proxies"], [])
                        yield api
                        return
                time.sleep(.05)
            self.fail("Local test core did not expose its file providers")

    def check_inventory(self, keep):
        api = self.enterContext(self.start_core(*self.write_config(keep)))
        before = api.proxies()
        for group in GROUPS:
            self.assertEqual(len(members(before, group)), 53)
        result = classic_multisub.hydrate_managed_providers(api.s, root=self.root)
        self.assertFalse(result.failed, result.failed)
        self.assertFalse(result.skipped, result.skipped)
        self.assertEqual(result.hydrated["一毛机场"], 22)
        self.assertEqual(result.hydrated["AMAZON"], 10)
        self.assertFalse(list(self.directory.iterdir()))
        expected = {"射手座": 53, "一毛机场": 22, "AMAZON": 10}
        if keep:
            expected["自建附加节点"] = 14
        data = api.proxies()
        for group in GROUPS:
            self.assertEqual(len(set(members(data, group))), sum(expected.values()), group)
        app = SimpleNamespace(data=data, _home_subscription=SimpleNamespace(current=self.state().current))
        sections, _ = all_nodes.classic_sources(app)
        self.assertEqual({name: len(nodes) for name, _, nodes in sections}, expected)
        for name, _, nodes in sections:
            if name in ("一毛机场", "AMAZON"):
                self.assertEqual({data[n]["provider-name"] for n in nodes}, {name})
        again = classic_multisub.hydrate_managed_providers(api.s, root=self.root)
        self.assertEqual(set(again.already_loaded), set(result.hydrated))
        self.assertFalse(again.hydrated or again.skipped or again.failed)

    def test_two_subscriptions(self):
        self.check_inventory(False)

    def test_two_subscriptions_and_flattened_private_providers(self):
        self.check_inventory(True)

    def test_background_sync_repopulates_after_real_core_restart_without_config_rewrite(self):
        from main import App
        app = App.__new__(App)
        app._hydration = classic_multisub.HydrationGuard()
        app.switch_lock = threading.Lock()
        app.override_cancel = None
        app.closing = False
        config = self.write_config(False)
        for reconnected in (False, True):
            with self.start_core(*config) as api:
                app.connection_stale = reconnected
                emit = Mock()
                data = app._connected_proxies(api, api.s, lambda: True, emit)
                self.assertTrue(all(len(members(data, group)) == 85 for group in GROUPS))
                self.assertFalse(list(self.directory.iterdir()))
                app.connection_stale = False
                app._connected_proxies(api, api.s, lambda: True, emit)
                emit.assert_called_once()

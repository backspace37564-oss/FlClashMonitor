"""FlClash 0.9.6 split HostSettings, using only a disposable store and a fake API."""
from contextlib import closing
from dataclasses import replace
import os
import sqlite3
from unittest.mock import Mock, patch

import yaml

import classic_multisub as multi
import flclash_setup as setup
import local_provider
from monitor import ControllerHTTPError
import resident_priority
from test_classic_multisub import AMAZON, EXTRA, MAIN, ClassicStoreFixture


PORT = 7890
HOST = {"external-controller": "127.0.0.1:9090", "secret": "fixture", "mixed-port": PORT}
BLANK = {"external-controller": "", "secret": "", "mixed-port": PORT}
COUNTS = {"一毛机场": 22, "AMAZON": 10}


class HostController(ClassicStoreFixture):
    def preferences(self, fields=HOST, profile=MAIN):
        config = {"currentProfileId": profile, "patchClashConfig": fields}
        self.prefs.write_text(setup.encode_preferences({}, config), encoding="utf-8")

    def runtime_fields(self, fields=BLANK, *, prefix=""):
        config = {"proxy-providers": self.running["proxy-providers"], **fields}
        text = prefix + yaml.safe_dump(config)
        self.runtime.write_text(text, encoding="utf-8")
        return text

    def split_store(self):
        self.rewritten((EXTRA, AMAZON))
        self.preferences()
        self.api.configs.return_value = {"mixed-port": PORT}
        return self.runtime_fields()

    def refused(self, *, configs=False):
        before = self.snapshot()
        self.api.reset_mock()
        with patch.object(os, "link", wraps=os.link) as link:
            result = self.hydrate(profile_id=MAIN)
        self.api.request.assert_not_called()
        link.assert_not_called()
        self.assertEqual(self.api.configs.called, configs)
        self.api.provider_rows.assert_not_called()
        self.assertTrue(result.failed)
        self.assertFalse(result.hydrated or result.already_loaded or result.sources)
        self.assertNotIn(self.settings.secret, result.summary())
        self.assertEqual(self.snapshot(), before)

    def test_split_controller_loads_both_files_and_preserves_store(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA user_version=23")
        text = self.split_store()
        before = self.snapshot()
        self.assertEqual(setup.runtime_controller(self.root, text, profile=MAIN),
                         (self.settings.api, self.settings.secret))
        self.assertEqual(setup.runtime_controller(self.root, text, profile=EXTRA), ("", ""))
        self.assertTrue(all(not row["proxies"] for row in self.live.values()))
        result = self.hydrate(profile_id=MAIN)
        self.assertEqual(result.hydrated, COUNTS, result)
        self.assertEqual({row.name: row.count for row in result.sources}, COUNTS)
        self.api.configs.assert_called_once_with()
        self.assertCountEqual(self.hydrate().already_loaded, COUNTS)
        self.assertEqual(self.api.request.call_count, 2)
        self.assertEqual(self.snapshot(), before)

    def test_verify_live_passes_host_auth_to_reload_before_checking_selectors(self):
        self.split_store()
        listeners, data = [], {"loaded": {"type": "Vless"}}
        for name, group, port in setup.ROUTES:
            row = dict(name=name, type="http", listen="127.0.0.1", port=port)
            row.update({"rule": "codex-routing"} if name == "codex" else {"proxy": group})
            listeners.append(row)
            data[group] = {"type": "Selector", "now": "loaded", "all": ["loaded"]}
        self.runtime_fields({**BLANK, "listeners": listeners})
        self.api.proxies.side_effect = lambda: data if all(r["proxies"] for r in self.live.values()) else {}

        def connected(api, secret):
            self.assertEqual((api, secret), (self.settings.api, self.settings.secret))
            self.assertEqual(self.api.proxies.call_count, 1)
            self.assertEqual(self.hydrate(profile_id=MAIN).hydrated, COUNTS)
            return True

        with patch.object(setup, "Controller", return_value=self.api) as controller, \
                patch.object(setup, "port_listening", return_value=True):
            verified = setup.verify_live(self.root, on_connected=connected)
        supplied = controller.call_args.args[0]
        self.assertEqual((supplied.api, supplied.secret), (self.settings.api, self.settings.secret))
        self.assertEqual(verified, (self.settings.api, self.settings.secret, data))
        self.assertEqual(self.api.proxies.call_count, 2)

    def test_explicit_yaml_wins_without_host_lookup_or_extra_api_request(self):
        self.rewritten()
        self.preferences()
        text = self.runtime_fields({"external-controller": "127.0.0.1:9901", "secret": "legacy"})
        with patch.object(setup, "read_preferences", side_effect=AssertionError("not needed")):
            self.assertEqual(setup.runtime_controller(self.root, text), ("http://127.0.0.1:9901", "legacy"))
        self.refused()
        self.settings = replace(self.settings, api="http://127.0.0.1:9901", secret="legacy")
        self.assertEqual(self.hydrate().hydrated, {"一毛机场": 22})
        self.api.configs.assert_not_called()
        self.api.request.assert_called_once()

    def test_only_two_explicit_empty_strings_allow_host_settings(self):
        self.split_store()
        for key in BLANK:
            for value in (None, False, [], {}, " ", "stale", 0):
                with self.subTest(key=key, value=value):
                    self.runtime_fields({**BLANK, key: value})
                    self.refused()
            with self.subTest(missing=key):
                self.runtime_fields({k: v for k, v in BLANK.items() if k != key})
                self.refused()
            with self.subTest(duplicate=key):
                self.runtime_fields(prefix=f'"{key}": 1234\n')
                self.refused()
        for key, value in (("external-controller", HOST["external-controller"]),
                           ("secret", HOST["secret"]), ("mixed-port", str(PORT)),
                           ("mixed-port", PORT + 1), ("mixed-port", 65536)):
            with self.subTest(key=key, value=value):
                self.runtime_fields({**BLANK, key: value})
                self.refused()

    def test_other_transports_and_addresses_do_not_borrow_a_secret(self):
        self.split_store()
        for kind in ("tls", "unix", "pipe"):
            with self.subTest(kind=kind):
                self.runtime_fields({**BLANK, "external-controller-" + kind: "another-controller"})
                self.refused()
        for address in ("192.0.2.1:9090", "https://127.0.0.1:9090", "ftp://127.0.0.1:9090"):
            with self.subTest(address=address):
                self.runtime_fields({**BLANK, "external-controller": address})
                self.refused()

    def test_host_settings_require_enabled_endpoint_current_profile_and_matching_auth(self):
        self.split_store()
        for key in HOST:
            with self.subTest(missing=key):
                self.preferences({k: v for k, v in HOST.items() if k != key})
                self.refused()
        for key, values in (("external-controller", ("", "127.0.0.1:9901", "192.0.2.1:9090")),
                            ("secret", ("", "  ", "expired", None, 1234)),
                            ("mixed-port", (PORT + 1, str(PORT), float(PORT), True))):
            for value in values:
                with self.subTest(key=key, value=value):
                    self.preferences({**HOST, key: value})
                    self.refused()
        for profile in (AMAZON, None, str(MAIN), True):
            with self.subTest(profile=profile):
                self.preferences(profile=profile)
                self.refused()

    def test_api_mixed_port_and_authorization_checked_before_file_access(self):
        self.split_store()
        configs = [{}] + [{"mixed-port": v} for v in (None, PORT + 1, str(PORT), False, float(PORT))]
        for config in configs:
            with self.subTest(config=config):
                self.api.configs.return_value = config
                self.refused(configs=True)
        for code in (401, 403):
            with self.subTest(code=code):
                self.api.configs.side_effect = ControllerHTTPError(code)
                self.refused(configs=True)

    def test_auth_port_or_profile_changed_during_get_prevents_even_a_cache_link(self):
        self.split_store()
        for change in ({"secret": "rotated"}, {"external-controller": "127.0.0.1:9091"},
                       {"mixed-port": PORT + 1}, {"mixed-port": float(PORT)}, {"profile": AMAZON}):
            with self.subTest(change=change):
                self.preferences()
                self.api.reset_mock()

                def changed(*, timeout):
                    if "profile" in change:
                        self.preferences(profile=change["profile"])
                    else:
                        self.preferences({**HOST, **change})
                    return self.live

                self.api.provider_rows.side_effect = changed
                with patch.object(os, "link", wraps=os.link) as link:
                    result = self.hydrate(profile_id=MAIN)
                self.api.request.assert_not_called()
                link.assert_not_called()
                self.api.provider_rows.assert_called_once()
                self.assertTrue(result.failed)
                self.assertFalse(result.hydrated or result.sources)
                self.assertFalse(any(cache.exists() for cache in self.caches.values()))

    def test_rotation_during_first_put_stops_second_and_discards_counts(self):
        self.split_store()

        def rotate(*args, **kwargs):
            self.reload(*args, **kwargs)
            self.preferences(dict(HOST, secret="rotated"))

        self.api.request.side_effect = rotate
        result = self.hydrate(profile_id=MAIN)
        self.api.request.assert_called_once()
        self.assertTrue(result.failed)
        self.assertFalse(result.hydrated or result.already_loaded or result.sources)
        self.assertFalse(any(cache.exists() for cache in self.caches.values()))

    def test_hot_refresh_rechecks_api_and_reloads_only_the_lost_file(self):
        self.split_store()
        before = self.snapshot()
        guard = multi.HydrationGuard()

        def sync(**kwargs):
            return guard.check(self.settings, root=self.root, profile_id=MAIN, controller=lambda _: self.api,
                               **kwargs)

        self.assertEqual(sync().hydrated, COUNTS)
        self.api.reset_mock()
        self.assertIsNone(sync())
        self.api.configs.assert_not_called()
        self.live["AMAZON"]["proxies"] = []
        self.api.configs.return_value = {"mixed-port": PORT + 1}
        self.assertTrue(sync(force=True).failed)
        self.api.request.assert_not_called()
        self.assertFalse(guard.loaded)
        self.api.configs.return_value = {"mixed-port": PORT}
        result = sync(force=True)
        self.assertEqual(result.hydrated, {"AMAZON": 10})
        self.assertEqual(result.already_loaded, ("一毛机场",))
        self.api.request.assert_called_once()
        self.assertEqual(self.snapshot(), before)

    def test_rotated_credentials_recover_without_a_config_rewrite(self):
        self.split_store()
        guard = multi.HydrationGuard()

        def sync():
            return guard.check(self.settings, root=self.root, controller=lambda _: self.api, profile_id=MAIN)

        self.assertEqual(sync().hydrated, COUNTS)
        self.api.reset_mock()
        self.live["一毛机场"]["proxies"] = []
        self.preferences(dict(HOST, secret="rotated"))
        result = guard.check(self.settings, root=self.root, controller=lambda _: self.api,
                             profile_id=MAIN, force=True)
        self.assertTrue(result.failed)
        self.assertFalse(guard.status.sources)
        self.assertFalse(self.api.mock_calls)
        self.settings = replace(self.settings, secret="rotated")
        self.assertEqual(sync().hydrated, {"一毛机场": 22})
        self.api.request.assert_called_once()
        self.assertTrue(guard.loaded)

    def test_warm_priority_scope_rechecks_host_without_rewriting_yaml(self):
        self.split_store()
        self.runtime_fields({**BLANK, "proxies": self.config["proxies"]})
        self.addCleanup(resident_priority.clear_cache)

        def scope():
            return resident_priority.read_scope(self.root, self.settings, MAIN)

        before = self.runtime.read_bytes()
        self.preferences(dict(HOST, secret="old"))
        self.assertFalse(scope().revision)
        self.preferences()
        self.assertTrue(scope().revision)
        for fields, profile in ((dict(HOST, secret="rotated"), MAIN),
                                ({**HOST, "mixed-port": PORT + 1}, MAIN), (HOST, AMAZON)):
            with self.subTest(fields=tuple(fields), profile=profile):
                self.preferences(fields, profile)
                self.assertFalse(scope().revision)
                self.preferences()
                self.assertTrue(scope().revision)
        self.assertEqual(self.runtime.read_bytes(), before)
        self.assertFalse(self.api.mock_calls)

    def local_plan(self, explicit=False):
        # The separate "找回本地节点" path reads the user's original JS,
        # not a monitor marker. Only the disposable fixture is changed.
        self.preferences()
        self.original.write_text(
            'function main(config) { const p = config["proxy-providers"]; '
            'p["Lab"] = {type:"file", path:"./TokyoPrivate/wg.yaml"}; return config; }',
            encoding="utf-8")
        cache = self.root / "profiles" / "providers" / str(MAIN) / "proxies" / ("a" * 32)
        cache.parent.mkdir(parents=True)
        self.sources = {"Lab": self.root / "TokyoPrivate" / "wg.yaml"}
        self.caches = {"Lab": cache}
        self.live = {"Lab": {"vehicleType": "File", "proxies": []}}
        self.settings = setup.Settings(api="http://127.0.0.1:9090", secret=HOST["secret"])
        self.runtime = self.root / "config.yaml"
        self.running = {"proxy-providers": {"Lab": {"type": "file", "path": str(cache)}}}
        self.runtime_fields(HOST if explicit else BLANK)
        self.api = Mock()
        self.api.configs.return_value = {"mixed-port": PORT}
        self.api.provider_rows.return_value = self.live
        self.api.request.side_effect = self.reload
        self.api.proxies.return_value = {"TokyoLocalWG": {"provider-name": "Lab"}}
        self.enterContext(patch.object(local_provider, "Controller", return_value=self.api))
        return local_provider.resolve(self.settings, self.root)

    def test_local_recovery_rejects_unrelated_live_mixed_port_before_link(self):
        plan = self.local_plan()
        before = self.snapshot()
        self.api.configs.return_value = {"mixed-port": PORT + 1}
        with patch.object(os, "link", wraps=os.link) as link:
            try:
                with self.assertRaises(local_provider.Unavailable):
                    local_provider.reconnect(self.settings, plan, root=self.root)
            finally:
                self.api.request.assert_not_called()
                link.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_local_recovery_rechecks_credentials_after_file_query(self):
        plan = self.local_plan()

        def changed(*, timeout):
            self.preferences(dict(HOST, secret="rotated"))
            return self.live

        self.api.provider_rows.side_effect = changed
        with patch.object(os, "link", wraps=os.link) as link:
            with self.assertRaises(local_provider.Unavailable):
                local_provider.reconnect(self.settings, plan, root=self.root)
        self.api.request.assert_not_called()
        link.assert_not_called()

    def test_local_recovery_accepts_matching_host(self):
        plan = self.local_plan()
        before = self.snapshot()
        self.assertEqual(local_provider.reconnect(self.settings, plan, root=self.root), 1)
        self.api.request.assert_called_once()
        self.assertEqual(self.snapshot(), before)

    def test_local_recovery_preserves_explicit_controller_path(self):
        plan = self.local_plan(explicit=True)
        self.assertEqual(local_provider.reconnect(self.settings, plan, root=self.root), 1)
        self.api.configs.assert_not_called()
        self.api.request.assert_called_once()

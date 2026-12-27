"""FlClash 0.9.7 provider loading through public consumers of the accepted recipe."""
from copy import deepcopy
import hashlib
import json
import os
from unittest.mock import patch

import yaml

import classic_multisub as multi
import local_provider
import resident_priority
from source_priority import classic_scope, provider_key, snapshot_sources
from test_classic_resident import AMAZON, EXTRA, MAIN, ResidentFixture
import test_host_controller as host


class AcceptedProvider(ResidentFixture):
    # Share the disposable HostSettings and File vehicles, not the 0.9.6 test cases.
    preferences = host.HostController.preferences
    runtime_fields = host.HostController.runtime_fields

    def apply(self, ids, *, keep):
        self.assertFalse(keep)
        self.assertEqual(ids, (EXTRA, AMAZON))
        self.apply_pins(local=(EXTRA,), pins=(AMAZON,))
        return self.payload(MAIN)

    def install(self, *, stale=False, local=False):
        self.addCleanup(resident_priority.clear_cache)
        if local:
            host.HostController.local_plan(self)
        else:
            host.HostController.split_store(self)
        if not stale:
            self.runtime.unlink()
        self.accepted = self.root / "accepted.json"
        (self.root / "accepted").mkdir()
        self.config097 = {"mixed-port": host.PORT, "proxy-providers": self.running["proxy-providers"],
                          "proxies": self.config["proxies"]}
        self.publish("a" * 32)

    def publish(self, generation, profile=MAIN):
        # Emit the body before publishing its manifest, exactly as a new generation.
        data = yaml.safe_dump(self.config097, allow_unicode=True).encode("utf-8")
        self.body = self.root / "accepted" / f"{generation}.body"
        self.body.write_bytes(data)
        sid = self.association(profile)[1]
        self.manifest = {
            "version": 1, "outcome": "accepted",
            "body": {"generation": generation, "len": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                     "sections": [{"kind": "profile", "name": "", "offset": 0,
                                   "len": len(data), "whole": False}]},
            "settings": {"controller": {"address": host.HOST["external-controller"]}},
            "recipe": {"source": {"path": str(self.profile(profile))},
                       "script": str(self.root / "scripts" / f"{sid}.js"),
                       "providers": str(self.root / "profiles" / "providers" / str(profile))},
        }
        self.write_manifest(self.manifest)

    def write_manifest(self, doc):
        self.accepted.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    def sync(self, guard, profile=MAIN):
        return guard.check(self.settings, root=self.root, profile_id=profile, controller=lambda _: self.api)

    def refused(self):
        before = self.snapshot()
        self.api.reset_mock()
        with patch.object(os, "link", wraps=os.link) as link:
            result = self.hydrate(profile_id=MAIN)
        self.api.request.assert_not_called()
        link.assert_not_called()
        self.assertTrue(result.failed)
        self.assertFalse(result.sources or result.hydrated or result.already_loaded)
        self.assertNotIn(self.settings.secret, result.summary())
        self.assertEqual(self.snapshot(), before)

    def test_no_config_yaml_loads_files_and_attributes_inline_local_and_resident(self):
        self.install()
        self.assertFalse(self.runtime.exists())
        before = self.snapshot()
        result = self.hydrate(profile_id=MAIN)
        self.assertEqual(result.hydrated, host.COUNTS, result)
        self.assertEqual({s.profile_id: (s.count, s.expected) for s in result.sources},
                         {AMAZON: (10, 10), EXTRA: (22, 22)})
        self.assertCountEqual(self.hydrate(profile_id=MAIN).already_loaded, host.COUNTS)
        self.assertEqual(self.api.request.call_count, 2)
        self.assertTrue(self.api.configs.called)
        primary, resident = provider_key(MAIN, "default"), provider_key(AMAZON, "default")
        inline = self.config["proxies"][-1]
        data = {inline["name"]: {"type": inline["type"], "provider-name": ""}}
        expected = {inline["name"]: primary}
        for label, provider in self.live.items():
            node = provider["proxies"][0]
            data[node["name"]] = {"type": node["type"], "provider-name": label}
            expected[node["name"]] = resident if label == "AMAZON" else provider_key(MAIN, label)
        self.assertEqual(len(data), 3)
        scope = classic_scope(self.settings)
        self.assertEqual(snapshot_sources(data, data, (resident, primary), scope), expected)
        self.assertEqual(self.snapshot(), before)

    def test_stale_yaml_cannot_override_valid_accepted_body(self):
        self.install(stale=True)
        self.runtime_fields({"external-controller": "127.0.0.1:9900", "secret": "old", "mixed-port": 1234})
        before = self.snapshot()
        self.assertEqual(self.hydrate(profile_id=MAIN).hydrated, host.COUNTS)
        self.assertTrue(classic_scope(self.settings).revision)
        self.assertEqual(self.snapshot(), before)

    def test_hot_mixed_port_updates_guard_live_checks_and_file_priorities(self):
        self.install(stale=True)
        original = self.body.read_bytes()
        self.manifest["settings"]["general"] = {"mixedPort": host.PORT + 1}
        self.write_manifest(self.manifest)
        self.refused()
        self.preferences({**host.HOST, "mixed-port": host.PORT + 1})
        self.refused()
        self.api.configs.assert_called_once_with()
        self.api.configs.return_value = {"mixed-port": host.PORT + 1}
        result = self.hydrate(profile_id=MAIN)
        self.assertEqual(result.hydrated, host.COUNTS)
        self.assertTrue(classic_scope(self.settings).sources)
        self.assertEqual(self.body.read_bytes(), original)

    def test_stale_yaml_rewrite_during_get_does_not_cancel_or_rearm_the_batch(self):
        self.install(stale=True)
        guard = multi.HydrationGuard()

        def stale_rewrite(*, timeout):
            self.runtime.write_text("mode: rule\n", encoding="utf-8")
            return self.live

        self.api.provider_rows.side_effect = stale_rewrite
        self.assertEqual(self.sync(guard).hydrated, host.COUNTS)
        self.api.reset_mock()
        self.assertIsNone(self.sync(guard))
        self.assertFalse(self.api.mock_calls)

    def test_wrong_recipe_or_controller_never_falls_back_to_working_yaml(self):
        self.install(stale=True)
        for field, value in (("source", {"path": str(self.profile(EXTRA))}),
                             ("script", str(self.original)),
                             ("providers", str(self.root / "profiles" / "providers" / str(EXTRA))),
                             ("controller", {"address": "127.0.0.1:9900"})):
            with self.subTest(field=field):
                doc = deepcopy(self.manifest)
                doc["settings" if field == "controller" else "recipe"][field] = value
                self.write_manifest(doc)
                self.refused()
                scope = classic_scope(self.settings)
                self.assertFalse(scope and scope.sources)

    def test_corrupt_or_missing_body_never_reuses_a_warm_source_or_old_yaml(self):
        self.install(stale=True)
        self.assertTrue(classic_scope(self.settings).sources)
        # Valid YAML and unchanged length, but a different digest.
        raw = self.body.read_bytes()
        changed = raw.replace(b"example.invalid", b"another.invalid", 1)
        self.assertNotEqual(raw, changed)
        self.assertEqual(len(raw), len(changed))
        self.body.write_bytes(changed)
        self.refused()
        scope = classic_scope(self.settings)
        self.assertFalse(scope and scope.sources)
        self.body.unlink()
        self.refused()
        self.accepted.write_text("{", encoding="utf-8")
        self.refused()

    def test_mixed_port_and_rotated_credentials_block_writes(self):
        self.install()
        self.api.configs.return_value = {"mixed-port": host.PORT + 1}
        self.refused()
        self.api.configs.assert_called()
        self.api.configs.return_value = {"mixed-port": host.PORT}
        self.preferences(dict(host.HOST, secret="rotated"))
        self.refused()
        self.preferences()
        self.assertEqual(self.hydrate(profile_id=MAIN).hydrated, host.COUNTS)

    def test_body_cannot_supply_legacy_controller_fields_even_when_they_match(self):
        self.install(stale=True)
        for generation, fields in (("b", host.BLANK), ("c", host.HOST)):
            with self.subTest(generation=generation):
                self.config097.update(fields)
                self.publish(generation * 32)
                self.refused()
                scope = classic_scope(self.settings)
                self.assertFalse(scope and scope.sources)

    def test_new_generation_rearms_guard_and_replaces_warm_inline_evidence(self):
        self.install(stale=True)
        guard = multi.HydrationGuard()
        self.assertEqual(self.sync(guard).hydrated, host.COUNTS)
        self.assertIsNone(self.sync(guard))
        node = self.config["proxies"][-1]
        row = {"type": node["type"], "provider-name": ""}
        self.assertTrue(classic_scope(self.settings).is_inline(node["name"], row))
        self.config097["proxies"] = self.config097["proxies"][:-1]
        self.live["AMAZON"]["proxies"] = []
        self.publish("b" * 32)
        result = self.sync(guard)
        self.assertIsNotNone(result)
        self.assertEqual(result.hydrated, {"AMAZON": 10})
        self.assertEqual(result.already_loaded, ("一毛机场",))
        self.assertFalse(classic_scope(self.settings).is_inline(node["name"], row))
        self.assertEqual(self.api.request.call_count, 3)

    def test_main_switch_waits_for_matching_recipe_then_uses_new_owners_snapshot(self):
        self.install(stale=True)
        guard = multi.HydrationGuard()
        self.assertEqual(self.sync(guard).hydrated, host.COUNTS)
        old = self.scoped(MAIN)
        original = old.read_bytes()
        self.api.reset_mock()
        self.activate(EXTRA)
        # Preferences changed first. Neither the old accepted generation nor
        # the valid 0.9.6 YAML represents the newly selected main profile.
        pending = self.sync(guard, EXTRA)
        self.assertTrue(pending.failed)
        self.assertFalse(pending.hydrated or pending.sources)
        self.assertFalse(guard.status and guard.status.sources)
        self.api.request.assert_not_called()

        cache = self.root / "profiles" / "providers" / str(EXTRA) / "proxies" / ("c" * 32)
        self.sources = {"AMAZON": self.scoped(EXTRA)}
        self.caches = {"AMAZON": cache}
        self.live = {"AMAZON": {"vehicleType": "File", "proxies": []}}
        self.api.provider_rows.return_value = self.live
        self.config097["proxies"] = yaml.safe_load(self.profile(EXTRA).read_bytes())["proxies"]
        self.config097["proxy-providers"] = {"AMAZON": {"type": "file", "path": str(cache)}}
        self.publish("b" * 32, EXTRA)
        result = self.sync(guard, EXTRA)
        self.assertIsNotNone(result)
        self.assertEqual(result.hydrated, {"AMAZON": 10}, result)
        self.api.request.assert_called_once()
        self.assertEqual(guard.status.profile_id, EXTRA)
        self.assertEqual([s.profile_id for s in guard.status.sources], [AMAZON])
        scope = classic_scope(self.settings)
        node = self.live["AMAZON"]["proxies"][0]
        self.assertEqual(scope.profile, EXTRA)
        self.assertEqual(scope.resident("AMAZON", node["name"], node), AMAZON)
        self.assertEqual(old.read_bytes(), original)
        self.assertFalse(cache.exists())

    def test_generation_changed_during_get_stops_before_link(self):
        self.install()

        def changed(*, timeout):
            self.publish("b" * 32)
            return self.live

        self.api.provider_rows.side_effect = changed
        with patch.object(os, "link", wraps=os.link) as link:
            result = self.hydrate(profile_id=MAIN)
        self.api.provider_rows.assert_called_once()
        self.api.request.assert_not_called()
        link.assert_not_called()
        self.assertTrue(result.failed)
        self.assertFalse(result.sources or result.hydrated)

    def test_generation_changed_during_put_discards_counts_and_stops_batch(self):
        self.install()

        def changed(*args, **kwargs):
            self.reload(*args, **kwargs)
            self.publish("b" * 32)

        self.api.request.side_effect = changed
        result = self.hydrate(profile_id=MAIN)
        self.api.request.assert_called_once()
        self.assertTrue(result.failed)
        self.assertFalse(result.sources or result.hydrated)
        self.assertFalse(any(path.exists() for path in self.caches.values()))

    def test_local_file_recovery_uses_accepted_recipe_and_rechecks_api(self):
        self.install(local=True)
        before = self.snapshot()
        plan = local_provider.resolve(self.settings, self.root)
        self.api.configs.return_value = {"mixed-port": host.PORT + 1}
        with self.assertRaises(local_provider.Unavailable):
            local_provider.reconnect(self.settings, plan, root=self.root)
        self.api.request.assert_not_called()
        self.api.configs.return_value = {"mixed-port": host.PORT}
        self.assertEqual(local_provider.reconnect(self.settings, plan, root=self.root), 1)
        self.assertEqual(self.snapshot(), before)

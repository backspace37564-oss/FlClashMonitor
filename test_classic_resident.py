"""Cross-profile subscription checks using only disposable SQLite and YAML fixtures."""
from contextlib import closing
import sqlite3
from unittest.mock import Mock, patch
from urllib.parse import unquote

import yaml

import classic_multisub as multi
import flclash_setup as setup
import resident_sources
import test_classic_multisub as fixtures
from subscription_summary import read_subscriptions


MAIN, EXTRA, AMAZON = fixtures.MAIN, fixtures.EXTRA, fixtures.AMAZON
TEMPLATE = fixtures.TEMPLATE


class ResidentFixture(fixtures.ClassicStoreFixture):
    def activate(self, pid):
        prefs, config, _ = setup.read_preferences(self.root)
        config["currentProfileId"] = pid
        self.prefs.write_text(setup.encode_preferences(prefs, config), encoding="utf-8")
        return multi.inspect_classic_sources(self.root, pid)

    def plan(self, pid=MAIN, local=(), pins=(AMAZON,)):
        state = self.activate(pid)
        return state.make_plan(local, keep_private=False, resident_ids=pins)

    def apply_pins(self, pid=MAIN, local=(), pins=(AMAZON,), **kwargs):
        plan = self.plan(pid, local, pins)
        setup.change_override(self.root, TEMPLATE, multisub=plan, **kwargs)
        return multi.inspect_classic_sources(self.root, pid)

    def association(self, pid):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT extend_type, script_id FROM profiles WHERE id=?", (pid,)).fetchone()

    def wrapper(self, pid):
        mode, sid = self.association(pid)
        self.assertEqual(mode, "script")
        source = multi.read_script(self.root, sid)
        self.assertTrue(setup.managed_copy_unchanged(source))
        return source

    def payload(self, pid):
        source = self.wrapper(pid)
        payload = multi.extract_multisub_marker(source)
        multi.validate_mounts(self.root, payload, profile=pid)
        return payload

    def scoped(self, owner, pid=AMAZON):
        return self.providers / f"sub_{pid}_on_{owner}.yaml"

    def originals(self):
        return {p: p.read_bytes() for p in (self.original, self.profile(MAIN),
                                            self.profile(EXTRA), self.profile(AMAZON))}


class ResidentSources(ResidentFixture):
    def test_preview_and_preflight_do_not_install_or_write(self):
        before = self.snapshot()
        state = self.state()
        plan = state.make_plan((EXTRA,), resident_ids=(AMAZON,))
        self.assertEqual(plan.extra_profile_ids, (EXTRA, AMAZON))
        self.assertEqual(plan.resident.local, (EXTRA,))
        self.assertIn("AMAZON", plan.confirm_note)
        self.assertIn("一毛机场", plan.confirm_note)
        self.assertEqual(state.resident.pins, ())
        resident_sources.preflight(self.root, plan, MAIN)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(self.providers.exists())

    def test_pin_visible_across_switches_without_self_mount_or_profile_edits(self):
        originals = self.originals()
        self.apply_pins(local=(EXTRA,))
        for pid, local, mounted in ((MAIN, (EXTRA,), (EXTRA, AMAZON)), (EXTRA, (), (AMAZON,)),
                                    (AMAZON, (), ()), (EXTRA, (), (AMAZON,)), (MAIN, (EXTRA,), (EXTRA, AMAZON))):
            with self.subTest(profile=pid):
                state = self.activate(pid)
                self.assertEqual(state.resident.pins, (AMAZON,))
                self.assertEqual(state.resident.local, local)
                self.assertFalse(state.resident.pending)
                self.assertEqual(state.extra_profile_ids, mounted)
                plan = state.make_plan(local, resident_ids=(AMAZON,))
                self.assertEqual(plan.extra_profile_ids, mounted)
                if pid != AMAZON:
                    self.assertEqual(self.payload(pid)["snapshotOwner"], pid)
                    self.assertTrue(self.scoped(pid).is_file())
                    settings = setup.Settings(secret=setup.read_preferences(self.root)[2]["secret"])
                    summary = read_subscriptions(settings, self.root)
                    self.assertEqual([p.identity for p in summary.others if p.local], [AMAZON])
        payload = self.payload(AMAZON)
        self.assertTrue(payload["residentOnly"])
        self.assertEqual(payload["profileIds"], [])
        self.assertEqual(payload["providers"], {})
        self.assertEqual(payload["residentIds"], [AMAZON])
        self.assertFalse(self.scoped(AMAZON).exists())
        self.assertEqual(self.originals(), originals)

    def test_pin_refresh_from_other_main_keeps_independent_names_and_local_checks(self):
        # Only MAIN reserves 东京 33. Identical source bytes must produce different snapshots.
        source = self.profile(AMAZON)
        def update(size):
            nodes = fixtures.nodes(size)
            nodes[0]["name"] = "东京 33"
            source.write_bytes(yaml.safe_dump({"proxies": nodes}).encode())
        update(10)
        self.apply_pins(local=(EXTRA,))
        first, second = self.scoped(MAIN), self.scoped(EXTRA)
        self.assertNotEqual(first.read_bytes(), second.read_bytes())
        self.assertFalse(first.samefile(second))
        previous = (first.read_bytes(), second.read_bytes())
        update(12)
        originals = self.originals()
        self.assertTrue(self.activate(EXTRA).resident.pending)
        self.assertEqual((first.read_bytes(), second.read_bytes()), previous)
        self.apply_pins(EXTRA)
        for pid in (MAIN, EXTRA):
            state = self.activate(pid)
            self.assertFalse(state.resident.pending)
            self.assertEqual(state.resident.local, (EXTRA,) if pid == MAIN else ())
            names = [n["name"] for n in yaml.safe_load(self.scoped(pid).read_bytes())["proxies"]]
            self.assertEqual(len(set(names)), 12)
            self.assertEqual("东京 33" in names, pid == EXTRA)
        self.assertEqual(self.originals(), originals)

    def test_cancel_restores_auto_installed_recipient_original_script(self):
        sid = fixtures.ORIGINAL + 8
        custom = self.root / "scripts" / f"{sid}.js"
        raw = b"function main(config) { return config; }\r\n"
        custom.write_bytes(raw)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO scripts VALUES(?,?,?)", (sid, "原有配置", 321))
            db.execute("UPDATE profiles SET extend_type='script',script_id=? WHERE id=?", (sid, EXTRA))
        self.apply_pins(local=(EXTRA,))
        self.assertIn("residentOnly", self.payload(EXTRA))
        self.assertIn("monitorPrevious", self.wrapper(EXTRA))
        state = self.apply_pins(local=(EXTRA,), pins=())
        self.assertEqual(state.extra_profile_ids, (EXTRA,))
        self.assertEqual(state.resident.pins, ())
        self.assertEqual(self.association(EXTRA), ("script", sid))
        self.assertEqual(custom.read_bytes(), raw)
        self.assertFalse(self.scoped(EXTRA).exists() or self.scoped(MAIN).exists())
        self.assertTrue(self.scoped(MAIN, EXTRA).exists())
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(self.association(MAIN), ("script", fixtures.ORIGINAL))

    def test_refresh_only_from_second_then_unpin_restores_second_association(self):
        original = self.association(EXTRA)
        self.apply_pins()
        self.assertTrue(self.payload(EXTRA).get("residentOnly"))
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": fixtures.nodes(11)}).encode())
        state = self.activate(EXTRA)
        self.assertTrue(state.resident.pending)
        # Replicate the editor with no checkbox changes, only the pending refresh.
        plan = state.make_plan(state.resident.local, keep_private=state.keep_private,
                               flatten_private=bool(state.private_count), resident_ids=state.resident.pins)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(len(yaml.safe_load(self.scoped(EXTRA).read_bytes())["proxies"]), 11)
        self.apply_pins(pins=())
        self.assertEqual(self.association(EXTRA), original,
                         "仅确认刷新不应丢失常驻自动安装标记，取消后应恢复原关联")

    def test_unpin_cannot_silently_reappear_when_missing_recipient_returns(self):
        self.apply_pins()
        path = self.profile(EXTRA)
        original = path.read_bytes()
        path.write_bytes(b"temporarily unavailable")
        before = self.snapshot()
        try:
            state = self.apply_pins(pins=())
        except ValueError:
            # A visible refusal must be atomic and leave the existing pin intact.
            self.assertEqual(self.snapshot(), before)
            return
        finally:
            path.write_bytes(original)
        if state.resident.pending:
            # An explicit pending change is not a successful cancellation.
            self.assertTrue(self.activate(MAIN).resident.pending)
        else:
            self.assertEqual(state.resident.pins, ())
            self.assertEqual(self.activate(MAIN).resident.pins, (),
                             "已显示取消成功，但恢复另一主配置的 YAML 后常驻又出现")
            self.assertEqual(self.activate(EXTRA).extra_profile_ids, ())

    def test_install_from_amazon_on_schema_23_does_not_mount_itself(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=23")
        originals = self.originals()
        state = self.apply_pins(AMAZON)
        self.assertEqual(state.extra_profile_ids, ())
        self.assertEqual(state.resident.pins, (AMAZON,))
        self.assertFalse(self.scoped(AMAZON).exists())
        for pid in (MAIN, EXTRA):
            self.assertEqual(self.activate(pid).extra_profile_ids, (AMAZON,))
            self.assertTrue(self.scoped(pid).is_file())
        self.apply_pins(AMAZON, pins=())
        self.assertEqual(self.association(MAIN), ("script", fixtures.ORIGINAL))
        self.assertEqual(self.association(EXTRA), ("standard", None))
        self.assertEqual(self.originals(), originals)

    def test_legacy_snapshot_still_owned_by_excluded_recipient_is_not_overwritten(self):
        self.activate(EXTRA)
        local = multi.inspect_classic_sources(self.root, EXTRA).make_plan((AMAZON,), keep_private=False)
        setup.change_override(self.root, TEMPLATE, multisub=local)
        old = self.provider(AMAZON)
        original = old.read_bytes()
        wrapper = self.wrapper(EXTRA)
        self.profile(EXTRA).write_bytes(b"unavailable")
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": fixtures.nodes(13)}).encode())
        plan = self.plan()
        self.assertIn("一毛机场", plan.confirm_note)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(old.read_bytes(), original)
        self.assertEqual(self.wrapper(EXTRA), wrapper)
        self.assertEqual(len(yaml.safe_load(self.scoped(MAIN).read_bytes())["proxies"]), 13)
        self.apply_pins(pins=())
        self.assertEqual(old.read_bytes(), original)

    def test_manual_amazon_mount_survives_pin_cancel_and_old_snapshot_migration(self):
        self.apply((AMAZON,), keep=False)
        old = self.provider(AMAZON)
        original = old.read_bytes()
        self.assertNotIn("snapshotOwner", self.payload(MAIN))
        self.assertEqual(self.state().resident.local, (AMAZON,))
        self.apply_pins(local=(AMAZON,))
        self.assertEqual(self.payload(MAIN)["profileIds"], [AMAZON])
        self.assertEqual(len(self.payload(MAIN)["providers"]), 1)
        if old.exists():
            self.assertEqual(old.read_bytes(), original)
        self.apply_pins(local=(AMAZON,), pins=())
        self.assertEqual(self.state().extra_profile_ids, (AMAZON,))
        self.assertEqual(self.state().resident.local, (AMAZON,))
        self.assertEqual(self.association(EXTRA), ("standard", None))
        self.assertTrue(self.scoped(MAIN).exists())
        self.assertFalse(self.scoped(EXTRA).exists())

    def test_existing_recipient_manual_mount_and_selection_backup_survive(self):
        self.activate(EXTRA)
        group = sorted(setup._selection_targets(TEMPLATE))[0]
        state = setup.check_current_profile(self.root)
        snapshot = setup.SelectionSnapshot(state, setup._profile_stamp(self.root, EXTRA),
                                           {group: "东京 1"}, {group: None})
        local = multi.inspect_classic_sources(self.root, EXTRA).make_plan((AMAZON,), keep_private=False)
        setup.change_override(self.root, TEMPLATE, multisub=local, selections=snapshot)
        association = self.association(EXTRA)
        records, backup = setup._previous_selections(self.root, EXTRA, association[1], self.wrapper(EXTRA))
        self.assertIn(group, records)
        raw = backup.read_bytes()
        for pins in ((AMAZON,), ()):
            self.apply_pins(pins=pins)
            self.assertEqual(self.association(EXTRA), association)
            self.assertEqual(self.activate(EXTRA).resident.local, (AMAZON,))
            self.assertEqual(self.payload(EXTRA)["profileIds"], [AMAZON])
            self.assertEqual(setup._previous_selections(self.root, EXTRA, association[1], self.wrapper(EXTRA)),
                             (records, backup))
            self.assertEqual(backup.read_bytes(), raw)
        setup.change_override(self.root, "", restore=True)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(setup._read_selections(db, EXTRA), {})
        self.assertFalse(backup.exists())

    def test_stale_confirmation_and_foreign_recipient_file_do_not_overwrite(self):
        plan = self.plan()
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": fixtures.nodes(4)}).encode())
        before = self.snapshot()
        with self.assertRaises(ValueError):
            resident_sources.preflight(self.root, plan, MAIN)
        with self.assertRaises(ValueError):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)
        plan = self.plan()
        self.providers.mkdir(exist_ok=True)
        self.scoped(EXTRA).write_bytes(b"unrelated file")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)

    def test_active_script_write_failure_rolls_back_recipient_and_both_snapshots(self):
        self.apply_pins(local=(EXTRA,))
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": fixtures.nodes(12)}).encode())
        plan = self.plan(local=(EXTRA,))
        active = self.root / "scripts" / f"{self.association(MAIN)[1]}.js"
        previous = self.wrapper(EXTRA)
        before = self.snapshot()
        write = setup.write_atomic
        def fail(path, value, **kwargs):
            if path == active:
                self.assertNotEqual(self.wrapper(EXTRA), previous)
                raise PermissionError("fixture refused active script")
            write(path, value, **kwargs)
        with patch.object(setup, "write_atomic", fail), self.assertRaisesRegex(PermissionError, "fixture refused"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.state().resident.pending)

    def test_reject_other_owners_snapshot_and_hydrate_each_recipient(self):
        self.apply_pins()
        with self.assertRaises(ValueError):
            multi.validate_mounts(self.root, self.payload(MAIN), profile=EXTRA)
        settings = setup.Settings(secret=setup.read_preferences(self.root)[2]["secret"])
        guard = multi.HydrationGuard()
        for pid in (MAIN, EXTRA, AMAZON, MAIN):
            self.activate(pid)
            cache = self.root / "profiles" / "providers" / str(pid) / "proxies" / ("a" * 32)
            providers = {} if pid == AMAZON else {"AMAZON": {"type": "file", "path": str(cache)}}
            runtime = {"secret": settings.secret, "external-controller": "127.0.0.1:9090",
                       "proxy-providers": providers}
            (self.root / "config.yaml").write_bytes(yaml.safe_dump(runtime).encode())
            api = Mock()
            live = {"AMAZON": {"vehicleType": "File", "proxies": []}}
            api.provider_rows.return_value = live
            def reload_file(method, path, *, timeout):
                self.assertEqual((method, unquote(path)), ("PUT", "/providers/proxies/AMAZON"))
                self.assertTrue(cache.samefile(self.scoped(pid)))
                live["AMAZON"]["proxies"] = yaml.safe_load(cache.read_bytes())["proxies"]
            api.request.side_effect = reload_file
            result = guard.check(settings, root=self.root, controller=lambda _: api, snapshot={})
            if pid == AMAZON:
                self.assertIsNone(guard.status)
                self.assertEqual(api.mock_calls, [])
            else:
                self.assertEqual(result.hydrated, {"AMAZON": 10}, result)
                self.assertEqual(guard.status.sources[0].expected, 10)
                self.assertFalse(cache.exists())

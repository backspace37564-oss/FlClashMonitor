"""Atomicity and ownership contracts for multi-profile changes (no core, UI or network)."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import yaml

import classic_multisub as multi
import flclash_setup as setup
import resident_sources as resident
from test_classic_multisub import AMAZON, EXTRA, MAIN, TEMPLATE, ClassicStoreFixture, nodes


class Transaction(ClassicStoreFixture):
    def plan(self, pins=(AMAZON,), local=(EXTRA,)):
        return self.state().make_plan(local, keep_private=False, flatten_private=True, resident_ids=pins)

    def commit(self, plan):
        resident.preflight(self.root, plan, MAIN)
        setup.change_override(self.root, TEMPLATE, multisub=plan)

    def entry(self, pid):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT extend_type,script_id FROM profiles WHERE id=?", (pid,)).fetchone()

    def read(self, pid):
        sid = self.entry(pid)[1]
        text = multi.read_script(self.root, sid)
        self.assertTrue(setup.managed_copy_unchanged(text))
        payload = multi.extract_multisub_marker(text)
        multi.validate_mounts(self.root, payload, profile=pid)
        return payload

    def test_rollback_all_flclash_writes_on_database_commit_failure(self):
        connect = sqlite3.connect
        class RefuseCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("commit failed")
        def open_database(*args, **kwargs):
            if "mode=rw" in str(args[0]):
                kwargs["factory"] = RefuseCommit
            return connect(*args, **kwargs)

        def reject(p):
            before = self.snapshot()
            with patch.object(sqlite3, "connect", open_database), self.assertRaisesRegex(sqlite3.OperationalError, "commit failed"):
                self.commit(p)
            self.assertEqual(self.snapshot(), before)

        reject(self.plan())
        self.commit(self.plan())
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": nodes(12)}).encode())
        reject(self.plan())
        reject(self.plan(pins=()))

    def test_changing_a_local_checkbox_does_not_publish_other_profiles(self):
        self.commit(self.plan())
        self.assertFalse(self.state().resident.pending)
        copy = multi._provider_file(self.root, AMAZON, EXTRA)
        script = self.root / "scripts" / f"{self.entry(EXTRA)[1]}.js"
        before = [(f.read_bytes(), f.stat().st_mtime_ns) for f in (copy, script)]
        plan = self.plan(local=())
        self.assertIn("仅更新当前主配置", plan.confirm_note)
        with patch.object(resident.Batch, "_write", side_effect=AssertionError("rewrote sibling")):
            self.commit(plan)
        self.assertEqual(before, [(f.read_bytes(), f.stat().st_mtime_ns) for f in (copy, script)])
        self.assertEqual(self.read(MAIN)["profileIds"], [AMAZON])

    def test_missing_snapshot_requires_resync_without_changing_pin(self):
        self.commit(self.plan())
        file = multi._provider_file(self.root, AMAZON, EXTRA)
        blob = file.read_bytes()
        file.unlink()
        self.assertTrue(self.state().resident.pending)
        self.commit(self.plan())
        self.assertEqual(file.read_bytes(), blob)
        self.assertFalse(self.state().resident.pending)

    def test_changed_plan_cannot_bypass_preview(self):
        from dataclasses import replace
        altered = replace(self.plan(), extra_profile_ids=(EXTRA,))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "预览不一致"):
            resident.preflight(self.root, altered, MAIN)
        with self.assertRaisesRegex(ValueError, "预览不一致"):
            setup.change_override(self.root, TEMPLATE, multisub=altered)
        self.assertEqual(self.snapshot(), before)

    def test_stale_preview_after_secondary_edit_aborts_without_touching_any_profile(self):
        self.commit(self.plan())
        plan = self.plan(pins=())
        other = self.root / "scripts" / f"{self.entry(EXTRA)[1]}.js"
        other.write_bytes(other.read_bytes() + b"\n// manual edit")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "已变化"):
            resident.preflight(self.root, plan, MAIN)
        with self.assertRaisesRegex(ValueError, "已变化"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)

    def test_mutation_between_preview_and_commit_in_an_unselected_main_is_caught(self):
        plan = self.plan(local=())
        resident.preflight(self.root, plan, MAIN)
        self.profile(EXTRA).write_bytes(yaml.safe_dump({"proxies": nodes(2)}).encode())
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "已变化"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)

    def test_owner_is_part_of_file_identity_and_not_just_the_directory(self):
        self.commit(self.plan())
        main, other = self.read(MAIN), self.read(EXTRA)
        with self.assertRaises(ValueError):
            multi.validate_mounts(self.root, main, profile=EXTRA)
        first = multi._provider_file(self.root, AMAZON, MAIN)
        second = multi._provider_file(self.root, AMAZON, EXTRA)
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_file() and second.is_file())
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, MAIN), 10)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 10)
        self.assertEqual(other["profileIds"], [AMAZON])
        self.assertEqual(main["localIds"], [EXTRA])
        second.write_bytes(first.read_bytes())
        self.assertIsNone(multi._snapshot_count(self.root, AMAZON, EXTRA))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "不属于|已被外部修改"):
            self.commit(self.plan())
        self.assertEqual(self.snapshot(), before)

    def test_explicit_override_edit_survives_unpin_and_third_party_data_is_intact(self):
        original = {pid: self.profile(pid).read_bytes() for pid in (MAIN, EXTRA, AMAZON)}
        self.commit(self.plan())
        before = self.entry(EXTRA)
        raw = json.loads(self.prefs.read_text())
        config = json.loads(raw["flutter.config"])
        def focus(profile):
            raw["flutter.config"] = json.dumps(dict(config, currentProfileId=profile))
            self.prefs.write_text(json.dumps(raw))
        focus(EXTRA)
        setup.change_override(self.root, TEMPLATE + "\n// explicit personal rule")
        focus(MAIN)
        self.commit(self.plan(pins=()))
        self.assertEqual(self.entry(EXTRA), before)
        self.assertIn("explicit personal rule", multi.read_script(self.root, before[1]))
        self.assertNotIn("residentOnly", self.read(EXTRA))
        self.assertEqual(self.read(EXTRA)["profileIds"], [])
        self.assertEqual(self.read(MAIN)["profileIds"], [EXTRA])
        self.assertFalse(multi._provider_file(self.root, AMAZON, EXTRA).exists())
        self.assertFalse(multi._provider_file(self.root, AMAZON, MAIN).exists())
        self.assertEqual(original, {i:self.profile(i).read_bytes() for i in original})

    def test_profile_keys_never_pass_through_js_numbers(self):
        self.commit(self.plan())
        self.assertEqual(float(MAIN), float(EXTRA))
        self.assertEqual(self.read(MAIN)["profileIds"], [EXTRA, AMAZON])
        self.assertEqual(self.read(EXTRA)["localIds"], [])
        self.assertEqual(self.read(AMAZON)["profileIds"], [])
        self.assertTrue(self.read(AMAZON)["residentOnly"])
        self.assertFalse(self.state().resident.pending)
        self.assertEqual(self.state().resident.pins, (AMAZON,))


class OrdinaryMounts(ClassicStoreFixture):
    """Two independent mains may select the same local source without pinning it."""
    def focus(self, owner):
        prefs, config, _ = setup.read_preferences(self.root)
        config["currentProfileId"] = owner
        self.prefs.write_text(setup.encode_preferences(prefs, config), encoding="utf-8")
        return multi.inspect_classic_sources(self.root, owner)

    def attach(self, owner, ids=(AMAZON,)):
        plan = self.focus(owner).make_plan(ids, keep_private=False)
        self.assertIsNone(plan.resident)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        source = self.source()
        self.assertTrue(setup.managed_copy_unchanged(source))
        payload = multi.extract_multisub_marker(source)
        multi.validate_mounts(self.root, payload, profile=owner)
        self.assertEqual(payload["profileIds"], list(ids))
        self.assertNotIn("residentIds", payload)
        return payload

    def update(self, count):
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": nodes(count)}).encode())

    def test_ordinary_refresh_and_restore_are_isolated_in_both_directions(self):
        self.assertNotIn("snapshotOwner", self.attach(MAIN))
        legacy = self.provider(AMAZON)
        first = legacy.read_bytes()
        self.assertEqual(self.attach(EXTRA)["snapshotOwner"], EXTRA)
        second = multi._provider_file(self.root, AMAZON, EXTRA)
        self.assertFalse(legacy.samefile(second))
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 10)
        self.update(14)
        self.attach(EXTRA)
        self.assertEqual(legacy.read_bytes(), first)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 14)
        saved = second.read_bytes()
        self.update(15)
        self.assertEqual(self.attach(MAIN)["snapshotOwner"], MAIN)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, MAIN), 15)
        self.assertEqual(second.read_bytes(), saved)
        setup.change_override(self.root, "", restore=True)
        self.assertFalse(multi._provider_file(self.root, AMAZON, MAIN).exists())
        self.assertEqual(second.read_bytes(), saved)
        # With the other main gone, the survivor keeps its established path.
        self.assertEqual(self.attach(EXTRA)["snapshotOwner"], EXTRA)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 15)
        setup.change_override(self.root, "", restore=True)
        self.assertFalse(second.exists() or legacy.exists())

    def test_preexisting_shared_snapshot_splits_only_on_confirmed_refresh(self):
        # Seed the old layout directly: two intact wrappers point at one file.
        payload = self.attach(MAIN)
        original = self.provider(AMAZON).read_bytes()
        first_script = self.source()
        linked = setup.merged_script(EXTRA, "standard", None, "",
                                     multi.inject_multisub_marker(TEMPLATE, payload))
        (self.root / "scripts" / "101.js").write_bytes(linked.encode())
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO scripts VALUES(101,?,1)", (setup.LABEL,))
            db.execute("UPDATE profiles SET extend_type='script',script_id=101 WHERE id=?", (EXTRA,))
        self.update(13)
        self.assertEqual(self.focus(EXTRA).extra_profile_ids, (AMAZON,))
        self.assertFalse(multi._provider_file(self.root, AMAZON, EXTRA).exists())
        self.assertEqual(self.attach(EXTRA)["snapshotOwner"], EXTRA)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 13)
        self.focus(MAIN)
        self.assertEqual(self.source(), first_script)
        self.assertEqual(self.provider(AMAZON).read_bytes(), original)

    def test_owner_specific_name_collision_and_mixed_selection_cleanup(self):
        incoming = [dict(nodes(1)[0], name="东京 33")]
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": incoming}).encode())
        self.attach(MAIN)
        legacy = self.provider(AMAZON)
        before = legacy.read_bytes()
        self.assertNotEqual(yaml.safe_load(before)["proxies"][0]["name"], "东京 33")
        self.attach(EXTRA)
        other = multi._provider_file(self.root, AMAZON, EXTRA)
        self.assertEqual(yaml.safe_load(other.read_bytes())["proxies"][0]["name"], "东京 33")
        self.attach(EXTRA, (AMAZON, MAIN))
        remaining = multi._provider_file(self.root, MAIN, EXTRA)
        self.assertTrue(other.exists() and remaining.exists())
        self.attach(EXTRA, (MAIN,))
        self.assertTrue(remaining.exists())
        self.assertFalse(other.exists())
        self.assertEqual(legacy.read_bytes(), before)

    def test_conflicting_scoped_destination_cannot_be_overwritten(self):
        self.attach(MAIN)
        target = multi._provider_file(self.root, AMAZON, EXTRA)
        target.write_bytes(self.provider(AMAZON).read_bytes())  # valid bytes, wrong owner
        plan = self.focus(EXTRA).make_plan((AMAZON,))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "不属于|外部修改"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)

    def test_database_failure_after_split_restores_all_files(self):
        self.attach(MAIN)
        self.update(14)
        plan = self.focus(EXTRA).make_plan((AMAZON,))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(f"""CREATE TRIGGER refuse_link BEFORE UPDATE OF script_id ON profiles
                           WHEN OLD.id={EXTRA} BEGIN SELECT RAISE(ABORT, 'refuse link'); END""")
        before = self.snapshot()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "refuse link"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)


class CommitBoundary(unittest.TestCase):
    def test_every_batch_checked_before_and_after_the_sqlite_commit(self):
        import tempfile
        from pathlib import Path
        from app_rules import FileBatch

        for phase in ("before", "after", "after_error"):
            for changed in range(3):
                with self.subTest(phase=phase, changed=changed), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    paths = (root / "scripts" / "11.js", multi._provider_file(root, EXTRA), root / "apps.json")
                    batches = (resident.Batch(root), multi.ProviderBatch(root), FileBatch())
                    target = paths[changed]

                    class Connection(sqlite3.Connection):
                        def commit(self):
                            super().commit()
                            if phase == "after":
                                target.write_bytes(b"external")
                            elif phase == "after_error":
                                raise sqlite3.OperationalError("cleanup failed")

                    with closing(sqlite3.connect(root / "profiles.sqlite", factory=Connection)) as db:
                        db.execute("CREATE TABLE state (id INTEGER)")
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("INSERT INTO state VALUES (1)")
                        for batch, path in zip(batches, paths):
                            batch.write(path, None, b"ours")
                        if phase == "before":
                            target.write_bytes(b"external")
                            with self.assertRaises(OSError):
                                resident.commit_checked(db, *batches)
                            db.rollback()
                            for index, batch in enumerate(batches):
                                self.assertEqual(batch.undo(), index != changed)
                            self.assertEqual(db.execute("SELECT * FROM state").fetchall(), [])
                            self.assertTrue(all(not p.exists() for p in paths if p != target))
                        else:
                            with self.assertRaises(resident.CommitConflict) as raised:
                                resident.commit_checked(db, *batches)
                            self.assertIs(raised.exception.committed, True if phase == "after" else None)
                            self.assertEqual(db.execute("SELECT * FROM state").fetchall(), [(1,)])
                            self.assertTrue(all(p.exists() for p in paths))
                        self.assertEqual(target.read_bytes(), b"ours" if phase == "after_error" else b"external")

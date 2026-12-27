"""FlClash main-script and preference publication under storage interruptions."""
import json
import sqlite3
from unittest.mock import patch

import app_routes
import flclash_setup as setup
from test_classic_multisub import AMAZON, EXTRA, MAIN, TEMPLATE, ClassicStoreFixture


class OverrideCommit(ClassicStoreFixture):
    def plan(self, extra=()):
        return self.state().make_plan(extra, keep_private=False, flatten_private=True)

    def fail_after(self, target):
        write = setup.write_atomic
        writes = []

        def publish(path, value, **kwargs):
            write(path, value, **kwargs)
            if not writes and target(path):
                writes.append(path)
                raise PermissionError("cleanup after replace")

        self.enterContext(patch.object(setup, "write_atomic", publish))
        return writes

    def test_first_install_late_script_error_leaves_no_orphan(self):
        before = self.snapshot()
        writes = self.fail_after(lambda p: p.suffix == ".js")
        with self.assertRaisesRegex(PermissionError, "cleanup after replace"):
            setup.change_override(self.root, TEMPLATE, multisub=self.plan((AMAZON,)))
        self.assertEqual(len(writes), 1)
        self.assertEqual(set(self.snapshot()), set(before))
        self.assertEqual(self.snapshot(), before)

    def test_existing_override_restored_after_late_script_error(self):
        self.apply((EXTRA,))
        path = self.root / "scripts" / f"{setup.check_current_profile(self.root)[2]}.js"
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes().replace(b"\n", b"\r\n"))
        before = self.snapshot()
        writes = self.fail_after(lambda p: p == path)
        with self.assertRaisesRegex(PermissionError, "cleanup after replace"):
            setup.change_override(self.root, TEMPLATE, multisub=self.plan((AMAZON,)))
        self.assertEqual(writes, [path])
        self.assertTrue(self.snapshot() == before, "original override bytes were not restored")

    def test_initial_preferences_restored_when_replace_reports_late_error(self):
        before = self.snapshot()
        writes = self.fail_after(lambda p: p == self.prefs)
        with self.assertRaisesRegex(PermissionError, "cleanup after replace"):
            setup.change_override(self.root, TEMPLATE, multisub=self.plan((AMAZON,)))
        self.assertEqual(writes, [self.prefs])
        self.assertTrue(self.snapshot() == before, "preferences survived rollback")

    def test_detach_restores_preferences_after_late_error(self):
        self.apply((EXTRA,))
        before = self.snapshot()
        writes = self.fail_after(lambda p: p == self.prefs)

        def detach(root, db, profile, props, source):
            props["find-process-mode"] = "off"
            return True

        with patch.object(app_routes, "detach_recognition", detach), self.assertRaisesRegex(
                PermissionError, "cleanup after replace"):
            setup.change_override(self.root, "", restore=True)
        self.assertEqual(writes, [self.prefs])
        self.assertTrue(self.snapshot() == before, "failed detach wrote preferences")

    def test_failed_commit_preserves_newer_external_edits(self):
        self.apply((EXTRA,))
        current = setup.check_current_profile(self.root)
        script = self.root / "scripts" / f"{current[2]}.js"
        prefs = self.prefs
        before = prefs.read_bytes()
        saved = json.loads(before)
        config = json.loads(saved["flutter.config"])
        config["patchClashConfig"]["secret"] = ""
        saved["flutter.config"] = json.dumps(config)
        prefs.write_text(json.dumps(saved), encoding="utf-8")
        changed = dict(saved, externalEdit=True)
        external = json.dumps(changed).encode()
        connect = sqlite3.connect

        class Interrupted(sqlite3.Connection):
            def commit(self):
                script.write_bytes(b"// retained manual edit")
                prefs.write_bytes(external)
                raise sqlite3.OperationalError("commit interrupted")

        def open_db(*args, **kwargs):
            if "mode=rw" in str(args[0]):
                kwargs["factory"] = Interrupted
            return connect(*args, **kwargs)

        with patch.object(sqlite3, "connect", open_db), self.assertRaisesRegex(
                setup.SetupError, "未能完整还原"):
            setup.change_override(self.root, TEMPLATE, multisub=self.plan((AMAZON,)))
        self.assertEqual(script.read_bytes(), b"// retained manual edit")
        self.assertTrue(prefs.read_bytes() == external)
        self.assertEqual(setup.read_preferences(self.root)[1]["currentProfileId"], MAIN)

    def test_manual_edit_between_preflight_and_publish_is_never_overwritten(self):
        before = self.snapshot()
        write = setup.write_atomic
        external = self.prefs.read_bytes() + b"\r\n"
        injected = []

        def edit(path, value, **kwargs):
            if path == self.prefs and not injected:
                injected.append(True)
                path.write_bytes(external)
            write(path, value, **kwargs)

        with patch.object(setup, "write_atomic", edit), self.assertRaises((OSError, setup.SetupError)):
            setup.change_override(self.root, TEMPLATE, multisub=self.plan((AMAZON,)))
        before[self.prefs.relative_to(self.root)] = external
        self.assertTrue(injected)
        self.assertTrue(self.snapshot() == before, "preference race replaced the external edit")

    def test_restore_refuses_client_switch_before_stop_and_at_write(self):
        plan = self.state().make_plan((), keep_private=False, resident_ids=(AMAZON,))
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        preview = self.state()
        self.assertEqual(setup.check_current_profile(
            self.root, restore=True, restore_preview=preview)[0], MAIN)
        prefs, config, _ = setup.read_preferences(self.root)
        config["currentProfileId"] = EXTRA
        self.prefs.write_text(setup.encode_preferences(prefs, config), encoding="utf-8")
        other = setup.check_current_profile(self.root, restore=True)
        self.assertEqual(other[0], EXTRA)
        before = self.snapshot()
        with self.assertRaisesRegex(setup.SetupError, "已变化"):
            setup.check_current_profile(self.root, restore=True, restore_preview=preview)
        with self.assertRaisesRegex(setup.SetupError, "已变化"):
            setup.change_override(self.root, "", restore=True, expected_profile=other, restore_preview=preview)
        self.assertTrue(self.snapshot() == before)

    def test_restore_rechecks_script_content_even_if_database_link_did_not_change(self):
        self.apply((EXTRA,))
        preview = self.state()
        checked = setup.check_current_profile(self.root, restore=True, restore_preview=preview)
        self.apply((AMAZON,))
        self.assertEqual(checked, setup.check_current_profile(self.root, restore=True))
        before = self.snapshot()
        with self.assertRaisesRegex(setup.SetupError, "已变化"):
            setup.change_override(self.root, "", restore=True, expected_profile=checked, restore_preview=preview)
        self.assertTrue(self.snapshot() == before)

    def test_restore_is_unaffected_by_unrelated_subscription_refresh(self):
        self.apply((AMAZON,))
        preview = self.state()
        with self.profile(EXTRA).open("ab") as stream:
            stream.write(b"\n# refreshed\n")
        checked = setup.check_current_profile(self.root, restore=True, restore_preview=preview)
        setup.change_override(self.root, "", restore=True, expected_profile=checked, restore_preview=preview)
        self.assertFalse(self.state().managed)

    def test_restore_cannot_silently_discard_new_base_script(self):
        self.apply((AMAZON,))
        preview = self.state()
        with self.original.open("ab") as stream:
            stream.write(b"\n// changed\n")
        with self.assertRaisesRegex(setup.SetupError, "已变化"):
            setup.check_current_profile(self.root, restore=True, restore_preview=preview)

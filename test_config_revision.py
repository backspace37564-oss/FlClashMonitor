"""Offline regression tests using only disposable configuration files."""

from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import config_store as store
from config_store import (ConfigConflictError, config_revision, install_backup,
                          read_config_snapshot, write_config_json)
from monitor import Settings


class ConfigRevisionTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.json"
        self.backup = self.path.with_suffix(".backup.json")

    def test_first_use_noop_and_deletion_are_distinct_from_a_read_failure(self):
        defaults, missing = read_config_snapshot(self.path)
        self.assertEqual(defaults, Settings())
        self.assertFalse(missing.exists)
        saved = write_config_json(self.path, defaults, expected=missing)
        self.assertTrue(saved.exists)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unnecessary read")):
            self.assertIs(config_revision(self.path, cached=saved), saved)
        with patch("os.open", side_effect=PermissionError):
            self.assertEqual(write_config_json(self.path, defaults, expected=saved), saved)
            self.assertEqual(write_config_json(self.path, defaults), saved)
        for stale in (None, missing):
            with self.assertRaises(ConfigConflictError):
                write_config_json(self.path, defaults, expected=stale)
        self.assertFalse(self.backup.exists())
        self.path.unlink()
        self.assertEqual(config_revision(self.path, cached=saved), missing)
        with self.assertRaises(ConfigConflictError):
            write_config_json(self.path, defaults, expected=saved)
        self.assertFalse(self.path.exists())
        self.assertEqual(write_config_json(self.path, defaults, expected=None), saved)

    def test_stale_monitor_cannot_reenable_three_groups_or_rotate_backup(self):
        groups = ("G1", "G2", "G3")
        policies = {g: {"auto_switch_enabled": True, "regions": ["日本", "新加坡"]} for g in groups}
        write_config_json(self.path, Settings(group=groups[0], group_policies=policies))
        old, rev = read_config_snapshot(self.path)
        self.assertTrue(all(p["auto_switch_enabled"] for p in old.group_policies.values()))
        self.backup.write_bytes(b'{"group":"last good"}')
        cleared = {g: {"regions": [], "auto_switch_enabled": False} for g in groups}
        external = json.dumps({"group": groups[0], "group_policies": cleared}).encode()
        self.path.write_bytes(external)
        self.assertNotEqual(config_revision(self.path, cached=rev), rev)
        with self.assertRaises(ConfigConflictError):
            write_config_json(self.path, replace(old, paused=True), expected=rev)
        self.assertEqual(self.path.read_bytes(), external)
        self.assertEqual(self.backup.read_bytes(), b'{"group":"last good"}')
        fresh, current = read_config_snapshot(self.path)
        for group in groups:
            self.assertFalse(fresh.group_policies[group]["auto_switch_enabled"])
            self.assertEqual(fresh.group_policies[group]["regions"], [])
        published = write_config_json(self.path, replace(fresh, paused=True), expected=current)
        self.assertEqual(published, config_revision(self.path))
        self.assertEqual(self.backup.read_bytes(), external)

    def test_same_stat_collision_never_authorizes_a_write_or_restore(self):
        self.path.write_bytes(b'{"group":"AAA"}')
        old, rev = read_config_snapshot(self.path)
        stamp = store._stat_key(self.path)
        self.path.write_bytes(b'{"group":"BBB"}')
        with patch.object(store, "_stat_key", return_value=stamp):
            self.assertIs(config_revision(self.path, cached=rev), rev)
            self.assertNotEqual(config_revision(self.path, cached=rev, force=True), rev)
            with self.assertRaises(ConfigConflictError):
                write_config_json(self.path, old, expected=rev)
            with self.assertRaises(ConfigConflictError):
                install_backup(self.path, old, Settings(), expected=rev)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), b'{"group":"BBB"}')

    def test_revision_uses_original_bytes_even_when_decoded_settings_are_equal(self):
        self.path.write_bytes(b'{"interval":60}')
        settings, rev = read_config_snapshot(self.path)
        self.path.write_bytes(b'\xef\xbb\xbf{"interval": 60}\n')
        same, changed = read_config_snapshot(self.path)
        self.assertEqual(same, settings)
        self.assertNotEqual(changed, rev)
        with self.assertRaises(ConfigConflictError):
            write_config_json(self.path, same, expected=rev)

    def test_equal_size_atomic_replacement_during_read_cannot_mix_bytes_and_stat(self):
        self.path.write_bytes(b'{"group":"AAA"}')
        before = self.path.stat()
        rev = config_revision(self.path)
        replacement = self.path.with_suffix(".incoming")
        replacement.write_bytes(b'{"group":"BBB"}')
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        read = Path.read_bytes

        def replace_after_read(path):
            data = read(path)
            if replacement.exists():
                replacement.replace(path)
            return data

        with patch.object(Path, "read_bytes", replace_after_read):
            settings, current = read_config_snapshot(self.path)
        self.assertEqual(settings.group, "BBB")
        self.assertNotEqual(current, rev)
        self.assertEqual(config_revision(self.path, cached=rev), current)
        self.assertEqual(config_revision(self.path, cached=current, force=True), current)

    def test_changing_file_and_unreadable_file_fail_closed(self):
        original = b'{"group":"saved"}'
        self.path.write_bytes(original)
        rev = config_revision(self.path)
        with patch.object(Path, "stat", side_effect=PermissionError):
            with self.assertRaises(OSError):
                config_revision(self.path, cached=rev)
        for error in (PermissionError, FileNotFoundError):
            with self.subTest(error=error), patch.object(Path, "read_bytes", side_effect=error):
                with self.assertRaises(OSError):
                    read_config_snapshot(self.path)
                with self.assertRaises(OSError):
                    config_revision(self.path, cached=rev, force=True)
                with self.assertRaises(OSError):
                    write_config_json(self.path, Settings(), expected=rev)
                with self.assertRaises(OSError):
                    install_backup(self.path, Settings(), Settings(), expected=rev)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_snapshot_retries_a_brief_windows_sharing_violation(self):
        original = b'{"group":"saved"}'
        self.path.write_bytes(original)
        busy = PermissionError("file in use")
        busy.winerror = 32
        with patch.object(Path, "read_bytes", side_effect=[busy, original]), patch("time.sleep"):
            settings, revision = read_config_snapshot(self.path)
        self.assertEqual(settings.group, "saved")
        self.assertEqual(revision, config_revision(self.path))

    def test_malformed_files_can_only_be_replaced_by_a_confirmed_restore(self):
        self.backup.write_bytes(b'{"group":"good"}')
        current = Settings(secret="private-sentinel")
        old = write_config_json(self.path, current)
        self.assertNotIn("private-sentinel", repr(read_config_snapshot(self.path)))
        for bad in (b'', b'{"secret":"private-sentinel"', b'{"secret":"private-sentinel"}\xff',
                    b'{"group":"A","group":"B"}', b'{"regions": "private-sentinel"}'):
            self.path.write_bytes(bad)
            rev = config_revision(self.path)
            self.assertTrue(rev.exists)
            self.assertNotIn("private-sentinel", repr(rev))
            with self.assertRaises(ValueError) as invalid:
                read_config_snapshot(self.path)
            with self.assertRaises(ValueError) as protected:
                write_config_json(self.path, current, expected=rev)
            with self.assertRaises(ConfigConflictError) as stale:
                install_backup(self.path, current, Settings(), expected=old)
            for error in (invalid.exception, protected.exception, stale.exception):
                self.assertNotIn("private-sentinel", repr(error))
                self.assertIsNone(error.__context__)
            self.assertEqual(self.path.read_bytes(), bad)
        candidate = store.restore_candidate(current, self.backup.read_bytes())
        archive, restored = install_backup(self.path, current, candidate, expected=rev, return_revision=True)
        self.assertEqual(archive.read_bytes(), bad)
        self.assertEqual(self.backup.read_bytes(), b'{"group":"good"}')
        self.assertEqual(restored, config_revision(self.path))
        self.assertEqual(read_config_snapshot(self.path).settings.group, "good")

    def test_bad_backup_and_encoding_errors_do_not_retain_private_input(self):
        for bad in (b'{"secret":"private-sentinel"', b'{"secret":"private-sentinel"}\xff',
                    b'{"secret":"private-sentinel","bad":"\\ud800"}'):
            with self.assertRaises(ValueError) as failure:
                store.restore_candidate(Settings(), bad)
            self.assertNotIn("private-sentinel", repr(failure.exception))
            self.assertIsNone(failure.exception.__context__)
            self.assertFalse(hasattr(failure.exception, "doc"))
        with self.assertRaises(ValueError) as failure:
            write_config_json(self.path, Settings(secret="private-sentinel\ud800"))
        self.assertNotIn("private-sentinel", repr(failure.exception))
        self.assertIsNone(failure.exception.__context__)
        self.assertFalse(self.path.exists())

    def test_change_during_validation_is_caught_before_backup_rotation(self):
        self.path.write_bytes(b'{"group":"before"}')
        rev = config_revision(self.path)
        decode = store.decode_config

        def change_after_read(data):
            self.path.write_bytes(b'{"group":"external"}')
            return decode(data)

        with patch.object(store, "decode_config", change_after_read), self.assertRaises(ConfigConflictError):
            write_config_json(self.path, Settings(), expected=rev)
        self.assertEqual(self.path.read_bytes(), b'{"group":"external"}')
        self.assertFalse(self.backup.exists())

    def test_external_change_while_writing_backup_or_archive_is_a_conflict(self):
        publish = store.atomic_write
        newer = b'{"group":"external"}'

        def edit_after_backup(path, data, **kwargs):
            publish(path, data, **kwargs)
            if path != self.path:
                self.path.write_bytes(newer)

        for restore in (False, True):
            self.path.write_bytes(b'{"group":"before"}')
            settings, rev = read_config_snapshot(self.path)
            with self.subTest(restore=restore), patch.object(store, "atomic_write", edit_after_backup):
                with self.assertRaises(ConfigConflictError):
                    if restore:
                        install_backup(self.path, settings, Settings(), expected=rev)
                    else:
                        write_config_json(self.path, Settings(), expected=rev)
            self.assertEqual(self.path.read_bytes(), newer)

    def test_writer_cannot_enter_between_final_comparison_and_rename(self):
        rev = write_config_json(self.path, Settings())
        rename = os.replace
        attempts = []

        def contend(source, target):
            if target == self.path and not attempts:
                attempts.append(target)
                with self.assertRaises(ConfigConflictError):
                    install_backup(self.path, Settings(), Settings(group="racing"), expected=rev)
            return rename(source, target)

        with patch("os.replace", contend):
            saved = write_config_json(self.path, Settings(group="winner"), expected=rev)
        self.assertEqual(attempts, [self.path])
        self.assertEqual(read_config_snapshot(self.path).settings.group, "winner")
        self.assertEqual(saved, config_revision(self.path))
        self.assertFalse(list(self.path.parent.glob("config.pre-restore-*")))

    def test_later_edit_cannot_be_mistaken_for_our_published_revision(self):
        publish = store.atomic_write
        observed = []

        def edit_immediately(path, data, **kwargs):
            publish(path, data, **kwargs)
            observed.append(config_revision(path))
            path.write_bytes(b'{"group":"external"}')

        with patch.object(store, "atomic_write", edit_immediately):
            saved = write_config_json(self.path, Settings(group="local"), expected=None)
        self.assertEqual(saved, observed[0])
        self.assertNotEqual(config_revision(self.path, cached=saved), saved)
        with self.assertRaises(ConfigConflictError):
            write_config_json(self.path, Settings(), expected=saved)

    def test_read_error_after_success_does_not_report_a_failed_commit_or_cache_unknown_stat(self):
        with patch.object(Path, "read_bytes", side_effect=PermissionError):
            saved = write_config_json(self.path, Settings(), expected=None)
        self.assertEqual(saved, config_revision(self.path))
        with patch.object(Path, "read_bytes", side_effect=PermissionError), self.assertRaises(OSError):
            config_revision(self.path, cached=saved)

    def test_first_create_race_and_disk_error_keep_legacy_exception_types(self):
        publish = store.atomic_write

        def create_first(path, data, **kwargs):
            path.write_bytes(b"{}")
            publish(path, data, **kwargs)

        with patch.object(store, "atomic_write", create_first):
            with self.assertRaises(FileExistsError):
                write_config_json(self.path, Settings())
            self.path.unlink()
            with self.assertRaises(ConfigConflictError):
                write_config_json(self.path, Settings(), expected=None)
        self.assertEqual(self.path.read_bytes(), b"{}")
        self.path.unlink()
        with patch.object(store, "atomic_write", side_effect=FileExistsError):
            with self.assertRaises(ConfigConflictError):
                write_config_json(self.path, Settings(), expected=None)
        with patch.object(store, "atomic_write", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                write_config_json(self.path, Settings(), expected=None)
        self.path.write_bytes(b"{}")
        archive = install_backup(self.path, Settings(), Settings())
        self.assertEqual(archive.read_bytes(), b"{}")


if __name__ == "__main__":
    unittest.main()

"""Offline fixtures for per-application routing. Never access the real FlClash root."""
import json
import sqlite3
import time
import unittest
import uuid
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import app_routes as routes
import app_rules as rules
import diagnostics
import flclash_setup as setup
from main import override_script_text, verify_applied_routes
from monitor import Controller, Settings


class LocalAPI:
    def __init__(self, root, state, settings):
        self.root, self.app, self.s = root, state.saved, settings
        self.runtime = {"mode": "rule", "find-process-mode": "strict"}
        self.rows = [{"type": k, "payload": v, "proxy": t} for k, v, t in state.expected]
        self.rows.append({"type": "Match", "payload": "", "proxy": settings.route_bindings["other"]})
        self.refreshes = []
        self.providers = {}
        for name, _, count in self.app.files():
            self.providers[name] = {"name": name, "behavior": "Classical", "format": "TextRule",
                                        "vehicleType": "File", "type": "Rule", "ruleCount": count,
                                        "updatedAt": datetime.now(timezone.utc).isoformat()}
        self.on_publish = lambda: None

    def configs(self):
        return self.runtime

    def raw_rules(self):
        return self.rows

    def rules(self):
        return routes.annotated_rules(self, self.raw_rules())

    def rule_providers(self):
        return self.providers

    def refresh_rule_provider(self, name):
        self.refreshes.append(name)
        self.on_publish()
        data = (self.root / self.app.paths()[name]).read_bytes()
        self.providers[name]["ruleCount"] = data.count(b"\nPROCESS-NAME,")
        self.providers[name]["updatedAt"] = datetime.now(timezone.utc).isoformat()


class AppRuleTest(unittest.TestCase):
    def test_untrusted_process_names_and_reserved_windows_tasks(self):
        for value in (None, 1, "", "a", "..exe", ".exe", "a.exe,global.exe", "x\ny.exe", "x\r.exe",
                      "x\t.exe", "abc\u202e.exe", "x\x00.exe", "app.exe\n", r"C:\abc.exe", "abc/xyz.exe",
                      "*.exe", "whatever?.exe", "FlClash.exe", "MIHOMO.exe", "svchost.exe",
                      "FlClashMonitor-Portable-v3.exe", "👨"*126+".exe"):
            with self.subTest(name=value), self.assertRaises(rules.AppRuleError):
                rules.exe_name(value)
        self.assertEqual(rules.exe_name(" 客户端 (64 位).EXE "), "客户端 (64 位).EXE")

    def test_names_are_exact_case_insensitive_and_only_one_channel_is_stored(self):
        app = rules.Registry.new(970)
        first = app.change("Test.EXE", "muse").change("test.exe", "google", True)
        self.assertEqual(first.rules, (rules.AppRule("Test.EXE", "google", True),))
        self.assertEqual(first.change("TEST.exe", "google", True), first)
        self.assertEqual(first.change("TEST.exe", None), app)
        for bad in ("unknown", "DOMAIN,a", "*", 1, "", {}):
            with self.assertRaises(rules.AppRuleError):
                first.change("other.exe", bad)
        with self.assertRaises(rules.AppRuleError):
            first.change("codex.exe", "direct")
        self.assertTrue(first.change("codex.exe", "direct", True))
        with self.assertRaises(rules.AppRuleError):
            first.change("example.exe", "direct", "0")

    def test_executable_filter_does_not_record_other_running_processes(self):
        with patch("app_rules._process_names", return_value=iter(
                ["Demo.EXE", "demo.exe", "FlClash.exe", "system", "国产工具.exe", "a,b.exe"])):
            if rules.os.name == "nt":
                self.assertEqual(rules.running_apps(), ("Demo.EXE", "国产工具.exe"))

    def test_provider_api_only_allows_named_local_application_sets(self):
        ctl = Controller(Settings(api="http://127.0.0.1:9090", secret="test"))
        ctl.request = Mock(return_value=Mock(status_code=204))
        for name in ("Other", "FMApp-short", "FMApp-" + "0"*24 + "-rest-../any"):
            with self.assertRaises(ValueError):
                ctl.refresh_rule_provider(name)
        ctl.request.assert_not_called()
        valid = next(rules.Registry.new(1).groups())[0]
        ctl.refresh_rule_provider(valid)
        ctl.request.assert_called_once_with("PUT", "/providers/rules/" + valid, timeout=4)
        ctl.request.return_value.status_code = 200
        with self.assertRaises(ValueError):
            ctl.refresh_rule_provider(valid)
        ctl.s = replace(ctl.s, api="https://remote.invalid")
        with self.assertRaises(ValueError):
            ctl.refresh_rule_provider(valid)


class LiveRouteTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("scripts", "profiles"):
            (self.root / name).mkdir()
        self.db = self.root / "database.sqlite"
        with closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                PRAGMA user_version=26;
                CREATE TABLE profiles(id INTEGER PRIMARY KEY,type TEXT,extend_type TEXT,script_id INTEGER);
                CREATE TABLE scripts(id INTEGER PRIMARY KEY,label TEXT,last_update_time INTEGER);
                INSERT INTO profiles VALUES(1,'file','standard',NULL),(2,'url','standard',NULL);
            """)
        for key in (1, 2):
            (self.root / "profiles" / f"{key}.yaml").write_text("proxies: []", encoding="utf8")
        self.prefs = self.root / "shared_preferences.json"
        self.prefs.write_text(json.dumps({"flutter.config": json.dumps({
            "currentProfileId": 1, "patchClashConfig": {"external-controller": "127.0.0.1:9090",
                                                      "secret": "test", "find-process-mode": "off"}})}), encoding="utf8")
        for target, value in (("port_listening", False), ("find_root", self.root)):
            mocker = patch.object(setup, target, return_value=value)
            mocker.start()
            self.addCleanup(mocker.stop)
        self.s = Settings(api="http://127.0.0.1:9090", secret="test", domestic_rules_verified=True)
        self.script = override_script_text(self.s)

    def configure(self, profile, mode=None):
        prefs, cfg, patch_config = setup.read_preferences(self.root)
        cfg["currentProfileId"] = profile
        if mode == "missing":
            patch_config.pop("find-process-mode", None)
        elif mode:
            patch_config["find-process-mode"] = mode
        self.prefs.write_text(setup.encode_preferences(prefs, cfg), encoding="utf8")

    def install(self, exe="Browser.exe", channel="muse", first=False):
        original = routes.read_state(self.root)
        request = routes.Install(original, original.edit(exe, channel, first))
        request.preflight(self.root)
        setup.change_override(self.root, self.script, apps=request)
        self.state = routes.read_state(self.root)
        self.saved = self.state.saved
        self.api = LocalAPI(self.root, self.state, self.s)
        self.stored = rules.manifest(self.root, self.saved.profile)
        self.paths = {name: self.root / path for name, path in self.saved.paths().items()}
        return self.state

    def apply(self, target, **kw):
        return routes.apply_live(self.root, self.api, self.state, target, **kw)

    def test_install_does_not_embed_process_list_or_require_global_settings_reset(self):
        self.install()
        self.assertEqual(self.state.process_mode, "strict")
        self.assertTrue(self.state.installed)
        self.assertNotIn("Browser.exe", self.script)
        src = next((self.root / "scripts").glob("*.js")).read_text(encoding="utf8")
        self.assertNotIn("Browser.exe", src)
        self.assertTrue(setup.managed_copy_unchanged(src))
        self.assertEqual(len(self.paths), 12)
        for name, data, _ in self.saved.files():
            self.assertEqual(data, self.paths[name].read_bytes())
        routes.inspect_live(self.root, self.api, self.state)
        self.assertFalse(self.api.refreshes)
        verify_applied_routes(self.api, self.s)

    def test_default_override_without_opt_in_and_manual_template_are_inert(self):
        setup.change_override(self.root, self.script)
        self.assertFalse(routes.read_state(self.root).installed)
        self.assertFalse((self.root / "profiles" / "providers").exists())
        self.assertFalse(rules.manifest(self.root, 1).exists())
        self.assertEqual(setup.read_preferences(self.root)[2]["find-process-mode"], "off")
        self.assertIsNone(rules.spec_from_script(self.script))

    def test_enable_from_prior_six_lane_override_preserves_profile_selection(self):
        setup.change_override(self.root, self.script)
        original = setup.check_current_profile(self.root)
        state = self.install()
        self.assertEqual(state.profile, original)
        setup.change_override(self.root, self.script)
        self.assertEqual(routes.read_state(self.root), state)
        self.assertIn("Browser.exe", self.stored.read_text("utf8"))

    def test_preexisting_always_mode_and_changed_preference_survive_restore(self):
        self.configure(1, "always")
        self.install()
        self.assertEqual(self.state.process_mode, "always")
        setup.change_override(self.root, "", restore=True)
        state = routes.read_state(self.root)
        self.assertEqual(state.process_mode, "always")
        self.assertFalse(state.installed)
        self.assertEqual(state.saved, self.saved)
        self.configure(1, "off")
        self.install()
        self.configure(1, "always")
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(routes.read_state(self.root).process_mode, "always")

    def test_independent_subscriptions_and_last_detach_restores_original_preference(self):
        self.configure(1, "missing")
        one = self.install()
        self.configure(2)
        self.assertIsNone(routes.read_state(self.root).saved)
        two = self.install("Browser.exe", "direct", True)
        self.assertNotEqual(one.saved.key, two.saved.key)
        self.configure(1)
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(setup.read_preferences(self.root)[2].get("find-process-mode"), "strict")
        self.assertEqual(routes.read_state(self.root).saved, one.saved)
        self.configure(2)
        setup.change_override(self.root, "", restore=True)
        self.assertNotIn("find-process-mode", setup.read_preferences(self.root)[2])
        self.assertEqual(routes.read_state(self.root).saved, two.saved)

    def test_bootstrap_rolls_back_preferences_files_and_database_together(self):
        with patch("flclash_setup.write_atomic", side_effect=OSError("locked")), self.assertRaises(OSError):
            self.install()
        self.assertFalse(rules.manifest(self.root, 1).exists())
        self.assertEqual(setup.check_current_profile(self.root)[1], "standard")
        self.assertFalse(any(p.is_file() for p in (self.root / "profiles" / "providers").rglob("*")))
        self.assertEqual(setup.read_preferences(self.root)[2]["find-process-mode"], "off")

    def test_stale_install_before_and_after_confirmation_never_writes_new_profile(self):
        state = routes.read_state(self.root)
        request = routes.Install(state, state.edit("a.exe", "direct"))
        self.configure(2)
        with self.assertRaisesRegex(rules.AppRuleError, "已变化"):
            request.preflight(self.root)
        with self.assertRaisesRegex(rules.AppRuleError, "已变化"):
            setup.change_override(self.root, self.script, apps=request)
        self.assertIsNone(routes.read_state(self.root).saved)

    def test_move_only_changes_two_providers_target_first_and_removal_empties_one(self):
        self.install()
        db, prefs = self.db.read_bytes(), self.prefs.read_bytes()
        raw = {k: v.read_bytes() for k, v in self.paths.items()}
        records = []
        self.api.on_publish = lambda: records.append(sum(b"Browser.exe" in v.read_bytes()
                                                        for v in self.paths.values()))
        target = self.saved.change("Browser.exe", "direct", True)
        self.apply(target)
        self.assertEqual(records, [2, 1])
        self.assertEqual([k.split("-")[-1] for k in self.api.refreshes], ["direct", "muse"])
        self.assertEqual(set(self.api.refreshes), {k for k in self.paths if self.paths[k].read_bytes() != raw[k]})
        self.state = routes.read_state(self.root)
        self.assertEqual(self.state.saved, target)
        self.apply(target)
        self.assertEqual(len(self.api.refreshes), 2)
        self.apply(target.change("browser.EXE", None))
        self.assertEqual(len(self.api.refreshes), 3)
        self.assertFalse(routes.read_state(self.root).saved.rules)
        self.assertEqual((db, prefs), (self.db.read_bytes(), self.prefs.read_bytes()))

    def test_failed_refresh_rolls_back_in_reverse_order_with_readback(self):
        self.install()
        def fail_second():
            if len(self.api.refreshes) == 2:
                raise OSError("disconnect")
        self.api.on_publish = fail_second
        with self.assertRaisesRegex(rules.AppRuleError, "已恢复"):
            self.apply(self.saved.change("Browser.exe", "claude", True))
        self.assertEqual(self.api.refreshes[:2], self.api.refreshes[:1:-1])
        self.assertEqual(self.state, routes.read_state(self.root))
        routes.inspect_live(self.root, self.api, self.state)

    def test_failed_manifest_commit_rolls_back_and_external_edit_survives(self):
        self.install()
        with (patch.object(rules.FileBatch, "commit", side_effect=OSError("locked")),
              self.assertRaisesRegex(rules.AppRuleError, "已恢复")):
            self.apply(self.saved.change("Browser.exe", "other"))
        routes.inspect_live(self.root, self.api, self.state)
        self.api.refreshes.clear()
        foreign = b"# external"
        def collide():
            self.paths[self.api.refreshes[0]].write_bytes(foreign)
            raise OSError("locked")
        self.api.on_publish = collide
        with self.assertRaisesRegex(rules.AppRuleError, "无法确认"):
            self.apply(self.saved.change("Browser.exe", "other"))
        self.assertEqual(self.paths[self.api.refreshes[0]].read_bytes(), foreign)

    def test_disabled_process_detection_or_nonrule_mode_cannot_show_success(self):
        self.install()
        for mode, process in (("global", "strict"), ("direct", "always"), ("rule", "off"), ("rule", "")):
            self.api.runtime.update({"mode": mode, "find-process-mode": process})
            with self.assertRaises(rules.AppRuleError):
                self.apply(self.saved.change("App.exe", "direct"))
        self.assertFalse(self.api.refreshes)
        self.assertEqual(routes.application_status(self.api.rules(), self.api.runtime)[0], "warning")

    def test_live_profile_controller_and_authentication_must_still_match(self):
        self.install()
        target = self.saved.change("App.exe", "direct")
        for api in ("https://remote.invalid", "http://127.0.0.1:54321", "http://127.0.0.1:9090/path"):
            self.api.s = replace(self.s, api=api)
            with self.assertRaises(rules.AppRuleError):
                self.apply(target)
        self.api.s = replace(self.s, secret="different")
        with self.assertRaises(rules.AppRuleError):
            self.apply(target)
        self.api.s = self.s
        self.configure(2)
        with self.assertRaises(rules.AppRuleError):
            self.apply(target)
        self.assertFalse(self.api.refreshes)

    def test_profile_switch_in_midflight_does_not_commit_or_touch_other_profile(self):
        self.install()
        self.api.on_publish = lambda: self.configure(2)
        with self.assertRaisesRegex(rules.AppRuleError, "无法确认"):
            self.apply(self.saved.change("Browser.exe", "claude"))
        self.assertFalse(rules.manifest(self.root, 2).exists())
        self.assertEqual(len(self.api.refreshes), 1)  # Never send a compensating PUT to the new profile.
        self.assertFalse(rules.changes(self.root, self.saved, self.saved))
        self.configure(1)
        # Reloading a subscription creates a new core view of the files, not the stale provider cache.
        fresh = LocalAPI(self.root, self.state, self.s)
        routes.inspect_live(self.root, fresh, self.state)
        self.assertEqual(routes.read_state(self.root), self.state)

    def test_ordinary_profile_changes_do_not_loosen_domain_checks(self):
        self.install(first=True)
        result = self.api.rules()
        self.assertEqual(routes.application_status(result, self.api.runtime)[0], "info")
        self.assertEqual(diagnostics.explicit_domain_target(result, "anthropic.com"), "Claude 出站")
        self.assertEqual(diagnostics.explicit_domain_target(result, "api.minimax.cn"), "DIRECT")
        self.assertEqual(diagnostics.explicit_domain_target(self.api.rows, "anthropic.com"), "")
        for row in self.api.rows:
            if routes.is_app_set(row):
                row["extra"] = {"disabled": True}
                break
        with self.assertRaises(rules.AppRuleError):
            self.apply(self.saved.change("Browser.exe", "google"))
        self.assertEqual(routes.application_status(self.api.rules(), self.api.runtime)[0], "warning")
        self.assertFalse(self.api.refreshes)

    def test_untrusted_rule_set_or_foreign_names_are_never_whitelisted(self):
        self.install(first=True)
        self.api.rows.insert(0, {"type": "RuleSet", "payload": "unknown", "proxy": "DIRECT"})
        self.assertEqual(diagnostics.explicit_domain_target(self.api.rules(), "anthropic.com"), "")
        with self.assertRaisesRegex(rules.AppRuleError, "顺序"):
            self.apply(self.saved.change("Browser.exe", "google"))

    def test_interrupted_file_publish_can_resync_from_last_commit_but_foreign_files_are_kept(self):
        self.install()
        name = next(k for k in self.paths if k.endswith("rest-muse"))
        f = self.paths[name]
        f.unlink()
        with self.assertRaisesRegex(rules.AppRuleError, "重新同步"):
            self.apply(self.saved)
        self.apply(self.saved, repair=True)
        self.assertEqual(f.read_bytes(), rules.file_content(name, ["Browser.exe"]))
        self.assertEqual(len(self.api.refreshes), 12)
        f.write_bytes(b"foreign")
        with self.assertRaisesRegex(rules.AppRuleError, "外部编辑"):
            self.apply(self.saved, repair=True)
        self.assertEqual(f.read_bytes(), b"foreign")

    def test_invalid_manifest_does_not_get_overwritten_and_restore_remains_available(self):
        self.install()
        self.stored.write_bytes(b"{}")
        with self.assertRaises(rules.AppRuleError):
            routes.read_state(self.root)
        with self.assertRaises(rules.AppRuleError):
            setup.change_override(self.root, self.script)
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(self.stored.read_bytes(), b"{}")
        self.assertEqual(setup.check_current_profile(self.root)[1], "standard")

    @staticmethod
    def connection(name="Browser.exe", **changes):
        item = {"id": str(uuid.uuid4()), "start": "2026-12-14T20:21:22.333+08:00", "rule": "Match", "rulePayload": "",
                    "metadata": {"process": name, "processPath": "C:/Apps/" + name, "type": "HTTP",
                              "inboundName": "DEFAULT-MIXED", "inboundPort": "7890", "network": "tcp",
                              "sourcePort": "23001"}}
        item["metadata"].update(changes)
        return item

    def test_disconnect_intersection_skips_foreign_dedicated_and_new_connections(self):
        self.install()
        old = self.connection()
        protected = [self.connection("Other.exe"), self.connection(""), self.connection(inboundName="claude"),
                     self.connection(inboundPort="17892"), self.connection(processPath="D:/Other.exe"),
                     self.connection(inboundName="mystery"), dict(self.connection(), id="not-an-id"),
                     dict(self.connection(), start="one"), dict(self.connection(), id=""),
                     dict(self.connection(), rule="DomainSuffix", rulePayload="deepseek.com")]
        items = [*protected, old]
        self.api.connection_snapshot = lambda: items
        self.api.close_application_connection = Mock(side_effect=lambda cid: items.remove(old))
        result = self.apply(self.saved.change("Browser.exe", "google", True))
        self.api.close_application_connection.assert_not_called()
        self.assertEqual([i[0] for i in result.previous.identities], [old["id"]])
        fresh = self.connection()
        items.append(fresh)
        message = routes.disconnect_previous(self.root, self.api, result.state, result.previous)
        self.assertIn("1 条旧连接", message)
        self.api.close_application_connection.assert_called_once_with(old["id"])
        self.assertEqual(items, protected + [fresh])

    def test_disconnect_rejects_expired_ambiguous_changed_or_reused_identity(self):
        self.install()
        old = self.connection(type="Tun", inboundName="DEFAULT-TUN")
        self.api.connection_snapshot = Mock(return_value=[old])
        self.api.close_application_connection = Mock()
        result = self.apply(self.saved.change("Browser.exe", "other"))
        for change in ({"start": "2026-12-14T20:21:24+08:00"}, {"metadata": self.connection("Other.exe")["metadata"]}):
            self.api.connection_snapshot.return_value = [{**old, **change}]
            self.assertIn("未发送", routes.disconnect_previous(self.root, self.api, result.state, result.previous))
        self.api.connection_snapshot.return_value = [old, old]
        with self.assertRaises(rules.AppRuleError):
            routes.disconnect_previous(self.root, self.api, result.state, result.previous)
        self.api.connection_snapshot.return_value = [old]
        expired = replace(result.previous, captured=time.monotonic()-130)
        with self.assertRaisesRegex(rules.AppRuleError, "过期"):
            routes.disconnect_previous(self.root, self.api, result.state, expired)
        self.configure(2)
        with self.assertRaises(rules.AppRuleError):
            routes.disconnect_previous(self.root, self.api, result.state, result.previous)
        self.api.close_application_connection.assert_not_called()

    def test_missing_tracking_does_not_block_live_switch_or_offer_unsafe_disconnect(self):
        self.install()
        target = self.saved.change("Browser.exe", "claude")
        self.api.connection_snapshot = Mock(side_effect=OSError("disabled"))
        self.assertIsNone(self.apply(target).previous)
        self.assertEqual(routes.read_state(self.root).saved, target)

    def test_single_connection_delete_has_no_bulk_fallback(self):
        controller = Controller(self.s)
        controller.request = Mock(return_value=Mock(status_code=204))
        for bad in ("", None, "*", "/", "../", "x?all=1", str(uuid.uuid4()) + "/", str(uuid.uuid1(node=0))):
            with self.assertRaises(ValueError):
                controller.close_application_connection(bad)
        controller.request.assert_not_called()
        good = str(uuid.uuid4())
        controller.close_application_connection(good)
        controller.request.assert_called_once_with("DELETE", "/connections/" + good, timeout=2)

    def test_self_check_identifies_a_missing_entire_managed_block_but_not_a_detached_one(self):
        self.install()
        warning = routes.application_status([], self.api.runtime, self.api)
        self.assertEqual(warning, ("warning", routes.MISSING))
        setup.change_override(self.root, "", restore=True)
        self.assertIsNone(routes.application_status([], self.api.runtime, self.api))

    def test_a_stale_timestamp_with_correct_rule_count_requires_resync(self):
        self.install()
        key = next(k for k in self.api.providers if k.endswith("-rest-muse"))
        self.api.providers[key]["updatedAt"] = "2020-01-01T00:00:00Z"
        with self.assertRaisesRegex(rules.AppRuleError, "重新同步"):
            self.apply(self.saved.change("Browser.exe", "claude"))
        self.assertFalse(self.api.refreshes)
        self.apply(self.saved, repair=True)
        routes.inspect_live(self.root, self.api, self.state)

    def test_partly_modified_second_profile_prevents_global_preference_restore(self):
        self.install()
        self.configure(2)
        second = self.install()
        file = self.root / "scripts" / f"{second.profile[2]}.js"
        file.write_bytes(file.read_bytes() + b"\n// changed\n")
        self.configure(1)
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(setup.read_preferences(self.root)[2].get("find-process-mode"), "strict")

    def test_post_replace_cleanup_error_keeps_published_manifest_pending_review(self):
        self.install()
        original = rules.atomic_write
        failed = []
        def late_failure(path, data, **kw):
            original(path, data, **kw)
            if path == self.stored and not failed:
                failed.append(True)
                raise OSError("post-replace")
        target = self.saved.change("Browser.exe", "google")
        with (patch.object(rules, "atomic_write", side_effect=late_failure),
              patch.object(rules.FileBatch, "undo") as undo,
              self.assertRaisesRegex(routes.AppliedPendingReview, "已应用")):
            self.apply(target)
        self.assertTrue(failed)
        undo.assert_not_called()
        updated = routes.read_state(self.root)
        self.assertEqual(updated.saved, target)
        routes.inspect_live(self.root, self.api, updated)

    def test_an_unverified_success_from_controller_never_commits(self):
        self.install()
        self.api.refresh_rule_provider = Mock()
        with self.assertRaises(rules.AppRuleError):
            self.apply(self.saved.change("second.exe", "codex"))
        self.assertEqual(routes.read_state(self.root), self.state)
        self.assertFalse(rules.changes(self.root, self.saved, self.saved))


class BatchOwnership(unittest.TestCase):
    def test_busy_retry_preserves_new_identity_and_continues_rollback(self):
        for replacement in (b"external", b"new"):
            with self.subTest(replacement=replacement), TemporaryDirectory() as tmp:
                first, second, third = (Path(tmp) / name for name in ("first", "second", "third"))
                first.write_bytes(b"before")
                batch = rules.FileBatch()
                batch.write(first, b"before", b"after")
                batch.write(second, None, b"new")
                third.write_bytes(replacement)
                original = rules.unlink_verified
                calls = []

                def busy_then_replace(*args):
                    if not calls:
                        calls.append(True)
                        third.replace(second)
                        error = PermissionError("sharing violation")
                        error.winerror = 32
                        raise error
                    return original(*args)

                with patch.object(rules, "unlink_verified", side_effect=busy_then_replace):
                    self.assertFalse(batch.undo())
                self.assertEqual(batch.rollback.conflicts, (second,))
                self.assertEqual(batch.rollback.restored, (first,))
                self.assertEqual(first.read_bytes(), b"before")
                self.assertEqual(second.read_bytes(), replacement)
                self.assertFalse(batch.undo())

    def test_hard_link_blocks_compensation(self):
        import os
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "rule"
            alias = Path(tmp) / "alias"
            batch = rules.FileBatch()
            batch.write(target, None, b"new")
            os.link(target, alias)
            with self.assertRaises(OSError):
                batch.check()
            self.assertFalse(batch.undo())
            self.assertTrue(target.samefile(alias))

    def test_busy_restore_rechecks_identity_even_for_identical_bytes(self):
        import os
        with TemporaryDirectory() as tmp:
            target = Path(tmp) / "rule"
            other = Path(tmp) / "external"
            target.write_bytes(b"old")
            batch = rules.FileBatch()
            batch.write(target, b"old", b"new")
            other.write_bytes(b"new")
            original = os.replace

            def replace_once(source, destination):
                original(other, destination)
                error = PermissionError("sharing violation")
                error.winerror = 32
                raise error

            with patch("file_ops.os.replace", side_effect=replace_once) as replace:
                self.assertFalse(batch.undo())
            self.assertEqual(replace.call_count, 1)
            self.assertEqual(batch.rollback.conflicts, (target,))
            self.assertEqual(target.read_bytes(), b"new")

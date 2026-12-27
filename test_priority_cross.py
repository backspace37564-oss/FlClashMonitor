"""Cross-check classic worker, editor and display identities on synthetic controller rows."""
from collections import Counter
from copy import deepcopy
from dataclasses import replace
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

import classic_multisub as multi
import flclash_setup as setup
import monitor as m
from priority_feedback import status
import source_priority as priority
import subscription_summary
import test_resident_priority as fixtures


GROUP = fixtures.GROUP
FIRST = "东京 0"
STABLE = fixtures.STABLE
MAIN = priority.provider_key(41, "default")
LOCAL = priority.provider_key(41, "Example 42")


class PriorityCross(unittest.TestCase):
    def setUp(self):
        # Use the same in-memory database, script and file stamps as the worker budget tests.
        self.worker = fixtures.WorkerReadBudget()
        self.addCleanup(self.worker.doCleanups)
        self.worker.setUp()
        self.s = deepcopy(fixtures.SETTINGS)

    def app(self, data):
        scope = data.priority_scope = priority.classic_scope(self.s)
        data.origin = setup._SelectionOrigin(self.worker.root, scope.profile, scope.revision[2][1:],
                                             self.s.api, hashlib.sha256(self.s.secret.encode()).digest(), {})
        return SimpleNamespace(s=self.s, data=data, independent=False, runtime={"mode": "rule"},
                               _subscription_identity=scope.profile, _priority_scope=scope)

    def file_rows(self, pid, names):
        raw = yaml.safe_dump({"proxies": [
            {"name": n, "type": "trojan", "server": "example.invalid", "port": 443} for n in names
        ]}).encode()
        self.worker.put(f"sub_{pid}_on_41.yaml", multi._owned_yaml(pid, raw, 41))

    def combined(self):
        self.worker.install(41, local=(42,))
        data = self.worker.inline(53, managed=True)
        for name in m.members(data, GROUP):
            del data[name]["provider-name"]
        for pid, count in ((42, 22), (70, 10)):
            names = [f"日本 {pid} 线路 {i}" for i in range(count)]
            self.file_rows(pid, names)
            for name in names:
                data[name] = {"type": "Trojan", "provider-name": f"Example {pid}"}
            data[GROUP]["all"].extend(names)
        return self.app(data)

    def mapped(self, data, scope):
        return priority.snapshot_sources(data, m.members(data, GROUP), [STABLE], scope)

    def test_omitted_provider_with_two_files_then_resident_as_primary(self):
        app = self.combined()
        cold = self.worker.reads.copy()
        for _ in range(3):
            scope = priority.classic_scope(self.s)
            self.assertEqual(Counter(self.mapped(app.data, scope).values()), {MAIN: 53, LOCAL: 22, STABLE: 10})
            self.assertEqual(set(priority.source_options(app, GROUP)), {MAIN, LOCAL, STABLE})
            self.assertEqual(len(status(app, GROUP).preferred_candidates), 10)
        self.assertEqual(self.worker.reads, cold)
        app._subscription_identity = 70
        self.assertFalse(priority.source_options(app, GROUP))
        self.assertIsNone(status(app, GROUP))
        data = self.worker.inline(10)
        for name in m.members(data, GROUP):
            del data[name]["provider-name"]
        app = self.app(data)
        self.assertEqual(Counter(self.mapped(data, app._priority_scope).values()), {STABLE: 10})
        self.assertEqual(priority.source_options(app, GROUP), {STABLE: "配置节点"})
        self.assertTrue(status(app, GROUP).using_preferred)

    def test_missing_distinct_from_null_blank_or_conflicting_metadata(self):
        data = self.worker.inline(1)
        row = data[FIRST]
        del row["provider-name"]
        scope = self.app(data)._priority_scope
        self.assertEqual(self.mapped(data, scope), {FIRST: STABLE})
        for change in ({"provider-name": None}, {"provider-name": " "}, {"provider": "other"},
                       {"rw-source-owner": 70}, {"name": "other"}, {"type": "Direct"},
                       {"type": "Vless"}, {"server": "other.invalid"}, {"port": 8443}):
            data[FIRST] = {**row, **change}
            self.assertFalse(self.mapped(data, scope), change)
        data[FIRST] = {**row, "provider-name": ""}
        self.assertEqual(self.mapped(data, scope), {FIRST: STABLE})
        data[FIRST] = row
        for unknown in (None, 70, ("controller", "https://controller.invalid")):
            self.assertFalse(self.mapped(data, unknown))

    def test_missing_does_not_bypass_origin_or_file_checks(self):
        for mutate in (lambda p, r: p["proxies"][0].update(server="different.invalid"),
                       lambda p, r: r["proxies"][0].update(port=8443),
                       lambda p, r: r.update(secret="different"),
                       lambda p, r: r.update({"proxy-providers": {"other": {"type": "file", "path": "other"}}})):
            data = self.worker.inline(1, mutate=mutate)
            del data[FIRST]["provider-name"]
            self.assertFalse(self.mapped(data, priority.classic_scope(self.s)))

    def test_missing_provider_failover_and_reload_before_first_probe(self):
        data = self.worker.inline(2)
        current, target = m.members(data, GROUP)
        for name in (current, target):
            del data[name]["provider-name"]
        self.app(data)
        after = deepcopy(data)
        after[GROUP]["now"] = target
        for reload in (False, True):
            if reload:
                # Only the runtime changed. A new lookup cannot recertify the pre-reload GET.
                self.worker.put("config.yaml", self.worker.files["config.yaml"] + b"\n# updated\n")
            api = SimpleNamespace(s=m.settings_for_group(self.s, GROUP), switch=Mock(),
                                  delay=lambda n: 80 if n == target else None,
                                  proxies=Mock(side_effect=[dict(data), dict(after)]))
            with patch.object(setup, "selection_origin", return_value=data.origin):
                if reload:
                    with self.assertRaises(m.ProbeUnavailable):
                        m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                    api.switch.assert_not_called()
                else:
                    result = m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                    api.switch.assert_called_once_with(target)
                    self.assertEqual(result.current, target)

    def test_uncertain_file_blocks_omission_but_preserves_explicit_empty(self):
        app = self.combined()
        self.worker.put(self.worker.cache_path(42), b"unrelated")
        fresh = app.data.priority_scope = priority.classic_scope(self.s)
        app.data["东京 1"]["provider-name"] = ""
        mapped = self.mapped(app.data, fresh)
        self.assertNotIn(FIRST, mapped)
        self.assertEqual(mapped["东京 1"], MAIN)
        self.assertEqual(Counter(mapped.values())[STABLE], 10)

    def test_same_name_in_local_or_resident_file_only_excludes_ambiguous_row(self):
        for pid in (42, 70):
            with self.subTest(pid=pid):
                app = self.combined()
                cold = self.worker.reads.copy()
                self.file_rows(pid, [FIRST])
                scope = priority.classic_scope(self.s)
                self.assertEqual(self.worker.reads - cold, Counter({f"sub_{pid}_on_41.yaml": 1}))
                self.assertNotEqual(scope, app.data.priority_scope)
                app.data.priority_scope = scope
                mapped = self.mapped(app.data, scope)
                self.assertNotIn(FIRST, mapped)
                self.assertEqual(mapped.get("东京 1"), MAIN)

    def test_same_profile_reload_cannot_borrow_other_snapshot(self):
        app = self.combined()
        old = app.data.priority_scope
        # Same profile stamp, controller, provider caption and /proxies rows. The File has changed.
        self.file_rows(70, ["日本 新节点"])
        fresh = priority.classic_scope(self.s)
        self.assertNotEqual(old, fresh)
        self.assertEqual(old.revision[2], fresh.revision[2])
        app.data.priority_scope = fresh
        self.assertIsNone(status(app, GROUP))
        self.assertFalse(priority.source_options(app, GROUP))
        self.assertFalse(self.mapped(app.data, old))
        app.data.priority_scope = old
        self.assertFalse(self.mapped(app.data, fresh))
        app.data.priority_scope = app._priority_scope = fresh
        self.assertNotIn(STABLE, priority.source_options(app, GROUP))

    def test_origin_revision_or_controller_change_hides_old_editor_options(self):
        app = self.combined()
        origin = app.data.origin
        for change in (dict(revision=(1, 2, 3)), dict(api="http://127.0.0.1:9999"), dict(secret_digest=b"old")):
            app.data.origin = origin._replace(**change)
            self.assertIsNone(status(app, GROUP))
            self.assertFalse(priority.source_options(app, GROUP), change)
            self.assertFalse(self.mapped(app.data, app._priority_scope), change)

    def test_failed_profile_check_cannot_reuse_published_or_later_evidence(self):
        self.s = replace(self.s, secret="ab" * 16)
        with patch.object(fixtures, "SETTINGS", self.s):
            app = self.combined()
        data = app.data
        # An ordinary controller response with no worker attribution is still usable.
        self.assertEqual(len(self.mapped(dict(data), app._priority_scope)), 85)
        # A valid read on either side cannot identify the GET made during a controller change.
        runtime = yaml.safe_load(self.worker.files["config.yaml"])
        runtime.update({"external-controller": "", "secret": ""})
        self.worker.put("config.yaml", yaml.safe_dump(runtime).encode())
        for address, secret in (("127.0.0.1:9090", "cd" * 16), ("127.0.0.1:9091", self.s.secret)):
            prefs = ({}, {"currentProfileId": 41}, {"external-controller": address, "secret": secret})
            with patch.object(subscription_summary, "read_preferences", return_value=prefs), \
                    patch.object(setup, "read_preferences", return_value=prefs):
                data.priority_scope = priority.classic_scope(self.s)
            self.assertIsNone(data.priority_scope)
            self.assertFalse(priority.source_options(app, GROUP))
            self.assertIsNone(status(app, GROUP))
            self.assertFalse(self.mapped(data, app._priority_scope))

    def test_locked_nested_group_can_edit_sources_without_changing_selection(self):
        app = self.combined()
        app.data["子组"] = app.data[GROUP]
        app.data[GROUP] = {"type": "Selector", "all": ["子组"], "now": "子组"}
        policy = app.s.group_policies[GROUP]
        policy["pinned_node"] = FIRST
        before = deepcopy(policy)
        self.assertEqual(len(status(app, GROUP).preferred_candidates), 10)
        self.assertEqual(set(priority.source_options(app, GROUP)), {MAIN, LOCAL, STABLE})
        self.assertEqual(priority.edit_order([STABLE], "first", MAIN, priority.source_options(app, GROUP)),
                         [MAIN, STABLE])
        self.assertEqual(policy, before)
        api = SimpleNamespace(s=m.settings_for_group(self.s, GROUP), delay=Mock(return_value=None), switch=Mock())
        with patch.object(priority, "classic_scope", side_effect=AssertionError("locked group")):
            m.check(api, app.data, lambda: True, lambda _: None, probe_all=False)
        api.delay.assert_called_once_with(FIRST)
        api.switch.assert_not_called()
        self.assertEqual(app.data["子组"]["now"], FIRST)

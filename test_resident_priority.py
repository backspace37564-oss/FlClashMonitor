"""Classic source order under a change of active profile. All files are in memory."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from dataclasses import replace
import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import yaml

import classic_multisub as multi
import flclash_setup as setup
import monitor as m
import resident_priority as resident
import source_priority as priority
import subscription_summary


FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "resident-priority"
GROUP = "Codex 出站"
CURRENT, VPS, BACKUP = "日本 E", "日本 VPS", "日本 B"
STABLE = priority.provider_key(70, "default")
SETTINGS = m.Settings(group=GROUP, secret="fixture", group_policies={GROUP: {
    "regions": ["日本"], "mode": "速度优先", "auto_switch_enabled": True, "monitor_enabled": True,
    "source_priority": [STABLE]}})


class Snapshot(dict):
    pass


def snapshot(profile=41, label="常用"):
    data = Snapshot({
        GROUP: {"type": "Selector", "now": CURRENT, "all": [CURRENT, BACKUP, VPS]},
        CURRENT: {"type": "Vless", "provider-name": "default"},
        BACKUP: {"type": "Vless", "provider-name": "default"},
        VPS: {"type": "Shadowsocks", "provider-name": label},
    })
    data.origin = ("fixture", profile)
    return data


def marker(profile=41, pid=70, label="常用"):
    payload = dict(snapshotOwner=profile, profileIds=[33, pid], residentIds=[pid], localIds=[33])
    paths = {v: k for k, v in multi._provider_paths(payload).items()}
    # Provider insertion order intentionally differs from profileIds.
    payload["providers"] = {label: {"type": "file", "path": paths[pid]},
                            "本地": {"type": "file", "path": paths[33]}}
    return payload


class ResidentPriority(unittest.TestCase):
    def setUp(self):
        self.root = FIXTURE_ROOT
        self.addCleanup(resident.clear_cache)
        self.cache_name = "a" * 32

    def scope(self, profile=41, pid=70, label="常用", *, change=None, version=1, error=None):
        resident.clear_cache()
        payload = marker(profile, pid, label)
        main = {"proxy-providers": {}}
        path = f"profiles/providers/{profile}/proxies/{self.cache_name}"
        runtime = {"external-controller": "127.0.0.1:9090", "secret": "fixture",
                   "proxy-providers": {label: {"type": "file", "path": path}}}
        if change:
            change(payload, main, runtime)
        source = multi.inject_multisub_marker(multi.START + multi.END, payload)
        nodes = [{"name": VPS, "type": "ss", "server": "host.invalid", "port": 443}]
        files = {"config.yaml": yaml.safe_dump(runtime).encode(),
                 f"{profile}.yaml": yaml.safe_dump(main).encode(),
                 f"sub_{pid}_on_{profile}.yaml": multi._owned_yaml(pid, yaml.safe_dump({"proxies": nodes}).encode(),
                                                                    profile)}
        if error == "cache":
            files[self.cache_name] = b"proxies: []"
        if error == "matching":
            files[self.cache_name] = files[f"sub_{pid}_on_{profile}.yaml"]
        if error == "missing":
            files.pop(f"sub_{pid}_on_{profile}.yaml")
        if error == "tampered":
            files[f"sub_{pid}_on_{profile}.yaml"] += b" "
        def read(path):
            if path.name not in files:
                raise FileNotFoundError()
            return files[path.name]

        stamp = SimpleNamespace(st_dev=1, st_ino=2, st_size=3, st_mtime_ns=version, st_nlink=1)
        def stat(path):
            if path.name.endswith(".js") or path.name in files:
                return stamp
            raise FileNotFoundError()

        active = ((profile, "script", 12, 23), (1, 2, 3, version), payload["providers"],
                  multi._provider_paths(payload))
        with patch.object(resident, "_script_revision", return_value=active[:2]), \
                patch.object(multi, "_active_mounts", return_value=active) as mounts, \
                patch.object(multi, "read_script", return_value=source), \
                patch.object(multi, "_path", side_effect=lambda root, path: root / path), \
                patch.object(Path, "lstat", stat), patch.object(multi, "_read", side_effect=read), \
                patch("flclash_setup.find_client_root", return_value=self.root), \
                patch("subscription_summary._profile_id", return_value=profile):
            if error == "invalid":
                mounts.side_effect = ValueError("invalid")
            return priority.classic_scope(SETTINGS)

    def sources(self, scope, data=None, order=(STABLE,)):
        data = snapshot() if data is None else data
        return priority.snapshot_sources(data, m.members(data, GROUP), order, scope)

    def test_cross_profile_renamed_or_disambiguated_provider_has_same_key(self):
        for main, label in ((41, "常用"), (42, "[订阅] 常用 (2)")):
            scope = self.scope(main, label=label)
            self.assertEqual(main, scope)
            self.assertFalse(main != scope)
            data = snapshot(main, label)
            sources = self.sources(scope, data)
            self.assertEqual(sources[VPS], STABLE)
            self.assertEqual(sources[CURRENT], priority.provider_key(main, "default"))
            self.assertEqual(priority.ranked([BACKUP, VPS], [STABLE], sources), (VPS, BACKUP))
            self.assertEqual(priority.ranked([BACKUP, VPS], [STABLE], sources, saved=BACKUP), (BACKUP, VPS))

    def test_current_profile_in_resident_ids_uses_default_no_duplicate(self):
        scope = self.scope(change=lambda payload, *_: payload["residentIds"].append(41))
        self.assertEqual(self.sources(scope)[CURRENT], priority.provider_key(41, "default"))
        payload = dict(snapshotOwner=70, profileIds=[], residentIds=[70], providers={})
        self.assertEqual(resident._mounts(70, payload), ())
        data = snapshot(70)
        self.assertEqual(self.sources(70, data)[CURRENT], STABLE)
        data[CURRENT].pop("provider-name")
        self.assertNotIn(CURRENT, self.sources(70, data))
        data[CURRENT]["provider-name"] = ""
        self.assertNotIn(CURRENT, self.sources(70, data))  # A profile number alone is insufficient.

    def test_old_scope_order_remains_local_even_with_same_caption(self):
        old = priority.provider_key(41, "常用")
        self.assertEqual(self.sources(self.scope(), order=[old])[VPS], old)
        second = self.scope(42)
        self.assertNotEqual(self.sources(second, snapshot(42), [old])[VPS], old)
        self.assertNotEqual(self.sources(self.scope(42, pid=71), snapshot(42))[VPS], STABLE)
        self.assertNotEqual(self.sources(self.scope(42, change=lambda p, *_: p.pop("residentIds")),
                                         snapshot(42))[VPS], STABLE)

    def test_unverified_or_mismatched_markers_never_inherit(self):
        for change in (
                lambda p, *_: p.update(snapshotOwner=42),
                lambda p, *_: p.update(residentIds=[True]),
                lambda p, *_: p.update(residentIds=[70, 70]),
                lambda p, *_: p.update(residentIds=[72]),
                lambda p, *_: p.update(localIds=[]),
                lambda p, *_: p["providers"]["常用"].update(path=p["providers"]["本地"]["path"]),
                lambda p, *_: p["providers"]["常用"].update(type="http"),
                lambda p, main, _: main["proxy-providers"].update({"常用": {"type": "file"}}),
                lambda p, main, runtime: runtime.update(secret="wrong"),
                lambda p, main, runtime: runtime["proxy-providers"]["常用"].update(url="https://other.invalid"),
                lambda p, main, runtime: runtime["proxy-providers"]["常用"].update(path="profiles/70.yaml"),
                lambda p, main, runtime: runtime["proxy-providers"].update({"another":
                                                                           runtime["proxy-providers"]["常用"]})):
            with self.subTest(line=change.__code__.co_firstlineno):
                self.assertNotEqual(self.sources(self.scope(change=change))[VPS], STABLE)
        for error in ("missing", "tampered", "invalid"):
            self.assertNotEqual(self.sources(self.scope(error=error))[VPS], STABLE)

    def test_residual_file_must_match_the_approved_snapshot(self):
        self.assertNotEqual(self.sources(self.scope(error="cache"))[VPS], STABLE)
        self.assertEqual(self.sources(self.scope(error="matching"))[VPS], STABLE)

    def test_same_name_different_endpoint_or_unknown_node_does_not_inherit(self):
        scope = self.scope()
        for update in ({"type": "Vless"}, {"server": "other.invalid"}, {"port": 8443},
                       {"provider-name": "本地"}):
            data = snapshot()
            data[VPS].update(update)
            self.assertNotEqual(self.sources(scope, data)[VPS], STABLE)
        data = snapshot()
        data[BACKUP] = dict(data[VPS])
        self.assertNotEqual(self.sources(scope, data)[BACKUP], STABLE)
        data[VPS].update(server="host.invalid", port="443")
        self.assertEqual(self.sources(scope, data)[VPS], STABLE)

    def test_ui_uses_memory_only_and_does_not_edit_existing_order(self):
        legacy = priority.provider_key(41, "常用")
        s = replace(SETTINGS, group_policies={GROUP: {"source_priority": [legacy]}})
        app = SimpleNamespace(data=snapshot(), s=s, independent=False, _priority_scope=self.scope())
        with patch.object(priority, "classic_scope", side_effect=AssertionError("UI read")), \
                patch.object(multi, "_read", side_effect=AssertionError("UI read")):
            replacements = {}
            labels = priority.source_options(app, GROUP, replacements=replacements)
            self.assertEqual(replacements, {STABLE: legacy})
            primary = priority.provider_key(41, "default")
            saved = [primary, legacy]
            self.assertEqual(priority.edit_order(saved, "first", STABLE, labels, replacements=replacements),
                             [STABLE, primary])
            self.assertEqual(priority.edit_order(saved, "append", STABLE, labels, replacements=replacements),
                             [primary, STABLE])
            self.assertEqual(saved, [primary, legacy])
            self.assertEqual(labels[STABLE], "常驻 · 常用")
            self.assertEqual(labels[legacy], "仅本配置 · 常用")
            self.assertEqual(priority.edit_order([], "first", STABLE, labels), [STABLE])
            self.assertEqual(s.group_policies[GROUP]["source_priority"], [legacy])
            app._subscription_identity = 42
            self.assertEqual(priority.source_options(app, GROUP), {})
            app._subscription_identity = 41
            app.s = replace(s, secret="replacement")
            self.assertNotIn(STABLE, priority.source_options(app, GROUP))
            app.s = s
            app.data.origin = ("fixture", 42)
            self.assertEqual(priority.source_options(app, GROUP), {})
            app.connection_stale = True
            self.assertEqual(priority.source_options(app, GROUP), {})

    def test_notification_before_node_refresh_hides_even_local_keys_until_ids_agree(self):
        app = SimpleNamespace(s=SETTINGS, data=snapshot(1), independent=False, _subscription_identity=1)
        before = priority.source_options(app, GROUP)
        self.assertIn(priority.provider_key(1, "常用"), before)
        app._subscription_identity = 2
        with patch.object(priority, "provider_key", side_effect=AssertionError("stale source key")):
            self.assertEqual(priority.source_options(app, GROUP), {})
        app.data = snapshot(2)
        after = priority.source_options(app, GROUP)
        self.assertIn(priority.provider_key(2, "常用"), after)
        self.assertFalse(set(before) & set(after))
        app._home_subscription = SimpleNamespace(current=SimpleNamespace(identity=1))
        self.assertEqual(priority.source_options(app, GROUP), {})
        app._home_subscription.current.identity = 2
        self.assertEqual(priority.source_options(app, GROUP), after)

    def test_snapshot_evidence_disagreement_never_rekeys_remote_controller(self):
        data = snapshot(2)
        data.priority_scope = resident.ClassicScope(1, resident.endpoint(SETTINGS))
        app = SimpleNamespace(s=SETTINGS, data=data, independent=False, _subscription_identity=2)
        self.assertEqual(priority.source_options(app, GROUP), {})
        app.s = replace(SETTINGS, api="https://controller.invalid")
        app._subscription_identity = 1
        self.assertIn(priority.provider_key(("controller", app.s.api), "常用"),
                      priority.source_options(app, GROUP))

    def test_snapshot_origin_revision_and_canceled_residency_do_not_authorize_cross_profile(self):
        class Origin(tuple):
            selected = {}

        data = snapshot()
        data.origin = Origin(("fixture", 41, (2, 3, 1)))
        scope = self.scope()
        self.assertEqual(priority.provider_key(scope, "default"), priority.provider_key(41, "default"))
        app = SimpleNamespace(data=data, s=SETTINGS, independent=False, _priority_scope=scope)
        self.assertIn(STABLE, priority.source_options(app, GROUP))
        data.origin = Origin(("fixture", 41, (2, 3, 2)))
        self.assertNotIn(STABLE, priority.source_options(app, GROUP))
        app._priority_scope = self.scope(version=2, change=lambda payload, *_: payload.pop("residentIds"))
        self.assertNotIn(STABLE, priority.source_options(app, GROUP))

    def test_cross_profile_runtime_failover_never_promotes_new_same_name_subscription(self):
        data = snapshot(42)
        for pid, target in ((70, VPS), (71, BACKUP)):
            scope = self.scope(42, pid=pid)
            after = deepcopy(data)
            after[GROUP]["now"] = target
            api = SimpleNamespace(s=m.settings_for_group(SETTINGS, GROUP), switch=Mock(),
                                  delay={CURRENT: None, BACKUP: 10, VPS: 140}.get,
                                  proxies=Mock(side_effect=[data, after]))
            with patch.object(priority, "classic_scope", return_value=scope):
                out = m.check(api, data, lambda: True, lambda _: None, probe_all=False)
            self.assertEqual(out.current, target)
            api.switch.assert_called_once_with(target)

    def test_worker_revalidates_before_writing_and_keeps_healthy_backup(self):
        scope = self.scope()
        changed = self.scope(version=2)
        self.assertNotEqual(scope, changed)
        self.assertNotEqual(scope, self.scope(error="invalid"))
        for current, live in ((None, scope), (None, changed), (250, scope)):
            data = snapshot()
            after = deepcopy(data)
            after[GROUP]["now"] = VPS
            delays = {CURRENT: current, BACKUP: 205 if current else 50, VPS: 12}
            api = SimpleNamespace(s=m.settings_for_group(SETTINGS, GROUP), delay=delays.get,
                                  switch=Mock(), proxies=Mock(side_effect=[data, after]))
            with patch.object(priority, "classic_scope", side_effect=[scope, live]):
                if live is changed:
                    with self.assertRaises(m.ProbeUnavailable):
                        m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                    api.switch.assert_not_called()
                else:
                    out = m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                    if current:
                        api.switch.assert_not_called()
                        self.assertIsNone(out.switch)
                    else:
                        api.switch.assert_called_once_with(VPS)
                        self.assertEqual(out.current, VPS)

    def test_independent_and_remote_do_not_consult_local_files(self):
        data = snapshot()
        data[VPS]["rw-source-id"] = 123
        self.assertEqual(priority.snapshot_sources(data, (VPS,), [123], independent=True), {VPS: 123})
        with patch("flclash_setup.find_client_root", side_effect=AssertionError("unexpected local read")):
            scope = priority.classic_scope(replace(SETTINGS, api="https://controller.invalid"))
        self.assertNotEqual(self.sources(scope)[VPS], STABLE)


class WorkerReadBudget(unittest.TestCase):
    """Exercise actual marker, ownership, YAML and priority code with in-memory I/O."""
    def setUp(self):
        resident.clear_cache()
        self.addCleanup(resident.clear_cache)
        self.root = FIXTURE_ROOT
        self.files = {}
        self.versions = Counter()
        self.reads = Counter()
        self.script_label = setup.LABEL
        self.db_checks = 0
        self.install(41)
        stack = self.enterContext(ExitStack())
        stack.enter_context(patch.object(setup, "find_client_root", return_value=self.root))
        for module in (setup, subscription_summary):
            stack.enter_context(patch.object(module, "read_preferences", self.preferences))
        stack.enter_context(patch.object(subscription_summary, "_profile_reader", lambda root: nullcontext(self)))
        stack.enter_context(patch.object(multi, "_path", lambda root, path: root / path))
        stack.enter_context(patch.object(Path, "lstat", lambda path: self.stat(self.key(path))))
        stack.enter_context(patch.object(multi, "_read", lambda path: self.read(self.key(path))))
        self.parse = stack.enter_context(patch.object(multi, "_config", wraps=multi._config))

    def preferences(self, root):
        return {}, {"currentProfileId": self.profile}, {"secret": SETTINGS.secret}

    def key(self, path):
        if path.parent.name == "proxies":
            return path.relative_to(self.root).as_posix()
        return path.name

    def cache_path(self, pid=70):
        return f"profiles/providers/{self.profile}/proxies/{pid:032x}"

    def execute(self, query, args=()):
        if query == "PRAGMA user_version":
            result = (23,)
        elif "FROM profiles" in query:
            self.db_checks += 1
            self.assertEqual(args, (self.profile,))
            result = ("file", "script" if self.sid is not None else "standard", self.sid)
        elif "FROM scripts" in query:
            self.assertEqual(args, (self.sid,))
            result = (self.script_label,)
        else:
            self.fail(query)
        return SimpleNamespace(fetchone=lambda: result)

    def stat(self, name):
        if name not in self.files:
            raise FileNotFoundError()
        return SimpleNamespace(st_dev=1, st_ino=1, st_nlink=1, st_size=len(self.files[name]),
                               st_mtime_ns=self.versions[name])

    def read(self, name):
        self.reads[name] += 1
        if name not in self.files:
            raise FileNotFoundError()
        return self.files[name]

    def put(self, name, blob):
        self.files[name] = blob
        self.versions[name] += 1

    def install(self, profile, count=1, *, local=()):
        self.profile, self.sid = profile, profile + 100
        self.put(f"{profile}.yaml", b"proxy-providers: {}\n")
        ids = list(range(70, 70 + count))
        payload = dict(snapshotOwner=profile, profileIds=ids + list(local), residentIds=ids, providers={})
        if local:
            payload["localIds"] = list(local)
        runtime = {"external-controller": "127.0.0.1:9090", "secret": SETTINGS.secret, "proxy-providers": {}}
        for path, pid in multi._provider_paths(payload).items():
            label = f"Example {pid}"
            payload["providers"][label] = {"type": "file", "path": path}
            runtime["proxy-providers"][label] = {"type": "file", "path": self.cache_path(pid)}
            body = f"proxies:\n  - {{name: '{VPS}', type: ss, server: example.invalid, port: 443}}\n".encode()
            self.put(Path(path).name, multi._owned_yaml(pid, body, profile))
        self.put("config.yaml", yaml.safe_dump(runtime).encode())
        header = setup.MARKER + f'[{profile},"standard",null]'
        body = multi.inject_multisub_marker(multi.START + multi.END, payload)
        checksum = hashlib.sha256((header + "\n" + body).encode()).hexdigest()
        self.put(f"{self.sid}.js", f"{header}\n{setup.CONTENT_HASH}{checksum}\n{body}".encode())

    def lookup(self):
        scope = priority.classic_scope(SETTINGS)
        data = snapshot(self.profile, "Example 70")
        return priority.snapshot_sources(data, (VPS,), [STABLE], scope).get(VPS)

    def inline(self, size=10, *, managed=False, mutate=None):
        if not managed:
            self.profile, self.sid = 70, None
        rows = [{"name": f"东京 {i}", "type": "trojan", "server": "example.invalid", "port": 443}
                for i in range(size)]
        primary = {"proxies": deepcopy(rows)}
        runtime = {"external-controller": "127.0.0.1:9090", "secret": SETTINGS.secret, "proxies": deepcopy(rows)}
        if managed:
            runtime["proxy-providers"] = yaml.safe_load(self.files["config.yaml"])["proxy-providers"]
        data = Snapshot({r["name"]: {"name": r["name"], "type": "Trojan", "provider-name": ""} for r in rows})
        if mutate:
            mutate(primary, runtime)
        self.put(f"{self.profile}.yaml", yaml.safe_dump(primary).encode())
        self.put("config.yaml", yaml.safe_dump(runtime, allow_unicode=True).encode())
        data[GROUP] = {"type": "Selector", "now": "东京 0", "all": list(data)}
        return data

    def test_unwrapped_primary_matches_ten_empty_provider_rows_and_panel(self):
        data = self.inline()
        scope = priority.classic_scope(SETTINGS)
        names = m.members(data, GROUP)
        self.assertEqual(len(names), 10)
        self.assertEqual(priority.snapshot_sources(data, names, [STABLE], scope), dict.fromkeys(names, STABLE))
        self.assertEqual(self.parse.call_count, 2)
        self.assertEqual(self.reads, Counter({"config.yaml": 1, "70.yaml": 1}))
        app = SimpleNamespace(s=SETTINGS, data=data, independent=False, _priority_scope=scope)
        data.priority_scope = scope
        with patch.object(multi, "_read", side_effect=AssertionError("no UI reads")):
            self.assertEqual(priority.source_options(app, GROUP), {STABLE: "配置节点"})
        self.assertEqual(priority.classic_scope(SETTINGS), scope)
        self.assertEqual(self.parse.call_count, 2)
        data.origin = ("fixture", 41)
        self.assertFalse(priority.snapshot_sources(data, names, [STABLE], scope))

    def test_vm_shape_includes_inline_and_file_backups_without_changing_provider_order(self):
        for profile, size in ((41, 53), (42, 22)):
            self.install(profile)
            data = self.inline(size, managed=True)
            rows = [{"name": f"备用 {i}", "type": "trojan", "server": "example.invalid", "port": 443}
                    for i in range(10)]
            self.put(f"sub_70_on_{profile}.yaml", multi._owned_yaml(
                70, yaml.safe_dump({"proxies": rows}).encode(), profile))
            for row in rows:
                data[row["name"]] = {"type": "Trojan", "provider-name": "Example 70"}
                data[GROUP]["all"].append(row["name"])
            if profile == 41:
                for i in range(22):
                    name = f"附加 {i}"
                    data[name] = {"type": "Trojan", "provider-name": "Local"}
                    data[GROUP]["all"].append(name)
            names = m.members(data, GROUP)
            scope = priority.classic_scope(SETTINGS)
            sources = priority.snapshot_sources(data, names, [STABLE], scope)
            self.assertEqual(len(sources), 85 if profile == 41 else 32)
            self.assertEqual(Counter(sources.values())[STABLE], 10)
            self.assertEqual(Counter(sources.values())[priority.provider_key(profile, "default")], size)
            self.assertEqual(sources[priority.ranked(names, [STABLE], sources)[0]], STABLE)

    def test_inline_rejects_ambiguous_live_rows_and_untrusted_scopes(self):
        data = self.inline(1)
        scope = priority.classic_scope(SETTINGS)
        name = "东京 0"
        row = data[name]
        for change in ({"type": "Direct"}, {"type": "Selector"}, {"type": "Vless"}, {"all": []},
                       {"server": "other.invalid"}, {"port": 8443}, {"provider": "other"},
                       {"provider-name": None}, {"provider-name": " "}, {"name": "DIRECT"},
                       {"rw-source-id": 70}, {"now": "another"}):
            data[name] = {**row, **change}
            self.assertNotIn(name, priority.snapshot_sources(data, [name], [STABLE], scope), change)
        data[name] = {**row, "provider-name": "foreign"}
        self.assertEqual(priority.snapshot_sources(data, [name], [STABLE], scope)[name],
                         priority.provider_key(70, "foreign"))
        data[name] = row
        for other in (70, None, ("controller", "https://example.invalid"), resident.ClassicScope(70, b"")):
            self.assertFalse(priority.snapshot_sources(data, [name], [STABLE], other))
        self.assertFalse(priority.snapshot_sources(data, [name], [70], scope, independent=True))

    def test_real_empty_provider_shape_supports_failover_and_revokes_changed_file(self):
        for changed in (False, True):
            data = self.inline(2)
            current, target = m.members(data, GROUP)
            after = deepcopy(data)
            after[GROUP]["now"] = target

            def delay(node):
                if node == current:
                    return None
                if changed:
                    self.put("config.yaml", self.files["config.yaml"].replace(b"example.invalid", b"other.invalid"))
                return 110

            api = SimpleNamespace(s=m.settings_for_group(SETTINGS, GROUP), delay=delay, switch=Mock(),
                                  proxies=Mock(side_effect=[data, after]))
            if changed:
                with self.assertRaises(m.ProbeUnavailable):
                    m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                api.switch.assert_not_called()
            else:
                out = m.check(api, data, lambda: True, lambda _: None, probe_all=False)
                api.switch.assert_called_once_with(target)
                self.assertEqual(out.current, target)

    def test_bad_optional_script_does_not_grant_file_or_hide_proven_inline_nodes(self):
        data = self.inline(2, managed=True)
        data[VPS] = {"type": "Shadowsocks", "provider-name": "Example 70"}
        self.put("141.js", self.files["141.js"] + b" ")
        scope = priority.classic_scope(SETTINGS)
        sources = priority.snapshot_sources(data, ("东京 0", "东京 1", VPS), [STABLE], scope)
        self.assertEqual(sources["东京 0"], priority.provider_key(41, "default"))
        self.assertEqual(sources["东京 1"], sources["东京 0"])
        self.assertNotEqual(sources[VPS], STABLE)

    def test_mismatched_runtime_or_invalid_primary_never_proves_inline_origin(self):
        for change in (lambda p, r: r.update(secret="other"),
                       lambda p, r: r.update({"external-controller": "127.0.0.1:9876"}),
                       lambda p, r: r["proxies"][0].update(server="other.invalid"),
                       lambda p, r: p["proxies"][0].update(port=8443),
                       lambda p, r: r["proxies"][0].pop("server"),
                       lambda p, r: p["proxies"][0].pop("server"),
                       lambda p, r: p["proxies"][0].update(type="direct"),
                       lambda p, r: r["proxies"].append(dict(r["proxies"][0])),
                       lambda p, r: p.update({"proxy-groups": [{"name": "东京 0"}]}),
                       lambda p, r: r["proxies"][0].update({"provider-name": "foreign"})):
            data = self.inline(1, mutate=change)
            scope = priority.classic_scope(SETTINGS)
            self.assertFalse(priority.snapshot_sources(data, ["东京 0"], [STABLE], scope),
                             change.__code__.co_firstlineno)
        self.inline(1)
        with patch.object(subscription_summary, "_profile_id", side_effect=[70, 41]):
            self.assertIsNone(priority.classic_scope(SETTINGS))
        self.assertIsNone(priority.classic_scope(replace(SETTINGS, secret="different")))

    def test_cold_warm_and_concurrent_siblings_parse_once_per_file(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda _: self.lookup(), range(4))), [STABLE] * 4)
        self.assertEqual(self.parse.call_count, 3)
        for name in ("41.yaml", "config.yaml", "sub_70_on_41.yaml"):
            self.assertEqual(self.reads[name], 1)
        cold, checks = self.reads.copy(), self.db_checks
        for _ in range(10):
            self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads, cold)
        self.assertEqual(self.parse.call_count, 3)
        self.assertEqual(self.db_checks, checks + 10)

    def test_many_sources_and_single_snapshot_change_do_not_reparse_siblings(self):
        self.install(41, count=20)
        self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.parse.call_count, 22)
        cold = self.reads.copy()
        self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads, cold)
        name = "sub_70_on_41.yaml"
        self.put(name, multi._owned_yaml(70, b"proxies: []\n", 41))
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads - cold, Counter({name: 1}))
        self.assertEqual(self.parse.call_count, 23)

    def test_change_primary_rechecks_scope_and_stale_script_loses_authority(self):
        self.assertEqual(self.lookup(), STABLE)
        self.put(self.cache_path(), b"foreign cache under profile 41")
        self.assertNotEqual(self.lookup(), STABLE)
        cold = self.reads.copy()
        self.install(42)
        self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.parse.call_count, 6)
        self.assertEqual(self.reads["sub_70_on_41.yaml"], cold["sub_70_on_41.yaml"])
        self.assertEqual(self.reads["sub_70_on_42.yaml"], 1)
        before = self.reads.copy()
        self.assertEqual(self.lookup(), STABLE)
        self.script_label = "foreign"
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads, before)
        self.script_label = setup.LABEL
        self.put("142.js", self.files["142.js"] + b" ")
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertEqual(self.parse.call_count, 6)

    def test_first_snapshot_replaced_while_parsing_second_revokes_old_evidence(self):
        self.install(41, count=2)
        read = self.read

        def replace_during_lookup(name):
            if name == "sub_71_on_41.yaml":
                self.put("sub_70_on_41.yaml", multi._owned_yaml(70, b"proxies: []\n", 41))
            return read(name)

        self.read = replace_during_lookup
        self.assertNotEqual(self.lookup(), STABLE)
        self.read = read
        self.assertNotEqual(self.lookup(), STABLE)

    def test_cache_replaced_disappears_or_conflicts_without_reloading_yaml(self):
        name = self.cache_path()
        self.put(name, self.files["sub_70_on_41.yaml"])
        self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads[name], 1)
        self.put(name, b"foreign")
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads[name], 2)
        del self.files[name]
        self.assertEqual(self.lookup(), STABLE)
        self.assertEqual(self.reads[name], 2)
        self.assertEqual(self.parse.call_count, 3)

    def test_runtime_or_main_replaced_only_reparses_changed_file(self):
        self.assertEqual(self.lookup(), STABLE)
        self.put("41.yaml", b"proxy-providers: {Example 70: {type: http}}")
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertEqual(self.parse.call_count, 4)
        self.put("41.yaml", b"proxy-providers: {}")
        self.assertEqual(self.lookup(), STABLE)
        self.put("config.yaml", self.files["config.yaml"].replace(b"type: file", b"type: http"))
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertNotEqual(self.lookup(), STABLE)
        self.assertEqual(self.parse.call_count, 6)
        self.assertEqual(self.reads["sub_70_on_41.yaml"], 1)


if __name__ == "__main__":
    unittest.main()

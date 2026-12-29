"""Classic mode, with a disposable FlClash store and the actual JS template."""

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import quote, unquote

import requests
import yaml

import app_routes
import classic_multisub as multi
import flclash_setup as setup


MAIN, EXTRA, AMAZON = 377850849503743999, 377850849503744000, 377850849503744001
ORIGINAL = 1797421994021047
OTHER = "🚀 节点选择"
DIRECT = ("IP-CIDR,192.0.2.1/32,DIRECT,no-resolve", "IP-CIDR,198.51.100.2/32,DIRECT,no-resolve")
PRIVATE = {
    name: ({"type": "file", "path": "./TokyoPrivate/wg.yaml", "filter": "^Tokyo-Private$"}
           if i == 0 else {"type": "file", "path": f"./TokyoPrivate/{i}.yaml"})
    for i, name in enumerate(["TokyoLocalWG", "PrivateTokyoTCP"] + [f"Private{i}" for i in range(12)])
}
MENU = {
    "Antigravity 出站": ["东京 · AI", "俄勒冈 · AI", "Antigravity · 其他节点"],
    "Codex 出站": ["东京 · Codex", "俄勒冈 · Codex", "Codex · 其他节点"],
    OTHER: ["自建节点", "其他节点"],
}
TEMPLATE = Path(__file__).with_name("installer").joinpath(setup.SCRIPT_NAME).read_text("utf-8-sig")


def legacy_script():
    """The original script is chained by merged_script inside monitorPrevious."""
    return f"""function main(config) {{
  const own = {json.dumps(PRIVATE)};
  const menu = {json.dumps(MENU, ensure_ascii=False)};
  const direct = {json.dumps(DIRECT)};
  const groups = config["proxy-groups"];
  config["proxy-providers"] = {{ ...config["proxy-providers"], ...own }};
  for (const [name, children] of Object.entries(menu)) {{
    let parent = groups.find(g => g.name === name);
    if (!parent) groups.push(parent = {{name, type: "select"}});
    children.forEach((child, i) => groups.push({{
      name: child, type: "select", hidden: true,
      ...(i === children.length - 1 ? {{proxies: config.proxies.map(n => n.name)}} :
          {{use: Object.keys(own).filter((_, n) => n % (children.length - 1) === i)}})
    }}));
    parent.proxies = children;
  }}
  config.rules = [...direct, ...config.rules];
  return config;
}}"""


def nodes(size):
    return [{"name": f"东京 {i}", "type": "trojan", "server": "example.invalid", "port": 443,
             "password": "fixture-credential"} for i in range(size)]


def run_node(test, source, config):
    node = shutil.which("node")
    if not node:
        test.skipTest("Node.js 不可用")
    program = (source + "\nconst input = " + json.dumps(config) + ";\n"
               "Promise.resolve(main(input)).then(result => process.stdout.write(JSON.stringify(result)));")
    result = subprocess.run([node, "-"], input=program, capture_output=True,
                            text=True, encoding="utf-8", timeout=15,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    test.assertEqual(result.returncode, 0, result.stderr)
    return json.loads(result.stdout)


class ProxyIsolation(unittest.TestCase):
    def test_only_typed_nodes_survive_and_names_are_stable(self):
        excluded = ("select", "url-test", "fallback", "load-balance", "relay", "direct",
                    "reject", "pass", "compatible", " DIRECT ", "", "  ", None, 1)
        bad = [{"name": "fake", "type": kind} for kind in excluded]
        bad += [{"name": name, "type": "ss"} for name in ("", "  ", None, 1)]
        bad += [None, 1, [], "text", {"name": "missing type"}, {"type": "ss"}]
        config = {key: "forbidden-extra-field" for key in (
            "rules", "proxy-groups", "listeners", "tun", "external-controller", "secret",
            "script", "sub-rules", "proxy-providers", "dns", "hosts")}
        config["proxies"] = nodes(2) + nodes(2) + bad
        config["proxies"][0]["script"] = config["script"]
        raw = yaml.safe_dump(config).encode()
        args = dict(label="一毛机场", reserved_names=["东京 0", "[一毛机场] 东京 0"])
        proxies, dumped = multi.sanitize_profile_proxies(raw, **args)
        self.assertEqual((proxies, dumped), multi.sanitize_profile_proxies(raw, **args))
        self.assertEqual(yaml.safe_load(dumped), {"proxies": proxies})
        self.assertNotIn(b"forbidden-extra-field", dumped)
        self.assertEqual(len(proxies), 4)
        self.assertEqual(len({p["name"] for p in proxies}.union(args["reserved_names"])), 6)
        self.assertIn("一毛机场", proxies[0]["name"])
        self.assertTrue(all(p["password"] == "fixture-credential" for p in proxies))

    def test_unsafe_yaml_and_oversize_input_rejected(self):
        for raw in (b"proxies: !!python/object:builtins.object {}",
                    b"proxies: [&node {type: ss, name: circular, options: *node}]",
                    b"#" * (16 * 1024**2 + 1)):
            with self.subTest(length=len(raw)), self.assertRaises((ValueError, yaml.YAMLError)):
                multi.sanitize_profile_proxies(raw)

    def test_marker_round_trip_preserves_other_slots_and_managed_hash(self):
        payload = {"profileIds": [AMAZON], "providers": {
            "AMAZON": {"type": "file", "path": f"./monitor_providers/sub_{AMAZON}.yaml"}},
            "privateProviders": {}, "directRules": [], "keepPrivate": False, "flattenPrivate": False}
        source = multi.inject_multisub_marker(TEMPLATE, payload)
        self.assertEqual(multi.extract_multisub_marker(source), payload)
        self.assertEqual(source.count("/* MONITOR_MULTISUB */"), 1)
        self.assertIn("/* MONITOR_APPS */null/* MONITOR_APPS_END */", source)
        managed = setup.merged_script(MAIN, "standard", None, "", source)
        self.assertTrue(setup.managed_copy_unchanged(managed))
        self.assertEqual(multi.extract_multisub_marker(managed), payload)

    def test_js_rechecks_paths_types_and_direct_rules_at_runtime(self):
        payload = {"providers": {
            "traversal": {"type": "file", "path": "./root/../other.yaml"},
            "drive": {"type": "file", "path": "C:/other.yaml"},
            "remote": {"type": "http", "path": "./other.yaml"},
            "existing": {"type": "file", "path": "./replacement.yaml"},
        }, "privateProviders": {"absolute": {"type": "file", "path": "/etc/config"}},
            "keepPrivate": True, "directRules": [
                "MATCH,DIRECT", "IP-CIDR,999.1.2.3/32,DIRECT,no-resolve", "DOMAIN,example.org,DIRECT"]}
        # Simulate invalid JS input separately from Python's path checks.
        source = TEMPLATE.replace("/* MONITOR_MULTISUB */null", "/* MONITOR_MULTISUB */" + json.dumps(payload))
        config = {"proxies": nodes(1), "proxy-providers": {"existing": {"type": "file", "path": "./old.yaml"}}}
        self.assertEqual(run_node(self, source, config), run_node(self, TEMPLATE, config))


class ClassicStoreFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "database.sqlite"
        self.providers = self.root / "monitor_providers"
        self.prefs = self.root / "shared_preferences.json"
        self.prefs.write_text(json.dumps({"flutter.config": json.dumps({
            "currentProfileId": MAIN, "patchClashConfig": {"secret": "", "external-controller": ""}
        })}), encoding="utf-8")
        for directory in ("profiles", "scripts", "TokyoPrivate"):
            (self.root / directory).mkdir()
        for label, entry in PRIVATE.items():
            node = dict(nodes(1)[0], name=label)
            (self.root / entry["path"]).write_bytes(yaml.safe_dump({"proxies": [node]}).encode())
        self.original = self.root / "scripts" / f"{ORIGINAL}.js"
        self.original.write_bytes(legacy_script().replace("\n", "\r\n").encode("utf-8-sig"))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(f"""
                PRAGMA user_version=26;
                CREATE TABLE profiles(id INTEGER PRIMARY KEY, type TEXT, label TEXT, extend_type TEXT,
                                      script_id INTEGER, selected_map TEXT DEFAULT '{{}}', subscription_info TEXT);
                CREATE TABLE scripts(id INTEGER PRIMARY KEY, label TEXT, last_update_time INTEGER);
                INSERT INTO profiles(id,type,label,extend_type,script_id) VALUES
                    ({MAIN},'url','射手座','script',{ORIGINAL}),
                    ({EXTRA},'url','一毛机场','standard',NULL),
                    ({AMAZON},'file','AMAZON','standard',NULL);
                INSERT INTO scripts VALUES ({ORIGINAL},'原覆写',123);
            """)
        self.config = {
            "proxies": nodes(53),
            "proxy-providers": {"existing": {"type": "file", "path": "./existing.yaml"}},
            "proxy-groups": [
                {"name": OTHER, "type": "select", "proxies": ["东京 0"], "use": ["existing"]},
                {"name": "Codex 出站", "type": "select", "proxies": ["东京 1"], "icon": "codex.png"},
                {"name": "用户分组", "type": "select", "proxies": ["东京 2"]}],
            "rules": ["DOMAIN,main.invalid,DIRECT", f"MATCH,{OTHER}"],
        }
        self.profile(MAIN).write_bytes(yaml.safe_dump(self.config).encode())
        self.profile(EXTRA).write_bytes(yaml.safe_dump({
            "proxies": nodes(22), "script": "throw Error('extra-script')", "rules": ["MATCH,REJECT"],
            "listeners": [{"port": 17890}], "tun": {"enable": True}
        }).encode())
        self.profile(AMAZON).write_bytes(yaml.safe_dump({"proxies": nodes(10)}).encode())
        for key, value in (("port_listening", False), ("find_root", self.root), ("find_client_root", self.root)):
            hook = patch.object(setup, key, return_value=value)
            hook.start()
            self.addCleanup(hook.stop)

    def profile(self, pid):
        return self.root / "profiles" / f"{pid}.yaml"

    def provider(self, pid):
        return self.providers / f"sub_{pid}.yaml"

    def state(self):
        return multi.inspect_classic_sources(self.root, MAIN)

    def source(self):
        sid = setup.check_current_profile(self.root)[2]
        return (self.root / "scripts" / f"{sid}.js").read_text("utf-8-sig")

    def apply(self, ids=(EXTRA,), keep=True):
        plan = self.state().make_plan(ids, keep_private=keep, flatten_private=True)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        source = self.source()
        self.assertTrue(setup.managed_copy_unchanged(source))
        self.assertNotIn("const monitorPrevious", source)
        return multi.extract_multisub_marker(source)

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def rewritten(self, ids=(EXTRA,), *, keep=False):
        self.start_runtime(self.apply(ids, keep=keep))

    def start_runtime(self, payload):
        directory = self.root / "profiles" / "providers" / str(MAIN) / "proxies"
        directory.mkdir(parents=True, exist_ok=True)
        self.sources, self.caches, self.live = {}, {}, {}
        paths, providers = {}, {}
        for name, entry in {**payload["providers"], **payload["privateProviders"]}.items():
            source = self.sources[name] = self.root / entry["path"]
            cache = self.caches[name] = paths.setdefault(source, directory / f"{len(paths):032x}")
            providers[name] = dict(entry, path=str(cache))
            self.live[name] = {"vehicleType": "File", "proxies": []}
        self.settings = setup.Settings(api="http://127.0.0.1:9090", secret="fixture")
        self.runtime = self.root / "config.yaml"
        self.running = {"external-controller": "127.0.0.1:9090", "secret": self.settings.secret,
                        "proxy-providers": providers}
        self.runtime.write_text(yaml.safe_dump(self.running), encoding="utf-8")
        self.api = Mock()
        self.api.provider_rows.return_value = self.live
        self.api.request.side_effect = self.reload

    def publish_listeners(self, settings):
        listeners = []
        for name, group, port in setup.ROUTES:
            listener = dict(name=name, type="http", port=port, listen="127.0.0.1")
            listener.update({"rule": "codex-routing"} if name == "codex" else {"proxy": group})
            listeners.append(listener)
        self.running["listeners"] = listeners
        self.running["sub-rules"] = {"codex-routing": [
            *(f"DOMAIN-SUFFIX,{d},DIRECT" for d in settings.domestic_domains),
            *(f"DOMAIN-SUFFIX,{d},Codex 出站" for d in settings.codex_domains),
            "GEOSITE,google,Antigravity 出站", "MATCH,Codex 出站"]}
        self.runtime.write_text(yaml.safe_dump(self.running), encoding="utf-8")

    def reload(self, method, path, *, timeout):
        name = unquote(path.removeprefix("/providers/proxies/"))
        self.assertEqual((method, path, timeout), ("PUT", "/providers/proxies/" + quote(name, safe=""), 6))
        self.assertTrue(self.caches[name].samefile(self.sources[name]))
        self.live[name]["proxies"] = yaml.safe_load(self.caches[name].read_bytes())["proxies"]

    def hydrate(self, **kwargs):
        return multi.hydrate_managed_providers(self.settings, controller=lambda _: self.api,
                                               root=self.root, **kwargs)


class ClassicStore(ClassicStoreFixture):
    def test_hydration_uses_temporary_hardlinks_readonly_db_and_skips_loaded_sources(self):
        self.rewritten((EXTRA, AMAZON))
        # First use on an inline-only profile. No File cache tree exists yet.
        cache_dir = self.caches["AMAZON"].parent
        cache_dir.rmdir()
        cache_dir.parent.rmdir()
        cache_dir.parent.parent.rmdir()
        before = self.snapshot()
        connect = sqlite3.connect
        with patch.object(os, "link", wraps=os.link) as link, patch.object(sqlite3, "connect", wraps=connect) as db:
            result = self.hydrate(profile_id=MAIN)
            self.assertEqual(result.hydrated, {"一毛机场": 22, "AMAZON": 10}, result)
            self.assertEqual(self.hydrate().already_loaded, ("一毛机场", "AMAZON"))
            self.assertEqual(link.call_count, 2)
            self.assertEqual(self.api.request.call_count, 2)
            self.assertTrue(db.called and all("mode=ro" in c.args[0] for c in db.call_args_list))
        self.assertEqual(self.snapshot(), before)

    def test_hydration_checks_live_vehicle_and_post_put_count(self):
        self.rewritten((EXTRA, AMAZON))
        self.live["一毛机场"]["vehicleType"] = "HTTP"
        self.live["foreign"] = {"vehicleType": "File", "proxies": []}
        self.api.request.side_effect = None  # PUT accepted but no nodes materialized.
        result = self.hydrate()
        self.assertEqual(set(result.skipped), {"一毛机场"})
        self.assertEqual(set(result.failed), {"AMAZON"})
        self.assertFalse(result.hydrated)
        self.api.request.assert_called_once_with("PUT", "/providers/proxies/AMAZON", timeout=6)
        self.assertFalse(any(p.exists() for p in self.caches.values()))

    def test_hydration_rejects_new_conflicting_main_source_and_unsafe_labels(self):
        self.rewritten((EXTRA, AMAZON))
        self.config["proxy-providers"]["一毛机场"] = {"type": "file", "path": "./external.yaml"}
        self.profile(MAIN).write_bytes(yaml.safe_dump(self.config).encode())
        result = self.hydrate()
        self.assertEqual(set(result.failed), {"一毛机场"})
        self.assertEqual(result.hydrated, {"AMAZON": 10})
        self.api.request.assert_called_once_with("PUT", "/providers/proxies/AMAZON", timeout=6)
        for name in ("12345678", "密钥", "[订阅] 订阅链接", "Bearer", "https://example.invalid/"):
            self.assertFalse(multi._managed_label(name))
        self.assertTrue(multi._managed_label("[订阅] 一毛机场 (2)"))

    def test_hydration_obeys_controller_retry_after_across_batch(self):
        self.rewritten((EXTRA, AMAZON))
        self.api.request.side_effect = multi.ControllerHTTPError(429, 33)
        with patch.object(multi, "controller_backoff", return_value=0) as backoff:
            result = self.hydrate()
        backoff.assert_called_with(self.settings, "provider", 33)
        self.assertEqual(self.api.request.call_count, 1)
        self.assertEqual(set(result.failed), {"一毛机场"})
        self.assertEqual(set(result.skipped), {"AMAZON"})
        self.assertFalse(any(p.exists() for p in self.caches.values()))

    def test_hydration_requires_a_local_authenticated_controller_and_active_task(self):
        self.rewritten()
        original = self.settings
        with patch.object(multi, "_active_mounts") as active:
            for endpoint, secret in (("https://example.invalid", "fixture"), (original.api, "  ")):
                self.settings = SimpleNamespace(api=endpoint, secret=secret)
                self.assertTrue(self.hydrate().failed)
            self.settings = original
            self.assertTrue(self.hydrate(valid=lambda: False).failed)
            active.assert_not_called()
        self.api.provider_rows.assert_not_called()

    def test_hydration_stops_on_disconnect_or_denied_controller(self):
        self.rewritten((EXTRA, AMAZON))
        for error in (multi.ControllerHTTPError(401), multi.ControllerHTTPError(403),
                      requests.Timeout("private-fixture")):
            with self.subTest(error=type(error).__name__):
                self.api.request.reset_mock()
                self.api.request.side_effect = error
                result = self.hydrate()
                self.assertEqual(self.api.request.call_count, 1)
                self.assertEqual(set(result.failed), {"一毛机场"})
                self.assertEqual(set(result.skipped), {"AMAZON"})
                self.assertNotIn("private-fixture", str(result))
                self.assertFalse(any(p.exists() for p in self.caches.values()))

    def test_hydration_does_not_confirm_an_unrelated_or_placeholder_node(self):
        self.rewritten()
        provider = self.live["一毛机场"]
        for node in ({"type": "Compatible", "name": "placeholder"},
                     {"type": "SS", "name": "other", "provider-name": "foreign"}):
            provider["proxies"] = []
            self.api.request.side_effect = lambda *args, **kwargs: provider.update(proxies=[node])
            result = self.hydrate()
            self.assertFalse(result.hydrated)
            self.assertIn("一毛机场", result.failed)
            self.assertFalse(self.caches["一毛机场"].exists())

    def test_hydration_private_filters_share_one_cache_serially(self):
        pair = {name: {"type": "file", "path": "./TokyoPrivate/wg.yaml", "filter": f"^{name}$"}
                for name in ("PrivateA", "PrivateB")}
        self.original.write_text(legacy_script().replace(json.dumps(PRIVATE), json.dumps(pair)), encoding="utf-8")
        wg = self.root / "TokyoPrivate" / "wg.yaml"
        wg.write_text(yaml.safe_dump({"proxies": [dict(nodes(1)[0], name=name) for name in pair]}),
                      encoding="utf-8")
        self.rewritten((), keep=True)

        def filtered(method, path, *, timeout):
            self.reload(method, path, timeout=timeout)
            name = path.rsplit("/", 1)[1]
            self.live[name]["proxies"] = [p for p in self.live[name]["proxies"] if p["name"] == name]

        self.api.request.side_effect = filtered
        self.assertEqual(len(set(self.caches.values())), 1)
        self.assertEqual(self.hydrate().hydrated, {"PrivateA": 1, "PrivateB": 1})
        self.assertEqual(wg.stat().st_nlink, 1)
        self.assertFalse(self.caches["PrivateA"].exists())

    def test_hydration_rejects_foreign_cache_invalid_target_and_tampered_snapshot(self):
        self.rewritten()
        cache = self.caches["一毛机场"]
        cfg = self.running["proxy-providers"]["一毛机场"]
        with patch.object(os, "link", wraps=os.link) as link:
            for path in (cache.with_name("short"), self.root / cache.name,
                         cache.parent.parent / "other" / cache.name, cache):
                with self.subTest(path=path.name):
                    cfg["path"] = str(path)
                    self.runtime.write_text(yaml.safe_dump(self.running), encoding="utf-8")
                    if path == cache:
                        cache.write_bytes(b"user-data")
                    self.assertIn("一毛机场", self.hydrate().failed)
            self.assertEqual(cache.read_bytes(), b"user-data")
            cache.unlink()
            mount = self.provider(EXTRA)
            mount.write_bytes(mount.read_bytes() + b"# tampered")
            self.assertIn("一毛机场", self.hydrate().failed)
            link.assert_not_called()
        self.api.request.assert_not_called()

    def test_hydration_refuses_symlinked_source_cache_and_junction_parent(self):
        self.rewritten()
        cache, source = self.caches["一毛机场"], self.provider(EXTRA)
        cache.symlink_to(self.profile(EXTRA))
        self.assertTrue(self.hydrate().failed)
        self.assertTrue(cache.is_symlink())
        cache.unlink()
        saved = source.rename(self.root / "saved.yaml")
        source.symlink_to(saved)
        self.assertTrue(self.hydrate().failed)
        source.unlink()
        saved.rename(source)
        with tempfile.TemporaryDirectory(dir=self.root) as redirected:
            cache.parent.rmdir()
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(redirected, str(cache.parent))
            else:
                cache.parent.symlink_to(redirected, target_is_directory=True)
            self.assertTrue(self.hydrate().failed)
            self.assertEqual(list(Path(redirected).iterdir()), [])
        self.api.request.assert_not_called()

    def test_hydration_refuses_wrong_controller_profile_or_changed_override(self):
        self.rewritten()
        self.assertTrue(self.hydrate(profile_id=AMAZON).failed)
        self.running["secret"] = "other-fixture"
        self.runtime.write_text(yaml.safe_dump(self.running), encoding="utf-8")
        self.assertTrue(self.hydrate().failed)
        self.running["secret"] = self.settings.secret
        self.runtime.write_text(yaml.safe_dump(self.running), encoding="utf-8")
        script = self.root / "scripts" / f"{setup.check_current_profile(self.root)[2]}.js"
        script.write_text(self.source() + "\n// edited", encoding="utf-8")
        self.assertTrue(self.hydrate().failed)
        self.api.provider_rows.assert_not_called()
        self.api.request.assert_not_called()

    def test_hydration_refuses_changed_profile_or_config_during_get(self):
        self.rewritten()

        def changed(*, timeout):
            self.runtime.write_bytes(self.runtime.read_bytes() + b"\n# new revision")
            return self.live

        def switched(*, timeout):
            prefs, config, _ = setup.read_preferences(self.root)
            config["currentProfileId"] = AMAZON
            self.prefs.write_text(setup.encode_preferences(prefs, config), encoding="utf-8")
            return self.live

        with patch.object(os, "link", wraps=os.link) as link:
            for callback in (changed, switched):
                self.api.provider_rows.side_effect = callback
                self.assertTrue(self.hydrate().failed)
            link.assert_not_called()
        self.api.request.assert_not_called()

    def test_hydration_does_not_credit_old_profile_after_switch_during_put(self):
        self.rewritten((EXTRA, AMAZON))

        def switched(*args, **kwargs):
            self.reload(*args, **kwargs)
            prefs, config, _ = setup.read_preferences(self.root)
            config["currentProfileId"] = AMAZON
            self.prefs.write_text(setup.encode_preferences(prefs, config), encoding="utf-8")

        self.api.request.side_effect = switched
        result = self.hydrate()
        self.assertTrue(result.failed)
        self.assertFalse(result.hydrated)
        self.assertEqual(self.api.request.call_count, 1)
        self.assertFalse(any(p.exists() for p in self.caches.values()))

    def test_hydration_redacts_put_errors_retries_busy_cleanup_and_preserves_replacement(self):
        self.rewritten()
        cache = self.caches["一毛机场"]
        self.api.request.side_effect = ValueError("https://example.invalid/?secret=fixture-credential")
        unlink, attempts = Path.unlink, []

        def busy(path):
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError
            unlink(path)

        with patch.object(Path, "unlink", busy):
            result = self.hydrate()
        self.assertTrue(result.failed)
        self.assertNotIn("fixture-credential", str(result))
        self.assertNotIn("example.invalid", result.summary())
        self.assertEqual(attempts, [cache, cache])
        self.assertFalse(cache.exists())

        def replace_cache(*args, **kwargs):
            cache.unlink()
            cache.write_bytes(b"user-data")

        self.api.request.side_effect = replace_cache
        self.assertTrue(self.hydrate().failed)
        self.assertEqual(cache.read_bytes(), b"user-data")

    def test_hydration_background_sync_retries_once_refresh_and_rewritten_config_rearm(self):
        import main
        self.rewritten()
        app = object.__new__(main.App)
        app.switch_lock, app._hydration = threading.Lock(), multi.HydrationGuard()
        app.override_cancel, app.closing = None, False
        emit = Mock()
        self.api.proxies.side_effect = lambda: len(self.live["一毛机场"]["proxies"])
        self.api.request.side_effect = None

        def snapshot(**kw):
            return app._connected_proxies(self.api, self.settings, lambda: True, emit, **kw)

        with patch.object(main, "Controller", return_value=self.api), patch.object(multi.time, "monotonic") as clock:
            app.connection_stale = True
            for clock.return_value in (0, 1, 2, 6, 7, 60, 600):
                self.assertEqual(snapshot(), 0)
            self.assertEqual(self.api.request.call_count, 2)
            app.connection_stale = False
            self.api.request.side_effect = self.reload
            self.assertEqual(snapshot(force=True), 22)
            self.assertEqual(snapshot(), 22)
            self.assertEqual(self.api.request.call_count, 3)
            self.live["一毛机场"]["proxies"] = []
            self.runtime.write_bytes(self.runtime.read_bytes() + b"\n# restarted")
            self.assertEqual(snapshot(), 22)
            self.assertEqual(self.api.request.call_count, 4)
            self.live["一毛机场"]["proxies"] = []
            app.connection_stale = True  # Controller restarted without a config rewrite.
            self.assertEqual(snapshot(), 22)
            self.assertEqual(self.api.request.call_count, 5)
            app.independent = True
            self.live["一毛机场"]["proxies"] = []
            self.assertEqual(snapshot(force=True), 0)
            self.assertEqual(self.api.request.call_count, 5)

    def test_hydration_after_override_precedes_live_selector_checks(self):
        import main
        self.rewritten()
        self.publish_listeners(self.settings)
        data = {group: {"type": "Selector", "all": ["Test"], "now": "Test"} for _, group, _ in setup.ROUTES}
        data["Test"] = {"type": "Socks5"}
        data[OTHER] = {"type": "Selector", "all": ["Test"], "now": "Test"}
        self.api.proxies.side_effect = lambda: data if self.live["一毛机场"]["proxies"] else {}
        app = Mock(s=self.settings, data={}, fields={}, config_read_failed=False, override_cancel=None,
                   updating=False, runtime_busy=False, egress_busy=False, diagnostic_busy=False, closing=False,
                   busy=False, form_timer=None, _startup_regions=None, _hydration=multi.HydrationGuard(),
                   switch_lock=threading.Lock())
        app._route_domain_updates.return_value = {}
        app._binding_in_progress.return_value = False
        plan = self.state().make_plan((EXTRA,), keep_private=False)

        def verify_once(root, cancel, progress, **kwargs):
            with patch.object(setup, "port_listening", return_value=True):
                return setup.verify_live(root, **kwargs)

        with patch.multiple(main, find_root=Mock(return_value=self.root), find_executable=Mock(return_value=None),
                            capture_selections=Mock(return_value=(None, "")), Controller=Mock(return_value=self.api),
                            wait_verify=verify_once, verify_applied_routes=Mock()), \
                patch.object(main.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target)), \
                patch.object(setup, "Controller", return_value=self.api):
            main.App.configure_override(app, confirmed=True, multisub=plan)
        event = app.events.put.call_args.args[0]
        self.assertEqual(event[0], "override_done", event[2] if len(event) > 2 else event[1])
        self.assertEqual(event[1][2], data)
        self.assertIn("22", event[2])
        self.assertEqual(self.api.request.call_count, 1)
        self.assertEqual(self.api.proxies.call_count, 3)

    def test_inspect_chained_script_read_only_and_round_trip(self):
        original = self.original.read_bytes()
        setup.change_override(self.root, TEMPLATE)
        initial = self.source()
        self.assertIn("const monitorPrevious", initial)
        self.assertIsNone(multi.extract_multisub_marker(initial))
        before = self.snapshot()
        connect = sqlite3.connect
        queries = []

        def read_only(file, **kwargs):
            self.assertIn("mode=ro", file)
            self.assertTrue(kwargs["uri"])
            db = connect(file, **kwargs)
            db.set_trace_callback(queries.append)
            return db

        with patch.object(sqlite3, "connect", read_only):
            state = self.state()
        self.assertRegex(" ".join(queries).lower(), r"pragma\s+query_only\s*=\s*(on|1)")
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(state.current.identity, MAIN)
        self.assertTrue(state.managed)
        self.assertEqual({p.name: p.node_count for p in state.profiles}, {"射手座": 53, "一毛机场": 22, "AMAZON": 10})
        self.assertEqual(state.extra_profile_ids, ())
        self.assertEqual(state.private_count, 14)
        self.assertEqual(state.private_providers, PRIVATE)
        self.assertEqual(state.direct_rules, DIRECT)
        payload = self.apply()
        self.assertEqual(payload["profileIds"], [EXTRA])
        self.assertEqual(payload["providers"], {
            "一毛机场": {"type": "file", "path": f"./monitor_providers/sub_{EXTRA}.yaml"}})
        self.assertEqual(payload["privateProviders"], PRIVATE)
        self.assertEqual(payload["directRules"], list(DIRECT))
        self.assertTrue(payload["keepPrivate"] and payload["flattenPrivate"])
        self.assertEqual(self.source().splitlines()[0], setup.MARKER + json.dumps([MAIN, "script", ORIGINAL]))
        self.assertNotIn("fixture-credential", self.source())
        self.assertNotIn("extra-script", self.source())
        self.assertFalse(self.provider(AMAZON).exists())
        saved = yaml.safe_load(self.provider(EXTRA).read_bytes())
        self.assertEqual(set(saved), {"proxies"})
        self.assertEqual(len(saved["proxies"]), 22)
        self.assertEqual(len({p["name"] for p in saved["proxies"] + self.config["proxies"]}), 75)
        self.assertEqual(self.state().extra_profile_ids, (EXTRA,))
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(setup.check_current_profile(self.root), (MAIN, "script", ORIGINAL, 26))
        self.assertEqual(self.original.read_bytes(), original)
        self.assertFalse(self.provider(EXTRA).exists())

    def test_node_runtime_flattens_all_five_targets_and_reapplication_is_idempotent(self):
        setup.change_override(self.root, TEMPLATE)
        before = run_node(self, self.source(), self.config)
        self.assertEqual(sum(bool(g.get("hidden")) for g in before["proxy-groups"]), 8)
        self.apply()
        self.config["rules"].insert(0, DIRECT[0])
        flat = run_node(self, self.source(), self.config)
        self.assertEqual(run_node(self, self.source(), flat), flat)
        groups = {g["name"]: g for g in flat["proxy-groups"]}
        self.assertFalse(any(g.get("hidden") for g in groups.values()))
        self.assertEqual(groups["用户分组"], self.config["proxy-groups"][2])
        self.assertEqual(groups["Codex 出站"]["icon"], "codex.png")
        mounted = {"一毛机场", *PRIVATE}
        self.assertEqual(set(flat["proxy-providers"]), {"existing", *mounted})
        for name in (OTHER, *(route[1] for route in setup.ROUTES)):
            use = groups[name]["use"]
            self.assertTrue(mounted.issubset(use), name)
            self.assertEqual(len(use), len(set(use)))
        self.assertIn("existing", groups[OTHER]["use"])
        self.assertEqual(flat["rules"][:2], list(DIRECT))
        self.assertTrue(all(flat["rules"].count(rule) == 1 for rule in DIRECT))
        self.assertNotIn("MATCH,REJECT", flat["rules"])
        self.assertNotIn("tun", flat)

    def test_uncheck_private_and_switch_extras_then_restore(self):
        self.apply((AMAZON, EXTRA))
        mounted = [yaml.safe_load(self.provider(pid).read_bytes())["proxies"] for pid in (AMAZON, EXTRA)]
        self.assertEqual(len({p["name"] for p in self.config["proxies"] + mounted[0] + mounted[1]}), 85)
        spare = self.providers / "user.yaml"
        spare.write_bytes(b"private")
        foreign = self.provider(123)
        foreign.write_bytes(b"unowned")
        payload = self.apply(keep=False)
        self.assertFalse(payload["keepPrivate"] or payload["privateProviders"] or payload["directRules"])
        self.assertFalse(self.provider(AMAZON).exists())
        self.assertEqual(self.state().private_count, 14)
        self.assertFalse(self.state().keep_private)
        output = run_node(self, self.source(), self.config)
        self.assertEqual(set(output["proxy-providers"]), {"existing", "一毛机场"})
        self.assertFalse(set(output["rules"]) & set(DIRECT))
        self.assertFalse(any(g.get("hidden") for g in output["proxy-groups"]))
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(set(self.providers.iterdir()), {spare, foreign})
        self.assertEqual(spare.read_bytes(), b"private")
        self.assertEqual(foreign.read_bytes(), b"unowned")

    def test_schema_26_standard_with_script_id_restores_exact_original_association(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET extend_type='standard' WHERE id=?", (MAIN,))
        original = self.original.read_bytes()
        self.assertEqual(len(self.apply()["privateProviders"]), 14)
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(setup.check_current_profile(self.root), (MAIN, "standard", ORIGINAL, 26))
        self.assertEqual(self.original.read_bytes(), original)
        self.assertFalse(self.provider(EXTRA).exists())

    def test_schema_23_standard_restores_null_script_id(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=23")
            db.execute("UPDATE profiles SET extend_type='standard', script_id=NULL WHERE id=?", (MAIN,))
        self.assertEqual(self.apply()["profileIds"], [EXTRA])
        self.assertEqual(self.source().splitlines()[0], setup.MARKER + json.dumps([MAIN, "standard", None]))
        self.assertTrue(self.provider(EXTRA).is_file())
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(setup.check_current_profile(self.root), (MAIN, "standard", None, 23))
        self.assertFalse(self.provider(EXTRA).exists())
        self.assertEqual(list(self.original.parent.iterdir()), [self.original])

    def test_identical_profile_and_existing_provider_names_remain_distinct(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET label='一毛机场' WHERE id=?", (AMAZON,))
        original = {"type": "file", "path": "./another.yaml"}
        self.config["proxy-providers"]["一毛机场"] = original
        self.profile(MAIN).write_bytes(yaml.safe_dump(self.config).encode())
        payload = self.apply((EXTRA, AMAZON))
        extra = payload["providers"]
        self.assertNotIn("一毛机场", extra)
        self.assertEqual({p["path"] for p in extra.values()},
                         {f"./monitor_providers/sub_{pid}.yaml" for pid in (EXTRA, AMAZON)})
        output = run_node(self, self.source(), self.config)
        self.assertEqual(output["proxy-providers"]["一毛机场"], original)
        for name, entry in extra.items():
            self.assertEqual(output["proxy-providers"][name], entry)
        self.assertEqual(self.apply((EXTRA, AMAZON))["providers"], extra)

    def test_shared_file_is_removed_only_after_the_last_main_profile_detaches(self):
        def activate(pid):
            prefs, config, _ = setup.read_preferences(self.root)
            config["currentProfileId"] = pid
            self.prefs.write_text(setup.encode_preferences(prefs, config), encoding="utf-8")

        # Both main profiles reserve the same names, so their sanitized bytes agree.
        self.profile(AMAZON).write_bytes(self.profile(MAIN).read_bytes())
        self.apply()
        original = self.provider(EXTRA).read_bytes()
        activate(AMAZON)
        second = multi.inspect_classic_sources(self.root, AMAZON)
        setup.change_override(self.root, TEMPLATE, multisub=second.make_plan((EXTRA,)))
        self.assertEqual(self.provider(EXTRA).read_bytes(), original)
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(self.provider(EXTRA).read_bytes(), original)
        activate(MAIN)
        self.assertEqual(self.state().extra_profile_ids, (EXTRA,))
        setup.change_override(self.root, "", restore=True)
        self.assertFalse(self.provider(EXTRA).exists())

    def test_domain_and_app_updates_preserve_mount_and_private_preference(self):
        payload = self.apply(keep=False)
        previous = self.provider(EXTRA).read_bytes()
        # A domain edit is not confirmation to replace the mounted snapshot.
        self.profile(EXTRA).write_bytes(yaml.safe_dump({"proxies": nodes(4)}).encode())
        changed = TEMPLATE.replace("muse.ai", "muse.example.org")
        setup.change_override(self.root, changed, managed_only=True)
        self.assertIn("muse.example.org", self.source())
        self.assertEqual(multi.extract_multisub_marker(self.source()), payload)
        current = app_routes.read_state(self.root)
        install = app_routes.Install(current, current.edit("Browser.exe", "muse"))
        setup.change_override(self.root, changed, apps=install)
        self.assertTrue(app_routes.read_state(self.root).installed)
        self.assertNotIn("const monitorPrevious", self.source())
        self.assertTrue(setup.managed_copy_unchanged(self.source()))
        self.assertEqual(multi.extract_multisub_marker(self.source()), payload)
        self.assertEqual(self.provider(EXTRA).read_bytes(), previous)

    def test_clear_all_extras_and_private_nodes_then_reenable_only_private(self):
        self.apply()
        self.apply((), keep=False)
        self.assertFalse(self.providers.exists())
        self.assertFalse(self.state().keep_private)
        self.assertEqual(self.state().extra_profile_ids, ())
        cleared = run_node(self, self.source(), self.config)
        self.assertEqual(cleared["proxy-providers"], self.config["proxy-providers"])
        self.assertFalse(any(g.get("hidden") for g in cleared["proxy-groups"]))
        payload = self.apply((), keep=True)
        self.assertEqual(payload["privateProviders"], PRIVATE)
        self.assertFalse(payload["providers"])
        self.assertFalse(self.providers.exists())

    def test_domain_save_refuses_redirected_snapshot_and_restore_does_not_follow_link(self):
        self.apply()
        mount, original = self.provider(EXTRA), self.profile(AMAZON)
        before = original.read_bytes()
        mount.unlink()
        mount.symlink_to(original)
        managed = self.source()
        with self.assertRaises((ValueError, OSError)):
            setup.change_override(self.root, TEMPLATE.replace("muse.ai", "muse.example.org"))
        self.assertEqual(self.source(), managed)
        setup.change_override(self.root, "", restore=True)
        self.assertTrue(mount.is_symlink())
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(setup.check_current_profile(self.root)[2], ORIGINAL)

    def test_refuse_external_edit_without_undoing_other_files(self):
        self.apply()
        self.provider(EXTRA).write_bytes(b"proxies: []\n# user change")
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.apply((AMAZON, EXTRA))
        self.assertEqual(self.snapshot(), before)
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(self.provider(EXTRA).read_bytes(), b"proxies: []\n# user change")

    def test_private_rules_precede_subscription_without_breaking_app_route_validation(self):
        self.apply()
        current = app_routes.read_state(self.root)
        install = app_routes.Install(current, current.edit("Browser.exe", "muse"))
        setup.change_override(self.root, TEMPLATE, apps=install)
        output = run_node(self, self.source(), self.config)
        rules = output["rules"]
        for rule in DIRECT:
            self.assertLess(rules.index(rule), rules.index(self.config["rules"][0]))
        rows = []
        for rule in rules:
            kind, *fields = rule.split(",")
            rows.append({"type": kind, "payload": fields[0] if len(fields) > 1 else "",
                         "proxy": fields[1] if len(fields) > 1 else fields[0]})
        app_routes._check_order(app_routes.read_state(self.root), rows)

    def test_reject_commit_rolls_back_created_replaced_and_stale_files(self):
        connect = sqlite3.connect

        class RefuseCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("commit failed")

        def fail_write(file, **kwargs):
            if "mode=rw" in str(file):
                kwargs["factory"] = RefuseCommit
            return connect(file, **kwargs)

        def reject(operation):
            before = self.snapshot()
            with patch.object(sqlite3, "connect", fail_write), self.assertRaisesRegex(sqlite3.OperationalError, "commit failed"):
                operation()
            self.assertEqual(self.snapshot(), before)

        # A normal subscription may exceed the unrelated app-rule manifest limit.
        normal = self.profile(EXTRA).read_bytes()
        large = dict(nodes(1)[0], password="a" * (257 * 1024))
        self.profile(EXTRA).write_bytes(yaml.safe_dump({"proxies": [large]}).encode())
        reject(self.apply)
        self.profile(EXTRA).write_bytes(normal)
        self.apply((EXTRA, AMAZON))
        self.profile(EXTRA).write_bytes(yaml.safe_dump({"proxies": nodes(5)}).encode())
        reject(self.apply)
        reject(lambda: setup.change_override(self.root, "", restore=True))

    def test_refuse_symlinked_yaml_and_managed_directory(self):
        target = self.profile(EXTRA)
        real = target.rename(self.root / "extra.yaml")
        target.symlink_to(real)
        with self.assertRaises((ValueError, OSError)):
            self.apply()
        target.unlink()
        real.rename(target)
        self.providers.symlink_to(self.root / "profiles", target_is_directory=True)
        before = self.snapshot()
        with self.assertRaises((ValueError, OSError)):
            self.apply()
        self.assertEqual(self.snapshot(), before)

    def test_never_stage_main_unknown_or_traversing_profile_ids(self):
        before = self.snapshot()
        for identity in (MAIN, 999999, "../extra", True):
            with self.subTest(identity=identity), self.assertRaises((ValueError, TypeError)):
                setup.change_override(self.root, TEMPLATE, multisub=multi.MultiSubPlan((identity,), True, True))
        self.assertEqual(self.snapshot(), before)

    def test_changed_extra_between_confirmation_and_staging_does_not_get_mounted(self):
        plan = self.state().make_plan((EXTRA,))
        # Same filename, label and count, but new server details.
        path = self.profile(EXTRA)
        path.write_bytes(path.read_bytes().replace(b"example.invalid", b"another.invalid"))
        before = self.snapshot()
        with self.assertRaises(ValueError):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)

    def test_private_file_traversal_and_symlink_cannot_be_flattened(self):
        for path in ("./TokyoPrivate/../profiles/1.yaml", "./TokyoPrivate/linked.yaml"):
            with self.subTest(path=path):
                if "linked" in path:
                    (self.root / path).symlink_to(self.profile(AMAZON))
                script = legacy_script().replace("./TokyoPrivate/wg.yaml", path)
                self.original.write_text(script, encoding="utf-8")
                before = self.snapshot()
                with self.assertRaises((ValueError, OSError)):
                    setup.change_override(self.root, TEMPLATE, multisub=multi.MultiSubPlan((EXTRA,)))
                self.assertEqual(self.snapshot(), before)

    def test_malformed_legacy_map_is_never_evaluated_or_silently_removed(self):
        custom = legacy_script().replace("const own = ", "const own = custom() || ")
        self.original.write_text(custom, encoding="utf-8")
        self.assertEqual(self.state().private_count, 0)
        setup.change_override(self.root, TEMPLATE, multisub=multi.MultiSubPlan((EXTRA,), True, True))
        self.assertIn(custom, self.source())
        self.assertEqual(multi.extract_multisub_marker(self.source())["privateProviders"], {})

    def test_legacy_direct_literals_are_filtered_and_never_executed(self):
        for expr, expected in (
                (f"['{DIRECT[0]}', 'MATCH,REJECT', '{DIRECT[0]}', '{DIRECT[1]}',]", DIRECT),
                (f'["{DIRECT[0]}", runSomething()]', ()),
                (json.dumps([DIRECT[0], "IP-CIDR,256.0.0.0/8,DIRECT,no-resolve", "MATCH,DIRECT"]), DIRECT[:1])):
            with self.subTest(expression=expr):
                self.original.write_text(legacy_script().replace(json.dumps(DIRECT), expr), encoding="utf-8")
                self.assertEqual(self.state().direct_rules, expected)

    def test_credentials_in_profile_label_are_not_reused_in_plan_or_script(self):
        raw = "https://example.invalid/path?token=fixture-credential"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET label=? WHERE id=?", (raw, EXTRA))
        state = self.state()
        plan = state.make_plan((EXTRA,))
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        for text in [plan.confirm_note, self.source(), *(p.name for p in state.profiles)]:
            self.assertNotIn("fixture-credential", text)
            self.assertNotIn("example.invalid", text)

    def test_classic_checkboxes_only_submit_confirmable_drafts_and_reflect_saved_state(self):
        import tkinter as tk
        from subscription_strip import ClassicSources
        from ui_kit import THEMES

        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        app = SimpleNamespace(
            rail=tk.Frame(root), page_host=tk.Frame(root), nav_items=[], pages=[], palette=THEMES["dark"],
            _themed_widgets=[], _bg_frames=[], _card_frames=[], _muted_labels=[], _text_labels=[],
            _wrap_text=Mock(), _button_row=Mock(), switch_client_mode=Mock(), configure_override=Mock(),
            apply_classic_multisub=Mock(),
        )
        pane = ClassicSources(app)
        pane._show_multisub(self.state())
        before = self.snapshot()
        checks = pane.multisub_panel.winfo_children()
        self.assertEqual(len(checks), 4)
        self.assertTrue(all(isinstance(widget, tk.Checkbutton) for widget in checks))
        self.assertEqual(str(checks[0]["state"]), "disabled")
        self.assertTrue(pane.profile_vars[MAIN].get())
        self.assertFalse(pane.profile_vars[EXTRA].get() or pane.profile_vars[AMAZON].get())
        self.assertTrue(pane.keep_private.get())
        self.assertIn("14", checks[-1]["text"])
        next(widget for widget in checks if "一毛机场" in widget["text"]).invoke()
        self.assertIn("75", pane.multisub_summary["text"])
        app.apply_classic_multisub.assert_not_called()
        pane.multisub_apply._on_click()
        app.apply_classic_multisub.assert_called_once()
        plan = app.apply_classic_multisub.call_args.args[0]
        self.assertEqual(plan.extra_profile_ids, (EXTRA,))
        self.assertTrue(plan.keep_private and plan.flatten_private)
        self.assertEqual(plan.action_title, "应用多订阅到 FlClash")
        for word in ("射手座", "53", "一毛机场", "22", "14 个自建来源", "直接加入策略组", "还原"):
            self.assertIn(word, plan.confirm_note)
        self.assertNotIn("AMAZON", plan.confirm_note)
        checks[-1].invoke()
        self.assertIn("应用后将从本配置移除", pane.multisub_summary["text"])
        pane.multisub_apply._on_click()
        plan = app.apply_classic_multisub.call_args.args[0]
        self.assertFalse(plan.keep_private)
        self.assertTrue(plan.flatten_private)
        self.assertEqual(self.snapshot(), before)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        pane._show_multisub(self.state())
        self.assertTrue(pane.profile_vars[EXTRA].get())
        self.assertFalse(pane.keep_private.get())
        self.assertIn("已排除自建来源", pane.multisub_summary["text"])
        self.assertTrue(pane.multisub_apply._disabled)
        pane.multisub_restore._on_click()
        app.configure_override.assert_called_once_with(restore=True, restore_preview=pane.multisub_state)
        del app.apply_classic_multisub
        pane._show_multisub(self.state())
        pane.multisub_panel.winfo_children()[-1].invoke()
        self.assertTrue(pane.multisub_apply._disabled)
        pane._show_multisub(None)
        self.assertTrue(pane.multisub_apply._disabled and pane.multisub_restore._disabled)

    def test_private_filter_preserved_in_js_and_fail_closed_on_invalid_or_missing(self):
        self.apply()
        output = run_node(self, self.source(), self.config)
        self.assertEqual(output["proxy-providers"]["TokyoLocalWG"]["filter"], "^Tokyo-Private$")
        setup.change_override(self.root, "", restore=True)
        # Invalid regex, nested quantifier ReDoS, or unsupported exclude-filter fails closed.
        for bad in ({"type": "file", "path": "./TokyoPrivate/wg.yaml", "filter": "(unclosed"},
                    {"type": "file", "path": "./TokyoPrivate/wg.yaml", "filter": "(a+)+$"},
                    {"type": "file", "path": "./TokyoPrivate/wg.yaml", "exclude-filter": "foo"}):
            mutated = {**PRIVATE, "TokyoLocalWG": bad}
            self.original.write_text(legacy_script().replace(json.dumps(PRIVATE), json.dumps(mutated)), encoding="utf-8")
            self.assertEqual(self.state().private_count, 0)
        # Missing private YAML file fails closed before writing any provider snapshot.
        self.original.write_text(legacy_script(), encoding="utf-8")
        (self.root / "TokyoPrivate" / "wg.yaml").unlink()
        before = self.snapshot()
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.snapshot(), before)

    def test_other_mounts_protects_shared_provider_even_when_script_label_renamed(self):
        self.apply((EXTRA,))
        other_sid = ORIGINAL + 999
        managed_src = self.source()
        (self.root / "scripts" / f"{other_sid}.js").write_text(managed_src, encoding="utf-8")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO scripts (id, label, last_update_time) VALUES (?, ?, ?)",
                       (other_sid, "用户自定义脚本名", 1))
            db.execute("UPDATE profiles SET extend_type='script', script_id=? WHERE id=?", (other_sid, AMAZON))
            shared = multi.other_mounts(self.root, db, MAIN)
        self.assertIn(EXTRA, shared)


class ProviderPublication(unittest.TestCase):
    def test_large_snapshots_late_error_and_exact_compensation(self):
        import app_rules
        from file_ops import atomic_write

        for size in (255 * 1024, 257 * 1024, 1024 * 1024, multi.LIMIT - 1):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = multi._provider_file(root, EXTRA)
                header = b"proxies: [{type: ss, name: Tokyo}]\n#"
                padding = size - len(multi._owned_yaml(EXTRA, header))
                data = multi._owned_yaml(EXTRA, header + b"x" * padding)
                self.assertEqual(len(data), size)
                old = multi._owned_yaml(EXTRA, b"proxies: []\n")

                def fail_late(target, blob, **kwargs):
                    atomic_write(target, blob, **kwargs)
                    raise OSError("post-replace")

                for before in (None, old):
                    if before is not None:
                        path.parent.mkdir(exist_ok=True)
                        path.write_bytes(before)
                    batch = multi.ProviderBatch(root)
                    with patch.object(app_rules, "atomic_write", side_effect=fail_late), self.assertRaises(OSError):
                        batch.write(path, before, data)
                    self.assertEqual(multi._existing(root, EXTRA), data)
                    with self.assertRaises(OSError):
                        batch.check()
                    self.assertTrue(batch.undo())
                    self.assertEqual(multi._existing(root, EXTRA), before)

    def test_uncertain_readback_blocks_commit_and_never_blindly_deletes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = multi._provider_file(root, EXTRA)
            data = multi._owned_yaml(EXTRA, b"proxies: []\n#" + b"x" * (300 * 1024))
            batch = multi.ProviderBatch(root)
            with patch.object(batch, "read_published", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    batch.write(path, None, data)
                with self.assertRaises(OSError):
                    batch.check()
                self.assertFalse(batch.undo())
            self.assertEqual(batch.rollback.unverified, (path,))
            self.assertEqual(path.read_bytes(), data)

    def test_before_rename_failure_and_external_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = multi._provider_file(root, EXTRA)
            data = multi._owned_yaml(EXTRA, b"proxies: []\n#" + b"x" * (300 * 1024))
            batch = multi.ProviderBatch(root)
            with patch("file_ops.replace_staged", side_effect=OSError("busy")), self.assertRaises(OSError):
                batch.write(path, None, data)
            self.assertTrue(batch.undo())
            self.assertFalse(path.exists())
            batch = multi.ProviderBatch(root)
            batch.write(path, None, data)
            path.write_bytes(b"external")
            self.assertFalse(batch.undo())
            self.assertEqual(batch.rollback.conflicts, (path,))
            self.assertEqual(path.read_bytes(), b"external")
            with self.assertRaises(ValueError):
                multi.ProviderBatch(root).write(path, b"external", b"x" * (multi.LIMIT + 1))

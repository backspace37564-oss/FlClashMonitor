"""使用回环模拟控制器运行回归测试。"""
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit

import requests
import yaml

from flclash_setup import ROUTES, SCRIPT_NAME, SetupError, change_override, read_preferences, verify_live
from monitor import _github_get, check_github_update, local_proxy_urls

from monitor import (Controller, Settings, check, discover_controller, is_newer_version,
                     load_settings, normalize_controller_url, parse_version, parse_yaml_controller, region)


class FailoverTest(unittest.TestCase):
    def setUp(self):
        self.current = "JP/01"
        self.delays = {"JP/01":[60], "东京 02":[30], "US-03":[5]}
        self.changes = []
        self.probes = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass

            def answer(self,obj):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(obj).encode())

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer local-test":
                    self.send_error(401)
                    return
                path = urlsplit(self.path).path
                if path == "/proxies":
                    nodes = {n:{"type":"Vmess"} for n in owner.delays}
                    nodes["选择"] = {"type":"Selector","all":list(nodes),"now":owner.current}
                    self.answer({"proxies":nodes})
                else:
                    name = unquote(path[9:-6])
                    owner.probes.append(name)
                    values = owner.delays[name]
                    self.answer({"delay":values.pop(0) if len(values)>1 else values[0]})

            def do_PUT(self):
                if unquote(self.path) != "/proxies/选择":
                    self.send_error(404)
                    return
                owner.current = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["name"]
                owner.changes.append(owner.current)
                self.answer({})
        self.server = ThreadingHTTPServer(("127.0.0.1",0),Handler)
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.settings = Settings(api=f"http://127.0.0.1:{self.server.server_port}", secret="local-test",
                                 group="选择", regions=("日本",))

    def run_check(self, probe_all=True, **opts):
        api = Controller(replace(self.settings,**opts))
        return check(api,api.proxies(),lambda:True,lambda _:None,probe_all=probe_all)

    def test_keep_and_retry(self):
        self.run_check()
        self.delays[self.current] = [0,70]
        self.run_check()
        self.assertEqual(self.changes,[])

    def test_filter_and_recover(self):
        self.delays[self.current] = [1501,0]
        current,values,changed = self.run_check()
        self.assertTrue(changed)
        self.assertEqual(current,"东京 02")
        self.assertNotIn("US-03",values)

    def test_outside_pool(self):
        self.current = "US-03"
        self.run_check(paused=True)
        self.run_check(regions=())
        self.assertFalse(self.changes)
        self.run_check()
        self.assertEqual(self.changes,["东京 02"])

    def test_empty_healthy_pool(self):
        self.delays["JP/01"] = [0]
        self.delays["东京 02"] = [1501]
        self.run_check()
        self.assertFalse(self.changes)

    def test_stable_ip(self):
        mode = {"选择": "稳住 IP"}
        self.delays[self.current] = [2200]
        self.run_check(group_modes=mode, regions=("日本",))
        self.delays[self.current] = [0, 2200]
        self.run_check(group_modes=mode, regions=("日本",))
        self.assertEqual(self.changes, [])
        self.delays[self.current] = [0, 0]
        self.delays["东京 02"] = [0]
        self.run_check(group_modes=mode, regions=("日本",))
        self.assertEqual(self.changes, [])
        self.delays["东京 02"] = [1800]
        self.run_check(group_modes=mode, regions=("日本",))
        self.assertEqual(self.changes, ["东京 02"])
        # 单选切换到另一个国家后，应自动切到该国家节点并稳住
        self.run_check(group_modes=mode, regions=("美国",))
        self.assertEqual(self.current, "US-03")
        self.assertEqual(self.changes, ["东京 02", "US-03"])
        # 未指定地区时回退锁定当前节点所在地区
        self.delays["US-03"] = [2500]
        self.run_check(group_modes=mode, regions=())
        self.assertEqual(self.changes, ["东京 02", "US-03"])

    def test_speed_first(self):
        self.settings = replace(self.settings, speed_delta=0)
        mode = {"选择": "速度优先"}
        self.run_check(group_modes=mode, paused=True)
        self.assertFalse(self.changes)
        self.run_check(group_modes=mode)
        self.assertEqual(self.changes, ["东京 02"])
        self.delays["JP/01"] = [30]
        self.run_check(group_modes=mode)
        self.assertEqual(self.changes, ["东京 02"])
        self.run_check(group_modes=mode, regions=("美国","日本"))
        self.assertEqual(self.current, "US-03")

    def test_quiet_probe(self):
        for mode in ("稳住 IP","阈值切换"):
            with self.subTest(mode=mode):
                self.probes.clear()
                self.run_check(probe_all=False, group_modes={"选择": mode})
                self.assertEqual(self.probes, [self.current])
        self.delays[self.current] = [0,0]
        result = self.run_check(probe_all=False)
        self.assertEqual(self.probes[-3:], ["JP/01","JP/01","东京 02"])
        self.assertEqual((result.switch.old,result.switch.new), ("JP/01","东京 02"))
        self.assertEqual(result.switch.new_delay, 30)

    def test_speed_delta_boundary(self):
        mode = {"选择": "速度优先"}
        self.delays[self.current] = [109]
        result = self.run_check(probe_all=False, group_modes=mode)
        self.assertIsNone(result.switch)
        self.assertIn("东京 02", self.probes)
        self.delays[self.current] = [110]
        result = self.run_check(group_modes=mode)
        self.assertEqual((result.switch.old_delay, result.switch.new_delay), (110,30))
        self.assertIn("80 ms", result.switch.reason)
        self.delays[self.current] = [0,0]
        result = self.run_check(group_modes=mode, speed_delta=5000)
        self.assertEqual(result.current, "JP/01")

    def test_region_aliases(self):
        for name in ("纽约", "SEA-2", "DFW", "ORD", "Virginia", "芝加哥", "NYC01"):
            self.assertEqual(region(name), "美国")
        for name, expected in [("印度尼西亚","印尼"), ("BKK","泰国"), ("Saigon","越南"),
                               ("MNL","菲律宾"), ("Istanbul","土耳其"), ("EZE","阿根廷"),
                               ("ZRH","瑞士"), ("ARN","瑞典"), ("Milan","意大利"),
                               ("MAD","西班牙"), ("GRU","巴西"), ("WAW","波兰"),
                               ("Dublin","爱尔兰"), ("🇲🇽 MX","墨西哥"), ("DXB","阿联酋"),
                               ("SEARCH","其他")]:
            self.assertEqual(region(name), expected)

    def test_config_compatibility(self):
        legacy = {"regions":["日本"], "group":"选择", "future_option":{"v":1}, "paused":True}
        settings = load_settings(legacy)
        self.assertEqual(settings.speed_delta, 80)
        self.assertEqual(settings.regions, ("日本",))
        self.assertEqual(settings.group, "选择")
        self.assertTrue(settings.paused)
        self.assertEqual(load_settings({}), Settings())
        for bad in (-1,5001):
            with self.assertRaises(ValueError):
                load_settings({"speed_delta":bad})

    def test_cancel_before_switch(self):
        api = Controller(self.settings)
        cancel = threading.Event()
        self.delays[self.current] = [0,0]
        def progress(message):
            if message == "正在切换":
                cancel.set()
        result = check(api,api.proxies(),lambda: not cancel.is_set(),progress)
        self.assertIsNone(result.switch)
        self.assertEqual(self.changes, [])

    def test_names(self):
        for name,expected in [("🇯🇵-02","日本"),("Singapore-01","新加坡"),("Australia","澳大利亚"),
                              ("SanJose04","美国"),("BUSINESS","其他"),("狮城","新加坡")]:
            self.assertEqual(region(name),expected)

    def test_controller_discovery(self):
        self.assertEqual(normalize_controller_url("127.0.0.1:9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url(":9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url("0.0.0.0:9097"), "http://127.0.0.1:9097")
        self.assertEqual(normalize_controller_url("[::]:9090"), "http://127.0.0.1:9090")
        self.assertEqual(normalize_controller_url("https://127.0.0.1:9443/"), "https://127.0.0.1:9443")
        self.assertEqual(normalize_controller_url(""), "")

        api, secret = parse_yaml_controller(
            'mixed-port: 7890\nexternal-controller: "127.0.0.1:9090" # comment\nsecret: \'my-sec #1\'\n'
        )
        self.assertEqual((api, secret), ("http://127.0.0.1:9090", "my-sec #1"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                discover_controller([("missing", root / "none.json")])

            disabled = root / "disabled.json"
            disabled.write_text(json.dumps({"external-controller": "", "secret": "x"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                discover_controller([("FlClash", disabled)])

            cfg_json = root / "config.json"
            cfg_json.write_text(json.dumps({"external-controller": "0.0.0.0:9091", "secret": "s123"}), encoding="utf-8")
            self.assertEqual(
                discover_controller([("FlClash 运行配置", cfg_json)]),
                ("http://127.0.0.1:9091", "s123", "FlClash 运行配置"),
            )

            sp = root / "shared_preferences.json"
            sp.write_text(json.dumps({
                "flutter.config": json.dumps({"patchClashConfig": {"external-controller": ":9092", "secret": "pref-sec"}})
            }), encoding="utf-8")
            self.assertEqual(
                discover_controller([("FlClash 应用偏好", sp)]),
                ("http://127.0.0.1:9092", "pref-sec", "FlClash 应用偏好"),
            )

    def test_version_and_update_repo(self):
        self.assertEqual(parse_version("v1.3.0"), (1, 3, 0))
        self.assertEqual(parse_version("1.10.2"), (1, 10, 2))
        self.assertTrue(is_newer_version("v1.4.0", "1.3.0"))
        self.assertTrue(is_newer_version("1.3.1", "1.3"))
        self.assertFalse(is_newer_version("v1.3.0", "1.3.0"))
        self.assertFalse(is_newer_version("1.2.9", "1.3.0"))
        self.assertEqual(load_settings({"update_repo": "owner/repo"}).update_repo, "owner/repo")
        with self.assertRaises(ValueError):
            load_settings({"update_repo": "not-a-repo"})
        ui_s = load_settings({"theme": "light", "view_mode": "table", "hide_timeout": True})
        self.assertEqual((ui_s.theme, ui_s.view_mode, ui_s.hide_timeout), ("light", "table", True))
        for bad in ({"theme": "blue"}, {"view_mode": "grid"}, {"hide_timeout": "yes"}):
            with self.assertRaises(ValueError):
                load_settings(bad)


class OverrideTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = Path(__file__).with_name("installer").joinpath(SCRIPT_NAME).read_text(encoding="utf-8-sig")
        self.db = self.root / "database.sqlite"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""
                PRAGMA user_version=23;
                CREATE TABLE profiles (id INTEGER PRIMARY KEY, type TEXT, extend_type TEXT, script_id INTEGER);
                CREATE TABLE scripts (id INTEGER PRIMARY KEY, label TEXT, last_update_time INTEGER);
                INSERT INTO profiles VALUES (1, 'url', 'script', 11), (2, 'file', 'standard', NULL);
                INSERT INTO scripts VALUES (11, 'Original', 100);
            """)
        (self.root / "scripts").mkdir()
        self.old_script = self.root / "scripts" / "11.js"
        self.old_script.write_text("const main = (config) => config;", encoding="utf-8")
        (self.root / "profiles").mkdir()
        (self.root / "profiles" / "1.yaml").write_text("proxies: []", encoding="utf-8")
        self.prefs = self.root / "shared_preferences.json"
        self.prefs.write_text(json.dumps({"flutter.config": json.dumps({
            "currentProfileId": 1,
            "patchClashConfig": {"external-controller": "", "secret": "", "mixed-port": 7999},
        }), "unrelated": 42}), encoding="utf-8")

    def profiles(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT * FROM profiles ORDER BY id").fetchall()

    @patch("flclash_setup.port_listening", return_value=False)
    def test_install_retry_restore(self, _):
        for version in (23, 26):
            with self.subTest(schema=version):
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute(f"PRAGMA user_version={version}")
                    # From schema 26 the script association governs execution.
                    db.execute("UPDATE profiles SET extend_type=? WHERE id=1",
                               ("standard" if version == 26 else "script",))
                before = self.profiles()
                change_override(self.root, self.source)
                installed = self.profiles()
                self.assertEqual(installed[1], before[1])
                managed = self.root / "scripts" / f"{installed[0][3]}.js"
                rendered = managed.read_text(encoding="utf-8")
                self.assertIn(self.old_script.read_text(encoding="utf-8"), rendered)
                self.assertIn(self.source, rendered)
                prefs, _, controller = read_preferences(self.root)
                self.assertEqual(prefs["unrelated"], 42)
                self.assertEqual(controller["mixed-port"], 7999)
                self.assertEqual(controller["external-controller"], "127.0.0.1:9090")
                self.assertEqual(len(controller["secret"]), 32)

                change_override(self.root, self.source)
                self.assertEqual(self.profiles(), installed)
                self.assertEqual(read_preferences(self.root)[2], controller)
                change_override(self.root, "", restore=True)
                self.assertEqual(self.profiles(), before)
                self.assertEqual(self.old_script.read_text(encoding="utf-8"), "const main = (config) => config;")

    @patch("flclash_setup.port_listening", return_value=True)
    def test_busy_port_preserves_profile(self, _):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        with self.assertRaisesRegex(SetupError, "17890"):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), prefs)

    def test_unknown_db_never_modified(self):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=99")
        with self.assertRaisesRegex(SetupError, "数据格式"):
            change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), prefs)

    @patch("flclash_setup.port_listening", return_value=False)
    def test_failed_preferences_write_rolls_back(self, _):
        before, prefs = self.profiles(), self.prefs.read_bytes()
        from flclash_setup import write_atomic

        def fail_preferences(path, value):
            if path == self.prefs and value != prefs.decode("utf-8"):
                raise PermissionError("fixture")
            write_atomic(path, value)

        with patch("flclash_setup.write_atomic", side_effect=fail_preferences):
            with self.assertRaises(PermissionError):
                change_override(self.root, self.source)
        self.assertEqual(self.profiles(), before)
        self.assertEqual(self.prefs.read_bytes(), prefs)
        self.assertEqual(list(self.old_script.parent.iterdir()), [self.old_script])

    @patch("flclash_setup.port_listening", return_value=True)
    @patch("flclash_setup.Controller")
    def test_live_checks_both_groups_and_ports(self, controller, port):
        controller.return_value.proxies.return_value = {
            **{group: {"type": "Selector", "all": ["Test"], "now": "Test"} for _, group, _ in ROUTES},
            "Test": {"type": "Socks5"},
        }
        config = {"external-controller": "127.0.0.1:9090", "secret": "fixture",
                  "listeners": [dict(name=name, proxy=group, port=number, type="http", listen="127.0.0.1")
                                for name, group, number in ROUTES]}
        (self.root / "config.yaml").write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        self.assertEqual(verify_live(self.root)[:2], ("http://127.0.0.1:9090", "fixture"))
        port.side_effect = lambda number: number == 17890
        with self.assertRaisesRegex(SetupError, "17891.*启动"):
            verify_live(self.root)


class UpdateTest(unittest.TestCase):
    @patch("monitor.local_proxy_urls", return_value=("http://127.0.0.1:7890", "http://127.0.0.1:17890"))
    @patch("monitor.requests.Session")
    def test_proxy_refused_falls_back_to_direct(self, factory, _):
        sessions = []

        def session():
            context = Mock()
            sessions.append(context)
            wrapper = Mock()
            wrapper.__enter__ = Mock(return_value=context)
            wrapper.__exit__ = Mock(return_value=False)
            if len(sessions) < 4:
                context.get.side_effect = requests.exceptions.ProxyError("WinError 10061")
            return wrapper

        factory.side_effect = session
        self.assertIs(_github_get("https://api.github.com/"), sessions[-1].get.return_value)
        self.assertEqual([s.trust_env for s in sessions], [True, False, False, False])
        self.assertEqual([s.get.call_args.kwargs["proxies"] for s in sessions],
                         [None, {"http": "http://127.0.0.1:7890", "https": "http://127.0.0.1:7890"},
                          {"http": "http://127.0.0.1:17890", "https": "http://127.0.0.1:17890"}, None])

    def test_reads_distinct_proxy_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("port: 8877\nmixed-port: 9988\nexternal-controller: 127.0.0.1:9090\n")
            urls = local_proxy_urls([("fixture", config)])
            self.assertEqual(urls[:2], ("http://127.0.0.1:9988", "http://127.0.0.1:8877"))
            self.assertNotIn("http://127.0.0.1:9090", urls)

    @patch("monitor._github_get")
    def test_api_connection_failure_falls_back_to_release_page(self, get):
        get.side_effect = [
            requests.ConnectionError(),
            SimpleNamespace(status_code=200, url="https://github.com/owner/repo/releases/tag/v1.4.0"),
            SimpleNamespace(status_code=200,
                            text='<a href="/owner/repo/releases/download/v1.4.0/FlClashMonitor-Setup-v1.4.0.exe">'),
        ]
        info = check_github_update("owner/repo", "1.3.0")
        self.assertTrue(info.is_installer)
        self.assertEqual(info.asset_name, "FlClashMonitor-Setup-v1.4.0.exe")


if __name__ == "__main__":
    unittest.main()


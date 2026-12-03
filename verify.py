"""使用回环模拟控制器运行回归测试。"""
import json
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
from urllib.parse import unquote, urlsplit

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


if __name__ == "__main__":
    unittest.main()


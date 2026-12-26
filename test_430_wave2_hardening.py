"""Wave-2 hardening regression tests for FlClashMonitor 430 (W1, M1, M2, W2, X1)."""
from __future__ import annotations

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import monitor as m
from standalone import proxy
from standalone.sources import Problem, Sources, checked_redirect


def _node(name, server="1.1.1.1", port=443):
    return {"name": name, "type": "Shadowsocks", "server": server, "port": port}


def _selector(name, now, items):
    return {"name": name, "type": "Selector", "now": now, "all": list(items)}


def _auto(name, now, items):
    return {"name": name, "type": "URLTest", "now": now, "all": list(items)}


class Wave2FlClashTests(unittest.TestCase):
    # --- W1: Proxy Lease Guard (with Claude ProxyEnable=0 variant) ---
    def _build_lease(self):
        old = {
            "ProxyEnable": [0, 4],
            "ProxyServer": ["old.invalid:8080", 1],
            "ProxyOverride": ["localhost", 1],
            "AutoConfigURL": None,
        }
        mine = {
            "ProxyEnable": [1, 4],
            "ProxyServer": ["127.0.0.1:17899", 1],
            "ProxyOverride": ["localhost;127.*;[::1];<local>", 1],
        }
        lease = object.__new__(proxy.Lease)
        lease.path = Mock()
        lease.path.exists.return_value = True
        lease.path.read_bytes.return_value = b"sealed"
        lease.registry = Mock()
        state = {**old, **mine}
        lease.registry.read.side_effect = lambda: copy.deepcopy(state)

        def write(name, value):
            state[name] = copy.deepcopy(value)

        lease.registry.write.side_effect = write
        return lease, old, mine, state

    def test_w1_external_pac_or_override_change_never_written(self):
        for key, value in (
            ("AutoConfigURL", ["https://pac.invalid/a", 1]),
            ("ProxyOverride", ["custom.example", 1]),
        ):
            with self.subTest(key=key):
                lease, old, mine, state = self._build_lease()
                state[key] = value
                before = copy.deepcopy(state)
                with patch.object(proxy, "seal", return_value=json.dumps([old, mine]).encode()):
                    with self.assertRaises(proxy.Problem):
                        lease._release()
                self.assertEqual(state, before)
                lease.registry.write.assert_not_called()
                lease.path.unlink.assert_not_called()

    def test_w1_manual_proxy_disable_still_restores_cleanly(self):
        lease, old, mine, state = self._build_lease()
        state["ProxyEnable"] = [0, 4]  # User turned off proxy in Windows Settings
        with patch.object(proxy, "seal", return_value=json.dumps([old, mine]).encode()):
            msg = lease._release()
        self.assertEqual(msg, "")
        self.assertEqual(state, old)
        lease.path.unlink.assert_called_once()

    def test_w1_partial_acquisition_restores(self):
        lease, old, mine, state = self._build_lease()
        state.update(old)
        state["ProxyServer"] = mine["ProxyServer"]
        with patch.object(proxy, "seal", return_value=json.dumps([old, mine]).encode()):
            lease._release()
        self.assertEqual(state, old)

    # --- M1: Direct sibling preservation during automatic subgroup rotation ---
    def test_m1_rotation_preserves_direct_siblings_before_reconcile(self):
        before = {
            "S": _selector("S", "U", ["U", "L1", "L2"]),
            "U": _auto("U", "L1", ["L1", "L2"]),
            "L1": _node("L1", "1.1.1.1"),
            "L2": _node("L2", "2.2.2.2"),
        }
        after = copy.deepcopy(before)
        after["U"]["now"] = "L2"
        res = m.GroupCheckResult("S", "U", {"U": 50, "L1": 31, "L2": 48}, None, "")
        checked = m.checked_group_results(before, after, {"S": res})["S"]
        self.assertEqual(dict(checked.values), {"L1": 31, "L2": 48})
        self.assertEqual(checked.error, "")

    def test_m1_actual_nested_leaf_still_retires(self):
        before = {
            "S": _selector("S", "Menu", ["Menu"]),
            "Menu": _selector("Menu", "L1", ["L1", "L2"]),
            "L1": _node("L1", "1.1.1.1"),
            "L2": _node("L2", "2.2.2.2"),
        }
        after = copy.deepcopy(before)
        after["Menu"]["now"] = "L2"
        res = m.GroupCheckResult("S", "Menu", {"L1": 31}, None, "")
        checked = m.checked_group_results(before, after, {"S": res})["S"]
        self.assertEqual(dict(checked.values), {})
        self.assertTrue(checked.error)

    # --- M2: check_groups measurement identity tracks automatic exit ---
    def test_m2_check_groups_identity_tracks_automatic_exit(self):
        before = {
            "U": _auto("U", "L1", ["L1", "L2"]),
            "L1": _node("L1", "1.1.1.1"),
            "L2": _node("L2", "2.2.2.2"),
        }
        after = copy.deepcopy(before)
        after["U"]["now"] = "L2"
        coordinator = Mock()
        coordinator.delay.return_value = 42
        settings = m.Settings()
        with patch.object(m, "Controller", side_effect=lambda s: SimpleNamespace(s=s)), \
             patch.object(m, "settings_for_group", return_value=settings):
            for snap in (before, after):
                out = m.check_groups(
                    settings, ["U"], snap, lambda: True, lambda _: None,
                    coordinator=coordinator, allow_switch=False,
                )
                self.assertFalse(out["U"].error)
        first, second = coordinator.delay.call_args_list
        self.assertIsInstance(first.kwargs["identity"], str)
        self.assertNotEqual(first.kwargs["identity"], second.kwargs["identity"])

    # --- W2: Delete active subscription skips broken fallback, never locks out user ---
    def _build_sources(self):
        store = object.__new__(Sources)
        rows = [
            dict(id=i, number=i, blob=str(i) * 32, names=["A"], picks={}, web=False)
            for i in (1, 2, 3)
        ]
        store.data = {"active": 1, "items": rows}
        store.commit = Mock()
        store._cleanup_blob = Mock()
        return store, rows

    def test_w2_delete_skips_unreadable_fallback(self):
        store, rows = self._build_sources()
        store.read = Mock(side_effect=lambda r: (_ for _ in ()).throw(Problem("broken")) if r["id"] == 2 else ("", b"ok"))
        store.delete(rows[0], settings=m.Settings())
        self.assertEqual(store.commit.call_args.args[1], 3)

    def test_w2_delete_commits_none_when_all_fallbacks_broken(self):
        store, rows = self._build_sources()
        store.read = Mock(side_effect=Problem("broken"))
        store.delete(rows[0], settings=m.Settings())
        self.assertIsNone(store.commit.call_args.args[1])

    # --- X1: SSRF-safe redirects (allows CDN cross-host HTTPS, blocks local/private/HTTP) ---
    def test_x1_allows_cross_host_cdn_https(self):
        self.assertEqual(
            checked_redirect("https://sub.example.com/a", "https://cdn.other.net/b"),
            "https://cdn.other.net/b",
        )
        self.assertEqual(
            checked_redirect("https://sub.example.com/a", "/rel/b"),
            "https://sub.example.com/rel/b",
        )

    def test_x1_blocks_plaintext_and_local_private_ssrf(self):
        for target in (
            "http://sub.example.com/b",
            "https://localhost/b",
            "https://foo.local/b",
            "https://127.0.0.1/b",
            "https://10.0.0.1/b",
            "https://192.168.1.1/b",
            "https://169.254.169.254/latest/meta-data/",
            "https://[::1]/b",
            "https://[::ffff:127.0.0.1]/b",
            "https://user@cdn.example.com/b",
            "/bad\nheader",
        ):
            with self.subTest(target=target):
                with self.assertRaises(Problem):
                    checked_redirect("https://sub.example.com/a", target)


if __name__ == "__main__":
    unittest.main()

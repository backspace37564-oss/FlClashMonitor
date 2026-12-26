"""Regression tests for the three-patch integration on RW-release-430.

Run from the repository root:

    python -m unittest -v test_430_three_patch_integration

No controller connection, live user profile or GUI startup is required.
"""

import copy
import errno
import json
import tempfile
import unittest

from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import monitor as m
import config_store as cs
import main as app


def auto_type():
    """Use the production automatic group spelling."""
    for kind in m.AUTO_GROUP_TYPES:
        if kind.lower().replace("-", "").replace("_", "") == "urltest":
            return kind

    raise AssertionError(
        f"AUTO_GROUP_TYPES contains no URLTest type: {m.AUTO_GROUP_TYPES!r}"
    )


AUTO = auto_type()


def node(name, uid=None):
    return {
        "name": name,
        "type": "Shadowsocks",
        "id": uid or f"id-{name}",
        "server": f"{name.lower()}.example.invalid",
        "port": 443,
    }


def selector(name, current, choices, uid=None):
    return {
        "name": name,
        "type": "Selector",
        "id": uid or f"id-{name}",
        "now": current,
        "all": list(choices),
    }


def automatic(name, current, choices, uid=None):
    return {
        "name": name,
        "type": AUTO,
        "id": uid or f"id-{name}",
        "now": current,
        "all": list(choices),
    }


def result(group, current, values, error="", pending=None, switch=None):
    value = m.GroupCheckResult(group, current, values, switch, error)
    if pending is not None:
        value = value._replace(pending=pending)
    return value


def settings_for(*groups):
    """Only supply settings fields directly consumed by the tested function."""
    return SimpleNamespace(
        known_bindings={
            f"test-service-{index}": group
            for index, group in enumerate(groups)
        },
        route_bindings={},
        group_policies={},
    )


def busy_error(path):
    """Inject the Windows sharing-violation condition."""
    exc = PermissionError(
        errno.EACCES,
        "The process cannot access the file",
        str(path),
    )
    exc.winerror = 32
    return exc


class Pending:
    """Controlled acknowledgement boundary for the real display reducer."""

    def __init__(self, confirmed=False):
        self.acknowledged = confirmed
        self.calls = 0
        self.switch = None

    def confirmed(self, proxies, group):
        self.calls += 1
        return self.acknowledged


class DisplayIdentityTests(unittest.TestCase):

    def test_auto_same_name_runtime_id_reload(self):
        proxies = {
            "A": automatic("A", "JP1", ["JP1"]),
            "JP1": node("JP1"),
        }

        old = m._display_identity(proxies, "A")

        proxies["A"]["id"] = "reloaded-auto"

        self.assertNotEqual(old, m._display_identity(proxies, "A"))

    def test_auto_selected_leaf_same_name_reload(self):
        proxies = {
            "A": automatic("A", "JP1", ["JP1"]),
            "JP1": node("JP1", "leaf-v1"),
        }

        old = m._display_identity(proxies, "A")

        proxies["JP1"]["id"] = "leaf-v2"

        self.assertNotEqual(old, m._display_identity(proxies, "A"))

    def test_selector_contains_urltest(self):
        proxies = {
            "S": selector("S", "A", ["A"]),
            "A": automatic("A", "JP1", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }

        old = m._display_identity(proxies, "S")
        proxies["A"]["now"] = "JP2"

        self.assertNotEqual(old, m._display_identity(proxies, "S"))

    def test_select_alias_contains_urltest(self):
        proxies = {
            "S": selector("S", "A", ["A"]),
            "A": automatic("A", "JP1", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }

        proxies["S"]["type"] = "select"

        old = m._display_identity(proxies, "S")
        proxies["A"]["now"] = "JP2"

        self.assertNotEqual(old, m._display_identity(proxies, "S"))

    def test_urltest_contains_selector(self):
        proxies = {
            "A": automatic("A", "S", ["S"]),
            "S": selector("S", "JP1", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }

        old = m._display_identity(proxies, "A")
        proxies["S"]["now"] = "JP2"

        self.assertNotEqual(old, m._display_identity(proxies, "A"))

    def test_parent_selector_auto_three_levels(self):
        proxies = {
            "P": selector("P", "S", ["S"]),
            "S": selector("S", "A", ["A"]),
            "A": automatic("A", "JP1", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }

        old = m._display_identity(proxies, "P")
        proxies["A"]["now"] = "JP2"

        self.assertNotEqual(old, m._display_identity(proxies, "P"))

    def test_intermediate_group_same_name_reload(self):
        proxies = {
            "P": selector("P", "S", ["S"]),
            "S": selector("S", "A", ["A"]),
            "A": automatic("A", "JP1", ["JP1"]),
            "JP1": node("JP1"),
        }

        old = m._display_identity(proxies, "P")
        proxies["S"]["id"] = "selector-reloaded"

        self.assertNotEqual(old, m._display_identity(proxies, "P"))

    def test_cycle_is_bounded_and_deterministic(self):
        proxies = {
            "A": automatic("A", "B", ["B"]),
            "B": selector("B", "A", ["A"]),
        }

        route = m._display_route(proxies, "A")

        self.assertEqual(len(route), 3)
        self.assertEqual(route[-1][1], "<cycle>")

        first = m._display_identity(proxies, "A")
        second = m._display_identity(proxies, "A")

        self.assertEqual(first, second)

        proxies["B"]["now"] = "B"

        self.assertNotEqual(first, m._display_identity(proxies, "A"))

    def test_missing_target_cannot_equal_restored_target(self):
        proxies = {
            "A": automatic("A", "JP1", ["JP1"]),
        }

        missing = m._display_identity(proxies, "A")
        proxies["JP1"] = node("JP1")

        self.assertNotEqual(missing, m._display_identity(proxies, "A"))

    def test_deep_route_not_truncated_at_five(self):
        proxies = {}

        for index in range(8):
            name = f"G{index}"
            target = f"G{index + 1}" if index < 7 else "JP1"
            proxies[name] = selector(name, target, [target])

        proxies["JP1"] = node("JP1")

        old = m._display_identity(proxies, "G0")
        proxies["JP1"]["id"] = "changed-deep-leaf"

        self.assertNotEqual(old, m._display_identity(proxies, "G0"))

    def test_all_production_automatic_types(self):
        for kind in m.AUTO_GROUP_TYPES:
            with self.subTest(kind=kind):
                proxies = {
                    "A": automatic("A", "JP1", ["JP1", "JP2"]),
                    "JP1": node("JP1"),
                    "JP2": node("JP2"),
                }

                proxies["A"]["type"] = kind

                old = m._display_identity(proxies, "A")
                proxies["A"]["now"] = "JP2"

                self.assertNotEqual(old, m._display_identity(proxies, "A"))

    def test_non_active_sibling_identity_remains_independent(self):
        proxies = {
            "P": selector("P", "S", ["S", "HK1"]),
            "S": selector("S", "JP1", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
            "HK1": node("HK1"),
        }

        before = m._display_keyer(proxies, "P", {})("HK1")

        proxies["S"]["now"] = "JP2"

        after = m._display_keyer(proxies, "P", {})("HK1")

        self.assertEqual(before, after)

    def test_inflight_auto_route_change_retires_sample(self):
        before = {
            "A": automatic("A", "S", ["S"]),
            "S": selector("S", "JP1", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }

        after = copy.deepcopy(before)
        after["S"]["now"] = "JP2"

        checked = m.checked_group_results(
            before,
            after,
            {"A": result("A", "S", {"A": 63})},
        )

        self.assertEqual(dict(checked["A"].values), {})

    def test_inflight_stable_auto_route_keeps_sample(self):
        before = {
            "A": automatic("A", "S", ["S"]),
            "S": selector("S", "JP1", ["JP1"]),
            "JP1": node("JP1"),
        }

        checked = m.checked_group_results(
            before,
            copy.deepcopy(before),
            {"A": result("A", "S", {"A": 63})},
        )

        self.assertEqual(dict(checked["A"].values), {"A": 63})

    def test_confirmed_switch_leaf_to_subgroup_preserves_new_exit_sample(self):
        """Claude Round-2 catch: confirmed switch Leaf->Subgroup must NOT drop newly confirmed exit."""
        before = {
            "S": selector("S", "LeafA", ["LeafA", "SubB"]),
            "LeafA": node("LeafA"),
            "SubB": automatic("SubB", "JP2", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }
        after = copy.deepcopy(before)
        after["S"]["now"] = "SubB"
        pending = Pending(True)
        pending.switch = SimpleNamespace(new="SubB")
        checked = m.checked_group_results(
            before,
            after,
            {"S": result("S", "LeafA", {"SubB": 44}, error="等待确认", pending=pending)},
        )
        self.assertEqual(checked["S"].current, "SubB")
        self.assertIsNone(checked["S"].pending)
        self.assertEqual(dict(checked["S"].values), {"SubB": 44})

    def test_direct_leaf_sibling_survives_nested_auto_rotation(self):
        """Claude Round-2 catch: S->URLTest U->L1 where L1 is ALSO direct sibling of S keeps L1 sample on reconcile."""
        proxies = {
            "S": selector("S", "U", ["U", "L1", "L2"]),
            "U": automatic("U", "L1", ["L1", "L2"]),
            "L1": node("L1"),
            "L2": node("L2"),
        }
        settings = settings_for("S")
        with patch.object(m, "group_policy", return_value={"probe_url": "https://example.invalid/204", "threshold": 1500}):
            prev = m.reconcile_group_measurements(
                proxies, {}, {"S": result("S", "U", {"U": 50, "L1": 31, "L2": 48})}, settings=settings
            )
            self.assertEqual(dict(prev["S"].values), {"U": 50, "L1": 31, "L2": 48})
            proxies["U"]["now"] = "L2"
            curr = m.reconcile_group_measurements(proxies, prev, {}, settings=settings)
        # U's active route rotated L1->L2 so U sample retires; direct leaf siblings L1 & L2 stay valid!
        self.assertNotIn("U", curr["S"].values)
        self.assertEqual(curr["S"].values["L1"], 31)
        self.assertEqual(curr["S"].values["L2"], 48)

    def test_checked_group_results_preserves_display_samples_type(self):
        """Claude Round-2 catch: filtering in checked_group_results must not downgrade _DisplaySamples."""
        before = {
            "S": selector("S", "U", ["U", "L3"]),
            "U": automatic("U", "L1", ["L1", "L2"]),
            "L1": node("L1"),
            "L2": node("L2"),
            "L3": node("L3"),
        }
        after = copy.deepcopy(before)
        after["U"]["now"] = "L2"
        keyer = m._display_keyer(before, "S", {})
        ds = m._DisplaySamples(keyer, {"U": 50, "L3": 31}, {}, {"U": 999.0, "L3": 999.0}, float("inf"), ("url", 1500, False))
        checked = m.checked_group_results(before, after, {"S": result("S", "U", ds)})
        self.assertIsInstance(checked["S"].values, m._DisplaySamples)
        self.assertEqual(checked["S"].values.scope, ("url", 1500, False))
        self.assertNotIn("U", checked["S"].values)
        self.assertEqual(checked["S"].values["L3"], 31)


class DisplayReconciliationTests(unittest.TestCase):

    def setUp(self):
        # Isolate service-specific policy configuration. The actual display
        # reducer, identity, deadlines and sample sharing remain production code.
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        self.stack.enter_context(
            patch.object(
                m,
                "group_policy",
                return_value={
                    "probe_url": "https://example.invalid/generate_204",
                    "threshold": 1500,
                },
            )
        )

        self.proxies = {
            "A": automatic("A", "JP1", ["JP1", "JP2"]),
            "Source": selector("Source", "JP2", ["JP1", "JP2"]),
            "JP1": node("JP1"),
            "JP2": node("JP2"),
        }

    def reconcile(self, previous, updates, settings, **kwargs):
        return m.reconcile_group_measurements(
            self.proxies,
            previous,
            updates,
            settings=settings,
            **kwargs,
        )

    def test_bound_auto_switch_same_frame_with_reference(self):
        settings = settings_for("A", "Source")

        previous = self.reconcile(
            {},
            {
                "A": result("A", "JP1", {"A": 180}),
                "Source": result("Source", "JP2", {"JP2": 62}),
            },
            settings,
        )

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(previous, {}, settings)

        self.assertIn("A", current)
        self.assertEqual(current["A"].current, "JP2")
        self.assertEqual(dict(current["A"].values), {"A": 62})
        self.assertEqual(current["A"].values.own, {})
        self.assertIsNone(current["A"].switch)

    def test_bound_auto_switch_without_reference_keeps_card(self):
        settings = settings_for("A")

        previous = {
            "A": result("A", "JP1", {"A": 180}),
        }

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(previous, {}, settings)

        self.assertIn("A", current)
        self.assertEqual(current["A"].current, "JP2")
        self.assertEqual(dict(current["A"].values), {})

    def test_unbound_auto_switch_drops_card(self):
        settings = settings_for("Source")

        previous = {
            "A": result("A", "JP1", {"A": 180}),
        }

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(previous, {}, settings)

        self.assertNotIn("A", current)

    def test_no_settings_preserves_unbound_behavior(self):
        previous = {
            "A": result("A", "JP1", {"A": 180}),
        }

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(previous, {}, None)

        self.assertNotIn("A", current)

    def test_reserved_groups_do_not_gain_auto_placeholder(self):
        for group in ("DIRECT", "GLOBAL", "REJECT"):
            with self.subTest(group=group):
                self.proxies[group] = automatic(
                    group, "JP2", ["JP1", "JP2"]
                )

                current = self.reconcile(
                    {group: result(group, "JP1", {group: 99})},
                    {},
                    settings_for(group),
                )

                self.assertNotIn(group, current)

    def test_pending_survives_auto_switch(self):
        pending = Pending(False)
        settings = settings_for("A")

        previous = {
            "A": result(
                "A", "JP1", {"A": 180},
                error="等待控制器确认",
                pending=pending,
            ),
        }

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(previous, {}, settings)

        self.assertIs(current["A"].pending, pending)
        self.assertEqual(current["A"].error, "等待控制器确认")
        self.assertEqual(current["A"].current, "JP2")
        self.assertEqual(dict(current["A"].values), {})
        self.assertGreaterEqual(pending.calls, 1)

    def test_confirmed_pending_clears_on_idle_sync(self):
        pending = Pending(True)

        previous = {
            "A": result(
                "A", "JP1", {"A": 180},
                error="等待控制器确认",
                pending=pending,
            ),
        }

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(previous, {}, settings_for("A"))

        self.assertIsNone(current["A"].pending)
        self.assertIsNone(current["A"].switch)
        self.assertEqual(current["A"].error, "")
        self.assertEqual(current["A"].current, "JP2")
        self.assertEqual(pending.calls, 1)

    def test_pending_not_acknowledged_by_display_update_frame(self):
        pending = Pending(True)

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(
            {},
            {
                "A": result(
                    "A", "JP1", {"A": 180},
                    error="等待控制器确认",
                    pending=pending,
                ),
            },
            settings_for("A"),
        )

        self.assertIs(current["A"].pending, pending)
        self.assertEqual(pending.calls, 0)
        self.assertEqual(dict(current["A"].values), {})

    def test_stale_update_does_not_erase_prior_pending(self):
        pending = Pending(False)

        previous = {
            "A": result(
                "A", "JP1", {"A": 180},
                error="等待确认",
                pending=pending,
            ),
        }

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(
            previous,
            {"A": result("A", "JP1", {"A": 999})},
            settings_for("A"),
        )

        self.assertIs(current["A"].pending, pending)
        self.assertEqual(current["A"].error, "等待确认")
        self.assertEqual(dict(current["A"].values), {})

    def test_pending_without_error_cannot_borrow_success(self):
        pending = Pending(False)

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(
            {
                "A": result("A", "JP1", {"A": 180}, pending=pending),
            },
            {
                "Source": result("Source", "JP2", {"JP2": 48}),
            },
            settings_for("A", "Source"),
        )

        self.assertIs(current["A"].pending, pending)
        self.assertEqual(dict(current["A"].values), {})

    def test_stale_switch_notification_not_replayed(self):
        stale_switch = SimpleNamespace(new="JP1")

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(
            {
                "A": result(
                    "A", "JP1", {"A": 180},
                    switch=stale_switch,
                ),
            },
            {},
            settings_for("A"),
        )

        self.assertIsNone(current["A"].switch)
        self.assertEqual(current["A"].current, "JP2")

    def test_fresh_error_not_silently_deleted(self):
        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(
            {},
            {
                "A": result(
                    "A", "JP1", {"A": 180},
                    error="本轮测速失败",
                ),
            },
            settings_for("A"),
        )

        self.assertEqual(current["A"].error, "本轮测速失败")
        self.assertEqual(dict(current["A"].values), {})

    def test_same_name_reload_retires_own_sample(self):
        settings = settings_for("A")

        previous = self.reconcile(
            {},
            {"A": result("A", "JP1", {"A": 180})},
            settings,
        )

        self.assertEqual(dict(previous["A"].values), {"A": 180})

        self.proxies["JP1"]["id"] = "new-runtime-id"

        current = self.reconcile(previous, {}, settings)

        self.assertIn("A", current)
        self.assertEqual(dict(current["A"].values), {})

    def test_nested_automatic_route_change_retires_sample(self):
        self.proxies["A"] = automatic("A", "S", ["S"])
        self.proxies["S"] = selector(
            "S", "JP1", ["JP1", "JP2"]
        )

        settings = settings_for("A")

        previous = self.reconcile(
            {},
            {"A": result("A", "S", {"A": 81})},
            settings,
        )

        self.assertEqual(dict(previous["A"].values), {"A": 81})

        self.proxies["S"]["now"] = "JP2"

        current = self.reconcile(previous, {}, settings)

        self.assertEqual(dict(current["A"].values), {})

    def test_manual_nested_parent_and_auto_coexist(self):
        self.proxies["P"] = selector("P", "Menu", ["Menu"])
        self.proxies["Menu"] = selector(
            "Menu", "JP1", ["JP1", "JP2"]
        )

        settings = settings_for("P", "A")

        def choices(data, group, options):
            if group == "P":
                return {"Menu": data["Menu"]["now"]}
            return {}

        with patch.object(m, "nested_choices", side_effect=choices):
            self.assertEqual(
                m.nested_node(self.proxies, "P", settings),
                "JP1",
            )

            self.assertEqual(
                m.measurement_members(self.proxies, "P", settings),
                ["JP1"],
            )

            current = self.reconcile(
                {},
                {
                    "P": result(
                        "P", "Menu",
                        {"JP1": 55, "JP2": 999, "Menu": 777},
                    ),
                    "A": result("A", "JP1", {"A": 83}),
                },
                settings,
            )

            self.assertEqual(dict(current["P"].values), {"JP1": 55})
            self.assertEqual(dict(current["A"].values), {"A": 83})

            self.assertEqual(current["P"].current, "Menu")
            self.assertEqual(current["A"].current, "JP1")

            self.proxies["Menu"]["now"] = "JP2"

            updated = self.reconcile(current, {}, settings)

            self.assertNotIn("JP1", updated["P"].values)
            self.assertEqual(dict(updated["A"].values), {"A": 83})

    def test_same_leaf_via_different_manual_branch_is_retired(self):
        self.proxies["P"] = selector(
            "P", "MenuA", ["MenuA", "MenuB"]
        )

        self.proxies["MenuA"] = selector("MenuA", "JP1", ["JP1"])
        self.proxies["MenuB"] = selector("MenuB", "JP1", ["JP1"])

        settings = settings_for("P")

        with patch.object(
            m,
            "nested_choices",
            return_value={"MenuA": "JP1", "MenuB": "JP1"},
        ):
            previous = self.reconcile(
                {},
                {"P": result("P", "MenuA", {"JP1": 87})},
                settings,
            )

            self.assertEqual(dict(previous["P"].values), {"JP1": 87})

            self.proxies["P"]["now"] = "MenuB"

            current = self.reconcile(previous, {}, settings)

            self.assertEqual(current["P"].current, "MenuB")
            self.assertEqual(dict(current["P"].values), {})

    def test_partial_retest_preserves_direct_siblings(self):
        settings = settings_for("Source")

        previous = self.reconcile(
            {},
            {
                "Source": result(
                    "Source", "JP2", {"JP1": 101, "JP2": 85},
                ),
            },
            settings,
        )

        current = self.reconcile(
            previous,
            {"Source": result("Source", "JP2", {"JP2": 66})},
            settings,
            current_only=True,
        )

        self.assertEqual(
            dict(current["Source"].values),
            {"JP1": 101, "JP2": 66},
        )

    def test_borrowed_value_does_not_become_own(self):
        settings = settings_for("A", "Source")
        self.proxies["A"]["now"] = "JP2"

        first = self.reconcile(
            {},
            {
                "Source": result("Source", "JP2", {"JP2": 58}),
            },
            settings,
        )

        self.assertEqual(dict(first["A"].values), {"A": 58})
        self.assertEqual(first["A"].values.own, {})

        second = self.reconcile(
            first,
            {"Source": result("Source", "JP2", {})},
            settings,
        )

        self.assertEqual(dict(second["A"].values), {})

    def test_protected_service_cannot_borrow(self):
        if not m.RELIABILITY_ROUTES:
            self.skipTest("No reliability routes in this configuration")

        settings = settings_for("A", "Source")
        route = next(iter(m.RELIABILITY_ROUTES))
        settings.route_bindings[route] = "A"

        self.proxies["A"]["now"] = "JP2"

        current = self.reconcile(
            {},
            {
                "Source": result("Source", "JP2", {"JP2": 58}),
            },
            settings,
        )

        self.assertEqual(dict(current["A"].values), {})

    def test_reference_expiry_not_extended_by_idle_sync(self):
        settings = settings_for("A", "Source")
        self.proxies["A"]["now"] = "JP2"

        with patch.object(m.time, "monotonic", return_value=100.0):
            first = self.reconcile(
                {},
                {"Source": result("Source", "JP2", {"JP2": 58})},
                settings,
            )

        self.assertEqual(dict(first["A"].values), {"A": 58})

        with patch.object(
            m.time,
            "monotonic",
            return_value=101.0 + m.REFERENCE_LIFETIME,
        ):
            second = self.reconcile(first, {}, settings)

        self.assertEqual(dict(second["A"].values), {})


class ConfigRestoreTests(unittest.TestCase):

    def setUp(self):
        self.current = replace(
            m.Settings(),
            extra={
                "future_keep": {
                    "items": [{"value": 1}],
                },
                "future_replace": {
                    "version": 1,
                    "values": ["current"],
                },
            },
        )

    def restore(self, **fields):
        # A recognized Settings field is required by decode_config().
        raw = {"api": self.current.api}
        raw.update(fields)

        return cs.restore_candidate(
            self.current,
            json.dumps(raw, ensure_ascii=False).encode("utf-8"),
        )

    def test_current_local_extension_beats_older_backup_collision_while_adding_new(self):
        """Reconciled with upstream test_regressions.py:910: newer local extensions are preserved on collision."""
        candidate = self.restore(
            extra={
                "future_replace": {
                    "version": 2,
                    "values": ["backup"],
                },
                "foreign_from_backup": {"ok": True},
            },
        )

        self.assertEqual(
            candidate.extra["future_replace"],
            {"version": 1, "values": ["current"]},
        )
        self.assertEqual(candidate.extra["foreign_from_backup"], {"ok": True})
        self.assertEqual(
            candidate.extra["future_keep"],
            {"items": [{"value": 1}]},
        )

    def test_top_level_unknown_preserves_current_extra_on_collision_and_imports_new(self):
        candidate = self.restore(
            future_replace={
                "version": 3,
                "values": ["top-level"],
            },
            brand_new_key={"v": 7},
        )

        self.assertEqual(
            candidate.extra["future_replace"],
            {"version": 1, "values": ["current"]},
        )
        self.assertEqual(candidate.extra["brand_new_key"], {"v": 7})

    def test_top_level_unknown_wins_over_legacy_extra_for_new_key(self):
        candidate = self.restore(
            brand_new_conflict={"version": 4},
            extra={"brand_new_conflict": {"version": 2}},
        )

        self.assertEqual(
            candidate.extra["brand_new_conflict"],
            {"version": 4},
        )

    def test_missing_extra_preserves_current_extensions(self):
        candidate = self.restore()

        self.assertEqual(candidate.extra, self.current.extra)
        self.assertIsNot(candidate.extra, self.current.extra)

    def test_nested_current_values_are_not_shared(self):
        candidate = self.restore(
            extra={"future_new": {"enabled": True}},
        )

        original = copy.deepcopy(self.current.extra)

        self.assertIsNot(
            candidate.extra["future_keep"],
            self.current.extra["future_keep"],
        )

        self.assertIsNot(
            candidate.extra["future_keep"]["items"],
            self.current.extra["future_keep"]["items"],
        )

        self.assertIsNot(
            candidate.extra["future_keep"]["items"][0],
            self.current.extra["future_keep"]["items"][0],
        )

        candidate.extra["future_keep"]["items"][0]["value"] = 999
        candidate.extra["future_keep"]["items"].append({"value": 2})

        self.assertEqual(self.current.extra, original)

    def test_current_mutation_does_not_change_candidate(self):
        candidate = self.restore()

        before = copy.deepcopy(candidate.extra)

        self.current.extra["future_keep"]["items"][0]["value"] = 777

        self.assertEqual(candidate.extra, before)

    def test_independent_restore_calls_do_not_share_references(self):
        first = self.restore(extra={"future_new": {"items": [1, 2]}})
        second = self.restore(extra={"future_new": {"items": [1, 2]}})

        first.extra["future_new"]["items"].append(3)

        self.assertEqual(second.extra["future_new"]["items"], [1, 2])

    def test_invalid_extra_is_rejected(self):
        for invalid in (None, [], 1, "invalid", True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    self.restore(extra=invalid)

    def test_current_presentation_shadow_does_not_override_setting(self):
        current = replace(
            self.current,
            extra={
                **self.current.extra,
                "reduce_motion": not self.current.reduce_motion,
            },
        )

        merged = cs._merge_backup(current, {"api": current.api})

        self.assertEqual(
            merged["reduce_motion"],
            current.reduce_motion,
        )

    def test_legacy_presentation_field_migrates(self):
        expected = not self.current.reduce_motion

        merged = cs._merge_backup(
            self.current,
            {
                "api": self.current.api,
                "extra": {"reduce_motion": expected},
            },
        )

        self.assertEqual(merged["reduce_motion"], expected)

    def test_explicit_presentation_field_beats_legacy_shadow(self):
        merged = cs._merge_backup(
            self.current,
            {
                "api": self.current.api,
                "reduce_motion": False,
                "extra": {"reduce_motion": True},
            },
        )

        self.assertIs(merged["reduce_motion"], False)

    def test_export_restore_round_trip_unknown_fields(self):
        backup = replace(
            self.current,
            extra={
                "future_replace": {
                    "version": 9,
                    "values": ["exported"],
                },
                "future_new": {"nested": [1, 2, 3]},
            },
        )

        candidate = cs.restore_candidate(
            self.current,
            cs._encode(backup),
        )

        # Colliding local extension keeps current value (detached deepcopy); new backup extension is restored.
        self.assertEqual(
            candidate.extra["future_replace"],
            self.current.extra["future_replace"],
        )
        self.assertIsNot(
            candidate.extra["future_replace"],
            self.current.extra["future_replace"],
        )

        self.assertEqual(
            candidate.extra["future_new"],
            backup.extra["future_new"],
        )

        self.assertEqual(
            candidate.extra["future_keep"],
            self.current.extra["future_keep"],
        )

    def test_restore_cannot_grant_local_github_cli_access(self):
        current = replace(self.current, use_github_cli=False)

        data = json.dumps({
            "api": current.api,
            "use_github_cli": True,
            "update_repo": current.update_repo,
        }).encode("utf-8")

        candidate = cs.restore_candidate(current, data)

        self.assertFalse(candidate.use_github_cli)

    def test_changed_api_does_not_inherit_current_secret(self):
        current = replace(self.current, secret="local-only-secret")

        merged = cs._merge_backup(
            current,
            {"api": "http://127.0.0.1:19999"},
        )

        if merged["api"] != current.api:
            self.assertEqual(merged["secret"], "")


class MigrationTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.root = Path(self.temp.name)
        self.legacy = self.root / "legacy"
        self.profile = self.root / "profile"

        self.legacy.mkdir()
        self.profile.mkdir()

        self.source = self.legacy / "config.json"
        self.destination = self.profile / "config.json"

        self.original = cs._encode(m.Settings())
        self.source.write_bytes(self.original)

    def migration_files(self):
        return list(self.profile.glob(".migration-*"))

    def test_transient_copy_lock_retries_and_preserves_source(self):
        real_copy = app.shutil.copyfile
        attempts = []

        def copy_once_busy(source, destination, *args, **kwargs):
            attempts.append((source, destination))

            if len(attempts) == 1:
                raise busy_error(source)

            return real_copy(source, destination, *args, **kwargs)

        with patch.object(app.shutil, "copyfile", side_effect=copy_once_busy):
            app.migrate_legacy_file(self.source, self.destination)

        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.destination.read_bytes(), self.original)
        self.assertEqual(self.migration_files(), [])

    def test_partial_first_copy_cannot_publish_truncated_profile(self):
        real_copy = app.shutil.copyfile
        attempts = 0

        def partial_then_busy(source, destination, *args, **kwargs):
            nonlocal attempts
            attempts += 1

            if attempts == 1:
                Path(destination).write_bytes(b'{"partial":')
                raise busy_error(destination)

            return real_copy(source, destination, *args, **kwargs)

        with patch.object(app.shutil, "copyfile", side_effect=partial_then_busy):
            app.migrate_legacy_file(self.source, self.destination)

        self.assertGreaterEqual(attempts, 2)
        self.assertEqual(self.destination.read_bytes(), self.original)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.migration_files(), [])

    def test_transient_cleanup_lock_retries(self):
        real_unlink = Path.unlink
        attempts = []

        def transient_unlink(path, *args, **kwargs):
            if (
                path.parent == self.profile
                and path.name.startswith(".migration-")
                and kwargs.get("missing_ok") is True
            ):
                attempts.append(path)

                if len(attempts) == 1:
                    raise busy_error(path)

            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", new=transient_unlink):
            app.migrate_legacy_file(self.source, self.destination)

        self.assertGreaterEqual(len(attempts), 2)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.destination.read_bytes(), self.original)
        self.assertEqual(self.migration_files(), [])

    def test_existing_destination_is_never_overwritten(self):
        existing = b'{"existing":true}'
        self.destination.write_bytes(existing)

        with patch.object(app.shutil, "copyfile") as copier:
            app.migrate_legacy_file(self.source, self.destination)

        copier.assert_not_called()

        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.destination.read_bytes(), existing)
        self.assertEqual(self.migration_files(), [])

    def test_concurrent_creation_is_not_overwritten(self):
        real_copy = app.shutil.copyfile
        concurrent = b'{"concurrent":true}'

        def copy_with_race(source, destination, *args, **kwargs):
            copied = real_copy(source, destination, *args, **kwargs)

            self.destination.write_bytes(concurrent)

            return copied

        with patch.object(app.shutil, "copyfile", side_effect=copy_with_race):
            app.migrate_legacy_file(self.source, self.destination)

        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.destination.read_bytes(), concurrent)
        self.assertEqual(self.migration_files(), [])

    def test_same_file_is_not_modified(self):
        app.migrate_legacy_file(self.source, self.source)

        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(list(self.legacy.glob(".migration-*")), [])

    def test_missing_source_creates_no_profile(self):
        missing = self.legacy / "missing.json"

        app.migrate_legacy_file(missing, self.destination)

        self.assertFalse(self.destination.exists())
        self.assertEqual(self.migration_files(), [])

    def test_permanent_lock_preserves_old_data(self):
        with patch.object(
            app.shutil,
            "copyfile",
            side_effect=busy_error(self.source),
        ):
            with self.assertRaises(OSError):
                app.migrate_legacy_file(self.source, self.destination)

        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.migration_files(), [])

    def test_startup_transient_lock_recovers_profile(self):
        real_copy = app.shutil.copyfile
        attempts = 0

        def transient_copy(source, destination, *args, **kwargs):
            nonlocal attempts
            attempts += 1

            if attempts == 1:
                raise busy_error(source)

            return real_copy(source, destination, *args, **kwargs)

        with (
            patch.object(app, "ROOT", self.legacy),
            patch.object(app, "CONFIG_DIR", self.profile),
            patch.object(app, "DEFAULT_CONFIG", self.destination),
            patch.object(app, "CONFIG", self.destination),
            patch.object(app.shutil, "copyfile", side_effect=transient_copy),
        ):
            options, blocked, warning, revision = app._startup_snapshot()

        self.assertGreaterEqual(attempts, 2)
        self.assertFalse(blocked)
        self.assertEqual(warning, "")
        self.assertIsNotNone(revision)
        self.assertTrue(revision.exists)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.destination.read_bytes(), self.original)
        self.assertEqual(options, cs.decode_config(self.original))
        self.assertEqual(self.migration_files(), [])

    def test_startup_permanent_lock_stops_autosave(self):
        with (
            patch.object(app, "ROOT", self.legacy),
            patch.object(app, "CONFIG_DIR", self.profile),
            patch.object(app, "DEFAULT_CONFIG", self.destination),
            patch.object(app, "CONFIG", self.destination),
            patch.object(
                app.shutil,
                "copyfile",
                side_effect=busy_error(self.source),
            ),
        ):
            options, blocked, warning, revision = app._startup_snapshot()

        self.assertTrue(blocked)
        self.assertIsNone(revision)
        self.assertIn("迁移失败", warning)
        self.assertIn("停止自动保存", warning)

        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.migration_files(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Read-only detection and explicit refresh of ordinary vs resident sources."""
from contextlib import closing
import sqlite3
from unittest.mock import patch

import yaml

import classic_multisub as multi
import flclash_setup as setup
import resident_sources as resident
from test_classic_multisub import AMAZON, EXTRA, MAIN, TEMPLATE, nodes
from test_classic_resident import ResidentFixture


OTHER = AMAZON + 1


class Pending(ResidentFixture):
    def update(self, key, count):
        self.profile(key).write_bytes(yaml.safe_dump({"proxies": nodes(count)}).encode())

    def add_other(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO profiles(id,type,label,extend_type) VALUES(?, 'file', ?, 'standard')",
                       (OTHER, "普通订阅 D"))
        self.update(OTHER, 7)

    def refresh(self, state):
        catalog = state.resident
        plan = state.make_plan(catalog.local, state.keep_private, state.flatten_private,
                               resident_ids=catalog.pins or None)
        if plan.resident:
            self.assertFalse(plan.resident.synchronize)
        resident.preflight(self.root, plan, state.current_profile_id)
        setup.change_override(self.root, TEMPLATE, multisub=plan)

    def test_resident_rules_format_and_discarded_fields_are_not_node_updates(self):
        self.apply_pins()
        source = self.profile(AMAZON)
        original = yaml.safe_load(source.read_bytes())
        other = self.wrapper(EXTRA)
        other_snapshot = self.scoped(EXTRA).read_bytes()
        original["rules"] = ["MATCH,DIRECT"]
        original["proxies"][0]["rules"] = ["MATCH,DIRECT"]
        original["proxies"][1] = dict(reversed(list(original["proxies"][1].items())))
        source.write_text("# new headers\n" + yaml.safe_dump(
            original, sort_keys=False, allow_unicode=True), encoding="utf-8")
        current = self.state().resident
        self.assertFalse(current.pending)
        self.assertFalse(current.local_pending)
        self.assertFalse(self.plan(local=(EXTRA,)).resident.synchronize)
        self.apply_pins(local=(EXTRA,))
        self.assertEqual(other, self.wrapper(EXTRA))
        self.assertTrue(other_snapshot == self.scoped(EXTRA).read_bytes())

    def test_resident_node_order_endpoint_and_nested_settings_require_confirmation(self):
        self.apply_pins()
        source = self.profile(AMAZON)
        original = source.read_bytes()
        for change in ("order", "server", "options"):
            document = yaml.safe_load(original)
            rows = document["proxies"]
            if change == "order":
                rows.reverse()
            elif change == "server":
                rows[0]["server"] = "different.invalid"
            else:
                rows[0]["ws-opts"] = {"path": "/different", "headers": {"X-Sample": "changed"}}
            source.write_bytes(yaml.safe_dump(document).encode())
            self.assertTrue(self.state().resident.pending, change)
            self.assertTrue(self.plan().resident.synchronize, change)

    def test_cancel_does_not_depend_on_an_unmounted_new_profile_download(self):
        self.apply_pins()
        self.add_other()
        plan = self.plan(pins=())
        self.update(OTHER, 8)
        untouched = self.profile(OTHER).read_bytes()
        resident.preflight(self.root, plan, MAIN)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertFalse(self.state().resident.pins)
        self.assertEqual(self.profile(OTHER).read_bytes(), untouched)
        self.assertFalse(multi.inspect_classic_sources(self.root, OTHER).managed)

    def test_cancel_rechecks_every_affected_source_and_never_replays_a_plan(self):
        self.apply_pins()
        plan = self.plan(pins=())
        for key in (MAIN, AMAZON, EXTRA):
            original = self.profile(key).read_bytes()
            self.update(key, 4)
            before = self.snapshot()
            with self.assertRaisesRegex(ValueError, "变化"):
                setup.change_override(self.root, TEMPLATE, multisub=plan)
            self.assertTrue(self.snapshot() == before)
            self.profile(key).write_bytes(original)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        after = self.snapshot()
        with self.assertRaisesRegex(ValueError, "变化"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertTrue(self.snapshot() == after)

    def test_missing_sibling_local_copy_cannot_block_adding_an_ordinary_source(self):
        self.add_other()
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        missing = self.scoped(EXTRA, MAIN)
        missing.unlink()
        old = self.wrapper(EXTRA), self.scoped(EXTRA).read_bytes()
        state = self.activate(MAIN)
        self.assertFalse(state.resident.pending)
        self.assertFalse(state.resident.local_pending)
        plan = state.make_plan((OTHER,), keep_private=False, resident_ids=(AMAZON,))
        self.assertFalse(plan.resident.synchronize)
        self.assertIn("仅更新当前主配置", plan.confirm_note)
        with patch.object(resident.Batch, "_write", side_effect=AssertionError("published another main")):
            resident.preflight(self.root, plan, MAIN)
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.payload(MAIN)["profileIds"], [OTHER, AMAZON])
        self.assertEqual((self.wrapper(EXTRA), self.scoped(EXTRA).read_bytes()), old)
        self.assertFalse(missing.exists())
        sibling = self.activate(EXTRA)
        self.assertTrue(sibling.resident.local_pending)
        self.assertFalse(sibling.resident.pending)
        self.refresh(sibling)
        self.assertTrue(missing.exists())
        self.assertFalse(self.activate(EXTRA).resident.local_pending)

    def test_current_ordinary_download_only_refreshes_after_confirmation(self):
        self.update(EXTRA, 10)
        self.apply_pins(local=(EXTRA,))
        self.assertFalse(self.state().resident.local_pending)
        self.update(EXTRA, 14)
        before = self.snapshot()
        state = self.state()
        self.assertTrue(state.resident.local_pending)
        self.assertFalse(state.resident.pending)
        self.assertEqual(multi._snapshot_count(self.root, EXTRA, MAIN), 10)
        self.assertEqual(before, self.snapshot())
        sibling = self.wrapper(EXTRA), self.scoped(EXTRA).read_bytes()
        self.refresh(state)
        self.assertEqual(multi._snapshot_count(self.root, EXTRA, MAIN), 14)
        self.assertFalse(self.state().resident.local_pending)
        self.assertEqual((self.wrapper(EXTRA), self.scoped(EXTRA).read_bytes()), sibling)

    def test_new_import_can_be_selected_locally_before_confirming_its_own_pins(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        missing = self.scoped(EXTRA, MAIN)
        missing.unlink()
        self.add_other()
        state = self.activate(MAIN)
        self.assertTrue(state.resident.pending)  # D is new and has no wrapper yet.
        plan = state.make_plan((OTHER,), keep_private=False, resident_ids=(AMAZON,))
        self.assertFalse(plan.resident.synchronize)
        self.assertIn("仅更新当前主配置", plan.confirm_note)
        resident.preflight(self.root, plan, MAIN)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertFalse(missing.exists())
        self.assertEqual(self.association(OTHER), ("standard", None))
        self.assertEqual(self.payload(MAIN)["profileIds"], [OTHER, AMAZON])
        self.assertTrue(self.state().resident.pending)
        self.refresh(self.activate(EXTRA))
        self.assertTrue(missing.exists())
        self.assertTrue(self.state().resident.pending)
        self.apply_pins(local=(OTHER,))
        self.assertFalse(self.state().resident.pending)
        self.assertEqual(self.payload(OTHER)["profileIds"], [AMAZON])

    def test_local_confirmation_ignores_unselected_download_but_checks_selected_data(self):
        self.add_other()
        self.apply_pins()
        plan = self.plan(local=(OTHER,))
        self.update(EXTRA, 24)
        resident.preflight(self.root, plan, MAIN)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.payload(MAIN)["localIds"], [OTHER])
        for key in (OTHER, AMAZON):
            with self.subTest(changed=key):
                plan = self.plan(local=(OTHER,))
                self.update(key, 9)
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, "已变化"):
                    resident.preflight(self.root, plan, MAIN)
                with self.assertRaisesRegex(ValueError, "已变化"):
                    setup.change_override(self.root, TEMPLATE, multisub=plan)
                self.assertEqual(self.snapshot(), before)

    def test_local_refresh_cannot_hide_a_missing_resident_snapshot(self):
        self.apply_pins(local=(EXTRA,))
        self.update(EXTRA, 25)
        self.scoped(EXTRA).unlink()
        catalog = self.state().resident
        self.assertTrue(catalog.local_pending and catalog.pending)
        plan = self.plan(local=(EXTRA,))
        self.assertTrue(plan.resident.synchronize)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(multi._snapshot_count(self.root, EXTRA, MAIN), 25)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 10)
        catalog = self.state().resident
        self.assertFalse(catalog.local_pending or catalog.pending)

    def test_legacy_ordinary_snapshot_compares_nodes_not_unmounted_rules(self):
        self.apply((AMAZON,), keep=False)
        self.assertNotIn("snapshotOwner", self.payload(MAIN))
        original = self.provider(AMAZON).read_bytes()
        source = self.profile(AMAZON)
        source.write_bytes(source.read_bytes() + b"\nrules: [MATCH]\n")
        self.assertFalse(self.state().resident.local_pending)
        source.write_bytes(source.read_bytes().replace(b"example.invalid", b"changed.invalid"))
        state = self.state()
        self.assertTrue(state.resident.local_pending)
        self.assertFalse(state.resident.pending)
        self.assertEqual(self.provider(AMAZON).read_bytes(), original)
        self.refresh(state)
        self.assertIn(b"changed.invalid", self.provider(AMAZON).read_bytes())
        self.assertFalse(self.state().resident.local_pending)
        self.provider(AMAZON).unlink()
        self.assertTrue(self.state().resident.local_pending)

    def test_shared_pin_and_local_choice_report_only_global_changes(self):
        self.apply_pins(local=(AMAZON,))
        self.assertFalse(self.state().resident.pending)
        self.update(AMAZON, 12)
        catalog = self.state().resident
        self.assertTrue(catalog.pending)
        self.assertFalse(catalog.local_pending)
        self.apply_pins(local=(AMAZON,))
        self.scoped(EXTRA).unlink()
        self.assertTrue(self.state().resident.pending)
        self.assertFalse(self.state().resident.local_pending)
        self.apply_pins(local=(AMAZON,))
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 12)

    def test_foreign_local_copy_is_not_adopted_or_replaced_on_refresh(self):
        self.apply_pins(local=(EXTRA,))
        self.scoped(MAIN, EXTRA).write_bytes(b"manually replaced")
        before = self.snapshot()
        state = self.state()
        self.assertTrue(state.resident.local_pending)
        self.assertFalse(state.resident.pending)
        with self.assertRaisesRegex(ValueError, "不属于|外部修改"):
            self.refresh(state)
        self.assertEqual(self.snapshot(), before)

    def test_missing_sibling_local_still_blocks_unsafe_global_rebuild(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        self.scoped(EXTRA, MAIN).unlink()
        self.update(AMAZON, 12)
        state = self.activate(MAIN)
        self.assertTrue(state.resident.pending)
        plan = state.make_plan((), resident_ids=(AMAZON,))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "一毛机场.*快照缺失"):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(before, self.snapshot())

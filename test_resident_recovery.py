"""Classic profile recovery using disposable FlClash files, without Tk or a core."""
from contextlib import closing
import sqlite3

import yaml

import classic_multisub as multi
import flclash_setup as setup
import resident_sources
from test_classic_multisub import AMAZON, EXTRA, MAIN, TEMPLATE, nodes
from test_classic_resident import ResidentFixture


class ResidentRecovery(ResidentFixture):
    def setUp(self):
        super().setUp()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA user_version=23")

    def script(self, pid):
        return self.root / "scripts" / f"{self.association(pid)[1]}.js"

    def update(self, pid, proxies):
        self.profile(pid).write_bytes(yaml.safe_dump({"proxies": proxies}).encode())

    def refresh(self, state, *, sync):
        catalog = state.resident
        plan = state.make_plan(catalog.local, state.keep_private, state.flatten_private,
                               resident_ids=catalog.pins)
        self.assertEqual(plan.resident.synchronize, sync)
        if not sync:
            self.assertIn("仅更新当前主配置", plan.confirm_note)
        resident_sources.preflight(self.root, plan, state.current_profile_id)
        setup.change_override(self.root, TEMPLATE, multisub=plan)

    def test_unreadable_sibling_wrapper_protects_legacy_copy_on_apply_and_restore(self):
        self.apply((AMAZON,), keep=False)
        path = self.script(MAIN)
        source = path.read_bytes()
        legacy = self.provider(AMAZON)
        before = legacy.read_bytes()
        path.unlink()
        self.apply_pins(EXTRA, pins=(MAIN,))
        self.assertEqual(legacy.read_bytes(), before)
        path.write_bytes(b"// incomplete write")
        setup.change_override(self.root, "", restore=True)
        self.assertEqual(legacy.read_bytes(), before)
        path.write_bytes(source)
        self.assertEqual(self.activate(MAIN).extra_profile_ids, (AMAZON,))
        self.assertFalse(self.state().resident.local_pending)

    def test_unreadable_sibling_wrapper_forces_independent_ordinary_write(self):
        self.apply((AMAZON,), keep=False)
        path = self.script(MAIN)
        source = path.read_bytes()
        legacy = self.provider(AMAZON)
        before = legacy.read_bytes()
        path.unlink()
        self.update(AMAZON, nodes(11))
        plan = self.activate(EXTRA).make_plan((AMAZON,), keep_private=False)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(legacy.read_bytes(), before)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON, EXTRA), 11)
        path.write_bytes(source)
        self.assertEqual(self.activate(MAIN).extra_profile_ids, (AMAZON,))
        self.assertTrue(self.state().resident.local_pending)
        self.assertEqual(multi._snapshot_count(self.root, AMAZON), 10)

    def test_self_pin_cannot_be_silently_cancelled_while_original_or_wrapper_is_missing(self):
        self.apply_pins(AMAZON)
        for script in (self.original, self.script(MAIN)):
            with self.subTest(original=script == self.original):
                blob = script.read_bytes()
                script.unlink()
                state = self.activate(AMAZON)
                self.assertEqual(state.extra_profile_ids, ())
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, "覆写.*取消常驻"):
                    state.make_plan((), resident_ids=())
                self.assertEqual(self.snapshot(), before)
                script.write_bytes(blob)
        self.apply_pins(AMAZON, pins=())
        for pid in (MAIN, EXTRA, AMAZON):
            self.assertFalse(self.activate(pid).resident.pins)

    def test_unavailable_unpinned_user_script_does_not_block_cancellation(self):
        self.original.unlink()
        self.apply_pins(AMAZON)
        self.assertFalse(self.apply_pins(AMAZON, pins=()).resident.pins)

    def test_new_main_name_collision_only_refreshes_its_own_pin_alias(self):
        self.update(AMAZON, [nodes(34)[33]])
        self.apply_pins()
        self.assertFalse(self.activate(EXTRA).resident.local_pending)
        other = self.scoped(MAIN).read_bytes(), self.wrapper(MAIN)
        self.update(EXTRA, [dict(n, server="other.invalid") for n in nodes(34)])
        state = self.activate(EXTRA)
        before = self.snapshot()
        self.assertFalse(state.resident.pending)
        self.assertTrue(state.resident.local_pending)
        self.assertEqual(yaml.safe_load(self.scoped(EXTRA).read_bytes())["proxies"][0]["name"], "东京 33")
        self.assertEqual(self.snapshot(), before)
        self.refresh(state, sync=False)
        self.assertEqual(yaml.safe_load(self.scoped(EXTRA).read_bytes())["proxies"][0]["name"],
                         "[AMAZON] 东京 33")
        self.assertEqual((self.scoped(MAIN).read_bytes(), self.wrapper(MAIN)), other)
        self.assertFalse(self.activate(EXTRA).resident.local_pending)

    def test_two_missing_local_copies_recover_without_adopting_sibling_download(self):
        self.apply_pins(local=(EXTRA,))
        self.apply_pins(EXTRA, local=(MAIN,))
        self.scoped(MAIN, EXTRA).unlink()
        self.scoped(EXTRA, MAIN).unlink()
        self.update(AMAZON, nodes(11))
        sibling = self.wrapper(EXTRA), self.scoped(EXTRA).read_bytes()
        state = self.activate(MAIN)
        self.assertTrue(state.resident.local_pending and state.resident.pending)
        self.refresh(state, sync=False)
        self.assertFalse(self.scoped(EXTRA, MAIN).exists())
        self.assertEqual((self.wrapper(EXTRA), self.scoped(EXTRA).read_bytes()), sibling)
        self.assertTrue(self.state().resident.pending)
        confirmed = self.scoped(MAIN, EXTRA).read_bytes()
        self.update(EXTRA, nodes(23))
        self.refresh(self.activate(EXTRA), sync=True)
        self.assertEqual(self.scoped(MAIN, EXTRA).read_bytes(), confirmed)
        self.assertEqual(multi._snapshot_count(self.root, MAIN, EXTRA), 53)
        for pid in (MAIN, EXTRA):
            self.assertFalse(self.activate(pid).resident.pending)
            self.assertEqual(multi._snapshot_count(self.root, AMAZON, pid), 11)
        self.assertTrue(self.state().resident.local_pending)

    def test_local_repair_neither_adopts_nor_replaces_foreign_sibling_file(self):
        self.apply_pins(local=(EXTRA,))
        self.apply_pins(EXTRA, local=(MAIN,))
        self.scoped(MAIN, EXTRA).unlink()
        foreign = self.scoped(EXTRA, MAIN)
        foreign.write_bytes(b"manual edit")
        self.update(AMAZON, nodes(11))
        self.refresh(self.activate(MAIN), sync=False)
        self.assertTrue(self.state().resident.pending)
        self.assertEqual(multi._snapshot_count(self.root, EXTRA, MAIN), 22)
        self.assertEqual(foreign.read_bytes(), b"manual edit")
        state = self.activate(EXTRA)
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "不属于|外部修改"):
            self.refresh(state, sync=True)
        self.assertEqual(self.snapshot(), before)

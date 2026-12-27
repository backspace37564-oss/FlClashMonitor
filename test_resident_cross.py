"""Cross-profile checks with disposable FlClash files and no Tk interpreter."""
from contextlib import closing
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import yaml

import classic_multisub as multi
import flclash_setup as setup
import resident_sources
from subscription_strip import ClassicSources
from test_classic_multisub import AMAZON, EXTRA, MAIN, TEMPLATE, nodes
from test_classic_resident import ResidentFixture


class Flag:
    def __init__(self, master=None, value=False):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class ResidentCross(ResidentFixture):
    def editor(self, owner):
        # Use the editor's actual current-first ordering, not catalog order.
        state = self.activate(owner)
        view = ClassicSources.__new__(ClassicSources)
        view.app = SimpleNamespace(override_cancel=None, apply_classic_multisub=Mock())
        view.resident_open = False
        view.profile_vars, view.resident_vars = {}, {}
        view.keep_private = Flag()
        view.pin_button, view.multisub_summary = Mock(), Mock()
        view.multisub_apply, view.multisub_restore = Mock(), Mock()
        view.multisub_panel, view.pin_choices = Mock(), Mock()
        view.multisub_panel.winfo_children.return_value = []
        view.pin_choices.winfo_children.return_value = []
        with patch('tkinter.BooleanVar', Flag), patch('tkinter.Checkbutton'):
            view._show_multisub(state)
        return view

    def preview(self, view):
        before = self.snapshot()
        view._apply_multisub()
        submit = view.app.apply_classic_multisub
        submit.assert_called_once()
        plan = submit.call_args.args[0]
        resident_sources.preflight(self.root, plan, view.multisub_state.current_profile_id)
        self.assertEqual(before, self.snapshot())
        return plan

    def update_source(self, pid, count):
        self.profile(pid).write_bytes(yaml.safe_dump({'proxies': nodes(count)}).encode())

    def mounted(self, owner, pid):
        # Follow the verified JS path, whether legacy or per-owner. The ownership
        # comment may change during migration, but the confirmed nodes must not.
        payload = self.payload(owner)
        self.assertIn(pid, payload['profileIds'])
        data = multi._existing(self.root, pid, payload.get('snapshotOwner'))
        self.assertIsNotNone(data)
        return data.partition(b'\n')[2]

    def assert_preserved(self, owner, pid, before):
        after = self.mounted(owner, pid)
        self.assertEqual(len(yaml.safe_load(before)['proxies']), len(yaml.safe_load(after)['proxies']),
                         '另一主配置已经加载的普通来源被替换')
        self.assertTrue(before == after, '另一主配置已确认的节点内容变化')

    def test_cancel_confirmation_keeps_both_loaded_snapshots_and_draft(self):
        self.apply_pins()
        view = self.editor(EXTRA)
        view.profile_vars[MAIN].set(True)
        view.resident_vars[AMAZON].set(False)
        draft = view._draft_edits()
        self.assertEqual(draft[:3], (EXTRA, {MAIN: True}, {AMAZON: False}))
        self.preview(view)  # The confirmation callback does not start a transaction.
        self.assertEqual(view._draft_edits(), draft)
        self.assertTrue(self.scoped(EXTRA).exists() and self.scoped(MAIN).exists())

    def test_pin_migration_keeps_other_mains_previously_loaded_local_copy(self):
        view = self.editor(EXTRA)
        view.profile_vars[MAIN].set(True)
        setup.change_override(self.root, TEMPLATE, multisub=self.preview(view))
        before = self.mounted(EXTRA, MAIN)
        self.update_source(MAIN, 54)
        self.apply_pins()
        self.assertEqual(self.payload(EXTRA)['localIds'], [MAIN])
        self.assert_preserved(EXTRA, MAIN, before)

    def test_refresh_updates_the_pin_but_not_the_recipients_local_copy(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        before = self.mounted(EXTRA, MAIN)
        self.update_source(MAIN, 54)
        self.update_source(AMAZON, 11)
        self.assertTrue(self.activate(MAIN).resident.pending)
        self.apply_pins()
        for owner in (MAIN, EXTRA):
            self.assertEqual(len(yaml.safe_load(self.mounted(owner, AMAZON))['proxies']), 11)
        self.assert_preserved(EXTRA, MAIN, before)

    def test_unpin_removes_only_the_pin_from_other_mains(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        before = self.mounted(EXTRA, MAIN)
        self.update_source(MAIN, 54)
        view = self.editor(MAIN)
        view.resident_vars[AMAZON].set(False)
        setup.change_override(self.root, TEMPLATE, multisub=self.preview(view))
        self.assertEqual(self.payload(EXTRA)['profileIds'], [MAIN])
        self.assertFalse(self.scoped(EXTRA).exists() or self.scoped(MAIN).exists())
        self.assert_preserved(EXTRA, MAIN, before)

    def test_prior_local_names_are_reserved_before_allocating_pin_aliases(self):
        # EXTRA has only 22 nodes. Its ordinary MAIN copy owns 东京 33 even
        # after that node disappears from the newly downloaded MAIN file.
        self.apply_pins()
        self.apply_pins(EXTRA, local=(AMAZON, MAIN))
        before = self.mounted(EXTRA, MAIN)
        self.update_source(MAIN, 23)
        incoming = [dict(nodes(1)[0], name='东京 33')]
        self.profile(AMAZON).write_bytes(yaml.safe_dump({'proxies': incoming}).encode())
        self.apply_pins()
        self.assert_preserved(EXTRA, MAIN, before)
        local = {n['name'] for n in yaml.safe_load(before)['proxies']}
        pin = yaml.safe_load(self.mounted(EXTRA, AMAZON))['proxies']
        self.assertIn('东京 33', local)
        self.assertEqual(len(pin), 1)
        self.assertNotIn(pin[0]['name'], local)
        self.assertEqual(self.payload(EXTRA)['profileIds'], [AMAZON, MAIN])
        # The overlapping local choice survives cancellation at the last
        # explicitly refreshed version, not the latest download.
        confirmed = self.mounted(EXTRA, AMAZON)
        self.update_source(AMAZON, 12)
        self.apply_pins(pins=())
        self.assert_preserved(EXTRA, AMAZON, confirmed)
        self.assert_preserved(EXTRA, MAIN, before)

    def test_unavailable_original_does_not_invalidate_a_verified_local_copy(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        before = self.mounted(EXTRA, MAIN)
        file = self.scoped(EXTRA, MAIN)
        stamp = file.stat().st_mtime_ns
        self.profile(MAIN).write_bytes(b'unavailable')
        self.update_source(AMAZON, 12)
        self.apply_pins(AMAZON)
        self.assert_preserved(EXTRA, MAIN, before)
        self.assertEqual(file.stat().st_mtime_ns, stamp)
        self.assertEqual(len(yaml.safe_load(self.mounted(EXTRA, AMAZON))['proxies']), 12)

    def test_same_count_download_and_new_label_do_not_rebind_existing_local_provider(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        before = self.mounted(EXTRA, MAIN)
        original = self.payload(EXTRA)['providers']
        source = self.profile(MAIN)
        source.write_bytes(source.read_bytes().replace(b'example.invalid', b'changed.invalid'))
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE profiles SET label=? WHERE id=?", ('新名称', MAIN))
        self.update_source(AMAZON, 12)
        self.apply_pins()
        self.assert_preserved(EXTRA, MAIN, before)
        self.assertEqual(self.payload(EXTRA)['providers'], original)

    def test_legacy_migration_never_overwrites_an_unknown_destination(self):
        view = self.editor(EXTRA)
        view.profile_vars[MAIN].set(True)
        setup.change_override(self.root, TEMPLATE, multisub=self.preview(view))
        self.assertNotIn('snapshotOwner', self.payload(EXTRA))
        target = self.scoped(EXTRA, MAIN)
        target.write_bytes(b'not a managed provider')
        plan = self.plan()
        before = self.snapshot()
        with self.assertRaises(ValueError):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_local_copy_cannot_be_replaced_by_a_new_download(self):
        self.apply_pins()
        self.apply_pins(EXTRA, local=(MAIN,))
        self.update_source(MAIN, 54)
        self.update_source(AMAZON, 11)
        saved = self.scoped(EXTRA, MAIN)
        for damage in ('missing', 'modified', 'wrong owner', 'invalid payload'):
            with self.subTest(damage=damage):
                if damage == 'missing':
                    saved.unlink()
                elif damage == 'modified':
                    saved.write_bytes(b'manual edit')
                elif damage == 'wrong owner':
                    saved.write_bytes(self.scoped(MAIN, AMAZON).read_bytes())
                else:
                    saved.write_bytes(multi._owned_yaml(MAIN, b'proxies: []\n', EXTRA))
                plan = self.plan()
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    setup.change_override(self.root, TEMPLATE, multisub=plan)
                self.assertEqual(before, self.snapshot())

    def test_switching_to_a_pinned_main_does_not_manufacture_pending_sync(self):
        self.apply_pins(pins=(MAIN, AMAZON))
        view = self.editor(AMAZON)
        view.profile_vars[EXTRA].set(True)
        plan = self.preview(view)
        self.assertFalse(plan.resident.synchronize)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertFalse(self.activate(MAIN).resident.pending,
                         '仅因主配置排在复选框首位，常驻顺序不同就被标成待同步')

    def test_two_ordinary_edits_on_different_mains_cannot_refresh_each_other(self):
        self.apply_pins(pins=(MAIN, AMAZON))
        view = self.editor(AMAZON)
        view.profile_vars[EXTRA].set(True)
        setup.change_override(self.root, TEMPLATE, multisub=self.preview(view))
        before = self.mounted(AMAZON, EXTRA)
        wrapper = self.wrapper(AMAZON)
        self.update_source(EXTRA, 27)
        view = self.editor(MAIN)
        view.profile_vars[EXTRA].set(True)
        setup.change_override(self.root, TEMPLATE, multisub=self.preview(view))
        self.assertEqual(len(yaml.safe_load(self.mounted(MAIN, EXTRA))['proxies']), 27)
        self.assert_preserved(AMAZON, EXTRA, before)
        self.assertTrue(self.wrapper(AMAZON) == wrapper, '普通勾选改写了另一主配置的覆写')


class RecipientSafety(ResidentFixture):
    def test_shared_managed_script_is_excluded_in_preview_even_with_standard_flag(self):
        self.activate(EXTRA)
        setup.change_override(self.root, TEMPLATE)
        sid = self.association(EXTRA)[1]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('PRAGMA user_version=27')
            db.execute("UPDATE profiles SET extend_type='standard',script_id=? WHERE id IN (?,?)",
                       (sid, EXTRA, AMAZON))
        before = self.wrapper_text(sid)
        plan = self.plan()
        other = {r.profile:r for r in plan.resident.catalog.recipients}
        self.assertFalse(other[EXTRA].ready or other[AMAZON].ready)
        self.assertIn('一毛机场', plan.confirm_note)
        resident_sources.preflight(self.root, plan, MAIN)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        for owner in (EXTRA, AMAZON):
            self.assertEqual(self.association(owner), ('standard', sid))
        self.assertEqual(self.wrapper_text(sid), before)
        self.assertTrue(self.scoped(MAIN).exists())
        self.assertFalse(self.scoped(EXTRA).exists())

    def wrapper_text(self, sid):
        return (self.root / 'scripts' / f'{sid}.js').read_bytes()

    def test_shared_user_script_gets_independent_wrappers_and_is_restored(self):
        sid = 102
        path = self.root / 'scripts' / f'{sid}.js'
        raw = b'function main(c) { return c; }\r\n'
        path.write_bytes(raw)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO scripts VALUES (?,?,?)', (sid, '用户脚本', 1))
            db.execute("UPDATE profiles SET extend_type='script',script_id=? WHERE id IN (?,?)",
                       (sid, EXTRA, AMAZON))
        self.apply_pins()
        self.assertNotEqual(self.association(EXTRA)[1], sid)
        self.assertIn('monitorPrevious', self.wrapper(EXTRA))
        self.assertNotEqual(self.association(AMAZON)[1], sid)
        self.assertNotEqual(self.association(AMAZON), self.association(EXTRA))
        self.assertIn('monitorPrevious', self.wrapper(AMAZON))
        self.assertEqual(path.read_bytes(), raw)
        self.apply_pins(pins=())
        for owner in (EXTRA, AMAZON):
            self.assertEqual(self.association(owner), ('script', sid))
        self.assertEqual(path.read_bytes(), raw)

    def test_legacy_wrapper_cannot_use_a_slot_in_the_chained_user_script(self):
        self.activate(EXTRA)
        slot = multi.START + 'null' + multi.END
        original = 101
        path = self.root / 'scripts' / f'{original}.js'
        path.write_text('function main(c) { const local = ' + slot + '; return c; }', encoding='utf8')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO scripts VALUES (?,?,?)', (original, '用户脚本', 1))
            db.execute("UPDATE profiles SET extend_type='script',script_id=? WHERE id=?", (original, EXTRA))
        setup.change_override(self.root, TEMPLATE.replace(slot, 'null'))
        before = self.wrapper(EXTRA), path.read_bytes()
        self.assertIn(slot, before[0])
        self.assertNotIn(slot, before[0].partition('\nconst monitorPrevious = (() => {')[0])
        plan = self.plan()
        other = next(r for r in plan.resident.catalog.recipients if r.profile == EXTRA)
        self.assertFalse(other.ready)
        self.assertIn('一毛机场', plan.confirm_note)
        resident_sources.preflight(self.root, plan, MAIN)
        setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertEqual((self.wrapper(EXTRA), path.read_bytes()), before)
        self.assertTrue(self.scoped(MAIN).exists())
        self.assertFalse(self.scoped(EXTRA).exists())
        # When explicitly selected as main, the current template can upgrade it.
        self.assertTrue(self.activate(EXTRA).resident.recipients[0].ready)
        self.apply_pins(EXTRA)
        self.assertEqual(self.payload(EXTRA)['profileIds'], [AMAZON])
        self.assertEqual(path.read_bytes(), before[1])

    def automatic_with_backup(self):
        self.apply_pins()
        state = self.activate(EXTRA)
        group = sorted(setup._selection_targets(TEMPLATE))[0]
        current = setup.check_current_profile(self.root)
        selection = setup.SelectionSnapshot(current, setup._profile_stamp(self.root, EXTRA),
                                            {group: '东京 1'}, {group: None})
        plan = state.make_plan((), resident_ids=state.resident.pins)
        setup.change_override(self.root, TEMPLATE, multisub=plan, selections=selection)
        self.assertTrue(self.payload(EXTRA)['residentOnly'])
        records, path = setup._previous_selections(self.root, EXTRA, current[2], self.wrapper(EXTRA))
        self.assertIn(group, records)
        self.assertTrue(path.is_file())
        return path

    def selected(self):
        with closing(sqlite3.connect(self.db)) as db:
            return setup._read_selections(db, EXTRA)

    def test_missing_backup_detaches_without_touching_picks(self):
        backup = self.automatic_with_backup()
        before = self.selected()
        self.assertTrue(before)
        backup.unlink()
        self.apply_pins(pins=())
        self.assertEqual(self.selected(), before)
        self.assertEqual(self.association(EXTRA), ('standard', None))
        self.assertFalse(backup.exists() or self.scoped(EXTRA).exists() or self.scoped(MAIN).exists())
        self.assertFalse(self.state().resident.pins)

    def test_intact_backup_still_restores_picks_on_detach(self):
        backup = self.automatic_with_backup()
        self.assertTrue(self.selected())
        self.apply_pins(pins=())
        self.assertEqual(self.selected(), {})
        self.assertFalse(backup.exists())

    def test_corrupted_backup_aborts_without_erasing_evidence(self):
        backup = self.automatic_with_backup()
        backup.write_bytes(b'{}')
        plan = self.plan(pins=())
        before = self.snapshot()
        with self.assertRaises(setup.SetupError) as failed:
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertIsInstance(failed.exception.__cause__, ValueError)
        self.assertEqual(self.snapshot(), before)

    def test_unreadable_backup_is_not_a_missing_backup(self):
        backup = self.automatic_with_backup()
        plan = self.plan(pins=())
        before = self.snapshot()
        read = Path.read_text

        def denied(path, *args, **kwargs):
            if path == backup:
                raise PermissionError('fixture')
            return read(path, *args, **kwargs)

        with patch.object(Path, 'read_text', denied), self.assertRaises(setup.SetupError) as failed:
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertIsInstance(failed.exception.__cause__, PermissionError)
        self.assertEqual(self.snapshot(), before)

    def test_recipient_script_failure_after_replace_rolls_back_entire_batch(self):
        self.apply_pins()
        sid = self.association(EXTRA)[1]
        script = self.root / 'scripts' / f'{sid}.js'
        self.profile(AMAZON).write_bytes(yaml.safe_dump({'proxies': nodes(12)}).encode())
        plan = self.plan()
        before = self.snapshot()
        write = resident_sources.atomic_write
        failed = []

        def replace_then_fail(path, data, **kwargs):
            write(path, data, **kwargs)
            if path == script and not failed:
                failed.append(True)
                raise PermissionError('after publication')

        with patch.object(resident_sources, 'atomic_write', replace_then_fail), self.assertRaises(PermissionError):
            setup.change_override(self.root, TEMPLATE, multisub=plan)
        self.assertTrue(failed)
        self.assertEqual(self.snapshot(), before)

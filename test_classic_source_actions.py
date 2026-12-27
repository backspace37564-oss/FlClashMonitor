"""Headless classic subscription actions. No controller, Tk root, worker or user files."""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import all_nodes
import classic_multisub as multi
import main
import resident_sources
from monitor import Settings
from standalone import flcache
from standalone.sources import Problem
from subscription_strip import ClassicSources
from test_resident_cross import Flag


def catalog(pinned=False, local=False):
    pins = (2,) if pinned else ()
    extras = (2,) if local else ()
    rows = tuple(multi.ClassicProfile(key, name, 10, True, bytes([key]))
                 for key, name in ((1, '主甲'), (2, '常用乙')))
    active = resident_sources.Recipient(1, 'script', 44, 26, local=extras, pins=pins)
    other = resident_sources.Recipient(2, 'standard', None, 26, pins=pins)
    flags = resident_sources.Catalog((active, other), pins, extras, False)
    return multi.ClassicMultiSubState(1, rows, extras or pins, managed=True, resident=flags)


class ClassicActions(unittest.TestCase):
    def editor(self, state):
        view = ClassicSources.__new__(ClassicSources)
        view.app = SimpleNamespace(override_cancel=None, apply_classic_multisub=Mock(), configure_override=Mock())
        view.resident_open = False
        view.profile_vars, view.resident_vars = {}, {}
        view.keep_private = Flag()
        view.pin_button, view.multisub_summary = Mock(), Mock()
        view.multisub_apply, view.multisub_restore = Mock(), Mock()
        view.multisub_panel, view.pin_choices = Mock(), Mock()
        view.multisub_panel.winfo_children.return_value = []
        view.pin_choices.winfo_children.return_value = []
        self.enterContext(patch('tkinter.BooleanVar', Flag))
        self.enterContext(patch('tkinter.Checkbutton'))
        view._show_multisub(state)
        return view

    def override_app(self, state):
        app = Mock(s=Settings(), data={}, fields={}, config_read_failed=False, override_cancel=None,
                   updating=False, runtime_busy=False, egress_busy=False, diagnostic_busy=False,
                   closing=False, busy=False, form_timer=None, _startup_regions=None)
        app.source_hub.multisub_state = state
        app._binding_in_progress.return_value = False
        app._route_domain_updates.return_value = {}
        return app

    def test_same_effective_mount_but_different_unpin_outcome_is_visible(self):
        state = catalog()
        auto = state.make_plan((), resident_ids=(2,))
        both = state.make_plan((2,), resident_ids=(2,))
        self.assertEqual(auto.extra_profile_ids, both.extra_profile_ids)
        self.assertIn('取消常驻后本配置移除', auto.confirm_note)
        self.assertIn('取消常驻后本配置仍保留', both.confirm_note)
        self.assertNotEqual(auto.confirm_note, both.confirm_note)

    def test_unpin_summary_and_confirmation_match_without_starting_a_write(self):
        for keep in (True, False):
            state = catalog(True, keep)
            view = self.editor(state)
            view.resident_vars[2].set(False)
            view._apply_multisub()
            summary = view.multisub_summary.configure.call_args.kwargs['text']
            self.assertIn('仍在当前主配置使用' if keep else '从当前主配置移除', summary)
            plan = view.app.apply_classic_multisub.call_args.args[0]
            app = self.override_app(state)
            with patch.object(main, 'override_script_text', return_value='fixture'), \
                    patch.object(main.messagebox, 'askyesno', return_value=False) as ask:
                main.App.configure_override(app, multisub=plan)
            note = ask.call_args.args[1]
            self.assertIn('本次取消常驻后仍在本配置使用' if keep else '移除附加订阅「常用乙」', note)
            self.assertIn('只影响当前主配置', note)
            app.save.assert_not_called()
            self.assertIsNone(app.override_cancel)

    def test_restore_cancel_and_failed_restore_keep_edits_for_same_main_only(self):
        state = catalog(True)
        view = self.editor(state)
        view.resident_vars[2].set(False)
        view.profile_vars[2].set(True)
        original = view._draft_edits()
        view._restore_multisub()
        view.app.configure_override.assert_called_once_with(restore=True, restore_preview=state)
        self.assertEqual(view._draft_edits(), original)
        view.app.configure_override.side_effect = lambda **kw: setattr(view.app, 'override_cancel', object())
        view._restore_multisub()
        self.assertIsNone(view.multisub_state)
        view.app.override_cancel = None
        view._show_multisub(state, draft=view._pending_draft)
        self.assertEqual(view._draft_edits(), original)
        other = replace(catalog(), current_profile_id=2)
        view._show_multisub(other, draft=original)
        self.assertIsNone(view._draft_edits())

    def test_inherited_pin_not_yet_mounted_is_not_described_as_removed(self):
        state = catalog(True)
        first, other = state.resident.recipients
        flags = replace(state.resident, recipients=(replace(first, pins=()), other), pending=True)
        state = replace(state, resident=flags, extra_profile_ids=())
        view = self.editor(state)
        view.resident_vars[2].set(False)
        view._apply_multisub()
        self.assertIn('当前主配置未挂载', view.multisub_summary.configure.call_args.kwargs['text'])
        plan = view.app.apply_classic_multisub.call_args.args[0]
        with patch.object(main, 'override_script_text', return_value='fixture'), \
                patch.object(main.messagebox, 'askyesno', return_value=False) as ask:
            main.App.configure_override(self.override_app(state), multisub=plan)
        self.assertNotIn('当前主配置将移除', ask.call_args.args[1])

    def test_modal_change_invalidates_named_restore_before_save(self):
        state = catalog(True)
        app = self.override_app(state)
        def changed(title, text, **kw):
            self.assertIn('只还原「主甲」', text)
            self.assertIn('其他主配置不变', text)
            self.assertIn('取消勾选', text)
            app.source_hub.multisub_state = replace(state, script_revision=b'changed')
            return True
        with patch.object(main.messagebox, 'askyesno', side_effect=changed):
            main.App.configure_override(app, restore=True, restore_preview=state)
        app.save.assert_not_called()
        self.assertIsNone(app.override_cancel)
        self.assertIn('未还原', app.display.call_args.args[0])

    def test_settings_restore_follows_the_same_named_preview(self):
        current = catalog(True)
        app = self.override_app(current)
        app._subscription_identity = current.current_profile_id
        with patch.object(main.messagebox, 'askyesno', return_value=False) as ask:
            main.App.configure_override(app, restore=True)
        self.assertIn(current.current.name, ask.call_args.args[1])
        app.save.assert_not_called()

    def test_settings_restore_without_panel_still_cannot_touch_a_new_main(self):
        app = self.override_app(None)
        app._subscription_identity = 1
        with patch.object(main, 'find_root', return_value=object()), \
                patch.object(main, 'check_current_profile', return_value=(2, 'script', 45, 26)), \
                patch.object(main, 'find_executable', return_value=None) as find, \
                patch.object(main, 'change_override') as write, \
                patch.object(main.threading, 'Thread', lambda target, daemon: SimpleNamespace(start=target)):
            main.App.configure_override(app, restore=True, confirmed=True)
        find.assert_not_called()
        write.assert_not_called()

    def test_restore_binds_preview_before_stop_and_again_at_write(self):
        for rejected in (False, True):
            state = catalog(True)
            app = self.override_app(state)
            profile = (1, 'script', 44, 26)
            with patch.multiple(main, find_root=Mock(return_value=object()),
                                offline_lock=Mock(return_value=nullcontext())), \
                    patch.object(main, 'check_current_profile', return_value=profile) as check, \
                    patch.object(main, 'find_executable', return_value=None) as find, \
                    patch.object(main, 'change_override', return_value=True) as write, \
                    patch.object(main.threading, 'Thread', lambda target, daemon: SimpleNamespace(start=target)):
                if rejected:
                    check.side_effect = main.SetupError('预览已变化')
                main.App.configure_override(app, restore=True, confirmed=True, restore_preview=state)
            self.assertIs(check.call_args.kwargs['restore_preview'], state)
            if rejected:
                find.assert_not_called()
                write.assert_not_called()
            else:
                self.assertIs(write.call_args.kwargs['restore_preview'], state)
                self.assertEqual(write.call_args.kwargs['expected_profile'], profile)


class LoadActions(unittest.TestCase):
    def test_both_panels_show_recheck_for_partial_and_repair_only_for_empty(self):
        partial = multi.FileLoad('甲', 2, 1, 10)
        empty = multi.FileLoad('乙', 3, 0, 5)
        for sources in ((partial,), (empty,), (partial, empty), (replace(partial, count=None),)):
            status = multi.HydrationStatus(1, b'', sources)
            expected = '补载附加来源' if empty in sources else '重新核对'
            for cls, module in ((ClassicSources, 'subscription_strip'), (all_nodes.AllNodes, 'all_nodes')):
                panel = cls.__new__(cls)
                panel.app = SimpleNamespace(data={})
                panel.local, panel.job, panel.reviewed, panel._state = False, None, None, None
                for key in ('load_bar', 'load_panel', 'load_button', 'load_note', 'search', 'render',
                            'title', 'status', 'strip', 'choice', 'count', 'note', 'extra', 'more'):
                    setattr(panel, key, Mock())
                with patch(module+'.hydration_status', return_value=status), \
                        patch.object(all_nodes, 'classic_sources', return_value=([], {})):
                    panel.refresh()
                panel.load_button.set_text.assert_called_with(expected)
                text = panel.load_note.configure.call_args.kwargs['text']
                if partial in sources:
                    self.assertIn('过滤条件', text)
                    self.assertIn('非空来源不会补载', text)
                if empty not in sources:
                    self.assertNotIn('补载附加来源', text)
        self.assertFalse(multi.HydrationStatus(1, b'', (replace(partial, count=10),)).needs_check)

    def test_unknown_profile_hint_matches_button(self):
        status = multi.HydrationStatus(1, b'', (), '主配置待核实，可先点「补载附加来源」。')
        self.assertIn(status.action_label, status.short_hint())
        self.assertNotIn('补载', status.short_hint())


class RepairPreview(unittest.TestCase):
    def setUp(self):
        self.view = panel = all_nodes.AllNodes.__new__(all_nodes.AllNodes)
        panel.app = app = self.app = SimpleNamespace(root=Mock(), closing=False, local_task='',
            generation=1, downloading_update=False, s=Settings(), _work=Mock(), exit_app=Mock(),
            _change_blocked=Mock(return_value=''), _has_domain_draft=Mock(return_value=False),
            backend=SimpleNamespace(sources=SimpleNamespace(recovery_required=False, revision=3)))
        panel.tell, panel.local, panel.dirty = Mock(), True, False
        self.options = [SimpleNamespace(label='甲', signature=b'fixture')]
        self.read = self.enterContext(patch.object(flcache, 'repair_choices', return_value=self.options))
        self.fill = self.enterContext(patch.object(flcache, 'fill_missing'))
        self.ask = self.enterContext(patch.object(all_nodes.messagebox, 'askyesno', return_value=True))
        self.thread = self.enterContext(patch('threading.Thread'))

    def resolve(self):
        self.thread.call_args.kwargs['target']()
        self.ask.assert_not_called()
        self.app.root.after.call_args.args[1]()

    def test_no_parse_or_confirmation_in_click_and_no_duplicate_worker(self):
        self.view.repair_sources()
        self.view.repair_sources()
        self.thread.assert_called_once()
        self.read.assert_not_called()
        self.resolve()
        self.ask.assert_called_once()
        self.fill.assert_not_called()
        self.app._work.call_args.args[2]()
        self.fill.assert_called_once_with(self.app.backend, self.options, settings=self.app.s)

    def test_restarted_import_rechecks_digest_in_existing_worker(self):
        self.view.repair_sources(expected='stale')
        self.read.assert_not_called()
        with self.assertRaisesRegex(Problem, '配置发生变化'):
            self.app._work.call_args.args[2]()
        self.fill.assert_not_called()
        self.view.repair_sources(expected=flcache.batch_key(self.options))
        self.app._work.call_args.args[2]()
        self.fill.assert_called_once()
        self.ask.assert_not_called()
        self.thread.assert_not_called()

    def test_classic_cancel_never_exits(self):
        self.view.local = False
        self.ask.return_value = False
        self.view.repair_sources()
        self.resolve()
        self.ask.assert_called_once()
        self.app.exit_app.assert_not_called()
        self.assertFalse(self.view._repair_scan)

    def test_classic_restart_carries_only_the_confirmed_inventory_digest(self):
        from standalone import mode
        self.view.local = False
        self.app.restart_in_other_mode = True
        with patch.object(mode, 'repair_digest', ''):
            self.view.repair_sources()
            self.resolve()
            self.app.exit_app.assert_called_once_with(change_mode=True)
            self.assertEqual(mode.repair_digest, flcache.batch_key(self.options))
            self.fill.assert_not_called()

    def test_stale_generation_and_new_draft_suppress_late_preview(self):
        self.view.repair_sources()
        self.app.generation += 1
        self.resolve()
        self.view.repair_sources()
        self.view.dirty = True
        self.resolve()
        self.ask.assert_not_called()
        self.app._work.assert_not_called()

    def test_catalog_changed_during_consent_stops_fill(self):
        def changed(*a, **kw):
            self.app.backend.sources.revision += 1
            return True
        self.ask.side_effect = changed
        self.view.repair_sources()
        self.resolve()
        self.app._work.assert_not_called()
        self.assertIn('已变化', self.view.tell.call_args.args[0])

    def test_read_failure_is_redacted_and_allows_retry(self):
        self.read.side_effect = OSError('private-path')
        self.view.repair_sources()
        self.resolve()
        self.assertNotIn('private-path', repr(self.view.tell.call_args))
        self.ask.assert_not_called()
        self.view.repair_sources()
        self.assertEqual(self.thread.call_count, 2)

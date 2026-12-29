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
from subscription_strip import ClassicSources, SubscriptionStrip, profile_tiles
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
        view.app = SimpleNamespace(override_cancel=None, apply_classic_multisub=Mock(), configure_override=Mock(),
                                   _client_progress="正在更新订阅")
        view.cancel_wait = Mock()
        view.resident_open = False
        view._pending_draft, view._drafts = None, {}
        view.undo_draft = Mock()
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

    def test_each_row_owns_its_effective_check_and_only_marker_changes_go_to_confirmation(self):
        state = catalog(True, True)
        view = self.editor(state)
        self.assertIsNot(view.effective_vars[1], view.effective_vars[2])
        view.effective_vars[2].set(False)
        self.assertTrue(view.effective_vars[1].get())
        view.resident_vars[2].set(False)
        view._resident_clicked(2)
        view.app.apply_classic_multisub.assert_called_once()
        self.assertEqual(view.app.apply_classic_multisub.call_args.args[0].extra_profile_ids, (2,))
        view = self.editor(catalog(True, False))
        view.resident_vars[2].set(False)
        view._resident_clicked(2)
        view.app.apply_classic_multisub.assert_not_called()
        self.assertEqual(view._pending_profiles[2], '待移出当前组合')
        self.assertTrue(view.apply_state.enabled)
        view.effective_vars[2].set(True)
        view._source_clicked(2)
        self.assertTrue(view.profile_vars[2].get())

    def test_drafts_follow_only_their_own_main_and_undo_never_writes(self):
        state = catalog()
        view = self.editor(state)
        view.profile_vars[2].set(True)
        view._update_multisub()
        view.undo_draft.configure.assert_called_with(state='normal')
        view._remember_draft(2)
        self.assertIsNone(view._pending_draft)
        view._show_multisub(None)
        view._remember_draft(None)
        view._remember_draft(1)
        view._show_multisub(state, draft=view._pending_draft)
        self.assertTrue(view.profile_vars[2].get())
        view._discard_draft()
        self.assertFalse(view.profile_vars[2].get())
        self.assertIsNone(view._draft_edits())
        self.assertFalse(view._drafts)
        view.undo_draft.configure.assert_called_with(state='disabled')
        view.app.apply_classic_multisub.assert_not_called()
        view.app.configure_override.assert_not_called()

    def test_escape_returns_to_primary_zero_without_reverting_pending_edits(self):
        view = self.editor(catalog())
        view.strip, view.refresh = Mock(disabled=False), Mock()
        view.rows, view.reviewed = (SimpleNamespace(identity=0), SimpleNamespace(identity=2)), 2
        view.profile_vars[2].set(True)
        self.assertEqual(view._return_to_primary(), 'break')
        self.assertEqual(view.reviewed, 0)
        self.assertTrue(view.profile_vars[2].get())
        view.app.apply_classic_multisub.assert_not_called()
        view._return_to_primary()
        view.refresh.assert_called_once_with()

    def test_source_preview_tracks_checks_without_claiming_load_or_losing_controller_evidence(self):
        view = self.editor(catalog())
        summary = SimpleNamespace(current=SimpleNamespace(identity=1,name='A'),
                                  others=(SimpleNamespace(identity=2,name='B'),))
        view.rows, view.reviewed = profile_tiles(summary), 2
        view.strip, view.choice, view.note = Mock(), Mock(), Mock()
        view.strip.live = True
        view.strip.with_hint.side_effect = lambda text: text
        view.profile_vars[2].set(True)
        view._update_multisub()
        def preview():
            return view.strip.present_rows.call_args.args[0][1]
        self.assertEqual(preview().pending,'待加入当前组合')
        self.assertFalse(preview().checked)
        self.assertEqual(view.choice.configure.call_args.kwargs['values'][1], '#2 B · 未启用 · 待加入当前组合')
        self.assertIn('确认后生效',view.note.configure.call_args.kwargs['text'])
        view.resident_vars[2].set(True)
        view._update_multisub()
        self.assertEqual(preview().pending,'待设常驻')
        view._discard_draft()
        self.assertEqual(preview().pending,'')
        self.assertEqual(view.choice.configure.call_args.kwargs['values'][1], '#2 B · 未启用')
        status = multi.HydrationStatus(1, b'', (multi.FileLoad('B',2,0,10),))
        view.rows = profile_tiles(summary, (2,), status)
        view._show_multisub(catalog(pinned=True, local=True))
        view.resident_vars[2].set(False)
        view._update_multisub()
        self.assertEqual(preview().pending,'待取消常驻')
        view.profile_vars[2].set(False)
        view._update_multisub()
        self.assertEqual(preview().pending,'待移出当前组合')
        self.assertEqual(preview().badge,'为空')
        self.assertIn('为空',view.note.configure.call_args.kwargs['text'])
        self.assertFalse(view.rows[1].pending)
        view.app.apply_classic_multisub.assert_not_called()
        view.app.configure_override.assert_not_called()

    def test_unavailable_sources_retain_session_edits_until_the_next_successful_read(self):
        state = catalog()
        for field, partial in [('resident_vars', replace(state, resident=None)),
                               ('profile_vars', replace(state, profiles=state.profiles[:1]))]:
            with self.subTest(field=field):
                view = self.editor(state)
                getattr(view, field)[2].set(True)
                edits = view._draft_edits()
                view._show_multisub(partial, draft=edits)
                self.assertEqual(view._draft_edits(), edits)
                self.assertIn('暂不可用', view.multisub_summary.configure.call_args.kwargs['text'])
                view._show_multisub(state, draft=view._draft_edits())
                self.assertTrue(getattr(view, field)[2].get())
                self.assertIsNone(view._unavailable_edits)
                view.app.apply_classic_multisub.assert_not_called()

    def test_background_read_blocks_apply_and_restore_without_erasing_the_draft(self):
        view = self.editor(catalog())
        view.profile_vars[2].set(True)
        view._scan_pending = True
        view._apply_multisub()
        view._restore_multisub()
        view.app.apply_classic_multisub.assert_not_called()
        view.app.configure_override.assert_not_called()
        self.assertTrue(view.profile_vars[2].get())
        view._scan_pending = False
        self.assertIsNotNone(view._update_multisub())

    def test_jump_waits_for_layout_and_never_scrolls_a_page_the_user_has_left(self):
        view = ClassicSources.__new__(ClassicSources)
        view.app = SimpleNamespace(active_page=6)
        view.area, view.profiles_card = Mock(), Mock()
        view._scan_pending, view._preview_job = False, None
        view.rows, view.reviewed = (0, 2), 0
        view.profiles_card.winfo_ismapped.side_effect = [False, True]
        view.profiles_card.winfo_height.return_value = 218

        def tick():
            _, callback, *args = view.area.after.call_args.args
            callback(*args)

        view.reveal_selection(0)
        tick()
        view.area.reveal.assert_not_called()
        tick()
        view.area.reveal.assert_called_once_with(view.profiles_card)
        self.assertIsNone(view._preview_target)
        view.reveal_selection(0)
        view.app.active_page = 7
        tick()
        self.assertIsNone(view._preview_target)
        view.area.reveal.assert_called_once()

    def test_tile_zero_can_receive_focus_and_open_without_treating_it_as_empty_space(self):
        strip = SubscriptionStrip.__new__(SubscriptionStrip)
        strip._hit = Mock(return_value=0)
        strip.focus_set, strip.command, strip.reviewed = Mock(), Mock(), 1
        strip._press(None)
        strip._release(None)
        strip.focus_set.assert_called_once()
        strip.command.assert_called_once_with(0)

    def override_app(self, state):
        app = Mock(s=Settings(), data={}, fields={}, config_read_failed=False, override_cancel=None,
                   updating=False, runtime_busy=False, egress_busy=False, diagnostic_busy=False,
                   closing=False, busy=False, form_timer=None, _startup_regions=None, switch_lock=nullcontext())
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
        view.cancel_wait.pack.assert_called_once()
        view.multisub_summary.configure.assert_called_with(text="正在更新订阅")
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
    def test_tiles_never_claim_success_for_unknown_or_unexpected_loads(self):
        summary = SimpleNamespace(current=SimpleNamespace(identity=1,name='A'),
                                  others=(SimpleNamespace(identity=2,name='B'),))
        for count,expected,badge in ((None,10,'待核对'), (0,10,'为空'), (1,None,'待核对'),
                                    (7,10,'部分载入'),(10,10,'已载入'),(14,10,'数量不符')):
            status=multi.HydrationStatus(1, b'', (multi.FileLoad('B',2,count,expected),))
            tile=profile_tiles(summary,(2,),status)[1]
            self.assertEqual(tile.badge,badge)
            self.assertNotIn('None',tile.hint)
            stale=profile_tiles(summary,(2,),replace(status, profile_id=3))[1]
            self.assertEqual(stale.badge,'已挂载')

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

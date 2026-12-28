"""Source choices through the desktop worker and real in-memory catalog, without Tk or a core."""
from copy import deepcopy
from queue import Queue
from threading import Lock
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from monitor import Settings
from . import desktop
from .backend import Backend
from .source_groups import SourceGroups
from .sources import Problem
from .test_resident import Catalog, GROUP


class ResidentActions(TestCase):
    def setUp(self):
        self.store = store = Catalog()
        store.backup_warning = ''
        self.backend = backend = Backend.__new__(Backend)
        backend.sources, backend.core = store, None
        self.app = app = desktop.Desktop.__new__(desktop.Desktop)
        app.backend, app.s = backend, Settings()
        app.active_page, app.runtime_revision, app.monitor_retry_at = 6, 0, 0
        app.events, app.switch_lock = Queue(), Lock()
        app._source_target_id = app.review_id = app.cancel = app.import_job = None
        app.config_read_failed = app.downloading_update = app.diagnostic_waiting = False
        app.runtime_busy = app.changing_live = app.closing = False
        app.local_task = app.local_kind = ''
        app.cache_options = []
        app.inventory = Mock(dirty=False, index=7)
        app.app_routes = Mock(writing=False)
        app._live = Mock(return_value=True)
        app._restore_blocked = Mock(return_value=False)
        for key in ('use_btn','resident_btn','solo_btn','previous_btn','profiles','display','invalidate','status',
                    '_reset_subscriptions','_reset_connection','_close_more','_import_message','_health_event',
                    'record','local_area','proxy_bar','refresh_runtime','apply_node_snapshot'):
            setattr(app,key,Mock())
        for name in ('source_panel', 'switch_prompt', 'switch_detail', 'switch_subject',
                     'switch_once', 'switch_cancel', 'source_actions', 'strip'):
            setattr(app, name, Mock())
        app.source_picker = MagicMock()
        app.source_picker.winfo_manager.return_value = ''
        app.previous_btn.master.winfo_manager.return_value = ''
        self.notes = []
        self.jobs = []
        app._local_view = self.render
        self.enterContext(patch.object(desktop.main, 'start_worker', self.defer))
        self.enterContext(patch.object(desktop.messagebox,'askyesno',side_effect=AssertionError('unexpected prompt')))
        self.render()

    def render(self, message=None):
        if message is not None:
            self.notes.append(message)
        self.target = self.app._render_source_actions(self.app._review(), not self.app.local_task)

    def preview(self, key):
        rows = self.store.display_items
        self.app.profiles.current.return_value = rows.index(self.store.row(key))
        self.app._use()

    def defer(self, action, **options):
        self.jobs.append(action)
        return True

    def finish(self):
        self.assertEqual(len(self.jobs),1)
        self.jobs.pop()()
        event = self.app.events.get_nowait()
        self.app._handle_event(event)
        self.assertFalse(self.app.local_task)
        return event

    def test_escape_from_preview_follows_current_source_without_applying(self):
        self.preview(2)
        self.app.strip = Mock(disabled=False)
        self.app.profiles.current.return_value = 0
        self.assertEqual(self.app._return_to_primary(), 'break')
        self.assertEqual(self.app.review_id, self.store.active['id'])
        self.assertEqual(self.target, self.store.active)
        self.assertEqual(self.store.selected, (1,))
        self.assertFalse(self.jobs)
        self.preview(2)
        self.app.strip.disabled = True
        self.app._return_to_primary()
        self.assertEqual(self.app.review_id, 2)

    def test_paused_offline_preview_only_applies_after_confirmation_and_cancels_on_new_preview(self):
        self.app.s = Settings(paused=True, group_policies={GROUP:{'regions':['日本']}})
        self.store.remember({GROUP:'Tokyo-B'})
        self.preview(2)
        self.app._use_selected()
        self.finish()
        self.assertIn('预选', self.app.switch_detail.configure.call_args.kwargs['text'])
        self.assertEqual(self.store.selected, (1,))
        self.app._cancel_switch()
        self.app._accept_switch()
        self.assertFalse(self.jobs)
        self.app._use_selected()
        self.finish()
        self.preview(3)
        self.app._accept_switch()
        self.assertFalse(self.jobs)
        self.assertEqual(self.store.selected, (1,))
        self.preview(2)
        self.app._use_selected()
        self.finish()
        self.app._accept_switch()
        self.finish()
        self.assertTrue(self.app.s.paused)
        self.assertEqual(self.store.selected, (2,))
        self.assertTrue(self.store.picks[GROUP].startswith('Tokyo-'))
        self.app._accept_switch()
        self.assertFalse(self.jobs)

    def test_default_and_mark_current_are_metadata_only_even_with_an_unsaved_draft(self):
        self.assertFalse(self.store.resident_ids)
        self.app.resident_btn.set_text.assert_called_with('设为常驻')
        self.assertIn('当前选择不变', self.app._source_hint(self.target))
        self.app.inventory.dirty = True
        self.app._toggle_resident()
        self.assertEqual(self.app.local_kind, 'resident')
        self.assertFalse(self.store.resident_ids)
        self.finish()
        self.assertEqual(self.store.resident_ids,(1,))
        self.assertEqual(self.store.selected,(1,))
        self.app.resident_btn.set_text.assert_called_with('取消常驻')
        self.assertIn('仍为主订阅', self.app._source_hint(self.target))
        self.app._toggle_resident()
        self.finish()
        self.assertIn('仍为主订阅', self.notes[-1])
        self.assertFalse(self.store.resident_ids)
        self.assertFalse(self.store.read_ids)
        self.app.inventory.refresh.assert_not_called()
        self.app._reset_connection.assert_not_called()

    def test_preview_add_cancel_and_physical_number_differ_from_catalog_id(self):
        self.store.row(3)['number'] = 37
        self.preview(3)
        self.assertIn('立即加入当前组合',self.app._source_hint(self.target))
        self.assertIn('连接后生效',self.app._source_hint(self.target))
        self.app._toggle_resident()
        self.assertEqual(self.app.local_kind,'mix')
        self.assertEqual(self.store.selected,(1,))
        self.finish()
        self.assertEqual(self.store.selected,(1,3))
        self.assertEqual(self.store.resident_ids,(3,))
        self.assertEqual(self.target['id'],3)
        self.assertIn('#37',self.notes[-1])
        self.assertIn('立即从当前组合移除',self.app._source_hint(self.target))
        self.app._toggle_resident()
        self.finish()
        self.assertIn('已从当前组合移除',self.notes[-1])
        self.assertEqual(self.store.selected,(1,))
        self.assertFalse(self.store.resident_ids)

    def test_default_switch_solo_and_return_preserve_individual_filters(self):
        self.backend.mix_sources([1,3],{'3':['US']},self.app.s)
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.preview(2)
        self.app._use_selected()
        self.finish()
        self.assertEqual(self.store.selected,(2,3))
        self.assertIn('#3（已选 2/3）',desktop._source_summary(self.store))
        self.assertIn('全部节点',self.app._source_hint(self.target))
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.assertEqual(self.store.selected,(2,))
        self.assertEqual(self.store.resident_ids,(3,))
        self.assertIn('临时单独使用',self.notes[-1])
        self.assertIn('「恢复之前组合」',self.notes[-1])
        self.assertIn('「恢复之前组合」',self.app._source_hint(self.target))
        self.assertIn('常驻 #3（未启用）',desktop._source_summary(self.store))
        self.app.use_btn.configure.assert_called_with(state='normal')
        self.app._use_selected()
        self.finish()
        self.assertEqual(self.store.selected,(2,3))
        self.assertEqual(self.store.mix['excluded'],{'3':['US']})

    def test_inactive_resident_warns_before_clearing_previous_plan(self):
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.preview(1)
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.preview(3)
        hint = self.app._source_hint(self.target)
        self.assertIn('当前未启用', hint)
        self.assertIn('更改常驻会清除恢复记录', hint)
        self.assertIn('先点「恢复之前组合」', hint)
        self.assertNotIn('从当前组合移除', hint)
        self.app._toggle_resident()
        self.finish()
        self.assertIn('已清除之前组合的恢复记录', self.notes[-1])
        self.assertNotIn('恢复之前组合', self.app._source_hint(self.target))

    def test_solo_without_prior_mix_only_suggests_the_available_action(self):
        self.app._toggle_resident()
        self.finish()
        self.preview(2)
        self.assertNotIn('恢复之前组合', self.app._source_hint(self.target))
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.assertIn('「应用常驻组合」', self.notes[-1])
        self.assertNotIn('恢复之前组合', self.notes[-1])
        self.app.use_btn.set_text.assert_called_with('应用常驻组合')
        self.app.previous_btn.configure.assert_called_with(state='disabled')

    def test_summary_uses_actual_members_after_refresh_with_dormant_exclusions(self):
        from .poolset import prepare
        self.backend.mix_sources([1,3],{'3':['US']},self.app.s)
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.assertIn('恢复原勾选',self.app._source_hint(self.target))
        self.store.refresh(3,['Tokyo-A','US','New'])
        self.preview(2)
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.store.refresh(3,['Tokyo-A','Tokyo-B','Later'])
        self.app._use_selected()
        self.finish()
        self.store.refresh(3,['Tokyo-A','Tokyo-B','US','New'])
        self.assertEqual(set(prepare(self.store,self.store.mix)[1][1][1].values()),{'Tokyo-A','Tokyo-B'})
        summary = desktop._source_summary(self.store)
        self.assertIn('#3（已选 2/4）',summary)
        self.assertNotIn('Later',summary)

    def test_solo_on_filtered_resident_is_explicit_and_reversible(self):
        self.backend.mix_sources([1,3],{'3':['US']},self.app.s)
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.assertEqual(self.store.selected,(3,))
        self.assertIn('临时单用全部节点',desktop._source_summary(self.store))
        self.preview(2)
        self.app._use_selected()
        self.finish()
        self.assertEqual(self.store.selected,(2,3))
        self.assertEqual(self.store.mix['excluded'],{'3':['US']})

    def temporary_resident(self):
        self.backend.mix_sources([1,3], {'3':['US']}, self.app.s)
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.store.remember({GROUP:'Tokyo-B 〔3〕'})
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.assertEqual(self.store.selected, (3,))
        self.assertFalse(self.store.mix)
        self.assertIn('临时单用全部节点', desktop._source_summary(self.store))

    def test_pinning_after_temporary_use_keeps_scope_without_saying_solo(self):
        self.temporary_resident()
        self.preview(2)
        self.app._toggle_resident()
        self.finish()
        summary = desktop._source_summary(self.store)
        self.assertEqual(self.store.selected, (3, 2))
        self.assertIn('暂用全部节点', summary)
        self.assertIn('同时选用', summary)
        self.assertNotIn('临时单用', summary)

    def attach_live(self):
        api = Mock()
        api.proxies.return_value = {'snapshot': True}
        core = SimpleNamespace(api=api, settings=self.app.s, pools=SimpleNamespace(bank='old'))
        self.backend.core = core
        self.backend._remember_current = Mock()

        def install(target, files, commit, settings):
            commit(target['picks'])
            core.pools.bank = 'new'

        self.backend._install = Mock(side_effect=install)
        self.render()
        return core

    def test_same_source_hot_restore_disables_busy_and_duplicate_actions(self):
        self.temporary_resident()
        self.store.remember({GROUP:'US'})
        core = self.attach_live()
        self.app.use_btn.set_text.assert_called_with('应用常驻组合')
        self.app.use_btn.configure.assert_called_with(state='normal')
        self.app.solo_btn.configure.assert_called_with(state='disabled')
        self.app._use_selected(keep_residents=False)
        self.assertFalse(self.jobs)
        self.app._use_selected()
        self.assertEqual(self.app.local_kind, 'switch')
        self.app.use_btn.set_text.assert_called_with('切换中…')
        for btn in (self.app.use_btn, self.app.resident_btn, self.app.solo_btn):
            btn.configure.assert_called_with(state='disabled')
        self.app._use_selected()
        self.finish()
        self.assertIs(self.backend.core, core)
        self.assertEqual(self.store.selected, (3,))
        self.assertEqual(self.store.mix['excluded'], {'3':['US']})
        self.assertEqual(self.store.picks, {GROUP:'Tokyo-B'})
        self.assertIn('已选 2/3', desktop._source_summary(self.store))
        self.app.use_btn.set_text.assert_called_with('使用中')
        self.app.use_btn.configure.assert_called_with(state='disabled')
        self.app.solo_btn.configure.assert_called_with(state='normal')
        self.app.resident_btn.configure.assert_called_with(state='normal')
        self.app._reset_connection.assert_called_once_with(same_controller=True)
        self.app.apply_node_snapshot.assert_called_once_with(core.api.proxies.return_value)
        self.app._use_selected()
        self.assertFalse(self.jobs)
        self.backend._install.assert_called_once()

    def test_queued_restore_rechecks_scope_even_when_source_ids_are_unchanged(self):
        self.temporary_resident()
        self.app._use_selected()
        self.backend.use(self.store.row(3), self.app.s)
        self.store.remember({GROUP:'Tokyo-A'})
        with patch.object(self.backend, 'use') as use:
            self.finish()
            use.assert_not_called()
        self.assertIn('变化', self.notes[-1])
        self.assertEqual(self.store.picks, {GROUP:'Tokyo-A'})
        self.app.use_btn.configure.assert_called_with(state='disabled')
        self.app.solo_btn.configure.assert_called_with(state='normal')

    def test_same_source_offline_restore_respects_read_only_and_unsaved_draft(self):
        self.temporary_resident()
        self.app._render_source_actions(self.target, False)
        for btn in (self.app.use_btn, self.app.resident_btn, self.app.solo_btn):
            btn.configure.assert_called_with(state='disabled')
        self.render()
        self.app.inventory.dirty = True
        self.app._use_selected()
        self.assertFalse(self.jobs)
        self.assertIn('未保存', self.notes[-1])
        self.assertFalse(self.store.mix)
        self.app.inventory.dirty = False
        self.app._use_selected()
        self.assertEqual(self.app.local_kind, 'select')
        self.finish()
        self.app.use_btn.set_text.assert_called_with('已选择')
        self.app.use_btn.configure.assert_called_with(state='disabled')
        self.app.solo_btn.configure.assert_called_with(state='normal')
        self.assertEqual(self.store.mix['excluded'], {'3':['US']})

    def test_same_source_failure_keeps_override_and_reenables_restore(self):
        self.temporary_resident()
        self.attach_live()
        before = deepcopy(self.store.data)
        self.backend._install.side_effect = Problem('当前选择未能核对。')
        self.app._use_selected()
        self.finish()
        self.assertEqual(self.store.data, before)
        self.assertFalse(self.jobs)
        self.assertFalse(self.app.changing_live)
        self.app._reset_connection.assert_not_called()
        self.app.use_btn.set_text.assert_called_with('应用常驻组合')
        self.app.use_btn.configure.assert_called_with(state='normal')
        self.app.solo_btn.configure.assert_called_with(state='disabled')

    def test_plain_switch_without_residents_keeps_original_single_source_action(self):
        self.backend.mix_sources([1,3],{'3':['US']},self.app.s)
        self.preview(1)
        self.app.use_btn.set_text.assert_called_with('单独使用此订阅')
        self.app._use_selected()
        self.finish()
        self.assertEqual(self.store.selected,(1,))
        self.assertFalse(self.store.mix)
        self.assertFalse(self.store.resident_ids)

    def test_restore_button_uses_actual_order_and_respects_busy_and_unsaved_state(self):
        self.app.previous_btn.master.pack_forget.assert_called()
        self.backend.mix_sources([1,4,3], {'1':['US','Tokyo-A'], '4':['US'], '3':['Tokyo-B']}, self.app.s)
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.preview(1)
        self.assertIn('恢复原勾选', self.app._source_hint(self.target))
        self.app._use_selected(keep_residents=False)
        self.finish()
        self.assertIn('之前组合 #1 + #4 + #3', desktop._source_summary(self.store))
        self.app.previous_btn.master.pack.assert_called()
        self.app.previous_btn.configure.assert_called_with(state='normal')
        self.app.inventory.dirty = True
        self.app._restore_previous()
        self.assertFalse(self.jobs)
        self.app.inventory.dirty = False
        core = self.attach_live()
        self.app._restore_previous()
        self.app.previous_btn.configure.assert_called_with(state='disabled')
        self.app._restore_previous()
        self.finish()
        self.assertIs(self.backend.core, core)
        self.assertEqual(self.store.selected, (1,4,3))
        self.assertEqual(self.store.mix['excluded'], {'1':['Tokyo-A','US'], '4':['US'], '3':['Tokyo-B']})
        self.assertNotIn('resident_added', self.store.mix)
        self.app.previous_btn.master.pack_forget.assert_called()
        self.app.previous_btn.configure.assert_called_with(state='disabled')
        self.app._restore_previous()
        self.assertFalse(self.jobs)

    def test_queued_previous_plan_cannot_override_new_checkbox_edit(self):
        self.temporary_resident()
        self.app._restore_previous()
        self.backend.mix_sources([3], {'3':['Tokyo-A']}, self.app.s)
        latest = deepcopy(self.store.data)
        self.finish()
        self.assertIn('变化', self.notes[-1])
        self.assertEqual(self.store.data, latest)
        self.app.previous_btn.configure.assert_called_with(state='disabled')

    def test_switch_revalidates_residents_but_does_not_block_saved_pick_only(self):
        self.preview(2)
        self.app._use_selected()
        self.backend.set_resident(self.store.row(4),True,self.app.s,expected=self.store.revision)
        self.finish()
        self.assertIn('变化',self.notes[-1])
        self.assertEqual(self.store.selected,(1,4))
        self.app._use_selected()
        self.store._stamp += 1
        self.finish()
        self.assertEqual(self.store.selected,(2,4))

    def test_manual_member_cancel_keeps_membership_and_exclusions(self):
        self.backend.mix_sources([1,4],{'4':['US']},self.app.s)
        self.preview(4)
        before = deepcopy(self.store.mix)
        self.app._toggle_resident()
        self.finish()
        self.assertIn('仍保留在当前组合',self.app._source_hint(self.target))
        self.app._toggle_resident()
        self.finish()
        self.assertIn('仍保留在当前组合', self.notes[-1])
        self.assertEqual(self.store.mix,before)
        self.assertFalse(self.store.resident_ids)

    def test_manual_folder_uses_only_explicit_child_and_never_exposes_private_fields(self):
        child = self.store.row(4)
        child['display_parent'] = 3
        child['provider_key'] = 'f'*64
        self.preview(3)
        self.assertEqual(self.target['id'],3)
        self.app.source_picker.current.return_value = 1
        self.app._choose_source()
        self.assertEqual(self.target['id'],4)
        self.assertEqual(self.app._review()['id'],3)
        self.assertFalse(self.jobs)
        self.app._toggle_resident()
        self.finish()
        self.assertEqual(self.store.resident_ids,(4,))
        self.assertEqual(self.store.selected,(1,4))
        self.assertNotIn(3,self.store.read_ids)
        self.assertIn('本地来源',desktop._source_option_label(self.store,self.target,3))
        feedback = repr(self.notes) + repr(self.app.source_picker.mock_calls) + desktop._source_summary(self.store)
        for private in ('f'*64, child['blob'], 'Tokyo-A', 'fixture', '192.0.2.1'):
            self.assertNotIn(private,feedback)

    def test_folded_active_source_and_preview_are_not_interchangeable(self):
        self.store.physical = SourceGroups(owners={4:3})
        self.store.data['active'] = 4
        self.preview(3)
        self.assertEqual(self.target['id'],4)
        self.app._toggle_resident()
        self.finish()
        self.assertEqual(self.store.resident_ids,(4,))
        self.app.source_picker.current.return_value = 0
        self.app._choose_source()
        self.app.resident_btn.set_text.assert_called_with('设为常驻')
        self.assertEqual(self.target['id'],3)
        self.assertEqual(self.store.selected,(4,))

    def test_membership_changes_respect_drafts_and_stale_worker_revision(self):
        self.preview(4)
        self.app.inventory.dirty = True
        self.app._toggle_resident()
        self.assertFalse(self.jobs)
        self.assertIn('未保存',self.notes[-1])
        self.app.inventory.dirty = False
        self.app._toggle_resident()
        self.store._stamp += 1
        self.finish()
        self.assertFalse(self.store.resident_ids)
        self.assertIn('变化',self.notes[-1])
        self.assertEqual(self.store.selected,(1,))

    def test_regroup_before_click_never_redirects_to_a_different_source(self):
        self.preview(4)
        self.store.row(4)['display_parent'] = 3
        self.app._toggle_resident()
        self.assertFalse(self.jobs)
        self.assertFalse(self.store.resident_ids)
        self.assertIn('变化',self.notes[-1])

    def test_live_commit_and_failed_readback_keep_the_committed_receipt(self):
        api = Mock()
        api.proxies.side_effect = OSError('private detail')
        self.backend.core = SimpleNamespace(api=api,settings=self.app.s)
        self.backend._remember_current = Mock()
        self.backend._install = lambda target, files, commit, settings: commit({})
        self.preview(3)
        self.assertIn('立即加入当前组合', self.app._source_hint(self.target))
        self.assertNotIn('连接后生效', self.app._source_hint(self.target))
        self.app._toggle_resident()
        self.assertTrue(self.app.changing_live)
        self.finish()
        self.assertEqual(self.store.selected,(1,3))
        self.assertIn('已设为常驻',self.notes[-1])
        self.assertIn('无需重复应用',self.notes[-1])
        self.assertNotIn('private detail',self.notes[-1])
        self.assertEqual(self.target['id'],3)
        self.assertFalse(self.app.runtime_busy)
        self.app._reset_connection.assert_called_once_with(same_controller=True)
        self.preview(2)
        self.app._use_selected()
        self.assertEqual(self.app.local_kind,'switch')
        self.finish()
        self.assertEqual(self.store.selected,(2,3))
        self.assertIn('已切换订阅',self.notes[-1])

    def test_failed_install_reports_error_without_publishing_or_retry(self):
        self.backend.core = SimpleNamespace(api=Mock(),settings=self.app.s)
        self.backend._remember_current = Mock()
        self.backend._install = Mock(side_effect=Problem('请先核对锁定节点。'))
        self.preview(3)
        self.app._toggle_resident()
        self.finish()
        self.assertFalse(self.store.resident_ids)
        self.assertEqual(self.store.selected,(1,))
        self.assertIn('锁定节点',self.notes[-1])
        self.assertFalse(self.jobs)
        self.backend._install.assert_called_once()
        self.app._reset_connection.assert_not_called()

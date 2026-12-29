import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

from all_nodes import AllNodes
from monitor import load_settings


class ClassicInventoryTests(unittest.TestCase):
    def setUp(self):
        data = {
            '甲': {'type': 'Selector', 'all': ['日本 1', '日本 2', '美国 1'], 'now': '日本 1'},
            '乙': {'type': 'Selector', 'all': ['美国 1'], 'now': '美国 1'},
        }
        for name in data['甲']['all']:
            data[name] = {'type': 'SS', 'provider-name': '源'}
        settings = load_settings({'group': '甲', 'group_policies': {
            '甲': {'mode': '稳住 IP', 'regions': ['日本', '美国']},
            '乙': {'regions': ['美国']},
        }})
        app = self.app = SimpleNamespace(
            s=settings, data=data, independent=False, generation=1, active_page=7,
            connection_stale=False, current='日本 1', values={'美国 1': 8}, route_results={},
            views=SimpleNamespace(values={'sort': 'delay', 'density': 'compact', 'view': 'cards'}, stars=set()),
            manual_node=Mock(), root=Mock())
        pane = self.pane = AllNodes.__new__(AllNodes)
        pane.app, pane.index = app, 7
        pane.local = pane.dirty = pane._small = pane._tight = pane.plan_open = False
        pane.job = pane._source_key = pane._last_filters = pane._id_context = None
        pane.opened, pane.search_open, pane._view_filters = {}, {}, {}
        pane.skip, pane.baseline_skip, pane.scope = {}, {}, 'all'
        pane._note_until = 0
        for attr in ('query', 'target', 'source', 'scope_seg', 'locate_btn', 'measure_btn',
                     'stats', 'hint', 'cards', 'table'):
            setattr(pane, attr, Mock())
        pane.query.get.return_value = ''
        pane.query.set.side_effect = lambda value: setattr(pane.query.get, 'return_value', value)
        pane.probe = SimpleNamespace(labels=lambda _: {}, progress='', job=None)
        pane.refresh()

    def test_profile_list_is_not_a_controller_provider_list(self):
        self.pane.profile_box = Mock()
        self.app._home_subscription = SimpleNamespace(
            current=SimpleNamespace(name='A',identity=1), others=(SimpleNamespace(name='B',identity=2), SimpleNamespace(name='C',identity=3)))
        self.pane.refresh()
        labels = self.pane.profile_box.configure.call_args.kwargs['values']
        self.assertEqual(labels[1:], ('当前配置 · #1 A', '其他配置 · #2 B', '其他配置 · #3 C'))
        self.assertEqual(self.pane.source.configure.call_args.kwargs['values'], ('运行来源','源 · 附加节点源'))
        self.assertEqual(len(self.pane.groups), 1)
        self.pane.profile_box.current.return_value=2
        self.app.select_page=Mock()
        self.app.source_hub=Mock()
        self.pane.review_profile()
        self.app.select_page.assert_called_once_with(6)
        self.app.source_hub.choose.assert_called_once_with(2)
        self.app.manual_node.assert_not_called()

    def test_attached_profile_uses_active_marker_not_label_or_another_profiles_state(self):
        self.pane.profile_box = Mock()
        self.app._home_subscription = SimpleNamespace(
            current=SimpleNamespace(identity=1, name='主配置'),
            others=(SimpleNamespace(identity=2, name='源'), SimpleNamespace(identity=3, name='源')))
        mounts = SimpleNamespace(current_profile_id=1, managed=True, extra_profile_ids=(3,))
        self.app.source_hub = SimpleNamespace(multisub_state=mounts)
        self.pane.refresh()
        labels = self.pane.profile_box.configure.call_args.kwargs['values']
        self.assertEqual(labels[1:], ('当前配置 · #1 主配置', '其他配置 · #2 源', '已挂载 · #3 源'))
        self.assertNotIn('未启用', labels[0])
        mounts.current_profile_id = 4
        self.pane.refresh()
        self.assertNotIn('已挂载', self.pane.profile_box.configure.call_args.kwargs['values'][0])

    def test_all_selected_regions_are_switchable_in_stable_mode(self):
        pane = self.pane
        token = ('源', '美国 1')
        self.assertEqual(pane.tokens[token].delay, 8)
        self.assertEqual(pane.tokens[token].state, '可切换')
        pane.switch(token)
        self.app.manual_node.assert_called_once_with('美国 1')
        self.app.manual_node.reset_mock()
        self.app.data['甲']['all'].append('英国 1')
        self.app.data['英国 1'] = {'type': 'SS', 'provider-name': '源'}
        pane.refresh()
        self.assertEqual(pane.tokens['源', '英国 1'].state, '池外')
        pane.switch(('源', '英国 1'))
        self.app.manual_node.assert_not_called()
        self.assertIn('候选地区', pane._notice)
        pane.switch(('源', '日本 2'))
        self.app.manual_node.assert_called_once_with('日本 2')

    def test_clear_reopens_current_source_once_without_taking_focus(self):
        pane = self.pane
        pane.opened['源'] = False
        pane.query.set('美国')
        pane.refresh()
        pane.clear_filters()
        self.assertTrue(pane.opened['源'])
        self.assertEqual(pane.cards._locate, ('源', '日本 1'))
        pane.cards.locate.assert_not_called()
        pane.cards._locate = None
        pane.refresh()
        self.assertIsNone(pane.cards._locate)
        self.app.manual_node.assert_not_called()

    def test_successful_group_change_synchronizes_table_immediately(self):
        pane, app = self.pane, self.app
        app.views.values['view'] = 'list'
        pane.lookup, pane.single_source, pane._tree_view = {}, None, None
        pane._layout = Mock()
        pane.table.get_children.return_value = ()
        pane.table.insert.side_effect = lambda *args, values, **kwargs: values[0]
        pane.target.get.return_value = '乙'

        def activate(group):
            app.s = replace(app.s, group=group)
            app.current = app.data[group]['now']
            pane.job = 'pending'

        app.activate_group = activate
        pane.choose_group(None)
        app.root.after_cancel.assert_called_once_with('pending')
        self.assertEqual(pane._id_context[1], '乙')
        self.assertTrue(pane.tokens['源', '美国 1'].current)
        pane.table.see.assert_called_once_with('美国 1')
        pane.table.focus_set.assert_not_called()
        app.manual_node.assert_not_called()

    def test_group_change_preserves_filter_excluding_current(self):
        pane, app = self.pane, self.app
        pane.query.set('日本')
        pane.refresh()
        pane.cards._locate = None
        app.s = replace(app.s, group='乙')
        app.current = '美国 1'
        pane.refresh()
        self.assertEqual(pane.query.get(), '日本')
        self.assertNotIn(('源', '美国 1'), pane.tokens)
        self.assertIsNone(pane.cards._locate)
        app.manual_node.assert_not_called()

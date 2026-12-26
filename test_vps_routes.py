"""Behavior when a manual entry in FlClash is itself a selector."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import config_store
import main
import monitor


def selector(first, *rest):
    return {"type": "Selector", "now": first, "all": [first, *rest]}


class Submenu(unittest.TestCase):
    def setUp(self):
        self.s = monitor.Settings(group='Codex 出站', regions=('美国',))
        self.g = self.s.group
        self.g2 = self.s.known_bindings['google']
        self.child = '东京 · AI'
        self.a = 'Tokyo-TCP'
        self.b = 'Tokyo-TCP-B'
        self.other = '俄勒冈 · AI'
        self.data = {
            self.g: selector(self.child, self.other), self.g2: selector(self.child, self.other),
            self.child: selector(self.a, self.b), self.other: selector('Oregon-TCP'),
            self.a: {'type':'SSH'}, self.b: {'type':'SSH'}, 'Oregon-TCP': {'type':'SSH'},
        }
        self.api = Mock(s=self.s)
        self.api.delay.return_value = 83

    def test_region_inventory_includes_inactive_children_without_expanding_write_scope(self):
        child = 'Codex · 其他节点'
        self.data[self.g]['all'].append(child)
        self.data[child] = selector('新加坡-1','香港-2','自动','DIRECT')
        self.data.update({'新加坡-1':{'type':'TUIC'},'香港-2':{'type':'VLESS'},
                          '自动':{'type':'URLTest','all':['香港-2']},'DIRECT':{'type':'Direct'}})
        branches = monitor.nested_choices(self.data, self.g, self.s)
        leaves = monitor.nested_members(self.data, branches)
        self.assertEqual(set(leaves),{self.a,self.b,'Oregon-TCP','新加坡-1','香港-2'})
        self.assertEqual(leaves['香港-2'],child)
        self.assertEqual(monitor.measurement_members(self.data,self.g,self.s),[self.a])
        self.assertFalse(monitor.direct_member(self.data,self.g,'香港-2'))

    def test_branch_area_click_does_not_modify_saved_regions_or_select_a_node(self):
        app = object.__new__(main.App)
        app.s, app.data = self.s, self.data
        app._visible_branches = monitor.nested_choices(self.data,self.g,self.s)
        app.region_keys = ['全部线路','日本','美国']
        app._branch_area = ''
        app.render, app.save, app.manual_node = Mock(), Mock(), Mock()
        before = deepcopy(self.s)
        for key,expected in [('日本','日本'),('日本',''),('美国','美国'),('全部线路','')]:
            app.on_chip_click(key)
            self.assertEqual(app._branch_area,expected)
        app.select_all(False)
        self.assertEqual(app.s,before)
        app.save.assert_not_called()
        app.manual_node.assert_not_called()

    def test_observes_one_live_leaf_even_with_stale_pool(self):
        self.assertEqual(monitor.members(self.data, self.g), [])
        self.assertFalse(monitor.direct_member(self.data, self.g, self.a))
        self.assertEqual(monitor.measurement_members(self.data, self.g, self.s), [self.a])
        result = monitor.check(self.api, self.data, lambda: True, Mock())
        self.assertEqual(result.values, {self.a:83})
        self.assertEqual(result.current, self.child)
        self.assertFalse(result.switch)
        self.api.delay.assert_called_once_with(self.a)
        self.api.switch.assert_not_called()

    def test_two_sites_three_independent_roles_only_discard_changed_leaf(self):
        data, results = {}, {}
        for slot,role in (('google','TCP'),('codex','Code'),('other','Web')):
            group = self.s.known_bindings[slot]
            data[group] = selector('JP · '+role, 'US · '+role)
            for site,area in (('Tokyo','JP'),('Oregon','US')):
                primary = site + '-' + role
                data[area+' · '+role] = selector(primary, primary+'-B')
                data[primary] = {'type':'SSH'}
                data[primary+'-B'] = {'type':'SSH'}
            observed = monitor.measurement_members(data,group,self.s)
            self.assertEqual(observed, ['Tokyo-'+role])
            results[group] = monitor.GroupCheckResult(group,data[group]['now'],{observed[0]:47},None,'')
        for group in results:
            new = deepcopy(data)
            label = data[group]['now']
            new[label]['now'] += '-B'
            picked = monitor.checked_group_results(data,new,results)
            for key,row in picked.items():
                self.assertEqual(row.values, {} if key==group else results[key].values)

    def test_startup_never_reclaims_a_submenu(self):
        result = monitor.check(self.api, self.data, lambda:True, Mock(), startup=Mock())
        self.assertEqual(result.values, {})
        self.api.delay.assert_not_called()
        self.api.switch.assert_not_called()

    def test_only_unambiguous_manual_paths_are_admitted(self):
        for kind in ('nested', 'direct', 'repeated', 'loop', 'unknown', 'global', 'automatic', 'mixed'):
            with self.subTest(kind=kind):
                data = deepcopy(self.data)
                if kind == 'nested':
                    data[self.a] = selector(self.b)
                if kind == 'direct':
                    data[self.a] = {'type': 'Direct'}
                if kind == 'repeated':
                    data[self.child]['all'].append(self.a)
                if kind == 'loop':
                    data[self.child] = selector(self.g)
                if kind == 'unknown':
                    del data[self.a]
                if kind == 'global':
                    data[self.child] = selector('GLOBAL')
                if kind == 'automatic':
                    data[self.child]['type'] = 'URLTest'
                if kind == 'mixed':
                    data[self.g]['all'].append(self.b)
                self.assertFalse(monitor.nested_node(data, self.g, self.s))

    def test_no_support_for_sensitive_or_duplicate_bindings(self):
        for slot in ('muse', 'claude'):
            key = self.s.known_bindings[slot]
            self.data[key] = self.data[self.g]
            self.assertFalse(monitor.nested_choices(self.data, key, self.s))
        settings = replace(self.s,route_bindings={**self.s.route_bindings, 'google': self.g})
        self.assertFalse(monitor.nested_choices(self.data, self.g, settings))

    def test_parent_confirmation_needs_same_target_branch_and_leaf(self):
        initial = monitor.nested_stamp(self.data, self.g, self.child, self.s)
        self.assertTrue(initial)
        latest = deepcopy(self.data)
        self.api.proxies.return_value = latest
        def confirmed():
            return monitor.confirm_manual_selection(
                self.api, self.g, self.child, self.data, lambda _:None, submenu=initial)[1]
        self.assertTrue(confirmed())
        latest[self.child]['now'] = self.b
        self.assertFalse(confirmed())
        latest[self.child]['now'] = self.a
        latest[self.child]['all'].append("changed")
        self.assertFalse(confirmed())
        self.api.switch.assert_not_called()

    def test_submenu_measurements_need_positive_post_read(self):
        result = monitor.GroupCheckResult(self.g, self.child, {self.a:80}, None, '')
        latest = deepcopy(self.data)
        for change in ('unchanged','switched','read failure'):
            latest[self.child]['now'] = self.b if change=='switched' else self.a
            checked = monitor.checked_group_results(
                self.data, latest, {self.g:result}, snapshot_error=change=='read failure')[self.g]
            self.assertEqual(checked.values, result.values if change=='unchanged' else {})
            self.assertEqual(bool(checked.error), change!='unchanged')

    def test_oregon_and_measured_region(self):
        for name in ('Oregon-TCP', '俄勒冈 · 备用', 'Portland TCP', 'PDX-04'):
            self.assertEqual(monitor.name_region(name), '美国', name)


class ConfigGate(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)/'config.json'
        self.enterContext(patch.object(main, 'CONFIG', self.path))
        self.s = monitor.Settings(group='Codex 出站', group_policies={'Codex 出站':{
            'regions':['日本'], 'monitor_enabled':True, 'auto_switch_enabled':True}})
        config_store.write_config_json(self.path, self.s)
        self.app = app = main.App.__new__(main.App)
        app.s, app._config_revision = config_store.read_config_snapshot(self.path)
        app.config_read_failed = app.closing = app._pause_dirty = app._cooldown_dirty = False
        app._has_inventory_draft = app._restore_blocked = app._repair_draft = Mock(return_value=False)
        app.form_timer = app.override_cancel = None
        app.pending = app._startup_regions = object()
        app._set_quick, app._sync_backup_action, app.record, app.display = Mock(), Mock(), Mock(), Mock()
        app.invalidate = Mock()
        app._activate_preferences = Mock(return_value=True)

    def test_narrower_classic_policy_preserves_disk_and_has_immediate_write_veto(self):
        s = self.app.s
        new = replace(s, group_policies={s.group:{**s.group_policies[s.group], 'regions':[],
                                                       'auto_switch_enabled':False}})
        config_store.write_config_json(self.path, new)
        self.assertFalse(self.app._selection_authorized())
        self.app._check_disk_policy(5.)
        self.app._activate_preferences.assert_called_once_with(config_store.read_config_snapshot(self.path)[0],
                                                              reread=True)
        self.assertFalse(self.app.config_read_failed)
        self.assertTrue(self.app._selection_authorized())

    def test_extra_permissions_or_controller_change_must_be_reviewed(self):
        s = self.app.s
        for incoming in (replace(s, group_regions={s.group:['美国']}),
                         replace(s, api='http://127.0.0.1:16088'),replace(s, secret='different')):
            self.assertFalse(main._only_restrictions(s, incoming))
        self.assertFalse(main._only_restrictions(replace(s, paused=True), s))
        config_store.write_config_json(self.path,replace(s, secret='external'))
        before = self.path.read_bytes()
        self.app._check_disk_policy(10)
        self.assertTrue(self.app.config_read_failed)
        self.assertFalse(self.app._selection_authorized())
        self.assertIsNone(self.app.pending)
        self.app._activate_preferences.assert_not_called()
        self.assertFalse(self.app.save(notify=False))
        self.assertEqual(self.path.read_bytes(),before)
        self.assertNotIn('external', str(self.app.display.call_args_list))

    def test_preserve_dirty_inputs_on_external_pause(self):
        self.app._repair_draft.return_value = True
        config_store.write_config_json(self.path, replace(self.app.s, paused=True))
        self.app._check_disk_policy(2)
        self.assertTrue(self.app.config_read_failed)
        self.app._activate_preferences.assert_not_called()

    def test_independent_config_does_not_hot_swap_network(self):
        self.app.independent=True
        config_store.write_config_json(self.path, replace(self.app.s, paused=True))
        self.app._check_disk_policy(2)
        self.assertTrue(self.app.config_read_failed)
        self.app._activate_preferences.assert_not_called()

    def test_rapid_change_conflicts_before_poll(self):
        config_store.write_config_json(self.path, replace(self.app.s, paused=True))
        before = self.path.read_bytes()
        self.assertFalse(self.app.save(notify=False))
        self.assertTrue(self.app.config_read_failed)
        self.assertEqual(self.path.read_bytes(),before)

    def test_removed_or_corrupt_settings_do_not_enable_writes(self):
        self.path.unlink()
        self.assertFalse(self.app._selection_authorized())
        self.path.write_bytes(b'{broken')
        self.app._check_disk_policy(2)
        self.assertTrue(self.app.config_read_failed)
        self.app._activate_preferences.assert_not_called()

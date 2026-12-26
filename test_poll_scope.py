"""Scheduled and manual probes must agree on the limits of display-only reuse."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch
import main
from monitor import Settings, GroupCheckResult, reconcile_group_measurements as merge
from source_priority import LOCAL_ID


class PollScope(TestCase):
    def setUp(self):
        self.s = Settings(group='G', route_bindings=dict(google='G', other='O', codex='C', claude='P', muse='M'),
                          group_policies={'C': {'probe_url':'https://test.invalid/c'},
                                          'P': {'probe_url':'https://test.invalid/a'},
                                          'M': {'probe_url':'https://test.invalid/a'}},
                          url='https://test.invalid/a')
        self.data = {g:dict(type='Selector', now='US', all=['US','JP']) for g in 'GOCPM'}
        self.data.update({n:{'type':'Vless','id':n,LOCAL_ID:1} for n in ['US','JP']})
        self.g = GroupCheckResult('G','US',{'US':42},None,'')

    def test_cross_group_only_for_equivalent_policy_and_source(self):
        poll = merge(self.data, {}, {'G':self.g}, settings=self.s)
        self.assertEqual(poll['O'].values, {'US':42})
        self.assertFalse(poll['O'].values.own)
        for group in 'CPM':
            self.assertFalse(poll[group].values)
        changed = replace(self.s, group_policies={'G': {'threshold': 8000}})
        self.assertFalse(merge(self.data, poll, {}, settings=changed)['O'].values)
        self.data['US'][LOCAL_ID] = 2
        refreshed = merge(self.data, poll, {}, settings=self.s)
        self.assertFalse(refreshed['O'].values)
        self.assertFalse(refreshed['G'].values)

    def test_protected_never_donates_or_preserves_inactive_node(self):
        protected = self.g._replace(group='P')
        first = merge(self.data, {}, {'P':protected}, settings=self.s)
        self.assertFalse(first['G'].values)
        self.assertEqual(first['P'].values, {'US':42})
        self.data['P']['now'] = 'JP'
        self.assertFalse(merge(self.data, first, {}, settings=self.s)['P'].values)

    def test_newer_failure_does_not_leave_an_older_positive_hint(self):
        s = replace(self.s,group_policies={})
        with patch('monitor.time.monotonic', return_value=100):
            first = merge(self.data, {}, {'G':self.g}, settings=s)
        with patch('monitor.time.monotonic', return_value=102):
            rerun = merge(self.data, first, {'C':self.g._replace(group='C',values={'US':None})}, settings=s)
        self.assertEqual(first['O'].values,{'US':42})
        self.assertFalse(rerun['O'].values)
        self.assertEqual(rerun['G'].values,{'US':42})
        self.assertIsNone(rerun['C'].values['US'])

    def test_new_network_removes_live_marks_but_keeps_choices(self):
        a = main.App.__new__(main.App)
        a.s, a.data = self.s, self.data
        a.route_results, a.values = {'G':self.g}, {'US':42}
        a.domestic_health, a.connection_stale = {'test':43}, False
        a.watch, a._catalog_reader, a.render = Mock(), Mock(return_value=None), Mock()
        a.hero_node_var, a.hero_delay_var = Mock(), Mock()
        a._new_probe_session(network_changed=True)
        self.assertFalse(a.route_results or a.values or a.domestic_health)
        self.assertEqual(a.current,'US')
        a.watch.reset.assert_called_once()
        a.render.assert_called_once()

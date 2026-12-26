"""Offline checks for classic FlClash's two-level manual selectors."""
from copy import deepcopy
from dataclasses import asdict
import json
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock, patch

import diagnostics as diag
import monitor
import network_rescue as rescue
import probe_recheck as review
from traffic_watch import ControllerSource


AI, WG = '东京 · AI', '东京 · WG'
A, B, W = 'Tokyo-TCP-A', 'Tokyo-TCP-B', 'Tokyo-WG'
CODEX = 'https://codex.example/check'


def selector(now, *names):
    return {'type': 'Selector', 'now': now, 'all': list(names or (now,))}


class NestedRescue(TestCase):
    def setUp(self):
        self.settings = monitor.Settings(
            group='G', domestic_probe_domains=(),
            route_bindings=dict(google='G', codex='C', other='O', domestic='DIRECT', claude='P', muse='M'),
            group_policies={'G': {'auto_switch_enabled': True, 'regions': ['美国']},
                            'C': {'probe_url': CODEX}, AI: {'probe_url': 'https://wrong.example/child'}})
        self.data = {
            'G': selector(AI, AI, WG), 'C': selector(AI, AI, WG), 'O': selector(WG, AI, WG),
            AI: selector(B, A, B), WG: selector(W), A: {'type': 'SSH'}, B: {'type': 'SSH', 'id': 'b1'},
            W: {'type': 'WireGuard'}, 'DIRECT': {'type': 'Direct'},
            'P': selector('p1'), 'M': selector('m1'), 'p1': {'type': 'SS'}, 'm1': {'type': 'SS'},
        }
        self.api = Mock(spec=['proxies', 'configs', 'rules', 'delay', 'service_probe'])
        self.api.proxies.return_value = self.data
        self.api.configs.return_value = {'mode': 'rule', 'tun': {'enable': True}}
        self.api.rules.return_value = [{'type': 'Match', 'proxy': 'O'}]
        self.api.delay.return_value = 47
        self.api.service_probe.return_value = monitor.ServiceProbe(200, 51, {}, {})
        self.enterContext(patch.dict(monitor._provider_wait, {}, clear=True))
        self.enterContext(patch('network_rescue.read_windows_proxy_state', return_value={'enabled': False}))
        self.enterContext(patch.object(monitor.Controller, 'configs', self.api.configs))
        self.snapshots = self.enterContext(patch.object(monitor.Controller, 'proxies', return_value=self.data))
        self.transport = self.enterContext(patch.object(
            monitor.Controller, 'request', return_value=NS(status_code=200, json=lambda: {'delay': 47})))
        self.switch = self.enterContext(patch.object(monitor.Controller, 'switch'))

    def scan(self, routing_only=False):
        return diag.run_diagnostics(self.settings, controller=lambda _: self.api, log_path=False,
                                    windows_proxy=lambda: {}, port_open=lambda _: False, routing_only=routing_only)

    def sample(self, slot='codex'):
        return rescue.sample(self.settings, self.data, slot, ControllerSource(), lambda: True, False)

    def test_diagnostics_shows_verified_path_and_probes_only_current_leaves(self):
        before = deepcopy(self.data)
        report = self.scan()
        self.assertFalse(report.stale)
        self.assertNotIn('route.unsafe_terminal', {item.code for item in report.findings})
        paths = {f.title: f.detail for f in report.findings if f.code == 'pool.nested' and f.level == 'ok'}
        for slot, child, node in [('google', AI, B), ('codex', AI, B), ('other', WG, W)]:
            detail = paths[monitor.ROUTE_SPECS[slot]['title']]
            self.assertIn(child, detail)
            self.assertIn(node, detail)
            self.assertIn('不自动换点', detail)
        shared = [f for f in report.important_findings if f.code == 'route.shared_submenu']
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0].level, 'info')
        for name in ('Google', 'Codex', AI, B):
            self.assertIn(name, shared[0].detail)
        self.assertNotIn(WG, shared[0].detail)
        self.assertCountEqual([call.args[0] for call in self.api.delay.call_args_list], [B, B, B, W])
        self.assertEqual(monitor.members(self.data, 'G'), [])
        self.assertFalse(monitor.direct_member(self.data, 'G', B))
        self.assertEqual(self.data, before)
        exported = json.dumps(diag.diagnostic_export_payload(report, self.settings), ensure_ascii=False)
        for name in (AI, WG, B, W):
            self.assertNotIn(name, exported)
        self.assertIn('47 ms', exported)

    def test_routing_only_distinguishes_same_leaf_from_same_child(self):
        self.data['C'] = selector('另一子组')
        self.data['另一子组'] = selector(B)
        report = self.scan(routing_only=True)
        self.assertNotIn('共用子组', report.summary())
        self.assertIn(B, report.summary())
        self.api.delay.assert_not_called()
        self.api.service_probe.assert_not_called()

    def test_partial_other_path_does_not_fall_back_to_unverified_leaf_or_group(self):
        # Isolate the damaged submenu from the two valid parent menus.
        self.data['G'], self.data['C'] = selector(AI), selector(AI)
        for selection in ({'type': 'Selector', 'now': W}, selector('DIRECT'), selector(W, W, W)):
            with self.subTest(selection=selection), patch.dict(self.data, {WG: selection}):
                self.api.delay.reset_mock()
                report = self.scan()
                self.assertTrue(any(f.code == 'route.unsafe_terminal' and f.action == 'other'
                                    for f in report.findings))
                self.assertEqual({c.args[0] for c in self.api.delay.call_args_list}, {B})
                self.assertEqual(self.sample('other').evidence, 'no_pool')
        self.transport.assert_not_called()
        with patch.dict(self.settings.route_bindings, other='DIRECT'):
            self.api.delay.reset_mock()
            self.scan()
            self.assertCountEqual([c.args[0] for c in self.api.delay.call_args_list], [B, B, B, 'DIRECT'])

    def test_repair_requires_matching_child_leaf_and_live_identity(self):
        self.data['备用'] = selector(B)
        self.data['C']['all'].append('备用')
        report = self.scan()
        diag.require_current_evidence(self.api, self.settings, report.evidence)
        for key, fields in [(AI, {'now': A}), ('C', {'now': '备用'}), (B, {'id': 'b2'}),
                            (AI, {'type': 'URLTest'}), (AI, {'all': [A, B, B]})]:
            with self.subTest(key=key, fields=fields), patch.dict(self.data[key], fields):
                with self.assertRaises(ValueError):
                    diag.require_current_evidence(self.api, self.settings, report.evidence)

    def test_rotation_during_scan_disables_results_and_repair(self):
        changed = deepcopy(self.data)
        changed[AI]['now'] = A
        self.api.proxies.side_effect = [self.data, changed]
        report = self.scan()
        self.assertTrue(report.stale)
        self.assertFalse(report.evidence)
        self.assertIsNone(diag.diagnostic_repair_plan(report))

    def test_first_aid_uses_parent_url_and_never_tests_standby_or_writes_selection(self):
        before = asdict(self.settings), deepcopy(self.data)
        for slot, node, url in [('codex', B, CODEX), ('google', B, self.settings.url), ('other', W, self.settings.url)]:
            with self.subTest(slot=slot):
                self.transport.reset_mock()
                answer = self.sample(slot)
                self.assertEqual(answer.evidence, 'current')
                self.assertIn(node, answer.detail)
                self.assertEqual('共用子组' in answer.detail, node == B)
                self.transport.assert_called_once()
                request = self.transport.call_args
                self.assertEqual(request.args, ('GET', f'/proxies/{node}/delay'))
                self.assertEqual(request.kwargs['params'], {'url': url, 'timeout': 8000})
        self.assertEqual((asdict(self.settings), self.data), before)
        self.switch.assert_not_called()

    def test_cross_target_never_becomes_original_success_or_inventory_reading(self):
        ok = self.transport.return_value
        self.transport.side_effect = [NS(status_code=504), ok, ok]
        answer = self.sample()
        self.assertEqual(answer.evidence, 'cross_only')
        self.assertNotIn('当前节点有响应', answer.title)
        calls = self.transport.call_args_list
        self.assertEqual([c.args for c in calls], [('GET', f'/proxies/{B}/delay')] * 3)
        self.assertEqual([c.kwargs['params']['timeout'] for c in calls], [8000, 3500, 3500])
        self.assertEqual(len({c.kwargs['params']['url'] for c in calls}), 3)
        self.transport.reset_mock(side_effect=True)
        for names in ([], [A, W], AI, 'DIRECT'):
            self.assertEqual(review.recheck_failures(self.settings, self.data, names=names).status, 'empty')
        result, readings = review._review(self.settings, self.data, 'G', [B], None, None,
                                          review.probe_shard, slot='google')
        self.assertEqual((result.status, readings), ('empty', {}))
        self.transport.assert_not_called()
        self.switch.assert_not_called()

    def test_child_rotation_before_or_after_request_discards_both_success_and_timeout(self):
        changed = deepcopy(self.data)
        changed[AI]['now'] = A
        for code in (200, 504):
            self.transport.return_value.status_code = code
            for before in (True, False):
                with self.subTest(code=code, before=before):
                    self.transport.reset_mock()
                    self.snapshots.side_effect = [changed] if before else [self.data, changed]
                    self.assertIsNone(self.sample())
                    self.assertEqual(self.transport.call_count, 0 if before else 1)

    def test_fresh_controller_read_must_still_confirm_sharing_and_selector_type(self):
        for key, fields in [('G', {'now': WG}), (AI, {'type': 'URLTest'}), (B, {'id': 'b2'})]:
            with self.subTest(key=key):
                changed = deepcopy(self.data)
                changed[key].update(fields)
                self.snapshots.side_effect = [self.data, changed]
                result = review.recheck_failures(self.settings, self.data, group='C')
                self.assertEqual((result.status, result.current_status, result.same_ok), ('outdated', '', 0))

    def test_rotation_on_unselected_branch_does_not_cancel_other_line(self):
        changed = deepcopy(self.data)
        changed[AI]['now'] = A
        self.snapshots.side_effect = [self.data, changed]
        answer = self.sample('other')
        self.assertEqual(answer.evidence, 'current')
        self.assertIn(W, answer.detail)
        self.assertNotIn(AI, answer.detail)
        self.assertEqual(self.transport.call_args.args, ('GET', f'/proxies/{W}/delay'))

    def test_delivered_advice_expires_when_only_child_or_leaf_identity_changes(self):
        panel = object.__new__(rescue.RescuePanel)
        panel.app = NS(s=self.settings, data=self.data, generation=1, evidence_revision=1,
                       runtime_revision=1, quality_signature='unchanged', connection_stale=False,
                       config_read_failed=False)
        panel.slot, panel.network_epoch = 'codex', 0
        panel.advice, panel.shown_at, panel.stamp = self.sample(), 0, panel.state()
        self.assertFalse(panel.stale(1))
        for key, fields in [(AI, {'now': A}), (B, {'id': 'b2'}), ('G', {'now': WG})]:
            with self.subTest(key=key), patch.dict(self.data[key], fields):
                self.assertTrue(panel.stale(1))
        with patch.dict(self.data[B], history=[{'delay': 30}]):
            self.assertFalse(panel.stale(1))

    def test_dedicated_protected_groups_and_invalid_submenus_stay_closed(self):
        for key, fields in [('G', {'all': [AI, B]}), ('G', {'all': [AI, 'DIRECT']}),
                            (WG, {'type': 'URLTest'}), (AI, {'type': 'URLTest'}),
                            (AI, {'now': A, 'all': [B]}), (AI, {'all': [B, B]}),
                            (AI, selector('DIRECT')), (AI, selector('G')), (AI, selector(WG))]:
            with self.subTest(key=key, fields=fields), patch.dict(self.data[key], fields):
                self.api.delay.reset_mock()
                report = self.scan()
                self.assertTrue(any(f.code == 'route.unsafe_terminal' and f.action == 'google'
                                    for f in report.findings))
                self.assertFalse(any('pa.googleapis.com' in c.kwargs['url'] for c in self.api.delay.call_args_list))
                self.assertEqual(self.sample('google').evidence, 'no_pool')
                self.assertEqual(review.recheck_failures(self.settings, self.data, names=[B]).status, 'empty')
        for slot in monitor.RELIABILITY_ROUTES:
            group = self.settings.route_bindings[slot]
            with self.subTest(slot=slot), patch.dict(self.data[group], selector(AI)):
                self.api.service_probe.reset_mock()
                report = self.scan()
                self.assertTrue(any(f.code == 'route.unsafe_terminal' and f.action == slot
                                    for f in report.findings))
                self.assertNotIn(B, [c.args[0] for c in self.api.service_probe.call_args_list])
                self.assertEqual(review.recheck_failures(self.settings, self.data, group=group).status, 'protected')
        self.transport.assert_not_called()
        self.switch.assert_not_called()

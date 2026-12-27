"""Cross-check accepted events, dashboard projections and quality captions without a UI."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from main import App
from monitor import GroupCheckResult, ROUTE_ORDER, Settings, reconcile_group_measurements
from observations import RouteWatch, current_sample, full_series
from overview_state import Signals
from quality import (ProbeResult, QualityStore, STALE_AFTER, node_fingerprint,
                     quality_url_hash, subscription_signature)
from quality_feedback import Scan


NOW = 100000
URL = 'https://check.invalid/path?q=one'
A, B, C = '日本 A', '日本 B', '美国 C'


def selector(*names):
    return {'type': 'Selector', 'all': list(names), 'now': names[0]}


def reading(group, values, current=A, **fields):
    return GroupCheckResult(group, current, values, None, '')._replace(**fields)


def sample(delay=None, url=URL):
    return ProbeResult('success' if delay is not None else 'timeout', delay, 'node', url)


class HomeExit(unittest.TestCase):
    def setUp(self):
        self.wall = self.enterContext(patch('time.time', return_value=NOW))
        self.tick = self.enterContext(patch('time.monotonic', return_value=200))
        self.data = {n: {'type': 'Vless', 'id': n} for n in (A, B, C)}
        self.data.update(G=selector(A, B, C), D=selector(A, B, C), L=selector(A), M=selector(A))
        app = self.app = App.__new__(App)
        app.s = Settings(group='G', url=URL, threshold=500, quality_panel_expanded=True,
                         route_bindings=dict(google='G', codex='D', claude='L', muse='M',
                                             domestic='DIRECT', other='O'),
                         group_policies={'G': {'regions': ['日本']}, 'D': {'regions': ['日本']},
                                         'L': {'monitor_enabled': False}, 'M': {'monitor_enabled': False}})
        app.data = self.data
        app.watch = RouteWatch()
        app.quality_store = QualityStore('unused')
        app.quality_skip_count = 0
        app.quality_progress, app.quality_last_full_scan = {'total': 0}, None
        app._quality_options = app._quality_subject = None
        app.runtime, app.live_rules, app.live_other_target = {'mode': 'rule'}, [], ''
        app.route_results, app.route_next_due, app.group_retry_until = {}, {}, {}
        app.route_evidence = {k: SimpleNamespace(level='ok') for k in ROUTE_ORDER}
        app.route_conflicts, app.domestic_health, app.group, app.values = {}, {}, {}, {}
        app.busy = app.independent = app.connection_stale = False
        app.active_page, app.generation = 0, 1
        app.initial_pools = {(k, g): None for k, g in app.s.known_bindings.items()}
        app.route_cards = {k: Mock() for k in ROUTE_ORDER}
        # Keep the real event handlers and model. Replace only external effects and view sinks.
        for name in ('root', 'display', 'summary', '_set_rail_state', 'render', '_remember_node_choices',
                     'sync_focused_node', '_observe_evidence', '_health_event', 'schedule_quality_save',
                     '_refresh_observation', 'quality_card', 'quality_select', 'quality_detail_var'):
            setattr(app, name, Mock())
        app.earliest_due = lambda: 0
        self.observe()

    def observe(self):
        app = self.app
        app.quality_signature = subscription_signature(self.data, app.s.route_bindings)
        app.watch.observe(app.s, self.data, app.quality_signature)

    def snapshot(self, **changes):
        app = self.app
        model = Signals(app.s, self.data, app.watch, app.quality_signature, self.wall.return_value,
                        0, self.tick.return_value, mode='rule', findings=app.route_evidence)
        return replace(model, **changes).snapshot()

    def poll(self, *items, manual=False, focus=''):
        results = {item.group: item for item in items}
        self.app.accept(('multi_result', 1, self.data, results, '', not manual, 0, 0, focus))
        return self.app.display.call_args.args

    def assess(self, results, *, error='', resume=False):
        app = self.app
        plan = app._quality_plan(app._quality_groups())
        previous = app._quality_retry[2] if resume else ()
        if not resume:
            app._quality_scan = Scan()
        app._accept_quality_batch(app.quality_signature, results, 0 if error else 1,
                                  len(plan), quality_url_hash(URL), error, plan, previous=previous)
        return app.display.call_args.args

    def history(self, name=A):
        app = self.app
        return full_series(app.quality_store, app.s, self.data, app.quality_signature,
                           'google', name, self.wall.return_value)

    def high_history(self):
        app = self.app
        # The histories of newly added routes can be shorter. Return every
        # eligible row in the final shard, including its shared measurements.
        for i, value in enumerate([None] * 2 + [130] * 16 + [None]):
            self.wall.return_value = NOW - (19 - i) * 1800
            app.quality_store.record('google', '', A, URL, sample(value),
                                     app.quality_signature, node_fingerprint(self.data[A]))
        self.wall.return_value = NOW
        self.tick.return_value += 1
        self.assess({(slot, node): sample(None if node == A else 65)
                     for slot, _, names in app._quality_groups() for node in names})
        app.update_route_cards()
        return app.quality_for('G', A)

    def test_count_failed_current_once_and_ignore_failed_siblings_and_errors(self):
        message, color = self.poll(reading('G', {A: None, B: 20}), reading('D', {A: 50, C: None}))
        self.assertIn('1 个异常', self.app.summary.set.call_args.args[0])
        self.assertIn('Google 当前出口', message)
        self.assertNotIn('Codex', message)
        self.assertEqual(color, '#db4444')
        self.assertTrue(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.snapshot().line('codex').exit_failed)
        message, _ = self.poll(reading('G', {A: None}, error='limit', retry_after=60))
        self.assertIn('1 个异常', self.app.summary.set.call_args.args[0])
        self.assertNotIn('当前出口测速未通过', message)

    def test_nested_leaf_is_the_only_current_reading_for_poll_and_assessment(self):
        self.data.update(G=selector('child'), child=selector(A, B))
        self.observe()
        message, _ = self.poll(reading('G', {'child': 30, A: None, B: 20}, current='child'))
        self.assertIn('Google 当前出口', message)
        line = self.snapshot().line('google')
        self.assertEqual((line.node, line.exit_failed), (A, True))
        self.assertIn(B, line.alternate)
        message, _ = self.assess({('google', A): sample()})
        self.assertIn('Google 当前出口', message)
        self.assertIn('质量评估', self.snapshot().line('google').sample)
        self.data['child']['now'] = B
        self.observe()
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.app.watch.trails['google'].points)

    def test_shared_exit_warning_is_not_a_failure_for_manual_peers(self):
        self.poll(reading('G', {A: None}))
        view = self.snapshot()
        self.assertIn('Claude', view.line('google').shared)
        for slot in ('claude', 'muse'):
            line = view.line(slot)
            self.assertIn('Google', line.shared)
            self.assertEqual((line.exit_failed, line.status), (False, '仅手动测速'))
        message, _ = self.poll(reading('L', {A: 92}), manual=True, focus='claude')
        self.assertIn('92 ms', message)
        view = self.snapshot()
        self.assertTrue(view.line('claude').one_off)
        self.assertEqual(view.ready, 0)
        self.assertTrue(view.line('google').exit_failed)
        self.assertFalse(self.app.quality_store.data)

    def test_borrowed_values_cannot_confirm_current_or_supply_a_backup(self):
        app = self.app
        shared = reconcile_group_measurements(self.data, {}, {'D': reading('D', {A: 30, B: 40})},
                                              settings=app.s)
        self.assertEqual(shared['G'].values[A], 30)
        self.assertIsNone(current_sample(self.data, app.s, shared['G']))
        message, _ = self.poll(shared['G'], manual=True, focus='google')
        self.assertNotIn('30 ms', message)
        self.assertFalse(app.watch.trails['google'].points)
        shared = reconcile_group_measurements(self.data, shared, {'G': reading('G', {A: None})},
                                              settings=app.s)
        self.poll(shared['G'])
        self.assertNotIn('40 ms', self.snapshot().line('google').alternate)

    def test_pending_wrong_path_and_unmeasured_current_are_unknown(self):
        for item in (reading('G', {A: None}, pending=object()), reading('G', {A: None}, current=B),
                     reading('G', {B: None}), reading('G', {A: False})):
            with self.subTest(item=item):
                self.assertIsNone(current_sample(self.data, self.app.s, item))
        message, _ = self.poll(reading('G', {B: None}))
        self.assertIn('待确认', message)
        self.assertFalse(self.snapshot().line('google').exit_failed)

    def test_assessment_uses_only_matching_route_target_region_and_freshness(self):
        self.poll(reading('G', {A: 100}))
        message, _ = self.assess({('google', A): sample(), ('google', B): sample(84),
                                  ('google', C): sample(5), ('codex', B): sample(10)})
        self.assertIn('Google 当前出口', message)
        line = self.snapshot().line('google')
        self.assertTrue(line.exit_failed)
        self.assertIn('84 ms', line.alternate)
        self.assertIn(B, line.alternate)
        self.assertEqual([p.value for p in self.app.watch.trails['google'].points], [100])
        self.tick.return_value += 121
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.snapshot().line('google').alternate)
        self.assertEqual(self.history().values, (None,))
        self.poll(reading('G', {A: 88}))
        self.assertEqual(self.snapshot().line('google').metric, '88 ms')
        self.assertEqual(self.history().values, (None,))

    def test_wrong_target_and_subscription_do_not_reuse_alerts(self):
        self.assess({('google', A): sample(url=URL + '2')})
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.history().points)
        self.assess({('google', A): sample()})
        self.assertTrue(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.snapshot(signature='another').line('google').exit_failed)
        self.data[A]['server'] = 'new.invalid'
        self.observe()
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.history().points)

    def test_86_points_never_endorse_recent_timeouts_on_node_card_table_or_detail(self):
        rating = self.high_history()
        self.assertEqual((rating['score'], rating['assessment']['reachability']), (86, .8))
        self.assertFalse(rating['recommend'])
        card, table = self.app._node_quality_labels(rating)
        detail = self.app.quality_detail_var.set.call_args.args[0]
        for text in (card, table, detail):
            self.assertIn('连续 2 轮超时', text)
            self.assertNotIn('优秀', text)
        self.assertIn('历史 86 分', table)
        self.assertIn('可达 16/20', detail)
        self.assertTrue(self.snapshot().line('google').exit_failed)
        self.wall.return_value += STALE_AFTER + 1
        self.assertEqual(self.app._node_quality_labels(self.app.quality_for('G', A)), ('', '评分待更新'))
        self.assertTrue(self.history().stale)

    def test_86_points_collapsed_summary_does_not_show_unqualified_excellent(self):
        self.app.s = replace(self.app.s, quality_panel_expanded=False)
        self.high_history()
        state = self.app.quality_card.set_state.call_args.kwargs
        caption = ' '.join((state['status'], state['node'], state['delay'], *state['badges']))
        self.assertIn('历史', caption)
        if '优秀' in caption:
            self.assertRegex(caption, '超时|未连通|未通过|复测|异常')

    def test_86_points_route_card_does_not_reassure_with_an_older_live_success(self):
        self.wall.return_value = NOW - 1
        self.poll(reading('G', {A: 55}))
        self.high_history()
        self.assertTrue(self.snapshot().line('google').exit_failed)
        state = self.app.route_cards['google'].set_state.call_args.kwargs
        self.assertRegex(str(state), '超时|未连通|未通过|复测')

    def test_86_points_full_trend_explains_withheld_grade(self):
        self.high_history()
        history = self.history()
        self.assertEqual((history.score, history.summary()[1][1]), (86, '16/20'))
        self.assertNotEqual(history.grade, 'A')
        self.assertRegex(history.reason, '超时|未连通|未通过|复测')

    def test_full_trend_explains_first_recovery(self):
        self.high_history()
        self.wall.return_value += 30
        self.tick.return_value += 30
        self.assess({('google', A): sample(81)})
        self.assertEqual(self.history().values[-2:], (None, 81))
        self.assertIn('恢复', self.history().reason)

    def test_86_points_nested_trend_reads_only_the_active_leaf(self):
        self.data.update(G=selector('child'), child=selector(A, B))
        self.observe()
        self.assertEqual(self.high_history()['score'], 86)
        self.assertFalse(self.history(B).points)
        history = self.history()
        self.assertEqual((len(history.points), history.score), (20, 86), history.reason)
        self.data['child']['now'] = B
        self.observe()
        self.assertFalse(self.history(B).points)
        self.assertFalse(self.history(A).points)

    def test_first_success_acknowledges_recovery_then_second_restores_grade(self):
        self.high_history()
        self.assess({('google', A): sample(81)})
        self.assertFalse(self.snapshot().line('google').exit_failed)
        rating = self.app.quality_for('G', A)
        self.assertFalse(rating['recommend'])
        for label in self.app._node_quality_labels(rating):
            self.assertIn('刚恢复', label)
        self.assess({('google', A): sample(85)})
        self.assertTrue(self.app.quality_for('G', A)['recommend'])
        self.assertFalse(self.app.watch.trails['google'].points)

    def test_successful_assessment_cannot_resurrect_an_earlier_poll_failure(self):
        self.poll(reading('G', {A: None, B: 120}))
        self.tick.return_value += 1
        self.wall.return_value += 1
        self.assess({('google', A): sample()})
        self.assertTrue(self.snapshot().line('google').exit_failed)
        self.tick.return_value += 1
        self.wall.return_value += 1
        self.assess({('google', A): sample(81)})
        self.assertEqual([p.value for p in self.app.watch.trails['google'].points], [None])
        self.assertEqual(self.history().values, (None, 81))
        line = self.snapshot().line('google')
        self.assertFalse(line.exit_failed, line)
        self.assertFalse(line.alternate)

    def test_manual_current_only_retest_does_not_recycle_old_backup_as_fresh(self):
        self.poll(reading('G', {A: None, B: 44}))
        self.assertIn('44 ms', self.snapshot().line('google').alternate)
        message, _ = self.poll(reading('G', {A: None}), manual=True, focus='google')
        self.assertIn('未切换', message)
        line = self.snapshot().line('google')
        self.assertIn('手动测速', line.sample)
        self.assertTrue(line.exit_failed)
        self.assertNotIn('44 ms', line.alternate)
        self.assertEqual(self.app.route_results['G'].values[B], 44)
        self.assertFalse(self.history().points)

    def test_explicit_empty_regions_and_cross_target_never_offer_a_tested_backup(self):
        app = self.app
        app.watch.assess(app.s, self.data, app.quality_signature, {
            ('google', A): sample(), ('google', B): sample(23, URL + '2'),
            ('google', C): sample(10), ('codex', B): sample(5)})
        self.assertIn('待测', self.snapshot().line('google').alternate)
        app.s = replace(app.s, group_policies={**app.s.group_policies, 'G': {'regions': []}})
        self.assess({('google', A): sample(), ('google', B): sample(88)})
        self.assertIn('尚未选择', self.snapshot().line('google').alternate)

    def test_resumed_batch_keeps_current_failure_and_later_alternative_together(self):
        self.assess({('google', A): sample(), ('codex', A): sample()}, error='限流')
        self.assertEqual(self.app._quality_retry[2], (A,))
        self.wall.return_value += 120
        self.tick.return_value += 120
        message, _ = self.assess({(slot, n): sample(77) for slot in ('google', 'codex')
                                  for n in (B, C)}, resume=True)
        self.assertIn('当前出口未连通', message)
        self.assertEqual(self.history().values, (None,))
        line = self.snapshot().line('google')
        self.assertTrue(line.exit_failed, line)
        self.assertIn(B, line.alternate)
        self.assertIn('2 分钟前', line.sample)
        self.assertEqual(self.history().points[-1].at, NOW)
        self.tick.return_value += 1
        self.assertFalse(self.snapshot().line('google').exit_failed)

    def test_resumed_old_failure_stays_in_totals_but_does_not_override_manual_recovery(self):
        self.assess({('google', A): sample()}, error='暂停')
        self.tick.return_value += 90
        self.wall.return_value += 90
        self.poll(reading('G', {A: 64}), manual=True, focus='google')
        self.tick.return_value += 30
        self.wall.return_value += 30
        message, _ = self.assess({('google', B): sample(55)}, resume=True)
        self.assertNotIn('当前出口未连通', message)
        self.assertIn('1/2', message)
        self.assertEqual(self.history().values, (None,))
        line = self.snapshot().line('google')
        self.assertEqual(line.metric, '64 ms')
        self.assertFalse(line.exit_failed or line.alternate)

    def test_resume_expires_each_backup_from_the_time_it_was_measured(self):
        self.assess({('google', B): sample(35)}, error='暂停')
        self.tick.return_value += 120
        self.wall.return_value += 120
        self.assess({('google', A): sample()}, resume=True)
        self.assertIn('35 ms', self.snapshot().line('google').alternate)
        self.tick.return_value += 1
        line = self.snapshot().line('google')
        self.assertTrue(line.exit_failed)
        self.assertIn('待测', line.alternate)
        self.assertEqual(self.history(B).points[-1].at, NOW)

    def test_sparse_review_uses_fresh_failure_only_without_changing_counts(self):
        app = self.app
        app.independent, app.rescue = True, Mock()
        others = [f'日本 {i}' for i in range(7)]
        self.data.update({n: {'type': 'Vless', 'id': n} for n in others})
        self.data['G']['all'].extend(others)
        self.observe()
        rest = {('google', n): sample(65 if n == B else None) for n in (B, C, *others)}
        self.assess({('google', A): sample()}, error='暂停')
        self.tick.return_value += 90
        self.poll(reading('G', {A: 70}), manual=True, focus='google')
        self.tick.return_value += 30
        message, _ = self.assess(rest, resume=True)
        self.assertIn('1/10', message)
        app.rescue.request.assert_not_called()
        message, _ = self.assess({('google', A): sample(), **rest})
        self.assertIn('1/10', message)
        app.rescue.request.assert_called_once_with('google', automatic=True)

    def test_new_batch_never_reuses_alternatives_from_a_cancelled_batch(self):
        self.assess({('google', B): sample(35)}, error='暂停')
        self.assess({('google', A): sample()})
        self.assertIn('待测', self.snapshot().line('google').alternate)

    def test_expired_assessment_does_not_reveal_old_live_success_or_claim_current_failure(self):
        self.poll(reading('G', {A: 55}))
        self.tick.return_value += 1
        self.assess({('google', A): sample()}, error='暂停')
        self.tick.return_value += 121
        message, _ = self.assess({('google', B): sample(88)}, resume=True)
        self.assertNotIn('当前出口未连通', message)
        self.assertIn('1/2', message)
        self.app.update_route_cards()
        state = self.app.route_cards['google'].set_state.call_args.kwargs
        self.assertNotEqual(state['status_color'], '#219b67')
        self.assertNotIn('55 ms', state['delay'])
        line = self.snapshot().line('google')
        self.assertFalse(line.exit_failed or line.metric or line.alternate)

    def test_assessment_recovery_cannot_repaint_old_live_success_green(self):
        self.poll(reading('G', {A: 55}))
        self.tick.return_value += 1
        self.assess({('google', A): sample()})
        self.tick.return_value += 1
        self.assess({('google', A): sample(88)})
        self.app.update_route_cards()
        line = self.snapshot().line('google')
        self.assertEqual((line.tone, line.metric), ('muted', '88 ms'))
        self.assertIn('质量评估', line.sample)
        state = self.app.route_cards['google'].set_state.call_args.kwargs
        self.assertNotEqual(state['status_color'], '#219b67')
        self.assertIn('88 ms', state['delay'])
        self.assertEqual([p.value for p in self.app.watch.trails['google'].points], [55])
        self.tick.return_value += 121
        self.assertFalse(self.snapshot().line('google').metric)
        self.poll(reading('G', {A: 90}))
        self.assertEqual(self.snapshot().line('google').tone, 'success')

    def test_out_of_order_and_malformed_results_cannot_replace_the_latest_failure(self):
        app = self.app
        app.watch.assess(app.s, self.data, app.quality_signature, {('google', A): sample()}, now=NOW)
        app.watch.assess(app.s, self.data, app.quality_signature, {('google', A): sample(80)}, now=NOW-1)
        app.watch.observe(app.s, self.data, app.quality_signature, {'G': reading('G', {A: 20})}, now=NOW-1)
        self.assertTrue(self.snapshot().line('google').exit_failed)
        self.assess({('google', A): sample(0)})
        self.assertTrue(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.history().points)
        self.assertEqual(app.quality_skip_count, 1)

    def test_idle_card_expires_once_with_no_probe_or_new_history(self):
        app = self.app
        app.launch_multi = Mock()
        self.assess({('google', A): sample()})
        app.update_route_cards()
        app.update_route_cards()
        app.quality_card.after.assert_called_once()
        delay, expire = app.quality_card.after.call_args.args
        self.assertGreater(delay, 120000)
        self.tick.return_value += delay / 1000
        expire()
        app.quality_card.after.assert_called_once()
        self.assertEqual(app.route_cards['google'].set_state.call_args.kwargs['delay'], '待复测')
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertEqual(self.history().values, (None,))
        app.launch_multi.assert_not_called()
        self.poll(reading('G', {A: 60}))
        app.update_route_cards()
        app.quality_card.bind.assert_called_once()
        app.quality_card.bind.call_args.args[1](None)
        app.quality_card.after_cancel.assert_called_once()

    def test_runtime_id_change_retires_both_live_and_quality_evidence(self):
        self.poll(reading('G', {A: None, B: 90}))
        self.high_history()
        app = self.app
        changed = {**self.data, A: {**self.data[A], 'id': 'another'}}
        app.apply_node_snapshot(changed, quiet=True)
        self.data = changed
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertFalse(app.watch.trails['google'].points)
        self.assertFalse(self.history().points)
        self.assertIsNone(app.quality_for('G', A)['score'])

    def test_stale_target_settings_change_does_not_lend_scores_or_suggestions(self):
        self.high_history()
        app = self.app
        old = app.s
        app.s = replace(old, url=URL + '2')
        app.watch.settings_changed(old, app.s)
        self.observe()
        self.assertFalse(self.snapshot().line('google').exit_failed)
        self.assertFalse(self.history().points)
        self.assertIsNone(app.quality_for('G', A)['score'])

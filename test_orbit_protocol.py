"""Dashboard contract tests. No WebView2, network or live configuration needed."""
from dataclasses import replace
from contextlib import ExitStack
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from landing import Launch

from monitor import ROUTE_ORDER
from orbit_picker import Choices, Option, favorite_ids
from orbit_protocol import DashboardSession
from orbit_series import TrafficSeries
from orbit_view import EmbeddedHome, _encode, _return_keyboard
from overview_state import Controls, Line, Overview, controller_failure_caption
from traffic_panel import Reading


class HomeHandoffTest(unittest.TestCase):
    def test_focus_leaves_the_live_browser_and_returns_to_the_native_page(self):
        for focus in (20, 21):
            api, target = Mock(), Mock()
            api.GetFocus.return_value = focus
            api.IsChild.return_value = True
            api.GetAncestor.return_value = api.GetForegroundWindow.return_value = 10
            self.assertTrue(_return_keyboard(api, 11, 20, target))
            target.focus_set.assert_called_once_with()
            api.SetFocus.assert_called_once_with(11)

    def test_focus_is_never_taken_from_another_program_or_native_input(self):
        for owner, foreground in ((0, 10), (30, 10), (20, 40)):
            api, target = Mock(), Mock()
            api.GetFocus.return_value = owner
            api.IsChild.return_value = False
            api.GetAncestor.return_value = 10
            api.GetForegroundWindow.return_value = foreground
            self.assertFalse(_return_keyboard(api, 11, 20, target))
            target.focus_set.assert_not_called()
            api.SetFocus.assert_not_called()

    def test_focus_changed_mid_transfer_is_not_overwritten(self):
        api = Mock()
        api.GetFocus.side_effect = [20, 42]
        api.GetAncestor.return_value = api.GetForegroundWindow.return_value = 10
        self.assertTrue(_return_keyboard(api, 11, 20, Mock()))
        api.SetFocus.assert_not_called()

    def test_recovery_caption_names_the_mode_and_never_echoes_technical_details(self):
        pool = "HTTPConnectionPool(host='127.0.0.1', port=401): Max retries exceeded (WinError 10061)"
        for message, expected in ((pool, "连不上 FlClash"), ("HTTP 401", "未授权"),
                                  ("403 Client Error", "未授权"), ("429 Too Many Requests", "请求过多"),
                                  ("read timeout", "响应超时"), ("Traceback", "运行日志")):
            caption = controller_failure_caption(message, independent=False)
            self.assertIn(expected, caption)
            self.assertNotIn(message, caption)
        local = controller_failure_caption(pool, independent=True, service="Muse")
        self.assertIn("Muse 复测失败", local)
        self.assertIn("独立代理", local)
        self.assertNotIn("FlClash", local)


def fixture():
    lines = tuple(Line(k, "success", "有响应", "测试", group="group " + k,
                       node="直连" if k == "domestic" else "node 1", checkable=True,
                       controls=Controls("monitor", True, False, True) if k != "domestic" else None,
                       area="日本") for k in ROUTE_ORDER)
    model = Overview(lines, True, False, '12 分钟', 1, '已连接', 'TUN 开',
                     ('3 天', '明日', 'muted'), ('10 GiB', '共 30 GiB', 'muted'), 1/3, '自查')
    s = NS(slot="codex", model=model, _animate=True, orbit=True, _session_revision=41,
           _effective_launch=lambda: None, _feedback_layer=None, _palette={'name':'dark'},
           service_checks={}, route_first=False, traffic=Reading(), traffic_mode='graph',
           _graph_seconds=60)
    def activate(key):
        if key.startswith('pick/'):
            s.slot = key.split('/')[1]
    s.activate = Mock(side_effect=activate)
    return NS(closing=False, active_page=5, _refresh_home=Mock(), _home_action=Mock(),
              _session_revision=lambda:41, independent=False, home=NS(surface=s, bind=Mock()),
              views=NS(values={'dashboard':'orbit'}, stars=frozenset()), data={},
              s=NS(secret="DO_NOT_EXPORT",api="DO_NOT_EXPORT"))


class RateHistoryTests(unittest.TestCase):
    def test_hour_is_bounded_monotonic_and_does_not_duplicate_sliding_windows(self):
        history = TrafficSeries()
        for t in range(0, 5100, 60):
            trail = tuple((n, n*2, n*.25) for n in range(t, t+64, 2))
            history.window(42, Reading(trail=trail), 60)
        rows, gaps = history.window(42, Reading(trail=trail), 3600)
        self.assertFalse(gaps)
        self.assertEqual(len(history.rows), 1801)
        self.assertLessEqual(len(rows), 181)
        self.assertEqual(rows[-1][0], trail[-1][0])
        self.assertTrue(all(a[0] < b[0] for a, b in zip(rows, rows[1:])))
        small, _ = history.window(42, Reading(trail=trail), 300)
        self.assertLessEqual(small[-1][0]-small[0][0], 300)
        self.assertGreaterEqual(small[-1][0]-small[0][0], 298)

    def test_blanks_and_hidden_intervals_do_not_connect_old_samples_to_new(self):
        history = TrafficSeries()
        history.window(9, Reading(trail=((1, 1, 2), (3, 2, 3))), 60)
        self.assertEqual(history.window(9, Reading(), 300), ((), ()))
        resume = Reading(trail=((42, 3, 4), (44, 4, 5)))
        rows, gaps = history.window(9, resume, 300)
        self.assertEqual([r[0] for r in rows], [1, 3, 42, 44])
        self.assertEqual(gaps, (2,))
        self.assertEqual(history.window(10, resume, 300), (resume.trail, ()))
        history.pause()
        _, gaps = history.window(10, Reading(trail=((47, 2, 4),)), 300)
        self.assertEqual(gaps, (2,))

    def test_counter_reset_and_invalid_samples_never_create_a_bridge(self):
        series = TrafficSeries()
        series.window(2, Reading(totals=(100, 200, 2), trail=((110, 4, 5),)), 60)
        series.window(2, Reading(totals=(0, 0, 0)), 60)
        current = Reading(totals=(20, 30, 4),
                          trail=((111, float('nan'), 1), (112, -1, 5), (113, 0, 20)))
        self.assertEqual(series.window(2, current, 3600), (((113, 0, 20),), ()))


class DashboardContract(unittest.TestCase):
    def setUp(self):
        self.app = fixture()
        self.view = DashboardSession(self.app)
        self.s = self.view.surface
        self.view.state()

    def send(self, kind='action', **kw):
        event = dict(type=kind, seq=self.view.seq+1, revision=self.view.revision, slot=self.s.slot)
        self.view.handle({**event, **kw})

    def test_escape_at_home_dismisses_native_feedback(self):
        self.app.toasts = Mock()
        self.send("shortcut", key="dismiss-toast")
        self.app.toasts.dismiss_if_unconsumed.assert_called_once_with()

    def test_serializable_display_values_only(self):
        self.s.traffic = Reading(rates=(float("inf"), 18.2), trail=((1,float("nan"),-1),))
        data = json.loads(_encode(self.view.state()))
        self.assertEqual(data['traffic']['rates'], [None,18.2])
        self.assertEqual(data['traffic']['trail'], [[1,None,None]])
        self.assertEqual(data['lines'][1]['area'], '日本 · 推断')
        self.assertEqual(data['quota']['fraction'], 1/3)
        self.assertNotIn("DO_NOT_EXPORT", repr(data))
        self.assertNotIn('_session_revision', repr(data))
        self.assertNotIn('secret', repr(data))

    def test_long_windows_never_change_sampling_or_preserve_data_after_opt_out(self):
        self.s.traffic = Reading(trail=((90, 33, 12), (92, 44, 13)))
        self.view.state()
        self.s.traffic = Reading(trail=((257, 28, 8), (259, 26, 7)))
        self.send(key="period/300")
        data = self.view.state()["traffic"]
        self.assertEqual(data["period"], 300)
        self.assertEqual(len(data["trail"]), 4)
        self.assertEqual(data["breaks"], (2,))
        self.send(key="period/3600")
        self.send(key="period/86400")
        self.assertEqual(self.view.state()["traffic"]["period"], 3600)
        self.s.activate.assert_not_called()
        self.app._home_action.assert_not_called()
        self.s.traffic_mode = "rates"
        self.assertFalse(self.view.state()["traffic"]["trail"])
        self.assertFalse(self.view.series.rows)
        self.s.traffic_mode = "graph"
        self.assertEqual(len(self.view.state()["traffic"]["trail"]), 2)
        self.send(key="period/60")
        self.assertEqual(self.view.state()["traffic"]["period"], 60)
        self.s.activate.assert_called_once_with("period/60")

    def test_disconnected_and_off_hide_old_samples(self):
        self.s.traffic = Reading((4,3,2),(8,7),((11,8,7),))
        self.s.model = replace(self.s.model, connected=False)
        data = self.view.state()
        self.assertFalse(any(r['route'] or r['node'] or r['paths'] for r in data['lines']))
        self.assertIsNone(data['quota']['fraction'])
        self.assertEqual(data['traffic']['totals'], [])
        self.s.model = replace(self.s.model, connected=True)
        self.s.traffic_mode = 'off'
        self.assertEqual(self.view.state()['traffic']['rates'], [])

    def test_live_counters_do_not_close_a_picker_or_reject_a_preview(self):
        self.view.scope = object()
        self.s.model = replace(self.s.model, uptime="13 分钟")
        self.assertEqual(self.view.state()['revision'],1)
        self.assertIsNotNone(self.view.scope)
        self.send('preview', slot='google')
        self.assertEqual(self.s.slot,'google')
        self.assertIsNone(self.view.scope)
        self.app._home_action.assert_not_called()

    def test_restart_or_switch_requires_current_revision(self):
        self.s.model = replace(self.s.model, mode='direct')
        self.send(key='pause')
        self.app._home_action.assert_not_called()
        self.assertEqual(self.view.responses[-1]['type'], 'notice')
        self.assertEqual(self.view.state()['revision'], 2)
        self.send(key='pause', revision=1)
        self.app._home_action.assert_not_called()
        self.send(key='pause')
        self.app._home_action.assert_called_once_with('pause','codex')
        self.view.invalidate()
        self.send(key='pause')
        self.assertEqual(self.app._home_action.call_count, 1)

    def test_side_effects_not_replayed_or_redirected(self):
        for bad in (False,True,1.0,None,-1,2**53):
            self.send(key='measure', seq=bad)
        self.send(key=['lock'])
        self.send(key='mode/unknown')
        self.send(key='javascript:open()')
        self.send(key='measure', slot='muse')
        self.send(key='desk-stop')
        self.send(key='measure', revision=True)
        self.send(key='measure', seq=self.view.seq)
        self.app._home_action.assert_not_called()
        self.send(key='measure')
        self.send(key='measure', seq=self.view.seq)
        self.app._home_action.assert_called_once_with('measure','codex')
        self.app.active_page = 0
        self.send(key='lock')
        self.assertEqual(self.app._home_action.call_count,1)

    def test_picker_requires_exact_current_list_and_never_accepts_arbitrary_name(self):
        scope = NS(group='g', current='A', slot='codex')
        rows = (Option('A','source','18 ms','success'),Option('B','source','未测速','muted'))
        with patch('orbit_protocol.choices',return_value=scope), patch('orbit_protocol.options',return_value=rows), \
                patch('orbit_protocol.commit_selection',return_value='submitted') as change:
            for invalid in (True, -1, '1', 1.0, 2, None):
                self.send(key='pick-node')
                self.send('commit', picker=self.view.picker_id, index=invalid, name='not in list')
                self.assertIsNone(self.view.scope)
            self.send(key='pick-node')
            old = self.view.picker_id
            self.send(key='pick-node')
            self.send('commit',picker=old,index=1)
            change.assert_not_called()
            self.send(key='pick-node')
            self.send('commit',picker=self.view.picker_id,index=1,name='forged')
            self.assertEqual(change.call_args.args, (self.app,scope,'B'))

    def make_return(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        scope = Choices(41, "codex", "group codex", "node 1", ("node 1", "node 2"),
                        (), ("source1", "source2"), ("日本",), False, "")
        self.source = stack.enter_context(patch("orbit_protocol.choices", return_value=scope))
        rows = tuple(Option(name, "日本", "未测速", "muted") for name in scope.names)
        stack.enter_context(patch("orbit_protocol.options", return_value=rows))
        stack.enter_context(patch("orbit_protocol.favorite_ids", return_value={}))
        def submit(app, scope, name, **options):
            options["dismiss"]()
            app._probe_action = NS(operation_id=9, revision=41, launch_kind="manual")
            return "submitted"
        self.writes = stack.enter_context(patch("orbit_protocol.commit_selection", side_effect=submit))
        self.send(key="pick-node")
        self.send("commit", picker=self.view.picker_id, index=1)
        self.s._matches_switch = lambda: True
        self.s._feedback_layer = NS(view=NS(phase="switching", operation_id=9))
        self.assertFalse(self.view.state()["canReturn"])
        self.source.return_value = replace(scope, current="node 2")
        self.s.model = replace(self.s.model, lines=tuple(
            replace(row, node="node 2") if row.slot == "codex" else row for row in self.s.model.lines))
        self.s._feedback_layer.view.phase = "confirmed"
        self.assertTrue(self.view.state()["canReturn"])

    def test_previous_is_only_a_preselection_for_the_confirmed_operation(self):
        self.make_return()
        self.s._feedback_layer.view.operation_id = 10
        self.assertFalse(self.view.state()["canReturn"])
        self.s._feedback_layer.view.operation_id = 9
        self.send(key="pick-previous")
        reply = self.view.responses.pop()
        self.assertEqual(reply["type"], "options")
        self.assertEqual(reply["preset"], 0)
        self.assertEqual(reply["items"][0]["name"], "node 1")
        self.send("close")
        self.assertIsNone(self.view.scope)
        self.writes.assert_called_once()

    def test_previous_rejects_source_replacement_even_with_identical_names(self):
        self.make_return()
        self.source.return_value = replace(self.source.return_value, stamps=("new", "source2"))
        self.send(key="pick-previous")
        self.assertEqual(self.view.responses.pop()["type"], "notice")
        self.assertFalse(self.view.state()["canReturn"])
        self.writes.assert_called_once()

    def test_previous_expires_without_another_write(self):
        self.make_return()
        with patch("orbit_protocol.monotonic", return_value=self.view.previous.expires):
            self.assertFalse(self.view.state()["canReturn"])
            self.send(key="pick-previous")
        self.assertIsNone(self.view.previous)
        self.writes.assert_called_once()

    def test_stars_roundtrip_without_exporting_storage_keys_or_changing_nodes(self):
        scope = NS(group='g', current='a', slot='codex')
        options = (Option('a', 'old', '20 ms', 'success', 20),
                   Option('b', 'new', '参考 12 ms', 'muted', 12))
        prefs = self.app.views
        prefs.toggle_star = Mock(side_effect=lambda k: setattr(prefs, 'stars', prefs.stars ^ {k}))
        self.app._home_subscription = NS(current=NS(identity=('private-id', 111)))
        with patch('orbit_protocol.choices',return_value=scope), \
                patch('orbit_protocol.options',return_value=options), patch('orbit_protocol.commit_selection') as apply:
            self.send(key='pick-node')
            result = self.view.responses.popleft()
            self.assertEqual([row['ms'] for row in result['items']], [20, 12])
            self.assertNotIn('private-id', _encode(result))
            for _ in range(2):
                self.send('favorite',picker=result['picker'],index=1,enabled=True)
                self.assertTrue(self.view.responses.popleft()['enabled'])
            prefs.toggle_star.assert_called_once()
            self.send(key='pick-node')
            current = self.view.responses.popleft()
            self.assertEqual([row['star'] for row in current['items']], [False, True])
            self.assertNotIn(next(iter(prefs.stars)), _encode(current))
            self.app._home_subscription.current.identity = ('different', 112)
            self.send('favorite',picker=current['picker'],index=1,enabled=False)
            self.assertEqual(self.view.responses.popleft()['type'], 'notice')
            self.assertIsNone(self.view.scope)
            prefs.toggle_star.assert_called_once()
            apply.assert_not_called()

    def test_independent_star_uses_the_matching_subscription_not_caption_or_live_alias(self):
        from desk_preferences import star_key
        from standalone.source_groups import SourceGroups
        self.app.independent = True
        items = [dict(name="订阅",number=1,id=11,names=['节点']),
                 dict(name="订阅",number=2,id=12,names=['节点'])]
        self.app.backend = NS(sources=NS(active=None,items=items))
        self.app.data = {n: {'rw-source':'订阅 · '+str(i+1),'rw-original':'节点'}
                         for i,n in enumerate(['one','two','gone'])}
        with patch('all_nodes.display_sources',return_value=SourceGroups()) as display:
            self.assertEqual(favorite_ids(self.app,self.app.data),
                             {'one':star_key(11,'节点'),'two':star_key(12,'节点')})
            display.return_value = SourceGroups(aliases={(12,'节点'):(11,'节点')},
                hosted={(11,'节点')}, copies={(11,'节点'):[(11,'节点'),(12,'节点')]})
            self.app.views.stars = {star_key(12,'节点')}
            self.assertEqual(favorite_ids(self.app,['one','two']),dict.fromkeys(('one','two'),star_key(12,'节点')))

    def show_catalog(self, **changes):
        base = Launch(identity=("internal-catalog-revision",), sources=1, total=12, selected=10,
                      regions=(("日本", 9), ("美国", 1)), name="轻舟", usage="已用 20 GB",
                      fraction=.2, expires="明年到期", task="", live=False, port=17899,
                      owned=False, interrupted=False, draft=False)
        self.s.model = replace(self.s.model, independent=True, connected=False)
        self.app.independent = True
        self.launch = replace(base, **changes)
        self.s._effective_launch = lambda: self.launch
        return self.view.state()["runtime"]

    def test_preflight_only_offers_available_imports(self):
        rt = self.show_catalog(sources=0, total=0, selected=0, regions=())
        self.assertEqual(rt["title"], "导入第一份订阅")
        self.assertFalse(rt["intro"]["ready"])
        for key in ("desk-connect", "desk-port", "desk-nodes", "desk-groups", "desk-stop"):
            self.send(key=key)
        self.app._home_action.assert_not_called()
        for kind in ("link", "cache", "file"):
            key = "desk-import/" + kind
            self.send(key=key)
            self.app._home_action.assert_called_once_with(key, "codex")
            self.app._home_action.reset_mock()

    def test_source_fraction_updates_even_when_the_selected_node_count_is_unchanged(self):
        rt = self.show_catalog(sources=3, selected_sources=1, selected=40, total=85)
        self.assertEqual(rt['intro']['note'], '已选 1/3 个来源 · 40/85 个节点')
        self.launch = replace(self.launch, live=True)
        self.assertEqual(self.view.state()['runtime']['selectionLabel'], rt['intro']['note'])
        self.launch = replace(self.launch, selected_sources=2)
        self.assertEqual(self.view.state()['runtime']['selectionLabel'], '已选 2/3 个来源 · 40/85 个节点')

    def test_offline_launch_distinguishes_system_proxy_and_local_port(self):
        rt = self.show_catalog(draft=True)
        self.assertTrue(rt["intro"]["ready"])
        self.assertEqual(rt["regions"], [["日本", 9], ["美国", 1]])
        self.assertEqual(rt["intro"]["fraction"], .2)
        self.assertTrue(rt["draft"])
        self.assertNotIn("internal-catalog-revision", _encode(self.view.state()))
        self.send(key="desk-import/file")
        self.app._home_action.assert_not_called()
        for key in ("desk-port", "desk-connect", "desk-groups", "desk-nodes", "desk-sources"):
            self.send(key=key)
            self.app._home_action.assert_called_once_with(key, "codex")
            self.app._home_action.reset_mock()

    def test_launch_actions_recheck_catalog_even_when_names_and_counts_match(self):
        self.show_catalog()
        self.app._refresh_home.side_effect = lambda: setattr(
            self, "launch", replace(self.launch, identity=("different",)))
        self.send(key="desk-connect")
        self.app._home_action.assert_not_called()
        self.assertEqual(self.view.responses.pop()["type"], "notice")

    def test_offline_recovery_and_busy_states_cannot_initiate_a_connection(self):
        for params in (dict(recovery=True), dict(selected=0), dict(task="处理中"), dict(live=True)):
            with self.subTest(params=params):
                self.app._home_action.reset_mock()
                rt = self.show_catalog(**params)
                if params.get("recovery"):
                    self.assertEqual(rt["regions"], [])
                    self.assertEqual(rt["title"], "订阅目录需要恢复")
                    self.send(key="desk-nodes")
                for key in ("desk-port", "desk-connect", "desk-groups", "desk-import/link"):
                    self.send(key=key)
                self.app._home_action.assert_not_called()
                self.send(key="desk-sources")
                if params.get("task") or params.get("live"):
                    self.app._home_action.assert_not_called()
                else:
                    self.app._home_action.assert_called_once_with("desk-sources", "codex")

    def test_region_link_refreshes_then_rejects_source_change(self):
        launch = NS(live=True,task='',sources=1,total=8,selected=8,owned=False,interrupted=False,
                    has_local_sources=False,regions=tuple(('地区'+str(i),1) for i in range(8)),
                    draft=True,port=1234,usage='',expires='',name='source')
        self.app.independent = True
        self.app.inventory = Mock()
        self.s.model = replace(self.s.model,independent=True)
        self.s._effective_launch = lambda:launch
        data = self.view.state()
        self.assertEqual(data['runtime']['regions'][-1],['其余',3])
        self.send(key='region/5')
        self.app.inventory.show_regions.assert_called_once_with(('地区5','地区6','地区7'))
        self.app._refresh_home.side_effect = lambda:setattr(launch, 'regions', ())
        self.send(key='region/5')
        self.assertEqual(self.app.inventory.show_regions.call_count,1)

    def warm_home(self):
        self.app._visual_hidden = False
        self.app.home.picker = None
        self.app.home.after = Mock(return_value='park')
        self.app.home.after_cancel = Mock()
        self.app.home.after_idle = Mock(return_value='idle')
        host = EmbeddedHome(self.app, None)
        host.host, host.channel = Mock(), Mock()
        host.channel.failed.is_set.return_value = False
        host.active = host.ready = host.shown = True
        host.last = host.session.state()
        host._accept({'type': 'painted', 'revision': host.session.revision}, 0.)
        host._native = Mock(side_effect=lambda: setattr(host, "shown", False))
        host._reveal = Mock(side_effect=lambda: setattr(host, "shown", True))
        return host

    def test_native_preview_stops_input_immediately_then_releases_the_process(self):
        host = self.warm_home()
        pipe = host.channel
        self.app.active_page = 2
        host.leave()
        self.app.views.values['dashboard'] = 'native'
        host.preference_changed()
        self.assertFalse(host.active or host.shown or host.job or host.last or host.cached)
        self.assertIsNone(host.session.signature)
        pipe.send.assert_called_with('@hide')
        host.home.after.assert_called_with(host.RETURN_GRACE_MS, host._release)
        count = host.home.after.call_count
        host.preference_changed()
        self.app.active_page = 5
        host.enter()
        host._tick()
        self.assertEqual(host.home.after.call_count, count)
        self.assertIsNone(host.job)
        pipe.close.assert_not_called()
        host._release()
        pipe.close.assert_called_once()
        self.assertIsNone(host.channel)
        self.assertIsNone(host.host)

    def test_fast_style_reversal_reuses_only_a_healthy_inactive_renderer(self):
        host = self.warm_home()
        previous = host.channel
        revision = host.session.revision
        self.app.active_page = 2
        host.leave()
        self.app.views.values['dashboard'] = 'classic'
        host.preference_changed()
        self.app.views.values['dashboard'] = 'orbit'
        host.preference_changed()
        self.assertIsNone(host._release_job)
        self.assertIsNone(host.cached)
        self.assertIs(host.channel, previous)
        self.app.active_page = 5
        host.enter()
        self.assertFalse(host.shown)
        host._start(1.)
        host.last = host.session.state()
        self.assertGreater(host.session.revision, revision)
        host._accept(dict(type='painted', revision=revision), 1.)
        host._reveal.assert_not_called()
        host._accept(dict(type='painted', revision=host.session.revision), 1.)
        host._reveal.assert_called_once()

    def test_failed_host_and_hidden_app_never_wait_for_style_grace(self):
        for failed in (False, True):
            host = self.warm_home()
            self.app.active_page = 2
            host.leave()
            pipe = host.channel
            self.app.views.values['dashboard'] = 'native'
            pipe.failed.is_set.return_value = failed
            host.preference_changed()
            if not failed:
                self.assertIsNotNone(host._release_job)
                self.app._visual_hidden = True
                host.leave()
            self.assertIsNone(host.channel)
            self.assertIsNone(host._release_job)
            pipe.close.assert_called_once()
            self.app.views.values['dashboard'] = 'orbit'

    def test_only_current_paint_or_departure_finishes_short_receive_burst(self):
        host = self.warm_home()
        host._await_paint_until = 2.
        revision = host.session.revision
        host._accept(dict(type='painted', revision=revision-1), 1.)
        self.assertEqual(host._await_paint_until, 2.)
        host._accept(dict(type='painted', revision=revision), 1.)
        self.assertEqual(host._await_paint_until, 0.)
        host._await_paint_until = 3.
        host.leave()
        self.assertEqual(host._await_paint_until, 0.)

    def test_quick_return_reuses_pixels_but_not_the_old_revision(self):
        host = self.warm_home()
        before = host.session.revision
        self.app.active_page = 0
        host.leave()
        host.leave()  # the subsequent Unmap must not reset the timer
        host.channel.send.assert_called_once_with({'type':'reset'})
        self.assertFalse(host.active or host.shown or host.last)
        host.home.after.assert_called_once()
        self.app.active_page = 5
        host.enter()
        host.home.after_idle.assert_called_once_with(host._tick)
        host._reveal.assert_called_once()
        # Tk can run this callback before it has mapped the nested page.
        # The Map event is still due, so do not expose the native fallback.
        host.home.winfo_viewable = lambda: False
        host._native.reset_mock()
        host._tick()
        self.assertTrue(host.shown)
        host._native.assert_not_called()
        self.assertIsNone(host.job)
        host._start(100.)
        host.home.after_cancel.assert_called_once_with('park')
        self.assertIsNone(host._park_job)
        host.last = host.session.state()
        self.assertGreater(host.session.revision, before)
        host.session.handle(dict(type='action', key='measure', slot='codex', seq=1, revision=before))
        self.app._home_action.assert_not_called()

    def test_rapid_reversal_and_real_hide_stop_the_compositor(self):
        host = self.warm_home()
        self.app.active_page = 2
        host.leave()
        self.app.active_page = 5
        host.enter()
        self.app.active_page = 0
        host.leave()  # before pack's idle callback
        host.home.after_cancel.assert_called_once_with('idle')
        host.home.after.call_args.args[1]()
        self.assertIsNone(host._park_job)
        self.assertFalse(host.active or host.shown)
        self.assertIsNone(host.last)
        self.assertIsNone(host.session.signature)
        host.channel.send.assert_called_with('@hide')
        host = self.warm_home()
        self.app._visual_hidden = True
        host.leave()
        host.home.after.assert_not_called()
        host.channel.send.assert_called_with('@hide')

    def test_no_cached_reveal_across_controller_change_and_no_park_after_close(self):
        host = self.warm_home()
        self.app.active_page = 0
        host.leave()
        self.s._session_revision += 1
        self.app.active_page = 5
        host.enter()
        host._reveal.assert_not_called()
        host._stop(destroy=True)
        self.assertIsNone(host._park_job)
        self.assertIsNone(host.channel)
        self.assertIsNone(host.host)

    def test_minimize_during_grace_hides_immediately(self):
        host = self.warm_home()
        self.app.active_page = 2
        host.leave()
        self.app._visual_hidden = True
        host.leave()
        host.home.after_cancel.assert_called_once_with('park')
        host.channel.send.assert_called_with('@hide')
        self.assertIsNone(host.cached)
        self.assertIsNone(host._park_job)

    def test_parked_document_wakes_only_for_the_last_painted_route(self):
        for changed in (True, False):
            with self.subTest(changed=changed):
                host = self.warm_home()
                self.app.active_page = 0
                host.leave()
                host._park()
                host.channel.send.assert_called_with('@hide')
                host.channel.send.reset_mock()
                if changed:
                    self.s._session_revision += 1
                self.app.active_page = 5
                host.enter()
                if changed:
                    host._reveal.assert_not_called()
                    host.channel.send.assert_not_called()
                    self.assertIsNone(host.cached)
                else:
                    host.channel.send.assert_called_once_with('@show')
                    host._reveal.assert_called_once()
                    self.assertFalse(host.active)
                    self.assertIsNone(host.last)

    def test_minimize_invalidates_even_a_parked_document(self):
        host = self.warm_home()
        self.app.active_page = 2
        host.leave()
        host._park()
        self.app._visual_hidden = True
        host.leave()
        self.assertIsNone(host.cached)
        self.app.active_page = 5
        self.app._visual_hidden = False
        host.enter()
        host._reveal.assert_not_called()

    def test_unpainted_controller_change_before_departure_cannot_be_cached(self):
        host = self.warm_home()
        self.s._session_revision += 1
        self.app.active_page = 0
        host.leave()
        self.app.active_page = 5
        host.enter()
        host._reveal.assert_not_called()

    def test_reversal_before_map_still_uses_the_same_verified_frame(self):
        host = self.warm_home()
        for page in (0, 2):
            self.app.active_page = page
            host.leave()
            self.app.active_page = 5
            host.enter()
        self.assertEqual(host._reveal.call_count, 2)
        host.home.after.assert_called_once()
        host.channel.send.assert_called_once_with({'type':'reset'})

    def test_timeout_between_cached_reveal_and_map_does_not_hide_new_frame(self):
        host = self.warm_home()
        self.app.active_page = 2
        host.leave()
        self.app.active_page = 5
        host.enter()
        host._park()
        host.channel.send.assert_called_once_with({'type':'reset'})
        self.app.active_page = 2
        host.leave()
        host.channel.send.assert_called_with('@hide')

    def test_recreated_renderer_accepts_sequence_one_and_drops_old_queue(self):
        host = EmbeddedHome(self.app, None)
        host.session.state()
        host.session.seq = 29
        host.session.scope = object()
        host.session.responses.append({'type':'options'})
        channel = host.channel = Mock()
        old = host.session
        host._stop()
        channel.close.assert_called_once_with()
        self.assertIsNot(host.session,old)
        self.assertFalse(host.session.responses)
        self.assertFalse(host.session.scope)
        msg = host.session.state()
        host.session.handle(dict(type='action',seq=1,revision=msg['revision'],slot='codex',key='measure'))
        self.app._home_action.assert_called_once_with('measure','codex')

    def test_helper_failure_is_a_bounded_fallback(self):
        host = EmbeddedHome(self.app, None)
        host.home.winfo_viewable = lambda:True
        host.home.after = Mock(return_value=7)
        host.home.after_cancel = Mock()
        self.app.display = Mock()
        host.failure = 'render'
        host._recover()
        self.assertFalse(host.blocked)
        host.home.after.assert_called_once()
        host.failure = 'render'
        host._recover()
        self.assertTrue(host.blocked)
        self.app.display.assert_called_once()
        self.app.views.values['dashboard']='native'
        host.preference_changed()
        self.assertFalse(host.blocked)

    def test_same_dashboard_retries_only_a_failed_renderer_and_preserves_preferences(self):
        from main import App
        app = object.__new__(App)
        app.home, app.views = self.app.home, self.app.views
        app.home.accelerator = host = EmbeddedHome(self.app, None)
        app.view_controls = {'dashboard': Mock()}
        app.views.set = Mock()
        app.select_page = Mock()
        self.app.active_page = 2
        self.assertTrue(app.set_view_option('dashboard', 'orbit'))
        app.select_page.assert_not_called()
        host.blocked, host.failure, host.retries, host.retry_at = True, 'render', 1, 1234.
        host.preference_changed()
        self.assertTrue(host.blocked)
        app._sync_dashboard_retry()
        label = app.view_controls['dashboard'].set_labels
        self.assertEqual(label.call_args.args[0]['orbit'], '重试星轨')
        self.assertTrue(app.set_view_option('dashboard', 'orbit'))
        self.assertEqual((host.blocked, host.failure, host.retries, host.retry_at), (False, '', 0, 0.))
        self.assertEqual(label.call_args.args[0]['orbit'], '星轨')
        app.select_page.assert_called_once_with(5)
        app.views.set.assert_not_called()
        self.assertIsNone(host.job)
        self.assertFalse(host.retry())
        host.blocked = True
        self.app.closing = True
        self.assertFalse(host.retry())
        self.app.closing = False
        self.app.views.values['dashboard'] = 'native'
        self.assertFalse(host.retry())

    def test_retry_notice_tracks_only_its_own_current_frame(self):
        for change in ('success', 'newer', 'unrelated', 'failed', 'redirect'):
            with self.subTest(change=change):
                app = fixture()
                app.active_page = 2
                app.home.winfo_viewable = lambda: True
                host = EmbeddedHome(app, None)
                host._reveal = Mock()
                host.blocked = True
                warning = '连接异常，请查看自查。'
                notes = [warning if change == 'unrelated' else host.FALLBACK_NOTICE]
                app.status = NS(get=lambda: notes[-1])
                app.display = lambda text, color: notes.append(text)
                self.assertTrue(host.retry())
                self.assertEqual(notes[-1], warning if change == 'unrelated' else host.RETRY_NOTICE)
                if change == 'failed':
                    host.failure = 'runtime'
                    host._recover()
                    self.assertEqual(notes[-1], host.FALLBACK_NOTICE)
                    self.assertFalse(host._manual_retry)
                    continue
                if change == 'redirect':
                    app.views.values['dashboard'] = 'native'
                    host.preference_changed()
                    self.assertNotEqual(notes[-1], host.RETRY_NOTICE)
                    self.assertFalse(host._manual_retry)
                    continue
                host.last = host.session.state()
                before = list(notes)
                host._accept(dict(type='painted', revision=host.session.revision - 1), 0.)
                self.assertEqual(notes, before)
                self.assertTrue(host._manual_retry)
                if change == 'newer':
                    notes.append(warning)
                host._accept(dict(type='painted', revision=host.session.revision), 0.)
                self.assertFalse(host._manual_retry)
                self.assertEqual(notes[-1], '星轨首页已恢复。' if change == 'success' else warning)

    def test_no_action_before_a_new_state_or_during_modal(self):
        host = EmbeddedHome(self.app, None)
        self.app.root=Mock()
        self.app.root.grab_current.return_value=None
        host.shown=True
        payload=host.session.state()
        msg=dict(type='action',key='measure',revision=payload['revision'],seq=1,slot='codex')
        host._accept(msg,1.)
        host.last=payload
        self.app.root.grab_current.return_value=object()
        host._accept(msg,1.2)
        self.app._home_action.assert_not_called()

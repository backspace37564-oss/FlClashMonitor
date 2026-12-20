"""Windows input routing without creating a window or starting a controller."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, call

from all_nodes import AllNodes
from main import App
from overview import Dashboard


class InputTests(unittest.TestCase):
    def test_home_reveal_before_activation(self):
        view = NS(winfo_ismapped=lambda: True, canvasy=lambda _: 400, winfo_height=lambda: 200)
        home = NS(model=True, launch=None, view=view, scale=2, focus_key='desk-stop',
                  hits={'desk-stop': (0, 40, 90, 74)}, _move_focus=Mock(), activate=Mock(),
                  _shown_actions={'desk-stop': 1}, _action_identity=lambda key: 1)
        for key in ('Return', 'space'):
            Dashboard._key(home, NS(keysym=key, state=0))
        home.activate.assert_not_called()
        home._move_focus.assert_called_with('desk-stop')
        view.canvasy = lambda _: 0
        Dashboard._key(home, NS(keysym='Return', state=0))
        home.activate.assert_called_once_with('desk-stop')

    def test_search_respects_redirect(self):
        pane = NS(index=7, focus_search=Mock())
        app = NS(active_page=5, inventory=pane, search_entry=Mock())
        app.select_page = lambda index: setattr(app, 'active_page', 6)
        for page in (5, 0):
            app.active_page = page
            self.assertEqual(App._shortcut_search(app), 'break')
        pane.focus_search.assert_not_called()
        app.search_entry.focus_set.assert_not_called()
        app.active_page = 7
        App._shortcut_search(app)
        pane.focus_search.assert_called_once_with()

    def test_trend_reselect(self):
        app = NS(active_page=4, _refresh_observation=Mock(), open_observation=Mock())
        App._observe_focused(app)
        app._refresh_observation.assert_called_once_with()
        app.open_observation.assert_not_called()

    def test_table_return(self):
        token = (1, 'N')
        pane = NS(table=None, app=NS(active_page=7), index=7, apply=Mock(),
                  lookup={'i': token}, _visible_focus=lambda: 'i', switch=Mock())
        for state in (4, 8, 12):
            self.assertEqual(AllNodes.activate(pane, NS(keysym='Return', state=state)), 'break')
        pane.switch.assert_not_called()
        AllNodes.activate(pane, NS(keysym='Return', state=0))
        pane.switch.assert_called_once_with(token)
        self.assertEqual(AllNodes.apply_key(pane, NS(state=4)), 'break')
        pane.apply.assert_called_once_with()

    def test_wheel_remainder_and_reversal(self):
        pane = NS(table=NS(yview_scroll=Mock()), _pending_click=object())
        for delta in (-30, -30, -30, -30, -60, 60, 60):
            self.assertEqual(AllNodes.table_wheel(pane, NS(delta=delta)), 'break')
        self.assertEqual(pane.table.yview_scroll.call_args_list, [call(1, 'units'), call(-1, 'units')])
        self.assertIsNone(pane._pending_click)

    def test_each_view_tracks_its_own_filter(self):
        options = {'density': 'compact'}
        pane = NS(app=NS(views=NS(values=options)), cards=Mock(), _render_table=Mock(),
                  _view_filters={}, _id_context=None)
        for view, query in [('list','A'), ('cards','B'), ('list','B'), ('cards','B'),
                            ('list','B'), ('list','C'), ('cards','C')]:
            options['view'] = view
            AllNodes._present_rows(pane, [], '', (query, 'all', None, 'name'))
        self.assertEqual([c.args[1] for c in pane._render_table.call_args_list],
                         [True, True, False, True])
        self.assertEqual(pane.cards.yview_moveto.call_args_list, [call(0), call(0)])

    def test_hidden_search_preserves_scope_count(self):
        pane = NS(stats=Mock(), _tight=True, _small=True, plan_open=True,
                  _filter_count='筛选 2/48', _abbr='36/48')
        AllNodes._update_stats(pane)
        pane.stats.configure.assert_called_with(text='筛选 2/48')
        pane.plan_open = False
        AllNodes._update_stats(pane)
        pane.stats.configure.assert_called_with(text='36/48')

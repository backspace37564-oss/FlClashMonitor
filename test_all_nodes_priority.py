"""Inventory filters against in-memory controller and catalog snapshots, without Tk."""
from copy import deepcopy
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

from all_nodes import AllNodes, star_key
from monitor import DEFAULT_ROUTE_BINDINGS, Settings
from source_priority import FIELD, LOCAL_ID, LOCAL_OWNER, provider_key
from standalone.poolset import outline, source_label
from standalone.source_groups import SourceGroups


GROUP = DEFAULT_ROUTE_BINDINGS['google']
PRIMARY, FOREIGN, OTHER, CURRENT = '日本 青', '美国 红', '日本 组外', '日本 备用'
ALL = (PRIMARY, FOREIGN, OTHER, CURRENT)


def inventory(local=False):
    # Put the preferred source second so its live aliases differ from catalog names.
    items = [dict(id=11, number=1, name='备用源', blob='a', names=[CURRENT]),
             dict(id=22, number=2, name='主源', blob='b', names=[PRIMARY, FOREIGN, OTHER])]
    order = [22, 11] if local else [provider_key(41, name) for name in ('主源', '备用源')]
    policy = {FIELD: order, 'regions': ['日本'], 'auto_switch_enabled': True}
    settings = Settings(group=GROUP, route_bindings={'google': GROUP}, group_policies={GROUP: policy})
    store = NS(items=items, active=items[0], selected=(11, 22), mix={}, recovery_required=False,
               picks={GROUP: CURRENT})
    names, _ = outline(items, store.selected, {})
    data, ids, members = {}, {}, []
    for item in items:
        key = item['id']
        for alias, raw in names[key].items():
            name = alias if local else raw
            row = data[name] = {'type': 'Vless', 'provider-name': item['name']}
            if local:
                ids[name] = key
                row.update({LOCAL_ID: key, LOCAL_OWNER: key, 'rw-source': source_label(item),
                            'rw-original': raw, 'rw-revision': 'bank'})
            if raw != OTHER:
                members.append(name)
    data[GROUP] = dict(type='Selector', now=CURRENT, all=members)
    app = NS(s=settings, data=data, independent=local, generation=1, active_page=7, local_task='',
             current=CURRENT, connection_stale=False, route_results={}, values={CURRENT: 38},
             views=NS(values=dict(sort='name', density='compact', view='cards'), stars=set()),
             select_page=Mock(), manual_node=Mock(), _live=lambda: True)
    if local:
        core = NS(settings=settings, pools=NS(revision='bank'), last_picks=('bank', {GROUP: CURRENT}),
                  source_ids=ids, source_owners=ids.copy())
        app.backend = NS(core=core, sources=store, preselection_stamp=lambda *_: 'fixture')
    else:
        app._subscription_identity = 41
        app._home_subscription = NS(current=NS(identity=41, name='当前订阅'))

    pane = AllNodes.__new__(AllNodes)
    pane.app, pane.index, pane.local = app, app.active_page, local
    pane._small = pane._tight = pane.plan_open = pane.dirty = False
    pane.stamp = pane.job = pane._source_key = pane._last_filters = pane._id_context = None
    pane.opened, pane.search_open, pane._view_filters = {}, {}, {}
    pane.skip, pane.baseline_skip, pane.scope = {}, {}, 'all'
    pane._note_until, pane._plan_group = 0, ''
    for key in ('query', 'target', 'source', 'scope_seg', 'locate_btn', 'measure_btn', 'stats',
                'hint', 'cards', 'apply_btn', 'undo_btn', 'all_btn', 'none_btn'):
        setattr(pane, key, Mock())
    pane.query.get.return_value = ''
    pane.query.set.side_effect = lambda value: setattr(pane.query.get, 'return_value', value)
    pane.probe = NS(labels=lambda _: {}, progress='', job=None)
    pane.refresh()
    return pane


class InventoryPriorityTests(unittest.TestCase):
    def rows(self, pane, *expected):
        self.assertCountEqual([name for _, name in pane.shown], expected)
        sections = pane.cards.present.call_args.args[0]
        self.assertCountEqual([row.name for _, rows in sections for row in rows], expected)
        pane.app.manual_node.assert_not_called()

    def test_delta_follows_source_id_across_reindex_absence_and_baseline_updates(self):
        pane = inventory(local=True)
        store = pane.app.backend.sources
        pane.set_member(22, PRIMARY, False)
        pane.normalize()
        self.assertTrue(pane.dirty)
        store.items[1]['blob'] = 'updated'
        store.items[1]['names'].append('新增')
        store.items[0]['names'].append(PRIMARY)
        pane.refresh(reset=True)
        self.assertFalse(pane.tokens[22, PRIMARY].active)
        self.assertTrue(pane.tokens[11, PRIMARY].active)
        self.assertTrue(pane.tokens[22, '新增'].active)
        store.items[1]['names'].remove(PRIMARY)
        pane.refresh()
        self.assertTrue(pane.dirty)
        self.assertEqual(len(pane._held_edits), 1)
        names = store.items[1].pop('names')
        pane.refresh(message='待读取')
        self.assertTrue(pane.dirty)
        store.items[1]['names'] = [*names, PRIMARY]
        pane.refresh()
        self.assertFalse(pane.tokens[22, PRIMARY].active)
        store.mix = {'excluded': {'22': [PRIMARY, OTHER]}}
        pane.refresh()
        self.assertFalse(pane.dirty)
        self.assertFalse(pane.tokens[22, OTHER].active)

    def test_normal_group_region_search_and_favorites_do_not_use_priority(self):
        with patch('priority_feedback.status', side_effect=AssertionError('unexpected priority lookup')):
            pane = inventory()
            self.rows(pane, *ALL)
            self.assertNotIn('首选', pane.hint.configure.call_args.kwargs['text'])
            pane.set_scope('on')
            self.rows(pane, PRIMARY, FOREIGN, CURRENT)
            pane.show_regions(['日本'])
            self.rows(pane, PRIMARY, CURRENT)
            pane.set_scope('all')
            self.rows(pane, PRIMARY, CURRENT, OTHER)
            pane.app.views.stars.add(star_key(('classic', 41, '主源'), OTHER))
            pane.set_scope('fav')
            self.rows(pane, OTHER)
            pane.query.set('红')
            pane.refresh()
            self.rows(pane)
            pane.set_scope('all')
            self.rows(pane, FOREIGN)
            pane.clear_filters()
            self.rows(pane, *ALL)

    def test_live_filter_resets_source_and_intersects_favorites(self):
        pane = inventory()
        pane._source_key = '备用源'
        pane.refresh()
        self.rows(pane, CURRENT)
        pane.show_preferred()
        self.rows(pane, PRIMARY)
        self.assertIn('本组首选', pane.hint.configure.call_args.kwargs['text'])
        pane.app.views.stars.add(star_key(('classic', 41, '备用源'), CURRENT))
        pane.set_scope('fav')
        self.rows(pane)
        pane.app.views.stars.add(star_key(('classic', 41, '主源'), PRIMARY))
        pane.refresh()
        self.rows(pane, PRIMARY)
        pane.show_regions(['美国'])
        self.rows(pane, FOREIGN)
        pane.clear_filters()
        self.rows(pane, *ALL)
        self.assertNotIn('首选', pane.hint.configure.call_args.kwargs['text'])

    def test_missing_empty_or_changed_priority_never_falls_back_to_all(self):
        pane = inventory()
        app = pane.app
        pane.query.set('来源：首选')
        pane.refresh()
        self.rows(pane, PRIMARY)
        app.connection_stale = True
        pane.refresh()
        self.rows(pane)
        app.connection_stale = False
        app._subscription_identity = app._home_subscription.current.identity = 42
        pane.refresh()
        self.rows(pane)
        self.assertIn('首选', pane.hint.configure.call_args.kwargs['text'])
        app._subscription_identity = app._home_subscription.current.identity = 41
        pane.refresh()
        self.rows(pane, PRIMARY)
        app.s.group_policies[GROUP]['regions'] = []
        pane.refresh()
        self.rows(pane)
        del app.s.group_policies[GROUP][FIELD]
        pane.refresh()
        self.rows(pane)
        pane.clear_filters()
        self.rows(pane, *ALL)

    def test_independent_aliases_and_pending_selection(self):
        pane = inventory(local=True)
        self.rows(pane, *ALL)
        self.assertNotEqual(pane.live[22, PRIMARY], PRIMARY)
        pane.toggle_token((22, FOREIGN))
        self.assertTrue(pane.dirty)
        draft = deepcopy((pane.ids, pane.skip, pane.baseline_skip))
        pane.set_scope('on')
        self.rows(pane, PRIMARY, OTHER, CURRENT)
        pane.show_preferred()
        self.rows(pane, PRIMARY)
        pane.app.backend.core.pools.revision = 'next'
        pane.refresh()
        self.rows(pane)
        pane.clear_filters()
        self.rows(pane, *ALL)
        pane.app.views.stars.add(star_key(22, FOREIGN))
        pane.set_scope('fav')
        self.rows(pane, FOREIGN)
        self.assertEqual((pane.ids, pane.skip, pane.baseline_skip), draft)
        self.assertTrue(pane.dirty)
        self.assertEqual(pane.app.backend.sources.picks, {GROUP: CURRENT})

    def test_live_and_offline_deduplication_keep_the_selected_copy(self):
        pane = inventory(local=True)
        app = pane.app
        current, copy = (11, CURRENT), (22, OTHER)
        app.backend.sources.source_groups = SourceGroups(aliases={current: copy}, copies={copy: (copy, current)})
        pane.refresh()
        self.rows(pane, PRIMARY, FOREIGN, CURRENT)
        self.assertTrue(pane.tokens[current].current)
        pane.show_preferred()
        self.rows(pane, PRIMARY)
        app.backend.core, app.data, app.current = None, {}, ''
        pane.refresh()
        self.rows(pane)
        pane.clear_filters()
        self.assertEqual(pane._preferred_token, current)
        self.assertTrue(pane.tokens[current].current)
        self.rows(pane, PRIMARY, FOREIGN, CURRENT)
        pane.show_preferred()
        self.rows(pane)
        pane.clear_filters()
        self.rows(pane, PRIMARY, FOREIGN, CURRENT)
        self.assertEqual(app.backend.sources.picks, {GROUP: CURRENT})

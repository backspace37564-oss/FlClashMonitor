"""Desktop behavior, encrypted preferences, selection identities and local-only counters."""
import ast
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch, Mock

from desk_preferences import (ACCENTS, CHOICES, DEFAULTS, Preferences, capture,
                              palette_for, restore, star_key)
from inventory_grid import positions, Entry
from landing import snapshot, usage_line
from monitor import Controller, Settings
from standalone.sources import Problem, Sources
from subscription_strip import tiles, visible
from traffic_panel import size, Samples, Meter, curve
from ui_kit import THEMES


class NavigationFocus(unittest.TestCase):
    def test_only_a_field_in_the_departing_view_yields_focus(self):
        import main
        app = object.__new__(main.App)
        app.root = Mock()
        next_tab = Mock()
        for path in (".card", ".card.entry", ".card.combo.popdown.f.l", ".buttons.save"):
            app.root.tk.call.return_value = path
            app._focus_before_hide(next_tab, ".card", ".buttons")
            next_tab.focus_set.assert_called_once_with()
            next_tab.reset_mock()
        for path in (".card2.entry", ".dialog.input", ".sidebar"):
            app.root.tk.call.return_value = path
            app._focus_before_hide(next_tab, ".card")
            next_tab.focus_set.assert_not_called()
        app.root.tk.call.side_effect = ["", ".card.entry"]
        app._focus_before_hide(next_tab, ".card")
        next_tab.focus_set.assert_called_once_with()


class LocalViews(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.catalog = Sources(self.home)
        self.desks = Preferences(self.home)
        raw = b'proxies: []'
        def save(name, header):
            return self.catalog.save(name,'https://example.invalid',raw,header,
                                     lambda _:['US-test','UK-test','JP-main'],activate=False)
        self.a = save('同名','upload=1024; download=2048; total=4096; expire=1800000000')
        self.b = save('同名','upload=0; download=4096; total=4096; expire=1900000000')
        self.groups = [(item['id'],item['name'],item['names']) for item in (self.a,self.b)]
        self.ids = [self.a['id'],self.b['id']]

    def test_options_persist_encrypted_reset_does_not_delete_library(self):
        d = self.desks
        for k,values in CHOICES.items():
            d.set(k,values[-1])
        name = '私有方案'
        token = star_key(self.a['id'],'US-test')
        d.toggle_star(token)
        d.remember(name,capture(self.groups,self.ids,{}))
        for private in (name.encode(), b'US-test',b'example.invalid',token.encode()):
            self.assertNotIn(private,d.path.read_bytes())
        reopened = Preferences(self.home)
        self.assertFalse(reopened.warning)
        self.assertEqual(reopened.values,{k:xs[-1] for k,xs in CHOICES.items()})
        self.assertEqual(reopened.plans,d.plans)
        reopened.reset()
        clean = Preferences(self.home)
        self.assertEqual(clean.values,DEFAULTS)
        self.assertIn(name,clean.plans)
        self.assertIn(token,clean.stars)
        self.assertNotIn(star_key(self.b['id'],'US-test'),clean.stars)
        clean.forget(name)
        self.assertNotIn(name,Preferences(self.home).plans)
        self.assertEqual(self.catalog.selected,(self.a['id'],))

    def test_display_undo_preserves_library_and_later_service(self):
        d = self.desks
        d.set('density', 'compact')
        d.remember_service('google')
        token = star_key(self.a['id'], 'US-test')
        d.toggle_star(token)
        d.remember('本机', capture(self.groups, self.ids, {}))
        self.assertEqual(d.undo_key, 'density')
        before = d.path.read_bytes()
        with patch('desk_preferences.atomic', side_effect=PermissionError()):
            with self.assertRaises(Problem):
                d.undo()
        self.assertEqual(d.path.read_bytes(), before)
        self.assertEqual(d.undo_key, 'density')
        d.undo()
        saved = Preferences(self.home)
        self.assertEqual(saved.values['density'], 'normal')
        self.assertEqual(saved.home_service, 'google')
        self.assertIn(token, saved.stars)
        self.assertIn('本机', saved.plans)
        self.assertIsNone(d.undo_key)
        self.assertIsNone(saved.undo_key)

    def test_v1_unknown_options_survive_edits_and_reset_undo(self):
        from standalone.sources import seal
        d = self.desks
        token = star_key(self.a['id'], 'US-test')
        plan = capture(self.groups, self.ids, {})
        values = dict(density='future', accent='iris', new_panel='left')
        payload = dict(version=1, values=values, stars=[token], plans={'本机': plan})
        d.path.write_bytes(seal(json.dumps(payload).encode()))
        d = Preferences(self.home)
        self.assertFalse(d.warning)
        self.assertEqual(d.values['density'], 'normal')
        self.assertEqual(d.values['accent'], 'iris')
        self.assertNotIn('new_panel', d.values)
        d.set('layout', 'routes')
        d.reset()
        d.undo()
        raw = json.loads(seal(d.path.read_bytes(), decrypt=True))
        self.assertEqual({k: raw['values'][k] for k in values}, values)
        self.assertEqual(raw['values']['layout'], 'routes')
        self.assertEqual(raw['stars'], [token])
        self.assertEqual(raw['plans'], payload['plans'])

    def test_stale_views_cannot_overwrite_a_newer_library(self):
        d = self.desks
        stale = Preferences(self.home)
        d.set('accent', 'jade')
        with self.assertRaises(Problem):
            stale.set('layout', 'routes')
        other = Preferences(self.home)
        other.toggle_star(star_key(self.a['id'], 'US-test'))
        before = d.path.read_bytes()
        with self.assertRaises(Problem):
            d.undo()
        self.assertEqual(d.path.read_bytes(), before)
        self.assertEqual(d.values['accent'], 'jade')
        self.assertEqual(d.undo_key, 'accent')

    def test_new_install_uses_iris_while_existing_blue_is_preserved(self):
        self.assertEqual(self.desks.values['accent'], 'iris')
        self.desks.set('accent', 'blue')
        self.assertEqual(Preferences(self.home).values['accent'], 'blue')

    def test_view_reset_cancel_undo_and_shortcut(self):
        import main
        a = object.__new__(main.App)
        a.views, a.root, a.view_undo = self.desks, Mock(), Mock()
        a.root._desktop_accent = a.views.values['accent']
        a.home, a.inventory, a.traffic = Mock(), Mock(), Mock()
        a.home.surface.model = None
        a.service_keys, a.service_combo = CHOICES['focus'], Mock()
        a.view_controls = {k: Mock() for k in ('density', 'gesture', 'layout')}
        a.active_page, a._settings_key, a.config_read_failed = 2, 'appearance', False
        a.display, a.select_page, a.settings_scroll, a.theme_seg = Mock(), Mock(), Mock(), Mock()
        self.assertEqual(a._shortcut_appearance(), 'break')
        a.select_page.assert_not_called()
        a.settings_scroll.canvas.yview_moveto.assert_called_once_with(0)
        a.theme_seg.focus_set.assert_called_once_with()
        for key, value in (('density', 'compact'), ('gesture', 'single'), ('layout', 'routes'),
                           ('focus', 'google'), ('start', 'library'), ('sort', 'name')):
            self.assertTrue(a.set_view_option(key, value))
        before = dict(a.views.values)
        with patch('main.messagebox.askyesno', return_value=False) as ask:
            self.assertFalse(a.set_view_option('reset'))
            self.assertEqual(a.views.values, before)
            ask.return_value = True
            self.assertTrue(a.set_view_option('reset'))
        self.assertEqual(a.views.values, DEFAULTS)
        self.assertEqual(a.views.undo_key, 'reset')
        self.assertTrue(a.set_view_option('undo'))
        self.assertEqual(Preferences(self.home).values, before)
        self.assertTrue(a.home.surface.route_first)
        self.assertEqual(a.home.surface.slot, 'google')
        a.view_controls['gesture'].set.assert_called_with('single')
        a.view_controls['density'].set.assert_called_with('compact')
        self.assertEqual(a.view_undo.configure.call_args.kwargs['state'], 'disabled')

    def test_last_service_is_per_mode_and_a_fixed_choice_wins(self):
        prefs=self.desks
        self.assertEqual(prefs.home_service,'claude')
        prefs.remember_service('codex')
        self.assertEqual(Preferences(self.home).home_service,'codex')
        prefs.set('focus','google')
        prefs.remember_service('muse')
        self.assertEqual(Preferences(self.home).home_service,'google')
        prefs.set('focus','last')
        self.assertEqual(Preferences(self.home).home_service,'codex')
        self.assertEqual(Preferences(self.home/'unrelated').home_service,'claude')
        self.assertEqual(prefs.values['gesture'],'double')

    def test_plan_snapshots_are_positive_and_missing_members_abort_entire_restore(self):
        a,b = self.ids
        plan = capture(self.groups,self.ids,{str(a):{'UK-test'},str(b):{'US-test'}})
        added = [(k,name,[*rows,'added']) for k,name,rows in reversed(self.groups)]
        ids,excluded = restore(added,plan)
        self.assertEqual(ids,[a,b])
        self.assertEqual(excluded,{str(a):{'UK-test','added'},str(b):{'US-test','added'}})
        for broken in (self.groups[:1],[(a,'A',['US-test']),self.groups[1]]):
            with self.assertRaisesRegex(Problem,'不可用'):
                restore(broken,plan)
        with self.assertRaises(Problem):
            capture(self.groups,[],{})
        with self.assertRaises(Problem):
            capture(self.groups,[b],{str(b):self.b['names']})
        self.assertEqual(self.catalog.selected,(a,))

    def test_failures_keep_disk_and_memory_consistent(self):
        d = self.desks
        d.set('accent','jade')
        pair = (d.path.read_bytes(),self.catalog.index.read_bytes())
        for bad in ('', 'x'*41, 'https://example.invalid', 'abc\nfoo'):
            with self.assertRaises(Problem):
                d.remember(bad,capture(self.groups,self.ids,{}))
        with self.assertRaises(Problem):
            d.set('accent','invalid')
        with patch('desk_preferences.atomic',side_effect=OSError('private')):
            with self.assertRaisesRegex(Problem,'保存偏好失败'):
                d.set('accent','iris')
        self.assertEqual(d.values['accent'],'jade')
        with patch('standalone.sources.atomic',side_effect=OSError()):
            with self.assertRaises(OSError):
                self.catalog.rename(self.a,'临时名称')
        self.assertEqual((d.path.read_bytes(),self.catalog.index.read_bytes()),pair)
        self.assertEqual(self.catalog.active,self.a)
        d.path.write_bytes(b'cannot decode')
        copy = Preferences(self.home)
        self.assertTrue(copy.warning)
        with self.assertRaises(Problem):
            copy.toggle_star(star_key(self.ids[0],'X'))
        self.assertEqual(copy.path.read_bytes(), b'cannot decode')
        with patch('desk_preferences.atomic', side_effect=OSError()):
            with self.assertRaisesRegex(Problem,'保存偏好失败'):
                copy.recover()
        self.assertTrue(copy.warning)
        self.assertEqual(copy.path.read_bytes(),b'cannot decode')
        copy.recover()
        self.assertFalse(copy.warning)
        self.assertEqual(Preferences(self.home).values,DEFAULTS)
        self.assertEqual([p.read_bytes() for p in self.home.glob('desktop-views.*.bak')],[b'cannot decode'])
        self.assertEqual(self.catalog.index.read_bytes(), pair[1])

    def test_standalone_fixed_bar_preserves_preview_and_stages_membership(self):
        import tkinter as tk
        from main import App
        from ui_kit import ScrollArea, PillButton, THEMES
        from subscription_strip import SubscriptionStrip
        from unittest.mock import Mock
        from types import SimpleNamespace as NS

        root = tk.Tk()
        root.withdraw()
        errors = []
        root.report_callback_exception = lambda kind, value, tb: errors.append(str(value))
        self.addCleanup(self.assertEqual, errors, [])
        self.addCleanup(root.destroy)
        class Page(NS):
            def review(self, _key):
                pass
        # Use the mapped layout path while the native window stays withdrawn.
        root.winfo_viewable = lambda: True
        area = ScrollArea(root)
        area.pack(fill='both', expand=True)
        store = self.catalog
        store.select(self.a)
        app = Page(local_area=area, backend=NS(sources=store, core=None),
                   _themed_widgets=[], _text_labels=[], _muted_labels=[], _card_frames=[],
                   _button_row=App._button_row, palette=THEMES['dark'], independent=True,
                   local_task='', _source_target_id=self.b['id'], _source_shown=(),
                   resident_btn=PillButton(area.inner), use_btn=PillButton(area.inner, '使用此订阅'),
                   usage_label=tk.Label(area.inner, text='预览\n完整提示'), source_details=tk.Label(area.inner),
                   _has_inventory_draft=lambda: False, _toggle_resident=Mock(), _source_target=lambda: self.b)
        strip = app.strip = SubscriptionStrip(area.inner, app.review)
        strip.present(store, self.b['id'], False, False)
        root.update_idletasks()
        bar = strip.action_bar
        self.assertIs(bar.footer.master, area.master)
        self.assertEqual(bar.footer.pack_info()['side'], 'bottom')
        bar._density(round(514 * strip.scale))
        root.update_idletasks()
        self.assertLess(bar.footer.winfo_reqheight()/strip.scale, 145)
        self.assertTrue(strip.compact)
        self.assertEqual(app.usage_label.cget('text'), '预览')
        self.assertIn('完整提示', app.source_details.cget('text'))
        bar.stage()
        self.assertTrue(strip.has_draft)
        self.assertIn('待加入当前组合', bar.reason.cget('text'))
        app._toggle_resident.assert_not_called()
        bar._use()
        app._toggle_resident.assert_called_once()
        bar.stage()
        self.assertFalse(strip.has_draft)
        self.assertEqual(store.selected, (self.a['id'],))
        bar._density(round(800 * strip.scale))
        root.update_idletasks()
        self.assertIn('完整提示', app.usage_label.cget('text'))
        app._source_target_id = self.a['id']
        app._source_target = lambda: self.a
        strip.present(store, self.a['id'], False, False)
        root.update_idletasks()
        bar.stage()
        self.assertFalse(strip.has_draft)
        self.assertEqual(app._toggle_resident.call_count, 2)
        bar.queue()
        self.assertIsNotNone(bar._job)
        bar._pause()
        self.assertIsNone(bar._job)
        root.winfo_viewable = lambda: False
        bar.queue()
        self.assertIsNone(bar._job)
        strip.destroy()
        root.update_idletasks()
        self.assertTrue(bar._closed)
        self.assertFalse(bar._bindings)
        self.assertIsNone(bar._job)

    def test_names_can_change_without_losing_selected_mix_usage_or_provider_identity(self):
        a,b = self.ids
        mix = {'ids':[a,b],'picks':{'X':'US-test'},'excluded':{str(b):['UK-test']}}
        self.catalog.commit(self.catalog.items,a,mix=mix)
        before = self.catalog.file(self.b).read_bytes()
        with self.assertRaises(Problem):
            self.catalog.rename(self.b,'https://example.invalid')
        renamed = self.catalog.rename(self.b,'常用 2')
        with self.assertRaises(Problem):
            self.catalog.rename(self.b,'旧状态')
        self.assertEqual(renamed['blob'],self.b['blob'])
        self.assertEqual(self.catalog.file(renamed).read_bytes(),before)
        new = Sources(self.home)
        self.assertEqual(new.selected,(a,b))
        self.assertEqual(new.mix,mix)
        rows = list(tiles(new))
        self.assertIn('已选 2 个 · 共 3 条',rows[1].detail)
        self.assertNotEqual(rows[0].note,rows[1].note)
        self.assertTrue(rows[1].label.startswith(f"#{renamed['number']} 常用 2"))
        self.assertEqual([x.ratio for x in rows],[.75,1.])
        self.assertEqual(visible(rows,b,225),rows[1:])
        self.assertEqual(visible(rows,b,748),rows)
        app=SimpleNamespace(backend=SimpleNamespace(sources=new,core=None),
                            local_task='',connection_loss='')
        launch = snapshot(app)
        self.assertEqual((launch.selected,launch.total,launch.sources),(5,6,2))
        self.assertEqual(sum(n for _,n in launch.regions),5)
        self.assertEqual(launch.expires,'')
        self.assertIsNone(launch.fraction)

    def test_previous_exclusions_do_not_subtract_missing_nodes_or_leak_across_sources(self):
        from standalone.poolset import propose
        a,b = self.ids
        mix = {'ids':[a,b], 'picks':{}, 'excluded':{str(b):['US-test','obsolete','US-test'],'999':['old']}}
        self.catalog.commit(self.catalog.items,a,mix=mix)
        self.assertIn('已选 2 个 · 共 3 条',list(tiles(self.catalog))[1].detail)
        self.assertNotIn('999', self.catalog.mix['excluded'])
        self.assertFalse(propose(self.catalog, [a], mix['excluded'], Settings())['excluded'])
        self.catalog.select(self.a)
        old = self.b
        new = self.catalog.rename(old, '新名称')
        with self.assertRaises(Problem):
            self.catalog.delete(old)
        self.assertEqual(self.catalog.read(new)[1],b'proxies: []')
        with self.assertRaisesRegex(Problem, '锁定'):
            self.catalog.delete(self.a,settings=Settings(group_policies={'group':{'pinned_node':'US-test'}}))

    def test_repair_ambiguous_label_and_keep_missing_exclusions(self):
        from standalone.poolset import propose
        a,b = self.ids
        collision = 'US-test 〔2〕'
        items = [dict(self.a, names=[collision,'live']), self.b]
        self.catalog.commit(items,a,mix={'ids':[a,b],'excluded':{str(b):['dormant']},
                                         'picks':{'g':collision}})
        with self.assertRaisesRegex(Problem,'冲突'):
            propose(self.catalog,[a,b],{},Settings())
        removal = {str(a):[collision],str(b):['not-real']}
        mix = propose(self.catalog,[a,b],removal,Settings())
        self.assertEqual(mix['excluded'],{str(a):[collision],str(b):['dormant']})
        self.assertFalse(mix['picks'])
        with self.assertRaisesRegex(Problem,'锁定'):
            propose(self.catalog,[a,b],removal,Settings(group_policies={'g':{'pinned_node':collision}}))

    def test_mix_validation_precedes_offline_write_and_preserves_eligible_subset(self):
        a,b = self.ids
        self.catalog.commit([self.a, dict(self.b,picks={'old':'JP-main'})],a,
                            mix={'ids':[a,b], 'picks':{'g':'US-test 〔2〕'},
                                 'excluded':{str(b):['UK-test']}})
        old = self.catalog.items[1]
        raw = b'new-data-123'
        with self.assertRaisesRegex(Problem, '至少选一个'):
            self.catalog.save('新', '', raw, '', lambda _:['UK-test'], old)
        self.assertTrue(self.catalog.file(old).exists())
        def update(**options):
            return self.catalog.save('新', '', raw, '', lambda _:['UK-test','US-test'], old, **options)
        before = self.catalog.index.read_bytes()
        with self.assertRaisesRegex(Problem, '预检'):
            update()
        review = update(preview=True)
        self.assertEqual((review.removed, review.added), (1, 0))
        self.assertEqual(self.catalog.index.read_bytes(), before)
        self.assertTrue(self.catalog.file(old).exists())
        changed = update(review=review)
        self.assertEqual(changed['picks'], {})
        self.assertEqual(self.catalog.picks, {'g':'US-test 〔2〕'})
        self.assertIn('已选 1 个 · 共 2 条', list(tiles(self.catalog))[1].detail)
        self.assertFalse(self.catalog.file(old).exists())

    def test_unreported_usage_stays_unknown(self):
        for info in ({},{'total':0,'used':0},{'total':1,'used':None}):
            self.assertIsNone(usage_line({'web':True,'usage':info})[1])
        self.assertEqual(usage_line({'usage':{'expires':10**100}})[2],'')


class ControllerBoundaries(unittest.TestCase):
    def test_provider_retry_survives_new_controllers_without_reusing_data(self):
        from monitor import _provider_wait
        from dataclasses import replace
        original = Settings(api='http://127.0.0.1:29119',secret='isolated endpoint')
        def index():
            return {'G': {'type':'Selector','all':['X','Y']}, 'X':{'type':'Http'}}
        response = Mock(status_code=429,headers={'Retry-After':'253'})
        ok = Mock(status_code=200, json=lambda:{'providers':{'Local':{'proxies':[{'name':'Y','type':'Http'}]}}})
        api = Controller(original)
        api.raw_proxies,api.request = index,Mock(return_value=response)
        with patch.dict(_provider_wait,{},clear=True), patch('monitor.time.monotonic',return_value=200.) as clock:
            self.assertEqual(set(api.proxies()),{'G','X'})
            new = Controller(original)
            new.raw_proxies,new.request=index,Mock(return_value=ok)
            self.assertEqual(set(new.proxies()),{'G','X'})
            new.request.assert_not_called()
            self.assertNotIn(original.secret,repr(_provider_wait))
            other=Controller(replace(original,secret='a different key'))
            other.raw_proxies,other.request=index,Mock(return_value=ok)
            self.assertIn('Y',other.proxies())
            clock.return_value=454.
            self.assertIn('Y',new.proxies())
            new.request.assert_called_once()

    def test_controller_rate_limit_survives_snapshot_and_stops_confirmation_reads(self):
        from monitor import ProbeUnavailable, confirm_manual_selection
        api = Controller(Settings())
        api.local.session = Mock()
        api.local.session.request.return_value = SimpleNamespace(status_code=429,headers={'Retry-After':'308'})
        with self.assertRaises(ProbeUnavailable) as error:
            api.raw_proxies()
        self.assertEqual(error.exception.retry_after,308)
        with patch.object(api,'proxies',side_effect=error.exception) as read:
            latest, ok = confirm_manual_selection(api,'G','N',{},retry_wait=lambda _:None)
            self.assertEqual((latest,ok),({},False))
            read.assert_called_once()

    def test_reused_display_name_cannot_confirm_pick_or_fill_another_session(self):
        from monitor import confirm_manual_selection, checked_group_results, GroupCheckResult
        from quality import probe_shard, subscription_signature, QualitySnapshotChanged, ProbeResult
        s = Settings(group='G')
        data = {'G':{'type':'Selector','all':['A','B'],'now':'A'},
                'A':{'type':'Http','id':'original'},'B':{'type':'Http','id':'unchanged'}}
        new = {**data,'A':dict(data['A'],id='replacement')}
        api = Mock(s=s)
        api.proxies.return_value = new
        self.assertFalse(confirm_manual_selection(api,'G','A',data,retry_wait=lambda _:None)[1])
        result = GroupCheckResult('G','A',{'A':5},None,'')
        self.assertFalse(checked_group_results(data,new,{'G':result})['G'].values)
        self.assertEqual(checked_group_results(data,data,{'G':result})['G'].values,{'A':5})
        api.proxies.side_effect = [data,new]
        api.delay_result.return_value = ProbeResult('success',15,'node',s.url)
        with self.assertRaises(QualitySnapshotChanged):
            probe_shard(s,[('google','G')],data,lambda:True,lambda _:api,skip_nodes={'A'},
                        expected_signature=subscription_signature(data,s.route_bindings))

    def test_city_only_labels_match_the_same_region_as_their_country(self):
        from monitor import region
        for city, country in (('法兰克福','德国'),('巴黎','法国'),('東京','日本'),('温哥华','加拿大'),
                              ('悉尼','澳大利亚'),('阿姆斯特丹','荷兰'),('台北','台湾'),('首爾','韩国')):
            self.assertEqual(region(city+' 01'),country)
        self.assertEqual(region('🇺🇸 法兰克福 中转'),'美国')

    def test_mihomo_pseudo_rule_not_a_node(self):
        from monitor import _proxy_node, members
        data={'PASS-RULE':{'type':'PassRule'},'PASS':{'type':'Pass-Rule'},'US':{'type':'Http'}}
        data['G']={'type':'Selector','all':list(data)}
        self.assertFalse(_proxy_node(data,'PASS-RULE'))
        self.assertEqual(members(data,'G'),['US'])

    def test_only_explicit_file_provider_statements_are_read(self):
        from local_provider import original_files
        line='providers["Lab"] = {type: "file", path: "./VPS/nodes.yaml"};'
        valid=['// test\n'+line,'function main(config){const id="Lab";'+line.replace('["Lab"]','[id]')+'return config;}',
               "const src=config['proxy-providers']||{};"+line.replace('providers','src')]
        for script in valid:
            self.assertEqual(list(original_files(script)),[('Lab','./VPS/nodes.yaml')])
        for bad in ('// '+line, '/* '+line+' */', "const text='"+line+"';",
                    'const str='+chr(96)+line+chr(96)+';', 'if(false) '+line,
                    'function helper() {'+line+'}', 'if (false) {'+line+'}',
                    line.replace('providers','shadow'), line.replace('/VPS/','/../'),
                    "const providers=config['proxy-groups'];"+line,
                    "const providers=other['proxy-providers'];"+line,
                    'let providers={};'+line,'providers=other;'+line,
                    "const src=config['proxy-providers'];src=other;"+line.replace('providers','src'),
                    line.replace('file','http'),line+line, 'function main() {return {}; '+line+'}'):
            self.assertFalse(list(original_files(bad)),bad)

    def test_automatic_proxy_release_needs_evidence_and_has_bounded_retries(self):
        from system_proxy import ProxyBar
        app = SimpleNamespace(independent=False, runtime={'mixed-port':7890},runtime_busy=False,
                              _home_proxy=True, display=Mock(), active_page=4)
        bar = ProxyBar.__new__(ProxyBar)
        bar.app,bar.busy,bar.next = app,False,0.
        bar.lease=Mock()
        bar.lease.path.exists.return_value=True
        bar.owner,bar.guard,bar.button=(9090,7890,70),object(),Mock()
        bar.misses=bar.release_failures=0
        bar.retry_at=0.
        bar.begin=Mock()
        state={'enabled':True,'server':'127.0.0.1:7890'}
        with patch('system_proxy.time.monotonic',return_value=0) as now, \
                patch('system_proxy.read_windows_proxy_state',return_value=state), \
                patch('system_proxy._loopback_owners',return_value=None) as owners:
            for at in (5,10,15):
                now.return_value=at
                bar.refresh()
            bar.begin.assert_not_called()
            owners.return_value={9090:70,7890:None}
            for at in (16,17):
                now.return_value=at
                bar.refresh(force=True)
            owners.return_value={9090:None}  # One unreadable, the other confirmed gone.
            now.return_value=20; bar.refresh()
            bar.begin.assert_not_called()
            now.return_value=25; bar.refresh()
            bar.begin.assert_called_once_with('release',7890,state)
            for attempt in (1,2,3):
                bar.operation='release'
                bar.done(False,'failed')
                now.return_value+=4
                bar.refresh()
                self.assertEqual(bar.begin.call_count,attempt)
                now.return_value+=90
                bar.refresh()
                self.assertEqual(bar.begin.call_count,min(attempt+1,3))
            self.assertIn('重试还原',bar.button.set_text.call_args.args[0])
            self.assertFalse(app.runtime_busy)
            self.assertEqual(bar.owner,(9090,7890,70))
            bar.lease.release.assert_not_called()


    def test_pid_is_bound_once_and_failed_rollback_is_retried_even_before_owner_known(self):
        import queue
        from system_proxy import ProxyBar
        from monitor import Settings
        app=SimpleNamespace(independent=False,s=Settings(api='http://127.0.0.1:9090'),
            runtime={'mixed-port':7890}, runtime_busy=False, _home_proxy=False,display=Mock(),
            events=queue.Queue(),active_page=0)
        state={'enabled':False,'server':''}
        bar=ProxyBar.__new__(ProxyBar)
        bar.app,bar.busy,bar.next=app,False,0.
        bar.lease,bar.button=Mock(),Mock()
        bar.release_failures=bar.misses=0
        bar.owner=bar.guard=bar.lease_tag=None
        bar.rollback_pending=False
        def acquire(port,launch):
            launch('matching-lease-tag')
        bar.lease.acquire.side_effect=acquire
        bar.lease.path.exists.return_value=True
        with patch('system_proxy.read_windows_proxy_state',return_value=state), \
                patch('system_proxy._start_guard',return_value=object()), \
                patch('system_proxy.verified_owner',side_effect=[42,42]) as verify:
            bar.begin('enable',7890,state)
            _,ok,msg=app.events.get(timeout=5)
            self.assertTrue(ok,msg)
            self.assertEqual(verify.call_count,2)
            self.assertEqual(bar.owner,(9090,7890,42))
            bar.done(ok,msg)
        bar.owner=bar.guard=bar.lease_tag=None
        bar.lease.release.side_effect=PermissionError('registry')
        with patch('system_proxy.time.monotonic',return_value=0) as now, \
                patch('system_proxy.read_windows_proxy_state',return_value=state), \
                patch('system_proxy._start_guard',return_value=object()), \
                patch('system_proxy.verified_owner',side_effect=[42,Problem('change')]):
            bar.begin('enable',7890,state)
            _,ok,msg=app.events.get(timeout=5)
            self.assertFalse(ok)
            bar.done(ok,msg)
            self.assertIsNone(bar.owner)
            self.assertTrue(bar.rollback_pending)
            bar.begin=Mock()
            now.return_value=5; bar.refresh()
            bar.begin.assert_not_called()
            now.return_value=16; bar.refresh()
            bar.begin.assert_called_once_with('release',7890,state)

    def test_local_recovery_does_not_overstate_token_save_or_ignore_cooldown(self):
        import queue, threading
        from local_provider import Recovery
        from monitor import ProbeUnavailable
        with tempfile.TemporaryDirectory() as folder, \
                patch('local_provider.data_dir',return_value=Path(folder)), \
                patch('local_provider.resolve') as resolve, \
                patch('local_provider.reconnect',return_value=3) as load, \
                patch('local_provider.setup.write_atomic',side_effect=OSError('write')):
            app=SimpleNamespace(s=Settings(),generation=7,app_routes=SimpleNamespace(writing=False),
                busy=False,config_read_failed=False,connection_stale=False,override_cancel=None,data={'n':{}},
                _restore_blocked=lambda:False,switch_lock=threading.Lock(),closing=False,
                display=Mock(),launch=Mock(),events=queue.Queue())
            provider=Recovery(app,Mock())
            provider.check(approved=resolve.return_value)
            provider.done(*app.events.get(timeout=3)[1:])
            self.assertFalse(provider.token)
            self.assertIn('未保存',app.display.call_args.args[0])
            self.assertNotIn('已启用自动',app.display.call_args.args[0])
            app.launch.assert_called_once_with('refresh')
            load.side_effect=ProbeUnavailable('wait',301)
            provider.check(approved=resolve.return_value)
            provider.done(*app.events.get(timeout=3)[1:])
            self.assertIn('301',app.display.call_args.args[0])
            provider.check(approved=resolve.return_value)
            self.assertFalse(provider.busy)
            self.assertEqual(load.call_count,2)


class DesktopBehavior(unittest.TestCase):
    def test_no_accidentally_shadowed_widget_methods(self):
        for path in ('main.py','overview.py','all_nodes.py','standalone/desktop.py','ui_kit.py'):
            root=ast.parse((Path(__file__).parent/path).read_text('utf-8-sig'))
            for obj in root.body:
                if isinstance(obj,ast.ClassDef):
                    methods = [m.name for m in obj.body if isinstance(m,ast.FunctionDef) and not m.decorator_list]
                    self.assertEqual(len(set(methods)),len(methods), (path,obj.name))

    def test_classic_star_retains_profile_id_without_label_or_secret(self):
        from all_nodes import favorite_scope
        from subscription_summary import Subscriptions, Subscription
        app = SimpleNamespace(independent=False, s=Settings(), data={'X':{}},
                              _home_subscription=Subscription(), _subscription_identity=None)
        self.assertIsNone(favorite_scope(app, 'loading', 'X'))
        def profile(n, label):
            app._home_subscription = Subscriptions(current=SimpleNamespace(identity=n, name=label))
            app._subscription_identity = n
            return star_key(favorite_scope(app,label,'X'),'X')
        ref = profile(123,'机场 A')
        self.assertEqual(profile(123,'新名称'), ref)
        self.assertNotEqual(profile(124,'机场 A'),ref)
        app._home_subscription = Subscriptions()
        self.assertIsNone(favorite_scope(app,'FlClash','X'))
        app._subscription_identity=None
        app.s = Settings(api='http://127.0.0.1:9090')
        self.assertIsNone(favorite_scope(app,'unconfirmed','X'))
        app.s = Settings(api='http://controller.invalid:9080')
        self.assertIsNotNone(favorite_scope(app,'remote','X'))

    def test_grid_does_not_redirect_repeat_keys_to_headers_or_hidden_nodes(self):
        from inventory_grid import CardBrowser
        group, disappeared = (1,None), (2,'A')
        grid=SimpleNamespace(rows=[(0,38,())],_positions={group:(0,0)},cursor_token=disappeared,
                             _layout_key=(1200,110),local=True,command=Mock(),_visible=lambda t:False)
        for token in (disappeared,group,None):
            grid.cursor_token=token
            for key in ('space','Return','f'):
                CardBrowser._key(grid,SimpleNamespace(keysym=key,state=0))
        grid.command.assert_not_called()
        grid._visible=lambda t:True
        grid.cursor_token=group
        CardBrowser._key(grid, SimpleNamespace(keysym='space',state=0))
        grid.command.assert_called_once_with('toggle',group)

    def test_clicking_star_halo_cannot_switch_even_when_tk_reports_previous_column(self):
        from all_nodes import AllNodes
        nodes = AllNodes.__new__(AllNodes)
        nodes.app = SimpleNamespace()
        nodes.cards = SimpleNamespace(single=True)
        nodes.table = Mock()
        nodes.table.identify_column.return_value='#5'
        nodes.table.winfo_width.return_value=400
        nodes.table.bbox.return_value=(351,20,48,35)
        nodes.table.identify_row.return_value='row'
        nodes.lookup={'row':(1,'server')}
        nodes._id_context=()
        nodes.star, nodes.switch, nodes.local = Mock(),Mock(),False
        for x in (346,349,350,351,352,354,378,398,399,400):
            e=SimpleNamespace(x=x,y=35)
            nodes.click(e)
            nodes.release(e)
            nodes.activate(e)
        nodes.switch.assert_not_called()
        self.assertEqual(nodes.star.call_count,5)
        e=SimpleNamespace(x=200,y=35)
        nodes.click(e)
        nodes.release(e)
        nodes.switch.assert_called_once_with((1,'server'))

    def test_relayout_and_partially_hidden_labels_are_inert(self):
        from inventory_grid import CardBrowser
        token = (1,'alpha')
        grid = SimpleNamespace(_layout_key=(310,100), scale=1, local=False, targets={token:(0,0,300,84)},
                               winfo_width=lambda:310,winfo_height=lambda:100,canvasy=lambda y:y+35)
        self.assertFalse(CardBrowser._visible(grid,token))
        grid.canvasy=lambda y:y
        self.assertTrue(CardBrowser._visible(grid,token))
        for x,y in ((-1,18),(60,-1),(310,10),(60,100)):
            self.assertIsNone(CardBrowser._hit(grid,SimpleNamespace(x=x,y=y)))
        inside=SimpleNamespace(x=60,y=18)
        self.assertEqual(CardBrowser._hit(grid,inside),(token,'body'))
        grid.winfo_width=lambda:309
        self.assertIsNone(CardBrowser._hit(grid,inside))
        self.assertFalse(CardBrowser._visible(grid,token))

    def test_upgrade_helper_failure_keeps_the_event_loop_and_tray_alive(self):
        import main
        app=object.__new__(main.App)
        app.closing=app.downloading_update=app.config_read_failed=False
        app.override_cancel=None
        app.root,app.tray,app.invalidate=Mock(),Mock(),Mock()
        app._has_inventory_draft=app._has_domain_draft=lambda:False
        app._commit_before_leaving=lambda:True
        app._remember_node_choices=Mock()
        app._upgrade_status_path=Path('unused')
        helper=Mock(side_effect=OSError('simulated launch failure'))
        with patch('main.write_upgrade_status') as status, self.assertRaises(OSError):
            app._queue_upgrade('v-sample',helper)
        self.assertEqual([c.args[1] for c in status.call_args_list],['waiting','failed'])
        self.assertFalse(app.closing)
        self.assertIsNone(app._pending_upgrade)
        app.root.destroy.assert_not_called()
        app.tray.stop.assert_not_called()
        app.invalidate.assert_not_called()

    def test_drafts_block_unattended_upgrade_mode_switch_and_exit(self):
        import main
        app=object.__new__(main.App)
        app.root, app.inventory, app.display, app.select_page = Mock(), Mock(), Mock(), Mock()
        app.closing = app.downloading_update = False
        app.inventory.dirty,app.inventory.index=True,7
        self.assertIn('勾选',app._change_blocked())
        with patch('main.messagebox') as box, patch.object(app, '_choose_mode_drafts', return_value='return') as choose:
            box.askyesno.return_value = False
            app.request_installer_exit()
            app.switch_client_mode()
            choose.assert_called_once_with(('全部节点',))
            box.askyesno.assert_not_called()
            self.assertFalse(app.exit_app())
            box.askyesno.assert_called_once()
            self.assertFalse(app.exit_app(change_mode=True))
            self.assertTrue(app.inventory.dirty)
            app.select_page.assert_called_with(7)
            app.inventory.dirty=False
            app.downloading_update=True
            self.assertFalse(app.exit_app())
            self.assertIn('下载更新', app.display.call_args.args[0])
        self.assertFalse(app.closing)

    def test_accent_contrast_and_base_palettes(self):
        def light(hex_color):
            channels=[int(hex_color[i:i+2],16)/255 for i in (1,3,5)]
            linear=[v/12.92 if v<=.04045 else ((v+.055)/1.055)**2.4 for v in channels]
            return .05+sum(a*b for a,b in zip(linear,(.2126,.7152,.0722)))
        for base in THEMES.values():
            original=base.copy()
            for name in ACCENTS:
                p=palette_for(base,name)
                for fg,bg in [('primary_fg','primary'),('primary_fg','primary_hover'),
                              ('on_primary_container','primary_container'),
                              ('on_primary_container','card'),('on_primary_container','card_alt'),
                              ('on_primary_container','input_bg'),('tree_fg','card')
                              if 'tree_fg' in p else ('text','active_card')]:
                    a,b=light(p[fg]),light(p[bg])
                    self.assertGreaterEqual(max(a,b)/min(a,b),4.5,(base['name'],name,fg,bg))
            self.assertEqual(original,base)

    def test_table_sizing_with_real_tk_fonts_and_narrow_windows(self):
        import tkinter as tk
        from tkinter import ttk
        from ui_kit import NodeTableLayout
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        # Tk's display scale can be shared across interpreters on Windows.
        initial = root.tk.call('tk', 'scaling')
        self.addCleanup(root.tk.call, 'tk', 'scaling', initial)
        for scale in (1, 1.25, 1.5, 2):
            root.tk.call('tk', 'scaling', scale * 96 / 72)
            for inventory in (False, True):
                keys = (('node','source','region','delay','state','star') if inventory else
                        ('name','region','quality','delay','active'))
                t = ttk.Treeview(root, columns=keys, show='tree headings' if inventory else 'headings')
                layout = NodeTableLayout(t, lambda:THEMES['dark'], inventory=inventory, local=inventory)
                cols = ('#0', *keys) if inventory else keys
                for available, single in ((708,False), (1080,False), (708,True), (708,False)):
                    layout.fit(available, single=single)
                    widths = {k:t.column(k, 'width') for k in cols}
                    with self.subTest(scale=scale, columns=keys, width=available, single=single):
                        self.assertLessEqual(sum(widths.values()), available, widths)
                        delay = ('≈ ' if inventory else '参考 ')+'12345 ms'
                        self.assertGreaterEqual(widths['delay'], layout.text.measure(delay)+6)
                        if inventory:
                            self.assertGreaterEqual(widths['star'], layout.small.measure('收藏')+16)
                            self.assertEqual(widths['source']==0, single)
                            self.assertEqual(t.column('star','id'), 'star')
                        if available > 1000:
                            self.assertGreater(widths['region'],0)
                t.destroy()

    def test_grid_keeps_equal_cell_width_for_partial_last_rows(self):
        entry = lambda n:Entry((1,n),'a','b','c',None,'',True,False,False)
        for compact in (True,False):
            for w in (340,472,740,1054,1930):
                layout,total=positions(((entry(None),tuple(map(entry,range(219)))),),w,compact)
                nodes=[(e,l,r) for _,_,row in layout[1:] for e,l,r in row]
                self.assertEqual(len(nodes),219)
                self.assertTrue(all(0<=l<r<=w for _,l,r in nodes))
                self.assertEqual(len({round(r-l,2) for _,l,r in nodes}),1)
                self.assertGreater(total,layout[-1][1])


class LocalCounters(unittest.TestCase):
    def test_no_remote_requests_no_individual_data_and_capped_reads(self):
        remote=Controller(Settings(api='http://example.invalid:9090'))
        with patch.object(remote,'request') as call:
            self.assertIsNone(remote.connection_totals())
            call.assert_not_called()
        api=Controller(Settings(api='http://127.0.0.1:1234'))
        valid={'connections':[{'metadata':{'host':'private.invalid'}}],'uploadTotal':21,'downloadTotal':65}
        for payload,result in ((valid,(65,21,1)), ({**valid,'uploadTotal':True},None),
               ({**valid,'downloadTotal':-2},None),({'connections':[]},None),
               ({**valid,'connections':[{}]*4097},None),({**valid,'connections':None,'memory':0},(65,21,0))):
            with patch.object(api,'request') as call:
                call.return_value.__enter__.return_value.iter_content.return_value = [json.dumps(payload).encode()]
                self.assertEqual(api.connection_totals(),result)
        with patch.object(api,'request') as call:
            call.return_value.__enter__.return_value.iter_content.return_value = [b'0'*2097153]
            self.assertIsNone(api.connection_totals())

    def test_gaps_restart_and_zero_have_distinct_meanings(self):
        s=Samples()
        s.append(1,(750,1250,3))
        self.assertIsNone(s.reading.rates)
        s.append(3,(2798,1250,0))
        self.assertEqual(s.reading.rates,(1024.,0.))
        self.assertEqual(size(1024),'1.0 KiB')
        s.append(5,(0,4,2))
        self.assertIsNone(s.reading.rates)
        self.assertIn('重置',s.reading.note)
        s.append(7,(0,4,0))
        self.assertEqual(s.reading.rates,(0.,0.))
        s.append(27,(10,5,1))
        self.assertFalse(s.reading.trail)
        s.append(29,None)
        self.assertIsNone(s.reading.totals)
        for t in range(30,190,2):
            s.append(t,(t,2*t,1))
        self.assertLessEqual(len(s.reading.trail),31)
        self.assertEqual(curve(700,62,s.reading.trail,'#123456','#abcdef','#909090',2).size,(700,62))

    def test_old_counter_result_cannot_repopulate_new_session_or_hidden_page(self):
        surface=SimpleNamespace(winfo_viewable=lambda:True,traffic_mode='off',traffic=None,_schedule_paint=Mock())
        app=SimpleNamespace(active_page=5,home=SimpleNamespace(surface=surface),
                            views=SimpleNamespace(values={'traffic':'off'}),data={'a':{}},generation=1,
                            s=Settings(api='http://127.0.0.1:8021'),independent=False,
                            config_read_failed=False,connection_stale=False,runtime_busy=False)
        meter=Meter()
        with patch('traffic_panel.threading.Thread') as start:
            meter.poll(app)
            start.assert_not_called()
            app.views.values['traffic']='rates'
            meter.poll(app)
            token=meter.token
            self.assertEqual(start.call_count,1)
            app.generation+=1
            meter.out.put((token,time.monotonic(),(900,300,8)))
            meter.poll(app)
            self.assertIsNone(surface.traffic.totals)
            meter.out.put((meter.token,time.monotonic(),(90,40,1)))
            meter.poll(app)
            self.assertEqual(surface.traffic.totals,(90,40,1))
            stale = meter.token
            meter.stop(app)
            self.assertIsNone(surface.traffic.totals)
            meter.out.put((stale,time.monotonic(),(180,80,2)))
            meter.poll(app)
            self.assertIsNone(surface.traffic.totals)
            meter.out.put((meter.token,time.monotonic(),(300,140,1)))
            meter.poll(app)
            self.assertIsNone(surface.traffic.rates)
            self.assertEqual(surface.traffic.totals,(300,140,1))
            app.active_page=0
            meter.poll(app)
            self.assertIsNone(surface.traffic.totals)
            self.assertIsNone(meter.context)
            self.assertEqual(start.call_count,1)

class CatalogTests(unittest.TestCase):
    def test_different_services_cannot_inherit_failures_and_own_result_wins(self):
        from catalog_probe import CatalogProbe
        app=SimpleNamespace(s=Settings(api='http://127.0.0.1:8888',group='Google'),
                            data={'A':{'id':'one'}},quality_signature='provider-1',values={},connection_stale=False)
        pane=SimpleNamespace(app=app)
        probe=CatalogProbe(pane)
        probe.labels(app)
        until=time.monotonic()+600
        probe.samples['A','Other']=(until,0,'failed','one')
        self.assertFalse(probe.labels(app))
        probe.samples['A','Other']=(until,91,'success','one')
        self.assertEqual(probe.labels(app)['A'],(91,'Other','success'))
        self.assertEqual(probe.reference_reader(app)('Google', 'A'), 91)
        app.values={'A':240}
        self.assertNotIn('A',probe.labels(app))
        probe.samples['A','Google']=(until,0,'timeout','one')
        self.assertEqual(probe.labels(app)['A'],(0,'Google','timeout'))
        self.assertIsNone(probe.reference_reader(app)('Google', 'A'))
        self.assertEqual(probe.reference_reader(app)('Other', 'A'), 91)
        app.data['A']['id']='two'
        self.assertFalse(probe.labels(app))
        self.assertFalse(probe.samples)
        probe.samples['A','Google']=(until,54,'success','two')
        app.quality_signature='provider-2'
        self.assertFalse(probe.labels(app))

    def test_newer_own_poll_retires_only_that_nodes_manual_sample(self):
        from catalog_probe import CatalogProbe
        from monitor import GroupCheckResult, reconcile_group_measurements, REFERENCE_LIFETIME
        group = 'Google'
        data = {group:{'type':'Selector', 'now':'A', 'all':['A','B']},
                'A':{'id':'one','type':'Vless'},'B':{'id':'two','type':'Vless'}}
        app = SimpleNamespace(s=Settings(group=group), data=data, quality_signature='stable',
                              values={}, route_results={}, connection_stale=False)
        probe = CatalogProbe(SimpleNamespace(app=app))
        probe.labels(app)
        until = time.monotonic() + REFERENCE_LIFETIME
        probe.samples['A',group] = (until,17,'success','one')
        probe.samples['B',group] = (until,99,'success','two')
        with patch('monitor.time.monotonic', return_value=until-REFERENCE_LIFETIME+15):
            poll = GroupCheckResult(group,'A',{'A':None},None,'')
            app.route_results = reconcile_group_measurements(data, {}, {group:poll})
        app.values = {'A':None}
        self.assertEqual(probe.labels(app), {'B':(99,group,'success')})
        self.assertIsNone(probe.reference_reader(app)('Other','A'))
        self.assertEqual(app.values, {'A':None})
        self.assertEqual(Entry((1,'a'), 'a','s','jp',99,'',True,False,False,
                               probe='manual-success').display_meter, '手测 99 ms')

    def test_filter_does_not_widen_protected_groups_or_include_direct(self):
        from catalog_probe import targets
        from dataclasses import replace
        s=Settings()
        labels=['A','B','DIRECT','ghost']
        for slot in ('claude','muse','google','codex'):
            name=s.route_bindings[slot]
            data={name:{'type':'Selector','all':labels[:3],'now':'A'},
                  'A':{'type':'Http'}, 'B':{'type':'Http'}, 'DIRECT':{'type':'Direct'}}
            focus=replace(s,group=name)
            result,protect=targets(focus,data,labels)
            if slot in ('claude','muse'):
                self.assertTrue(protect)
                self.assertEqual(result,{'A'})
                self.assertFalse(targets(focus,data,['B'])[0])
            else:
                self.assertEqual(result,{'A','B'})
                self.assertEqual(targets(focus,data,['B'])[0],{'B'})

    def test_protected_routes_recheck_cooldown_and_exit_on_both_reads(self):
        import queue, threading
        from dataclasses import replace
        from catalog_probe import Job,worker,CatalogProbe
        from quality import subscription_signature,ProbeResult
        for slot in ('claude','muse'):
            g=Settings().route_bindings[slot]
            data={g:{'type':'Selector','all':['A','B'],'now':'A'},'A':{'type':'Http'},'B':{'type':'Http'}}
            changed={**data,g:dict(data[g],now='B')}
            replaced={**data,'A':{'type':'Http','id':'replacement'}}
            s=Settings(group=g)
            cooled=replace(s,route_cooldowns={slot:time.time()+500})
            app=SimpleNamespace(s=cooled,data=data,config_read_failed=False,connection_stale=False,
                                busy=False,_restore_blocked=lambda:False,diagnostic_waiting=False,
                                runtime_loading=False,monitor_retry_at=0,group_retry_until={},route_for_group=lambda _:slot)
            pane=SimpleNamespace(app=app,local=False,dirty=False,tell=Mock(),refresh=Mock())
            with patch('catalog_probe.threading.Thread') as launch:
                CatalogProbe(pane).press()
                launch.assert_not_called()
                self.assertIn('冷却',pane.tell.call_args.args[0])
            signature=subscription_signature(data,s.route_bindings)
            for settings, snapshots, calls, status in (
                    (cooled,[data,data],0,'outdated'), (s,[changed],0,'outdated'),
                    (s,[replaced],0,'outdated'), (s,[data,changed],1,'outdated'),
                    (s,[data,replaced],1,'outdated'), (s,[data,data],1,'finished')):
                with patch('monitor.Controller') as factory:
                    api=factory.return_value
                    api.s=settings
                    api.proxies.side_effect=snapshots
                    api.delay_result.return_value=ProbeResult('success',15,'node',s.url)
                    events=queue.SimpleQueue()
                    worker(events,Job(1,signature,g,slot,frozenset(('A',)),threading.Event()),
                           settings,data,threading.Event())
                    api.group_delay.assert_not_called()
                    self.assertEqual(api.delay_result.call_count,calls)
                    if calls:
                        self.assertEqual(api.delay_result.call_args.args[0],'A')
                    replies=[]
                    while not events.empty():
                        replies.append(events.get_nowait())
                    self.assertEqual(replies[-2][2],status)
                    if status=='outdated':
                        self.assertEqual(replies[-2][3],{})

    def test_final_snapshot_failure_preserves_retry_after_without_unsafe_partial_data(self):
        from monitor import ProbeUnavailable
        from quality import subscription_signature, probe_shard
        s=Settings(group='G')
        data={'G':{'type':'Selector','all':['A','B'],'now':'A'}, 'A':{'type':'Http'},'B':{'type':'Http'}}
        for last in (OSError(),{**data,'A':{'type':'Vless'}},ProbeUnavailable('read',400)):
            api=Mock(s=s)
            api.proxies.side_effect=[data,last]
            api.group_delay.return_value={'A':43}
            api.delay_result.side_effect=ProbeUnavailable('limited',307)
            with self.assertRaises(ProbeUnavailable) as caught:
                probe_shard(s,[('google','G')],data,lambda:True,lambda _:api,
                             expected_signature=subscription_signature(data,s.route_bindings))
            self.assertEqual(caught.exception.retry_after,400 if isinstance(last,ProbeUnavailable) else 307)
            self.assertFalse(caught.exception.partial_results)

    def test_cancellation_bounds_rolling_requests_and_does_not_change_threshold(self):
        import threading
        from quality import probe_shard,ProbeResult
        s=Settings(group='G',threshold=120000)
        names=[str(i) for i in range(48)]
        data={n:{'type':'Http'} for n in names}
        data['G']={'type':'Selector','all':names,'now':'0'}
        api=Mock(s=s)
        stop=threading.Event()
        barrier=threading.Barrier(8,action=stop.set)
        def pending(node,url,timeout_ms):
            self.assertEqual(timeout_ms,8000)
            barrier.wait(timeout=4)
            return ProbeResult('success',20,'node',s.url)
        api.delay_result.side_effect=pending
        results=probe_shard(s,[('google','G')],data,lambda:not stop.is_set(),lambda _:api,
                            only_nodes=frozenset(names))
        self.assertFalse(results)
        self.assertEqual(api.delay_result.call_count,8)
        self.assertEqual(api.s.threshold,120000)
        api.group_delay.assert_not_called()

    def test_sample_expiry_and_identical_layout_subscription_replacement(self):
        import main,threading
        from catalog_probe import CatalogProbe,Job
        from quality import ProbeResult
        app=object.__new__(main.App)
        app.s=Settings(group='G')
        app.active_page,app.generation,app._probe_epoch=7,8,2
        app.data={'one':{'id':'original'}}
        app._subscription_identity=123
        app.quality_signature='stable'
        app.connection_stale=app.closing=False
        app.values={}
        app.group_retry_until={}
        app.quality_store=Mock()
        app._quality_retry=('resume',)
        pane=SimpleNamespace(app=app,index=7,measure_btn=Mock(),measure_caption=lambda:'测速',
                             refresh=Mock(),queue=Mock(),job=None)
        probe=pane.probe=CatalogProbe(pane)
        app.inventory=pane
        def begin():
            probe.job=Job(8,'stable','G','google',frozenset({'one'}),threading.Event(),
                          probe.context_of(app),(('one',app.data['one'].get('id')),))
        sample=ProbeResult('success',30,'node','http://check.invalid')
        begin()
        probe.finish(probe.job,'finished',{'one':sample})
        self.assertTrue(probe.labels(app))
        due=probe.expires
        with patch('catalog_probe.time.monotonic',return_value=due+1):
            probe.expire(due+1)
            pane.queue.assert_called_once()
            self.assertFalse(probe.labels(app))
        begin()
        app.data['one']['id']='new'
        probe.finish(probe.job,'finished',{'one':sample})
        self.assertFalse(probe.samples)
        app.data['one'].clear()
        begin()
        old=(app.s.api,hash(app.s.secret),app._probe_epoch,123)
        app._subscription_identity=124
        app._new_probe_session()
        probe.finish(probe.job,'finished',{'one':sample})
        self.assertFalse(probe.samples)
        app._accept_quality_batch('stable',{('google','one'):sample},1,1,sample.url,'',(),session=old)
        app.quality_store.record.assert_not_called()
        self.assertIsNone(app._quality_retry)
        plan=(('a',(('google','G'),)), ('b',(('codex','C'),)))
        app.accept(('quality_result',5,'stable',{},0,2,'a','429',plan,307,(),old))
        self.assertNotIn('G',app.group_retry_until)
        self.assertNotIn('C',app.group_retry_until)
        with patch.object(app, '_quality_plan', return_value=plan), patch.object(app, '_quality_groups', return_value=()):
            app._quality_backoff(app._quality_session(), plan, 0, 307, generation=app.generation)
        self.assertGreater(app.group_retry_until['G'],time.monotonic()+300)
        self.assertNotIn('C',app.group_retry_until)

    def test_cancel_throttle_and_stale_completion_cannot_overwrite(self):
        from catalog_probe import CatalogProbe, Job
        import threading
        app=SimpleNamespace(active_page=7,closing=False,quality_signature='new',generation=2,
                            connection_stale=False,group_retry_until={})
        pane=SimpleNamespace(app=app,measure_btn=Mock(),measure_caption=lambda:'测速',index=7,refresh=Mock())
        probe=CatalogProbe(pane)
        job=Job(2,'new','group','google',frozenset({'one'}),threading.Event())
        probe.job=job
        probe.finish(job,'throttled',64)
        self.assertGreater(app.group_retry_until['group'],time.monotonic()+60)
        probe.job=job
        job.stop.set()
        probe.finish(job,'finished',{'one':Mock()})
        self.assertFalse(probe.samples)
        self.assertIn('取消',pane.refresh.call_args.kwargs['message'])
        probe.job=job
        app.generation+=1
        probe.finish(job,'finished',{'one':Mock()})
        self.assertIn('丢弃',pane.refresh.call_args.kwargs['message'])
        self.assertFalse(probe.samples)


class RuleReplayTests(unittest.TestCase):
    def test_failed_write_unknown_read_and_new_source_preserve_the_right_draft(self):
        import tkinter as tk
        from types import SimpleNamespace as NS
        from unittest.mock import Mock
        import app_routes_ui as editor
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(root.destroy)
        p = editor.AppRoutesPane.__new__(editor.AppRoutesPane)
        settings = NS(api='local', secret='')
        p.app = NS(s=settings, independent=False)
        p.source = editor.ControllerSource.capture(p.app)
        p._scope = (False, 'endpoint', 1)
        p._drafts, p._conflicts = {}, {}
        p.ticket, p.expanded, p.edited = 2, True, True
        p.writing = p.loading = False
        p.issue = ''
        p.previous = None
        p.name_var = p.name = tk.StringVar(root, 'demo.exe')
        p.last_name = 'demo.exe'
        p.channel = tk.StringVar(root, editor.LABELS['claude'])
        p.priority = tk.StringVar(root, editor.FIRST)
        p._rows, p._lock, p.summary, p.forget_connections, p.pick = (Mock() for _ in range(5))
        rule = NS(name='demo.exe', channel='google', first=False)
        base = p.state = NS(controller='endpoint', profile=(1,), installed=True, saved=NS(rules=(rule,)))
        p.accept(2, settings, base, '', (), '保存失败')
        self.assertTrue(p.edited)
        self.assertIn('保留', p.summary.configure.call_args.kwargs['text'])
        p.accept(2, settings, None, '暂不可读', (), '')
        self.assertTrue(p.edited)
        p.accept(2, settings, NS(controller='endpoint', profile=(2,), installed=True, saved=base.saved), '', (), '')
        self.assertFalse(p.edited)
        self.assertTrue(p.has_draft)
        p.accept(2, settings, base, '', (), '')
        self.assertEqual((p.channel.get(), p.priority.get()), (editor.LABELS['claude'], editor.FIRST))
        rule.channel, rule.first = 'claude', True
        p.accept(2, settings, base, '', (), '已核对')
        self.assertFalse(p.has_draft)

    def test_rule_diff_replays_only_changed_fields_and_isolates_a_conflict(self):
        from app_routes_ui import _RuleEdit
        change = _RuleEdit('demo.exe', ('google', False), ((0, 'claude'),))
        self.assertEqual(change.replay(('google', True)), ('claude', True))
        self.assertIsNone(change.replay(('codex', False)))

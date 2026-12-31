"""One inventory for loaded FlClash members and the independent encrypted library."""
import time
from catalog_probe import CatalogProbe
from classic_multisub import hydration_status, retry_hydration
import tkinter as tk
from tkinter import ttk
from collections import defaultdict

from functools import lru_cache
from tkinter import messagebox
from desk_preferences import CHOICES, capture, restore, star_key as _star_key
from inventory_grid import Entry, CardBrowser
from standalone.sources import Problem
from standalone.source_groups import display as display_sources, SourceGroups
from ui_kit import SegmentedControl, wheel_units, NodeTableLayout
from monitor import (members, region, region_details, region_label, region_query, match_node, group_policy,
                     route_group_options, local_controller_port, _proxy_node, _pool_areas,
                     nested_leaf_owners, nested_node)
from ui_kit import CardFrame, FONT_TITLE, FONT_SM, FONT_BOLD, PillButton, NavRailItem


from exit_regions import Scan, local_reader
from subscription_summary import catalog_others, profile_label
star_key = lru_cache(maxsize=8192)(_star_key)


def favorite_scope(app, key, name):
    if app.independent:
        return key
    summary = getattr(app, '_home_subscription', None)
    profile = getattr(summary, 'current', None)
    identity = getattr(profile, 'identity', None)
    if identity is None:
        if (not hasattr(summary, 'current') or getattr(app, '_subscription_identity', None) is not None
                or local_controller_port(app.s.api)):
            # A first read or a temporary database lock is not a separate subscription.
            return None
        # Standalone controllers without a FlClash profile use the endpoint and
        # a provider fingerprint. Never store their display caption or secret.
        identity = ('controller', app.s.api, getattr(app, 'quality_signature', ''))
    return ('classic', identity, app.data.get(name, {}).get('provider-name') or 'default')


def favorite_identity(app, token, view=None):
    """Use the same saved identity for a live alias and its inventory row."""
    if view is not None:
        token = view.aliases.get(token, token)
    scope = favorite_scope(app, *token)
    if scope is None:
        return None
    identity = star_key(scope, token[1])
    if view is not None and token in view.hosted:
        for member in view.members(token):
            saved = star_key(*member)
            if saved in app.views.stars:
                return saved
    return identity


def node_stamp(data, name):
    meta = data.get(name, {})
    return tuple(meta.get(k) for k in ('id','type','provider-name','rw-source','rw-original'))


def origin(app, name):
    meta = app.data.get(name, {})
    if meta.get('rw-source'):
        raw = meta['rw-source']
        if app.independent:
            # Provider numbers are unique while a source exists, even after an inline rename.
            from standalone.poolset import source_label
            tag = raw.rpartition(' · ')[2]
            return next((source_label(p) for p in app.backend.sources.items if str(p['number']) == tag), raw)
        return raw
    if app.independent:
        from standalone.poolset import source_label
        p = app.backend.sources.active
        return source_label(p) if p else '本机订阅'
    return _classic_origin(app, meta.get('provider-name'))


def _classic_origin(app, provider):
    if provider and provider != 'default':
        return provider if '://' not in provider and len(provider) <= 80 else '外部来源'
    current = getattr(getattr(app, '_home_subscription', None), 'current', None)
    return current.name if current else 'FlClash · 当前配置'


def classic_sources(app):
    """Group the full live catalog before filtering. Provider identities stay on the nodes."""
    providers = defaultdict(list)
    for name, meta in app.data.items():
        if _proxy_node(app.data, name):
            providers[meta.get('provider-name') or 'default'].append(name)
    profile = providers.pop('default', [])
    singles = [names[0] for names in providers.values() if len(names) == 1]
    groups, choices, used = [], [], set()

    def add(label, names, kind, option=None):
        # The profile, providers and the aggregate can have the same display name.
        key = label
        index = 1
        while key in used:
            index += 1
            key = f'{label} ({index})'
        used.add(key)
        groups.append((key, f'{key} · {kind}', names))
        if option is None:
            option = kind
        choices.append(f'{key} · {option}' if option else key)

    if profile:
        add(_classic_origin(app, 'default'), profile, '配置节点')
    for provider, names in providers.items():
        if len(names) == 1 and len(singles) >= 2:
            continue
        # Keep the generic picker label for controllers exposing only one external source.
        sole = not profile and len(providers) == 1
        add(_classic_origin(app, provider), names, '附加订阅' if len(names) >= 2 else '附加节点源',
            '附加节点源' if sole else None)
    if len(singles) >= 2:
        add('自建附加节点', singles, '本地附加源', '')
    return groups, tuple(choices)


def source_titles(app):
    """Display captions only. Keep the full provider labels for all lookups."""
    if not app.independent:
        return {}
    from standalone.poolset import source_captions
    store = app.backend.sources
    return source_captions(store.items, display_sources(store))


def node_source_titles(app, names):
    titles = source_titles(app)
    result = {}
    for name in names:
        if app.data.get(name, {}).get('rw-source'):
            raw = origin(app, name)
            result[name] = titles.get(raw, raw)
    return result


def profile_lines(summary, mounts=None, status=None):
    active = getattr(summary, 'current', None)
    lines = ['当前配置 · ' + profile_label(active)] if active else ['当前配置待确认']
    # A named runtime provider need not be a profile of the same name.
    # Only the active profile's managed marker can identify attached profiles.
    attached = (mounts.extra_profile_ids if active and mounts and mounts.managed
                and mounts.current_profile_id == active.identity else ())
    if active and status and status.sources and status.profile_id == active.identity:
        attached = tuple(s.profile_id for s in status.sources if s.profile_id is not None)
    lines.extend(('已挂载 · ' if p.identity in attached else '其他配置 · ') + profile_label(p)
                 for p in catalog_others(summary))
    if getattr(summary, 'truncated', False):
        lines.append('仅显示部分配置')
    return tuple(lines)


class AllNodes:
    def __init__(self, app):
        self.app = app
        self.index = len(app.pages)
        self.local = app.independent
        self.stamp = None
        self.dirty = False
        self.lookup = {}
        self.opened = {}
        self.search_open = {}
        self.job = None
        self.probe = CatalogProbe(self)
        self.geo = Scan(self, app.views.path.parent)
        self._notice = ''
        self._note_until = 0.
        nav = NavRailItem(app.rail, 'library', '全部节点', command=lambda:app.select_page(self.index))
        nav.pack(fill='x',before=app.nav_items[4])
        app.nav_items.append(nav)
        app._themed_widgets.append(nav)
        page = tk.Frame(getattr(app, "_page_body", app.page_host), bd=0)
        app._bg_frames.append(page)
        app.pages.append(page)
        card = CardFrame(page,padx=16,pady=14)
        card.pack(fill='both',expand=True)
        app._themed_widgets.append(card)
        body = card.body
        def row():
            f = tk.Frame(body,bd=0)
            f.pack(fill='x',pady=(0,8))
            app._card_frames.append(f)
            return f
        def label(parent, text, *, title=False):
            w = tk.Label(parent,text=text,font=FONT_TITLE if title else FONT_SM,anchor='w')
            (app._text_labels if title else app._muted_labels).append(w)
            return w
        def button(parent, text, command, primary=False):
            b = PillButton(parent,text=text,command=command,variant='primary' if primary else 'tonal',
                           padx=10,pady=5)
            b.pack(side='right',padx=(5,0))
            app._themed_widgets.append(b)
            return b
        def combo(parent, values, size, handler):
            box = ttk.Combobox(parent, values=values, state='readonly', width=size, font=FONT_SM)
            box.bind('<<ComboboxSelected>>',handler)
            box.bind('<MouseWheel>',lambda _:'break')
            box.pack(side='left',padx=(0,6))
            if values:
                box.current(0)
            return box

        self.scope = 'all'
        self.groups, self.shown = [], []
        self._classic_choices, self._leaf_owners = (), {}
        self.live, self.tokens = {}, {}
        self.ids, self.skip, self.baseline_skip = [], {}, {}
        self.plan_open = False
        self._tree_view = self._pending_click = None
        self._id_context = None
        self._plan_group = ''
        self._preselect_stamp = None
        self._plan_groups = ()
        self._preferred_token = None
        self._last_filters = None
        self._view_filters = {}
        self._filter_count = ''
        self._rendering = False
        head = row()
        self._small = self._tight = False
        self._stats = self._abbr = ''
        label(head,'全部节点',title=True).pack(side='left')
        self.view = SegmentedControl(head, [('cards','卡片'),('list','列表')],
            value=app.views.values['view'],command=lambda value:app.set_view_option('view',value))
        self.view.pack(side='right',padx=(8,0))
        app._themed_widgets.append(self.view)
        if self.local:
            self.plan_button = button(head,'节点方案',self.show_plans)
            self.manage_btn = button(head,'管理订阅',lambda:app.select_page(6))
        else:
            button(head,'刷新',lambda:app.launch('refresh'),True)
            from local_provider import Recovery
            self.manage_btn = button(head,'找回本地节点',lambda:app.file_source.toggle())
            app.file_source = Recovery(app,self.manage_btn)
        self.stats = label(head,'')
        self.stats.pack(side='left',fill='x',expand=True,padx=10)

        if self.local:
            self.plans = row()
            self.plans.pack_forget()
            self.plan_choice = combo(self.plans, (), 13, self.plan_selected)
            self.plan_name = ttk.Entry(self.plans,width=13,font=FONT_SM)
            self.plan_name.pack(side='left',fill='x',expand=True)
            self.plan_name.bind('<Return>',lambda _:self.save_plan())
            button(self.plans,'删除',self.delete_plan)
            self.save_button = button(self.plans,'保存勾选',self.save_plan)
            button(self.plans,'载入',self.load_plan,True)
            self._plan_options()
        if not self.local:
            bar = row()
            button(bar, '导入到独立模式', self.repair_sources)
            button(bar, '多订阅设置', lambda: app.select_page(6))
            self.profile_box = combo(bar, (), 24, self.review_profile)
            self.profile_box.pack_configure(fill='x', expand=True)
            self.load_bar = row()
            self.load_button = button(self.load_bar, '补载附加来源', lambda: retry_hydration(app))
            self.load_note = label(self.load_bar, '')
            app._wrap_text(self.load_note)
            self.load_note.pack(side='left', fill='x', expand=True)
            self.load_bar.pack_forget()
        search = self.search = row()
        self.target = combo(search,(),15,self.choose_group)
        if self.local:
            self.priority_open = False
            self.priority_btn = PillButton(search,text='主备来源 ▸',command=self.toggle_priority,
                                           variant='tonal',padx=8,pady=4)
            app._themed_widgets.append(self.priority_btn)
        self.query = tk.StringVar(master=page)
        self.entry = ttk.Entry(search,textvariable=self.query,width=8)
        self.entry.bind('<Escape>', getattr(app, '_escape', lambda e:self.clear_filters()))
        app._watch_value(self.query,self.queue)
        label(search,'搜索').pack(side='left',padx=(2,5))
        button(search,'清空',self.clear_filters)
        self.order = combo(search, ('订阅顺序','延迟优先','按地区','按名称'), 8, self.sort_changed)
        self.order.pack_configure(side='right',padx=(6,0))
        self.order.current(CHOICES['sort'].index(app.views.values['sort']))
        self.entry.pack(side='left',fill='x',expand=True,pady=2)
        if self.local:
            from source_priority import SourcePriorityPanel
            self.source_priority = SourcePriorityPanel(body, app, group=self._route, on_saved=self.render)
        actions = self.actions = row()
        self.scope_seg = SegmentedControl(actions, [('all','全部'), ('on','已选' if self.local else '本组'),
                                                    ('fav','收藏')],value='all',command=self.set_scope)
        self.scope_seg.pack(side='left',padx=(0,6))
        app._themed_widgets.append(self.scope_seg)
        if self.local:
            self.none_btn = button(actions,'取消所示',lambda:self.mark(False))
            self.all_btn = button(actions,'勾选所示',lambda:self.mark(True))
            self.group_btn = button(actions,'归组',self.group_menu)
        self.geo_btn = button(actions,'识别地区',self.geo.press)
        self.source = combo(actions, ('所有来源',), 11, self.filter_changed)
        self.source.pack_configure(fill='x',expand=True)
        self._source_key = None
        self._keys = ()
        self.footer = tk.Frame(body, bd=0)
        self.footer.pack(side='bottom',fill='x',pady=(7,0))
        app._card_frames.append(self.footer)
        if self.local:
            self.apply_btn = button(self.footer,'应用选择',self.apply,True)
            self.undo_btn = button(self.footer,'撤销',self.discard_draft)
        self.measure_btn = button(self.footer,'测速所示',self.probe.press)
        self.measure_btn.pack_configure(side='left',padx=(0,6))
        self.locate_btn = button(self.footer,'定位当前', self.locate)
        self.locate_btn.pack_configure(side='left',padx=(0,6))
        self.hint = label(self.footer,'')
        self.hint.configure(justify='left')
        self.hint.pack(side='left',fill='x',expand=True)
        self.hint.bind('<Configure>',lambda e:self.hint.configure(wraplength=max(155,e.width-6)))
        host = tk.Frame(body,bd=0)
        app._card_frames.append(host)
        host.pack(fill='both',expand=True)
        self.cards = CardBrowser(host,self.local,self.card_action)
        app._themed_widgets.append(self.cards)
        self.table_host = tk.Frame(host,bd=0)
        app._card_frames.append(self.table_host)
        self.table = t = ttk.Treeview(self.table_host,style='Card.Treeview',show='tree headings',selectmode='browse',
                                    columns=('node','source','region','delay','state','star'),height=4)
        for key,title,width,small in (
            ('#0','勾选' if self.local else '',70 if self.local else 38,36),
            ('node','订阅与节点' if self.local else '来源与节点',196,125),
            ('source','来自',137,82),('region','地区',72,54),('delay','延迟',85,62),
            ('state','状态',88,72),('star','收藏',48,42)):
            t.heading(key,text=title,anchor='w')
            t.column(key,width=width,minwidth=small,stretch=key in ('node','source'))
        t.column('star',anchor='center')
        t.heading('star',anchor='center')
        for column, sort in (('node','name'),('source','source'),('delay','delay'),('region','region')):
            t.heading(column, command=lambda key=sort:app.set_view_option('sort',key))
        bar = ttk.Scrollbar(self.table_host,orient='vertical',style='Card.Vertical.TScrollbar',command=t.yview)
        bar.pack(side='right',fill='y')
        horizontal = ttk.Scrollbar(self.table_host,orient='horizontal',style='Card.Horizontal.TScrollbar',command=t.xview)
        def scroll_x(first,last):
            horizontal.set(first,last)
            if float(first) <= 0 and float(last) >= 1:
                if horizontal.winfo_manager():
                    horizontal.pack_forget()
            elif not horizontal.winfo_manager():
                horizontal.pack(side='bottom',fill='x',before=t)
        t.pack(fill='both',expand=True)
        t.configure(yscrollcommand=bar.set,xscrollcommand=scroll_x)
        self.single_source = None
        self._layout = NodeTableLayout(t, lambda: app.palette, inventory=True, local=self.local,
                                       scrollbar=bar, caption=self._row_caption)
        self.paint_rows(app.palette)
        t.bind('<Button-1>',self.click,add='+')
        t.bind('<ButtonRelease-1>',self.release,add='+')
        t.bind('<MouseWheel>', self.table_wheel)
        t.bind('<space>',self.keyboard_toggle)
        t.bind('<Key-f>',self.keyboard_star)
        t.bind('<Double-1>',self.activate)
        t.bind('<Return>',self.activate)
        t.bind('<<TreeviewOpen>>',lambda e:self.expansion(True))
        t.bind('<<TreeviewClose>>',lambda e:self.expansion(False))
        if self.local:
            # A focused Entry or button resolves <Return> before toplevel bindings.
            # Route Ctrl+Enter first so it cannot overwrite a plan, toggle a node or switch a group.
            def bind_apply(widget):
                widget.bind('<Control-Return>', getattr(app, '_primary_shortcut', self.apply_key))
                for child in widget.winfo_children():
                    bind_apply(child)
            bind_apply(body)
            if not hasattr(app, '_primary_shortcut'):
                page.winfo_toplevel().bind('<Control-Return>', self.apply_key, add='+')
        head.bind('<Configure>',self.fit)
        self._set_view()

    def paint_rows(self,palette):
        self.table.tag_configure('section',background=palette['card_alt'],
                                 foreground=palette['muted'],font=FONT_BOLD)
        self.table.tag_configure('current',background=palette['primary_container'],
                                 foreground=palette['on_primary_container'])
        self.table.tag_configure('inactive',foreground=palette['muted'])

    def apply_key(self,event):
        if (self.app.active_page == self.index and getattr(self, 'local', True)
                and not getattr(getattr(self, 'apply_btn', None), '_disabled', False)
                and not getattr(self.app, 'closing', False)):
            self.apply()
            return 'break'

    def fit(self, event):
        width = event.width/self.app.scale
        small, tight = width < 477, width < 391
        if (small,tight) == (self._small,self._tight):
            return
        self._small, self._tight = small, tight
        self.stats.configure(text=self._abbr if small else self._stats)
        if self.local and self._last_filters is not None:
            self.render()
        self.stats.pack_configure(padx=3 if small else 10)
        self.target.configure(width=10 if small else 15)
        if not self.app.data and not self._plan_groups:
            self.target.set('连接后选组' if small else '连接后可切换')
        self.source.configure(width=4 if small else 11)
        if hasattr(self,'geo_btn'):
            self.geo_btn.set_text('停止识别' if self.geo.stop else '地区' if tight else '识别地区')
        self.order.configure(width=7 if small else 8)
        self.measure_btn.set_text(self.measure_caption())
        self.locate_btn.set_text('定位' if small else '定位预选' if self._plan_groups else '定位当前')
        if self.local:
            self.manage_btn.set_text('订阅' if small else '管理订阅')
            self.plan_button.set_text(self.plan_caption())
            self._fit_plan_bar()
            self.plan_choice.configure(width=8 if small else 13)
            self.save_button.set_text('保存' if small else '保存勾选')
            self.all_btn.set_text('选所示' if tight else '勾选所示')
            self.none_btn.set_text('清所示' if tight else '取消所示')
            self.apply_btn.set_text('应用' if tight else '应用选择')
        elif hasattr(self.app, 'file_source'):
            self.app.file_source.short_label = small
            self.app.file_source.label()

    def measure_caption(self):
        if self.probe.job:
            return '取消' if self._tight else '取消测速'
        return '测速' if self._small else '测速所示'

    def review_profile(self, event=None):
        index = self.profile_box.current()-1
        self.profile_box.current(0)
        identities = getattr(self, '_profile_options', ())
        if 0 <= index < len(identities):
            self.app.source_hub.choose(identities[index])
            self.app.select_page(6)
            self.app.source_hub.reveal_selection(identities[index])

    def tell(self,text):
        self._notice = text
        self._note_until = time.monotonic()+7.
        self.hint.configure(text=text)
        if getattr(self.app,'active_page',self.index)!=self.index:
            self.app.status.set(text)

    def _update_stats(self):
        text = self._abbr if self._small else self._stats
        if self._tight and self.plan_open and self._filter_count:
            text = self._filter_count
        self.stats.configure(text=text)

    def _fit_plan_bar(self):
        self._update_stats()
        if self._tight and self.plan_open:
            self.search.pack_forget()
            self.source_priority.pack_forget()
        elif not self.search.winfo_manager():
            self.search.pack(fill='x',pady=(0,8),before=self.actions)

    def toggle_priority(self):
        self.priority_open = not self.priority_open
        self.render()

    def _show_priority(self, planning, route):
        panel, button = self.source_priority, self.priority_btn
        if not planning or (self._tight and self.plan_open):
            if panel.winfo_manager():
                panel.pack_forget()
            if button.winfo_manager():
                button.pack_forget()
            return
        if not button.winfo_manager():
            button.pack(side='left',after=self.target,padx=(0,5))
        policy = self.app.s.group_policies.get(route, {})
        configured = bool(policy.get('source_priority') or policy.get('ssh_pair'))
        if self.priority_open:
            title = '收起' if self._small else '收起主备'
            panel.refresh()
            if not panel.winfo_manager():
                panel.pack(fill='x', pady=(0,5), before=self.actions)
        else:
            title = '主备' if self._small else '同机主备' if policy.get('ssh_pair') else '主备来源'
            if panel.winfo_manager():
                panel.pack_forget()
        button.set_text(title + (' ▾' if self.priority_open else ' ▸'))
        button.set_variant('active_tonal' if self.priority_open or configured else 'tonal')

    def focus_search(self):
        if self.local and self._tight and self.plan_open:
            self.show_plans()
        self.entry.focus_set()
        self.entry.select_range(0,'end')

    def plan_caption(self):
        if self._small:
            return '收起' if self.plan_open else '方案'
        return '收起方案' if self.plan_open else '节点方案'

    def _set_view(self):
        options = self.app.views.values
        self.view.set(options['view'])
        self.cards.single = options['gesture'] == 'single'
        self._pending_click = None
        self.order.current(CHOICES['sort'].index(options['sort']))
        self.table.configure(style='Tight.Card.Treeview' if options['density']=='compact' else 'Card.Treeview')
        if options['view']=='cards':
            self.table_host.pack_forget()
            self.cards.show()
        else:
            self.cards.hide()
            self.table_host.pack(fill='both',expand=True)

    def options_changed(self):
        self._set_view()
        self._tree_view = None
        if self.app.active_page == self.index:
            self.refresh()

    def set_scope(self, key):
        self.scope = key
        self.refresh()

    def filter_changed(self,_):
        idx = self.source.current()-1
        self._source_key = self._keys[idx] if 0<=idx<len(self._keys) else None
        self.refresh()

    def sort_changed(self,_):
        idx = self.order.current()
        if idx>=0:
            self.app.set_view_option('sort',CHOICES['sort'][idx])

    def show_regions(self, places):
        self._source_key = None
        self.scope = 'on'
        self.scope_seg.set('on')
        self.query.set('地区:'+'、'.join(places) if places else '')
        self.app.select_page(self.index)
        self.refresh()

    def pick_live(self):
        """Reveal explicit choices without manufacturing an automatic pool."""
        self._source_key = None
        self.scope = 'on'
        self.scope_seg.set('on')
        self.query.set('')
        self.app.select_page(self.index)
        self.refresh(message='双击切换当前组。不会添加候选地区或开启自动切换。')

    def show_preferred(self):
        """A live filter, not a second selection plan. Never edit the user's draft."""
        self._source_key = None
        self.scope = 'on'
        self.scope_seg.set('on')
        self.query.set('来源:首选')
        self.app.select_page(self.index)
        self.refresh()

    def clear_filters(self):
        self.query.set('')
        self._source_key = None
        self.scope = 'all'
        self.scope_seg.set('all')
        self.refresh()
        return 'break'

    def _offline(self):
        return self.local and self.app.backend.core is None and not self.app.data

    def _route(self):
        if self._offline():
            from standalone.group_plan import available
            choices = available(self.app.s)
            if self._plan_group in choices:
                return self._plan_group
            if self.app.s.group not in choices and choices:
                return choices[0]
        return self.app.s.group

    def pick_offline(self, group):
        self._plan_group = group
        self._source_key = None
        self.scope = 'on'
        self.scope_seg.set('on')
        self.query.set('')
        self.app.select_page(self.index)
        if self._preferred_token and not self.app.local_task:
            self.locate()

    def locate(self):
        """Reveal a live selection or an offline preference, without changing either."""
        app = self.app
        if self._offline():
            self.refresh()
            token = self._preferred_token
            if not token:
                self.tell('本组还没有可定位的预选节点。')
                return
            if token not in self.tokens:
                self.clear_filters()
            if token in self.tokens:
                self._reveal(token, '已定位下次连接优先使用的节点。')
            return
        if app.connection_stale or not app.data or not app.current:
            self.tell('请先连接并刷新策略组。')
            return
        if self.job is not None:
            self.refresh()
        current = nested_node(app.data, app.s.group, app.s) or app.current
        if current not in self.live.values():
            meta = app.data.get(current)
            if (not meta or not _proxy_node(app.data,current) or not any(
                    (not self.local or label == origin(app,current))
                    and (meta.get('rw-original',current) if self.local else current) in names
                    for _,label,names in self.groups)):
                self.tell('当前是嵌套策略组、系统规则或未载入的节点。已保留筛选。')
                return
            self.clear_filters()
        token = next((t for t,n in self.live.items() if n == current), None)
        if not token:
            self.tell('当前是嵌套策略组或系统规则，没有可定位的节点。')
            return
        self._reveal(token, '已定位当前节点。')

    def _reveal(self, token, message):
        opened = self.search_open if self.query.get().strip() else self.opened
        opened[getattr(self, '_groups_view', SourceGroups()).owner(token[0])] = True
        self.render(message)
        self._position_token(token, focus=True)

    def _position_token(self, token, *, focus):
        if self.app.views.values['view'] == 'cards':
            if focus:
                self.cards.locate(token)
            else:
                # Use deferred positioning without taking focus from search or the group selector.
                self.cards._wheel_motion.takeover()
                self.cards._invalidate_hits()
                self.cards._locate = token
                self.cards._schedule_paint()
        else:
            iid = next((i for i,k in self.lookup.items() if k == token), None)
            if iid:
                if focus:
                    self.table.focus_set()
                self.table.focus(iid)
                self.table.selection_set(iid)
                self.table.see(iid)

    def _plan_options(self, selected=None):
        names = tuple(self.app.views.plans)
        self.plan_choice.configure(values=('新方案', *names))
        self.plan_choice.current(names.index(selected)+1 if selected in names else 0)
        self.plan_selected()

    def plan_selected(self, _=None):
        self.plan_name.delete(0,'end')
        if self.plan_choice.current()>0:
            self.plan_name.insert(0,self.plan_choice.get())

    def show_plans(self):
        self.plan_open = not self.plan_open
        if self.plan_open:
            self.plans.pack(fill='x',pady=(0,9),before=self.search)
            self._fit_plan_bar()
            self.plan_name.focus_set()
            self.hint.configure(text='保存当前勾选。载入后需应用。' if self._tight else
                                '输入方案名保存当前勾选。载入后需要点「应用选择」才生效。')
        else:
            self.plans.pack_forget()
            self._fit_plan_bar()
            self.entry.focus_set()
            self.render()
        self.plan_button.set_text(self.plan_caption())

    def save_plan(self):
        if self.app.local_task:
            return
        title = self.plan_name.get().strip()
        if title in self.app.views.plans and not messagebox.askyesno(
                '更新方案','用当前勾选替换同名方案？不会切换线路。',parent=self.app.root,default='no'):
            return
        try:
            plan = capture(self.groups,self.ids,self.skip)
            self.app.views.remember(title,plan)
        except Problem as exc:
            self.hint.configure(text=str(exc))
            return
        self._plan_options(title)
        self.hint.configure(text=f'已保存「{title}」，包含 {sum(map(len,plan.values()))} 个节点。当前线路未变。')

    def _chosen_plan(self):
        if self.app.local_task:
            return
        name = self.plan_choice.get()
        if self.plan_choice.current()<1 or name not in self.app.views.plans:
            self.hint.configure(text='请在左侧选择已保存的方案。')
            return
        return name

    def load_plan(self):
        title = self._chosen_plan()
        if not title:
            return
        try:
            ids,skip = restore(self.groups,self.app.views.plans[title])
        except Problem as exc:
            self.hint.configure(text=str(exc))
            return
        if self.dirty and not messagebox.askyesno('载入方案','用该方案替换尚未应用的勾选？当前线路不会改变。',
                                                  parent=self.app.root,default='no'):
            return
        self.ids, self.skip = ids,skip
        self.normalize()
        self.clear_filters()
        self.hint.configure(text='已载入勾选，点「应用选择」生效。' if self.dirty else '当前勾选与方案一致。')

    def delete_plan(self):
        title = self._chosen_plan()
        if title and messagebox.askyesno('删除方案',f'要删除「{title}」吗？订阅、勾选与连接不受影响。',
                                          parent=self.app.root,default='no'):
            try:
                self.app.views.forget(title)
            except Problem as exc:
                self.hint.configure(text=str(exc))
                return
            self._plan_options()
            self.hint.configure(text='已删除方案，当前勾选保持不变。')

    def choose_group(self, _):
        if self._plan_groups:
            idx = self.target.current()
            if self._offline() and not self.app.local_task and 0 <= idx < len(self._plan_groups):
                self._plan_group = self._plan_groups[idx]
            self.refresh()
            return
        previous = self.app.s.group
        if not self.app.connection_stale and not getattr(self.app,'local_task',''):
            self.app.activate_group(self.target.get())
        self.target.set(self.app.s.group)
        if not self.local and self.app.s.group != previous:
            self.refresh()

    def expansion(self, opened):
        entry = self.lookup.get(self.table.focus())
        if entry and entry[1] is None:
            state = self.search_open if self.query.get().strip() else self.opened
            state[entry[0]] = opened
            self._tree_view = None

    def queue(self,*args):
        if args:
            self.search_open.clear()
        if self.job is not None:
            self.app.root.after_cancel(self.job)
        self.job = self.app.root.after(90,self._redraw)

    def _redraw(self):
        self.job = None
        if self.app.active_page == self.index:
            self.refresh()

    def group_menu(self):
        """Only alter display grouping. Keep the original source behind each checkbox."""
        app, store = self.app, self.app.backend.sources
        if app.local_task or self.dirty or store.recovery_required:
            self.tell('请先完成当前操作、应用勾选或恢复订阅目录。')
            return
        revision = store.revision
        def apply(local, parent):
            if app.local_task or self.dirty or revision != store.revision:
                self.tell('目录或勾选已变更，请重新选择。')
                return
            try:
                store.group_provider(local, parent, settings=getattr(app, 's', None))
            except (OSError,Problem) as exc:
                self.tell(str(exc) if isinstance(exc,Problem) else '保存归组失败，原配置已保留。')
                return
            self._source_key = None
            app._reset_subscriptions(new_session=False)
            app._local_view()
            self.refresh(message='已更改显示分组，原节点、勾选和主备顺序均未改变。')
        previous = getattr(self, '_source_menu', None)
        if previous is not None:
            previous.destroy()
        self._source_menu = menu = tk.Menu(self.group_btn, tearoff=False)
        menu.add_command(label='仅调整显示分组，保留每个节点及其配置', state='disabled')
        menu.add_separator()
        view = store.display_groups
        for local in store.items:
            if (local['web'] or ('profile_id' in local and not local.get('provider_key'))
                    or local['id'] in view.manual.values()
                    or local['id'] in store.source_groups.owners and 'display_parent' not in local):
                continue
            child = tk.Menu(menu, tearoff=False)
            if 'display_parent' in local:
                child.add_command(label='取消手动归组', command=lambda p=local:apply(p,None))
            for parent in store.display_items:
                if parent != local and not parent.get('provider_key'):
                    child.add_command(label=f"归入 #{parent['number']} {parent['name']}",
                                      command=lambda p=local,t=parent:apply(p,t))
            if child.index('end') is not None:
                menu.add_cascade(label=f"#{local['number']} {local['name']}", menu=child)
        if menu.index('end') == 1:
            menu.destroy()
            self._source_menu = None
            self.tell('没有可手动归组的本地来源。完整配置一致的自建节点会自动归组。')
            return
        try:
            menu.tk_popup(self.group_btn.winfo_rootx(), self.group_btn.winfo_rooty()+self.group_btn.winfo_height())
        finally:
            menu.grab_release()

    def _can_repair(self):
        app = self.app
        if app.closing:
            return False
        if not self.local:
            problem = app._change_blocked()
            if problem or app.downloading_update or app._has_domain_draft():
                self.tell(problem or '请先完成更新或保存分流修改。')
                return False
        elif app.local_task or self.dirty or app.downloading_update or app.backend.sources.recovery_required:
            self.tell('请先完成当前操作、恢复目录或应用勾选再补齐。')
            return False
        return True

    def repair_sources(self, expected=''):
        from queue import SimpleQueue
        from threading import Thread
        from standalone import flcache
        app = self.app
        if getattr(self, '_repair_scan', False) or not self._can_repair():
            return
        if expected and self.local:
            # Restart with an already confirmed inventory. Recheck and import in
            # the same existing desktop worker, never on the Tk thread.
            backend, settings = app.backend, app.s
            def fill():
                options = flcache.repair_choices()
                if flcache.batch_key(options) != expected:
                    raise Problem('配置发生变化，未导入。请重新点「一键修复订阅」。')
                return flcache.fill_missing(backend, options, settings=settings)
            app._work('fill_sources', '正在核对并补齐订阅', fill)
            return

        result = SimpleQueue()
        generation = app.generation
        store = app.backend.sources if self.local else None
        revision = store.revision if self.local else None
        def read():
            try:
                options = flcache.repair_choices()
                result.put((options, flcache.batch_key(options), ''))
            except Problem as exc:
                result.put((None, '', str(exc)))
            except Exception:
                result.put((None, '', '未能读取 FlClash 本机副本，请检查订阅后重试。'))

        def current():
            if not self._can_repair():
                return False
            if app.generation != generation or (self.local and (
                    app.backend.sources is not store or store.revision != revision)):
                self.tell('配置已变化，未导入。请重新核对订阅。')
                return False
            return True

        def finish():
            if not app.closing and result.empty():
                app.root.after(75, finish)
                return
            try:
                if app.closing or not current():
                    return
                options, digest, error = result.get()
                if error:
                    self.tell(error)
                    return
                self._confirm_repair(options, digest, current)
            finally:
                self._repair_scan = False

        self._repair_scan = True
        self.tell('正在读取 FlClash 本机副本…')
        try:
            Thread(target=read, daemon=True, name='repair-preview').start()
        except (RuntimeError, OSError):
            self._repair_scan = False
            self.tell('无法启动后台任务，请稍后重试。')
            return
        app.root.after(75, finish)

    def _confirm_repair(self, options, digest, current):
        from standalone import flcache, mode
        app = self.app
        labels = '、'.join(p.label for p in options[:8])
        if len(options) > 8:
            labels += ' 等'
        prompt = ('' if self.local else '将重启节点监控并切到独立模式，停止监控原客户端。\n'
                  '只想在 FlClash 里混用多份订阅，请返回「多订阅设置」。\n')
        extra = sum(isinstance(p, flcache.FileSnapshot) for p in options)
        prompt += (f'检查 {len(options)-extra} 份配置、{extra} 个本地节点来源。\n{labels}\n\n'
                   '将缺少的节点、HTTPS 订阅链接及本地节点密钥加密保存在本机。'
                   '不会覆盖已有订阅、自动连接或修改 FlClash。继续吗？')
        if not messagebox.askyesno('一键修复订阅' if self.local else '导入到独立模式',
                                   prompt, parent=app.root, default='no'):
            if not app.closing:
                self.tell('已取消，未导入订阅。')
            return
        if not current():
            return
        if not self.local:
            app.exit_app(change_mode=True)
            if getattr(app, 'restart_in_other_mode', False):
                mode.repair_digest = digest
            return
        self.tell('正在检查 FlClash 缓存并补齐订阅…')
        settings = getattr(app, 's', None)
        app._work('fill_sources', '正在补齐订阅',
                  lambda: flcache.fill_missing(app.backend, options, settings=settings))

    def discard_draft(self):
        if self.local and not self.app.local_task:
            self._selection_edits = {}
            self.dirty = False
            self.refresh(reset=True, message='已撤销未应用的勾选。')

    @staticmethod
    def _source_identity(item):
        # The catalog revision changes on refresh. A recycled ID must not
        # inherit edits from an unrelated provider or another imported profile.
        return (item['id'], item.get('number'), item.get('profile_id'), item.get('provider_key'))

    def _selection(self, ids, skip):
        enabled = set(ids)
        return {(self._source_ids[k], name) for k, _, names in self.groups if k in enabled
                for name in names if name not in skip.get(str(k), ())}

    def _rebase_selection(self, store):
        """Replay only explicit node additions/removals over the latest saved mix."""
        edits = getattr(self, '_selection_edits', {}) if self.dirty else {}
        self._source_ids = {p['id']: self._source_identity(p) for p in store.items}
        self._baseline_ids = tuple(store.selected)
        self.baseline_skip = {str(k): set(v) for k, v in store.mix.get('excluded', {}).items()}
        self._baseline_nodes = self._selection(self._baseline_ids, self.baseline_skip)
        self._known_nodes = self._selection(self._source_ids, {})
        self._selection_edits = {token: value for token, value in edits.items()
                                 if token not in self._known_nodes or (token in self._baseline_nodes) != value}
        desired = self._baseline_nodes.copy()
        for token, value in self._selection_edits.items():
            if token in self._known_nodes:
                (desired.add if value else desired.discard)(token)
        prior_order = tuple(getattr(self, 'ids', ()))
        self.ids = list(self._baseline_ids)
        self.skip = {k: v.copy() for k, v in self.baseline_skip.items()}
        for key, _, names in self.groups:
            blocked = {name for name in names if (self._source_ids[key], name) not in desired}
            if len(blocked) == len(names):
                if key in self.ids:
                    self.ids.remove(key)
            else:
                if key not in self.ids:
                    self.ids.append(key)
                # Keep dormant exclusions for previously missing names.
                self.skip[str(key)] = blocked | (self.skip.get(str(key), set()) - set(names))
        # Preserve the user's primary and addition order for new members only.
        additions = set(self.ids).difference(self._baseline_ids)
        if additions:
            new_order = tuple(dict.fromkeys((*prior_order, *self.ids)))
            self.ids = [key for key in self.ids if key not in additions]
            self.ids.extend(key for key in new_order if key in additions)
        self.dirty = bool(self._selection_edits)
        self._held_edits = self._selection_edits.keys() - self._known_nodes

    def refresh(self, reset=False, message=''):
        if self.job is not None:
            self.app.root.after_cancel(self.job)
            self.job = None
        app = self.app
        if self.local:
            store = app.backend.sources
            stamp = tuple((p['id'],p['blob']) for p in store.items)
            # reset is also requested on indexing and external source updates.
            # Only discard_draft() explicitly drops an unconfirmed difference.
            self._catalog_unavailable = any(not p.get('names') for p in store.items)
            if self._catalog_unavailable:
                self.apply_btn.configure(state='disabled')
                self.hint.configure(text=message or '正在读取旧版订阅的节点名称…')
                if not (app.local_task or message):
                    app._work('index','正在读取订阅目录',app.backend.index_names)
                return
            from standalone.poolset import source_label
            self.groups = [(p['id'],source_label(p),p['names']) for p in store.items]
            self.stamp = stamp
            self._rebase_selection(store)
        else:
            status = hydration_status(app)
            if hasattr(self, 'load_bar'):
                if status:
                    note = status.short_hint()
                    if status.reason and status.sources:
                        note += '\n' + status.reason
                    if hint := status.action_hint():
                        note += '\n' + hint
                    self.load_note.configure(text=note)
                    if status.needs_check:
                        self.load_button.set_text(status.action_label)
                        if not self.load_button.winfo_manager():
                            self.load_button.pack(side='right', padx=(5,0), before=self.load_note)
                    else:
                        self.load_button.pack_forget()
                    if not self.load_bar.winfo_manager():
                        self.load_bar.pack(before=self.search, fill='x', pady=(0,8))
                else:
                    self.load_bar.pack_forget()
            if hasattr(self, 'profile_box'):
                info = getattr(app, '_home_subscription', None)
                mounts = getattr(getattr(app, 'source_hub', None), 'multisub_state', None)
                lines = profile_lines(info, mounts, status)
                self._profile_options = tuple(getattr(p,'identity',None) for p in
                                              (info.current, *catalog_others(info))) if getattr(info,'current',None) else ()
                summary = lines[0]
                for label in ('已挂载 · ', '其他配置 · '):
                    names = [s.removeprefix(label) for s in lines[1:] if s.startswith(label)]
                    if names:
                        summary += '　' + label + '、'.join(names)
                self.profile_box.configure(values=(summary, *lines))
                self.profile_box.current(0)
            self.groups, self._classic_choices = classic_sources(app)
        self.render(message)

    def render(self,message=''):
        app = self.app
        query = self.query.get().strip().casefold()
        places = None
        if query.startswith(('地区:', '地区：')):
            places = {region_query(part) or part.strip() for part in query[3:].split('、')}
        order = app.views.values['sort']
        route = self._route()
        # None means no source filter. An empty set must still hide every row.
        preferred_names = None
        if query in ('来源:首选', '来源：首选'):
            from priority_feedback import status
            feedback = status(app, route)
            preferred_names = set(feedback.preferred_candidates) if feedback else set()
        planning = self._offline() and bool(app.backend.sources.active)
        if hasattr(self,'source_priority'):
            self._show_priority(planning, route)
        self._preselect_stamp = app.backend.preselection_stamp(app.s, route) if planning else None
        self._preferred_token = None
        self._plan_groups = ()
        if planning:
            from standalone.group_plan import available, identities, preferred, uses, NAMES
            from standalone.policy_scope import preselection_policy
            self._plan_groups = available(app.s)
            labels = ['预选 · ' + ' / '.join(NAMES[slot] for slot in NAMES
                                        if app.s.route_bindings.get(slot) == group)
                      for group in self._plan_groups]
            self.target.configure(values=labels, state='readonly' if labels and not app.local_task else 'disabled')
            if route in self._plan_groups:
                self.target.current(self._plan_groups.index(route))
            else:
                self.target.set('核对策略组')
            origins = identities(app.backend.sources)
            badges = uses(app.s, app.backend.sources, origins)
            pref = preferred(app.s, app.backend.sources, route, origins)
            self._preferred_token = origins.get(pref)
        else:
            options = route_group_options(app.data, 'google', settings=app.s)
            self.target.configure(values=options,state='readonly' if options and not app.connection_stale else 'disabled')
            self.target.set(route if options else '连接后选组' if self._small else '连接后可切换')
        self.locate_btn.set_text('定位' if self._small else '定位预选' if planning else '定位当前')
        self._leaf_owners = {} if self.local else nested_leaf_owners(app.data, route, app.s)
        nodes = set(members(app.data, route)) | set(self._leaf_owners)
        selected_node = nested_node(app.data, route, app.s) if self._leaf_owners else app.current
        policy = group_policy(app.s,route)
        pair_tag = policy.get('ssh_pair')
        bound = ()
        if self.local and pair_tag and not planning:
            from standalone.pair_policy import observed
            bound = observed(app.data, app.data.get(route, {}).get('now'), pair_tag)
        allowed = set(_pool_areas(policy))
        empty_plan = planning and not allowed and preselection_policy(app.s, route)[-1]
        pinned = policy.get('pinned_node') or ''
        live = {(origin(app,n),meta.get('rw-original',n)):n for n,meta in app.data.items()
                if 'all' not in meta and meta.get('type') not in ('Direct','Reject','Pass')} if self.local else {}
        view = self._groups_view = display_sources(app.backend.sources) if self.local else SourceGroups()
        keys = tuple(k for k,_,_ in self.groups if k not in view.owners)
        self._source_key = view.owner(self._source_key)
        if self._source_key not in keys:
            self._source_key = None
        self._keys = keys
        titles = source_titles(app)
        choices = (tuple(titles.get(label, label) for k, label, _ in self.groups if k not in view.owners)
                   if self.local else self._classic_choices)
        self.source.configure(values=('所有来源' if self.local else '运行来源', *choices))
        self.source.current(0 if self._source_key is None else 1+keys.index(self._source_key))
        filters = query, self.scope, self._source_key, order
        follow = False
        reveal = None
        if not self.local:
            filters += (route,)
            last = self._last_filters
            if last and app.active_page == self.index and not app.connection_stale:
                follow = last[-1] != route or (bool(last[0]) and not query)
        if filters != self._last_filters or (self._id_context and self._id_context[:2] != (app.generation,route)):
            self._notice = ''
        geo = getattr(self,'geo',None)
        read_area = local_reader(app.backend.sources) if self.local and geo else None
        readings = self.probe.labels(app)
        current_results = getattr(app.route_results.get(route), 'values', None)
        own = getattr(current_results, 'own', None)
        self._last_filters = filters
        self.shown, self.live, self.tokens = [], {}, {}
        context = self._session() + (filters,)
        if getattr(self, '_switch_bindings', None) and self._switch_session != context[:-1]:
            self.bind_switch_targets({})
        if self._id_context != context:
            self._pending_click = None
        self._id_context = context
        self._node_stamps = {}
        sections = []
        total = chosen = added = removed = 0
        before = set(app.backend.sources.selected) if self.local else set()
        preferred_tokens = [self._preferred_token]
        if view.aliases and not planning:
            preferred_tokens.extend((k,n) for k,label,names in self.groups for n in names
                                    if live.get((label,n)) in (app.current,pinned) and live.get((label,n)))
        hidden = view.hidden(self.ids, self.skip, preferred_tokens) if self.local else set()
        sections_by_id = {k:[] for k in keys}
        numbers = {p['id']:p['number'] for p in app.backend.sources.items} if view.manual else {}
        # Only a genuine one-node provider can replace its header with a card
        # caption. A filtered multi-node subscription must keep its own controls.
        singles = {p['id'] for p in app.backend.sources.items if p.get('provider_key')
                   and not p.get('web') and p.get('count') == 1} if self.local else set()
        for k,origin_label,names in self.groups:
            sections_by_id[view.owner(k)].extend((k,n,origin_label) for n in names if (k,n) not in hidden)
        for section,section_label,_ in self.groups:
            if section not in sections_by_id:
                continue
            caption = titles.get(section_label, section_label)
            inline_source = ('本地 · ' + caption if section in singles
                             and len(sections_by_id[section]) == 1 else '')
            rows = []
            for key,name,label in sections_by_id[section]:
                total += 1
                enabled = not self.local or key in self.ids
                ignored = self.skip.get(str(key),())
                initial = self.baseline_skip.get(str(key),())
                token = (key,name)
                active = enabled and name not in ignored
                chosen += int(active)
                previous = not self.local or (key in before and name not in initial)
                added += int(active and not previous)
                removed += int(previous and not active)
                if self._source_key is not None and self._source_key != section:
                    continue
                if read_area:
                    value = read_area(token)
                    geo_data = {name:{'_exit':value}} if value else {}
                else:
                    geo_data = app.data
                place, place_label = region_details(name, geo_data)
                if places is not None:
                    if place.casefold() not in places and place_label.casefold() not in places:
                        continue
                elif preferred_names is None and query and not match_node(name,query,geo_data,
                        section_label + (' 自建' if token in view.hosted else '')
                        + ('' if self.local else ' ' + origin(app, name))):
                    continue
                alias = live.get((label,name)) if self.local else name
                if preferred_names is not None and alias not in preferred_names:
                    continue
                scope = favorite_scope(app, key, name)
                star = scope is not None and star_key(scope,name) in app.views.stars
                if self.local and not star and token in view.hosted:
                    star = any(star_key(*t) in app.views.stars for t in view.members(token))
                if self.scope == 'fav' and not star:
                    continue
                if self.scope == 'on' and not (active if self.local else alias in nodes):
                    continue
                if alias:
                    self.live[token] = alias
                    self._node_stamps[token] = node_stamp(app.data, alias)
                current = (token == self._preferred_token) if planning else bool(alias and selected_node == alias)
                if follow and current:
                    reveal = token
                    expansion = self.search_open if query else self.opened
                    expansion[key] = True
                if active != previous:
                    state = '待启用' if active else '待移除'
                elif not active:
                    state = '未启用'
                elif planning:
                    state = ('已锁定' if pinned else '优先使用') if current else (
                        '本组锁定' if pinned else '同机限定' if pair_tag else '未选地区' if empty_plan else
                        '池外' if allowed and place not in allowed else '可预选')
                elif not alias:
                    state = '未加载'
                elif app.connection_stale:
                    state = '上次读取'
                elif current:
                    state = '当前节点'
                elif alias not in nodes:
                    state = '其他组'
                elif self.local and pair_tag and alias not in bound:
                    state = '非主备' if bound else '主备待核对'
                elif pinned and alias != pinned:
                    state = '本组锁定'
                elif not allowed and not policy['auto_switch_enabled']:
                    state = '手动可选'
                elif place not in allowed:
                    state = '池外'
                else:
                    state = '可切换'
                delay = (app.values.get(alias) or 0) if alias and alias in app.values else None
                probe = ''
                if delay is not None and own is not None and alias not in own:
                    if delay:
                        probe = 'shared-success'
                    else:
                        delay = None
                if self.local and delay==0:
                    probe='failed'
                if alias in readings:
                    delay, measured_group, probe = readings[alias]
                    probe = ('shared-' if measured_group != route else 'manual-') + probe
                row = Entry(token,name,label,place_label,delay,state,active,star,current,probe=probe,
                            self_hosted=token in view.hosted,
                            inline_source=inline_source,
                            local_number=numbers.get(key) if key in view.manual else None,
                            plan=badges.get(token, ()) if planning else None,
                            verified=(place_label==place and place not in ('未识别','其他')))
                rows.append(row)
                self.tokens[token] = row
            if not rows:
                continue
            if order == 'name':
                rows.sort(key=lambda e:e.name.casefold())
            elif order == 'region':
                rows.sort(key=lambda e:(e.region.lstrip('≈'), not e.verified))
            elif order == 'delay':
                rows.sort(key=lambda e:(not e.delay,e.delay is None,e.delay or 0))
            self.shown.extend(row.token for row in rows)
            count = sum(row.active for row in rows)
            amount = f'{count} 个，共 {len(rows)}' if self.local else str(len(rows))
            opened = (self.opened.get(section,True) if not query else self.search_open.get(section,True))
            head = Entry((section,None),caption,amount+' 个','',None,'open' if opened else 'folded',
                         count==len(rows),False,False,0<count<len(rows))
            sections.append((head,tuple(rows)))
        seen = len(self.shown)
        empty = '没有匹配的节点，请清空筛选。'
        if not total:
            empty = '在「连接与订阅」导入订阅。' if self.local else '请连接 FlClash 并刷新。'
        elif not seen and preferred_names is not None:
            empty = '本组暂无匹配的首选节点，请核对主备来源或候选地区。'
        elif not seen and self.scope=='fav' and not self.app.views.stars:
            empty = '点节点旁的星标即可收藏。'
        self._present_rows(sections, empty, filters)
        if hasattr(app, '_switch_views'):
            app._bind_inventory_targets(self)
        if reveal is not None:
            self._position_token(reveal, focus=False)
        self._stats = (f'已选 {len({view.owner(k) for k in self.ids})} 个来源 · {chosen} 个节点 · 目录共 {total} 个节点'
                       if self.local else f'{len(self.groups)} 个运行来源 · {total} 个节点')
        self._abbr = f'已选 {chosen} 个 · 共 {total} 个' if self.local else f'{total} 个节点'
        if not self.local and getattr(app, '_profile_confirming', False):
            self._stats = self._abbr = '正在同步新订阅'
        elif not self.local and getattr(app, 'connection_stale', False):
            self._stats = self._abbr = '待重新连接'
        filtered = query or self.scope != 'all' or self._source_key is not None
        self._filter_count = f'筛选 {seen} 个，共 {total} 个' if filtered else ''
        self._update_stats()
        if self.local:
            ready = self.dirty and not app.local_task
            applicable = ready and not getattr(self, '_catalog_unavailable', False) and bool(
                self._selection_edits.keys() & self._known_nodes)
            can_apply = bool(applicable and chosen and (not app.backend.core or app._live()))
            if hasattr(app, '_action_state'):
                self.action_state = app._action_state('apply', target='inventory', blocked=not can_apply,
                                                      reason='请核对来源并保留至少一个节点。', recovery='review')
                can_apply = self.action_state.enabled
            self.apply_btn.configure(state='normal' if can_apply else 'disabled')
            self.undo_btn.configure(state='normal' if ready else 'disabled')
            self.all_btn.configure(state='normal' if seen and not app.local_task else 'disabled')
            self.none_btn.configure(state='normal' if seen and not app.local_task else 'disabled')
        gesture = '单击' if self.cards.single else '双击'
        hint = f'{gesture}节点切换当前组，星标仅用于收藏。' if app.data else f'连接后可{gesture}切换节点。'
        if self.local:
            hint = '勾选后按 Ctrl+Enter 应用。' if self._tight else '勾选后点「应用选择」。'+hint
        if planning:
            hint = f'{gesture}预选，勾选管理范围。' if self._small else f'{gesture}节点，预选本组出口。勾选仅调整可用范围。'
        if seen and not self._tight and any(t.region.startswith('≈') for t in self.tokens.values()):
            hint = ('地区前的≈表示按名称推测。' + (f'{gesture}切换当前组。' if app.data else '勾选后点「应用选择」。'))
        if not seen:
            hint = empty
        elif len(self.shown)!=total:
            hint = f'显示 {seen} 个，共 {total} 个。'+('批量操作只改筛选结果。' if self.local and not planning else hint)
        if self.local and self.dirty:
            hint = f'待启用 {added} 个，移除 {removed} 个。'+('至少保留一个节点。' if not chosen else
                    '应用后只影响新连接。' if app.backend.core else '已勾选，尚未应用。')
        if app.data and not app.connection_stale and not self.probe.job and not self.dirty and seen:
            if any(t.probe.startswith('shared-') for t in self.tokens.values()):
                hint = '≈ 延迟来自其他组，≈ 地区按名称推测。'
            elif readings:
                hint = '手测仅供参考，本组复测后更新，最长保留 10 分钟。'
        if self._tight and self.dirty:
            hint = f'新增 {added} 个，移除 {removed} 个。' if chosen else '至少保留一个节点。'
        if self.local and getattr(self, '_held_edits', None):
            hint = f'{len(self._held_edits)} 项勾选等待来源恢复，仅应用可核对的变更。'
        if preferred_names is not None and seen and not self.dirty and not self.probe.job:
            hint = f'本组首选 · {seen} 个。可先测速，{gesture}节点切换。'
        if app.data or self.probe.job:
            if not self.measure_btn.winfo_manager():
                self.measure_btn.pack(side='left',padx=(0,6),before=self.hint)
        else:
            self.measure_btn.pack_forget()
        available = self._preferred_token if planning else (app.data and app.current and not app.connection_stale)
        if available and not (self.local and self._tight and self.dirty):
            if not self.locate_btn.winfo_manager():
                self.locate_btn.pack(side='left',padx=(0,6),before=self.hint)
        else:
            self.locate_btn.pack_forget()
        if message:
            self.tell(message)
        else:
            note = self._notice if self._note_until > time.monotonic() else ''
            self.hint.configure(text=getattr(geo,'progress','') or self.probe.progress or note or hint)

    def bind_switch_targets(self, targets):
        """Called by the session owner, with keys from this inventory's tokens."""
        bound = dict(targets)
        session = self._id_context[:-1] if self._id_context else None
        if bound == getattr(self, '_switch_bindings', None) and session == self._switch_session:
            return
        self.cards.bind_switch_targets(bound)
        self._switch_bindings = bound
        self._switch_session = session
        self._pending_click = None
        self._sync_table_feedback()

    def set_switch_feedback(self, view):
        if (not getattr(self, '_switch_bindings', None) or self._switch_session != self._session()
                or not self.cards.set_switch_feedback(view)):
            return False
        self._sync_table_feedback()
        return True

    def clear_switch_feedback(self, operation_id):
        if not self.cards.clear_switch_feedback(operation_id):
            return False
        self._sync_table_feedback()
        return True

    def _sync_table_feedback(self):
        if not hasattr(self, '_switch_bindings') or self.app.views.values['view'] == 'cards':
            return
        # Only touch the previous and new status cells. Do not move focus,
        # rebuild the Treeview, or overwrite text fitted by NodeTableLayout.
        view = self.cards.switch_feedback
        active = self.cards.switch_token
        labels = {'switching': '切换中', 'confirmed': '已确认', 'pending_verify': '待核对',
                  'failed': '切换失败', 'partial_saved': '保存未完成'}
        for token in {getattr(self, '_table_feedback_token', None), active}:
            iid = getattr(self, '_table_ids', {}).get(token)
            row = self.tokens.get(token)
            if iid and row:
                tags = ('current',) if active == token or row.current else ('inactive',) if not row.active else ()
                self.table.item(iid, tags=tags)
                self.table.set(iid, 'state', labels[view.phase] if active == token else row.display_state)
        self._table_feedback_token = active

    def _present_rows(self, sections, empty, filters):
        options = self.app.views.values
        view = options['view']
        reset = self._view_filters.get(view) != filters
        if view == 'cards':
            visible = tuple((head, rows if head.state == 'open' else ()) for head, rows in sections)
            self.cards.present(visible, options['density'] == 'compact', self._id_context, empty,
                               targets=getattr(self, '_switch_bindings', None))
            if reset:
                self.cards.yview_moveto(0)
                self.cards._schedule_paint()
        else:
            self._render_table(tuple(sections), reset)
        self._view_filters[view] = filters

    def _row_caption(self, iid):
        item = self.tokens.get(self.lookup.get(iid))
        return (item.caption, '') if item else None

    def _render_table(self,sections,reset):
        t = self.table
        if self._tree_view == sections and not reset:
            if hasattr(self, '_switch_bindings'):
                self._sync_table_feedback()
            return
        y = t.yview()[0] if t.get_children() and not reset else 0
        focused = self.lookup.get(t.focus())
        self.lookup.clear()
        self._table_ids = {}
        self._layout.clear()
        t.delete(*t.get_children())
        self._tree_view = sections
        self._pending_click = None
        # Keep column indexes stable for the star and checkbox hit targets.
        single = len(sections)==1
        if self.single_source != single:
            self.single_source = single
            self._layout.fit(single=single)
        t.heading('node',text='节点名称' if single else '订阅与节点' if self.local else '来源与节点')
        for head,rows in sections:
            mark = ('◩' if head.partial else '☑' if head.active else '☐') if self.local else ''
            parent = t.insert('','end',text=mark,open=head.state=='open',
                              values=(head.name,'','','',head.origin,''),tags=('section',))
            self.lookup[parent] = head.token
            if focused == head.token:
                t.focus(parent)
                t.selection_set(parent)
            for row in rows:
                prefix = ('☑' if row.active else '☐') if self.local else ''
                iid = t.insert(parent,'end',text=prefix,
                               values=(row.caption,head.name,row.region,row.display_meter,row.display_state,
                                       '★' if row.star else '☆'),
                               tags=('current',) if row.current else ('inactive',) if not row.active else ())
                self.lookup[iid] = row.token
                self._table_ids[row.token] = iid
                if focused == row.token and head.state == 'open':
                    t.focus(iid)
                    t.selection_set(iid)
        t.yview_moveto(y)
        self._layout.fit_labels()
        if hasattr(self, '_switch_bindings'):
            self._sync_table_feedback()

    def _session(self):
        app = self.app
        catalog = tuple((p['id'],p['blob']) for p in app.backend.sources.items) if self.local else None
        if self._offline():
            catalog = (catalog, app.backend.preselection_stamp(app.s, self._route()))
        return (app.generation, self._route(), catalog, getattr(app,'quality_signature',''),
                getattr(app,'_subscription_identity',None), getattr(app,'_probe_epoch',0))

    def _fresh(self, token):
        if getattr(self, "_catalog_unavailable", False) or not token or not self._id_context:
            return False
        if self._id_context[:-1] != self._session():
            self.refresh(message='策略组或订阅已变化，请重新选择节点。')
            return False
        alias = self.live.get(token)
        if alias and self._node_stamps.get(token) != node_stamp(self.app.data, alias):
            self.refresh(message='节点已更新，请重新选择。')
            return False
        if self.job is not None:
            self.refresh()
        if token[1] is None:
            view = getattr(self, '_groups_view', SourceGroups())
            return any(view.owner(t[0]) == token[0] for t in self.shown)
        return token in self.tokens

    def _visible_focus(self):
        iid = self.table.focus()
        bounds = self.table.bbox(iid) if iid else ()
        if bounds:
            _,top,_,height=bounds
            if (top+height <= self.table.winfo_height() and top >= 0
                    and self.table.identify_row(top+1)==iid):
                return iid
        return ''

    def table_wheel(self, event):
        units = wheel_units(self.table, event.delta)
        if units:
            self._pending_click = None
            self.table.yview_scroll(units, 'units')
        return 'break'

    def keyboard_toggle(self, event):
        if not event.state & 12:
            return self.toggle(self._visible_focus())

    def card_action(self,action,token):
        if action == 'fold':
            if not self._fresh(token):
                return
            state = self.search_open if self.query.get().strip() else self.opened
            state[token[0]] = not state.get(token[0],True)
            self.render()
        elif action == 'toggle':
            self.toggle_token(token)
        elif action == 'star':
            self.star(token)
        elif action == 'switch':
            self.switch(token)

    def keyboard_star(self,event):
        if event.state & 12:
            return
        self.star(self.lookup.get(self._visible_focus()))
        return 'break'

    def star(self,token):
        if not self._fresh(token) or token not in self.tokens:
            return
        view = getattr(self, '_groups_view', None) if self.local else None
        star = favorite_identity(self.app, token, view)
        if star is None:
            self.tell('尚未确认订阅来源。请确认 FlClash 已选配置，刷新后再收藏。')
            return
        try:
            self.app.views.toggle_star(star)
        except Problem as exc:
            self.hint.configure(text=str(exc))
            return
        self.render('已取消收藏。' if self.tokens[token].star else '已收藏，使用「收藏」可快速找到。')

    def set_member(self,k,name,enabled):
        excluded = self.skip.setdefault(str(k),set())
        if enabled:
            if k not in self.ids:
                self.ids.append(k)
                excluded.update(next(names for key,_,names in self.groups if key==k))
            excluded.discard(name)
        else:
            excluded.add(name)
            for other, raw in getattr(self, '_groups_view', SourceGroups()).members((k,name)):
                if other in self.ids:
                    self.skip.setdefault(str(other),set()).add(raw)

    def normalize(self):
        self._notice = ''
        for k,_,names in self.groups:
            if k in self.ids and all(n in self.skip.get(str(k),()) for n in names):
                self.ids.remove(k)
        if hasattr(self, '_baseline_nodes'):
            selected = AllNodes._selection(self, self.ids, self.skip)
            edits = {t: self._selection_edits[t] for t in self._held_edits}
            edits.update({t: t in selected for t in selected ^ self._baseline_nodes})
            self._selection_edits = edits
            self.dirty = bool(edits)
        else:
            store = self.app.backend.sources
            shown = {str(k): set(self.skip.get(str(k), ())) & set(names) for k, _, names in self.groups if k in self.ids}
            base = {str(k): set(self.baseline_skip.get(str(k), ())) & set(names) for k, _, names in self.groups if k in store.selected}
            self.dirty = tuple(self.ids) != tuple(store.selected) or shown != base
        self.render()

    def mark(self,enabled):
        if self.app.local_task or getattr(self, "_catalog_unavailable", False):
            return
        # Bulk actions must use the text already in the search box, even before debounce.
        if self.job is not None:
            self.refresh()
        for k,n in self.shown:
            self.set_member(k,n,enabled)
        self.normalize()

    def toggle(self,iid):
        return self.toggle_token(self.lookup.get(iid))

    def toggle_token(self, row):
        if not self.local or not row or self.app.local_task or not self._fresh(row):
            return 'break'
        key,name = row
        if name is None:
            view = getattr(self, '_groups_view', SourceGroups())
            subset = [t for t in self.shown if view.owner(t[0])==key]
            enabled = any(not self.tokens[t].active for t in subset)
            for t in subset:
                self.set_member(*t, enabled)
        elif row in self.tokens:
            self.set_member(key,name,not self.tokens[row].active)
        self.normalize()
        return 'break'

    def _hit_column(self,iid,x):
        t = self.table
        if x < 0 or x >= t.winfo_width():
            return ''
        if iid:
            # Tk's identify_column includes a divider drag halo that extends
            # into the star column. Test actual cell geometry before routing.
            bounds = t.bbox(iid,'star')
            if bounds:
                left,_,width,_ = bounds
                if left <= x < left+width:
                    return '#6'
                if left-5 <= x < left or x >= left+width:
                    return ''
        return t.identify_column(x)

    def click(self,e):
        t = self.table
        iid = t.identify_row(e.y)
        col = self._hit_column(iid,e.x)
        token = self.lookup.get(iid)
        self._pending_click = None if col in ('#0','#6','') else (token,self._id_context)
        if not token:
            return
        if col == '#6':
            self.star(token)
            return 'break'
        if (self.local and col=='#0' and t.identify_region(e.x,e.y)=='tree'
                and 'indicator' not in t.identify_element(e.x,e.y)):
            t.focus_set()
            t.focus(iid)
            return self.toggle(iid)

    def release(self,event):
        if not self.cards.single:
            return
        click, self._pending_click = self._pending_click, None
        t = self.table
        iid = t.identify_row(event.y)
        if not click or self._hit_column(iid,event.x) in ('','#0','#6'):
            return
        token = self.lookup.get(iid)
        if token and token[1] is not None and click == (token, self._id_context):
            self.switch(token)

    def apply(self):
        app = self.app
        if getattr(app, 'closing', False) or not self.local or app.active_page != self.index:
            return
        if getattr(self, 'action_state', None) and (not self.action_state.enabled
                or self.action_state.revision != app._session_revision()):
            self.refresh(message='会话已变化，请核对后重新应用。')
            return
        if not self.dirty or not self.ids or app.local_task or (app.backend.core and not app._live()):
            return
        if getattr(self, '_catalog_unavailable', False) or not (self._selection_edits.keys() & self._known_nodes):
            return
        store = app.backend.sources
        if (self.stamp != tuple((p['id'], p['blob']) for p in store.items)
                or self._baseline_ids != tuple(store.selected)
                or self.baseline_skip != {str(k): set(v) for k, v in store.mix.get('excluded', {}).items()}):
            self.refresh(message='来源已更新，已保留勾选，请核对后再应用。')
            return
        ids = tuple(self.ids)
        excluded = {k:sorted(v) for k,v in self.skip.items()}
        settings,stamp = app.s,self.stamp
        app._work('mix','正在核验所选节点',lambda:app.backend.mix_sources(
            ids,excluded,settings,expected=stamp))

    def activate(self,event):
        t,app = self.table,self.app
        if getattr(event, 'keysym', None) == 'Return':
            if event.state & 12:
                return 'break'
            iid = self._visible_focus()
            if not iid:
                return 'break'
        else:
            iid = t.identify_row(event.y)
            if self.cards.single or self._hit_column(iid,event.x) in ('','#0','#6'):
                return 'break'
            if not iid or self._pending_click != (self.lookup.get(iid), self._id_context):
                return 'break'
        return self.switch(self.lookup.get(iid))

    def switch(self,row):
        app = self.app
        if not row or row[1] is None or not self._fresh(row):
            return 'break'
        if self._offline():
            if app.local_task:
                self.tell(app.local_task+'，请稍候。')
            elif self.dirty or not self.tokens[row].active:
                self.tell('请先勾选节点并点「应用选择」，然后再预选。')
            elif self._route() not in self._plan_groups:
                self.tell('请先选择策略组。')
            elif self._preferred_token == row:
                self.tell('本组已优先使用此节点，连接时会再次检测。')
            elif group_policy(app.s, self._route()).get('ssh_pair'):
                self.tell('本组已限定同机备用。更换预选前，请在上方「主备来源」解除。')
            else:
                route, settings, stamp = self._route(), app.s, self._preselect_stamp
                if app.downloading_update or app.config_read_failed:
                    self.tell('请等待更新完成或在设置中重新读取配置。')
                    return 'break'
                app._work('preselect','正在核对并保存预选节点',
                          lambda:app.backend.preselect(settings,route,*row,expected=stamp))
                if app.local_kind == 'preselect':
                    self.render('正在核对并保存预选节点…')
            return 'break'
        alias = self.live.get(row)
        group = app.s.group
        child = self._leaf_owners.get(alias)
        policy = group_policy(app.s, group)
        pin = policy.get('pinned_node')
        areas = _pool_areas(policy)
        manual_only = not areas and not pin and not policy['auto_switch_enabled']
        if self.dirty or not alias or app.connection_stale or (self.local and not app._live()):
            self.hint.configure(text='请先应用勾选并连接，再切换节点。' if self.local else '请先刷新 FlClash 状态。')
        elif self._id_context[1] != group:
            self.refresh(message='策略组已变化，请重新选择节点。')
        elif not child and alias not in members(app.data, group):
            self.hint.configure(text='当前组不包含这个节点，请在左上角选择对应策略组。')
        elif self.local and pin and pin != alias:
            self.hint.configure(text='当前组已锁定其他节点，请在设置中解除锁定。')
        elif not manual_only and region(alias,app.data) not in areas:
            self.tell(f'「{region_label(alias,app.data)}」不在「{app.s.group}」的候选地区内，请到「策略组」调整。')
        else:
            if pin and pin != alias:
                if not messagebox.askyesno('更换锁定节点',
                        f'「{group}」已锁定「{pin}」。切换成功后将改为锁定「{alias}」。继续吗？',
                        parent=app.root, default='no'):
                    return 'break'
                if (not self._fresh(row) or app.s.group != group or app.connection_stale
                        or alias != self.live.get(row) or group_policy(app.s,group).get('pinned_node') != pin):
                    return 'break'
            # A shared leaf can move to another selector while the dialog is open.
            if child and nested_leaf_owners(app.data, group, app.s).get(alias) != child:
                self.refresh(message='节点所属子组已变化，请重新选择。')
                return 'break'
            if child or manual_only:
                # An explicit inventory pick does not expand the automatic pool.
                app.manual_node(alias, inventory_group=group)
            else:
                app.manual_node(alias)
        return 'break'

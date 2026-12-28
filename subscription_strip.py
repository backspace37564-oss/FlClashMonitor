"""Subscription previews share the dashboard's units and never connect on click."""
from dataclasses import dataclass, replace
from classic_multisub import hydration_status, retry_hydration
from subscription_summary import NO_DATE, Subscription, catalog_others
from ui_kit import PaintSurface, FONT_SM, FONT_BOLD, stroke_icon, draw_rounded_rect, mix_color


@dataclass(frozen=True)
class Tile:
    identity: int
    label: str
    checked: bool
    detail: str
    note: str
    ratio: float | None
    hint: str = ''
    badge: str = ''
    pending: str = ''


def tiles(source):
    from standalone.poolset import source_captions, source_label
    from standalone.source_groups import display
    groups = display(source)
    active = {groups.owner(k) for k in source.selected}
    primary = groups.owner(source.selected[0]) if source.selected else None
    residents = set(getattr(source,'resident_ids',()))
    pinned = {groups.owner(k) for k in residents}
    visible = groups.items(source.items)
    captions = source_captions(visible)
    for item in visible:
        report = Subscription.from_item(item)
        usage, fraction, date = report.compact(web=item.get('web'))
        note = date or (NO_DATE if item.get('web') else
                        'FlClash 副本' if item.get('cached_at') else '本地文件')
        if item.get('provider_key'):
            note = '本地节点 · FlClash 副本'
        if any(groups.owner(k) == item['id'] for k,_ in groups.hosted):
            note += ' · 自建'
        key = item['id']
        badge = '主订阅' if key == primary else ''
        if key in pinned:
            tag = '常驻' if key in residents else '含常驻'
            if badge:
                note += ' · ' + tag
            elif key in active:
                badge = tag if any(k in source.selected and groups.owner(k)==key for k in residents) else '已选'
                if badge == '已选':
                    note += ' · 常驻未启用'
            else:
                badge = '未选'
                note += ' · ' + tag
        children = [p for p in source.items if groups.manual.get(p['id']) == item['id']]
        total = item['count'] + sum(p['count'] for p in children)
        excluded = source.mix.get('excluded', {})
        hidden = sum(not any(k in source.selected and n not in excluded.get(str(k), ())
                             for k,n in groups.members((item['id'], name)))
                     for name in item.get('names', ())) if item['id'] in active else 0
        if item['id'] in active:
            hidden += sum(child['id'] not in source.selected or name in excluded.get(str(child['id']), ())
                          for child in children for name in child.get('names', ()))
        count = f'{max(0,total-hidden)}/{total} 个节点' if hidden else f'{total} 个节点'
        yield Tile(item['id'], captions[source_label(item)], item['id'] in active,
                   count + (' · '+usage if item.get('web') or report.used is not None else ''),
                   note, fraction, report.hint(), badge)


def visible(rows, current, width, *, text_width=0):
    """Center the reviewed item whenever the catalog overflows. The combo lists every item."""
    # Keep the whole date and quota visible, including on a tagged primary card.
    step = max(200, text_width + 34)  # two 10px insets, borders, rounding and gap
    count = min(len(rows), max(1, min(4, int((width+10)/step))))
    pos = next((i for i,x in enumerate(rows) if x.identity == current), 0)
    start = min(max(0, pos-(count-1)//2), len(rows)-count)
    return rows[start:start+count]


def preview_window(rows, current, width, text_width):
    """Keep all cards when they fit. The side controls only preview adjacent sources."""
    shown = visible(rows, current, width, text_width=text_width)
    if len(shown) == len(rows) or width < 280:
        return shown, 0, None, None
    gutter = 32
    shown = visible(rows, current, width - 2*gutter, text_width=text_width)
    first = rows.index(shown[0])
    end = first + len(shown)
    return (shown, gutter, rows[first-1].identity if first else None,
            rows[end].identity if end < len(rows) else None)


class SubscriptionStrip(PaintSurface):
    def __init__(self, parent, command):
        super().__init__(parent, 113, takefocus=True)
        self.rows = ()
        self.hits = {}
        self._edges = {}
        self.reviewed = self.hover = self.pressed = None
        self.live = self.disabled = self.focused = False
        self.command = command
        self.bind('<Motion>',lambda e:self._hover(self._hit(e)))
        self.bind('<Leave>',lambda _:self._hover(None))
        self.bind('<ButtonPress-1>', self._press)
        self.bind('<ButtonRelease-1>', self._release)
        self.bind('<FocusIn>',lambda _:self._focus(True))
        self.bind('<FocusOut>',lambda _:self._focus(False))
        for key in ('Left','Right','Home','End'):
            self.bind('<'+key+'>',self._move)

    def present(self, source, reviewed, live, disabled):
        self.present_rows(tuple(tiles(source)),reviewed,live,disabled)

    def with_hint(self, text):
        hint = next((row.hint for row in self.rows if row.identity == self.reviewed), '')
        return text + '\n' + hint if hint else text

    def present_rows(self, rows, reviewed, live, disabled):
        state = rows, reviewed, live, disabled
        if state == (self.rows,self.reviewed,self.live,self.disabled):
            return
        self.rows,self.reviewed,self.live,self.disabled = state
        self.pressed = self.hover = None
        self.hits.clear()
        self._edges.clear()
        self.configure(takefocus=not disabled and len(self.rows)>1,cursor='')
        self._schedule_paint()

    def _hit(self,event):
        if not self.disabled and 0<=event.y<self.winfo_height():
            for key,(x,y,x2,y2) in self._edges.items():
                if x<=event.x<x2 and y<=event.y<y2:
                    return key
            return next((k for k,(a,b) in self.hits.items() if a<=event.x<b), None)

    def _hover(self,key):
        if key == self.hover:
            return
        if self.hover is not None:
            self.restyle(self.hover,0)
        self.hover = key
        if key is not None:
            self.restyle(key,1)
        self.configure(cursor='hand2' if key is not None and len(self.rows)>1 else '')

    def _press(self,event):
        self.pressed = self._hit(event)
        if self.pressed is not None:
            self.focus_set()

    def _release(self,event):
        key,self.pressed = self.pressed,None
        if key is not None and key != self.reviewed and self._hit(event)==key:
            self.command(key)

    def _focus(self, value):
        self.focused = value
        if not value:
            self.pressed = None
        self._schedule_paint()

    def _move(self,event):
        if not self.rows or self.disabled:
            return 'break'
        selected = next((i for i,t in enumerate(self.rows) if t.identity == self.reviewed), 0)
        target = {'Left':selected-1,'Right':selected+1,'Home':0,'End':len(self.rows)-1}[event.keysym]
        if 0 <= target < len(self.rows) and target != selected:
            self.command(self.rows[target].identity)
        return 'break'

    def paint(self,width,height):
        self._edges.clear()
        if not self.rows or width<24:
            self.delete('all')
            self._faces.clear()
            self.hits.clear()
            return
        s,p = self.scale,self._palette
        longest = max(self.measure(line, FONT_SM) for row in self.rows for line in (row.detail, row.note))
        rows, gutter, before, after = preview_window(self.rows,self.reviewed,width/s,longest/s)
        inset = round(gutter*s)
        step = (width-2*inset+10*s)/len(rows)
        padding = (14 if step >= longest + 42*s else 10)*s
        old = self.find_all()
        self.hits, self._faces = {}, {}
        for target, icon, left in ((before, 'left', 0), (after, 'right', width-26*s)):
            if target is None:
                continue
            mid = height/2
            bounds = (left,mid-22*s,left+26*s,mid+22*s)
            if not self.disabled:
                self._edges[target] = bounds
            self.face(target, bounds, 12*s, (p['card_alt'], p['active_card']),
                      state=int(self.hover == target))
            stroke_icon(self, icon, left+4*s, mid-9*s, 18*s, p['muted' if self.disabled else 'chart'])
        for i,row in enumerate(rows):
            x, right = inset+round(i*step)+1, inset+round((i+1)*step-10*s)-1
            k = row.identity
            self.hits[k] = (x,right)
            chosen = k == self.reviewed
            fg = p['on_primary_container' if chosen else 'text']
            bg = p['active_card' if chosen else 'card_alt']
            border = p['active_border' if chosen else 'border']
            hover = mix_color(bg,p['chart'],.06) if chosen else p['card_hover']
            self.face(k,(x,1,right,height-1),14*s,(bg,hover),
                      outlines=(border,p['active_border']),state=int(self.hover==k))
            left,end = x+padding,right-padding
            status = row.pending or row.badge or (('使用中' if self.live else '已选') if row.checked else '未选')
            tone = ('chart' if row.pending else 'warn' if status in ('为空','部分载入','数量不符') else 'muted' if not row.checked else
                    'success' if self.live and status in ('使用中','已载入') else 'chart')
            badge = min(self.measure(status,FONT_SM) + 14*s, max(0,end-left-42*s))
            if row.checked or row.pending or tone == 'warn':
                draw_rounded_rect(self,end-badge,12*s,end,35*s,10*s,fill=mix_color(bg,p[tone],.12))
            self.label(end-badge/2,23*s,status,badge,FONT_SM,p[tone],anchor='center')
            stroke_icon(self,'sources',left,14*s,17*s,fg)
            self.label(left+24*s,23*s,row.label,end-left-badge-29*s,FONT_BOLD,fg)
            if chosen and self.focused and self.hover != k:
                draw_rounded_rect(self,x+4*s,11*s,x+7*s,35*s,2*s,fill=fg)
            self.label(left,50*s,row.detail,end-left,FONT_SM,p['text'])
            if row.ratio is not None:
                draw_rounded_rect(self,left,65*s,end,70*s,2*s,fill=p['border'])
                if row.ratio > 0:
                    draw_rounded_rect(self,left,65*s,min(end,left+max(4*s,(end-left)*row.ratio)),
                                      70*s,2*s,fill=p['warn' if row.ratio>=.9 else 'chart'])
            self.label(left,88*s,row.note,end-left,FONT_SM,p['muted'])
        if old:
            self.delete(*old)


def _distinct_labels(labels):
    from collections import Counter
    counts = Counter(label.casefold() for label in labels)
    return [f'#{i} {label}' if counts[label.casefold()] > 1 else label
            for i, label in enumerate(labels, 1)]


def profile_tiles(summary, mounted=(), status=None, residents=()):
    current = getattr(summary,'current',None)
    if type(getattr(current, 'identity', None)) is not int:
        return ()
    rows = []
    loads = {s.profile_id: s for s in status.sources} if status and status.profile_id == current.identity else {}
    items = (current,*catalog_others(summary))
    for item, label in zip(items, _distinct_labels([p.name for p in items])):
        usage = getattr(item, 'usage', None) or Subscription()
        local = getattr(item, 'local', False)
        used, fraction, date = usage.compact(web=not local)
        badge = '主配置' if item is current else ''
        hint = usage.hint()
        if item is not current and item.identity in mounted:
            load = loads.get(item.identity)
            badge = '已挂载'
            if load:
                if load.count is None:
                    badge = '待核对'
                elif load.count == 0:
                    badge = '为空'
                elif load.expected is None or load.reason:
                    badge = '待核对'
                else:
                    badge = ('部分载入' if load.count < load.expected else
                             '数量不符' if load.count > load.expected else '已载入')
                hint = '  '.join(filter(None, (load.detail()+'。',hint)))
        note = date or ('无订阅日期' if local else NO_DATE)
        if item.identity in residents:
            note += ' · 常驻'
        rows.append(Tile(item.identity,label,item is current or item.identity in mounted,
                         used if not local else '本地文件',
                         note,fraction,hint,badge))
    return tuple(rows)


def _draft_badges(state, local, pins):
    """Overlay the editor's draft without ever changing verified membership."""
    catalog = getattr(state, 'resident', None)
    old_pins = set(catalog.pins if catalog else ())
    old_local = set(catalog.local if catalog else state.extra_profile_ids)
    after = set(local) | set(pins) | {state.current_profile_id}
    before = old_local | old_pins | {state.current_profile_id}
    changes = {k: '待加入' if k in after else '待移除' for k in before ^ after}
    for k in old_pins ^ set(pins):
        if k in pins:
            changes[k] = '待设常驻'
        elif k in after:
            changes[k] = '待取消常驻'
    return changes


class ClassicSources:
    """The same fourth rail destination as standalone. Reviewing a tile never switches."""
    def __init__(self, app):
        import tkinter as tk
        from tkinter import ttk
        from ui_kit import CardFrame, NavRailItem, ScrollArea, PillButton, FONT, FONT_HERO
        self.app, self.reviewed = app,None
        self.rows = ()
        self._state = None
        nav = NavRailItem(app.rail,'sources','连接与订阅',command=lambda:app.select_page(6))
        app.nav_items.append(nav)
        page = tk.Frame(app.page_host,bd=0)
        app._bg_frames.append(page)
        app.pages.append(page)
        self.area = area = ScrollArea(page,bg_key='bg')
        area.pack(fill='both',expand=True)
        app._themed_widgets.extend((nav,area))
        def card():
            c = CardFrame(area.inner,padx=21,pady=16)
            c.pack(fill='x',padx=(0,7),pady=(0,12))
            app._themed_widgets.append(c)
            return c.body
        def label(parent,value,font=FONT_SM,muted=True):
            w=tk.Label(parent,text=value,anchor='w',justify='left',font=font,bd=0)
            app._wrap_text(w)
            w.pack(fill='x',pady=3)
            (app._muted_labels if muted else app._text_labels).append(w)
            return w
        def actions(parent,*items):
            r=tk.Frame(parent,bd=0)
            app._card_frames.append(r)
            r.pack(fill='x',pady=(8,0))
            buttons=[PillButton(r,text=t,command=cmd,variant='tonal' if i else 'primary',
                                padx=12,pady=6) for i,(t,cmd) in enumerate(items)]
            app._themed_widgets.extend(buttons)
            app._button_row(r,*buttons)
            return buttons
        top=card()
        self.title=label(top,'正在读取配置',FONT_HERO,False)
        self.status=label(top,'')
        actions(top,('全部节点',lambda:app.select_page(app.inventory.index)),
                ('连接设置',lambda:app.select_page(2,settings_section='connect')),
                ('刷新',self.reload))
        self.load_panel = tk.Frame(top, bd=0)
        app._card_frames.append(self.load_panel)
        self.load_note = label(self.load_panel,'')
        self.load_button, = actions(self.load_panel, ('补载附加来源',lambda:retry_hydration(app)))
        multi=card()
        label(multi,'多订阅同时启用',FONT_BOLD,False)
        self.multi_help=label(multi,'勾选附加订阅后点「应用多订阅到 FlClash」。换主订阅也想保留的来源，可设为常驻。')
        self.multisub_state = self._scan_key = None
        self.profile_vars = {}
        self.resident_vars = {}
        self.resident_open = False
        self._pending_draft = None
        self._drafts = {}
        self._unavailable_edits = None
        self._scan_pending = False
        self._preview_target = None
        self._preview_job = None
        self._pending_profiles = {}
        self.keep_private = tk.BooleanVar(multi, value=True)
        self.multisub_panel = tk.Frame(multi, bd=0)
        self.multisub_panel.pack(fill='x', pady=(4, 0))
        app._card_frames.append(self.multisub_panel)
        self.pin_button, = actions(multi, ('常驻订阅  ▸', self._toggle_residents))
        self.pin_button.set_variant('tonal')
        self.pin_panel = tk.Frame(multi, bd=0)
        self.pin_choices = tk.Frame(self.pin_panel, bd=0)
        app._card_frames.extend((self.pin_panel, self.pin_choices))
        label(self.pin_panel, '勾选后点「应用多订阅到 FlClash」并确认才生效。常驻来源只提供节点，作为主订阅时只载入一次。')
        self.pin_choices.pack(fill='x')
        app._themed_widgets.append(self)
        self.multisub_summary = label(multi,'正在核对当前主配置。',FONT_SM,False)
        self._waiting_for = None
        self.cancel_wait = PillButton(multi, text='取消等待', command=self._cancel_wait,
                                      variant='tonal', padx=12, pady=6)
        app._themed_widgets.append(self.cancel_wait)
        self.multisub_apply, self.undo_draft, self.multisub_restore = actions(
            multi, ('应用多订阅到 FlClash', self._apply_multisub), ('撤销勾选',self._discard_draft),
            ('还原之前的覆写', self._restore_multisub))
        self.undo_draft.configure(state='disabled')
        self.multisub_apply.configure(state='disabled')
        self.multisub_restore.configure(state='disabled')
        profiles=card()
        self.profiles_card=profiles.master
        self.count=label(profiles,'订阅用量预览',FONT_BOLD,False)
        self.strip=SubscriptionStrip(profiles,self.choose)
        self.strip.pack(fill='x',pady=(5,8))
        app._themed_widgets.append(self.strip)
        self.choice=ttk.Combobox(profiles,state='readonly',font=FONT)
        self.choice.pack(fill='x')
        area.protect_combobox(self.choice)
        self.choice.bind('<<ComboboxSelected>>',self.pick)
        for widget in (self.strip, self.choice):
            widget.bind('<Escape>', self._return_to_primary, add='+')
        self.note=label(profiles,'')
        extra=card()
        self.extra=label(extra,'运行来源',FONT_BOLD,False)
        self.more=label(extra,'')
        actions(extra,('导入到独立模式',lambda:app.inventory.repair_sources()),
                ('切换到独立代理',lambda:app.switch_client_mode()))
        label(extra,'导入会先让你确认，再切换到独立模式，加密保存缺少的订阅和本地节点。不会修改 FlClash。')

    def reload(self):
        self._scan_key = None
        self.app._subscription_due=0
        self.app.launch('refresh')
        self.refresh()

    def apply_theme(self, palette):
        for check in self.multisub_panel.winfo_children() + self.pin_choices.winfo_children():
            check.configure(bg=palette['card'], fg=palette['text'], selectcolor=palette['card'],
                            activebackground=palette['card_hover'], activeforeground=palette['text'],
                            disabledforeground=palette['muted'], highlightbackground=palette['card'],
                            highlightcolor=palette['active_border'])

    def _toggle_residents(self):
        self.resident_open = not self.resident_open
        if self.resident_open:
            self.pin_panel.pack(fill='x', before=self.multisub_summary, pady=(5, 0))
        else:
            self.pin_panel.pack_forget()
        self._update_multisub()

    def _source_clicked(self, key):
        if key not in self.resident_vars or not self.resident_vars[key].get():
            return self._update_multisub()
        # The top row shows effective membership. Opening it must never
        # silently remove a source from every other main subscription.
        self._effective.set(True)
        if not self.resident_open:
            self._toggle_residents()
        self._pin_widgets[key].focus_set()

    def _draft_edits(self):
        state = self.multisub_state
        if state is None:
            return self._pending_draft
        catalog = getattr(state, "resident", None)
        local = set(catalog.local if catalog else state.extra_profile_ids)
        pins = set(catalog.pins if catalog else ())
        def edits(widgets, current, *, main=None):
            return {key:var.get() for key, var in widgets.items()
                    if key != main and var.get() != (key in current)}
        keep = self.keep_private.get()
        local_changes = edits(self.profile_vars, local, main=state.current_profile_id)
        pin_changes = edits(self.resident_vars, pins)
        keep_change = keep if keep != state.keep_private else None
        held = getattr(self,'_unavailable_edits',None)
        if held and held[0] == state.current_profile_id:
            local_changes.update(held[1])
            pin_changes.update(held[2])
            if held[3] is not None:
                keep_change = held[3]
        if local_changes or pin_changes or keep_change is not None:
            return (state.current_profile_id, local_changes, pin_changes, keep_change)

    def _remember_draft(self, identity):
        """In-session checkbox edits belong only to the main that was on screen."""
        draft = self._draft_edits()
        if draft:
            self._drafts[draft[0]] = draft
        elif self.multisub_state is not None:
            self._drafts.pop(self.multisub_state.current_profile_id, None)
        self._pending_draft = self._drafts.pop(identity, None)

    def _discard_draft(self):
        state = self.multisub_state
        if state and getattr(self.app,'override_cancel',None) is None and self._draft_edits():
            self._drafts.pop(state.current_profile_id, None)
            self._pending_draft = None
            self._show_multisub(state)

    def _show_multisub(self, state, *, draft=None):
        import tkinter as tk
        panel = self.multisub_panel
        for child in panel.winfo_children() + self.pin_choices.winfo_children():
            child.destroy()
        self.profile_vars.clear()
        self.resident_vars.clear()
        self._unavailable_edits = None
        self._pin_widgets, self._source_rows = {}, {}
        self._effective = tk.BooleanVar(panel, value=True)
        catalog = getattr(state, "resident", None)
        self.pin_button.configure(state='normal' if catalog and catalog.recipients[0].ready else 'disabled')
        self.multisub_state = state
        if hasattr(self,'multi_help'):
            if state is None:
                for row in (self.multi_help, self.pin_button.master, self.pin_panel, self.multisub_apply.master):
                    row.pack_forget()
            elif not self.multi_help.winfo_manager():
                self.multi_help.pack(fill='x',before=panel,pady=3)
                self.pin_button.master.pack(fill='x',before=self.multisub_summary,pady=(8,0))
                if self.resident_open:
                    self.pin_panel.pack(fill='x',before=self.multisub_summary,pady=(5,0))
                self.multisub_apply.master.pack(fill='x',pady=(8,0))
        if state is None:
            self._set_pending_profiles({})
            if hasattr(self,'undo_draft'):
                self.undo_draft.configure(state='disabled')
            self.pin_button.set_text('设置常驻订阅  ' + ('▾' if self.resident_open else '▸'))
            self.multisub_apply.configure(state='disabled')
            self.multisub_restore.configure(state='disabled')
            self.multisub_summary.configure(text='请核对本机 FlClash 的当前配置，然后点「刷新」。')
            return

        def check(text, variable, disabled=False, parent=panel, *, command=None):
            widget = tk.Checkbutton(parent, text=text, variable=variable, command=command or self._update_multisub,
                                    font=FONT_SM, anchor='w', justify='left', bd=0,
                                    state='disabled' if disabled else 'normal')
            widget.pack(fill='x', pady=2)
            def wrap(event):
                width = max(96, event.width - 40)
                if str(widget.cget('wraplength')) != str(width):
                    widget.configure(wraplength=width)
            widget.bind('<Configure>', wrap)
            return widget

        profiles = sorted(state.profiles, key=lambda p: p.identity != state.current_profile_id)
        for p, name in zip(profiles, _distinct_labels([p.name for p in profiles])):
            current = p.identity == state.current_profile_id
            mounted = p.identity in state.extra_profile_ids
            pinned = bool(catalog and p.identity in catalog.pins)
            local = p.identity in catalog.local if catalog else mounted
            var = self.profile_vars[p.identity] = tk.BooleanVar(panel, value=current or local)
            count = f'本地配置 {p.node_count} 个节点' if p.available else '无法读取节点'
            row = check(f'{name} · {count}', var, command=lambda k=p.identity: self._source_clicked(k))
            keep_local = None
            if catalog and catalog.recipients[0].ready:
                pin = self.resident_vars[p.identity] = tk.BooleanVar(panel, value=pinned)
                self._pin_widgets[p.identity] = check(f'{name} · {count}', pin,
                                                     not pinned and not p.node_count, self.pin_choices)
                if not current:
                    keep_local = check(f'    取消常驻后，仍在此主订阅中使用 {name}', var, False, self.pin_choices)
                    keep_local.pack_forget()
            self._source_rows[p.identity] = (p, name, count, row, keep_local)
        self.keep_private.set(state.keep_private)
        if draft and draft[0] == state.current_profile_id:
            # Replay only explicit edits for the same main profile. The
            # refreshed file list and all unaffected controls stay current.
            unavailable = [{}, {}]
            for i, (edits, variables) in enumerate(((draft[1], self.profile_vars), (draft[2], self.resident_vars))):
                for key, value in edits.items():
                    if key in variables:
                        variables[key].set(value)
                    else:
                        unavailable[i][key] = value
            if draft[3] is not None and state.private_count:
                self.keep_private.set(draft[3])
            keep = draft[3] if not state.private_count else None
            if any(unavailable) or keep is not None:
                self._unavailable_edits = (draft[0], *unavailable, keep)
        if state.private_count:
            check(f'保留 {state.private_count} 个自建来源，节点直接加入策略组', self.keep_private)
        if isinstance(getattr(self.app, 'palette', None), dict):
            self.apply_theme(self.app.palette)
        self._update_multisub()

    def _show_membership(self, pins):
        state = self.multisub_state
        former = getattr(getattr(state, 'resident', None), 'pins', ())
        for key, (source, name, count, row, keep) in self._source_rows.items():
            current = key == state.current_profile_id
            pinned = key in pins
            local = self.profile_vars[key]
            if keep is not None:
                # Keep this choice visible at the moment a resident is
                # unpinned. It affects only the displayed main subscription.
                show_keep = pinned or key in former
                if show_keep and not keep.winfo_manager():
                    keep.pack(after=self._pin_widgets[key], fill='x', pady=(0, 3))
                elif not show_keep and keep.winfo_manager():
                    keep.pack_forget()
                keep.configure(text=(f'以后取消常驻时，仍在此主订阅中使用 {name}' if pinned else
                                     f'本次取消常驻后，仍在此主订阅中使用 {name}'),
                               state='normal' if local.get() or source.node_count else 'disabled')
            if current:
                tag = ' · 主订阅' + (' · 常驻' if pinned else '')
            elif pinned:
                tag = ' · 常驻（点击管理）'
            else:
                tag = ' · 随当前主订阅' if local.get() else ''
            disabled = current or (not pinned and not local.get() and not (source.available and source.node_count))
            presentation = (tag, disabled)
            if getattr(row, '_membership', None) != presentation:
                row._membership = presentation
                row.configure(text=f'{name}{tag} · {count}', state='disabled' if disabled else 'normal',
                              variable=self._effective if pinned else local)

    def _update_multisub(self):
        state = self.multisub_state
        if state is None:
            return
        extras = tuple(p for p in state.profiles
                       if p.identity != state.current_profile_id and self.profile_vars[p.identity].get())
        ids = tuple(p.identity for p in extras)
        catalog = getattr(state, "resident", None)
        pins = tuple(k for k, var in self.resident_vars.items() if var.get())
        self._show_membership(pins)
        arrow = '▾' if self.resident_open else '▸'
        self.pin_button.set_text(f'常驻订阅 · {len(pins)} 份  {arrow}' if pins else f'设置常驻订阅  {arrow}')
        loaded = set(ids) | set(pins) | {state.current_profile_id}
        keep, flatten = self.keep_private.get(), bool(state.private_count)
        local_pending = getattr(catalog, 'local_pending', False)
        changed = (local_pending or set(ids) != set(catalog.local if catalog else state.extra_profile_ids)
                   or (bool(self.resident_vars) and (set(pins) != set(catalog.pins) or catalog.pending))
                   or (flatten and (not state.flatten_private or keep != state.keep_private)))
        valid = state.current.available and all(p.available and p.node_count for p in state.profiles
                                                 if p.identity in loaded and p.identity != state.current_profile_id)
        scanning = getattr(self, '_scan_pending', False)
        idle = getattr(self.app, 'override_cancel', None) is None and not scanning
        can_apply = callable(getattr(self.app, 'apply_classic_multisub', None))
        ready = valid and changed and idle and can_apply
        restore = state.managed and idle and callable(getattr(self.app, 'configure_override', None))
        self.multisub_apply.configure(state='normal' if ready else 'disabled')
        self.multisub_restore.configure(state='normal' if restore else 'disabled')
        if hasattr(self, 'undo_draft'):
            self.undo_draft.configure(state='normal' if idle and self._draft_edits() else 'disabled')
        count = sum(p.node_count for p in state.profiles if p.identity in loaded)
        summary = ('待应用' if changed else '当前配置') + f' · 已选 {len(loaded)} 份订阅 · 本地共 {count} 个节点'
        if scanning:
            summary += ' · 正在核对本机来源'
        elif not idle:
            summary += ' · 正在更新覆写'
        elif not changed and valid:
            summary += ' · 勾选未变'
        if not state.managed:
            summary += ' · 暂无本软件的覆写可还原'
        if getattr(self, '_drafts', None):
            summary += '\n其他主订阅的未应用勾选已暂存，切回后可继续编辑。'
        if getattr(self,'_unavailable_edits',None):
            summary += '\n部分来源暂不可用，对应勾选只保留在本次会话中，不参与本次应用。'
        if pins:
            summary += '\n常驻 · ' + '、'.join(p.name for p in state.profiles if p.identity in pins)
            summary += '。可在策略组的「主备来源」设为首选。'
        if self.resident_vars:
            removed = set(catalog.pins).difference(pins, (state.current_profile_id,))
            if set(catalog.pins).difference(pins):
                summary += '\n取消常驻可能影响其他主订阅，确认时可核对范围。'
            for p in state.profiles:
                if p.identity in removed:
                    if p.identity in ids:
                        effect = '仍在当前主配置使用' if p.identity in state.extra_profile_ids else '仅挂载到当前主配置'
                    else:
                        effect = '从当前主配置移除' if p.identity in state.extra_profile_ids else '当前主配置未挂载'
                    summary += f'\n取消常驻 · {p.name} · {effect}'
            if state.current_profile_id in catalog.pins and state.current_profile_id not in pins:
                summary += '\n当前主订阅取消常驻后仍为主订阅。'
        if catalog and catalog.pending and pins:
            if catalog.needs_sync(ids, pins):
                summary += '\n部分主订阅的常驻设置待同步，确认后将一并更新。'
            else:
                summary += '\n本次仅更新当前组合，其他主订阅的常驻设置仍待同步。'
        if local_pending:
            summary += '\n节点或名称有变化，确认后会更新当前组合。'
        if catalog and set(catalog.pins) - self.resident_vars.keys() and self.resident_vars:
            summary += '\n有常驻订阅已移除，确认应用后会清理它的挂载记录。'
        if not catalog or not catalog.recipients[0].ready:
            summary += '\n当前配置暂时无法核对常驻设置，请检查主订阅和原覆写后刷新。'
        if flatten:
            if keep:
                summary += '\n自建节点另计。应用后可在策略组直接选择。'
            elif state.flatten_private and not state.keep_private:
                summary += '\n本配置已排除自建来源，原文件仍保留。'
            else:
                summary += '\n应用后将从本配置移除自建来源，原文件仍保留。'
        if not valid:
            summary += '\n请刷新主配置或取消勾选不可用的订阅。'
        elif not can_apply:
            summary += '\n当前版本缺少多订阅确认入口，暂时只能预览。'
        self.multisub_summary.configure(text=summary)
        self._set_pending_profiles(_draft_badges(state, ids, pins) if changed else {})
        if ready:
            return ids, keep, flatten, pins if self.resident_vars and (pins or catalog.pins) else None

    def _apply_multisub(self):
        draft = self._update_multisub()
        if draft is None:
            return
        ids, keep, flatten, pins = draft
        try:
            plan = self.multisub_state.make_plan(ids, keep_private=keep, flatten_private=flatten,
                                                 resident_ids=pins)
        except ValueError as exc:
            self.multisub_summary.configure(text=str(exc))
            self.multisub_apply.configure(state='disabled')
            return
        self.app.apply_classic_multisub(plan)
        self._watch_override()

    def _restore_multisub(self):
        if (self.multisub_state and self.multisub_state.managed and not getattr(self,'_scan_pending',False)
                and getattr(self.app, 'override_cancel', None) is None
                and callable(getattr(self.app, 'configure_override', None))):
            self.app.configure_override(restore=True, restore_preview=self.multisub_state)
            self._watch_override()

    def _cancel_wait(self):
        token = self._waiting_for
        if token is not None and token is self.app.override_cancel:
            token.set()
            self.cancel_wait.configure(state='disabled')
            self.multisub_summary.configure(text='正在结束等待。已保存的更改会保留，已退出的 FlClash 会尝试重新启动。')

    def _watch_override(self):
        # The confirmation dialog may have been cancelled. Keep the draft then.
        if getattr(self.app, 'override_cancel', None) is not None:
            token = self._waiting_for = self.app.override_cancel
            self._scan_key = None
            # Reapply only explicit edits to the same main, including after a
            # failed restore. A successful apply already matches them.
            self._pending_draft = self._draft_edits()
            self._show_multisub(None)
            last = self.app._client_progress or '正在核对附加订阅…'
            self.multisub_summary.configure(text=last)
            self.cancel_wait.configure(state='normal')
            self.cancel_wait.pack(anchor='w', pady=(8, 0))

            def wait():
                nonlocal last
                if self._waiting_for is not token:
                    return
                if self.app.override_cancel is not token:
                    self._waiting_for = None
                    self.cancel_wait.pack_forget()
                    self.refresh()
                else:
                    message = self.app._client_progress
                    if message and message != last and not token.is_set():
                        last = message
                        self.multisub_summary.configure(text=last)
                    self.multisub_panel.after(300, wait)
            self.multisub_panel.after(300, wait)

    def _refresh_multisub(self, summary):
        from queue import SimpleQueue
        from threading import Thread
        current = getattr(summary, 'current', None)
        identity = getattr(current, 'identity', None)
        others = catalog_others(summary) if type(identity) is int else ()
        key = (identity, getattr(current, 'name', None),
               tuple((p.identity, p.name) for p in others), getattr(self.app, 'generation', None),
               getattr(summary, "catalog_stamp", 0))
        if key == self._scan_key or getattr(self.app, 'override_cancel', None) is not None:
            return
        self._remember_draft(identity)
        self._scan_key = key
        self._scan_pending = type(identity) is int
        keep_editor = bool(self.multisub_state and self.multisub_state.current_profile_id == identity)
        if not keep_editor:
            self._show_multisub(None)
        if type(identity) is not int:
            return
        if keep_editor:
            self._update_multisub()
        else:
            self.multisub_summary.configure(text='正在读取本机订阅节点…')

        # Parsing all saved YAMLs can be expensive. Only the Tk thread touches
        # widgets. A late reply cannot replace a newer profile or manual reload.
        result = SimpleQueue()
        def read():
            try:
                from classic_multisub import inspect_classic_sources
                from flclash_setup import find_root
                state = inspect_classic_sources(find_root(), identity)
            except Exception:
                # Errors may contain local paths or private YAML fragments.
                state = None
            result.put(state)

        def finish():
            if self._scan_key is not key:
                return
            if result.empty():
                self.multisub_panel.after(75, finish)
                return
            state = result.get()
            self._scan_pending = False
            if keep_editor:
                # Include gestures that finished during the background read.
                self._pending_draft = self._draft_edits()
            if state is not None and state == self.multisub_state:
                self._update_multisub()
            else:
                self._replace_editor(state)
            if state is not None:
                self._pending_draft = None
            self.refresh()
            if self._preview_target is not None:
                self._queue_preview()
        try:
            Thread(target=read, daemon=True).start()
        except (OSError, RuntimeError):
            self._scan_pending = False
            self._show_multisub(None)
            self.multisub_summary.configure(text='暂时无法读取，请点「刷新」重试。')
            return
        self.multisub_panel.after(75, finish)

    def _replace_editor(self,state):
        focused = str(self.area.tk.call('focus'))
        candidates = {(kind,key):widget for key,(_,_,_,row,keep) in self._source_rows.items()
                      for kind,widget in (('source',row),('keep',keep),('pin',self._pin_widgets.get(key)))
                      if widget is not None}
        old = next((key for key,widget in candidates.items() if str(widget)==focused),None)
        self._show_multisub(state, draft=self._pending_draft)
        if old and old[1] in self._source_rows:
            kind,key=old
            row,keep=self._source_rows[key][3:]
            target={'source':row,'keep':keep,'pin':self._pin_widgets.get(key)}[kind]
            if target is not None and target.winfo_manager() and str(target.cget('state'))!='disabled':
                target.focus_set()

    def reveal_selection(self, identity):
        self._preview_target = identity
        self._queue_preview()

    def _queue_preview(self, retries=3):
        # A newly packed page can still be 1x1 at the first idle. Let the
        # scroll area's deferred width and wrapped labels settle first.
        if self._preview_job is not None:
            self.area.after_cancel(self._preview_job)
        self._preview_job = self.area.after(40, self._reveal_preview, retries)

    def _reveal_preview(self, retries):
        self._preview_job = None
        if (self._preview_target is None or self._preview_target != self.reviewed or
                self.app.active_page != 6 or not self.rows):
            self._preview_target = None
            return
        if retries and (not self.profiles_card.winfo_ismapped() or self.profiles_card.winfo_height() <= 1):
            self._queue_preview(retries-1)
            return
        self.area.reveal(self.profiles_card)
        if not self._scan_pending:
            self._preview_target = None

    def pick(self,_=None):
        idx=self.choice.current()
        if 0<=idx<len(self.rows):
            self.choose(self.rows[idx].identity)

    def _return_to_primary(self, _event=None):
        # The first tile is the current FlClash profile, including profile ID 0.
        if self.rows and not self.strip.disabled and self.reviewed != self.rows[0].identity:
            self.choose(self.rows[0].identity)
        return 'break'

    def choose(self,identity):
        self.reviewed=identity
        self.refresh()

    def refresh(self):
        from subscription_summary import _display_name
        from monitor import _proxy_node
        app=self.app
        syncing=bool(getattr(app,'_profile_confirming',False))
        connected=bool(getattr(app,'data',None) and not syncing and not getattr(app,'connection_stale',False))
        summary = getattr(app,'_home_subscription',None)
        if hasattr(self, 'multisub_panel'):
            self._refresh_multisub(summary)
        status = hydration_status(app)
        current = getattr(getattr(summary, 'current', None), 'identity', None)
        # hydration_status validates the live endpoint and profile. Preserve its
        # pre-catalog recheck prompt even if the first UI summary is not ready.
        mounts = getattr(self, 'multisub_state', None)
        mounted = mounts.extra_profile_ids if mounts and mounts.current_profile_id == current else ()
        if status and status.sources:
            mounted = tuple(s.profile_id for s in status.sources if s.profile_id is not None)
        residents = getattr(getattr(mounts,'resident',None),'pins',()) if mounts and mounts.current_profile_id == current else ()
        rows=self.rows=profile_tiles(summary, mounted, status, residents)
        if self.reviewed not in {r.identity for r in rows}:
            self.reviewed=rows[0].identity if rows else None
        active=rows[0].label if rows else '待核对'
        nodes=[n for n in app.data if _proxy_node(app.data,n)] if connected else []
        tracked = {s.name for s in status.sources if s.profile_id is not None and s.count} if status else set()
        providers=sorted({raw for n in nodes if isinstance(raw:=app.data[n].get('provider-name'),str)
                          and raw and raw != 'default' and raw not in tracked})
        extra=_distinct_labels([_display_name(raw,i,True) for i,raw in enumerate(providers,1)])
        state = (rows,self.reviewed,connected,len(nodes),tuple(extra),status,syncing)
        if state == self._state:
            return
        self._state = state
        self.title.configure(text=('正在同步新订阅' if syncing else 'FlClash 已连接' if connected and rows else
                                   '已连接代理核心' if connected else '等待连接 FlClash'))
        self.status.configure(text=f'当前配置 · {active}    运行节点 {len(nodes)} 个' if connected else
                              '正在核对当前订阅与运行节点…' if syncing else
                              '请连接本机 FlClash，再点「刷新」核对订阅。')
        if hasattr(self, 'load_button'):
            retry = bool(status and status.needs_check)
            if retry:
                self.load_button.set_text(status.action_label)
            self.load_button.configure(state='normal' if retry else 'disabled')
            action_row = self.load_button.master
            if retry and not action_row.winfo_manager():
                action_row.pack(fill='x', pady=(8,0))
            elif not retry:
                action_row.pack_forget()
            lines = []
            if status:
                lines.append(status.short_hint())
                if retry:
                    for source in status.sources:
                        if source.reason or not source.count or source.count != source.expected:
                            lines.append(' · '.join(filter(None, (source.name, source.detail(), source.reason))))
                    if hint := status.action_hint():
                        lines.append(hint)
                elif status.sources:
                    lines.append('    '.join(f'{s.name} {s.count} 个' for s in status.sources))
            elif mounted:
                lines.append('附加来源待核实，请连接本机 FlClash 后刷新。')
            self.load_note.configure(text='\n'.join(lines))
            if lines:
                self.load_panel.pack(fill='x', pady=(6,0))
            else:
                self.load_panel.pack_forget()
        self.count.configure(text=f'配置与用量预览 · {len(rows)} 份' if rows else '配置与用量预览')
        self._present_profiles(connected)
        self.extra.configure(text=f'额外的节点来源 · {len(extra)} 个' if connected else '额外的节点来源')
        self.more.configure(text='、'.join(extra) if extra else
                            '运行列表中没有额外来源的节点。' if connected else '连接后可查看实际运行的节点提供器。')

    def _set_pending_profiles(self, pending):
        if pending == getattr(self, '_pending_profiles', None):
            return
        self._pending_profiles = pending
        if getattr(self, 'rows', ()):
            self._present_profiles(self.strip.live)

    def _present_profiles(self, connected):
        state = getattr(self, 'multisub_state', None)
        pending = (getattr(self, '_pending_profiles', {}) if self.rows and state and
                   state.current_profile_id == self.rows[0].identity else {})
        rows = tuple(replace(row, pending=pending[row.identity]) if row.identity in pending else row
                     for row in self.rows)
        self.strip.present_rows(rows, self.reviewed, connected, not rows)
        self.choice.configure(values=tuple(r.label+' · '+(r.pending or r.badge or '未启用') for r in rows),
                              state='readonly' if rows else 'disabled')
        if rows:
            if not self.strip.winfo_manager():
                self.strip.pack(fill='x',pady=(5,8),before=self.note)
                self.choice.pack(fill='x',before=self.note)
            idx=next(i for i,r in enumerate(rows) if r.identity==self.reviewed)
            self.choice.current(idx)
            note = (f'当前状态为「{rows[idx].badge or "未启用"}」。点击「应用多订阅到 FlClash」并确认后生效。' if rows[idx].pending else
                    '主配置由 FlClash 管理。点击卡片只预览，不会换线。' if idx==0 else
                    '已配置附加来源，实际载入情况待核对。' if rows[idx].badge=='已挂载' else
                    '请在上方核对附加来源。' if rows[idx].badge in ('为空','部分载入','数量不符','待核对') else
                    '已载入主配置，点击卡片不会换线。' if rows[idx].checked else
                    '正在预览未启用的配置。可在上方「多订阅同时启用」中勾选并应用。')
            self.note.configure(text=self.strip.with_hint(note))
        else:
            self.strip.pack_forget()
            self.choice.pack_forget()
            self.choice.set('')
            self.note.configure(text='暂未读取 FlClash 的本地配置。仍可在「全部节点」查看运行中的节点。' if connected
                                else '连接 FlClash 后可查看订阅用量和日期。')

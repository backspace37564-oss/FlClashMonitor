"""Subscription previews share the dashboard's units and never connect on click."""
from dataclasses import dataclass, replace
from classic_multisub import hydration_status, retry_hydration
from subscription_summary import NO_DATE, Subscription, catalog_others, profile_label
from overview_state import ActionState, viewport_density
from page_deck import parked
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
    relationship: str = ''

    @property
    def anomaly(self):
        return self.badge if self.badge in ('为空', '部分载入', '数量不符', '待核对') else ''


def _node_index(root, state, previous=None):
    """Worker only. Retain opaque IDs for equality, never YAML, URLs or node names."""
    import hashlib
    import json
    from classic_multisub import _config, _confirmed_config, _imported_node, _nodes
    index = {}
    for profile in state.profiles:
        if previous and profile.digest and previous.get(profile.identity, (None,))[0] == profile.digest:
            index[profile.identity] = previous[profile.identity][1]
            continue
        if not profile.available:
            continue
        try:
            nodes = _nodes(_config(_confirmed_config(root, profile)))
            identities = set()
            count = 0
            for count, raw in enumerate(nodes, 1):
                item = _imported_node(raw, count)
                # Aliases are allocated independently by each recipient. Distinct
                # endpoint options (including auth and transport) remain distinct.
                if item.get('server') or item.get('peers'):
                    item.pop('name', None)
                data = json.dumps(item, sort_keys=True, allow_nan=False, separators=(',', ':'))
                identities.add(hashlib.sha256(data.encode('ascii')).digest())
            if count == profile.node_count:
                index[profile.identity] = frozenset(identities)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            continue
    return index


def plan_counts(state, ids, index):
    """The plan covers local profiles. Legacy private providers are counted separately."""
    selected = {k for k in ids if k is not None}
    if state.current_profile_id is not None:
        selected.add(state.current_profile_id)
    profiles = {p.identity: p for p in state.profiles}
    entries = (sum(profiles[k].node_count for k in selected)
               if selected and all(k in profiles and profiles[k].available for k in selected) else None)
    unique = (len(set().union(*(index[k] for k in selected)))
              if entries is not None and selected <= index.keys() else None)
    return len(selected), entries, unique


def _count_text(sources, entries, unique):
    rows = f'{entries} 条节点记录' if entries is not None else '节点条目待核对'
    nodes = f'{unique} 个唯一节点' if unique is not None else '唯一节点数待核对'
    return f'{sources} 个来源 · {rows} · {nodes}'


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
        count = f'已选 {max(0,total-hidden)} 个 · 共 {total} 条' if hidden else f'{total} 个节点'
        label = captions[source_label(item)]
        if not label.startswith(f"#{item['number']} "):
            label = f"#{item['number']} {label}"
        yield Tile(item['id'], label, item['id'] in active,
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


def selected_counts(source):
    """Count only the selected plan. Never merge independent nodes by name."""
    from standalone.source_groups import display
    groups = display(source)
    ids = set(source.selected)
    items = [p for p in source.items if p['id'] in ids]
    excluded = source.mix.get('excluded', {})
    sources = len({groups.owner(k) for k in ids})
    if len(items) != len(ids) or any(not p.get('names') for p in items):
        return sources, None, None
    hidden = groups.hidden(ids, excluded)
    entries = unique = 0
    for item in items:
        key = item['id']
        skipped = set(excluded.get(str(key), ()))
        for name in item['names']:
            if name not in skipped:
                entries += 1
                unique += (key, name) not in hidden
    return sources, entries, unique


class StandaloneActions:
    """Fixed sibling of the scroll area. The desktop retains all write authority."""
    def __init__(self, strip, app):
        import tkinter as tk
        from ui_kit import CardFrame, PillButton
        self.strip, self.app = strip, app
        self.pending = {}
        self._usage_full = self._usage_shown = ''
        self._detail_shown = self._detail_full = ''
        self._job = self._shown = None
        area = app.local_area
        page = area.master
        self.footer = CardFrame(page, padx=12, pady=6)
        self.footer.pack(side='bottom', fill='x', before=area, padx=(0, 7), pady=(4, 0))
        self.summary = tk.Label(self.footer.body, anchor='w', width=1, height=1, bd=0, font=FONT_BOLD)
        self.reason = tk.Label(self.footer.body, anchor='w', width=1, height=1, bd=0, font=FONT_SM)
        for line in (self.summary, self.reason):
            line.pack(fill='x', pady=1)
        row = self._row = tk.Frame(self.footer.body, bd=0)
        row.pack(fill='x', pady=(4, 0))
        self.use = PillButton(row, '使用此订阅', self._use, variant='primary', padx=10, pady=5)
        self.resident = PillButton(row, '设为常驻', self.stage, padx=10, pady=5)
        self.review = PillButton(row, '查看来源', self._review, padx=10, pady=5)
        app._button_row(row, self.use, self.resident, self.review)
        app._card_frames.append(row)
        app._text_labels.append(self.summary)
        app._muted_labels.append(self.reason)
        app._themed_widgets.extend((self.footer, self.use, self.resident, self.review))
        for widget in (self.footer, self.use, self.resident, self.review):
            widget.apply_theme(app.palette)
        row.configure(bg=app.palette['card'])
        self.summary.configure(bg=app.palette['card'], fg=app.palette['text'])
        self.reason.configure(bg=app.palette['card'], fg=app.palette['muted'])
        # Both entry points must use the same staging and authority checks.
        self._old_resident_cmd = getattr(app.resident_btn, 'command', None)
        app.resident_btn.configure(command=self.stage)
        self._closed = False
        self._bindings = [(page, '<Configure>', page.bind('<Configure>', self._resize, add='+'))]
        if hasattr(app, 'switch_prompt'):
            for event in ('<Map>', '<Unmap>'):
                token = app.switch_prompt.bind(event, lambda _: self.queue(), add='+')
                self._bindings.append((app.switch_prompt, event, token))
        strip.bind('<Destroy>', self._destroy, add='+')
        for event, callback in (('<Map>', lambda _: self.queue()), ('<Unmap>', self._pause)):
            self._bindings.append((page, event, page.bind(event, callback, add='+')))
        self._density(page.winfo_height())

    def _destroy(self, _):
        if self._closed:
            return
        self._closed = True
        for widget, event, token in self._bindings:
            if token and widget.winfo_exists():
                widget.unbind(event, token)
        self._bindings.clear()
        self._pause()
        app = self.app
        if getattr(self, '_old_resident_cmd', None) is not None and app.resident_btn.winfo_exists():
            app.resident_btn.configure(command=self._old_resident_cmd)
        for group, items in (
            (app._card_frames, (self._row,)),
            (app._text_labels, (self.summary,)),
            (app._muted_labels, (self.reason,)),
            (app._themed_widgets, (self.footer, self.use, self.resident, self.review)),
        ):
            for item in items:
                while item in group:
                    group.remove(item)
        if self.footer.winfo_exists():
            self.footer.destroy()
        if getattr(self.strip, 'action_bar', None) is self:
            self.strip.action_bar = None

    def _resize(self, event):
        if not self._closed and event.widget is self.footer.master:
            self._density(event.height)

    def _density(self, height):
        if height <= 1:
            return
        compact = viewport_density(height, self.strip.scale) >= 1
        if compact != self.strip.compact:
            self.strip.set_compact(compact)
            self.queue()

    def _pause(self, _event=None):
        if self._job is not None:
            self.strip.after_cancel(self._job)
            self._job = None

    def queue(self):
        # Desktop updates the selection, button eligibility and prompt after
        # presenting the tiles. Coalesce them into a single projection.
        if (not self._closed and self._job is None and not parked(self.footer.master)
                and self.footer.master.winfo_viewable()):
            self._job = self.strip.after_idle(self.sync)

    def _identity(self):
        app = self.app
        store = app.backend.sources
        return (id(store), store.revision, app._source_target_id, app._source_shown,
                id(app.backend.core), getattr(app, 'generation', None))

    def _target(self):
        if self._closed:
            return None
        app = self.app
        if (not app.independent or app.local_task or self.strip.disabled
                or getattr(app, '_switch_offer', None) or self._shown != self._identity()
                or app.backend.sources.recovery_required):
            self.queue()
            return None
        return app._source_target()

    def _review(self):
        if self._closed:
            return
        app = self.app
        if getattr(app, '_switch_offer', None):
            app.local_area.reveal(app.switch_prompt)
        elif self.strip.rows:
            app.local_area.reveal(app.source_card)
        else:
            app.local_area.reveal(app.add_card)

    def _use(self):
        if self._closed:
            return
        item = self._target()
        if not item:
            return
        key = item['id']
        if key not in self.pending:
            if not self.app.use_btn._disabled:
                self.app._use_selected()
                self.queue()
            return
        if self.app.resident_btn._disabled:
            return
        enabled, stamp = self.pending[key]
        if stamp != self._shown:
            self.pending[key] = (enabled, self._shown)
            self._refresh_now()
            return
        if enabled != (key in self.app.backend.sources.resident_ids):
            self.app._toggle_resident()

    def stage(self):
        if self._closed:
            return
        from standalone.resident import change
        item = self._target()
        if not item or self.app.resident_btn._disabled:
            return
        store, key = self.app.backend.sources, item['id']
        if key in self.pending:
            self.pending.pop(key)
        else:
            enabled = key not in store.resident_ids
            _, ids, _ = change(store, key, enabled)
            if tuple(ids) == tuple(store.selected):
                self.app._toggle_resident()
                return
            self.pending[key] = (enabled, self._shown)
        self._refresh_now()

    def _refresh_now(self):
        if self._job is not None:
            self.strip.after_cancel(self._job)
        self.sync()

    def sync(self):
        if self._closed:
            return
        self._job = None
        if parked(self.footer.master):
            return
        app = self.app
        store = app.backend.sources
        key = app._source_target_id
        self._shown = self._identity()
        by_id = {p['id']: p for p in store.items}
        for identity, (enabled, _) in tuple(self.pending.items()):
            if identity not in by_id or enabled == (identity in store.resident_ids):
                self.pending.pop(identity)
        draft = self.pending.get(key)
        if getattr(app, '_switch_offer', None):
            reason, code = '请先核对当前切换提议。', 'offer'
        elif app.local_task or self.strip.disabled or store.recovery_required:
            reason, code = app.local_task or '请先核对连接和订阅目录。', 'busy'
        elif key not in by_id:
            reason, code = '添加来源后可以选择主订阅。', 'empty'
        elif draft and app._has_inventory_draft():
            reason, code = '请先应用或撤销「全部节点」中的勾选。', 'inventory'
        elif draft and draft[1] != self._shown:
            reason, code = '来源或会话已变化，先重新核对，再应用。', ''
        elif draft:
            reason = ('待设常驻 · 待加入当前组合' if draft[0] else '待取消常驻 · 待移出当前组合')
            code = ''
        elif app.use_btn._disabled:
            reason, code = '当前选择已生效。可管理常驻或预览其他来源。', 'unchanged'
        else:
            reason, code = '预览不会换线。使用此来源前请核对当前组合。', ''
        blocked = code in ('offer', 'busy', 'empty')
        enabled = not blocked and (not app.resident_btn._disabled and code != 'inventory'
                                   if draft else not app.use_btn._disabled)
        self.action_state = ActionState(('resident' if draft else 'use', key), enabled, reason,
                                        code, app.local_task, self._shown, 'review')
        title = ('重新核对' if draft[1] != self._shown else '应用更改') if draft else app.use_btn.label.cget('text')
        self.use.configure(text=title, state='normal' if enabled else 'disabled')
        pin = '撤销更改' if draft else '取消常驻' if key in store.resident_ids else '设为常驻'
        self.resident.configure(text=pin, state='disabled' if blocked or app.resident_btn._disabled else 'normal')
        app.resident_btn.set_text(pin)
        self.review.set_text('查看提议' if code == 'offer' else '查看来源' if self.strip.rows else '添加来源')
        counts = selected_counts(store)
        providers = sum(bool(p.get('provider_key')) for p in store.items if p['id'] in store.selected)
        self.summary.configure(text='已选 ' + _count_text(*counts) + f' · {providers} 个本地提供器')
        number = f"#{by_id[key]['number']} · " if key in by_id else ''
        self.reason.configure(text=number + reason)
        # First import already has all three source actions. The fixed summary
        # should not present disabled subscription controls before a source exists.
        if code == 'empty' and not store.items:
            self._row.pack_forget()
            self.summary.configure(text='订阅保存在本机')
            self.reason.configure(text='从 FlClash 导入会创建独立副本，原有配置保持不变。')
        elif not self._row.winfo_manager():
            self._row.pack(fill='x', pady=(4, 0))
        # Preserve the complete explanation for the expanded view. Only
        # project the short line while the external viewport is constrained.
        usage = app.usage_label
        line = usage.cget('text')
        if line != self._usage_shown:
            self._usage_full = line.replace('取消常驻后立即从当前组合移除', '应用后取消常驻并移出当前组合').replace(
                '设为常驻后立即加入当前组合', '应用后设为常驻并加入当前组合')
        head, _, detail = self._usage_full.partition('\n')
        self._usage_shown = head if self.strip.compact else self._usage_full
        usage.configure(text=self._usage_shown)
        if hasattr(app, 'source_details'):
            original = app.source_details.cget('text')
            if original != self._detail_shown:
                self._detail_full = original
            self._detail_shown = '\n'.join(filter(None, (
                detail if self.strip.compact else '', self._detail_full)))
            app.source_details.configure(text=self._detail_shown)
        groups = store.display_groups
        changes = {groups.owner(k): ('待加入当前组合' if value else '待移出当前组合')
                   for k, (value, _) in self.pending.items() if k in by_id}
        rows = tuple(replace(row, pending=changes.get(row.identity, '')) for row in self.strip.rows)
        self.strip.present_rows(rows, self.strip.reviewed, self.strip.live, self.strip.disabled)


class SubscriptionStrip(PaintSurface):
    def __init__(self, parent, command):
        super().__init__(parent, 113, takefocus=True)
        self.rows = ()
        self.hits = {}
        self._edges = {}
        self.reviewed = self.hover = self.pressed = None
        self.live = self.disabled = self.focused = False
        self.command = command
        self.compact = False
        self.action_bar = None
        self.bind('<Motion>',lambda e:self._hover(self._hit(e)))
        self.bind('<Leave>',lambda _:self._hover(None))
        self.bind('<ButtonPress-1>', self._press)
        self.bind('<ButtonRelease-1>', self._release)
        self.bind('<FocusIn>',lambda _:self._focus(True))
        self.bind('<FocusOut>',lambda _:self._focus(False))
        for key in ('Left','Right','Home','End'):
            self.bind('<'+key+'>',self._move)

    def set_animation_enabled(self, enabled):
        self.set_hover_enabled(enabled)

    def _animate_hover(self, key, state):
        snapshot = self.rows
        self.hover_face(key, state, lambda: self.rows is snapshot and (key in self.hits or key in self._edges))

    def set_compact(self, compact):
        if bool(compact) != self.compact:
            self.compact = bool(compact)
            self.configure(height=round((68 if compact else 113) * self.scale))
            self._schedule_paint()

    def attach_standalone(self, app):
        if self.action_bar is None:
            self.action_bar = StandaloneActions(self, app)
        return self.action_bar

    @property
    def has_draft(self):
        return bool(self.action_bar and self.action_bar.pending)

    def present(self, source, reviewed, live, disabled):
        self.present_rows(tuple(tiles(source)),reviewed,live,disabled)
        app = getattr(self.command, '__self__', None)
        if app is not None and getattr(app, 'strip', None) is self and hasattr(app, 'local_area'):
            self.attach_standalone(app).queue()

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
            self._animate_hover(self.hover, 0)
        self.hover = key
        if key is not None:
            self._animate_hover(key, 1)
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
        compact = self.compact or height < 90*s
        longest = max(self.measure(line, FONT_SM) for row in self.rows
                      for line in ((row.pending or row.detail,) if compact else (row.detail, row.note)))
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
            if chosen and self.focused:
                self.surface(None, (x+2, 3, right-2, height-3), 12*s, "", border, 2)
            left,end = x+padding,right-padding
            status = row.relationship or row.badge or ('已选' if row.checked else '未选')
            tone = 'chart' if row.checked else 'muted'
            badge = min(self.measure(status,FONT_SM) + 14*s, max(0,end-left-42*s))
            if row.checked or row.pending or tone == 'warn':
                draw_rounded_rect(self,end-badge,12*s,end,35*s,10*s,fill=mix_color(bg,p[tone],.12))
            self.label(end-badge/2,23*s,status,badge,FONT_SM,p[tone],anchor='center')
            stroke_icon(self,'sources',left,14*s,17*s,fg)
            self.label(left+24*s,23*s,row.label,end-left-badge-29*s,FONT_BOLD,fg)
            if chosen and self.focused and self.hover != k:
                draw_rounded_rect(self,x+4*s,11*s,x+7*s,35*s,2*s,fill=fg)
            issue = row.anomaly
            detail = ' · '.join(filter(None, (row.pending, issue))) or row.detail
            self.label(left,50*s,detail,end-left,FONT_SM,p['warn' if issue else 'chart' if row.pending else 'text'])
            if compact:
                continue
            if row.ratio is not None:
                draw_rounded_rect(self,left,65*s,end,70*s,2*s,fill=p['border'])
                if row.ratio > 0:
                    draw_rounded_rect(self,left,65*s,min(end,left+max(4*s,(end-left)*row.ratio)),
                                      70*s,2*s,fill=p['warn' if row.ratio>=.9 else 'chart'])
            self.label(left,88*s,row.detail if issue or row.pending else row.note,end-left,FONT_SM,p['muted'])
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
    for item in items:
        label = profile_label(item)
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
        relationship = '主配置' if item is current else '已挂载' if item.identity in mounted else '未启用'
        if item.identity in residents:
            relationship += ' · 常驻'
        rows.append(Tile(item.identity,label,item is current or item.identity in mounted,
                         used if not local else '本地文件',
                         note,fraction,hint,badge,relationship=relationship))
    return tuple(rows)


def _draft_badges(state, local, pins):
    """Overlay the editor's draft without ever changing verified membership."""
    catalog = getattr(state, 'resident', None)
    old_pins = set(catalog.pins if catalog else ())
    old_local = set(catalog.local if catalog else state.extra_profile_ids)
    after = set(local) | set(pins) | {state.current_profile_id}
    before = set(state.extra_profile_ids) | {state.current_profile_id}
    changes = {k: '待加入当前组合' if k in after else '待移出当前组合' for k in before ^ after}
    for k in old_pins ^ set(pins):
        if k in pins:
            changes[k] = '待设常驻'
        elif k not in changes:
            changes[k] = '待取消常驻'
    # Keeping a pinned source locally changes what happens after a future unpin.
    for k in old_local ^ set(local):
        if k not in changes and k in pins:
            changes[k] = '待保留在主配置' if k in local else '待改为仅常驻'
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
        page = tk.Frame(getattr(app, "_page_body", app.page_host), bd=0)
        app._bg_frames.append(page)
        app.pages.append(page)
        self._dense = self._details_open = False
        self._node_index = {}
        footer = self.footer = CardFrame(page, padx=12, pady=6)
        footer.pack(side='bottom', fill='x', padx=(0, 7), pady=(4, 0))
        app._themed_widgets.append(footer)
        self.area = area = ScrollArea(page,bg_key='bg')
        area.pack(fill='both',expand=True)
        app._themed_widgets.extend((nav,area))
        def card():
            c = CardFrame(area.inner,padx=21,pady=16)
            c.pack(fill='x',padx=(0,7),pady=(0,12))
            app._themed_widgets.append(c)
            return c.body
        def label(parent,value,font=FONT_SM,muted=True, *, wrap=True):
            w=tk.Label(parent,text=value,anchor='w',justify='left',font=font,bd=0)
            if wrap:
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
        _, _, self.refresh_btn = actions(top,('全部节点',lambda:app.select_page(app.inventory.index)),
                ('连接设置',lambda:app.select_page(2,settings_section='connect')),
                ('刷新',self.reload))
        self.load_panel = tk.Frame(top, bd=0)
        app._card_frames.append(self.load_panel)
        self.load_note = label(self.load_panel,'')
        self.load_button, = actions(self.load_panel, ('补载附加来源',lambda:retry_hydration(app)))
        multi=card()
        label(multi,'多订阅同时启用',FONT_BOLD,False)
        self.multi_help=label(multi,'勾选仅修改当前组合。需要跨主配置保留的来源，可另设为常驻。')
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
        label(self.pin_panel, '取消常驻并保留当前组合时，直接进入确认。改变组合的勾选请点「应用选择」。主配置只载入一次。')
        self.pin_choices.pack(fill='x')
        app._themed_widgets.append(self)
        self.details_btn, = actions(multi, ('展开详情', self._toggle_details))
        self.details_btn.set_variant('tonal')
        self.multisub_summary = label(multi,'正在核对当前主配置。',FONT_SM,False)
        self.bar_summary = label(footer.body, '正在核对本机来源…', FONT_BOLD, False, wrap=False)
        self.bar_reason = label(footer.body, '', FONT_SM, wrap=False)
        for line in (self.bar_summary, self.bar_reason):
            line.configure(wraplength=0, height=1, width=1)
            line.pack_configure(pady=1)
        self._waiting_for = None
        self.cancel_wait = PillButton(footer.body, text='取消等待', command=self._cancel_wait,
                                      variant='tonal', padx=12, pady=6)
        app._themed_widgets.append(self.cancel_wait)
        self.multisub_apply, self.undo_draft, self.multisub_restore = actions(
            footer.body, ('应用选择', self._apply_multisub), ('撤销勾选',self._discard_draft),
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
            widget.bind('<Escape>', getattr(app, '_escape', self._return_to_primary), add='+')
        self.note=label(profiles,'')
        extra=card()
        self.extra=label(extra,'运行来源',FONT_BOLD,False)
        self.more=label(extra,'')
        actions(extra,('导入到独立模式',lambda:app.inventory.repair_sources()),
                ('切换到独立代理',lambda:app.switch_client_mode()))
        label(extra,'导入会先让你确认，再切换到独立模式，加密保存缺少的订阅和本地节点。不会修改 FlClash。')
        self._details_open = True
        self._layout_details()
        page.bind('<Configure>', self._resize_page, add='+')

    @property
    def has_draft(self):
        return bool(self._draft_edits() or self._drafts)

    def _resize_page(self, event):
        if event.height <= 1:
            return
        dense = viewport_density(event.height, self.strip.scale) >= 1
        if dense != self._dense:
            self._dense = dense
            self.strip.set_compact(dense)
            self._details_open = not dense
            self._layout_details()
            if self.multisub_apply.master.winfo_manager():
                self.multisub_apply.master.pack_configure(pady=(3 if dense else 8, 0))

    def _toggle_details(self):
        self._details_open = not self._details_open
        self._layout_details()

    def _layout_details(self):
        self.details_btn.set_text('收起详情  ▴' if self._details_open else '展开详情  ▾')
        for widget in (self.multisub_summary, self.load_note, self.more):
            if self._details_open:
                widget.pack(fill='x', pady=3)
            else:
                widget.pack_forget()
        if self._dense or not self.multisub_state:
            self.multi_help.pack_forget()
        else:
            self.multi_help.pack(fill='x', before=self.multisub_panel, pady=3)

    def _bar(self, title, reason=''):
        if hasattr(self, 'bar_summary'):
            self.bar_summary.configure(text=title)
            self.bar_reason.configure(text=reason.splitlines()[0] if reason else '')

    def _resident_clicked(self, key):
        """A direct gesture may request confirmation. Replays never issue commands."""
        state = self.multisub_state
        ready = self._update_multisub()
        edits = self._draft_edits()
        if not ready or not edits or not state.resident or state.resident.pending or state.resident.local_pending:
            return
        ids, keep, flatten, pins = ready
        only_unpin = (edits[2] == {key: False} and set(edits[1]) <= {key} and edits[3] is None
                      and key in (state.current_profile_id, *ids) and not self._unavailable_edits
                      and (not flatten or (state.flatten_private and keep == state.keep_private)))
        effective = (set(ids) | set(pins or ())) - {state.current_profile_id}
        if only_unpin and effective == set(state.extra_profile_ids):
            self._apply_multisub(marker_only=True)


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
            self.pin_panel.pack(fill='x', before=self.details_btn.master, pady=(5, 0))
        else:
            self.pin_panel.pack_forget()
        self._update_multisub()

    def _source_clicked(self, key):
        if key not in self.resident_vars or not self.resident_vars[key].get():
            self.profile_vars[key].set(self.effective_vars[key].get())
            return self._update_multisub()
        # The top row shows effective membership. Opening it must never
        # silently remove a source from every other main subscription.
        self.effective_vars[key].set(True)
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
        self.effective_vars = {}
        catalog = getattr(state, "resident", None)
        self.pin_button.configure(state='normal' if catalog and catalog.recipients[0].ready else 'disabled')
        self.multisub_state = state
        if hasattr(self, 'multi_help'):
            if state is None:
                for row in (self.pin_button.master, self.pin_panel):
                    row.pack_forget()
            else:
                self.pin_button.master.pack(fill='x',before=self.details_btn.master,pady=(8,0))
                if self.resident_open:
                    self.pin_panel.pack(fill='x',before=self.details_btn.master,pady=(5,0))
            self._layout_details()
        if state is None:
            self._set_pending_profiles({})
            if hasattr(self,'undo_draft'):
                self.undo_draft.configure(state='disabled')
            self.pin_button.set_text('设置常驻订阅  ' + ('▾' if self.resident_open else '▸'))
            self.multisub_apply.configure(state='disabled')
            self.multisub_restore.configure(state='disabled')
            self.multisub_summary.configure(text='请核对本机 FlClash 的当前配置，然后点「刷新」。')
            self.apply_state = ActionState('apply', False, '请刷新并核对主配置。', 'unavailable', recovery='refresh')
            self._bar('主配置待核对', self.apply_state.reason)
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
        labels = {r.identity: r.label for r in getattr(self, 'rows', ())}
        for p in profiles:
            name = labels.get(p.identity, profile_label(p))
            current = p.identity == state.current_profile_id
            mounted = p.identity in state.extra_profile_ids
            pinned = bool(catalog and p.identity in catalog.pins)
            local = p.identity in catalog.local if catalog else mounted
            var = self.profile_vars[p.identity] = tk.BooleanVar(panel, value=current or local)
            effective = self.effective_vars[p.identity] = tk.BooleanVar(panel, value=current or local or pinned)
            count = f'本地 {p.node_count} 条节点记录' if p.available else '无法读取节点'
            row = check(f'{name} · {count}', effective, command=lambda k=p.identity: self._source_clicked(k))
            keep_local = None
            if catalog and catalog.recipients[0].ready:
                pin = self.resident_vars[p.identity] = tk.BooleanVar(panel, value=pinned)
                self._pin_widgets[p.identity] = check(f'{name} · {count}', pin,
                                                     not pinned and not p.node_count, self.pin_choices,
                                                         command=lambda k=p.identity: self._resident_clicked(k))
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
            self.effective_vars[key].set(current or pinned or local.get())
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
                              variable=self.effective_vars[key])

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
        reason, code, recovery = '', '', ''
        if scanning:
            reason, code = '正在核对本机来源，请稍候。', 'scanning'
        elif not idle:
            reason, code = '正在更新覆写，请等待任务完成。', 'busy'
        elif not can_apply:
            reason, code = '当前仅可预览，应用入口不可用。', 'unsupported'
        elif not valid:
            reason, code, recovery = '请刷新主配置或取消勾选不可用的来源。', 'invalid_source', 'refresh'
        elif not changed:
            reason, code = '勾选未变。更改当前组合或常驻标记后可应用。', 'unchanged'
        self.apply_state = ActionState(('apply', state.current_profile_id), not code, reason, code,
                                       code if not idle else '', state.script_revision, recovery)
        ready = self.apply_state.enabled
        restore = state.managed and idle and callable(getattr(self.app, 'configure_override', None))
        self.multisub_apply.configure(state='normal' if ready else 'disabled')
        self.multisub_restore.configure(state='normal' if restore else 'disabled')
        if hasattr(self, 'undo_draft'):
            self.undo_draft.configure(state='normal' if idle and self._draft_edits() else 'disabled')
        counts = plan_counts(state, loaded, getattr(self, '_node_index', {}))
        summary = ('待应用' if changed else '当前组合') + ' · ' + _count_text(*counts)
        if state.private_count and keep:
            summary += f' · 另有 {state.private_count} 个自建提供器'
        detail = reason or '应用前会确认挂载范围和重连影响。'
        if getattr(self, '_unavailable_edits', None):
            detail = '部分勾选等待来源恢复，仅应用可核对的变更。'
        elif ready and catalog and set(catalog.pins) - set(pins or ()):
            detail = '取消常驻可能影响其他主配置。请在确认时核对范围。'
        self._bar(summary, detail)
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

    def _apply_multisub(self, *, marker_only=False):
        draft = self._update_multisub()
        if draft is None:
            return
        ids, keep, flatten, pins = draft
        try:
            plan = self.multisub_state.make_plan(ids, keep_private=keep, flatten_private=flatten,
                                                 resident_ids=pins)
        except ValueError as exc:
            self.multisub_summary.configure(text=str(exc))
            self._bar('无法应用当前组合', str(exc))
            self.multisub_apply.configure(state='disabled')
            return
        # Preserve the existing cross-profile transaction and confirmation.
        # A host with a marker-only transaction can avoid a client restart.
        apply_marker = getattr(self.app, 'apply_classic_resident_marker', None)
        if marker_only and callable(apply_marker):
            apply_marker(plan)
        else:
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
            self._bar('正在更新覆写', last)
            if hasattr(self, 'footer'):
                self.multisub_apply.master.pack_forget()
            self.cancel_wait.configure(state='normal')
            self.cancel_wait.pack(anchor='w', pady=(8, 0))

            def wait():
                nonlocal last
                if self._waiting_for is not token:
                    return
                if self.app.override_cancel is not token:
                    self._waiting_for = None
                    self.cancel_wait.pack_forget()
                    if hasattr(self, 'footer'):
                        self.multisub_apply.master.pack(fill='x', pady=(3, 0))
                    self.refresh()
                else:
                    message = self.app._client_progress
                    if message and message != last and not token.is_set():
                        last = message
                        self.multisub_summary.configure(text=last)
                        self._bar('正在更新覆写', last)
                    self._schedule_display('override', 300, wait)
            self._schedule_display('override', 300, wait)

    def _schedule_display(self, channel, delay, callback):
        jobs = self.__dict__.setdefault('_display_jobs', {})
        previous = jobs.pop(channel, None)
        if previous and previous[0] is not None:
            self.multisub_panel.after_cancel(previous[0])

        def run():
            if jobs.get(channel, (None,))[0] != token:
                return
            jobs.pop(channel, None)
            callback()

        token = (None if getattr(self.app, '_visual_hidden', False)
                 else self.multisub_panel.after(delay, run))
        jobs[channel] = token, callback

    def suspend_display(self):
        for channel, (token, callback) in tuple(getattr(self, '_display_jobs', {}).items()):
            if token is not None:
                self.multisub_panel.after_cancel(token)
                self._display_jobs[channel] = None, callback
        if self._preview_job is not None:
            self.area.after_cancel(self._preview_job)
            self._preview_job = None

    def resume_display(self):
        for channel, (_, callback) in tuple(getattr(self, '_display_jobs', {}).items()):
            self._display_jobs.pop(channel)
            callback()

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
            self._bar('正在核对本机来源', '读取结束后可编辑当前组合。')

        # Parsing all saved YAMLs can be expensive. Only the Tk thread touches
        # widgets. A late reply cannot replace a newer profile or manual reload.
        result = SimpleQueue()
        previous = {p.identity: (p.digest, self._node_index[p.identity])
                    for p in getattr(self.multisub_state, 'profiles', ()) if p.identity in self._node_index}
        def read():
            try:
                from classic_multisub import inspect_classic_sources
                from flclash_setup import find_root
                root = find_root()
                state = inspect_classic_sources(root, identity)
            except Exception:
                # Errors may contain local paths or private YAML fragments.
                state = None
            try:
                index = _node_index(root, state, previous) if state else {}
            except Exception:
                # An incomplete equality index must not suppress the source editor.
                index = {}
            result.put((state, index))

        def finish():
            if self._scan_key is not key:
                return
            if result.empty():
                self._schedule_display('scan', 75, finish)
                return
            state, self._node_index = result.get()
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
        self._schedule_display('scan', 75, finish)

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
        if getattr(self.app, '_visual_hidden', False):
            return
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
        if status and status.sources and status.profile_id == current:
            mounted = tuple(s.profile_id for s in status.sources if s.profile_id is not None)
        residents = getattr(getattr(mounts,'resident',None),'pins',()) if mounts and mounts.current_profile_id == current else ()
        rows=self.rows=profile_tiles(summary, mounted, status, residents)
        if self.reviewed not in {r.identity for r in rows}:
            self.reviewed=rows[0].identity if rows else None
        active=rows[0].label if rows else '待核对'
        nodes=[n for n in app.data if _proxy_node(app.data,n)] if connected else []
        tracked = ({s.name for s in status.sources if s.profile_id is not None and s.count}
                   if status and status.profile_id == current else set())
        providers=sorted({raw for n in nodes if isinstance(raw:=app.data[n].get('provider-name'),str)
                          and raw and raw != 'default' and raw not in tracked})
        extra=_distinct_labels([_display_name(raw,i,True) for i,raw in enumerate(providers,1)])
        state = (rows,self.reviewed,connected,len(nodes),tuple(extra),status,syncing)
        if state == self._state:
            return
        self._state = state
        self.title.configure(text=('正在同步新订阅' if syncing else 'FlClash 已连接' if connected and rows else
                                   '已连接代理核心' if connected else '等待连接 FlClash'))
        provider_count = len({app.data[n].get('provider-name') for n in nodes
                              if app.data[n].get('provider-name') not in (None, '', 'default')})
        self.status.configure(text=f'当前配置 · {active}    运行节点 {len(nodes)} 个 · {provider_count} 个提供器' if connected else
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
        self.extra.configure(text=f'其他提供器 · {len(extra)} 个' if connected else '额外的节点来源')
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
        self.choice.configure(values=tuple(' · '.join(filter(None, (r.label, r.relationship, r.pending, r.anomaly)))
                                           for r in rows),
                              state='readonly' if rows else 'disabled')
        if rows:
            if not self.strip.winfo_manager():
                self.strip.pack(fill='x',pady=(5,8),before=self.note)
                self.choice.pack(fill='x',before=self.note)
            idx=next(i for i,r in enumerate(rows) if r.identity==self.reviewed)
            self.choice.current(idx)
            note = (f'当前状态为「{rows[idx].badge or "未启用"}」。点击「应用选择」并确认后生效。' if rows[idx].pending else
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

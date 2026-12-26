"""Subscription previews share the dashboard's units and never connect on click."""
from dataclasses import dataclass
from subscription_summary import NO_DATE, Subscription
from ui_kit import PaintSurface, FONT_SM, FONT_BOLD, stroke_icon, draw_rounded_rect


@dataclass(frozen=True)
class Tile:
    identity: int
    label: str
    checked: bool
    detail: str
    note: str
    ratio: float | None
    hint: str = ''


def tiles(source):
    from standalone.poolset import source_captions, source_label
    from standalone.source_groups import display
    groups = display(source)
    active = {groups.owner(k) for k in source.selected}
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
        if len(active) > 1 and item['id'] == groups.owner(source.selected[0]):
            note += ' · 主订阅'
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
                   note, fraction, report.hint())


def visible(rows, current, width, *, text_width=0):
    """Center the reviewed item whenever the catalog overflows. The combo lists every item."""
    # Keep the whole date and quota visible, including on a tagged primary card.
    step = max(212, text_width + 42)  # padding, border and gap
    count = min(len(rows), max(1, min(4, int((width+10)/step))))
    pos = next((i for i,x in enumerate(rows) if x.identity == current), 0)
    start = min(max(0, pos-(count-1)//2), len(rows)-count)
    return rows[start:start+count]


class SubscriptionStrip(PaintSurface):
    def __init__(self, parent, command):
        super().__init__(parent, 113, takefocus=True)
        self.rows = ()
        self.hits = {}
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
        self.configure(takefocus=not disabled and len(self.rows)>1,cursor='')
        self._schedule_paint()

    def _hit(self,event):
        if not self.disabled and 0<=event.y<self.winfo_height():
            return next((k for k,(a,b) in self.hits.items() if a<=event.x<b), None)

    def _hover(self,key):
        if key == self.hover:
            return
        if self.hover is not None:
            self.restyle(self.hover,0)
        self.hover = key
        if key is not None:
            self.restyle(key,1)
        self.configure(cursor='hand2' if key and len(self.rows)>1 else '')

    def _press(self,event):
        self.pressed = self._hit(event)
        if self.pressed:
            self.focus_set()

    def _release(self,event):
        key,self.pressed = self.pressed,None
        if key and key != self.reviewed and self._hit(event)==key:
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
        if not self.rows:
            self.delete('all')
            self._faces.clear()
            self.hits.clear()
            return
        if width<24:
            return
        s,p = self.scale,self._palette
        longest = max(self.measure(line, FONT_SM) for row in self.rows for line in (row.detail, row.note))
        rows = visible(self.rows,self.reviewed,width/s,text_width=longest/s)
        step = (width+10*s)/len(rows)
        old = self.find_all()
        self.hits, self._faces = {}, {}
        for i,row in enumerate(rows):
            x, right = round(i*step)+1, round((i+1)*step-10*s)-1
            k = row.identity
            self.hits[k] = (x,right)
            chosen = k == self.reviewed
            fg = p['on_primary_container' if chosen else 'text']
            bg = p['active_card' if chosen else 'card_alt']
            border = p['chart' if chosen else 'border']
            self.face(k,(x,1,right,height-1),14*s,(bg,p['card_hover']),
                      outlines=(border,),state=int(self.hover==k))
            if chosen and self.focused:
                self.create_line(x+14*s,4*s,right-14*s,4*s,width=max(1,round(2*s)),fill=fg)
            left,end = x+14*s,right-14*s
            status = ('使用中' if self.live else '已选') if row.checked else '未选'
            self.label(end,23*s,status,50*s,FONT_SM,p['success' if row.checked else 'muted'],anchor='e')
            stroke_icon(self,'sources',left,14*s,17*s,fg)
            self.label(left+24*s,23*s,row.label,end-left-78*s,FONT_BOLD,fg)
            self.label(left,50*s,row.detail,end-left,FONT_SM,p['text'])
            if row.ratio is not None:
                draw_rounded_rect(self,left,65*s,end,70*s,2*s,fill=p['border'])
                if row.ratio > 0:
                    draw_rounded_rect(self,left,65*s,min(end,left+max(4*s,(end-left)*row.ratio)),
                                      70*s,2*s,fill=p['warn' if row.ratio>=.9 else 'chart'])
            self.label(left,(88 if row.ratio is not None else 82)*s,row.note,end-left,FONT_SM,p['muted'])
        if old:
            self.delete(*old)


def _distinct_labels(labels):
    from collections import Counter
    counts = Counter(label.casefold() for label in labels)
    return [f'#{i} {label}' if counts[label.casefold()] > 1 else label
            for i, label in enumerate(labels, 1)]


def profile_tiles(summary):
    current = getattr(summary,'current',None)
    if not current:
        return ()
    rows = []
    items = (current,*summary.others)
    for item, label in zip(items, _distinct_labels([p.name for p in items])):
        used, fraction, date = item.usage.compact(web=not item.local)
        rows.append(Tile(item.identity,label,item is current,
                         used if not item.local else '本地配置',
                         date or ('本地文件' if item.local else NO_DATE),fraction,item.usage.hint()))
    return tuple(rows)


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
        area = ScrollArea(page,bg_key='bg')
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
        top=card()
        label(top,'连接与订阅   /   FlClash')
        self.title=label(top,'正在读取配置',FONT_HERO,False)
        self.status=label(top,'')
        actions(top,('全部节点',lambda:app.select_page(app.inventory.index)),
                ('连接设置',lambda:app.select_page(2,settings_section='connect')),
                ('刷新',self.reload))
        profiles=card()
        self.count=label(profiles,'已保存的配置',FONT_BOLD,False)
        self.strip=SubscriptionStrip(profiles,self.choose)
        self.strip.pack(fill='x',pady=(5,8))
        app._themed_widgets.append(self.strip)
        self.choice=ttk.Combobox(profiles,state='readonly',font=FONT)
        self.choice.pack(fill='x')
        area.protect_combobox(self.choice)
        self.choice.bind('<<ComboboxSelected>>',self.pick)
        self.note=label(profiles,'')
        extra=card()
        self.extra=label(extra,'运行来源',FONT_BOLD,False)
        self.more=label(extra,'')
        actions(extra,('一键修复订阅',lambda:app.inventory.repair_sources()),
                ('切换到独立代理',app.switch_client_mode))
        label(extra,'修复会先让你确认，再将可读取的订阅和本地节点加密复制到独立模式。不会修改 FlClash。')

    def reload(self):
        self.app._subscription_due=0
        self.app.launch('refresh')
        self.refresh()

    def pick(self,_=None):
        idx=self.choice.current()
        if 0<=idx<len(self.rows):
            self.choose(self.rows[idx].identity)

    def choose(self,identity):
        self.reviewed=identity
        self.refresh()

    def refresh(self):
        from subscription_summary import _display_name
        from monitor import _proxy_node
        app=self.app
        connected=bool(app.data and not app.connection_stale)
        rows=self.rows=profile_tiles(getattr(app,'_home_subscription',None))
        if self.reviewed not in {r.identity for r in rows}:
            self.reviewed=rows[0].identity if rows else None
        active=rows[0].label if rows else '待核对'
        nodes=[n for n in app.data if _proxy_node(app.data,n)] if connected else []
        providers=sorted({raw for n in nodes if isinstance(raw:=app.data[n].get('provider-name'),str)
                          and raw and raw != 'default'})
        extra=_distinct_labels([_display_name(raw,i,True) for i,raw in enumerate(providers,1)])
        state = (rows,self.reviewed,connected,len(nodes),tuple(extra))
        if state == self._state:
            return
        self._state = state
        self.strip.present_rows(rows,self.reviewed,connected,not rows)
        self.title.configure(text=('FlClash 已连接' if connected else '等待连接 FlClash'))
        self.status.configure(text=f'当前配置 · {active}    运行节点 {len(nodes)} 个' if connected else
                              '可刷新连接，或直接从缓存补齐独立模式的订阅。')
        self.count.configure(text=f'已保存的配置 · {len(rows)} 份' if rows else '正在核对本机配置')
        self.choice.configure(values=tuple(r.label+(' · 当前' if r.checked else ' · 未启用') for r in rows),
                              state='readonly' if rows else 'disabled')
        if rows:
            idx=next(i for i,r in enumerate(rows) if r.identity==self.reviewed)
            self.choice.current(idx)
            note = ('当前选择由 FlClash 管理。点其他卡片仅预览，不会切线。' if idx==0 else
                    '正在预览未启用的配置。要同时使用多份订阅，请点「一键修复订阅」。')
            self.note.configure(text=self.strip.with_hint(note))
        else:
            self.choice.set('')
            self.note.configure(text='尚未确认当前配置。请核对本机连接或刷新。')
        self.extra.configure(text=f'额外的节点来源 · {len(extra)} 个' if connected else '额外的节点来源')
        self.more.configure(text='、'.join(extra) if extra else
                            '当前没有额外来源。' if connected else '连接后可查看实际运行的节点提供器。')

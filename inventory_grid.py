"""Viewport-only, DPI-aware node cards. Rows live in the inventory, never in Tk state."""
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from math import ceil
from tkinter import ttk

from ui_kit import PaintSurface, WheelMotion, FONT_BOLD, FONT_SM, stroke_icon, service_icon_ink
from ui_kit import SwitchFeedbackView, SwitchTarget, _SwitchLayer


@dataclass(frozen=True)
class Entry:
    token: tuple
    name: str
    origin: str
    region: str
    delay: int | None
    state: str
    active: bool
    star: bool
    current: bool
    partial: bool = False
    probe: str = ''
    plan: tuple | None = None
    verified: bool = False
    self_hosted: bool = False
    local_number: int | None = None
    inline_source: str = ''

    @property
    def badge(self):
        text = '自建' if self.self_hosted else ''
        return f"{text or '本地'} #{self.local_number}" if self.local_number else text

    @property
    def caption(self):
        return (self.badge+' · ' if self.badge else '') + self.name

    @property
    def _show_delay(self):
        return (self.delay is not None and self.plan is None
                and self.state not in ('上次读取', '未加载', '未启用', '待启用', '待连接'))

    @property
    def meter(self):
        if not self._show_delay:
            return '—'
        value = f'{self.delay} ms' if self.delay else '失败' if self.probe.endswith('failed') else '超时'
        prefix = '≈ ' if self.probe.startswith('shared-') else '手测 ' if self.probe.startswith('manual-') else ''
        if self.probe.endswith('-rechecked'):
            prefix = '≈ 复测 ' if self.probe.startswith('shared-') else '复测 '
        return prefix + value

    @property
    def display_meter(self):
        return '未测速' if self.delay is None and self.plan is None else self.meter

    @property
    def meter_ink(self):
        if not self._show_delay or self.probe.startswith('shared-'):
            return 'muted'
        if not self.delay:
            return 'danger'
        return 'success' if self.delay < 300 else 'warn' if self.delay > 800 else 'text'

    @property
    def display_state(self):
        return '' if self.state == '可切换' else self.state

    @property
    def header(self):
        return self.token[1] is None


GAP = 8


def _columns(width, compact):
    gutter, gap = 4, GAP
    cols = max(1, min(8, int((width-2*gutter+gap) / (188 if compact else 222))))
    cell = (width-2*gutter+gap) / cols
    return tuple((gutter+j*cell, gutter+(j+1)*cell-gap) for j in range(cols))


def _card_sections(sections):
    """Pack adjacent single-node file sources without combining selection identities."""
    pending = []
    for header, nodes in sections:
        if len(nodes) == 1 and nodes[0].inline_source and header.state == 'open':
            pending.append(nodes[0])
            continue
        if pending:
            yield None, pending
            pending = []
        yield header, nodes
    if pending:
        yield None, pending


def positions(sections, width, compact):
    """Whole rows only. Header and short last row keep the same column geometry."""
    columns = _columns(width, compact)
    cols = len(columns)
    rows, y = [], 1
    for header, nodes in _card_sections(sections):
        if header is not None:
            rows.append((y, y+38, ((header, columns[0][0], columns[-1][1]),)))
            y += 40
        for i in range(0, len(nodes), cols):
            height = (60 if compact else 66) if nodes[i].plan is not None else (68 if compact else 76)
            if header is None:
                height = 87 if compact else 94
            members = tuple((item, *columns[j]) for j, item in enumerate(nodes[i:i+cols]))
            rows.append((y,y+height-GAP,members))
            y += height
        y += 5
    return rows, y


class CardBrowser(PaintSurface):
    def __init__(self, parent, local, command):
        super().__init__(parent, 160, takefocus=True)
        self.bar = ttk.Scrollbar(parent, orient='vertical', command=self._scroll,
                                 style='Card.Vertical.TScrollbar')
        self._feedback_layer = _SwitchLayer(self)
        self._switch_tokens = {}
        self.configure(yscrollcommand=self._report_scroll, yscrollincrement=1)
        self._wheel_motion = WheelMotion(self, invalidate=self._invalidate_hits,
                                         changed=self._schedule_paint, step_pixels=round(64*self.scale))
        self._wheel_motion.watch_scrollbar(self.bar)
        self.local, self.command = local, command
        self.sections, self.rows, self.targets = (), [], {}
        self._positions = {}
        self.cursor_token = self.hover = self.down = self._context = None
        self._layout_key = self._last_click = None
        self._row_shape = self._painted_band = None
        self._locate = None
        self.single = False
        self._compact = False
        self._keyboard = False
        self.empty = ''
        self.bind('<MouseWheel>', self._wheel)
        self.bind('<Motion>', self._move)
        self.bind('<Leave>', lambda e:self._over(None))
        self.bind('<ButtonPress-1>', self._press)
        self.bind('<ButtonRelease-1>', self._release)
        self.bind('<Double-1>', self._double)
        self.bind('<FocusOut>', self._blur)
        self.bind('<FocusIn>', self._focus_in)
        self.bind('<Key>', self._key)

    def _report_scroll(self, first, last):
        self.bar.set(first, last)
        self._wheel_motion.observe(first, last)

    def bind_switch_targets(self, targets):
        """Map (source key, original node key) to opaque controller targets."""
        positions = {}
        scope = None
        for token, target in targets.items():
            if (type(target) is not SwitchTarget or (target.mode != 'classic') != self.local
                    or not isinstance(token, tuple) or len(token) != 2 or token[1] is None
                    or target in positions or (scope is not None and scope != target.scope)):
                raise ValueError('Expected distinct node targets for one mode, session and group')
            scope = target.scope
            positions[target] = token
        if self._switch_tokens == positions:
            return
        self._invalidate_hits()
        layer = self._feedback_layer
        if layer.view and positions.get(layer.view.target) != self._switch_tokens.get(layer.view.target):
            layer.clear(layer.view.operation_id)
        self._switch_tokens = positions
        self._place_feedback()

    @property
    def switch_feedback(self):
        return self._feedback_layer.view

    @property
    def switch_token(self):
        view = self.switch_feedback
        return self._switch_tokens.get(view.target) if view else None

    def set_switch_feedback(self, view):
        if type(view) is not SwitchFeedbackView or view.target not in self._switch_tokens:
            return False
        if not self._feedback_layer.accept(view):
            return False
        self._place_feedback(fresh=True)
        return True

    def clear_switch_feedback(self, operation_id):
        return self._feedback_layer.clear(operation_id)

    def _place_feedback(self, *, fresh=False):
        layer = getattr(self, '_feedback_layer', None)
        if not layer or not layer.view:
            return
        token = self._switch_tokens.get(layer.view.target)
        box = self.targets.get(token) if self._layout_key else None
        bounds = tuple(value * self.scale for value in box) if box else None
        layer.place(bounds, self._palette, self.scale, fresh=fresh)

    def destroy(self):
        self._wheel_motion.cancel()
        self._feedback_layer.drop()
        self._switch_tokens.clear()
        super().destroy()

    def show(self):
        if not self.winfo_manager():
            self.bar.pack(side='right',fill='y')
            self.pack(fill='both',expand=True)

    def set_animation_enabled(self, enabled):
        self.set_hover_enabled(enabled)
        self._wheel_motion.set_animation_enabled(enabled)
        self._feedback_layer.set_animation_enabled(enabled)

    def _invalidate_hits(self):
        self._over(None)
        self.down = self._last_click = None

    def hide(self):
        self._wheel_motion.takeover()
        self._invalidate_hits()
        self._feedback_layer.drop()
        self._painted_band = None
        self.pack_forget()
        self.bar.pack_forget()
        self.down = self._last_click = None

    def present(self, sections, compact, context, empty, *, targets=None):
        if targets is not None:
            self.bind_switch_targets(targets)
        elif getattr(self, '_switch_tokens', None) and context != self._context:
            self.bind_switch_targets({})
        if context != self._context:
            if hasattr(self, '_wheel_motion'):
                self._wheel_motion.takeover()
                self._invalidate_hits()
            self._last_click = self.down = None
        self._context = context
        if (self.sections, self._compact, self.empty) == (sections, compact, empty):
            return
        if hasattr(self, '_feedback_layer'):
            self._feedback_layer.drop()
            self._invalidate_hits()
        self.sections, self._compact, self.empty = sections,compact,empty
        self._layout_key = None
        self._schedule_paint()

    def _scroll(self, *args):
        self._wheel_motion.takeover()
        if args[0]=='scroll' and args[-1]=='units':
            self.yview_scroll(int(args[1])*round(36*self.scale),'units')
        else:
            self.yview(*args)
        self._over(None)
        self.down = self._last_click = None
        self._schedule_paint()

    def _wheel(self, event):
        self._wheel_motion.push(event.delta)
        return 'break'

    def _hit(self, event):
        width, height = self.winfo_width(), self.winfo_height()
        if (self._layout_key != (width,height)
                or not 0 <= event.x < width or not 0 <= event.y < height):
            return None
        x = event.x/self.scale
        y = self.canvasy(event.y)/self.scale
        for token, (a,b,c,d) in self.targets.items():
            if a<=x<c and b<=y<d:
                if token[1] is None:
                    action = 'toggle' if self.local and x<a+38 else 'fold'
                elif x>=c-37 and y<b+39:
                    action = 'star'
                elif self.local and x<a+38 and y<b+39:
                    action = 'toggle'
                else:
                    action = 'body'
                return token, action
        return None

    def _over(self, token):
        if token == self.hover:
            return
        prev, self.hover = self.hover, token
        self.configure(cursor='hand2' if token else '')
        for t in (prev, token):
            if t in self.targets:
                tag, context = self._tags[t], self._context
                self.hover_face(tag, int(t == token), lambda t=t, tag=tag: (
                    self._context == context and self._tags.get(t) == tag))

    def _move(self,event):
        hit = self._hit(event)
        self._over(hit[0] if hit else None)

    def _visible(self, token):
        width, height = self.winfo_width(), self.winfo_height()
        if token not in self.targets or self._layout_key != (width,height):
            return False
        _, top, _, _ = self.targets[token]
        y = self.canvasy(0)/self.scale
        # A visible footer is not enough to identify the node being activated.
        return y <= top + 9 and top + 29 <= y + height/self.scale

    def _focus_in(self,_):
        if not self._visible(self.cursor_token):
            self.cursor_token = next((t for t in self.targets if t[1] is not None and self._visible(t)), None)
        self._keyboard = True
        self._schedule_paint()

    def _blur(self,_):
        self._keyboard = False
        self.down = self._last_click = None
        self._schedule_paint()

    def _press(self, event):
        if hasattr(self, '_wheel_motion'):
            self._wheel_motion.takeover()
        self.down = self._hit(event), self._context
        self._last_click = None
        if self.down[0]:
            self.focus_set()
            self.cursor_token = self.down[0][0]
            self._keyboard = False
            self._schedule_paint()

    def _release(self,event):
        before,self.down = self.down,None
        hit = self._hit(event)
        if hit and before == (hit, self._context):
            self._last_click = before
            token,action = hit
            if action != 'body':
                self.command(action, token)
            elif self.single:
                self._last_click = None
                self.command('switch', token)
        return 'break'

    def _double(self,event):
        hit = self._hit(event)
        self.down = None
        if (not self.single and hit and hit[1]=='body' and self._last_click==(hit,self._context)
                and self._layout_key is not None):
            self.command('switch', hit[0])
        self._last_click = None
        return 'break'

    def locate(self, token):
        self._wheel_motion.takeover()
        self._invalidate_hits()
        self._locate = token
        self.focus_set()
        self._schedule_paint()

    def _key(self,event):
        if hasattr(self, '_wheel_motion'):
            self._wheel_motion.takeover()
            self._invalidate_hits()
        if not self.rows:
            return
        key, token = event.keysym, self.cursor_token
        if key not in ('Home','End','Up','Down','Left','Right','space','Return','f','F','Prior','Next') or event.state & 12:
            return
        # Never redirect Space/Return to another node or a whole subscription
        # after the focused tile disappeared, scrolled away or is being redrawn.
        if self._layout_key is None or not self._positions:
            return 'break'
        if key in ('space','Return','f','F'):
            if token not in self._positions or not self._visible(token):
                return 'break'
            if token[1] is None:
                if key not in ('f','F'):
                    self.command('toggle' if key=='space' and self.local else 'fold',token)
            else:
                action = 'switch' if key=='Return' else ('toggle' if key=='space' and self.local else 'star')
                self.command(action, token)
            return 'break'
        if token not in self._positions:
            token = next((t for t in self.targets if self._visible(t)), next(iter(self._positions)))
        i,j = self._positions[token]
        row = self.rows[i][-1]
        if key in ('Left','Right'):
            j += 1 if key=='Right' else -1
            if j < 0 and i:
                i,j = i-1, len(self.rows[i-1][-1])-1
            elif j >= len(row) and i+1<len(self.rows):
                i,j = i+1,0
        else:
            page = max(1,round(self.winfo_height()/(self.scale*85)))
            i = max(0,min(len(self.rows)-1, i+{'Up':-1,'Down':1,'Prior':-page,'Next':page,
                                                'Home':-len(self.rows),'End':len(self.rows)}[key]))
            if key in ('Home','End'):
                j = 0 if key=='Home' else len(self.rows[i][-1])-1
        top,bottom,row = self.rows[i]
        self.cursor_token = row[max(0,min(j,len(row)-1))][0].token
        self._keyboard = True
        y, h = self.canvasy(0)/self.scale, self.winfo_height()/self.scale
        if top<y or bottom>y+h:
            self.yview_moveto(max(0, top-3 if top<y else bottom-h+4)/self._extent)
        self._schedule_paint()
        return 'break'

    def paint(self,width,height):
        if width<15 or height<5:
            return
        p,s = self._palette,self.scale
        w = width/s
        short = self._compact or height/s < 138
        columns = _columns(w, short)
        if self._layout_key != (width,height):
            if self._layout_key and hasattr(self, '_wheel_motion'):
                self._wheel_motion.takeover()
                self._invalidate_hits()
            # A drag inside one column breakpoint only changes horizontal
            # bounds. Keep row membership and the keyboard index intact.
            shape = len(columns), short
            anchor = None
            if self._layout_key is None or self._row_shape != shape:
                if self._layout_key and self.rows and self.canvasy(0) > 0:
                    y = self.canvasy(0)/s
                    i = min(len(self.rows)-1, bisect_left(self.rows, y, key=lambda row: row[1]))
                    anchor = self.rows[i][2][0][0].token, y - self.rows[i][0]
                self.rows,self._extent = positions(self.sections,w,short)
                self._positions = {node.token:(i,j) for i,(_,_,row) in enumerate(self.rows)
                                   for j,(node,_,_) in enumerate(row)}
                self._row_shape = shape
                self._painted_band = None
                if self.cursor_token not in self._positions:
                    self.cursor_token = None
            self.configure(scrollregion=(0,0,width,max(height,ceil(s*self._extent))))
            if anchor and anchor[0] in self._positions and self._locate is None:
                row = self._positions[anchor[0]][0]
                self.yview_moveto(max(0, self.rows[row][0]+anchor[1])/self._extent)
            self._layout_key = (width,height)
        if self._locate is not None:
            token, self._locate = self._locate, None
            if token in self._positions:
                i, _ = self._positions[token]
                top, bottom, _ = self.rows[i]
                self.yview_moveto(max(0., (top + bottom - height/s) / 2) / max(1,self._extent))
                self.cursor_token, self._keyboard = token, True
                self.down = self._last_click = None
                self._over(None)
        y = self.canvasy(0)/s
        first = bisect_left(self.rows, y-3, key=lambda row: row[1])
        stop = bisect_right(self.rows, y+height/s+3, key=lambda row: row[0])
        band = (width, height if not self.rows else None, first, stop, p,
                self.cursor_token if self._keyboard else None)
        if self._painted_band == band:
            return
        previous = self._painted_band
        reuse = (previous is not None and previous[:2] == band[:2] and previous[4:] == band[4:])
        # Keep one extra row on either side. Paint the visible rows first so
        # keyboard navigation and hit order continue to follow the viewport.
        rows = list(self.rows[first:stop])
        if first > 0:
            rows.append(self.rows[first-1])
        if stop < len(self.rows):
            rows.append(self.rows[stop])
        if reuse:
            visible = {node.token for _, _, row in rows for node, _, _ in row}
            for token in self.targets.keys() - visible:
                tag = self._tags.pop(token)
                self.delete(f"face/{tag}", f"tile/{tag}")
                self._faces.pop(tag, None)
                del self.targets[token]
            old = ()
        else:
            if hasattr(self, '_feedback_layer'):
                self._feedback_layer.drop()
            old = self.find_all()
            self.targets, self._tags, self._faces = {}, {}, {}
        if not self.rows:
            self.label(width/2,min(height/2,73*s),self.empty,width-30,FONT_BOLD,p['muted'],anchor='center')
        for top,bottom,row in rows:
            for j,(node,_,_) in enumerate(row):
                if node.token in self.targets:
                    continue
                left, right = (columns[0][0], columns[-1][1]) if node.header else columns[j]
                self._tile(node,left,top,right,bottom)
        if old:
            self.delete(*old)
        if self.hover is not None and self.hover not in self.targets:
            self._over(None)
        self._painted_band = band
        self._place_feedback()

    def _tile(self,e,x,y,r,b):
        s,p = self.scale,self._palette
        tag = self._tile_serial = getattr(self, '_tile_serial', 0) + 1
        content = f"tile/{tag}"
        self.targets[e.token] = x,y,r,b
        self._tags[e.token] = tag
        focus = self._keyboard and self.cursor_token==e.token
        border = p['focus_ring'] if focus else p['active_border'] if e.current else ''
        bg = p['card'] if e.header else p['active_card'] if e.current else p['card_alt']
        if not e.active and not e.header:
            bg = p['card']
        if not e.active and not e.header and not border:
            border = p['border']
        hover = p['primary_container'] if e.current else p['card_hover']
        self.face(tag, (x*s,y*s,r*s,b*s), round(s*14), (bg, hover),
                  outlines=(border, p['active_border']), state=int(self.hover == e.token))
        if (e.current or focus) and hasattr(self, "surface"):
            self.surface(None, (x*s+2, y*s+2, r*s-2, b*s-2), 12*s, "", border, 2, tags=content)
        def icon(kind, left, center, ink, size=18):
            stroke_icon(self,kind,(left)*s,(center-size/2)*s,size*s,ink,tags=content)
        def label(left,center,value,room,ink='text',font=FONT_SM,side='w',*,tail=False):
            width = self.label(left*s, center*s, value, max(0, room*s), font, p[ink],
                               anchor=side, tail=tail, tags=content)
            return width / s
        a = x+12
        place = (e.region if e.region not in e.name else '实测'+e.region if e.verified else '')
        plain = (e.plan == () and e.state == '可预选' and not place and not e.inline_source)
        center = (y+b)/2 if plain else y+18 if e.plan is not None else y+19
        if self.local:
            state = 'partial' if e.partial else 'checked' if e.active else 'box'
            icon(state,a,center,p['on_primary_container' if e.active or e.partial else 'border_strong'])
            a += 27
        if e.header:
            icon('next' if e.state=='folded' else 'down',a,y+19,p['muted'],15)
            count = '已选 ' + e.origin if self.local else e.origin + '节点'
            room = r - 11 - (a + 21) - 10
            used = label(r-11, y+19, count, max(0, room-52), 'muted', side='e')
            title = e.name
            if room-used >= 135:
                title = '来源 ' + title
            label(a+21, y+19, title, room-used, 'text', FONT_BOLD, tail=True)
            return
        # Current and inactive labels must stay legible on every accent tint.
        ink = 'text' if e.active or e.current else 'muted'
        if e.badge:
            a += label(a, center, e.badge, min(78,r-a-78), 'on_primary_container', FONT_SM) + 5
        label(a, center, e.name, r-a-38, ink, FONT_BOLD, tail=True)
        icon('starred' if e.star else 'star',r-28,center,p['warn' if e.star else 'subtle'])
        if e.inline_source:
            label(x+13, y+41, e.inline_source, r-x-26, 'muted', tail=True)
        if plain:
            return
        start = x+13
        if e.current:
            icon('check', x+12, b-16, p['on_primary_container'], 15)
            start = x+31
        if e.plan is not None:
            status = e.state
            if status == '可预选':
                status = '其他组预选' if e.plan else ''
            if place:
                detail = place + (' · ' + status if status else '')
                if not status or self.measure(detail,FONT_SM)/s+min(2,len(e.plan))*18 < r-12-start:
                    status = detail
            end = r - 12
            reserve = self.measure(status, FONT_SM)/s + 5
            count = min(len(e.plan), max(0, int((end-start-reserve+3)//18)))
            for slot in reversed(e.plan[:count]):
                icon(slot, end-14, b-16, service_icon_ink(slot, p), 14)
                end -= 18
            label(start, b-16, status, end-start, 'on_primary_container' if e.current else 'muted')
            return
        # Reserve the status before fitting a potentially long shared delay.
        room = r-12-start-8
        status = e.display_state
        reserve = self.measure(status, FONT_SM) / s
        room -= label(r-12, b-16, e.display_meter, room-reserve, e.meter_ink, side='e')
        if place:
            detail = place + ' · ' + status if status else place
            if self.measure(detail, FONT_SM) <= room*s:
                status = detail
        ink = 'on_primary_container' if e.current or e.state in ('待启用','待移除') else 'muted'
        label(start, b-16, status, room, ink)

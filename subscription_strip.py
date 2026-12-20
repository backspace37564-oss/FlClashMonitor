"""Subscription previews share the dashboard's units and never connect on click."""
from dataclasses import dataclass
from landing import usage_line
from ui_kit import PaintSurface, FONT_SM, FONT_BOLD, stroke_icon, draw_rounded_rect


@dataclass(frozen=True)
class Tile:
    identity: int
    label: str
    checked: bool
    detail: str
    note: str
    ratio: float | None


def tiles(source):
    active = set(source.selected)
    for item in source.items:
        usage, fraction, expires = usage_line(item)
        note = expires or ('未提供到期日' if item.get('web') else
                           'FlClash 副本' if item.get('cached_at') else '本地文件')
        total = item['count']
        excluded = set(source.mix.get('excluded', {}).get(str(item['id']), ()))
        hidden = len(excluded.intersection(item.get('names', ()))) if item['id'] in active else 0
        count = f'{max(0,total-hidden)}/{total} 个节点' if hidden else f'{total} 个节点'
        yield Tile(item['id'], f"{item['name']} · {item['number']}", item['id'] in active,
                   count + ('   ·   '+usage if item.get('web') or fraction is not None else ''),
                   note, fraction)


def visible(rows, current, width):
    """Center the reviewed item whenever the catalog overflows. The combo lists every item."""
    count = min(len(rows), max(1, min(4, int((width+10)/212))))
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
        state = tuple(tiles(source)), reviewed, live, disabled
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
        if width<24 or not self.rows:
            return
        s,p = self.scale,self._palette
        rows = visible(self.rows,self.reviewed,width/s)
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

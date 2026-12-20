"""Optional controller counters, scoped to a visible home page and one local session."""
from __future__ import annotations

from dataclasses import dataclass
import queue
import threading
import time

from PIL import Image, ImageDraw
from monitor import local_controller_port
from traffic_watch import ControllerSource, traffic_wait


@dataclass(frozen=True)
class Reading:
    totals: tuple | None = None           # download, upload, active connections
    rates: tuple | None = None
    trail: tuple = ()
    note: str = '正在读取本机内核…'


def size(value):
    if value is None:
        return '—'
    for unit in ('B','KiB','MiB','GiB','TiB','PiB','EiB'):
        if value < 1024 or unit == 'EiB':
            return (f'{value:.1f}' if 0<value<100 and unit!='B' else f'{value:.0f}') + ' ' + unit
        value /= 1024


class Samples:
    def __init__(self):
        self.last = None
        self.reading = Reading()

    def append(self, at, amounts):
        previous = self.last
        if amounts is None:
            self.last = None
            self.reading = Reading(note='内核未返回有效统计，稍后重试。')
            return
        self.last = at, amounts
        rates, note, trail = None, '等待下一次采样…', ()
        if previous:
            elapsed = at - previous[0]
            deltas = tuple(n-p for n,p in zip(amounts[:2],previous[1][:2]))
            if min(deltas) < 0:
                note = '内核统计已重置，重新采样中…'
            elif 0.5 <= elapsed <= 6:
                rates = tuple(delta/elapsed for delta in deltas)
                trail = (*(row for row in self.reading.trail if at-row[0]<=60), (at,*rates))[-32:]
                note = ''
        self.reading = Reading(amounts,rates,trail,note)


def _read(settings, out, token, source):
    if token.is_set() or traffic_wait(settings):
        return
    api = None
    try:
        api = source.controller(settings)
        if token.is_set():
            return
        amounts = api.connection_totals()
        if source.backend is not None and source.controller(settings) is not api:
            amounts = None
    except Exception as exc:
        if getattr(exc, 'status_code', None) == 429:
            traffic_wait(settings, exc)
        amounts = None
    finally:
        session = getattr(getattr(api, 'local', None), 'session', None)
        if session is not None:
            session.close()
    if not token.is_set():
        out.put((token,time.monotonic(),amounts))


class Meter:
    """One background reader at most. Discard completions after leaving home/rebinding."""
    def __init__(self):
        self.out = queue.SimpleQueue()
        self.context = self.token = self.worker = None
        self.due = 0.
        self.samples = Samples()

    def _reset(self, context):
        if self.token is not None:
            self.token.set()
        self.context, self.token = context, threading.Event()
        self.samples = Samples()
        self.due = 0.

    def stop(self, app):
        """Invalidate in-flight reads immediately, including a quick leave/return."""
        self._reset(None)
        app.home.surface.traffic = Reading(note='正在等待读取内核流量。')
        # Keep the old worker reference so rapid toggles cannot start two reads.

    def poll(self, app):
        mode = app.views.values['traffic']
        visible = mode!='off' and app.active_page==5 and app.home.surface.winfo_viewable()
        ready = (visible and app.data and not app.connection_stale and not app.config_read_failed
                 and not app.runtime_busy and (not app.independent or app._live()))
        local = ready and local_controller_port(app.s.api)
        source = ControllerSource.capture(app) if local else None
        context = (app.generation, app.s.api, hash(app.s.secret), getattr(app, '_probe_epoch', 0), source) if local else None
        if context != self.context:
            self._reset(context)
        now = time.monotonic()
        while not self.out.empty():
            token,at,amounts = self.out.get_nowait()
            if token is self.token and context and now-at < 4:
                self.samples.append(at, amounts)
                self.due = at + (2. if amounts is not None else 8.)
        wait = traffic_wait(app.s) if local else 0
        if wait:
            if self.samples.last is not None:
                self.samples = Samples()
            self.due = 0.
        elif local and now>=self.due and not (self.worker and self.worker.is_alive()):
            self.worker = threading.Thread(target=_read,args=(app.s,self.out,self.token,source),daemon=True,
                                           name='home-traffic')
            self.due = now + 6.
            self.worker.start()
        reading = self.samples.reading if local else Reading(
            note='只支持本机控制器。' if ready else '连接后可查看内核流量。')
        if wait:
            reading = Reading(note=f'控制器限流，{wait} 秒后恢复流量采样。')
        surface = app.home.surface
        if surface.traffic_mode != mode or surface.traffic != reading:
            surface.traffic_mode, surface.traffic = mode, reading
            if visible:
                surface._schedule_paint()


def curve(width, height, samples, down, up, grid, stroke):
    factor = 3
    image = Image.new('RGBA',(width*factor,height*factor))
    pen = ImageDraw.Draw(image)
    if not samples:
        return image.resize((width,height))
    limit = max(1, max(max(row[1:]) for row in samples))
    end = samples[-1][0]
    for h in (1,height//2,height-2):
        pen.line((0,h*factor,width*factor,h*factor), fill=grid,width=factor)
    for side,ink in ((1,down),(2,up)):
        points = [((width-5)*(1-(end-row[0])/60)+2,
                   (height-6)*(1-row[side]/limit)+3) for row in samples]
        dots = [(round(x*factor),round(y*factor)) for x,y in points]
        if len(dots)>1:
            pen.line(dots,fill=ink,width=stroke*factor,joint='curve')
        x,y = dots[-1]
        r = stroke*factor
        pen.ellipse((x-r,y-r,x+r,y+r),fill=ink)
    return image.resize((width,height),Image.Resampling.LANCZOS)


def draw(surface,w,pad,top):
    """Toolbar and optional panel. A chart never changes the service selection."""
    p = surface._palette
    text,button = surface._text,surface._button
    state,mode = surface.launch,surface.traffic_mode
    if not state and not surface.model.connected:
        return top
    y=top+30
    if state:
        title = state.task or ('连接已中断' if state.interrupted else (
            '已接入系统代理' if state.owned else '仅开本机端口'))
        if w>450:
            text(pad,y,title + (f'    127.0.0.1:{state.port}' if w>586 else ''),w-pad-314,10,'muted')
        else:
            text(pad,y,title + f'    127.0.0.1:{state.port}',w-2*pad,10,'muted')
            y += 36
        button('desk-sources',w-209,y,105,'连接与订阅')
        if not state.task:
            button('desk-stop',w-96,y,91,'重试断开' if state.interrupted else '断开代理')
    else:
        text(pad,y,'本机内核' if mode!='off' else '当前代理连接',w-2*pad-110,10,'muted')
    right = w-218 if state else w-2
    button('traffic-toggle',right-94,y,94,'实时流量' if mode=='off' else '隐藏流量')
    if mode=='off':
        return y+18
    y += 27
    data = surface.traffic
    graph = mode=='graph'
    h = 194 if graph else 121
    surface._box(1,y,w-1,y+h,17,p['card'],p['border'])
    labels = ('下载','上传','活动连接')
    span = (w-2*pad-91)/3
    for i,key in enumerate(labels):
        x = pad+i*span
        text(x,y+23,key,span-5,9,('chart','success','muted')[i],True)
        value = '—'
        if i<2 and data.rates is not None:
            value = size(data.rates[i])+'/s'
        elif i==2 and data.totals is not None:
            value = str(data.totals[2])
        text(x,y+51,value,span-1,14 if span>135 else 10 if span>96 else 9,'text',True)
    button('traffic-graph',w-pad-89,y+38,89,'收起曲线' if graph else '展开曲线')
    if graph and data.trail:
        s = surface.scale
        surface.stamp(pad*s,(y+71)*s,curve,max(4,round((w-2*pad)*s)),round(65*s),data.trail,
                      p['chart'],p['success'],p['border'],max(2,round(1.8*s)))
    caption = data.note or ('内核累计    ↓ '+size(data.totals[0])+'    ↑ '+size(data.totals[1]))
    text(pad,y+104 if graph and not data.trail else y+h-36,caption,w-2*pad,9,'muted')
    text(pad,y+h-17,('最近 60 秒 · ' if graph else '')+'仅在首页采样，订阅用量由服务商统计。',w-2*pad,9,'muted')
    return y+h

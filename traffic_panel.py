"""Optional controller counters, scoped to a visible home page and one local session."""
from __future__ import annotations

from dataclasses import dataclass
import queue
import threading
import time

from PIL import Image, ImageDraw
from monitor import ROUTE_ORDER, local_controller_port
from service_evidence import aggregate, merged_checks, report_checks
from traffic_watch import ControllerSource, traffic_wait


@dataclass(frozen=True)
class Reading:
    totals: tuple | None = None           # download, upload, active connections
    rates: tuple | None = None
    trail: tuple = ()
    note: str = '正在读取本机内核…'
    services: tuple = ()
    last_seen: tuple = ()


@dataclass(frozen=True)
class Snapshot:
    totals: tuple
    services: tuple


def _snapshot(api, settings):
    # Both product controllers share this bounded loopback read. Reduce it
    # here in the worker so no raw connection ever reaches Tk or the queue.
    if not callable(getattr(type(api), "_connection_data", None)):
        return api.connection_totals()
    data = api._connection_data()
    if data is None:
        return None
    totals = data.get("downloadTotal"), data.get("uploadTotal")
    if not all(type(n) is int and 0 <= n < 2**64 for n in totals):
        return None
    rows = data["connections"]
    return Snapshot((*totals, len(rows)), aggregate(rows, settings, time.time()))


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
        self._seen = {}

    def append(self, at, amounts):
        previous = self.last
        services = ()
        if isinstance(amounts, Snapshot):
            amounts, services = amounts.totals, amounts.services
        if amounts is None:
            self.last = None
            self._seen.clear()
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
        # A short request can close before the next repaint. Keep at most
        # one reduced observation per service for one minute in this session.
        if not services or rates is None:
            self._seen.clear()
        seen = []
        for slot, counts in zip(ROUTE_ORDER, services):
            if counts.active:
                self._seen[slot] = (at, counts)
            prior = self._seen.get(slot)
            if prior and at - prior[0] > 60:
                del self._seen[slot]
                prior = None
            seen.append((round(at-prior[0]), prior[1]) if prior and not counts.active else None)
        self.reading = Reading(amounts,rates,trail,note,services,tuple(seen))


def _read(settings, out, token, source):
    if token.is_set() or traffic_wait(settings):
        return
    api = None
    try:
        api = source.controller(settings)
        if token.is_set():
            return
        amounts = _snapshot(api, settings)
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
        app.home.surface.service_checks = {}
        # Keep the old worker reference so rapid toggles cannot start two reads.

    def poll(self, app):
        mode = app.views.values['traffic']
        surface = app.home.surface
        home_visible = app.active_page == 5 and surface.winfo_viewable()
        visible = mode != 'off' and home_visible
        ready = (visible and app.data and not app.connection_stale and not app.config_read_failed
                 and not app.runtime_busy and (not app.independent or app._live()))
        local = ready and local_controller_port(app.s.api)
        source = ControllerSource.capture(app) if local else None
        context = (app.generation, app.s.api, hash(app.s.secret), getattr(app, '_probe_epoch', 0),
                   getattr(app, 'quality_signature', ''), source) if local else None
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
        if self.samples.last and now - self.samples.last[0] > 6:
            self.samples = Samples()
        reading = self.samples.reading if local else Reading(
            note='只支持本机控制器。' if ready else '连接后可查看内核流量。')
        if wait:
            reading = Reading(note=f'控制器限流，{wait} 秒后恢复流量采样。')
        report = getattr(app, "diagnostic_report", None)
        checks = {}
        # Respect Home's pending-sync state even when traffic sampling is off.
        show_checks = (home_visible and not app.connection_stale and not app.runtime_busy
                       and not app.config_read_failed and getattr(getattr(surface, "model", None), "connected", True))
        if show_checks and hasattr(app, "_service_cache"):
            checks = merged_checks(app._service_cache, time.time())
        elif (show_checks and report and report.independent == app.independent and app._shareable_diagnostics()):
            checks = report_checks(report, time.time())
        if (surface.traffic_mode != mode or surface.traffic != reading
                or getattr(surface, "service_checks", {}) != checks):
            surface.service_checks = checks
            surface.traffic_mode, surface.traffic = mode, reading
            if home_visible:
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
    from overview_state import effective_launch
    state = (surface._effective_launch() if hasattr(surface, '_effective_launch')
             else effective_launch(surface.model, getattr(surface, 'launch', None)))
    mode = surface.traffic_mode
    if not state and not surface.model.connected:
        return top, None
    y = top + (24 if getattr(surface, "_density", 0) else 30)
    if state:
        title = state.task or ('连接已中断' if state.interrupted else (
            getattr(state, 'capture_label', '') or ('已接入系统代理' if state.owned else '仅开本机端口')))
        if w>450:
            text(pad,y,title + (f'    127.0.0.1:{state.port}' if w>586 else ''),w-pad-314,10,'muted')
        else:
            text(pad,y,title + f'    127.0.0.1:{state.port}',w-2*pad,10,'muted')
            y += 36
        button('desk-sources',w-209,y,105,'连接与订阅')
        if not state.task:
            button('desk-stop',w-96,y,91,'重试断开' if state.interrupted else '断开代理')
    else:
        text(pad,y,'本机内核' if mode!='off' else '打开实时流量查看本组连接',w-2*pad-110,10,'muted')
    right = w-218 if state else w-2
    button('traffic-toggle',right-94,y,94,'实时流量' if mode=='off' else '隐藏流量')
    if mode=='off':
        return y+18, None
    y += 27
    graph = mode=='graph'
    h = _panel_height(w, graph)
    surface._box(1,y,w-1,y+h,17,p['card'],p['border'])
    button('traffic-graph',w-pad-89,y+38,89,'收起曲线' if graph else '展开曲线')
    draw_reading(surface, w, pad, y)
    return y+h, y


def _panel_height(w, graph):
    return (190 if graph else 117) + (108 if w < 560 else 66)


def connection_lines(row, data, narrow):
    if not data.services:
        return (f"{row.name} · 暂无可核对的连接快照", "仅统计本机内核可见的连接。")
    index = ROUTE_ORDER.index(row.slot)
    counts = data.services[index]
    previous = data.last_seen[index] if data.last_seen else None
    if not counts.active and (counts.ambiguous or not previous):
        reason = "同域中转无法区分模型" if counts.ambiguous else "未看到匹配的活动连接"
        return (f"{row.name} · {reason}", "请在应用内发起新请求。无记录也可能是流量未经过本机内核。")
    if previous:
        elapsed, counts = previous
        head = f"{row.name} · 当前无匹配 · {elapsed} 秒前看到 {counts.active} 条"
    else:
        recent = f"近 60 秒新建 {counts.recent}" if not counts.undated else f"近 60 秒确认新建 {counts.recent}"
        if counts.undated == counts.active:
            recent = "新建时间未知"
        head = f"{row.name} · 活动 {counts.active} · {recent}"
    unknown = counts.active - counts.matched - counts.different
    def summary(values):
        return "、".join(f"{label} {count}" for label, count in values[:2]) + (" 等" if len(values)>2 else "")
    paths = "去向 " + (summary(counts.routes) or "未知")
    if counts.different:
        paths += f" · {counts.different} 条与绑定不同"
    if unknown and counts.routes:
        paths += f" · 未知 {unknown}"
    rules = "命中 " + (summary(counts.rules) or "规则未知")
    source = f"匹配域名 {counts.domain} · 进程 {counts.process} · 专用端口 {counts.dedicated}"
    period = "当时累计" if previous else "活动累计"
    amounts = f"{period} ↓ {size(counts.download)} ↑ {size(counts.upload)}"
    if narrow:
        return head, paths, rules, source, amounts
    return head + "   " + source, paths + "   " + rules, amounts + "   旧连接可能仍走原线路。"


def draw_reading(surface, w, pad, y):
    """Update counters and chart independently of the surrounding controls."""
    p, data = surface._palette, surface.traffic
    graph = surface.traffic_mode == 'graph'
    def text(*args):
        surface._text(*args, tags='traffic-reading')

    labels = ('总下载','总上传','全部连接')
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
    if graph and data.trail:
        s = surface.scale
        surface.stamp(pad*s,(y+71)*s,curve,max(4,round((w-2*pad)*s)),round(65*s),data.trail,
                      p['chart'],p['success'],p['border'],max(2,round(1.8*s)),tags='traffic-reading')
    caption = data.note or ('内核累计    ↓ '+size(data.totals[0])+'    ↑ '+size(data.totals[1]))
    base = y + (151 if graph else 78)
    text(pad,base,caption,w-2*pad,9,'muted')
    row = surface.model.line(surface.slot)
    for i, line in enumerate(connection_lines(row, data, w < 560)):
        text(pad,base+27+21*i,line,w-2*pad,9,'text' if i==0 else 'muted',i==0)

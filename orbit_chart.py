"""A bounded home rate chart. The existing local Meter owns every sample."""
import orbit_art as art
from traffic_panel import size, connection_lines
from ui_kit import FONT_FAMILY, mix_color


PERIODS = (15, 30, 60)
READING = "traffic-reading"


def axis_labels(peak):
    # One unit for the entire plot, including sub-KiB/s readings.
    value = float(peak)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024 or unit == "EiB":
            break
        value /= 1024
    def tick(i):
        return f"{value*i/3:.1f}".removesuffix(".0")
    return (tick(3)+" "+unit+"/s", tick(2), tick(1), "0")


def runtime(c, w, pad, top, state):
    """Keep the independent client's operation state separate from service health."""
    title = state.task or ('连接已中断' if state.interrupted else (
        getattr(state, 'capture_label', '') or ('已接入系统代理' if state.owned else '仅开本机端口')))
    if state.port:
        title += f'    127.0.0.1:{state.port}'
    y = top+29
    stacked = w < 536
    c._text(pad, y, title, w-2*pad if stacked else w-pad-227, 10, "muted", True)
    if stacked:
        y += 35
    c._button('desk-sources', w-215 if not state.task else w-110, y, 105, '连接与订阅')
    if not state.task:
        c._button('desk-stop', w-102, y, 98, '重试断开' if state.interrupted else '断开代理')
    return y+17


def card(c, left, top, width, height):
    p, mode = c._palette, c.traffic_mode
    pad = 22 if width >= 465 else 14
    right = left+width
    a, b = left+pad, right-pad
    c._box(left, top, right, top+height, 18, p["card"], p["border"])
    cy = top+31
    c._text(a, cy, "实时流量", 107, 12, "text", True)
    if mode == "off":
        # Opt-in is retained on upgrades. A blank chart must never imply zero traffic.
        c._icon("watch", a, top+67, 24, p["chart"])
        c._text(a+36, top+80, "未开启流量采样", b-a-36, 14, "text", True)
        c._text(a, top+120, "打开后，仅在首页读取本机内核统计。", b-a, 10, "muted")
        c._button("traffic-graph", a, top+171, 123, "开启实时曲线", dark=True)
        c._button("traffic-toggle", a+134, top+171, 98, "只看速率")
        return
    compact = width < 476
    if mode == "graph":
        segment = 42 if compact else 50
        x = b-3*segment-4
        c._box(x-2, cy-17, b, cy+17, 11, p["bg"])
        for period, label in zip(PERIODS, ("15 秒", "30 秒", "1 分钟")):
            selected = c._graph_seconds == period
            c._face(f"period/{period}", x, cy-15, x+segment, cy+15, 9,
                    p["tonal"] if selected else p["bg"], p["card_hover"])
            c._text(x+segment/2, cy, label, segment-2, 9 if not compact else 8,
                    "tonal_ink" if selected else "muted", True, "center")
            x += segment
    else:
        c._button("traffic-graph", b-96, cy, 96, "展开曲线")
    # Stable targets: periodic reads replace only the pixels tagged READING.
    bottom = top+height
    if mode == "graph":
        c._face("traffic-graph", b-151, bottom-37, b-78, bottom-6, 10, p["card"], p["card_hover"])
        c._text(b-115, bottom-21, "只看速率", 68, 9, "muted", anchor="center")
    c._face("traffic-toggle", b-73, bottom-37, b+4, bottom-6, 10, p["card"], p["card_hover"])
    c._text(b-35, bottom-21, "关闭采样", 73, 9, "muted", anchor="center")
    c._reading_top = (a, top, b, height)
    reading(c, refresh_details=False)


def _rate(c, x, y, max_width, i, amount):
    p = c._palette
    ink = p["primary" if i == 0 else "success"]
    small = max_width < 202
    label = "下载" if i == 0 else "上传"
    c._box(x, y-11, x+22, y+11, 7, mix_color(p["card"], ink, .125), tags=READING)
    c._text(x+11, y, "↓" if i == 0 else "↑", 21, 11, ink, True, "center", tags=READING)
    if small:
        c._text(x+28, y-1, label+" "+(size(amount)+"/s" if amount is not None else "—"),
                max_width-28, 9, "text", True, tags=READING)
        return
    c._text(x+30, y, label, 37, 10, "muted", tags=READING)
    number, _, unit = size(amount).partition(" ")
    used = c._text(x+68, y-1, number, 80, 16, "text", True, tags=READING)
    if unit:
        c._text(x+75+used, y+2, unit+"/s", max_width-75-used, 9, "muted", tags=READING)


def reading(c, *, refresh_details=True):
    p, s = c._palette, c.scale
    c.delete("orbit-tooltip")
    c._graph_hit = c._graph_cursor = None
    a, top, b, height = c._reading_top
    data = c.traffic
    w = b-a
    bottom = top+height
    for i in range(2):
        span = min(242, w/2)
        _rate(c, a+i*span, top+76, span-5, i, data.rates[i] if data.rates else None)
    caption = data.note
    if data.totals:
        down, up, active = data.totals
        if not caption:
            caption = f"{active} 条连接    累计 ↓ {size(down)}   ↑ {size(up)}"
            if w < 480:
                caption = f"{active} 条连接"
    graph = c.traffic_mode == "graph"
    if graph:
        seconds = c._graph_seconds
        points = tuple(row for row in data.trail if data.trail[-1][0]-row[0] <= seconds)
        peak = art.peak_for(points)
        x1, x2, y1, y2 = a, b, top+103, bottom-57
        if points:
            if w >= 388:
                ticks = axis_labels(peak)
                axis_w = c.measure(ticks[0], (FONT_FAMILY, 8))/s+7
                for i, tick in enumerate(ticks):
                    c._text(a, y1+6+i*(y2-y1-12)/3, tick, axis_w, 8, "subtle", tags=READING)
                x1 += axis_w
            c.stamp(x1*s, y1*s, art.graph, round((x2-x1)*s), round((y2-y1)*s), points, seconds, peak,
                    p["primary"], p["success"], mix_color(p["card"], p["muted"], .24),
                    round(s, 2), tags=READING)
            c._graph_hit = (x1+6, x2-6, y1, y2, points, seconds)
            for i in range(4):
                age = (3-i)*seconds//3
                anchor = "w" if i == 0 else "e" if i == 3 else "center"
                c._text(x1+(x2-x1)*i/3, y2+8, f"{age} 秒前" if age else "现在", 68, 8, "subtle",
                        anchor=anchor, tags=READING)
        else:
            c._text((a+b)/2, (y1+y2)/2, data.note or "等待下一次采样…", w-12, 10,
                    "muted", anchor="center", tags=READING)
            caption = ""
    else:
        lines = connection_lines(c.model.line(c.slot), data, False)
        for i, line in enumerate(lines):
            c._text(a, top+113+23*i, line, w, 9, "muted" if i else "text", not i, tags=READING)
    c._text(a, bottom-21, caption, w-(158 if graph else 78), 9, "muted", tags=READING)
    if refresh_details and getattr(c, "_connection_rect", None):
        x, y, room = c._connection_rect
        for i, line in enumerate(connection_lines(c.model.line(c.slot), data, room < 530)):
            c._text(x, y+22*i, line, room, 9, "muted" if i else "text", not i, tags=READING)


def hover(c, event):
    chart = c._graph_hit
    s = c.scale
    x, y = (event.x/s, event.y/s) if event else (-1, -1)
    if chart:
        x1, x2, y1, y2, points, seconds = chart
        if x1-5 <= x <= x2+5 and y1 <= y <= y2:
            age = (1-(x-x1)/(x2-x1))*seconds
            finish = points[-1][0]
            best = min(points, key=lambda sample: abs(finish-sample[0]-age))
            if age <= finish-points[0][0]+1.25:
                if c._graph_cursor == best:
                    return
                c._graph_cursor = best
                c.delete("orbit-tooltip")
                x = x2-(finish-best[0])/seconds*(x2-x1)
                p = c._palette
                c.create_line(round(x*s), y1*s, round(x*s), y2*s, fill=p["chart"],
                              width=max(1,round(s)), dash=(3, 3), tags="orbit-tooltip")
                delta = round(finish-best[0])
                note = (f"{delta} 秒前" if delta else "现在") + f"    ↓ {size(best[1])}/s    ↑ {size(best[2])}/s"
                width = min(x2-x1, c.measure(note, (FONT_FAMILY,9,"bold"))/s + 26)
                cx = min(x2-width/2, max(x1+width/2, x))
                c._box(cx-width/2, y1-3, cx+width/2, y1+28, 10, p["card_alt"],
                       p["border"], tags="orbit-tooltip")
                c._text(cx, y1+12, note, width-10, 9, "text", True, "center", tags="orbit-tooltip")
                return
    if c._graph_cursor is not None:
        c.delete("orbit-tooltip")
        c._graph_cursor = None

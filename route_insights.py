"""A read-only route detail workspace built from previously accepted observations."""
import time
import tkinter as tk
from datetime import datetime

from monitor import APP_VERSION, RELIABILITY_ROUTES, ROUTE_ORDER, group_policy
from observations import Series, binding, full_series, recent_series, route_path
from ui_kit import (
    FONT_BOLD,
    FONT_FAMILY,
    FONT_HERO,
    FONT_SM,
    THEMES,
    CardFrame,
    PaintSurface,
    PillButton,
    ScrollArea,
    SegmentedControl,
    SoftCanvas,
    draw_dot,
    draw_history,
    service_icon_ink,
    stroke_icon,
)

LABELS = dict(zip(ROUTE_ORDER, ("反重力", "Codex", "Claude", "Muse", "国产", "其他"), strict=True))
SMALL = (FONT_FAMILY, 8)


def clock(stamp):
    return datetime.fromtimestamp(stamp).strftime("%H:%M:%S")


class HistoryChart(PaintSurface):
    """Round-by-round values with keyboard and pointer inspection. A gap is never interpolated."""

    # The series, palette and geometry invalidate the canvas explicitly.
    # A visit alone need not rasterize several million pixels at high DPI.
    _retain_on_map = True

    def __init__(self, master):
        super().__init__(master, 284, takefocus=True)
        self.series = Series()
        self.full = False
        self.held = False
        self._index = None
        self._coords = ()
        self._bounds = ()
        self.bind("<Motion>", self._move)
        self.bind("<Leave>", self._clear)
        self.bind("<FocusOut>", self._clear)
        self.bind("<FocusIn>", self._focus)
        self.bind("<Left>", self._previous)
        self.bind("<Right>", self._next)
        self.bind("<Escape>", self._clear)

    def set_data(self, series, full, held):
        if (self.series, self.full, self.held) == (series, full, held):
            return
        self.series, self.full, self.held = series, full, held
        self._coords = ()
        self._index = None
        self._schedule_paint()

    def _focus(self, _=None):
        self._mark(len(self._coords)-1)

    def _previous(self, _=None):
        self._mark(len(self._coords)-1 if self._index is None else max(0, self._index - 1))
        return "break"

    def _next(self, _=None):
        self._mark(0 if self._index is None else min(len(self._coords)-1, self._index + 1))
        return "break"

    def _clear(self, _=None):
        self._mark(None)

    def _move(self, event):
        if not self._coords:
            return
        x1, y1, x2, y2 = self._bounds
        if not (x1-6 <= event.x <= x2+6 and y1-10 <= event.y <= y2+10):
            self._clear()
            return
        self._mark(min(range(len(self._coords)), key=lambda i: abs(self._coords[i][0]-event.x)))

    def _mark(self, index):
        if self._index == index or not self._coords:
            return
        self._index = index
        self._cursor()

    def _cursor(self):
        self.delete("cursor")
        if not self._coords:
            return
        p, s = self._palette, self.scale
        left, top, right, bottom = self._bounds
        count = len(self._coords)
        i = self._index if self._index is not None else count-1
        point = self.series.points[i]
        if self._index is not None:
            x, y = self._coords[i]
            self.create_line(x, top, x, bottom, fill=p["subtle"], dash=(3, 3), tags="cursor")
            r = 6*s
            draw_dot(self, x, y, r, "", outline=p["text"], width=1.5*s, tags="cursor")
        if self.series.total:
            source, val = "直连", f"{point.value}/{self.series.total} 可达"
        else:
            source = "评估" if self.full else ("手测" if point.manual else "巡检")
            val = f"{point.value} ms" if point.value is not None else "未响应"
        detail = f"{i+1}/{count}   {clock(point.at)}   {source}   {val}"
        room = right-left-40*s
        for shorter in (f"{clock(point.at)}  {source}  {val}", f"{source}  {val}", val):
            if self.measure(" ".join(detail.split()), FONT_SM) <= room:
                break
            detail = shorter
        self.label(right, top-24*s, detail, room, FONT_SM, p["text"], anchor="e", tags="cursor")

    def paint(self, width, height):
        self.delete("all")
        p, s, series = self._palette, self.scale, self.series
        self._coords = ()
        if width < 180*s or height < 160*s:
            return
        values = series.summary()
        stride = width / len(values)
        for i, (key, value) in enumerate(values):
            start = i*stride + 10*s
            if i:
                self.create_line(i*stride, 8*s, i*stride, 52*s, fill=p["border"])
            self.label(start, 12*s, key, stride-17*s, FONT_SM, p["muted"])
            value_font = (FONT_FAMILY, 14 if stride >= 122*s else 11, "bold")
            if self.measure(value, value_font) > stride-16*s:
                value_font = (FONT_FAMILY, 9, "bold")
            if self.measure(value, value_font) > stride-16*s:
                value_font = (FONT_FAMILY, 8, "bold")
            self.label(start, 39*s, value, stride-16*s, value_font, p["text"])
        self.create_line(0, 66*s, width, 66*s, fill=p["border"])
        x1, x2 = 57*s, width-13*s
        y1, y2 = 115*s, height-37*s
        self._bounds = x1, y1, x2, y2
        if not series.points:
            self.label(width/2, (y1+y2)/2-9*s, "暂无本节点的记录", width-28*s, FONT_BOLD, p["text"], anchor="center")
            hint = "评估完成后会在这里显示。" if self.full else "本页只读取已有结果，不会后台发起测速。"
            self.label(width/2, (y1+y2)/2+17*s, hint, width-28*s, FONT_SM, p["muted"], anchor="center")
            return
        maximum = series.total or max((v or 0 for v in series.values), default=0)
        title = "可达数" if series.total else "延迟 · ms"
        self.label(10*s, y1-24*s, title, x1+41*s, FONT_BOLD, p["muted"])
        for step in range(3):
            y = y1 + (y2-y1)*step/2
            self.create_line(x1, y, x2, y, fill=p["border"], dash=(3, 3) if step != 2 else ())
            if maximum and (step != 1 or maximum % 2 == 0):
                self.label(x1-10*s, y, str(maximum*(2-step)//2), x1-12*s,
                           SMALL, p["muted"], anchor="e")
        self._coords = draw_history(self, series.points, x1, y1, x2, y2, p,
                                    total=series.total, muted=series.stale or self.held)
        if len(series.points) > 1:
            self.label(x1, height-14*s, clock(series.points[0].at), 70*s, SMALL, p["muted"])
            self.label(x2, height-14*s, clock(series.points[-1].at), 70*s, SMALL, p["muted"], anchor="e")
        footer = "按轮次排列" + ("    × 未响应" if None in series.values else "")
        if self.measure(footer, SMALL) > x2-x1-150*s and None in series.values:
            footer = "× 未响应"
        self.label((x1+x2)/2, height-14*s, footer, x2-x1-150*s, SMALL, p["muted"], anchor="center")
        self._cursor()


def trend_title(slot, path, *, held, expired):
    if slot == "domestic":
        return "国产模型 · 直连"
    if not path:
        return "等待确认当前出口"
    if held and expired:
        return "上次记录（已过期） · " + path[-1]
    if held:
        return "上次记录 · " + path[-1]
    if expired:
        return "历史记录 · 建议重新评估"
    return "当前节点 · " + path[-1]


class ObservationPage(ScrollArea):
    """Selecting a tab never changes the monitored group or schedules a probe."""

    def __init__(self, master, request, back, copy=None):
        super().__init__(master)
        self.slot = "claude"
        self.source = "recent"
        self._request = request
        self._summary = ""
        self._copy = copy
        self._rows = []
        self._panels = []
        self._palette = THEMES["dark"]
        self._last_view = None
        self._wrap = []

        def label(parent, text="", font=FONT_SM, muted=False, bg="card", wrap=False, **pack):
            widget = tk.Label(parent, text=text, font=font, anchor="w", justify="left", bd=0)
            widget.pack(**({"fill": "x"} | pack))
            self._rows.append((widget, bg, "muted" if muted else "text"))
            if wrap:
                self._wrap.append(widget)
            return widget

        head = tk.Frame(self.inner, bd=0)
        head.pack(fill="x", pady=(3, 10))
        self.head = head
        self.back = PillButton(head, text="返回线路", command=back, variant="tonal", padx=12, pady=5)
        self.back.pack(side="right", padx=(8, 2))
        label(head, "测速趋势", FONT_HERO, bg="bg")
        label(head, "查看已有测速记录。切换标签不会测速或换节点。", muted=True, bg="bg", wrap=True, pady=(3, 0))
        self.tabs = SegmentedControl(self.inner, LABELS.items(), value=self.slot, command=self._choose, bg_key="bg")
        self.tabs.pack(anchor="w", pady=(0, 10))
        self.card = CardFrame(self.inner, padx=14, pady=12)
        self.card.pack(fill="x")
        self._panels.append(self.card)
        body = self.card.body
        top = tk.Frame(body, bd=0)
        top.pack(fill="x")
        self.top = top
        self.source_tabs = SegmentedControl(top, [("recent", "本次测速"), ("full", "24 小时评估")],
                                            value=self.source, command=self._source)
        self._icon_edge = max(16, round(20*self.winfo_fpixels("1i")/96))
        self.route_mark = SoftCanvas(top, bd=0, highlightthickness=0,
                                     width=self._icon_edge, height=self._icon_edge)
        self.route_mark.pack(side="left", padx=(0, 7))
        self._mark = None
        self.route = label(top, font=FONT_BOLD)
        self.heading = label(body, font=(FONT_FAMILY, 13, "bold"), wrap=True, pady=(8, 4))
        self.context = label(body, muted=True, wrap=True, pady=(0, 8))
        self.chart = HistoryChart(body)
        self.chart.pack(fill="x")
        self.reason = label(body, muted=True, wrap=True, pady=(6, 0))
        self.note_card = CardFrame(self.inner, padx=14, pady=12)
        self.note_card.pack(fill="x", pady=(10, 0))
        self._panels.append(self.note_card)
        self.share = PillButton(self.note_card.body, text="复制脱敏摘要", command=self._copy_summary,
                                variant="tonal", padx=10, pady=5)
        self.share.pack(anchor="w", side="bottom", pady=(9, 0))
        self.changes_heading = label(self.note_card.body, font=FONT_BOLD, wrap=True)
        self.changes = label(self.note_card.body, muted=True, wrap=True, pady=(6, 0))
        self.footnote = label(self.inner, muted=True, bg="bg", wrap=True, pady=(10, 5))
        self.inner.bind("<Configure>", self._wrap_text, add="+")
        self._last_width = None

    def _wrap_text(self, event):
        if event.width <= 1 or self._last_width == event.width:
            return
        self._last_width = event.width
        for widget in self._wrap:
            width = event.width - (self.back.winfo_reqwidth()+18 if widget.master is self.head else 38)
            widget.configure(wraplength=max(80, width))
        # Fit all six tabs on narrow displays without horizontal scrolling.
        available = event.width-24
        label_w = sum(self.chart.measure(text, (FONT_FAMILY, 9, "bold")) for text in LABELS.values())
        self.tabs.set_padding(min(16, max(2, (available-label_w)//12)))

    def _choose(self, slot):
        if slot not in LABELS:
            return
        self.slot = slot
        self.source = "recent"
        self.tabs.set(slot)
        self.source_tabs.set(self.source)
        self.canvas.yview_moveto(0)
        if self._request:
            self._request()

    def _source(self, value):
        self.source = value if self.allows_full else "recent"
        if self._request:
            self._request()

    @property
    def allows_full(self):
        return self.slot != "domestic" and self.slot not in RELIABILITY_ROUTES

    def set_animation_enabled(self, enabled):
        super().set_animation_enabled(enabled)
        for control in (self.back, self.tabs, self.source_tabs, self.share):
            control.set_animation_enabled(enabled)

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self._palette = palette
        self.head.configure(bg=palette["bg"])
        self.top.configure(bg=palette["card"])
        self.route_mark.configure(bg=palette["card"])
        for widget, bg, fg in self._rows:
            widget.configure(bg=palette[bg], fg=palette[fg])
        for widget in (*self._panels, self.back, self.tabs, self.source_tabs, self.chart, self.share):
            widget.apply_theme(palette)
        self._last_view = None

    def _copy_summary(self):
        if self._request:
            self._request()
        if self._copy and self._summary:
            self._copy(self._summary)

    def show_readings(self, settings, data, signature, watch, store, card, *, stale=False,
                      unavailable="", now=None):
        slot = self.slot
        now = time.time() if now is None else now
        group = binding(settings, slot)
        path = ("DIRECT",) if slot == "domestic" else route_path(data, group)
        trail = watch.trails.get(slot) if signature == watch.signature else None
        if trail and trail.path != path:
            trail = None
        full = self.source == "full" and self.allows_full
        if full:
            series = full_series(store, settings, data, signature, slot, path[-1] if path else "", now)
        else:
            series = recent_series(trail, now)
        # Explicitly separate controller group selection from rule hits and egress evidence.
        held = stale or bool(unavailable)
        status = unavailable or card._status
        ink = "gray" if held else card._status_color
        subtitle = " · ".join((LABELS[slot], status))
        if full and series.grade:
            grade = "" if series.grade == "—" else f"{series.grade} 级 · "
            subtitle += f"   历史 {grade}{series.score} 分"
        title = trend_title(slot, path, held=held, expired=series.stale)
        badges = tuple(str(text) for text in card._badges if "勾选" not in text and "收起" not in text)
        context = "  ·  ".join((" → ".join(path[:-1]) or group, *badges))
        if full:
            hint = series.reason
        elif slot == "domestic":
            hint = "每轮记录勾选目标中获得预期响应的数量。勾选范围或超时改变后重新累计。"
        elif series.points:
            hint = "按最终测速结果统计。波动越小越稳定。至少需要 3 轮成功测速才能计算。"
        else:
            hint = "等待下一轮测速，或到「策略组」点「各组测速」。"
        if slot in RELIABILITY_ROUTES:
            hint += " 此路不参与全量评估。"
        if held:
            hint = "分流状态尚未确认。这里仅显示策略组记录。 " + hint
        if series.stale and not full:
            hint = "记录超过 2 小时，建议重新评估。 " + hint
        count = trail.change_count if trail else 0
        if slot == "domestic":
            changes_head = "直连范围"
            changes = "请在「策略组」的国产卡片中选择测速目标。测试结果不代表账号状态。"
        else:
            changes_head = f"本次连接 · 观测到 {count} 次路径变化"
            changes = "\n".join(f"{clock(at)}     {old}  →  {new}" for at, old, new in
                                reversed(trail.changes)) if count else (
                "从首次读取开始记录。仅在控制器确认当前节点改变时更新。" if trail else "尚未读到当前线路。")
            if count > 5:
                changes_head += " · 仅列最近 5 次"
            if not full:
                policy = group_policy(settings, group)
                if not policy["monitor_enabled"]:
                    hint = "定时测速已关闭，仅记录手动测速。 " + hint
        foot = ("仅统计近 24 小时、最多 20 轮全量评估。最新样本超过 2 小时则标记过期。" if full
                else "仅保留本次连接中当前路径最近 20 轮的结果，不写入磁盘。切换路径后从头累计。")
        foot += " 组内变化不等于公网 IP 变化。"
        # Share only bounded, numeric statistics. Never reuse visible controller text.
        origin = "24 小时评估" if full else "本次测速"
        safe = [f"FlClash 节点监控 v{APP_VERSION} · {LABELS[slot]} · {origin}"]
        if held:
            safe.append("状态待确认，仅供参考")
        if series.stale:
            safe.append("样本已过期")
        if series.points:
            safe.extend(f"{name} {value}" for name, value in series.summary())
            if not full:
                safe.append(f"手动测量 {sum(bool(p.manual) for p in series.points)} 轮")
        else:
            safe.append("无有效样本")
        if slot != "domestic" and not full:
            safe.append(f"记录到 {count} 次路径变化")
        self._summary = "\n".join(safe)
        state = (slot, full, series, held, subtitle, ink, title, context, hint, changes_head, changes, foot)
        if state == self._last_view:
            return
        self._last_view = state
        if self.allows_full:
            if not self.source_tabs.winfo_manager():
                self.source_tabs.pack(side="right", before=self.route, padx=(8, 0))
        else:
            self.source_tabs.pack_forget()
        p = self._palette
        self._mark = stroke_icon(self.route_mark, slot, 0, 0, self._icon_edge, service_icon_ink(slot, p), item=self._mark)
        self.route.configure(text=subtitle, fg=p["status_inks"].get(ink, p["muted"]))
        self.heading.configure(text=title)
        self.context.configure(text=context)
        self.reason.configure(text=hint)
        self.chart.set_data(series, full, held)
        self.changes_heading.configure(text=changes_head)
        self.changes.configure(text=changes)
        self.footnote.configure(text=foot)

    def destroy(self):
        self._request = None
        super().destroy()

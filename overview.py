"""Inline home page. The six service buttons only select a view in this widget."""

import time
import unicodedata

from monitor import ROUTE_ORDER
from ui_kit import (
    FONT_FAMILY,
    PaintSurface,
    ScrollArea,
    draw_rounded_rect,
    mix_color,
    stroke_icon,
    system_animations_enabled,
)


class HomePage(ScrollArea):
    def __init__(self, master, command):
        super().__init__(master)
        self.surface = Dashboard(self.inner, command, self.canvas)
        self.surface.pack(fill="x")

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self.surface.apply_theme(palette)

    def set_animation_enabled(self, enabled):
        self.surface.set_animation_enabled(enabled)


class Dashboard(PaintSurface):
    """A single, responsive, keyboard-operable drawing surface in logical pixels."""

    def __init__(self, parent, command, viewport=None):
        super().__init__(parent, 660, takefocus=True)
        self.command = command
        self.view = viewport
        self.model = None
        self.slot = "claude"
        self.expanded = True
        self.tools = False
        self._pressed_view = None
        self._reveal = ""
        self.hits = {}
        self.hover = self.pressed = self.focus_key = ""
        self._animation = None
        self._animate = system_animations_enabled()
        self._knob = 0.
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", self._leave)
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", self._focus)
        self.bind("<FocusOut>", self._blur)
        self.bind("<Unmap>", self._unmap, add="+")
        for key in ("Left", "Right", "Up", "Down", "Tab", "Return", "space", "Escape"):
            self.bind("<" + key + ">", self._key)
        self.bind("<Shift-Tab>", self._key)

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self.configure(bg=palette["bg"])

    def set_animation_enabled(self, enabled):
        self._animate = bool(enabled)
        if not enabled:
            self._stop_switch()

    def _stop_switch(self):
        if self._animation is not None:
            self.after_cancel(self._animation)
            self._animation = None
        if self.model:
            self._knob = float(not self.model.paused and bool(self.model.automatic))
            self._schedule_paint()

    def _move_knob(self, start, origin):
        self._animation = None
        elapsed = min(1., (time.monotonic() - start) / .16)
        target = float(not self.model.paused and bool(self.model.automatic))
        self._knob = target + (origin - target) * (1 - elapsed) ** 3
        self._schedule_paint()
        if elapsed < 1 and self.winfo_ismapped():
            self._animation = self.after(16, self._move_knob, start, origin)

    def present(self, model):
        if model == self.model:
            return
        old = self.model
        self.model = model
        if not old or model.paused != old.paused or bool(model.automatic) != bool(old.automatic):
            origin = self._knob
            self._stop_switch()
            if old and self._animate and self.winfo_ismapped():
                self._move_knob(time.monotonic(), origin)
        self._schedule_paint()

    def _unmap(self, _):
        self._stop_switch()
        self.pressed = self.hover = self.focus_key = ""
        self.configure(cursor="")

    def destroy(self):
        self._stop_switch()
        self.command = self.view = None
        super().destroy()

    def _hit(self, event):
        x, y = event.x / self.scale, event.y / self.scale
        return next((k for k, (a, b, c, d) in self.hits.items() if a <= x < c and b <= y < d), "")

    def _motion(self, event):
        key = self._hit(event)
        if key != self.hover:
            self.hover = key
            self.configure(cursor="hand2" if key else "")
            self._schedule_paint()

    def _leave(self, _):
        self.hover = ""
        self.configure(cursor="")
        self._schedule_paint()

    def _action_identity(self, key):
        if not self.model:
            return None
        row = self.model.line(self.slot)
        if key in ("pause", "configure"):
            return (key, self.model.paused, self.model.automatic, self.model.connected)
        if key in ("quick", "connect"):
            return (key, self.model.quick)
        return (key, self.slot, row.group, row.node, row.controls)

    def _press(self, event):
        self.pressed = self._hit(event)
        self._pressed_view = self._action_identity(self.pressed)
        if self.pressed:
            self.focus_set()
            self.focus_key = ""
        self._schedule_paint()

    def _release(self, event):
        initial, self.pressed = self.pressed, ""
        if (initial and initial == self._hit(event)
                and self._pressed_view == self._action_identity(initial)):
            self.activate(initial)
        self._pressed_view = None
        self._schedule_paint()

    def _focus(self, _):
        if not self.pressed and not self.focus_key:
            self._move_focus("pick/" + self.slot)

    def _blur(self, _):
        self.focus_key = self.pressed = ""
        self._schedule_paint()

    def _move_focus(self, key):
        self.focus_key = key
        if self.view is not None and key in self.hits:
            _, top, _, bottom = self.hits[key]
            offset = self.view.canvasy(0) / self.scale
            height = self.view.winfo_height() / self.scale
            if top < offset or bottom > offset + height:
                y = (top - 10) if top < offset else (bottom - height + 10)
                self.view.yview_moveto(max(0., y * self.scale / max(1, self.winfo_height())))
        self._schedule_paint()

    def _key(self, event):
        key = event.keysym
        if not self.model:
            return
        if key in ("Left", "Right"):
            index = (ROUTE_ORDER.index(self.slot) + (1 if key == "Right" else -1)) % len(ROUTE_ORDER)
            self.activate("pick/" + ROUTE_ORDER[index])
            self._move_focus("pick/" + self.slot)
        elif key in ("Down", "Up", "Tab", "ISO_Left_Tab"):
            keys = tuple(self.hits)
            if not keys:
                return
            reverse = key in ("Up", "ISO_Left_Tab") or (key == "Tab" and event.state & 1)
            pos = keys.index(self.focus_key) if self.focus_key in keys else (-1 if not reverse else len(keys))
            nxt = pos + (-1 if reverse else 1)
            if not 0 <= nxt < len(keys) and key in ("Tab", "ISO_Left_Tab"):
                return
            self._move_focus(keys[nxt % len(keys)])
        elif key == "Escape":
            self.expanded = self.tools = False
            self._move_focus("pick/" + self.slot)
        elif self.focus_key in self.hits:
            self.activate(self.focus_key)
        return "break"

    def activate(self, key):
        if not self.model:
            return
        previous = self.slot
        if key.startswith("pick/"):
            slot = key.partition("/")[2]
            if slot in ROUTE_ORDER:
                self.slot = slot
        elif key == "attention":
            issues = [r.slot for r in self.model.issues]
            if issues:
                self.slot = issues[(issues.index(self.slot) + 1) % len(issues)] if self.slot in issues else issues[0]
        elif key == "details":
            self.expanded = not self.expanded
            self._reveal = "details" if self.expanded else ""
        elif key in ("controls", "configure"):
            if self.model.line(self.slot).controls:
                self.tools = key == "configure" or not self.tools
                self._reveal = "controls" if self.tools else ""
            elif key == "configure" and self.command:
                self.command("group-settings", self.slot)
        elif key == "pick-other":
            self.slot = "other"
        elif self.command:
            self.command(key, self.slot)
        if previous != self.slot:
            self.tools = False
        self._schedule_paint()

    def _box(self, a, b, c, d, r, bg, border=""):
        s = self.scale
        draw_rounded_rect(self, a*s, b*s, c*s, d*s, r*s, fill=bg, outline=border, width=1)

    def _text(self, x, y, text, width, size=10, color="text", bold=False, anchor="w", tail=False):
        font = (FONT_FAMILY, size, "bold" if bold else "normal")
        # Controller-provided names may contain line separators.
        text = " ".join(str(text).split())
        # YaHei does not cover flag pairs and supplementary emoji. Draw the
        # meaningful name here, keep the unmodified controller key for actions.
        plain = "".join(c for c in text if not 0x1F000 <= ord(c) <= 0x1FAFF
                        and c not in ("\ufe0f", "\u200d") and unicodedata.category(c) != "Cc").strip()
        text = plain or text
        ink = self._palette.get(color, color)
        s = self.scale
        return self.label(round(x*s), round(y*s), text, max(0, round(width*s)-3),
                          font, ink, anchor=anchor, tail=tail) / s

    def _dot(self, x, y, r, color):
        s = self.scale
        self.create_oval((x-r)*s, (y-r)*s, (x+r)*s, (y+r)*s, fill=color, outline="")

    def _icon(self, name, x, y, edge, color):
        stroke_icon(self, name, x*self.scale, y*self.scale, edge*self.scale, color)

    def _rule(self, x, y, end, color=None):
        self.create_line(x*self.scale, y*self.scale, end*self.scale, y*self.scale,
                         fill=color or self._palette["border"])

    def _hot(self, key, a, b, c, d):
        self.hits[key] = (a, b, c, d)
        return key in (self.hover, self.pressed)

    def _button(self, key, x, y, width, label, *, dark=False):
        p = self._palette
        hot = self._hot(key, x, y-17, x+width, y+17)
        bg = p["text"] if dark else p["card_hover" if hot else "card_alt"]
        if dark and hot:
            bg = mix_color(bg, p["card"], .13)
        self._box(x, y-17, x+width, y+17, 10, bg)
        self._text(x+width/2, y, label, width-8, 9, "card" if dark else "text", True, "center")

    def _power(self, w, compact):
        p, d = self._palette, self.model
        cx = w - (69 if compact else 92)
        if not d.connected:
            self._button("connect", cx-49, 70, 98, d.quick, dark=True)
            return
        configure = not d.automatic and not d.paused
        hot = self._hot("configure" if configure else "pause", cx-57, 19, cx+57, 140)
        self._box(cx-64, 13, cx+64, 148, 18, p["card_hover" if hot else "card_alt"])
        y = 68
        ink = mix_color(p["switch_off"], p["switch_on"], self._knob)
        if hot:
            ink = mix_color(ink, p["text"], .13)
        self._box(cx-42, y-23, cx+42, y+23, 23, ink)
        x = cx - 19 + self._knob * 38
        self._dot(x, y, 19.25, "#ffffff")
        self._icon("power", x-10, y-10, 20, ink)
        self._text(cx, 110, "自动切换", 116, 10, "text", True, "center")
        state = ("本次已暂停" if d.temporary else "已暂停") if d.paused else f"{d.automatic} 组已授权"
        if configure:
            state = "设置本组 ›" if hot else "未授权 · 设置"
        elif hot:
            state = "恢复各组" if d.paused else "暂停各组"
        self._text(cx, 132, state, 118, 9, "muted", anchor="center")

    def _chips(self, x, y, end, row):
        p = self._palette
        options = []
        if row.node:
            options.append((row.node, "text", True))
        if row.metric:
            options.append((row.metric, row.tone, False))
        if end-x >= 322 or not options:
            options.append((row.rule, "muted", False))
        rooms = end-x
        for idx, (title, tone, tail) in enumerate(options):
            left = len(options) - idx - 1
            limit = rooms - 106*left
            if limit < 58:
                continue
            has_dot = tone not in ("muted", "text")
            mark = 13 if has_dot else 0
            length = self.measure(title, (FONT_FAMILY, 9, "bold")) / self.scale
            width = min(limit, max(64, length + 26 + mark))
            self._box(x, y-15, x+width, y+15, 9, p["card"], p["border"])
            if has_dot:
                self._dot(x+13, y, 3.3, p[tone])
            self._text(x+(width+mark)/2, y, title, width-16-mark, 9, tone, True, "center", tail)
            x += width+8
            rooms = end-x

    def _hero(self, w, pad, row):
        p, d = self._palette, self.model
        small = w < 555
        cols = 3 if w < 620 else 6
        tiny = w < 396
        extra = 36 if tiny and d.connected else 0
        bottom = 222 + (46 if cols == 3 else 0) + extra
        self._box(1, 1, w-1, bottom, 18, p["card"], p["border"])
        link = p["success" if d.connected else ("danger" if row.tone == "danger" else "muted")]
        pill = 112 if d.connected else 78
        self._box(pad, 19, pad+pill, 45, 13, mix_color(p["card"], link, .115))
        self._dot(pad+15, 32, 3.5, link)
        self._text(pad+26, 32, d.connection, pill-30, 9, link, True)
        end = w - (139 if small else 173)
        count = len(d.issues)
        left = pad+pill+13
        if d.connected and end-left >= 272:
            self._text(left, 32, "监控已运行 " + d.uptime, 173, 9, "muted")
            left += 178
        if d.connected:
            if count and end-left >= 95:
                hot = self._hot("attention", left, 16, left+95, 48)
                self._text(left+2, 32, f"{count} 路待查看  ›", 90, 9, "text" if hot else "warn", True)
            elif not count and end-left >= 80:
                self._text(left, 32, f"{d.ready} / 6 路就绪", end-left, 9, "muted")
        elif end-left > 110:
            self._text(left, 32, "FlClash 节点监控", end-left, 9, "muted")
        self._power(w, small)
        size = 24 if w >= 720 else (21 if w >= 490 else 17)
        while self.measure(row.title, (FONT_FAMILY, size, "bold")) / self.scale > end-pad-5 and size > 14:
            size -= 1
        if tiny and d.connected and len(row.title) > 7:
            self._text(pad, 79, row.name, end-pad, 13, "muted", True)
            self._text(pad, 116, row.status, end-pad, 16, "text", True)
        else:
            self._text(pad, 96 if tiny and d.connected else 80, row.title, end-pad, size, "text", True)
        if d.connected:
            self._chips(pad, 128+extra, w-pad if tiny else end, row)
        else:
            self._text(pad, 126, "核对核心与策略组", end-pad, 10, "muted")
        self._rule(pad, 161+extra, w-pad)
        space = (w-2*pad+6)/cols
        for idx, item in enumerate(d.lines):
            x, y = pad+idx % cols*space, 192+extra+46*(idx // cols)
            width = space-6
            current = item.slot == self.slot
            key = "pick/" + item.slot
            hot = self._hot(key, x, y-19, x+width, y+19)
            if current or hot:
                self._box(x, y-19, x+width, y+19, 10, p["active_card" if current else "card_hover"],
                          p["active_border"] if current else "")
            font_width = self.measure(item.name, (FONT_FAMILY, 9, "bold")) / self.scale
            offset = max(6, (width-font_width-37)/2)
            show_icon = width >= 95
            if show_icon:
                self._icon(item.slot, x+offset, y-8, 16, p["text" if current else "muted"])
            xtext = x+offset+(22 if show_icon else 0)
            self._text(xtext, y, item.name, x+width-xtext-17, 9, "text", current)
            self._dot(x+min(width-10, xtext-x+font_width+10), y, 3.3,
                      p["border_strong" if item.tone == "muted" else item.tone])
        return bottom

    def _metrics(self, w, y):
        p, d = self._palette, self.model
        other = d.line("other")
        narrow = w < 556
        gap = 12
        width = (w-gap*(1 if narrow else 2)) / (2 if narrow else 3)
        remaining, quota = ("订阅剩余", d.expiry, "calendar"), ("订阅用量", d.usage, "quality")
        if d.connected and d.mode == "rule":
            if d.expiry[0] == "未提供":
                remaining = ("监控范围", (f"{d.monitor_count} 路", "订阅未提供到期时间", "text"), "watch")
            if d.usage[0] == "未提供":
                quota = ("规则核对", (f"{d.rule_count} / 6 路", "订阅未提供用量", "text"), "check")
        elif not d.connected:
            remaining = ("订阅剩余", ("—", "连接后读取", "muted"), "calendar")
            quota = ("订阅用量", ("—", "连接后读取", "muted"), "quality")
        for i, (name, data, icon) in enumerate((remaining, quota,
                                                ("其他流量", (other.node or other.status,
                                                 other.group or "查看线路", "text"), "other"))):
            value, sub, tone = data
            x, top, inner = i*(width+gap), y, width
            if i == 2 and narrow:
                x, top, inner = 0, y+126, w
            pad = 19 if inner > 231 else 14
            edge = x+inner-1
            hot = i == 2 and self._hot("pick-other", x+1, top, edge, top+114)
            self._box(x+1, top, edge, top+114, 15, p["card_hover" if hot else "card"], p["border"])
            self._icon(icon, edge-pad-16, top+17, 16, p["muted"])
            self._text(x+pad, top+25, name, inner-2*pad-23, 10, "muted", True)
            size = 17 if i < 2 else 13
            if tone == "muted":
                size = 14
            if i < 2:
                while self.measure(value, (FONT_FAMILY, size, "bold"))/self.scale > inner-2*pad-6 and size > 12:
                    size -= 1
            self._text(x+pad, top+57, value, inner-2*pad, size, tone, True, tail=i == 2)
            if i == 1 and d.fraction is not None:
                percent = "不足 1%" if 0 < d.fraction < .01 else f"{d.fraction*100:.1f}".removesuffix(".0")+"%"
                self._text(x+pad, top+83, sub, inner-2*pad-56, 9, "muted")
                self._text(edge-pad, top+83, percent, 57, 9, tone, True, "e")
                self._box(x+pad, top+97, edge-pad, top+101, 2, p["border"])
                if d.fraction:
                    bar = max(2, (edge-x-2*pad)*d.fraction)
                    self._box(x+pad, top+97, x+pad+bar, top+101, 2, p[tone])
            else:
                self._text(x+pad, top+88, sub, inner-2*pad, 9, "muted", tail=i == 2)
        return y + (240 if narrow else 114)

    def _path(self, w, pad, y, row):
        p = self._palette
        if not self.model.connected or not row.group:
            self._text(pad, y, "尚未取得有效的分流路径", w-2*pad, 10, "muted")
            return
        items = ("本机", row.group, row.node or "待确认", row.name)
        if row.group == "DIRECT" or row.node == row.group or w < 397:
            items = ("本机", row.node or row.group, row.name)
        span = w-2*pad
        desired = [self.measure(s, (FONT_FAMILY, 9, "bold"))/self.scale+9 for s in items]
        count = len(items)-1
        max_label = max(48, (span-count*25-desired[0]-desired[-1])/(count-1))
        widths = [min(length, max_label) if 0<i<count else length for i,length in enumerate(desired)]
        gap = min(100, max(19, (span-sum(widths))/count))
        left = pad
        for idx, (text, width) in enumerate(zip(items, widths, strict=True)):
            if idx:
                self._rule(left, y, left+gap-18, p["border_strong"])
                self._icon("next", left+gap-18, y-7, 14, p["subtle"])
                left += gap
            left += self._text(left, y, text, width, 9, "muted" if not idx else "text",
                               idx == count, tail=True) + 8

    def _controls(self, w, pad, y, row):
        p, d, controls = self._palette, self.model, row.controls
        if not controls:
            return
        narrow = w < 550
        self._box(pad, y, w-pad, y+(129 if narrow else 92), 12, p["card_alt"])
        start = pad+10
        end = w-pad-10
        items = [("manual", "手动"), ("monitor", "仅监控")]
        if controls.automatic:
            items.append(("auto", "自动切换"))
        available = end-start-(0 if narrow else 124)
        cell = min(108, (available+5)/len(items))
        for i, (mode, label) in enumerate(items):
            x = start+i*cell
            hot = self._hot("mode/"+mode, x, y+10, x+cell-5, y+44)
            selected = controls.mode == mode
            self._box(x, y+10, x+cell-5, y+44, 9,
                      p["text"] if selected else p["card_hover"] if hot else p["card"])
            self._text(x+(cell-5)/2, y+27, label, cell-10, 9, "card" if selected else "text", True, "center")
        if controls.locked or controls.can_lock:
            self._button("lock", start if narrow else end-99, y+(68 if narrow else 27),
                         99, "解锁节点" if controls.locked else "锁定节点", dark=controls.locked)
        if controls.mode == "auto":
            note = ("自动切换已暂停，巡检继续。" if d.paused else
                    "节点已锁定，自动切换暂停。" if controls.locked else "按本组的候选地区和策略切换。")
        elif controls.mode == "monitor":
            note = "本组定时测速，监控器不换节点。"
        else:
            note = "已停止本组巡检和自动切换。"
        self._text(start+2, y+(105 if narrow else 66), note, end-start-2, 9, "muted")

    def _detail(self, w, pad, y, row):
        p, d = self._palette, self.model
        narrow = w < 608
        actions = [("manage", "选择测速项" if row.slot == "domestic" else "管理线路"),
                   ("observe", "查看趋势")]
        if row.action == "settings":
            actions[0] = ("settings", "检查设置")
        if row.checkable:
            actions.append(("measure", "测速中…" if d.measuring == row.slot else "复测本组"))
        if not d.connected:
            actions = [("settings", "连接与设置")]
        records = [
            ("核心模式", {"rule": "规则模式", "global": "全局模式", "direct": "直连模式"}.get(d.mode, "待核对")),
            ("网络入口", d.system),
            ("本组测速", row.sample),
        ]
        if row.slot in ("claude", "muse"):
            records.append(("出口核对", d.exit_note or "尚未手动核对"))
        height = 205 + (48 if narrow else 0)
        opened = self.tools and row.controls
        controls_height = 145 if w < 550 else 108
        if opened:
            height += controls_height
        if self.expanded:
            height += 12+len(records)*36
        self._box(1, y, w-1, y+height, 16, p["card"], p["border"])
        accent = p[row.tone]
        self._dot(pad+15, y+37, 15, mix_color(p["card"], accent, .115))
        self._icon("check" if row.tone == "success" else "info", pad+6, y+28, 18, accent)
        label = "线路检查" if d.connected else "连接检查"
        self._text(pad+41, y+36, label, w-2*pad-144, 13, "text", True)
        self._button("quick", w-pad-98, y+36, 98, d.quick, dark=True)
        self._text(pad, y+76, row.reason, w-2*pad, 9 if w < 385 else 10, "muted")
        self._path(w, pad, y+111, row)
        self._rule(pad, y+137, w-pad)
        x = pad
        size = min(105, (w-2*pad-16)/max(1, len(actions))) if narrow else 103
        for key, title in actions:
            self._button(key, x, y+171, size, title)
            x += size + 8
        y += 171 + (48 if narrow else 0)
        if row.controls:
            mode = {"manual": "手动", "monitor": "仅监控", "auto": "自动切换"}[row.controls.mode]
            if row.controls.locked:
                mode = "节点锁定"
            self._button("controls", pad if narrow else x, y, 110, mode+" · "+("收起" if opened else "设置"),
                         dark=bool(opened))
        right = w-pad
        hot = self._hot("details", right-110, y-17, right, y+17)
        self._text(right-21, y, "收起详情" if self.expanded else "检查详情", 86, 9,
                   "text" if hot else "muted", True, "e")
        self._icon("up" if self.expanded else "down", right-16, y-8, 16, p["muted"])
        if opened:
            self._controls(w, pad, y+31, row)
            y += controls_height
        if self.expanded:
            self._rule(pad, y+26, right)
            for i, (name, value) in enumerate(records):
                line = y+52+i*36
                self._text(pad, line, name, 93, 10, "muted")
                self._text(right, line, value, w-2*pad-99, 10, "text", anchor="e")
        return height

    def paint(self, width, height):
        if not self.model or width < 32:
            return
        self.delete("all")
        self.hits = {}
        w = width / self.scale
        pad = 24 if w >= 720 else (18 if w >= 490 else 12)
        row = self.model.line(self.slot)
        top = self._hero(w, pad, row)
        bottom = self._metrics(w, top+13)
        bottom += 13+self._detail(w, pad, bottom+13, row)
        if self.focus_key in self.hits:
            a, b, c, d = self.hits[self.focus_key]
            self._box(max(1, a-1), b-1, min(w-1, c+1), d+1, 11, "", self._palette["active_border"])
        extent = round((bottom+3)*self.scale)
        if int(self.cget("height")) != extent:
            self.configure(height=extent)
        if self._reveal and self.view is not None and self.winfo_ismapped():
            self._reveal = ""
            self.after_idle(self._reveal_details)

    def _reveal_details(self):
        if self.view is not None and self.winfo_ismapped():
            self.view.yview_moveto(1.0)

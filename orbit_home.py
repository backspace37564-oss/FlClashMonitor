"""Orbit is a view of Dashboard's immutable snapshot, not a second controller."""

from __future__ import annotations

import orbit_art as art
from subscription_summary import format_bytes
from ui_kit import FONT_FAMILY, MotionClock, mix_color, service_icon_ink


def _ease(t):
    return t*t*(3-2*t)


def _mode(row, paused):
    if not row.controls:
        return "直连" if row.node == "直连" else "线路详情"
    if row.controls.locked:
        return "节点锁定"
    if row.controls.mode == "auto" and paused:
        return "已暂停"
    return {"manual": "手动选点", "monitor": "仅测速", "auto": "自动切换"}[row.controls.mode]


def _short_metric(row):
    if row.exit_failed:
        return "未通过"
    if row.metric:
        return row.metric
    return {"等待测速": "待测速", "仅手动测速": "手动", "正在核对线路": "核对中"}.get(
        row.status, row.status)


def _cta(row, model):
    if not model.connected:
        return "connect", model.quick, "power"
    if row.action == "settings":
        return "settings", "检查设置", "settings"
    if row.action == "group-settings":
        return "group-settings", "检查分流", "settings"
    if row.slot == "domestic":
        return "manage", "查看测速项", "settings"
    if row.controls and row.controls.locked:
        return "controls", "管理锁定", "settings"
    if row.controls and row.controls.automatic and row.group and row.group != "DIRECT":
        return "pick-node", "切换节点", "routes"
    return "manage", ("应用分流" if row.slot == "other" else "管理线路"), "routes"


class OrbitHome:
    """Canvas composition shared by classic monitoring and the independent client."""

    orbit = False
    _room = 0
    _tools_at_top = False
    _arc_sprite = _arc_progress = _arc_key = _arc_scene = None
    _graph_seconds = 60
    _graph_hit = _graph_cursor = None

    def set_dashboard(self, value):
        enabled = value in ("orbit", "native")
        if self.orbit == enabled:
            return
        self._stop_arc()
        self._stop_slide()
        self._stop_switch()
        self._stop_reveal()
        self._invalidate_actions()
        self._tools_at_top = False
        self._tab_item = self._tab_target = self._switch_position = None
        self._graph_hit = self._graph_cursor = None
        self.orbit = enabled
        self._schedule_paint()

    def _stop_arc(self):
        if self._arc_progress is not None:
            MotionClock.for_widget(self).cancel(self, "home-orbit")
        if self._arc_sprite is not None:
            self.delete(self._arc_sprite)
        self._arc_key = self._arc_scene = self._arc_progress = self._arc_sprite = None

    def _arc_frame(self, fraction):
        if self._arc_scene is None or self._arc_sprite is None:
            return
        self._arc_progress = fraction
        if fraction >= 1:
            self.delete(self._arc_sprite)
            self._arc_progress = self._arc_sprite = None
            return
        view, left, top, width, height, size = self._arc_scene
        x, y = art.point(view, fraction)
        self.coords(self._arc_sprite, round(left+x*width-size/2), round(top+y*height-size/2))

    def _planet(self, w, top, height, row=None):
        """Stretch only the quiet half. Cache the sky in stable width buckets."""
        p, s = self._palette, self.scale
        dark = p["name"] == "dark"
        bed = "#141420" if dark else "#f7f8ff"
        rim = "#373549" if dark else "#d6dcf4"
        self._box(1, top, w-1, top+height, 21, bed, rim)
        view = art.projection(row.area) if row else "relay"
        if w < 410:
            self._stop_arc()
            return w-17
        fraction = .72 if w >= 920 else .66 if w >= 720 else .57 if w >= 560 else .47
        wide = max(1, min(48 * int(w*fraction/48), round(height*3.35)))
        left, y = round((w-2)*s)-round(wide*s), round(top*s)+1
        aw, ah = round(wide*s), max(1, round((top+height)*s)-1-y)
        route = bool(row and w >= 600 and self.model.connected and row.node
                     and row.node != "直连" and row.checkable and not row.exit_failed
                     and row.status not in ("已拦截", "规则冲突"))
        self.stamp(left, y, art.scene, aw, ah, round(20*s), dark, bed, view, route, static=True)
        # No origin is inferred. Names without a current measurement are explicitly marked.
        if route:
            for i in (0, 1):
                x, z = art.point(view, i)
                cx = (left+x*aw)/s
                center = (y+z*ah)/s + 26
                tag = "本机"
                if i == 1:
                    tag = row.area if row.area not in ("", "未识别", "其他") else "出口"
                    if tag != "出口" and not row.measured:
                        tag += " · 推断"
                span = min(105, max(48, self.measure(tag, (FONT_FAMILY, 9, "bold"))/s+21))
                cx = min(w-17-span/2, max(left/s+span/2, cx))
                center = min(top+height-20, center)
                self._box(cx-span/2, center-12, cx+span/2, center+12, 8, bed, p["rim"] if dark else rim)
                self._text(cx, center, tag, span-6, 9, "text", True, "center")
            if w >= 800:
                self._text(w-22, top+20, "线路示意", 68, 8, "subtle", anchor="e")
            key = (self._session_revision, row.slot, row.group, row.node, view)
            previous = self._arc_key
            if key != previous:
                self._stop_arc()
                self._arc_key = key
            # The highlight follows a change in the displayed projection. It is
            # decorative. Only the existing switch feedback layer confirms writes.
            if (self._animate and self.winfo_viewable()
                    and (key != previous or self._arc_progress is not None)):
                size = max(12, round(23*s))
                self._arc_scene = view, left, y, aw, ah, size
                self._arc_sprite = self.stamp(left, y, art.flare, size, not dark)
                if self._arc_progress is None:
                    self._arc_frame(0.)
                    MotionClock.for_widget(self).tween(self, "home-orbit", 0., 1., duration=.62,
                                                       easing=_ease, frame=self._arc_frame, restore=False)
                else:
                    self._arc_frame(self._arc_progress)
        else:
            self._stop_arc()
        return min(w-14, left/s + wide*(.104 if route else .095))

    def _orbit_top(self, w):
        p, d = self._palette, self.model
        short = self._density > 0
        y = 25 if short else 29
        narrow = w < 610
        self._text(1, y, "网络概览", 138, 17 if narrow else 19, "text", True)
        edge = 117 if narrow else 131
        color = "success" if d.connected else "muted"
        span = min(114 if d.connected else 80, max(62, w-edge-102))
        self._box(edge, y-14, edge+span, y+14, 14, mix_color(p["bg"], p[color], .115))
        self._dot(edge+15, y, 3.2, p[color])
        status = "已连接" if d.connected and span < 106 else d.connection
        self._text(edge+26, y, status, span-29, 9, color, True)
        right = w-2
        if d.connected:
            self._orbit_power(w, y+47 if narrow else y)
            if not narrow:
                right -= 226
        self._button("rescue", right-92, y, 92, "网络急救")
        if d.connected and d.issues:
            danger = sum(r.tone == "danger" for r in d.issues)
            label = (f"{danger} 异常" if danger else f"{len(d.issues)} 提示") + "  ›"
            second = narrow or right-100-(edge+span) < 84
            x, cy = (2, y+47) if narrow else ((edge+span+8, y) if not second else (2, y+43))
            tone = self._attention_tone = "danger" if danger else "warn"
            self._face("attention", x, cy-16, x+82, cy+16, 11, p[tone+"_bg"], p["card_hover"])
            self._text(x+41, cy, label, 80, 9, tone, True, "center", tags="hint-attention")
            if second and not narrow:
                y += 43
        return y+(32 if short else 39) + (47 if narrow and d.connected else 0)

    def _orbit_power(self, w, y):
        d, p = self.model, self._palette
        configure = not d.switch_enabled and not d.paused
        key = "configure" if configure else "pause"
        left = max(90, w-219)
        self._face(key, left, y-23, w-1, y+23, 14, p["bg"], p["card_alt"])
        self._text(left+11, y-9, "自动切换总开关", 123, 9, "text", True)
        self._switch_position = None
        self._switch_parts = (None, None, None)
        if configure:
            controls = d.line(self.slot).controls
            self._text(left+11, y+10, "各组均未开启", 110, 9, "muted")
            self._box(w-85, y-16, w-6, y+16, 11, p["tonal"])
            self._text(w-45, y, "设置本组" if controls and controls.automatic else "设置分流",
                       78, 9, "tonal_ink", True, "center")
        else:
            hot = bool(self._state(key))
            self._switch_position = w-44, y, hot
            self._prepare_switch()
            state = ("本次已暂停" if d.temporary else "已暂停") if d.paused else (
                f"日常开 {d.automatic} 组" if d.automatic else "仅启动时选点")
            self._switch_labels = state, ("恢复各组" if d.paused else "暂停各组")
            self._text(left+11, y+10, self._switch_labels[hot], 120, 9, "muted", tags="switch-label")

    def _orbit_cta(self, spec, x, y, width, primary):
        key, label, icon = spec
        p = self._palette
        if primary:
            fill, over, fg, edge = p["primary"], p["primary_hover"], p["primary_fg"], ""
        else:
            fill, over, fg, edge = p["card_alt"], p["card_hover"], p["text"], p["rim"] if p["name"] == "dark" else p["border"]
        self._face("hero/"+key, x, y-21, x+width, y+21, 12, fill, over, edge)
        label_w = self.measure(label, (FONT_FAMILY, 10, "bold"))/self.scale
        inset = max(6, (width-24-label_w)/2)
        self._icon(icon, x+inset, y-8, 16, fg)
        self._text(x+inset+23, y, label, width-28-inset, 10, fg, True)

    def _orbit_hero(self, w, row):
        p, d = self._palette, self.model
        self._switch_position = None
        self._switch_parts = (None, None, None)
        top = self._orbit_top(w)
        compact = w < 670 or self._density > 0
        h = 222 if compact else 274 if self._room == 2 else 248
        pad = 32 if w >= 960 else 24 if w >= 640 else 16
        edge = self._planet(w, top, h, row)
        self._hero_bounds = (self.scale, top*self.scale, (w-1)*self.scale, (top+h)*self.scale)
        end = max(pad+265, edge)
        y = top + (.166*h)
        self._icon(row.slot, pad, y-14, 28, service_icon_ink(row.slot, p))
        width = self._text(pad+37, y, row.name, 95, 13, "text", True)
        x = pad+37+width+14
        self._box(x, y-8, x+1, y+8, 0, p["border_strong"])
        if d.connected and row.controls:
            self._face("hero/mode", x+6, y-16, x+112, y+16, 10,
                       "#141420" if p["name"] == "dark" else "#f7f8ff", p["card_hover"])
            self._text(x+17, y, _mode(row, d.paused), 70, 9, "muted", True)
            self._icon("up" if self.tools and self._tools_at_top else "down",
                       x+84, y-7, 14, p["muted"])
        elif d.connected:
            self._text(x+14, y, _mode(row, d.paused), end-x-14, 9, "muted", True)
        else:
            self._text(x+14, y, "独立代理" if d.independent else "监控模式", end-x-14, 9, "muted", True)
        title = (row.node or row.status) if d.connected else row.status
        size = 27 if w >= 960 else 22 if w >= 640 else 18
        while size > 16 and self.measure(title, (FONT_FAMILY, size, "bold"))/self.scale > end-pad-8:
            size -= 1
        self._text(pad, top+h*.367, title, end-pad, size, "text", True, tail=True)
        y = top+h*.553
        if d.connected:
            tint = "subtle" if row.tone == "muted" else row.tone
            value = _short_metric(row)
            self._icon("quality" if row.metric and not row.exit_failed else
                       ("warn" if row.tone in ("warn", "danger") else "history"),
                       pad, y-9, 18, p[tint])
            span = self._text(pad+24, y, value, min(153, end-pad-130), 12, tint, True)
            x = pad+24+span+16
            self._box(x, y-7, x+1, y+7, 0, p["border_strong"])
            self._icon("history", x+13, y-8, 16, p["muted"])
            self._text(x+35, y, "已运行 " + d.uptime, end-x-34, 9, "muted", True)
            note = row.alternate or row.shared or row.reason
            tone = "warn" if row.shared else tint if row.tone in ("warn", "danger") else "muted"
            self._hot("explain", pad, y+12, end, y+41)
            self._text(pad, y+26, note, end-pad-22, 9, tone, tags="orbit-reason")
            self._icon("next", end-17, y+19, 14, p["muted"])
        else:
            self._text(pad, y+4, "导入订阅即可使用独立代理" if d.offer_import else row.reason,
                       end-pad, 10, "muted")
        main = _cta(row, d)
        second = (("measure", "测速中…" if d.measuring == row.slot else "复测本组", "automatic")
                  if d.connected and row.checkable else
                  ("import-subscription", "导入订阅", "sources") if d.offer_import else
                  ("explain", "查看详情", "info") if d.connected else
                  ("settings", "连接设置", "settings"))
        cy = top+h-(35 if compact else 43)
        cell = min(126, (end-pad-10)/2)
        self._orbit_cta(main, pad, cy, cell, True)
        self._orbit_cta(second, pad+cell+10, cy, cell, False)
        return top+h

    def _orbit_groups(self, w, top):
        p, s, d = self._palette, self.scale, self.model
        heading = top+(27 if self._density else 33)
        self._text(2, heading, "策略组", 98, 13, "text", True)
        if w >= 720:
            self._text(92, heading+1, "点选预览，各组独立运行", w-344, 9, "subtle")
        if d.connected:
            self._button("applications", w-201, heading, 95, "应用分流")
        self._face("policies", w-100, heading-17, w-1, heading+17, 10, p["bg"], p["card_hover"])
        self._text(w-90, heading, "管理策略", 71, 10, "muted", True)
        self._icon("next", w-20, heading-8, 16, p["muted"])
        y = heading + (23 if self._density else 28)
        cols = 6 if w >= 900 else 3 if w >= 457 else 2
        gap = 14 if w >= 1110 else 10 if w >= 620 else 8
        step = (w-2+gap)/cols
        width = step-gap
        small = self._density or cols < 6
        height = 78 if small else (103 if self._room == 2 else 92)
        pad = 16 if width > 180 else 12 if width > 145 else 10
        rows = []
        for idx, item in enumerate(d.lines):
            x, top = 1+idx%cols*step, y+int(idx/cols)*(height+gap)
            selected = item.slot == self.slot
            key = "pick/" + item.slot
            tone = p["active_card"] if selected else p["card"]
            hover = mix_color(tone, p["chart"], .08)
            edge = mix_color(p["border"], p["chart"], .67) if selected else p["border"]
            self._face(key, x, top, x+width, top+height, 16, tone, hover, edge)
            rows.append((x, top, item, selected))
        x, top = next((a, b) for a, b, _, current in rows if current)
        mark = min(62, width*.4)
        goal = round((x+(width-mark)/2)*s), round(top*s)
        if self._tab_target and self._tab_target[1] != goal[1]:
            self._stop_slide()
        self._tab_target = goal
        self._tab_item = self.surface(None, (*goal, goal[0]+mark*s, goal[1]+3*s), 1.5*s, p["primary"])
        if self._slide_from:
            self._step_slide()
        for x, top, item, selected in rows:
            left, right = x+pad, x+width-pad
            center = top + height*.34
            tone = "subtle" if item.tone == "muted" else item.tone
            self._icon(item.slot, left, center-9, 18, service_icon_ink(item.slot, p))
            self._text(left+26, center, item.name, right-left-26, 11 if width >= 164 else 10,
                       "on_primary_container" if selected else "text", True)
            cy = top+height*.7
            name = item.node or (item.group if d.connected else "待连接")
            metric = _short_metric(item) if d.connected else "—"
            span = min(right-left-32, self.measure(metric, (FONT_FAMILY, 9, "bold"))/s+7)
            self._text(right, cy, metric, span, 9, tone, True, "e")
            if name:
                self._text(left, cy, name, right-left-span-5, 9, "muted", tail=True)
        return rows[-1][1]+height

    def _orbit_quota(self, left, top, width, height, catalog, action):
        d, p, s = self.model, self._palette, self.scale
        pad = 22 if width >= 337 else 16
        right = left+width
        if action:
            self._face(action, left, top, right, top+height, 18, p["card"], p["card_hover"], p["border"])
        else:
            self._box(left, top, right, top+height, 18, p["card"], p["border"])
        current = d.profiles[0] if d.profiles else None
        local = bool(current and current.local)
        title = "节点来源" if catalog and catalog.has_local_sources else "本地配置" if local else "订阅用量"
        self._text(left+pad, top+31, title, width-2*pad-90, 12, "text", True)
        if action:
            if action == "subscriptions":
                label = "收起" if self._profiles_open else f"{len(d.profiles)} 份订阅"
                icon = "up" if self._profiles_open else "down"
            else:
                icon = "next"
                label = "管理" if action == "desk-profile" else "查看节点" if action == "library" else "详情"
            self._text(right-pad-21, top+31, label, 86, 9, "muted", True, "e")
            self._icon(icon, right-pad-16, top+23, 16, p["muted"])
        x, end = left+pad, right-pad
        cy = top + height*.49
        expired, deadline, expiry_tone = d.expiry
        used, detail, usage_tone = d.usage
        missing = used == expired == "未提供"
        saved = bool(catalog and (missing or (catalog.has_local_sources and local)))
        fraction = d.fraction if not saved and d.connected else None
        full = fraction is not None
        if full:
            ticks = int(round(1000*fraction))
            ink = p[usage_tone if usage_tone in ("warn", "danger") else "primary"]
            size = min(141, height-108, (end-x)*.44)
            size = max(68, size)
            start = x+size/2
            self.stamp(x*s, (cy-size/2)*s, art.ring, round(size*s), ticks,
                       mix_color(p["card"], p["muted"], .135), ink,
                       mix_color(ink, p["card"] if p["name"] == "dark" else p["text"], .22))
            self._text(start, cy-6, f"{ticks/10:g}%", size-10, 15 if size >= 115 else 12 if size >= 89 else 10,
                       "text", True, "center")
            self._text(start, cy+15, "已用", size-10, 9, "subtle", anchor="center")
            stats = x+size+min(35, width*.07)
            remain = d.remaining_bytes
            other = format_bytes(remain) if remain is not None else detail
            values = (("已用流量", used, ink), ("剩余流量" if remain is not None else "总量", other, p["success"]))
            for i, (caption, amount, dot) in enumerate(values):
                dy = cy+(i-.5)*(57 if size >= 100 else 49)
                self._dot(stats+4, dy-12, 3.5, dot)
                self._text(stats+16, dy-12, caption, end-stats-16, 9, "muted")
                self._text(stats, dy+11, amount, end-stats+3, 13 if end-stats >= 125 else 11,
                           "text" if i else usage_tone, True)
        else:
            if saved:
                head, note = catalog.usage or catalog.name, "本机记录"
            elif local:
                count, regions = d.local_inventory
                head = f"{count} 个节点" if count else "本地线路"
                note = f"涵盖 {regions} 个地区" if regions else "本地配置没有订阅流量"
            elif not d.connected:
                head, note = "等待读取", "连接后显示当前代理订阅"
            elif used == "未提供":
                head = "代理订阅 · 暂未读取" if not current else "用量未提供"
                note = "稍后自动重试" if not current else detail
            else:
                head, note = "已用 "+used, detail
            self._icon("sources", x, cy-32, 23, p["chart"])
            self._text(x+35, cy-20, head, end-x-35, 15, usage_tone, True, tail=True)
            self._text(x, cy+17, note, end-x, 9, "muted")
        self._rule(x, top+height-54, end, p["border_subtle"])
        name = catalog.name if saved else current.name if current else "当前订阅"
        if current and not local and not saved and not name.startswith("代理订阅"):
            name = "代理订阅 · " + name
        date = catalog.expires if saved else deadline[:10] if deadline else ""
        if date and not saved and width >= 350:
            date = "订阅日期 " + date
        caption = date or ("本地" if local else "订阅日期未提供" if d.connected else "")
        tail = min((end-x)*.52, self.measure(caption, (FONT_FAMILY, 9))/s+9)
        cy = top+height-27
        self._icon("sources", x, cy-8, 16, p["chart"])
        self._text(x+24, cy, name, end-x-tail-24, 10, "text", True, tail=True)
        self._text(end, cy, caption, tail, 9, "muted" if expiry_tone == "text" else expiry_tone, anchor="e")

    def _orbit_metrics(self, w, pad, y, catalog, action):
        from orbit_chart import card
        d = self.model
        stacked = w < 764
        gap = 14 if stacked else 20
        bar = self.traffic_mode == "graph"
        height = (265 if self._room == 2 else 238) if bar else 218
        quota_w = w-2 if stacked else min(470, max(306, round((w-gap)*.34)))
        width = w-2 if stacked else w-2-quota_w-gap
        self._graph_hit = None
        self._reading_top = None
        if d.connected:
            card(self, 1, y, width, height)
        else:
            self._other_card(0, y, width, False)
        quota_y = y if not stacked else y+(height if d.connected else 114)+gap
        self._orbit_quota(w-quota_w-1, quota_y, quota_w, height, catalog, action)
        bottom = quota_y+height
        if self._profiles_open and len(d.profiles) > 1:
            bottom = self._profile_rows(w, bottom+10)
            self._sections["subscriptions"] = (quota_y, bottom)
        if catalog:
            from landing import distribution
            bottom = distribution(self, w, pad, bottom+14, catalog)
        return bottom

    def _orbit_dashboard(self, w, pad, row, launch, catalog, action):
        from orbit_chart import runtime
        bottom = self._orbit_hero(w, row)
        if self.tools and self._tools_at_top and row.controls:
            top = bottom+10
            self._controls(w, 1, top, row)
            bottom = top+(129 if w < 550 else 92)
            self._sections["controls"] = (top, bottom)
        if launch:
            bottom = runtime(self, w, pad, bottom, launch)
        bottom = self._orbit_groups(w, bottom)
        gap = 20 if self._density == 0 else 12
        if self.route_first:
            bottom += gap + self._detail(w, pad, bottom+gap, row)
        bottom = self._orbit_metrics(w, pad, bottom+gap, catalog, action)
        if not self.route_first:
            bottom += gap + self._detail(w, pad, bottom+gap, row)
        return bottom

    def _graph_motion(self, event):
        from orbit_chart import hover
        hover(self, event)

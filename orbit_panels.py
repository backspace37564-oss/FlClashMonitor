"""Quiet, keyboard-operable actions for the settings and self-check pages."""

from __future__ import annotations

import tkinter as tk

import orbit_art
from ui_kit import FONT_BOLD, FONT_TITLE, FONT_SM, PaintSurface, mix_color, stroke_icon


class ActionSurface(PaintSurface):
    def __init__(self, master, height, command):
        super().__init__(master, height, takefocus=True, cursor="hand2")
        self.command = command
        self._hover = self._down = self._focused = False
        self.bind("<Enter>", lambda _: self._state(hover=True))
        self.bind("<Leave>", lambda _: self._state(hover=False, down=False))
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", lambda _: self._state(focused=True))
        self.bind("<FocusOut>", lambda _: self._state(focused=False, down=False))
        self.bind("<Unmap>", lambda _: self._state(hover=False, down=False), add="+")
        for sequence in ("<Return>", "<space>"):
            self.bind(sequence, self._key)

    def _state(self, *, hover=None, down=None, focused=None):
        if hover is not None:
            self._hover = hover
        if down is not None:
            self._down = down
        if focused is not None:
            self._focused = focused
        self.restyle("action", 2 if self._down else int(self._hover or self._focused))

    def _press(self, _):
        self.focus_set()
        self._state(down=True)

    def _release(self, event):
        active = self._down
        self._state(down=False)
        if active and 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.command()

    def _key(self, event):
        if not event.state & 12:
            self.command()
        return "break"

    def _base(self, w, h, bg):
        p = self._palette
        self.delete("all")
        self._faces.clear()
        self.face("action", (1, 1, w-1, h-1), 15*self.scale,
                  (bg, mix_color(bg, p["chart"], .065), p["tonal"]),
                  outlines=(p["border"], p["chart"], p["primary"]),
                  state=2 if self._down else int(self._hover or self._focused))

    def destroy(self):
        self.command = None
        super().destroy()


class LayoutPreview(ActionSurface):
    def __init__(self, master, command):
        super().__init__(master, 106, command)

    def paint(self, w, h):
        if w < 60 or h < 12:
            return
        s, p = self.scale, self._palette
        dark = p["name"] == "dark"
        bg = "#141420" if dark else "#f7f8ff"
        self._base(w, h, bg)
        right = w-20*s
        if w >= 614*s:
            width = round(min(w*.45, 344*s))
            self.stamp(w-2-width, 2, orbit_art.scene, width, max(1,h-4), round(14*s),
                       dark, bg, "pacific", True, static=True)
            right -= width*.86
        x = 20*s
        self.label(x, 24*s, "星轨首页", right-x, FONT_TITLE, p["text"])
        self.label(x, 50*s, "六组预览、实时流量与订阅用量", right-x, FONT_SM, p["muted"])
        used = self.label(x, 80*s, "使用星轨与卡片布局", right-x-22*s, FONT_BOLD, p["on_primary_container"])
        stroke_icon(self, "next", x+used+7*s, 72*s, 16*s, p["on_primary_container"])


class PreferenceColumns(tk.Frame):
    """Move the same widgets at a breakpoint. Never recreate variables or inputs."""
    def __init__(self, master, app):
        super().__init__(master, bd=0)
        self.scale = app.scale
        self.side = None
        self.left = tk.Frame(self, bd=0)
        self.right = tk.Frame(self, bd=0)
        app._card_frames.extend((self, self.left, self.right))
        for pane, caption in ((self.left, "主题与启动"), (self.right, "首页与节点")):
            label = tk.Label(pane, text=caption, font=FONT_BOLD, anchor="w")
            label.pack(fill="x", pady=(8, 6))
            app._text_labels.append(label)
        self.bind("<Configure>", self._resize)
        self._layout(False)

    def _resize(self, e):
        self._layout(e.width >= 848*self.scale)

    def _layout(self, side):
        if side == self.side:
            return
        self.side = side
        gap = round(20*self.scale)
        self.columnconfigure(0, weight=1, uniform="prefs")
        self.columnconfigure(1, weight=int(side), uniform="prefs" if side else "")
        self.left.grid(row=0, column=0, sticky="new", padx=(0, gap if side else 0))
        self.right.grid(row=0 if side else 1, column=1 if side else 0,
                        sticky="new", padx=(gap if side else 0, 0), pady=(0 if side else 8, 0))


class CheckCard(ActionSurface):
    def __init__(self, master, spec):
        self.glyph, self.tone, self.title, self.note, self.source = spec
        self.action = ""
        self._disabled = False
        super().__init__(master, 155, self._invoke)
        self.sync()

    def sync(self):
        caption = self.source.label.cget("text")
        disabled = self.source._disabled
        if (self.action, self._disabled) != (caption, disabled):
            self.action, self._disabled = caption, disabled
            self._down = False
            self.configure(cursor="arrow" if disabled else "hand2", takefocus=not disabled)
            self._schedule_paint()

    def _invoke(self):
        # A press on a local check cannot turn into a connection request mid-click.
        if self.action == self.source.label.cget("text") and not self._disabled:
            self.source._on_click()
        self.sync()

    def paint(self, w, h):
        if min(w,h) < 24:
            return
        p, s = self._palette, self.scale
        self._base(w, h, p["card_alt"])
        ink = p["subtle" if self._disabled else self.tone]
        pad = round(18*s)
        compact = h < 133*s
        x = pad
        y = (23 if compact else 28)*s
        stroke_icon(self, self.glyph, x, y-11*s, 22*s, ink)
        title_x = x+30*s if compact else x
        title_y = y if compact else 61*s
        self.label(title_x, title_y, self.title, w-pad-title_x, FONT_BOLD, p["text"])
        if h >= 102*s:
            self.label(x, title_y+26*s, self.note, w-2*pad, FONT_SM, p["muted"])
        action = ("连接后可查" if self.action == "只查分流" else "稍后可用") if self._disabled else self.action
        self.label(x, h-23*s, action, w-2*pad-20*s, FONT_BOLD, ink)
        if not self._disabled:
            stroke_icon(self, "next", w-pad-16*s, h-31*s, 16*s, ink)


class CheckGuide(tk.Frame):
    """Present shortcuts only while there is no current or historical report."""
    def __init__(self, master, app, rescue):
        super().__init__(master, bd=0)
        self.scale = app.scale
        self._layout_key = None
        self._active = False
        self.cards = []
        app._card_frames.append(self)
        label = tk.Label(self, text="从遇到的问题开始", font=FONT_TITLE, anchor="w")
        label.pack(fill="x", pady=(14, 10))
        app._text_labels.append(label)
        self.group = tk.Frame(self, bd=0)
        self.group.pack(fill="both", expand=True)
        app._card_frames.append(self.group)
        for spec in (
                ("watch", "chart", "某个服务打不开", "测试各服务的连接", app.full_check_btn),
                ("routes", "success", "切换后走错线路", "只核对规则和策略组", app.routes_check_btn),
                ("warn", "warn", "所有节点都超时", "排查网络和代理冲突", rescue)):
            card = CheckCard(self.group, spec)
            self.cards.append(card)
            app._themed_widgets.append(card)
        master.bind("<Configure>", self._size, add="+")

    def present(self, active):
        self._active = active
        if active:
            self.sync()
        self._layout(self.master.winfo_width(), self.master.winfo_height())

    def sync(self):
        for card in self.cards:
            card.sync()

    def _size(self, event):
        self._layout(event.width, event.height)

    def _layout(self, width, height):
        w, h = width/self.scale, height/self.scale
        side = w >= 642
        show = self._active and ((side and h >= 165) or (not side and w >= 285 and h >= 402))
        key = show, side, min(155, int(h-48)) if side else 108
        if key == self._layout_key:
            return
        self._layout_key = key
        if not show:
            self.place_forget()
            return
        self.place(x=0, y=0, relwidth=1, relheight=1)
        self.lift()
        for i, card in enumerate(self.cards):
            self.group.columnconfigure(i, weight=1 if side or i == 0 else 0, uniform="guide" if side else "")
            card.configure(height=round(key[2]*self.scale))
            card.grid(row=0 if side else i, column=i if side else 0, sticky="ew",
                      padx=(0, 12 if side and i<2 else 0), pady=(0, 0 if side else 8))


class ImportSteps(PaintSurface):
    """First-run wayfinding only. Does not fetch a link or touch the clipboard."""
    def __init__(self, master):
        super().__init__(master, 91, takefocus=False)

    def paint(self, w, h):
        if min(w,h) < 16:
            return
        self.delete("all")
        s, p = self.scale, self._palette
        dark = p["name"] == "dark"
        bg = "#141420" if dark else "#f7f8ff"
        self.surface(None, (0, 0, w, h), 14*s, bg, p["border"])
        room = w-12*s
        if w >= 638*s:
            art = round(min(w*.38, 300*s))
            self.stamp(w-1-art, 1, orbit_art.scene, art, h-2, round(13*s),
                       dark, bg, "pacific", False, static=True)
            room -= art*.86
        step = min(189*s, (room-8*s)/3)
        for i, text in enumerate(("添加订阅", "预选节点", "连接代理")):
            x = 10*s+step*(i+.5)
            color = p["chart" if not i else "muted"]
            if i:
                self.surface(None, (x-step+20*s, 29*s, x-20*s, 30*s), 0, p["border"])
            self.surface(None, (x-13*s, 16*s, x+13*s, 42*s), 13*s,
                         p["tonal"] if not i else p["card_alt"])
            self.label(x, 29*s, str(i+1), 20*s, FONT_BOLD, color, anchor="center")
            self.label(x, 62*s, text, step-6*s, FONT_BOLD, p["text" if not i else "muted"], anchor="center")

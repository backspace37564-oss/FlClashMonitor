"""FlClash Material Design 3 风格桌面 UI 组件库（Tkinter + Pillow）。"""
import ctypes
from functools import lru_cache
import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageFilter, ImageTk


FONT_FAMILY = "Microsoft YaHei UI"
FONT = (FONT_FAMILY, 10)
FONT_SM = (FONT_FAMILY, 9)
FONT_BOLD = (FONT_FAMILY, 10, "bold")
FONT_TITLE = (FONT_FAMILY, 13, "bold")
FONT_HERO = (FONT_FAMILY, 15, "bold")
FONT_METRIC = (FONT_FAMILY, 14, "bold")


_ICON_PALETTES = {
    "brand": ((32, 178, 255), (0, 102, 255), (55, 65, 220)),
    "#007aff": ((32, 178, 255), (0, 102, 255), (55, 65, 220)),
    "#3b6fe0": ((32, 178, 255), (0, 102, 255), (55, 65, 220)),
    "#219b67": ((52, 211, 153), (16, 163, 107), (5, 122, 85)),
    "#deab22": ((252, 211, 77), (245, 158, 11), (217, 119, 6)),
    "#db4444": ((251, 113, 133), (239, 68, 68), (185, 28, 28)),
    "gray": ((148, 163, 184), (100, 116, 139), (51, 65, 85)),
}


def _make_diagonal_gradient(size, c1, c2, c3):
    g = Image.new("RGBA", (size, size))
    px = g.load()
    denom = float((size - 1) * 2)
    for y in range(size):
        for x in range(size):
            t = (x + y) / denom
            if t < 0.5:
                u = t * 2.0
                r = int(c1[0] + (c2[0] - c1[0]) * u)
                gr = int(c1[1] + (c2[1] - c1[1]) * u)
                b = int(c1[2] + (c2[2] - c1[2]) * u)
            else:
                u = (t - 0.5) * 2.0
                r = int(c2[0] + (c3[0] - c2[0]) * u)
                gr = int(c2[1] + (c3[1] - c2[1]) * u)
                b = int(c2[2] + (c3[2] - c2[2]) * u)
            px[x, y] = (r, gr, b, 255)
    return g


@lru_cache(maxsize=24)
def render_app_icon(color="brand", size=64):
    """生成高清圆角矩形渐变雷达脉冲图标，支持品牌色及各延迟状态色。"""
    s = 512
    c1, c2, c3 = _ICON_PALETTES.get(color, _ICON_PALETTES["brand"])
    grad = _make_diagonal_gradient(64, c1, c2, c3).resize((s, s), Image.Resampling.BICUBIC)

    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle((28, 28, s - 28, s - 28), radius=118, fill=255)
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)

    glow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((-40, -90, 420, 290), fill=(255, 255, 255, 42))
    glow = glow.filter(ImageFilter.GaussianBlur(34))
    glow_clipped = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    glow_clipped.paste(glow, (0, 0), mask)
    img = Image.alpha_composite(img, glow_clipped)

    overlay = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle((32, 32, s - 32, s - 32), radius=114, outline=(255, 255, 255, 62), width=5)
    od.ellipse((104, 104, s - 104, s - 104), outline=(255, 255, 255, 46), width=12)
    od.ellipse((166, 166, s - 166, s - 166), outline=(255, 255, 255, 28), width=8)
    img = Image.alpha_composite(img, overlay)

    pts = [(104, 268), (178, 268), (224, 152), (288, 360), (334, 244), (408, 244)]
    stroke = 38

    def draw_pulse(target_draw, points, fill, width, y_off=0):
        shifted = [(x, y + y_off) for x, y in points]
        target_draw.line(shifted, fill=fill, width=width, joint="curve")
        r = width // 2
        for x, y in shifted:
            target_draw.ellipse((x - r, y - r, x + r, y + r), fill=fill)
        nr = int(width * 0.72)
        for x, y in (shifted[0], shifted[-1]):
            target_draw.ellipse((x - nr, y - nr, x + nr, y + nr), fill=fill)

    shadow = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw_pulse(ImageDraw.Draw(shadow), pts, (0, 0, 0, 75), stroke + 4, y_off=12)
    shadow = shadow.filter(ImageFilter.GaussianBlur(12))
    img = Image.alpha_composite(img, shadow)

    fg = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fg)
    draw_pulse(fd, pts, (255, 255, 255, 255), stroke)
    pr = 10
    for x, y in (pts[0], pts[-1]):
        fd.ellipse((x - pr, y - pr, x + pr, y + pr), fill=(*c2, 255))
    img = Image.alpha_composite(img, fg)

    return img if size == s else img.resize((size, size), Image.Resampling.LANCZOS)


def save_app_ico(path):
    base = render_app_icon("brand", 512)
    base.save(path, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


THEMES = {
    "dark": {
        "name": "dark",
        "bg": "#111318",
        "rail": "#161922",
        "card": "#1c202b",
        "card_alt": "#232836",
        "card_hover": "#283044",
        "input_bg": "#151922",
        "border": "#2b3245",
        "border_strong": "#3c4760",
        "primary": "#3b93ff",
        "primary_hover": "#5aa5ff",
        "primary_fg": "#ffffff",
        "primary_container": "#193254",
        "on_primary_container": "#93c5fd",
        "active_card": "#132924",
        "active_border": "#22c55e",
        "active_badge_bg": "#143d2e",
        "active_badge_fg": "#4ade80",
        "text": "#f1f5f9",
        "muted": "#94a3b8",
        "subtle": "#64748b",
        "success": "#34d399",
        "warn": "#fbbf24",
        "danger": "#f87171",
        "danger_bg": "#32191e",
        "idle": "#94a3b8",
        "tree_sel": "#1e3a5f",
        "tree_head": "#212634",
        "scroll_thumb": "#394257",
        "switch_off": "#374151",
        "switch_thumb": "#f8fafc",
        "status_inks": {
            "gray": "#94a3b8",
            "#219b67": "#34d399",
            "#deab22": "#fbbf24",
            "#db4444": "#f87171",
        },
    },
    "light": {
        "name": "light",
        "bg": "#f3f6fb",
        "rail": "#e9eff9",
        "card": "#ffffff",
        "card_alt": "#f1f5fa",
        "card_hover": "#e7effb",
        "input_bg": "#ffffff",
        "border": "#dce4f0",
        "border_strong": "#b8cae4",
        "primary": "#007aff",
        "primary_hover": "#0062cc",
        "primary_fg": "#ffffff",
        "primary_container": "#dbeafe",
        "on_primary_container": "#1d4ed8",
        "active_card": "#ecfdf5",
        "active_border": "#16a34a",
        "active_badge_bg": "#dcfce7",
        "active_badge_fg": "#15803d",
        "text": "#0f172a",
        "muted": "#64748b",
        "subtle": "#94a3b8",
        "success": "#16a34a",
        "warn": "#d97706",
        "danger": "#dc2626",
        "danger_bg": "#fef2f2",
        "idle": "#64748b",
        "tree_sel": "#dbeafe",
        "tree_head": "#eef2f8",
        "scroll_thumb": "#cbd5e1",
        "switch_off": "#cbd5e1",
        "switch_thumb": "#ffffff",
        "status_inks": {
            "gray": "#64748b",
            "#219b67": "#15803d",
            "#deab22": "#b45309",
            "#db4444": "#b91c1c",
        },
    },
}


def apply_win_titlebar(root, dark: bool):
    """在 Windows 10/11 上同步窗口标题栏深浅色。"""
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        value = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):
            res = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
            )
            if res == 0:
                break
    except (AttributeError, OSError, tk.TclError):
        pass


def _make_dot_check(size, palette, *, checked=False, hover=False, disabled=False):
    scale = 4
    px = max(14, size) * scale
    img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = scale
    border = palette["border"] if disabled else (palette["primary"] if (hover or checked) else palette["muted"])
    fill = palette["card_alt"] if disabled else palette["card"]
    draw.ellipse((pad, pad, px - pad - 1, px - pad - 1), fill=fill, outline=border, width=max(3, scale + 1))
    if checked:
        inset = int(px * 0.27)
        dot = palette["subtle"] if disabled else (palette["primary"] if palette["name"] == "dark" else palette["text"])
        draw.ellipse((inset, inset, px - inset - 1, px - inset - 1), fill=dot)
    return img.resize((max(14, size), max(14, size)), Image.Resampling.LANCZOS)


def configure_ttk_style(root, theme_name="dark"):
    palette = THEMES.get(theme_name, THEMES["dark"])
    root.configure(bg=palette["bg"])
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=palette["bg"], foreground=palette["text"], font=FONT)
    style.configure("TFrame", background=palette["bg"])
    style.configure("Card.TFrame", background=palette["card"])
    style.configure("TLabel", background=palette["bg"], foreground=palette["text"])
    style.configure("Card.TLabel", background=palette["card"], foreground=palette["text"])
    style.configure("Sub.TLabel", background=palette["bg"], foreground=palette["muted"], font=FONT_SM)
    style.configure("CardSub.TLabel", background=palette["card"], foreground=palette["muted"], font=FONT_SM)
    style.configure("Section.TLabel", background=palette["card"], foreground=palette["text"], font=FONT_BOLD)

    style.configure(
        "TEntry",
        fieldbackground=palette["input_bg"],
        foreground=palette["text"],
        insertcolor=palette["text"],
        bordercolor=palette["border"],
        lightcolor=palette["border"],
        darkcolor=palette["border"],
        padding=(8, 6),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", palette["primary"]), ("hover", palette["border_strong"])],
        lightcolor=[("focus", palette["primary"])],
    )
    style.configure(
        "TCombobox",
        fieldbackground=palette["input_bg"],
        background=palette["card_alt"],
        foreground=palette["text"],
        arrowcolor=palette["muted"],
        bordercolor=palette["border"],
        lightcolor=palette["border"],
        darkcolor=palette["border"],
        padding=(8, 5),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", palette["input_bg"])],
        foreground=[("readonly", palette["text"])],
        bordercolor=[("focus", palette["primary"])],
    )
    root.option_add("*TCombobox*Listbox.background", palette["card"])
    root.option_add("*TCombobox*Listbox.foreground", palette["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", palette["primary_container"])
    root.option_add("*TCombobox*Listbox.selectForeground", palette["on_primary_container"])

    dpi_scale = root.winfo_fpixels("1i") / 96
    ind_size = max(14, round(15 * dpi_scale))
    imgs = {
        "off": ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=False), master=root),
        "on": ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=True), master=root),
        "off_hover": ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=False, hover=True), master=root),
        "on_hover": ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=True, hover=True), master=root),
        "off_dis": ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=False, disabled=True), master=root),
        "on_dis": ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=True, disabled=True), master=root),
    }
    root._check_images = imgs
    elem = f"DotCheck_{theme_name}.indicator"
    if elem not in style.element_names():
        style.element_create(
            elem, "image", imgs["off"],
            ("disabled", "selected", imgs["on_dis"]),
            ("disabled", imgs["off_dis"]),
            ("active", "selected", imgs["on_hover"]),
            ("active", imgs["off_hover"]),
            ("selected", imgs["on"]),
            sticky="w", width=ind_size + 6,
        )
    style.layout("TCheckbutton", [
        ("Checkbutton.padding", {"sticky": "nswe", "children": [
            (elem, {"side": "left", "sticky": ""}),
            ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Checkbutton.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])
    style.layout("TRadiobutton", [
        ("Radiobutton.padding", {"sticky": "nswe", "children": [
            (elem, {"side": "left", "sticky": ""}),
            ("Radiobutton.focus", {"side": "left", "sticky": "w", "children": [
                ("Radiobutton.label", {"sticky": "nswe"}),
            ]}),
        ]}),
    ])
    style.configure("TCheckbutton", background=palette["card"], foreground=palette["text"])
    style.configure("TRadiobutton", background=palette["card"], foreground=palette["text"])
    style.map("TCheckbutton", background=[("active", palette["card"])])
    style.map("TRadiobutton", background=[("active", palette["card"])])

    row_h = tkfont.Font(root=root, font=FONT).metrics("linespace") + 13
    style.configure(
        "Treeview",
        background=palette["card"],
        fieldbackground=palette["card"],
        foreground=palette["text"],
        rowheight=row_h,
        bordercolor=palette["border"],
        borderwidth=0,
        relief="flat",
    )
    style.map(
        "Treeview",
        background=[("selected", palette["tree_sel"])],
        foreground=[("selected", palette["text"])],
    )
    style.configure(
        "Treeview.Heading",
        background=palette["tree_head"],
        foreground=palette["muted"],
        padding=(8, 7),
        font=FONT_SM,
        relief="flat",
        borderwidth=0,
    )
    style.map("Treeview.Heading", background=[("active", palette["card_hover"])])

    style.configure(
        "Vertical.TScrollbar",
        background=palette["scroll_thumb"],
        troughcolor=palette["bg"],
        bordercolor=palette["bg"],
        lightcolor=palette["scroll_thumb"],
        darkcolor=palette["scroll_thumb"],
        arrowcolor=palette["bg"],
        gripcount=0,
        relief="flat",
        width=10,
    )
    style.map("Vertical.TScrollbar", background=[("active", palette["muted"])])
    style.configure(
        "Card.Vertical.TScrollbar",
        background=palette["scroll_thumb"],
        troughcolor=palette["card"],
        bordercolor=palette["card"],
        lightcolor=palette["scroll_thumb"],
        darkcolor=palette["scroll_thumb"],
        arrowcolor=palette["card"],
        gripcount=0,
        relief="flat",
        width=10,
    )
    style.map("Card.Vertical.TScrollbar", background=[("active", palette["muted"])])
    style.configure(
        "Update.Horizontal.TProgressbar",
        background=palette["primary"],
        troughcolor=palette["card_alt"],
        bordercolor=palette["border"],
        lightcolor=palette["primary"],
        darkcolor=palette["primary"],
        thickness=6,
    )
    return palette


def draw_rounded_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    points = [
        x1 + r, y1,
        x2 - r, y1,
        x2, y1, x2, y1 + r,
        x2, y2 - r,
        x2, y2, x2 - r, y2,
        x1 + r, y2,
        x1, y2, x1, y2 - r,
        x1, y1 + r,
        x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, splinesteps=24, **kwargs)


class PillButton(tk.Frame):
    """FlClash Material 3 风格胶囊/卡片按钮（支持 primary / tonal / outline / ghost）。"""

    def __init__(self, master, text="", command=None, variant="tonal", font=FONT_SM, padx=14, pady=6):
        super().__init__(master, bd=0, highlightthickness=1, cursor="hand2")
        self._variant = variant
        self._command = command
        self._disabled = False
        self._hovered = False
        self._palette = THEMES["dark"]
        self.label = tk.Label(self, text=text, font=font, padx=padx, pady=pady, cursor="hand2")
        self.label.pack(fill="both", expand=True)
        for widget in (self, self.label):
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
            widget.bind("<ButtonRelease-1>", self._on_click)

    def _on_enter(self, _=None):
        if not self._disabled:
            self._hovered = True
            self._refresh()

    def _on_leave(self, _=None):
        self._hovered = False
        self._refresh()

    def _on_click(self, _=None):
        if not self._disabled and self._command:
            self._command()

    def set_text(self, text):
        self.label.configure(text=text)

    def set_variant(self, variant):
        self._variant = variant
        self._refresh()

    def configure(self, cnf=None, **kw):
        if cnf:
            kw.update(cnf)
        if "text" in kw:
            self.label.configure(text=kw.pop("text"))
        if "state" in kw:
            self._disabled = kw.pop("state") == "disabled"
            cursor = "" if self._disabled else "hand2"
            super().configure(cursor=cursor)
            self.label.configure(cursor=cursor)
            self._refresh()
        if "command" in kw:
            self._command = kw.pop("command")
        if kw:
            super().configure(**kw)

    config = configure

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh()

    def _refresh(self):
        p = self._palette
        if self._disabled:
            bg = p["card_alt"]
            fg = p["subtle"]
            border = p["border"]
        elif self._variant == "primary":
            bg = p["primary_hover"] if self._hovered else p["primary"]
            fg = p["primary_fg"]
            border = bg
        elif self._variant == "active_tonal":
            bg = p["primary_container"]
            fg = p["on_primary_container"]
            border = p["primary"]
        elif self._variant == "danger":
            bg = p["danger_bg"]
            fg = p["danger"]
            border = p["danger"] if self._hovered else p["border"]
        elif self._variant == "ghost":
            bg = p["card_hover"] if self._hovered else p["card"]
            fg = p["text"] if self._hovered else p["muted"]
            border = p["border"] if self._hovered else p["card"]
        else:  # tonal
            bg = p["card_hover"] if self._hovered else p["card_alt"]
            fg = p["text"]
            border = p["border_strong"] if self._hovered else p["border"]
        super().configure(bg=bg, highlightbackground=border, highlightcolor=border)
        self.label.configure(bg=bg, fg=fg)


class ToggleSwitch(tk.Canvas):
    """Material Design 3 风格滑动开关。"""

    def __init__(self, master, variable: tk.BooleanVar, command=None, scale=1.0):
        w = max(38, round(42 * scale))
        h = max(22, round(24 * scale))
        super().__init__(master, width=w, height=h, bd=0, highlightthickness=0, cursor="hand2")
        self._sw_w, self._sw_h = w, h
        self._var = variable
        self._command = command
        self._palette = THEMES["dark"]
        self._bg_key = "card"
        self._enabled = True
        self.bind("<ButtonRelease-1>", self._toggle)
        self._var.trace_add("write", lambda *_: self._draw())

    def set_bg_key(self, key):
        self._bg_key = key

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self.configure(cursor="hand2" if self._enabled else "arrow")
        self._draw()

    def _toggle(self, _=None):
        if not self._enabled:
            return
        self._var.set(not self._var.get())
        if self._command:
            self._command()

    def apply_theme(self, palette):
        self._palette = palette
        self._draw()

    def _draw(self):
        p = self._palette
        self.configure(bg=p.get(self._bg_key, p["card"]))
        self.delete("all")
        on = bool(self._var.get())
        w, h = self._sw_w, self._sw_h
        track = p["primary"] if on and self._enabled else p["switch_off"]
        draw_rounded_rect(self, 1, 1, w - 1, h - 1, h / 2, fill=track, outline="")
        pad = max(3, h // 7)
        d = h - pad * 2
        x = (w - pad - d) if on else pad
        thumb = p["switch_thumb"] if self._enabled else p["muted"]
        self.create_oval(x, pad, x + d, pad + d, fill=thumb, outline="")


class SegmentedControl(tk.Frame):
    """FlClash 风格分段选择器。"""

    def __init__(self, master, options, value="", command=None, bg_key="card", allow_reselect=False):
        super().__init__(master, bd=0, highlightthickness=1, padx=3, pady=3)
        self._items = list(options)  # [(value, label), ...]
        self._value = value
        self._command = command
        self._bg_key = bg_key
        self._allow_reselect = allow_reselect
        self._palette = THEMES["dark"]
        self._buttons = {}
        self._hover = None
        for val, label in self._items:
            btn = tk.Label(self, text=label, font=FONT_SM, padx=12, pady=5, cursor="hand2")
            btn.pack(side="left", padx=1)
            btn.bind("<ButtonRelease-1>", lambda _, v=val: self._select(v))
            btn.bind("<Enter>", lambda _, v=val: self._set_hover(v))
            btn.bind("<Leave>", lambda _: self._set_hover(None))
            self._buttons[val] = btn

    def _set_hover(self, val):
        self._hover = val
        self._refresh()

    def _select(self, val):
        if val != self._value or self._allow_reselect:
            self._value = val
            self._refresh()
            if self._command:
                self._command(val)

    def get(self):
        return self._value

    def set(self, val):
        self._value = val
        self._refresh()

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh()

    def _refresh(self):
        p = self._palette
        container_bg = p["card_alt"] if self._bg_key == "card" else p["card"]
        super().configure(bg=container_bg, highlightbackground=p["border"], highlightcolor=p["border"])
        for val, btn in self._buttons.items():
            if val == self._value:
                btn.configure(bg=p["primary"], fg=p["primary_fg"], font=(FONT_FAMILY, 9, "bold"))
            elif val == self._hover:
                btn.configure(bg=p["card_hover"], fg=p["text"], font=FONT_SM)
            else:
                btn.configure(bg=container_bg, fg=p["muted"], font=FONT_SM)


class FilterChip(tk.Frame):
    """Material 3 地区筛选芯片（选中带实心黑/亮圆点，支持单选和多选）。"""

    def __init__(self, master, key, command=None):
        super().__init__(master, bd=0, highlightthickness=1, cursor="hand2")
        self.key = key
        self._selected = False
        self._hovered = False
        self._command = command
        self._palette = THEMES["dark"]
        self.label = tk.Label(self, text=key, font=FONT_SM, padx=10, pady=4, cursor="hand2")
        self.label.pack()
        for w in (self, self.label):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonRelease-1>", self._on_click)

    def _on_enter(self, _=None):
        self._hovered = True
        self._refresh()

    def _on_leave(self, _=None):
        self._hovered = False
        self._refresh()

    def _on_click(self, _=None):
        if self._command:
            self._command(self.key)

    def set_selected(self, selected: bool):
        self._selected = bool(selected)
        self._refresh()

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh()

    def _refresh(self):
        p = self._palette
        if self._selected:
            bg = p["primary_container"]
            fg = p["on_primary_container"]
            border = p["primary"]
            text = f"● {self.key}"
            font = (FONT_FAMILY, 9, "bold")
        else:
            bg = p["card_hover"] if self._hovered else p["card_alt"]
            fg = p["text"] if self._hovered else p["muted"]
            border = p["border_strong"] if self._hovered else p["border"]
            text = self.key
            font = FONT_SM
        super().configure(bg=bg, highlightbackground=border, highlightcolor=border)
        self.label.configure(bg=bg, fg=fg, text=text, font=font)


class NavRailItem(tk.Frame):
    """FlClash 左侧 NavigationRail 胶囊导航项。"""

    def __init__(self, master, icon_text, label_text, command=None):
        super().__init__(master, bd=0, cursor="hand2")
        self._selected = False
        self._hovered = False
        self._command = command
        self._palette = THEMES["dark"]
        self.pill = tk.Frame(self, bd=0, highlightthickness=1, padx=12, pady=8, cursor="hand2")
        self.pill.pack(fill="x", padx=10, pady=3)
        self.icon_lbl = tk.Label(self.pill, text=icon_text, font=(FONT_FAMILY, 11), width=2, cursor="hand2")
        self.icon_lbl.pack(side="left")
        self.text_lbl = tk.Label(self.pill, text=label_text, font=FONT, anchor="w", cursor="hand2")
        self.text_lbl.pack(side="left", padx=(6, 0), fill="x", expand=True)
        for w in (self, self.pill, self.icon_lbl, self.text_lbl):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonRelease-1>", self._on_click)

    def _on_enter(self, _=None):
        self._hovered = True
        self._refresh()

    def _on_leave(self, _=None):
        self._hovered = False
        self._refresh()

    def _on_click(self, _=None):
        if self._command:
            self._command()

    def set_selected(self, selected: bool):
        self._selected = bool(selected)
        self._refresh()

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh()

    def _refresh(self):
        p = self._palette
        super().configure(bg=p["rail"])
        if self._selected:
            bg = p["primary_container"]
            fg = p["on_primary_container"]
            border = p["primary"]
            font = FONT_BOLD
        elif self._hovered:
            bg = p["card_hover"]
            fg = p["text"]
            border = p["card_hover"]
            font = FONT
        else:
            bg = p["rail"]
            fg = p["muted"]
            border = p["rail"]
            font = FONT
        self.pill.configure(bg=bg, highlightbackground=border, highlightcolor=border)
        self.icon_lbl.configure(bg=bg, fg=fg)
        self.text_lbl.configure(bg=bg, fg=fg, font=font)


class CardFrame(tk.Frame):
    """Material 3 卡片容器（1px 边框 + 内部间距）。"""

    def __init__(self, master, padx=14, pady=12):
        super().__init__(master, bd=0, highlightthickness=1)
        self.body = tk.Frame(self, bd=0)
        self.body.pack(fill="both", expand=True, padx=padx, pady=pady)
        self._palette = THEMES["dark"]

    def apply_theme(self, palette):
        self._palette = palette
        super().configure(bg=palette["card"], highlightbackground=palette["border"], highlightcolor=palette["border"])
        self.body.configure(bg=palette["card"])


class RouteStatusCard(tk.Frame):
    """Compact, clickable route card used by the four-route dashboard."""

    def __init__(self, master, route_key, title, command=None):
        super().__init__(master, bd=0, highlightthickness=1, cursor="hand2")
        self.route_key = route_key
        self._command = command
        self._palette = THEMES["dark"]
        self._selected = False
        self._status = "待连接"
        self._status_color = "gray"
        self._node = "尚未读取"
        self._delay = "—"
        self._badges = []
        self._hover = False

        body = self.body = tk.Frame(self, bd=0)
        body.pack(fill="both", expand=True, padx=13, pady=11)
        top = self.top = tk.Frame(body, bd=0)
        top.pack(fill="x")
        self.title = tk.Label(top, text=title, font=FONT_BOLD, anchor="w", cursor="hand2")
        self.title.pack(side="left", fill="x", expand=True)
        self.state = tk.Label(top, text="● 待连接", font=(FONT_FAMILY, 8, "bold"), cursor="hand2")
        self.state.pack(side="right")
        self.node = tk.Label(body, text="尚未读取", font=FONT_SM, anchor="w", cursor="hand2")
        self.node.pack(fill="x", pady=(10, 0))
        bottom = self.bottom = tk.Frame(body, bd=0)
        bottom.pack(fill="x", pady=(10, 0))
        self.delay = tk.Label(bottom, text="—", font=FONT_METRIC, anchor="w", cursor="hand2")
        self.delay.pack(side="left")
        self.badges = tk.Frame(bottom, bd=0)
        self.badges.pack(side="right")

        for widget in (self, body, top, self.title, self.state, self.node, bottom,
                       self.delay, self.badges):
            widget.bind("<ButtonRelease-1>", self._click)
            widget.bind("<Enter>", self._enter)
            widget.bind("<Leave>", self._leave)
        self._refresh()

    def _click(self, _=None):
        if self._command:
            self._command()

    def _enter(self, _=None):
        self._hover = True
        self._refresh()

    def _leave(self, _=None):
        self._hover = False
        self._refresh()

    def set_state(self, *, status, status_color="gray", node="", delay="—",
                  badges=(), selected=False):
        self._status = status or "未知"
        self._status_color = status_color
        self._node = node or "未绑定"
        self._delay = delay or "—"
        self._badges = list(badges)
        self._selected = bool(selected)
        self._refresh()

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh()

    def _refresh(self):
        p = self._palette
        active = self._selected
        bg = p["active_card"] if active else (p["card_hover"] if self._hover else p["card"])
        border = p["active_border"] if active else (p["primary"] if self._hover else p["border"])
        super().configure(bg=bg, highlightbackground=border, highlightcolor=border)
        for widget in (self.body, self.top, self.bottom, self.badges):
            widget.configure(bg=bg)
        self.title.configure(bg=bg, fg=p["text"])
        self.node.configure(bg=bg, fg=p["muted"], text=self._node)
        self.delay.configure(
            bg=bg,
            fg=p["status_inks"].get(self._status_color, p["muted"]),
            text=self._delay,
        )
        self.state.configure(
            bg=bg,
            fg=p["status_inks"].get(self._status_color, p["muted"]),
            text=f"● {self._status}",
        )
        for widget in self.badges.winfo_children():
            widget.destroy()
        for text in self._badges:
            badge = tk.Label(
                self.badges, text=text, font=(FONT_FAMILY, 8),
                bg=p["active_badge_bg"] if active else p["card_alt"],
                fg=p["active_badge_fg"] if active else p["muted"],
                padx=6, pady=2, cursor="hand2",
            )
            badge.pack(side="left", padx=(5, 0))
            badge.bind("<ButtonRelease-1>", self._click)


_ACTIVE_SCROLL = None


class ScrollArea(tk.Frame):
    """支持平滑滚轮与自适应宽度的垂直滚动区域。"""

    def __init__(self, master, bg_key="bg"):
        super().__init__(master, bd=0)
        self._bg_key = bg_key
        self._palette = THEMES["dark"]
        self.canvas = tk.Canvas(self, bd=0, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bd=0)
        self._win_id = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._sync_scrollregion)
        self._pending_width = None
        self._applied_width = None
        self._width_job = None
        self.canvas.bind("<Configure>", self._schedule_width)
        root = self.winfo_toplevel()
        if not getattr(root, "_scroll_wheel_bound", False):
            root._scroll_wheel_bound = True
            root.bind_all("<MouseWheel>", _dispatch_mousewheel)
        self.bind("<Enter>", self._activate_wheel)
        self.canvas.bind("<Enter>", self._activate_wheel)
        self.inner.bind("<Enter>", self._activate_wheel)

    def _sync_scrollregion(self, _=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _schedule_width(self, event):
        width = int(event.width)
        if width == self._applied_width and self._width_job is None:
            return
        self._pending_width = width
        if self._width_job is not None:
            self.after_cancel(self._width_job)
        self._width_job = self.after(80, self._apply_width)

    def _apply_width(self):
        self._width_job = None
        width = self._pending_width
        if width is None or width == self._applied_width:
            return
        self._applied_width = width
        self.canvas.itemconfigure(self._win_id, width=width)
        self._on_canvas_width(width)

    def _on_canvas_width(self, width):
        pass

    def _activate_wheel(self, _=None):
        global _ACTIVE_SCROLL
        _ACTIVE_SCROLL = self

    def scroll_delta(self, delta):
        if not self.winfo_ismapped():
            return
        bbox = self.canvas.bbox("all")
        if not bbox or (bbox[3] - bbox[1]) <= self.canvas.winfo_height():
            return
        self.canvas.yview_scroll(int(-1 * (delta / 120)), "units")

    def apply_theme(self, palette):
        self._palette = palette
        bg = palette.get(self._bg_key, palette["bg"])
        super().configure(bg=bg)
        self.canvas.configure(bg=bg)
        self.inner.configure(bg=bg)
        self.scrollbar.configure(style="Card.Vertical.TScrollbar" if self._bg_key == "card" else "Vertical.TScrollbar")


def _dispatch_mousewheel(event):
    area = _ACTIVE_SCROLL
    if area is not None:
        try:
            if area.winfo_exists() and area.winfo_ismapped():
                area.scroll_delta(event.delta)
        except tk.TclError:
            pass


class NodeCardGrid(ScrollArea):
    """FlClash 风格多列节点卡片网格（支持悬停高亮、双击切换、右键菜单、动态分列）。"""

    def __init__(self, master, on_switch=None, on_copy=None):
        super().__init__(master, bg_key="bg")
        self._on_switch = on_switch
        self._on_copy = on_copy
        self._items = []  # [(name, region, delay_text, delay_color_key, state_text, is_active)]
        self._cards = []
        self._cols = 2
        self._selected = None
        self._menu = tk.Menu(self, tearoff=0)
        self._menu_node = None
        self._menu.add_command(label="立即切换到此节点", command=self._menu_switch)
        self._menu.add_command(label="复制节点名称", command=self._menu_copy)

    def _on_canvas_width(self, width):
        cols = 1 if width < 480 else (2 if width < 760 else 3)
        if cols != self._cols:
            self._cols = cols
            self._layout_cards()

    def _menu_switch(self):
        if self._menu_node and self._on_switch:
            self._on_switch(self._menu_node)

    def _menu_copy(self):
        if self._menu_node and self._on_copy:
            self._on_copy(self._menu_node)

    def _show_menu(self, event, node):
        self._menu_node = node
        p = self._palette
        self._menu.configure(bg=p["card"], fg=p["text"], activebackground=p["primary_container"], activeforeground=p["on_primary_container"])
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()

    def set_items(self, items):
        self._items = list(items)
        self._rebuild()

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self._rebuild()

    def _rebuild(self):
        prev_y = self.canvas.yview()[0] if self._cards else 0.0
        for child in self.inner.winfo_children():
            child.destroy()
        self._cards.clear()
        p = self._palette
        if not self._items:
            empty = tk.Label(
                self.inner,
                text="暂无匹配节点，请调整筛选条件或点击「立即测速」刷新",
                font=FONT, bg=p["bg"], fg=p["muted"], pady=36,
            )
            empty.pack(fill="x", expand=True)
            return

        for item in self._items:
            name, area, delay_text, color_key, state_text, is_active = item
            card = self._build_card(name, area, delay_text, color_key, state_text, is_active)
            self._cards.append(card)
        self._layout_cards()
        if prev_y > 0:
            self.after_idle(lambda y=prev_y: self.canvas.yview_moveto(y))

    def _build_card(self, name, area, delay_text, color_key, state_text, is_active):
        p = self._palette
        bg = p["active_card"] if is_active else p["card"]
        border = p["active_border"] if is_active else p["border"]
        card = tk.Frame(self.inner, bg=bg, bd=0, highlightthickness=1,
                        highlightbackground=border, highlightcolor=border, cursor="hand2")
        pad = tk.Frame(card, bg=bg)
        pad.pack(fill="both", expand=True, padx=12, pady=9)

        top = tk.Frame(pad, bg=bg)
        top.pack(fill="x")
        display_name = name if len(name) <= 32 else name[:31] + "…"
        title = tk.Label(top, text=display_name, font=FONT_BOLD, bg=bg, fg=p["text"], anchor="w", cursor="hand2")
        title.pack(side="left", fill="x", expand=True)
        badge_widgets = []
        if state_text:
            badge_bg = p["active_badge_bg"] if is_active else p["card_alt"]
            badge_fg = p["active_badge_fg"] if is_active else p["muted"]
            badge = tk.Label(top, text=state_text, font=(FONT_FAMILY, 8, "bold"),
                             bg=badge_bg, fg=badge_fg, padx=6, pady=1, cursor="hand2")
            badge.pack(side="right", padx=(6, 0))
            badge_widgets.append(badge)

        bottom = tk.Frame(pad, bg=bg)
        bottom.pack(fill="x", pady=(7, 0))
        area_lbl = tk.Label(bottom, text=area, font=(FONT_FAMILY, 8),
                            bg=p["card_alt"], fg=p["muted"], padx=6, pady=1, cursor="hand2")
        area_lbl.pack(side="left")
        ink = p["status_inks"].get(color_key, p["muted"])
        delay_lbl = tk.Label(bottom, text=delay_text, font=(FONT_FAMILY, 9, "bold"),
                             bg=bg, fg=ink, anchor="e", cursor="hand2")
        delay_lbl.pack(side="right")

        surface_widgets = [card, pad, top, title, bottom, delay_lbl]

        def set_hover(entering):
            if is_active:
                nb = p["primary"] if entering else p["active_border"]
                card.configure(highlightbackground=nb, highlightcolor=nb)
                return
            nbg = p["card_hover"] if entering else p["card"]
            nb = p["primary"] if entering else p["border"]
            card.configure(highlightbackground=nb, highlightcolor=nb)
            for w in surface_widgets:
                w.configure(bg=nbg)

        all_widgets = [*surface_widgets, area_lbl, *badge_widgets]
        for w in all_widgets:
            w.bind("<Enter>", lambda _: (self._activate_wheel(), set_hover(True)))
            w.bind("<Leave>", lambda _: set_hover(False))
            w.bind("<Double-1>", lambda _, n=name: self._on_switch and self._on_switch(n))
            w.bind("<Button-3>", lambda e, n=name: self._show_menu(e, n))
        return card

    def _layout_cards(self):
        if not self._cards:
            return
        cols = max(1, self._cols)
        for c in range(4):
            self.inner.columnconfigure(c, weight=1 if c < cols else 0, uniform="nodecard" if c < cols else "")
        for idx, card in enumerate(self._cards):
            card.grid(row=idx // cols, column=idx % cols, sticky="nsew", padx=5, pady=5)

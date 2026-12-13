"""FlClash 节点监控的桌面组件与矢量图标。"""
import ctypes
import sys
from ctypes import wintypes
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


def system_animations_enabled():
    """Read Windows' client-area animation preference without a polling loop."""
    if sys.platform != "win32":
        return True
    try:
        enabled = wintypes.BOOL()
        return bool(ctypes.windll.user32.SystemParametersInfoW(
            0x1042, 0, ctypes.byref(enabled), 0
        )) and bool(enabled.value)
    except (AttributeError, OSError, TypeError, ValueError):
        return True


def mix_color(start, end, fraction):
    if not (str(start).startswith("#") and str(end).startswith("#")):
        return end
    try:
        a = tuple(int(str(start)[1:][i:i + 2], 16) for i in (0, 2, 4))
        b = tuple(int(str(end)[1:][i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return end
    values = tuple(round(x + (y - x) * fraction) for x, y in zip(a, b, strict=True))
    return "#" + "".join(f"{value:02x}" for value in values)


_ICON_PALETTES = {
    "brand": ((243, 148, 95), (207, 88, 55), (164, 61, 37)),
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


# Color pairs use a single blue for focus/selection. Green is reserved for observed health.
THEMES = {
    "dark": {
        "name": "dark",
        "bg": "#171918",
        "rail": "#1c1e1d",
        "card": "#222523",
        "card_alt": "#2d302e",
        "card_hover": "#323834",
        "input_bg": "#1d201e",
        "border": "#3a403c",
        "border_strong": "#666e68",
        "primary": "#126f5c",
        "primary_hover": "#0a644f",
        "primary_fg": "#ffffff",
        "primary_container": "#25443a",
        "on_primary_container": "#b7efdc",
        "active_card": "#1e3932",
        "active_border": "#63b99f",
        "active_badge_bg": "#2a4f43",
        "active_badge_fg": "#c0f8df",
        "text": "#f5f4ef",
        "muted": "#b8bcb6",
        "subtle": "#9ba69e",
        "success": "#68d9af",
        "warn": "#f2bd77",
        "danger": "#ff9e93",
        "danger_bg": "#482e2b",
        "idle": "#b7bfbb",
        "tree_sel": "#264d40",
        "tree_head": "#2c302e",
        "scroll_thumb": "#47514a",
        "switch_off": "#626a65",
        "switch_thumb": "#ffffff",
        "status_inks": {
            "gray": "#b8bcb6",
            "#219b67": "#68d9af",
            "#deab22": "#f2bd77",
            "#db4444": "#ff9e93"
        },
        "switch_on": "#108465"
    },
    "light": {
        "name": "light",
        "bg": "#f6f5f3",
        "rail": "#eeecea",
        "card": "#ffffff",
        "card_alt": "#f5f4f2",
        "card_hover": "#efefeb",
        "input_bg": "#fcfbf9",
        "border": "#e4e2de",
        "border_strong": "#b7b5ae",
        "primary": "#242222",
        "primary_hover": "#3d3938",
        "primary_fg": "#ffffff",
        "primary_container": "#e0eee9",
        "on_primary_container": "#185d50",
        "active_card": "#e9f5f0",
        "active_border": "#308471",
        "active_badge_bg": "#d8eee6",
        "active_badge_fg": "#155d4b",
        "text": "#201e1e",
        "muted": "#625f5c",
        "subtle": "#706e69",
        "success": "#0d715b",
        "warn": "#965108",
        "danger": "#bb3432",
        "danger_bg": "#fce9e7",
        "idle": "#6e6965",
        "tree_sel": "#deeee9",
        "tree_head": "#f4f3f1",
        "scroll_thumb": "#c6c3bd",
        "switch_off": "#969593",
        "switch_thumb": "#ffffff",
        "status_inks": {
            "gray": "#625f5c",
            "#219b67": "#0d715b",
            "#deab22": "#965108",
            "#db4444": "#bb3432"
        },
        "switch_on": "#10836a"
    }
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


def _release_inside(widget, event):
    """Tk keeps sending releases to the pressed widget even after dragging away."""
    if event is None or getattr(event, "num", None) != 1:
        return True
    x, y = event.x_root - widget.winfo_rootx(), event.y_root - widget.winfo_rooty()
    return 0 <= x < widget.winfo_width() and 0 <= y < widget.winfo_height()


def _activation_keys(widget, command):
    widget.configure(takefocus=True)

    def invoke(_event):
        command()
        return "break"

    widget.bind("<Return>", invoke)
    widget.bind("<space>", invoke)


class PillButton(tk.Frame):
    """FlClash Material 3 风格胶囊/卡片按钮（支持 primary / tonal / outline / ghost）。"""

    def __init__(self, master, text="", command=None, variant="tonal", font=FONT_SM, padx=14, pady=6):
        super().__init__(master, bd=0, highlightthickness=1, cursor="hand2")
        self._variant = variant
        self._command = command
        self._disabled = False
        self._hovered = False
        self._pressed = False
        self._palette = THEMES["dark"]
        self.label = tk.Label(self, text=text, font=font, padx=padx, pady=pady, cursor="hand2")
        self.label.pack(fill="both", expand=True)
        for widget in (self, self.label):
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
            widget.bind("<ButtonPress-1>", self._on_press)
            widget.bind("<ButtonRelease-1>", self._on_click)
        _activation_keys(self, self._on_click)

    def _on_press(self, _=None):
        if not self._disabled:
            self._pressed = True
            self._refresh()

    def _on_enter(self, _=None):
        if not self._disabled:
            self._hovered = True
            self._refresh()

    def _on_leave(self, _=None):
        self._hovered = False
        self._pressed = False
        self._refresh()

    def _on_click(self, _=None):
        self._pressed = False
        self._refresh()
        if not self._disabled and self._command and _release_inside(self, _):
            self._command()

    def set_text(self, text):
        self.label.configure(text=text)

    def set_variant(self, variant):
        if variant == self._variant:
            return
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
            super().configure(cursor=cursor, takefocus=not self._disabled)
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
        super().configure(bg=bg, highlightbackground=border, highlightcolor=p["primary"])
        if self._pressed and not self._disabled:
            bg = p["primary_container"]
            fg = p["on_primary_container"]
            border = p["primary"]
            super().configure(bg=bg, highlightbackground=border, highlightcolor=p["primary"])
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
        self._animation_enabled = system_animations_enabled()
        self._animation_job = None
        self._animating = False
        self.bind("<ButtonRelease-1>", self._toggle)
        _activation_keys(self, self._toggle)
        self.bind("<Unmap>", self._stop_animation)
        self._trace_token = self._var.trace_add("write", self._on_variable)

    def _on_variable(self, *_):
        if self._animating:
            self._stop_animation()
        else:
            self._draw()

    def set_animation_enabled(self, enabled):
        self._animation_enabled = bool(enabled)
        if not enabled:
            self._stop_animation()

    def _stop_animation(self, _=None):
        if self._animation_job is not None:
            try:
                self.after_cancel(self._animation_job)
            except tk.TclError:
                pass
            self._animation_job = None
        self._animating = False
        if self.winfo_exists():
            self._draw()

    def destroy(self):
        if self._trace_token is not None:
            try:
                self._var.trace_remove("write", self._trace_token)
            except tk.TclError:
                pass
            self._trace_token = None
        if self._animation_job is not None:
            try:
                self.after_cancel(self._animation_job)
            except tk.TclError:
                pass
            self._animation_job = None
        self._animating = self._animation_enabled = self._enabled = False
        super().destroy()
        self._command = self._var = None

    def set_bg_key(self, key):
        self._bg_key = key

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        self.configure(cursor="hand2" if self._enabled else "arrow", takefocus=self._enabled)
        self._stop_animation()

    def _toggle(self, _=None):
        if not self._enabled or not _release_inside(self, _):
            return
        old = bool(self._var.get())
        self._stop_animation()
        self._var.set(not old)
        if self._command:
            self._command()
        # A rejected save, cancelled confirmation or runtime readback may
        # already have restored the original value.
        if (self._animation_enabled and self._enabled and old != bool(self._var.get())
                and self.winfo_exists() and self.winfo_viewable()):
            self._animating = True
            w, h = self._sw_w, self._sw_h
            pad = max(3, h // 7)
            d = h - pad * 2
            start = (w - pad - d) if old else pad
            end = pad if old else (w - pad - d)
            self._animate_thumb(start, end)

    def _animate_thumb(self, start, end, index=1):
        # Schedule the method, not a recursive closure holding a Tk variable
        # until cyclic garbage collection happens on an arbitrary worker.
        self._animation_job = None
        if not self.winfo_exists() or not self.winfo_viewable():
            self._stop_animation()
            return
        try:
            steps = 6
            self._draw(start + (end - start) * index / steps)
            if index < steps:
                self._animation_job = self.after(16, self._animate_thumb, start, end, index + 1)
            else:
                self._animating = False
                self._draw()
        except tk.TclError:
            self._animating = False

    def apply_theme(self, palette):
        self._palette = palette
        self._stop_animation()

    def _draw(self, thumb_x=None):
        p = self._palette
        self.configure(bg=p.get(self._bg_key, p["card"]))
        self.delete("all")
        on = bool(self._var.get())
        w, h = self._sw_w, self._sw_h
        track = p["switch_on"] if on and self._enabled else p["switch_off"]
        draw_rounded_rect(self, 1, 1, w - 1, h - 1, h / 2, fill=track, outline="")
        pad = max(3, h // 7)
        d = h - pad * 2
        x = (w - pad - d) if on else pad
        x = x if thumb_x is None else thumb_x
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
        self.configure(takefocus=True)
        self.bind("<Left>", lambda _: self._move(-1))
        self.bind("<Right>", lambda _: self._move(1))
        self.bind("<Return>", lambda _: self._select(self._value))
        self.bind("<space>", lambda _: self._select(self._value))
        self._palette = THEMES["dark"]
        self._buttons = {}
        self._hover = None
        for val, label in self._items:
            btn = tk.Label(self, text=label, font=FONT_SM, padx=12, pady=5, cursor="hand2")
            btn.pack(side="left", padx=1)
            btn.bind("<ButtonRelease-1>", lambda event, v=val: (
                self._select(v) if _release_inside(event.widget, event) else None))
            btn.bind("<Enter>", lambda _, v=val: self._set_hover(v))
            btn.bind("<Leave>", lambda _: self._set_hover(None))
            self._buttons[val] = btn

    def _set_hover(self, val):
        self._hover = val
        self._refresh()

    def set_padding(self, width):
        if getattr(self, "_option_padding", 12) == width:
            return
        self._option_padding = width
        for button in self._buttons.values():
            button.configure(padx=width)

    def _move(self, direction):
        keys = list(self._buttons)
        if not keys:
            return
        index = keys.index(self._value) if self._value in keys else (-1 if direction > 0 else 0)
        self._select(keys[(index + direction) % len(keys)])

    def _select(self, val):
        if val in self._buttons and (val != self._value or self._allow_reselect):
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
        self._enabled = True
        self._animation_enabled = system_animations_enabled()
        self._animation_job = None
        self.label = tk.Label(self, text=key, font=FONT_SM, padx=10, pady=4, cursor="hand2")
        self.label.pack()
        for w in (self, self.label):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonRelease-1>", self._on_click)
        _activation_keys(self, self._on_click)
        self.bind("<Unmap>", self._cancel_animation)

    def set_enabled(self, enabled):
        self._cancel_animation(refresh=False)
        self._enabled = bool(enabled)
        cursor = "hand2" if self._enabled else "arrow"
        self.configure(cursor=cursor, takefocus=self._enabled)
        self.label.configure(cursor=cursor)
        self._refresh()

    def set_animation_enabled(self, enabled):
        self._animation_enabled = bool(enabled)
        if not enabled:
            self._cancel_animation()

    def _cancel_animation(self, _=None, refresh=True):
        if self._animation_job is not None:
            try:
                self.after_cancel(self._animation_job)
            except tk.TclError:
                pass
            self._animation_job = None
        if refresh and self.winfo_exists():
            self._refresh()

    def destroy(self):
        self._cancel_animation(refresh=False)
        self._enabled = False
        super().destroy()
        self._command = self.label = None

    def _on_enter(self, _=None):
        if not self._enabled:
            return
        self._cancel_animation(refresh=False)
        self._hovered = True
        self._refresh()

    def _on_leave(self, _=None):
        self._hovered = False
        self._refresh()

    def _on_click(self, _=None):
        if self._enabled and self._command and _release_inside(self, _):
            self._command(self.key)

    def set_selected(self, selected: bool):
        if selected == self._selected:
            return
        start = self.label.cget("bg")
        self._cancel_animation(refresh=False)
        self._selected = bool(selected)
        self._refresh(background=False)
        if not self._animation_enabled or not self.winfo_viewable():
            self._refresh()
            return
        p = self._palette
        end = p["primary_container"] if self._selected else (
            p["card_hover"] if self._hovered else p["card_alt"]
        )
        self._animate_background(start, end)

    def _animate_background(self, start, end, index=1):
        self._animation_job = None
        if not self.winfo_exists() or not self.winfo_viewable():
            self._cancel_animation()
            return
        try:
            steps = 5
            bg = mix_color(start, end, index / steps)
            super().configure(bg=bg)
            self.label.configure(bg=bg)
            if index < steps:
                self._animation_job = self.after(16, self._animate_background, start, end, index + 1)
            else:
                self._refresh()
        except tk.TclError:
            self._animation_job = None

    def apply_theme(self, palette):
        self._cancel_animation(refresh=False)
        self._palette = palette
        self._refresh()

    def _refresh(self, background=True):
        p = self._palette
        if not self._enabled:
            bg = p["card_alt"]
            fg = p["subtle"]
            border = p["border"]
        elif self._selected:
            bg = p["primary_container"]
            fg = p["on_primary_container"]
            border = p["primary"]
        else:
            bg = p["card_hover"] if self._hovered else p["card_alt"]
            fg = p["text"] if self._hovered else p["muted"]
            border = p["border_strong"] if self._hovered else p["border"]
        text = f"✓ {self.key}" if self._selected else self.key
        font = (FONT_FAMILY, 9, "bold") if self._selected else FONT_SM
        if background:
            super().configure(bg=bg)
            self.label.configure(bg=bg)
        super().configure(highlightbackground=border, highlightcolor=p["primary"])
        self.label.configure(fg=fg, text=text, font=font)


class NavRailItem(tk.Frame):
    """FlClash 左侧 NavigationRail 胶囊导航项。"""

    def __init__(self, master, icon_text, label_text, command=None):
        super().__init__(master, bd=0, cursor="hand2")
        self._selected = False
        self._hovered = False
        self._command = command
        self._palette = THEMES["dark"]
        self._animation_enabled = system_animations_enabled()
        self._animation_job = None
        self.pill = tk.Frame(self, bd=0, highlightthickness=1, padx=12, pady=8, cursor="hand2")
        self.pill.pack(fill="x", padx=10, pady=3)
        self._glyph = icon_text
        self._edge = round(max(1, self.winfo_fpixels("1i") / 96) * 19)
        self.icon_lbl = tk.Canvas(self.pill, bd=0, highlightthickness=0, width=self._edge,
                                  height=self._edge, cursor="hand2")
        self.icon_lbl.pack(side="left")
        self.text_lbl = tk.Label(self.pill, text=label_text, font=FONT, anchor="w", cursor="hand2")
        self.text_lbl.pack(side="left", padx=(6, 0), fill="x", expand=True)
        for w in (self, self.pill, self.icon_lbl, self.text_lbl):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonRelease-1>", self._on_click)
        _activation_keys(self, self._on_click)
        self.bind("<Unmap>", self._cancel_animation)

    def set_animation_enabled(self, enabled):
        self._animation_enabled = bool(enabled)
        if not enabled:
            self._cancel_animation()

    def _cancel_animation(self, _=None):
        if self._animation_job is not None:
            try:
                self.after_cancel(self._animation_job)
            except tk.TclError:
                pass
            self._animation_job = None
        if self.winfo_exists():
            self._refresh()

    def destroy(self):
        if self._animation_job is not None:
            try:
                self.after_cancel(self._animation_job)
            except tk.TclError:
                pass
            self._animation_job = None
        super().destroy()
        self._command = self.pill = self.icon_lbl = self.text_lbl = None

    def _on_enter(self, _=None):
        self._hovered = True
        self._refresh()

    def _on_leave(self, _=None):
        self._hovered = False
        self._refresh()

    def _on_click(self, _=None):
        if self._command and _release_inside(self, _):
            self._command()

    def set_selected(self, selected: bool):
        if selected == self._selected:
            return
        self._selected = bool(selected)
        if not self._animation_enabled or not self.winfo_viewable():
            self._refresh()
            return
        start = self.pill.cget("bg")
        end = self._palette["card"] if self._selected else self._palette["rail"]
        if self._animation_job is not None:
            self.after_cancel(self._animation_job)
            self._animation_job = None
        self._animate_background(start, end)

    def _animate_background(self, start, end, index=1):
        self._animation_job = None
        if not self.winfo_exists() or not self.winfo_viewable():
            self._cancel_animation()
            return
        try:
            steps = 5
            bg = mix_color(start, end, index / steps)
            for widget in (self.pill, self.icon_lbl, self.text_lbl):
                widget.configure(bg=bg)
            if index < steps:
                self._animation_job = self.after(16, self._animate_background, start, end, index + 1)
            else:
                self._refresh()
        except tk.TclError:
            self._animation_job = None

    def apply_theme(self, palette):
        self._palette = palette
        self._cancel_animation()

    def _refresh(self):
        p = self._palette
        super().configure(bg=p["rail"])
        if self._selected:
            bg = p["card"]
            fg = p["text"]
            border = p["border"]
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
        self.pill.configure(bg=bg, highlightbackground=border, highlightcolor=p["primary"])
        self.icon_lbl.configure(bg=bg)
        self.icon_lbl.delete("all")
        stroke_icon(self.icon_lbl, self._glyph, 0, 0, self._edge, fg)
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


def fit_text(measure, text, width, *, tail=False):
    """Fit to actual font metrics, retaining differentiating node suffixes."""
    text = " ".join(str(text).split())
    if width <= 0:
        return ""
    if len(text) <= 240 and measure(text) <= width:
        return text
    if measure("…") > width:
        return ""
    low, high = 0, min(240, len(text))

    def label(n):
        end = min(max(4, n // 3), max(0, n - 2)) if tail else 0
        return text[:n - end] + "…" + (text[-end:] if end else "")

    while low < high:
        mid = (low + high + 1) // 2
        if measure(label(mid)) <= width:
            low = mid
        else:
            high = mid - 1
    return label(low)


def stroke_icon(canvas, style, x, y, edge, ink):
    """Small vector marks on a 20-unit grid; no symbol font dependency."""
    unit = edge / 20
    width = max(1.5, unit * 1.65)

    def line(*points):
        canvas.create_line(*(round((x if i % 2 == 0 else y) + v * unit) for i, v in enumerate(points)),
                           fill=ink, width=width, capstyle="round", joinstyle="round")

    def circle(a, b, c, d, fill=""):
        canvas.create_oval(x + a*unit, y + b*unit, x + c*unit, y + d*unit, fill=fill, outline=ink, width=width)

    if style == "home":
        line(2, 8, 10, 2, 18, 8, 18, 17, 13, 17, 13, 11, 7, 11, 7, 17, 2, 17, 2, 8)
    elif style == "power":
        line(10, 1.8, 10, 10)
        line(6, 4, 3, 7, 2.5, 11, 4.2, 15, 7, 17, 10, 18, 13, 17, 15.8, 15, 17.5, 11, 17, 7, 14, 4)
    elif style == "calendar":
        line(3, 5, 17, 5, 17, 18, 3, 18, 3, 5)
        line(3, 9, 17, 9)
        line(6, 2, 6, 6)
        line(14, 2, 14, 6)
    elif style == "info":
        circle(2, 2, 18, 18)
        line(10, 6, 10, 10)
        line(10, 13.5, 10, 14)
    elif style == "next":
        line(1, 10, 18, 10)
        line(13, 5, 18, 10, 13, 15)
    elif style in ("up", "down"):
        y1, y2 = (13, 7) if style == "up" else (7, 13)
        line(4, y1, 10, y2, 16, y1)
    elif style == "google":
        circle(2, 2, 18, 18)
        circle(7, 2, 13, 18)
        line(2, 10, 18, 10)
    elif style == "codex":
        line(6, 5, 1, 10, 6, 15)
        line(14, 5, 19, 10, 14, 15)
        line(12, 3, 8, 17)
    elif style == "claude":
        line(10, 1, 10, 19)
        line(1, 10, 19, 10)
        line(4, 4, 16, 16)
        line(4, 16, 16, 4)
    elif style == "muse":
        line(2, 12, 2, 8)
        line(6, 16, 6, 4)
        line(10, 12, 10, 8)
        line(14, 17, 14, 3)
        line(18, 13, 18, 7)
    elif style == "domestic":
        line(2, 9, 10, 2, 18, 9)
        line(4, 8, 4, 17, 16, 17, 16, 8)
        line(9, 17, 9, 12, 11, 12, 11, 17)
    elif style == "other":
        line(3, 16, 16, 3)
        line(7, 3, 16, 3, 16, 12)
        line(11, 16, 17, 16)
    elif style == "quality":
        line(3, 17, 17, 17)
        for a, b in ((5, 10), (10, 6), (15, 3)):
            line(a, b, a, 14)
    elif style == "routes":
        line(2, 6, 18, 6, 14, 2)
        line(18, 14, 2, 14, 6, 18)
    elif style == "watch":
        line(1, 10, 5, 10, 8, 3, 12, 17, 15, 10, 19, 10)
    elif style == "history":
        circle(2, 2, 18, 18)
        line(10, 5, 10, 10, 14, 12)
    elif style == "settings":
        for a, b in ((5, 6), (10, 14), (15, 8)):
            line(2, a, b - 2, a)
            line(b + 2, a, 18, a)
            circle(b - 1.5, a - 1.5, b + 1.5, a + 1.5)
    else:
        line(10, 2, 17, 4, 17, 11, 15, 15, 10, 18, 5, 15, 3, 11, 3, 4, 10, 2)
        line(7, 10, 9, 12, 13, 8)


def draw_history(canvas, points, x1, y1, x2, y2, palette, *, total=0, muted=False, small=False):
    """Samples are evenly spaced by round. Missing responses are gaps, never zero latency."""
    if not points or x2 <= x1 or y2 <= y1:
        return ()
    s = max(1.0, canvas.winfo_fpixels("1i") / 96)
    ink = palette["subtle"] if muted else palette["active_border"]
    fail = palette["subtle"] if muted else palette["danger"]
    peak = total or max((p.value or 0 for p in points), default=0) or 1
    step = (x2 - x1) / max(1, len(points) - 1)
    coords = []
    prev = None
    for index, point in enumerate(points):
        x = x1 + step * index if len(points) > 1 else (x1 + x2) / 2
        y = y2 - (y2 - y1) * (point.value or 0) / peak
        coords.append((x, y))
        if point.value is None:
            size = 1.8*s if small else 3.7*s
            for dx in (-size, size):
                canvas.create_line(x-dx, y-size, x+dx, y+size, fill=fail, width=max(1, 1.6*s))
            prev = None
            continue
        if prev:
            canvas.create_line(*prev, x, y, fill=ink, width=(1.5 if small else 2)*s, capstyle="round")
        if not small or not prev or index == len(points) - 1:
            color = (palette["warn"] if not muted and total and point.value < total else ink)
            r = (1.4 if small else 3.2)*s
            canvas.create_oval(x-r, y-r, x+r, y+r, fill=color, outline="")
        prev = (x, y)
    return tuple(coords)


class PaintSurface(tk.Canvas):
    """Coalesce layout changes. Repaint only visible widgets with new content."""

    def __init__(self, master, height, **kwargs):
        self.scale = max(1, master.winfo_fpixels("1i") / 96)
        super().__init__(master, width=1, height=round(height * self.scale), bd=0,
                         highlightthickness=0, **kwargs)
        self._palette = THEMES["dark"]
        self._scheduled = None
        self._seen_size = None
        self.bind("<Configure>", self._resized)
        self.bind("<Map>", self._schedule_paint)
        self.bind("<Unmap>", self._stop_pending)

    def apply_theme(self, palette):
        self._palette = palette
        self.configure(bg=palette["card"])
        self._schedule_paint()

    def _stop_pending(self, _event=None):
        if self._scheduled is not None:
            self.after_cancel(self._scheduled)
            self._scheduled = None

    def _resized(self, event):
        if (event.width, event.height) != self._seen_size:
            self._seen_size = (event.width, event.height)
            self._schedule_paint(delay=32)

    def _schedule_paint(self, _event=None, *, delay=0):
        if self._scheduled is None and self.winfo_ismapped():
            self._scheduled = self.after(delay, self._flush_paint) if delay else self.after_idle(self._flush_paint)

    def _flush_paint(self):
        self._scheduled = None
        if self.winfo_ismapped():
            self.paint(self.winfo_width(), self.winfo_height())

    def destroy(self):
        self._stop_pending()
        super().destroy()

    def measure(self, text, font):
        return int(self.tk.call("font", "measure", font, text))

    def label(self, x, y, text, width, font, color, *, anchor="w", tail=False, **kwargs):
        value = fit_text(lambda part: self.measure(part, font), text, width, tail=tail)
        if value:
            self.create_text(x, y, anchor=anchor, text=value, fill=color, font=font, **kwargs)
        return self.measure(value, font)


class RouteStatusCard(PaintSurface):
    """Single lightweight surface with semantic status, an exit and recent measurements."""

    TITLES = {"google": "反重力 / Google", "codex": "Codex", "claude": "Claude",
              "muse": "Muse", "domestic": "国产直连", "other": "其他流量", "quality": "节点质量"}
    ACCENTS = {"google": ("#2a61c4", "#88b4ff"), "codex": ("#146e67", "#55d7c7"),
               "claude": ("#b5532d", "#ffa87f"), "muse": ("#8042bd", "#c6a2ff"),
               "domestic": ("#0c7860", "#6bd8b4"), "other": ("#466583", "#a0b6cf"),
               "quality": ("#3854c0", "#8ea9ff")}

    def __init__(self, master, route_key, title, command=None, inspect=None):
        super().__init__(master, 97, cursor="hand2" if command else "arrow", takefocus=bool(command))
        self.route_key = route_key
        self.title = self.TITLES.get(route_key, title)
        self._command = command
        self._inspect = inspect
        self._selected = self._hover = self._focused = self._compact = False
        self._status = "待连接"
        self._status_color = "gray"
        self._node = "等待同步"
        self._delay = "—"
        self._badges = ()
        self._series = None
        if command:
            self.bind("<ButtonRelease-1>", self._click)
            self.bind("<Enter>", self._enter)
            self.bind("<Leave>", self._leave)
            self.bind("<FocusIn>", self._focus)
            self.bind("<FocusOut>", self._blur)
            _activation_keys(self, self._click)
        if inspect:
            self.bind("<Button-3>", self._inspect_route)
            self.bind("<Shift-F10>", self._inspect_route)

    def destroy(self):
        self._inspect = self._command = None
        super().destroy()

    def _click(self, event=None):
        if self._command and _release_inside(self, event):
            self._command()

    def _inspect_route(self, _=None):
        if self._inspect:
            self._inspect()
        return "break"

    def _focus(self, _=None):
        self._focused = True
        self._schedule_paint()

    def _blur(self, _=None):
        self._focused = False
        self._schedule_paint()

    def _enter(self, _=None):
        self._hover = True
        self._schedule_paint()

    def _leave(self, _=None):
        self._hover = False
        self._schedule_paint()

    def set_compact(self, compact):
        if self._compact != compact:
            self._compact = compact
            self.configure(height=round((46 if compact else 97) * self.scale))
            self._schedule_paint()

    def set_series(self, series):
        if series != self._series:
            self._series = series
            self._schedule_paint()

    def set_state(self, *, status, status_color="gray", node="", delay="—", badges=(), selected=False):
        state = (status or "未知", status_color, node or "未绑定", delay or "—", tuple(badges), bool(selected))
        if state == (self._status, self._status_color, self._node, self._delay, self._badges, self._selected):
            return
        self._status, self._status_color, self._node, self._delay, self._badges, self._selected = state
        self._schedule_paint()

    def paint(self, width, height):
        self.delete("all")
        p, s = self._palette, self.scale
        if width < 20*s or height < 14*s:
            return
        bg = p["active_card"] if self._selected else (p["card_hover"] if self._hover else p["input_bg"])
        border = p["active_border"] if self._selected or self._focused or self._hover else p["border"]
        draw_rounded_rect(self, 2, 2, width-2, height-2, 11*s, fill=bg, outline=border,
                          width=max(1, round(s*(2 if self._selected or self._focused else 1))))
        accent = self.ACCENTS.get(self.route_key, self.ACCENTS["other"])[p["name"] == "dark"]
        status_ink = p["status_inks"].get(self._status_color, p["muted"])
        left, right = round(13*s), width-round(13*s)
        cy = height / 2 if self._compact else 21*s
        draw_rounded_rect(self, left, cy-11*s, left+22*s, cy+11*s, 6*s,
                          fill=mix_color(bg, accent, .12), outline="")
        stroke_icon(self, self.route_key, left+3*s, cy-8*s, 16*s, accent)
        title_x = left + 29*s
        small = (FONT_FAMILY, 8)
        strong = (FONT_FAMILY, 8, "bold")
        if self._compact:
            action = "收起" if self._selected else "展开"
            count = self._delay + "   " + action
            count_w = self.label(right, cy, count, max(0, right-title_x-80*s), FONT_SM,
                                 p["on_primary_container"], anchor="e")
            limit = right - count_w - 12*s
            label_w = self.label(title_x, cy, self.title, min(78*s, limit-title_x), FONT_BOLD, p["text"])
            x = title_x + label_w + 14*s
            self.label(x, cy, self._node if self._status != "评估中" else self._status,
                       limit-x, FONT_SM, status_ink)
            return
        status_w = min(self.measure(self._status, strong), max(0, right-title_x-56*s))
        title = self.title
        if self.route_key == "google" and self.measure(title, FONT_BOLD) > right-status_w-title_x-18*s:
            title = "反重力"
        self.label(title_x, cy, title, right-status_w-title_x-18*s, FONT_BOLD, p["text"])
        self.label(right, cy, self._status, status_w, strong, status_ink, anchor="e")
        self.create_oval(right-status_w-11*s, cy-3*s, right-status_w-5*s, cy+3*s,
                         fill=status_ink, outline="")
        node = self._node.replace("\n", "   /   ")
        self.label(left, 47*s, node, right-left-2, FONT_SM, p["text"], tail=True)
        y = height-21*s
        delay_w = self.label(left, y, self._delay, right-left, (FONT_FAMILY, 11, "bold"), status_ink)
        x = left + delay_w + 8*s
        badges = tuple(str(b) for b in self._badges if b)
        if len(badges) > 1:
            priorities = ("出口在池外", "地区无节点", "未选地区", "自动控制暂停", "已锁定")
            badges = tuple(sorted(badges, key=lambda b: b not in priorities))
        if badges:
            tag = " · ".join(badges)
            if self.measure(tag, small) > right-x-12*s:
                tag = badges[0] + (f" +{len(badges)-1}" if len(badges) > 1 else "")
            tag = fit_text(lambda t: self.measure(t, small), tag, right-x-12*s)
            if tag:
                w = self.measure(tag, small) + 12*s
                draw_rounded_rect(self, right-w, y-10*s, right, y+10*s, 6*s,
                                  fill=p["active_badge_bg"] if self._selected else p["card_alt"], outline="")
                self.create_text(right-w/2, y, text=tag, font=small,
                                 fill=p["active_badge_fg"] if self._selected else p["muted"])
                right -= w + 8*s
        if self._series and not self._series.stale and len(self._series.points) >= 2 and right-x >= 46*s:
            draw_history(self, self._series.points[-12:], x, y-7*s, min(x+88*s, right), y+7*s, p,
                         total=self._series.total, small=True)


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
        self._scrollregion_job = None
        self._last_scrollregion = None
        self._pending_width = None
        self._applied_width = None
        self._width_job = None
        self.canvas.bind("<Configure>", self._schedule_width)
        root = self.winfo_toplevel()
        if not getattr(root, "_scroll_wheel_bound", False):
            root._scroll_wheel_bound = True
            root.bind_all("<MouseWheel>", _dispatch_mousewheel)

    def protect_combobox(self, combo):
        # Intercept before the Tk class binding can change and save the selection.
        def on_wheel(event):
            self.scroll_delta(event.delta)
            return "break"
        combo.bind("<MouseWheel>", on_wheel)

    def _sync_scrollregion(self, _=None):
        if self._scrollregion_job is None:
            self._scrollregion_job = self.after_idle(self._apply_scrollregion)

    def _apply_scrollregion(self):
        self._scrollregion_job = None
        bbox = self.canvas.bbox("all")
        if bbox and bbox != self._last_scrollregion:
            self._last_scrollregion = bbox
            self.canvas.configure(scrollregion=bbox)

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

    def scroll_delta(self, delta):
        if not self.winfo_ismapped():
            return
        bbox = self.canvas.bbox("all")
        if not bbox or (bbox[3] - bbox[1]) <= self.canvas.winfo_height():
            return
        units = wheel_units(self, delta)
        if not units:
            return
        self.canvas.yview_scroll(units, "units")

    def apply_theme(self, palette):
        self._palette = palette
        bg = palette.get(self._bg_key, palette["bg"])
        super().configure(bg=bg)
        self.canvas.configure(bg=bg)
        self.inner.configure(bg=bg)
        self.scrollbar.configure(style="Card.Vertical.TScrollbar" if self._bg_key == "card" else "Vertical.TScrollbar")


def wheel_units(area, delta):
    partial = getattr(area, "_wheel_remainder", 0)
    if partial * delta < 0:
        partial = 0
    partial += delta
    steps = int(partial / 120)
    area._wheel_remainder = partial - steps * 120
    return -steps


def _dispatch_mousewheel(event):
    # Follow the actual event target. A Treeview or Text handles its own wheel.
    area = event.widget
    while area is not None:
        if isinstance(area, (ttk.Treeview, tk.Text, ttk.Combobox)):
            return
        if isinstance(area, (ScrollArea, NodeCardGrid)):
            try:
                if area.winfo_exists() and area.winfo_ismapped():
                    area.scroll_delta(event.delta)
            except tk.TclError:
                pass
            return
        area = getattr(area, "master", None)


class NodeCardGrid(tk.Frame):
    """Canvas-drawn virtual node grid optimized for resize and large node lists."""

    def __init__(self, master, on_switch=None, on_copy=None, on_stale=None):
        super().__init__(master, bd=0)
        self._bg_key = "bg"
        self._palette = THEMES["dark"]
        self._on_switch = on_switch
        self._on_copy = on_copy
        self._on_stale = on_stale
        self._pressed_key = (None, None)
        self._drawn_rows = range(0)
        self._viewport_changed = False
        self._items = []
        self._drawn_items = ()
        self._item_context = None
        self._drawn_geometry = None
        self._hover = -1
        self._cols = 3
        self._menu_node = None
        self._resize_job = None
        self._canvas_size = None
        self._redraw_job = None
        self._scale = self.winfo_fpixels("1i") / 96
        self._title_font = tkfont.Font(family=FONT_FAMILY, size=10, weight="bold")
        self._small_font = tkfont.Font(family=FONT_FAMILY, size=8)
        self._small_bold = tkfont.Font(family=FONT_FAMILY, size=8, weight="bold")
        self._delay_font = tkfont.Font(family=FONT_FAMILY, size=9, weight="bold")
        self._measure_title = lru_cache(maxsize=4096)(self._title_font.measure)
        self._measure_area = lru_cache(maxsize=64)(self._small_font.measure)
        self._measure_state = lru_cache(maxsize=16)(self._small_bold.measure)
        self._measure_delay = lru_cache(maxsize=1024)(self._delay_font.measure)

        self.canvas = tk.Canvas(self, bd=0, highlightthickness=0)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._scroll)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", self._schedule_resize)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", self._on_leave)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<Double-1>", self._on_double)
        self.canvas.bind("<Button-3>", self._on_context)

        self._menu = tk.Menu(self, tearoff=0)
        self._menu.add_command(label="立即切换到此节点", command=self._menu_switch)
        self._menu.add_command(label="复制节点名称", command=self._menu_copy)
        root = self.winfo_toplevel()
        if not getattr(root, "_scroll_wheel_bound", False):
            root._scroll_wheel_bound = True
            root.bind_all("<MouseWheel>", _dispatch_mousewheel)

    def _scroll(self, *args):
        self.canvas.yview(*args)
        self._hover = -1
        self._viewport_changed = True
        self._schedule_redraw()

    def scroll_delta(self, delta):
        if not self.winfo_ismapped():
            return
        if self.canvas.yview() == (0.0, 1.0):
            return
        units = wheel_units(self, delta)
        if not units:
            return
        self._scroll("scroll", units, "units")

    def _schedule_resize(self, event):
        size = (event.width, event.height)
        if size == self._canvas_size:
            return
        self._canvas_size = size
        if self._resize_job is not None:
            self.after_cancel(self._resize_job)
        # Canvas resize storms are rendered once when geometry settles. The
        # native window and lightweight Tk frames continue to follow live.
        self._resize_job = self.after(60, self._apply_resize)

    def _apply_resize(self):
        self._resize_job = None
        width = self.canvas.winfo_width() / max(1, getattr(self, "_scale", 1))
        self._cols = 1 if width < 480 else (2 if width < 860 else (4 if width >= 1500 else 3))
        self._schedule_redraw()

    def _schedule_redraw(self):
        if self._redraw_job is None:
            self._redraw_job = self.after_idle(self._redraw)

    def _draw_job_reset(self):
        self._redraw_job = None

    def _menu_action(self, callback):
        node, self._menu_node = self._menu_node, None
        if node and callback:
            callback(node)
        elif not node and self._on_stale:
            self._on_stale()

    def _menu_switch(self):
        self._menu_action(self._on_switch)

    def _menu_copy(self):
        self._menu_action(self._on_copy)

    def _show_menu(self, event):
        index = self._index_at(event)
        if index is None:
            return
        self._menu_node = self._drawn_items[index][0]
        p = self._palette
        self._menu.configure(
            bg=p["card"], fg=p["text"],
            activebackground=p["primary_container"], activeforeground=p["on_primary_container"],
        )
        try:
            self._menu.tk_popup(event.x_root, event.y_root)
        finally:
            self._menu.grab_release()

    def set_items(self, items, *, context=None):
        changed_context = context != self._item_context
        if changed_context:
            self._item_context = context
            self._drawn_items = ()
            self._menu_node = None
            self._hover = -1
            self.canvas.yview_moveto(0)
        if changed_context or items != self._items:
            self._items = list(items)
            if self._menu_node and not any(item[0] == self._menu_node for item in self._items):
                self._menu_node = None
            self._viewport_changed = True
            self._schedule_redraw()

    def apply_theme(self, palette):
        self._palette = palette
        bg = palette.get(self._bg_key, palette["bg"])
        super().configure(bg=bg)
        self.canvas.configure(bg=bg)
        self.scrollbar.configure(style="Card.Vertical.TScrollbar" if self._bg_key == "card" else "Vertical.TScrollbar")
        self._redraw()

    def _fit_title(self, text, width):
        return fit_text(self._measure_title, text, width, tail=True)

    def _geometry(self):
        width = max(320, self.canvas.winfo_width())
        height = max(120, self.canvas.winfo_height())
        margin = 5
        gap = 7
        card_h = max(58, round(64 * self._scale))
        stride = card_h + gap
        cols = max(1, self._cols)
        card_w = max(120, (width - margin * 2 - gap * (cols - 1)) / cols)
        rows = max(1, (len(self._items) + cols - 1) // cols)
        total_h = margin * 2 + rows * card_h + max(0, rows - 1) * gap
        return width, height, margin, gap, card_w, card_h, stride, cols, rows, total_h

    def _index_at(self, event):
        if not self._drawn_items:
            return None
        width, height, margin, gap, card_w, card_h, stride, cols, rows, total_h = self._drawn_geometry
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        if x < margin or y < margin:
            return None
        col = int((x - margin) // (card_w + gap))
        row = int((y - margin) // stride)
        if not 0 <= col < cols or row not in self._drawn_rows:
            return None
        cell_x = margin + col * (card_w + gap)
        cell_y = margin + row * stride
        if x > cell_x + card_w or y > cell_y + card_h:
            return None
        index = row * cols + col
        return index if index < len(self._drawn_items) else None

    def _on_motion(self, event):
        index = self._index_at(event)
        if index != self._hover:
            self._hover = index
            self.canvas.configure(cursor="hand2" if index is not None else "")
            self._schedule_redraw()

    def _on_leave(self, _=None):
        if self._hover != -1:
            self._hover = -1
            self.canvas.configure(cursor="")
            self._schedule_redraw()

    def _on_press(self, event):
        index = self._index_at(event)
        node = self._drawn_items[index][0] if index is not None else None
        self._pressed_key = (self._item_context, node)

    def _on_double(self, event):
        index = self._index_at(event)
        if index is not None and self._on_switch:
            node = self._drawn_items[index][0]
            previous = getattr(self, "_pressed_key", None)
            if previous is not None and previous != (self._item_context, node):
                if self._on_stale:
                    self._on_stale()
                return
            self._on_switch(node)

    def _on_context(self, event):
        self._show_menu(event)

    def _redraw(self):
        self._draw_job_reset()
        # Keep resize-only events coalesced. A scroll or data change must
        # repaint the visible band without waiting for a resize storm to end.
        if self._resize_job is not None and not self._viewport_changed:
            return
        self._viewport_changed = False
        self._drawn_rows = range(0)
        p = self._palette
        self.canvas.delete("all")
        self._drawn_items = tuple(self._items)
        self._drawn_geometry = self._geometry()
        width, height, margin, gap, card_w, card_h, stride, cols, rows, total_h = self._drawn_geometry
        self.canvas.configure(scrollregion=(0, 0, width, max(height, total_h)))
        if not self._items:
            self.canvas.create_text(
                width / 2, 48,
                text="暂无匹配节点，请调整筛选条件或点击「仅测速」刷新",
                fill=p["muted"], font=FONT, anchor="n",
            )
            return

        top = self.canvas.canvasy(0)
        bottom = top + height
        row_start = max(0, int((top - margin) // stride) - 1)
        row_end = min(rows - 1, int((bottom - margin) // stride) + 1)
        self._drawn_rows = range(row_start, row_end + 1)
        scale = max(1, self._scale)
        for row in self._drawn_rows:
            for col in range(cols):
                index = row * cols + col
                if index >= len(self._items):
                    break
                name, area, delay_text, color_key, state_text, is_active, quality_text, _quality_label = self._items[index]
                x1 = margin + col * (card_w + gap)
                y1 = margin + row * stride
                x2 = x1 + card_w
                y2 = y1 + card_h
                hovered = index == self._hover
                bg = p["active_card"] if is_active else (p["card_hover"] if hovered else p["card"])
                border = p["active_border"] if is_active else (p["primary"] if hovered else p["border"])
                draw_rounded_rect(
                    self.canvas, x1, y1, x2, y2, 10,
                    fill=bg, outline=border, width=1,
                )

                state_w = self._measure_state(state_text) + 12 if state_text else 0
                title = self._fit_title(name, max(20, card_w - 30 - state_w))
                self.canvas.create_text(
                    x1 + 12, y1 + 10 * scale, text=title, fill=p["text"],
                    font=self._title_font, anchor="nw",
                )
                if state_text:
                    bg_badge = p["active_badge_bg"] if is_active else p["card_alt"]
                    fg_badge = p["active_badge_fg"] if is_active else p["muted"]
                    draw_rounded_rect(
                        self.canvas, x2 - 12 - state_w, y1 + 8 * scale,
                        x2 - 12, y1 + 28 * scale, 8, fill=bg_badge, outline="",
                    )
                    self.canvas.create_text(
                        x2 - 18, y1 + 18 * scale, text=state_text, fill=fg_badge,
                        font=self._small_bold, anchor="e",
                    )

                area_w = max(32, self._measure_area(area) + 12)
                draw_rounded_rect(
                    self.canvas, x1 + 12, y2 - 26 * scale,
                    x1 + 12 + area_w, y2 - 7 * scale, 8, fill=p["card_alt"], outline="",
                )
                self.canvas.create_text(
                    x1 + 18, y2 - 16.5 * scale, text=area, fill=p["muted"],
                    font=self._small_font, anchor="w",
                )
                ink = p["status_inks"].get(color_key, p["muted"])
                if quality_text:
                    combined = f"{quality_text} · {delay_text}"
                    if self._measure_delay(combined) <= card_w - area_w - 32:
                        delay_text = combined
                self.canvas.create_text(
                    x2 - 12, y2 - 16.5 * scale, text=delay_text, fill=ink,
                    font=self._delay_font, anchor="e",
                )

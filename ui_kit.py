"""FlClash Material Design 3 风格桌面 UI 组件库（Tkinter + Pillow）。"""
import ctypes
import platform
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
    if platform.system() != "Windows":
        return True
    try:
        enabled = ctypes.c_bool()
        return bool(ctypes.windll.user32.SystemParametersInfoW(
            0x1042, 0, ctypes.byref(enabled), 0
        )) and enabled.value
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
        track = p["primary"] if on and self._enabled else p["switch_off"]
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
        self.icon_lbl = tk.Label(self.pill, text=icon_text, font=(FONT_FAMILY, 11), width=2, cursor="hand2")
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
        end = self._palette["primary_container"] if self._selected else self._palette["rail"]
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
        self.pill.configure(bg=bg, highlightbackground=border, highlightcolor=p["primary"])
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
    """Compact, clickable route card used by the six-route dashboard."""

    def __init__(self, master, route_key, title, command=None):
        super().__init__(master, bd=0, highlightthickness=1, cursor="hand2" if command else "arrow",
                         takefocus=bool(command))
        self.route_key = route_key
        self._command = command
        self._palette = THEMES["dark"]
        self._selected = False
        self._status = "待连接"
        self._status_color = "gray"
        self._node = "尚未读取"
        self._delay = "—"
        self._badges = ()
        self._hover = False

        body = self.body = tk.Frame(self, bd=0)
        body.pack(fill="both", expand=True, padx=13, pady=11)
        top = self.top = tk.Frame(body, bd=0)
        top.pack(fill="x")
        self.title = tk.Label(top, text=title, font=FONT_BOLD, anchor="w", cursor="hand2")
        self.title.pack(side="left", fill="x", expand=True)
        self.state = tk.Label(top, text="● 待连接", font=(FONT_FAMILY, 8, "bold"), cursor="hand2")
        self.state.pack(side="right")
        self.node = tk.Label(body, text="尚未读取", font=FONT_SM, anchor="w", justify="left", cursor="hand2")
        self.node.pack(fill="x", pady=(10, 0))
        bottom = self.bottom = tk.Frame(body, bd=0)
        bottom.pack(fill="x", pady=(10, 0))
        self.delay = tk.Label(bottom, text="—", font=FONT_METRIC, anchor="w", cursor="hand2")
        self.delay.pack(side="left")
        self.badges = tk.Frame(bottom, bd=0)
        self.badges.pack(side="right")

        for widget in (self, body, top, self.title, self.state, self.node, bottom,
                       self.delay, self.badges):
            if not command:
                widget.configure(cursor="arrow")
                continue
            widget.bind("<ButtonRelease-1>", self._click)
            widget.bind("<Enter>", self._enter)
            widget.bind("<Leave>", self._leave)
        if command:
            self.bind("<Return>", self._click)
            self.bind("<space>", self._click)
        self._refresh()

    def _click(self, _=None):
        if self._command and _release_inside(self, _):
            self._command()

    def _enter(self, _=None):
        self._hover = True
        self._refresh()

    def _leave(self, _=None):
        self._hover = False
        self._refresh()

    def set_state(self, *, status, status_color="gray", node="", delay="—",
                  badges=(), selected=False):
        state = (status or "未知", status_color, node or "未绑定", delay or "—", tuple(badges), bool(selected))
        if state == (self._status, self._status_color, self._node, self._delay, self._badges, self._selected):
            return
        if state[4] != self._badges:
            for widget in self.badges.winfo_children():
                widget.destroy()
            for text in badges:
                badge = tk.Label(self.badges, text=text, font=(FONT_FAMILY, 8), padx=6, pady=2,
                                 cursor="hand2" if self._command else "arrow")
                badge.pack(side="left", padx=(5, 0))
                if self._command:
                    badge.bind("<ButtonRelease-1>", self._click)
        self._status, self._status_color, self._node, self._delay, self._badges, self._selected = state
        self._refresh()

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh()

    def _refresh(self):
        p = self._palette
        active = self._selected
        bg = p["active_card"] if active else (p["card_hover"] if self._hover else p["card"])
        border = p["active_border"] if active else (p["primary"] if self._hover else p["border"])
        super().configure(bg=bg, highlightbackground=border, highlightcolor=p["primary"])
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
            widget.configure(
                bg=p["active_badge_bg"] if active else p["card_alt"],
                fg=p["active_badge_fg"] if active else p["muted"],
            )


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
        if self._measure_title(text) <= width:
            return text
        ellipsis = "…"
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self._measure_title(text[:mid] + ellipsis) <= width:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + ellipsis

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

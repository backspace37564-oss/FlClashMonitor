"""FlClash 节点监控的桌面组件与矢量图标。"""
from collections import OrderedDict
import ctypes
from time import perf_counter as _clock
import sys
from ctypes import wintypes
from functools import lru_cache
import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageFilter, ImageTk

import surface_art as art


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
    "light": {
        "name": "light", "bg": "#f5f7fb", "rail": "#f0f3f9", "card": "#ffffff",
        "card_alt": "#f2f4f9", "card_hover": "#e8eef9", "input_bg": "#fafbfe",
        "border": "#e0e5ee", "border_strong": "#a7b2c6", "shade": "#e9edf5",
        "primary": "#225fd5", "primary_hover": "#194fba", "primary_fg": "#ffffff",
        "primary_container": "#e2edff", "on_primary_container": "#164fad",
        "active_card": "#edf4ff", "active_border": "#5286e7",
        "active_badge_bg": "#dbe8ff", "active_badge_fg": "#174cac",
        "text": "#181c27", "muted": "#586479", "subtle": "#687389",
        "success": "#08755c", "warn": "#94500b", "danger": "#be354a", "danger_bg": "#ffe7eb",
        "idle": "#657086", "tree_sel": "#e1ecff", "tree_head": "#f3f5fa",
        "scroll_thumb": "#c2cad9", "switch_off": "#909bb0", "switch_thumb": "#ffffff",
        "switch_on": "#109c70", "chart": "#336fda", "glass": "#f7fbff", "rim": "#ffffff",
        "status_inks": {"gray": "#586479", "#219b67": "#08755c", "#deab22": "#94500b", "#db4444": "#be354a"},
    },
    "dark": {
        "name": "dark", "bg": "#101218", "rail": "#151821", "card": "#1c202a",
        "card_alt": "#272d39", "card_hover": "#313b50", "input_bg": "#202531",
        "border": "#323948", "border_strong": "#717d92", "shade": "#0c0e14",
        "primary": "#2763d6", "primary_hover": "#235bbf", "primary_fg": "#ffffff",
        "primary_container": "#243e68", "on_primary_container": "#c6ddff",
        "active_card": "#223453", "active_border": "#79acff",
        "active_badge_bg": "#304d7c", "active_badge_fg": "#d8e9ff",
        "text": "#f3f6fc", "muted": "#b6bfd2", "subtle": "#99a6be",
        "success": "#6fe3b8", "warn": "#ffc47e", "danger": "#ff9aa7", "danger_bg": "#492934",
        "idle": "#b2bfd7", "tree_sel": "#293d62", "tree_head": "#262c3a",
        "scroll_thumb": "#4a566c", "switch_off": "#566176", "switch_thumb": "#ffffff",
        "switch_on": "#128563", "chart": "#87b5ff", "glass": "#252d40", "rim": "#42516a",
        "status_inks": {"gray": "#b6bfd2", "#219b67": "#6fe3b8", "#deab22": "#ffc47e", "#db4444": "#ff9aa7"},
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
    from desk_preferences import palette_for
    palette = palette_for(THEMES.get(theme_name, THEMES["dark"]), getattr(root, '_desktop_accent', 'blue'))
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
    # Tcl keeps image names, so keep the original Tk handles when changing themes.
    if not hasattr(root, "_check_sets"):
        root._check_sets = {}
    elem = f"DotCheck_{theme_name}_{palette['primary'][1:]}.indicator"
    root._check_images = imgs = root._check_sets.setdefault(elem, imgs)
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
    style.configure("Tight.Treeview",rowheight=max(19,row_h-7),font=FONT_SM)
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

    # Keep a fixed gutter when content fits, so toggling a scroll thumb
    # cannot change the number of node columns during an interactive resize.
    for scroll_style in ("Vertical.TScrollbar", "Card.Vertical.TScrollbar"):
        style.layout(scroll_style, [("Vertical.Scrollbar.trough", {
            "sticky":"nswe", "children":[("Vertical.Scrollbar.thumb", {
                "expand":True, "sticky":"nswe"
            })],
        })])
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
    style.map("Vertical.TScrollbar",
              **{key:[("disabled",palette["bg"]),("active",palette["muted"])]
                 for key in ("background","lightcolor","darkcolor")})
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
    style.map("Card.Vertical.TScrollbar",
              **{key:[("disabled",palette["card"]),("active",palette["muted"])]
                 for key in ("background","lightcolor","darkcolor")})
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


class LogTableLayout:
    """Only shorten visible cells. Details, copying and exports use the original row."""
    def __init__(self, table, rows, scroll, detail):
        self.table, self.rows = table, rows
        self._job = None
        self.font = tkfont.Font(root=table, font=FONT)
        self.step = max(8, self.font.metrics('linespace') // 2)
        table.column('time', width=self.font.measure('12-31 23:59:59')+20, stretch=False)
        line = max(1, tkfont.Font(root=detail, font=FONT_SM).metrics('linespace'))

        def height(event):
            # Leave most of the page for the table, including with large fonts.
            target = max(3, min(7, (event.height-24)//(4*line)))
            if target != int(detail.cget('height')):
                detail.configure(height=target)

        def moved(first, last):
            scroll.set(first, last)
            self.schedule()

        table.master.bind('<Configure>', height, add='+')
        table.configure(yscrollcommand=moved)
        for key in ('<Configure>', '<Map>', '<ButtonRelease-1>'):
            table.bind(key, self.schedule, add='+')
        table.bind('<Destroy>', self._cancel, add='+')

    def _cancel(self, _event=None):
        if self._job is not None:
            self.table.after_cancel(self._job)
            self._job = None

    def schedule(self, _event=None):
        if self._job is None and self.table.winfo_ismapped():
            self._job = self.table.after(48, self._fit)

    def _fit(self):
        self._job = None
        tree = self.table
        if not tree.winfo_viewable():
            return
        columns = tree['displaycolumns']
        widths = [(i, key, tree.column(key, 'width')-12)
                  for i, key in enumerate(tree['columns']) if i and key in columns]
        visible = {tree.identify_row(y) for y in range(2, tree.winfo_height(), self.step)}
        for item in visible:
            row = self.rows.get(item)
            if row is None:
                continue
            for i, key, width in widths:
                short = fit_text(self.font.measure, row[i], width, tail=key == 'nodes')
                if short != tree.set(item, key):
                    tree.set(item, key, short)


class NodeTableLayout:
    """Keep node identity and readings legible without changing Treeview hit indexes."""
    def __init__(self, tree, palette, *, inventory=False, local=False, scrollbar=None, caption=None):
        self.tree, self.palette = tree, palette
        self.inventory, self.local = inventory, local
        self._scrollbar, self._caption = scrollbar, caption
        self._caption_job = self._span = None
        if scrollbar:
            tree.configure(yscrollcommand=self._scroll)
            tree.bind("<ButtonRelease-1>", self.fit_labels, add="+")
        self.single = self.collapsed = False
        self._shape = self._tip_job = self._target = None
        self._tip = None
        self.text = tkfont.Font(root=tree, font=FONT)
        self.small = tkfont.Font(root=tree, font=FONT_SM)
        self.bold = tkfont.Font(root=tree, font=FONT_BOLD)
        head = self.small.measure
        self._star = max(48, head("收藏") + 21)
        self._box = max(70, head("勾选")+21, self.text.measure("☑")+45) if local else 38
        self._name = max(116, head("订阅与节点")+22)
        self._source = max(82, self.text.measure("自建线路")+9)
        self._region = max(72, self.text.measure("新加坡")+10)
        self._state = max(88, self.text.measure("当前节点")+10, self.bold.measure("88/88 个")+9)
        self._quality = max(105, self.text.measure("100分 优秀")+11, self.text.measure("评分待更新")+9)
        self._delay = max(98, self.text.measure(("≈ " if inventory else "参考 ")+"88888 ms")+10)
        tree.bind("<Configure>", self._configure, add="+")
        tree.bind("<Motion>", self._motion, add="+")
        for seq in ("<Leave>", "<Unmap>", "<KeyPress>", "<ButtonPress>", "<MouseWheel>"):
            tree.bind(seq, self.clear, add="+")
        self.fit()

    def _configure(self, event):
        self.clear()
        self.fit(event.width)
        self.fit_labels()

    def _scroll(self, first, last):
        self._scrollbar.set(first, last)
        span = first, last
        if span != self._span:
            self._span = span
            self.clear()
            self.fit_labels()

    def fit_labels(self, _event=None):
        if self._caption_job is None and self._caption:
            self._caption_job = self.tree.after(48, self._fit_visible)

    def _fit_visible(self):
        # Treeview clips at the right edge with no ellipsis. Change only text,
        # never identity. Restrict font measurement to rows in the viewport.
        self._caption_job = None
        t = self.tree
        if not t.winfo_viewable():
            return
        cell = "node" if self.inventory else "name"
        width = t.column(cell, "width") - 9
        font = self.small if t.cget("style") == "Tight.Treeview" else self.text
        step = max(8, font.metrics("linespace")//2)
        seen = set()
        for y in range(2, t.winfo_height(), step):
            row = t.identify_row(y)
            if not row or row in seen:
                continue
            seen.add(row)
            caption = self._caption(row)
            if not caption:
                continue
            name, suffix = caption
            full = name+suffix
            if len(full) <= 240 and font.measure(full) <= width:
                shown = full
            else:
                shown = fit_text(font.measure, name, width, tail=True)
            if shown != t.set(row, cell):
                t.set(row, cell, shown)

    def fit(self, width=None, *, single=None):
        if single is not None:
            self.single = single
        t = self.tree
        available = width if width is not None else t.winfo_width()
        source = self._source if self.inventory and not self.single else 0
        reserved = self._state + self._delay + 4
        reserved += self._box + self._star if self.inventory else self._quality
        compact = 1 < available < self._name + self._region + source + reserved + 28
        shape = self.single, compact, available > 1
        if self._shape == shape:
            return
        self._shape, self.collapsed = shape, compact
        self.clear()
        # A collapsed column stays in the model. #0 remains the checkbox, #6 the star.
        def fixed(key, size):
            t.column(key, width=size, minwidth=size, stretch=False)
        region = 0 if compact else self._region
        fixed("region", region)
        fixed("delay", self._delay)
        # Changing widths in <Configure> happens after ttk distributes its slack.
        # Seed both stretch columns from the space left, not their previous widths.
        space = available-reserved-region if available > 1 else 316
        extra = max(0, space-self._name-source)
        source_width = source + extra//3 if source else 0
        name = "node" if self.inventory else "name"
        t.column(name, width=max(self._name, space-source_width), minwidth=self._name, stretch=True)
        if self.inventory:
            fixed("#0", self._box)
            fixed("star", self._star)
            fixed("state", self._state)
            t.column("source", width=source_width,
                     minwidth=source, stretch=bool(source))
        else:
            fixed("quality", self._quality)
            fixed("active", self._state)
            short = compact or space < self.small.measure("节点（双击切换）")+20
            t.heading("name", text="节点" if short else "节点（双击切换）")

    def clear(self, _event=None):
        if self._tip_job is not None:
            self.tree.after_cancel(self._tip_job)
            self._tip_job = None
        self._target = None
        if self._tip is not None:
            self._tip.place_forget()

    def _motion(self, event):
        t = self.tree
        row = t.identify_row(event.y)
        col = t.identify_column(event.x)
        cell = row, col
        if self._target == cell:
            return
        self.clear()
        if not row or col not in (("#1", "#2", "#3", "#4", "#5") if self.inventory else ("#1", "#2", "#3", "#4")):
            return
        self._target = cell
        self._tip_job = t.after(480, self._show)

    def _show(self):
        self._tip_job = None
        t = self.tree
        if not self._target or not t.winfo_viewable():
            return
        row, col = self._target
        if not t.exists(row):
            return
        bounds = t.bbox(row, col)
        if not bounds:
            return
        _, y, width, height = bounds
        shown = value = t.set(row, col)
        if col == "#1" and self._caption:
            full = self._caption(row)
            if full:
                value = "".join(full)
        location = t.set(row, "region") if self.collapsed and col == "#1" else ""
        if not value or (shown == value and not location and self.bold.measure(value) + 7 <= width):
            return
        origin = t.set(row, "source") if self.inventory and col == "#1" else ""
        message = "  ·  ".join(x for x in (value, origin, location) if x)
        message = " ".join(message.split())
        wide = t.winfo_width()
        edge = y+height/2 < t.winfo_height()/2
        room = t.winfo_height()-(y+height) if edge else y
        if room < self.small.metrics("linespace")+10:
            return
        if self._tip is None:
            self._tip = tk.Label(t, font=FONT_SM, anchor="w", justify="left",
                                 padx=8, pady=4, bd=0, highlightthickness=1)
        p = self.palette()
        self._tip.configure(text=message, wraplength=max(1, wide-32),
                            bg=p["card_alt"], fg=p["text"], highlightbackground=p["active_border"])
        if self._tip.winfo_reqheight() > room:
            self._tip.configure(text=fit_text(self.small.measure, message, max(1, wide-32), tail=True))
        self._tip.place(x=4, y=t.winfo_height()-1 if edge else 1, anchor="sw" if edge else "nw",
                        width=max(1, wide-8))
        self._tip.lift()


class _ImagePool:
    """Short, bounded LRU for immutable art. Never share Tk handles across roots."""

    def __init__(self):
        self.images = OrderedDict()
        self.pixels = 0

    def get(self, canvas, painter, args):
        key = painter, args
        entry = self.images.get(key)
        if entry is not None:
            self.images.move_to_end(key)
            return entry[0]
        image = painter(*args)
        pixels = image.width * image.height
        handle = ImageTk.PhotoImage(image, master=canvas)
        if pixels <= 1_900_000:
            self.images[key] = (handle, pixels)
            self.pixels += pixels
            while self.pixels > 3_600_000 or len(self.images) > 340:
                self.pixels -= self.images.popitem(last=False)[1][1]
        return handle

    def clear(self, _=None):
        self.images.clear()
        self.pixels = 0


class SoftCanvas(tk.Canvas):
    """Retain images for visible items even after eviction from the common cache."""

    _stretch = False

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        root = self._root()
        if not hasattr(root, "_art_pool"):
            root._art_pool = _ImagePool()
            # A root receives all child events too. Only clear on actual root teardown.
            root.bind("<Destroy>", _release_art, add="+")
        self._art = root._art_pool
        self._pixels = {}
        self._faces = {}

    def stamp(self, x, y, painter, *args, tags=(), item=None):
        handle = self._art.get(self, painter, args)
        x, y = round(x), round(y)
        if item is None:
            item = self.create_image(x, y, anchor="nw", image=handle, tags=tags)
        else:
            if self._pixels.get(item) is not handle:
                self.itemconfigure(item, image=handle)
            self.coords(item, x, y)
        self._pixels[item] = handle
        return item

    def face(self, key, bounds, radius, colors, *, outlines=(), state=0):
        """Keep one surface per visible hit target. Pointer changes leave text and geometry intact."""
        x1, y1, x2, y2 = bounds
        fill = colors[min(state, len(colors)-1)]
        outline = outlines[min(state, len(outlines)-1)] if outlines else ""
        tag = f"face/{key}"
        replacing = key in self._faces
        if replacing:
            under = self.find_below(tag)
            self.delete(tag)
        # Keep switches and small buttons as single in-place hover targets.
        stretch = self._stretch and (x2-x1)*(y2-y1) >= 88_000
        item = draw_rounded_rect(self, x1, y1, x2, y2, radius, fill=fill, outline=outline,
                                 tags=tag, stretch=stretch)
        if replacing:
            if under:
                self.tag_raise(tag, under[0])
            else:
                self.tag_lower(tag)
        self._faces[key] = item, bounds, radius, colors, outlines

    def restyle(self, key, state):
        if key not in self._faces:
            return True
        item, bounds, radius, colors, outlines = self._faces[key]
        # Only oversize surfaces are split into independent corners and edges.
        if item is None:
            self.face(key, bounds, radius, colors, outlines=outlines, state=state)
            return True
        if item not in self._pixels:
            return False
        fill = colors[min(state, len(colors)-1)]
        outline = outlines[min(state, len(outlines)-1)] if outlines else ""
        x, y, right, bottom = map(round, bounds)
        w, h = right-x, bottom-y
        self.stamp(x, y, art.round_rect, w, h, max(0, min(round(radius), w//2, h//2)),
                   fill, outline, int(bool(outline)), item=item)
        return True

    def delete(self, *tags):
        if "all" in tags:
            super().delete(*tags)
            self._pixels.clear()
            self._faces.clear()
        elif self._pixels:
            removed = (tags if all(isinstance(tag, int) for tag in tags) else
                       [index for tag in tags for index in self.find_withtag(tag)])
            super().delete(*tags)
            for index in removed:
                self._pixels.pop(index, None)
        else:
            super().delete(*tags)

    def destroy(self):
        super().destroy()
        self._pixels.clear()
        self._faces.clear()
        self._art = None


def _release_art(event):
    if isinstance(event.widget, tk.Tk):
        event.widget._art_pool.clear()


def draw_rounded_rect(canvas, x1, y1, x2, y2, r, *, fill="", outline="", width=1, tags=(), stretch=False):
    x, y = round(x1), round(y1)
    w, h = round(x2)-x, round(y2)-y
    if w < 1 or h < 1:
        return None
    stroke = max(1, round(width)) if outline else 0
    radius = max(0, min(round(r), w//2, h//2))
    small = w*h < 20_000 if stretch else w*h < 88_000 or (h < 224 and w*h <= 360_000)
    if small or not radius or min(w, h) <= 2*radius:
        return canvas.stamp(x, y, art.round_rect, w, h, radius, fill, outline, stroke, tags=tags)
    # Large, resizable panels only need four rasterized corners. No full-window
    # bitmap allocation during a resize and no half-pixel edges along the sides.
    _panel_parts(canvas, x, y, w, h, radius, stroke, fill, outline, tags)
    return None


def _panel_parts(canvas, x, y, w, h, radius, stroke, fill, outline, tags, reuse=()):
    right, bottom = x+w, y+h
    rects = []
    if fill:
        rects.append((x, y+radius, right, bottom-radius))
        rects.append((x+radius, y, right-radius, y+radius))
        rects.append((x+radius, bottom-radius, right-radius, bottom))
    filled = len(rects)
    if stroke:
        for a, b in ((x, x+stroke), (right-stroke, right)):
            rects.append((a, y+radius, b, bottom-radius))
        for a, b in ((y, y+stroke), (bottom-stroke, bottom)):
            rects.append((x+radius, a, right-radius, b))
    corners = ((x, y), (right-radius, y), (x, bottom-radius), (right-radius, bottom-radius))
    if reuse:
        for item, bounds in zip(reuse, (*rects, *corners), strict=True):
            canvas.coords(item, *bounds)
        return reuse
    items = [canvas.create_rectangle(*bounds, fill=fill if i < filled else outline, width=0, tags=tags)
             for i, bounds in enumerate(rects)]
    for corner, (a, b) in enumerate(corners):
        items.append(canvas.stamp(a, b, art.corner, radius, stroke, fill, outline, corner, tags=tags))
    return items


def draw_dot(canvas, x, y, radius, color, *, outline="", width=1, tags=(), item=None):
    # Keep the same diameter when a thumb moves by a fractional logical pixel.
    d = max(2, round(2*radius))
    return canvas.stamp(x-d/2, y-d/2, art.round_rect, d, d, d//2, color, outline,
                        max(1, round(width)) if outline else 0, tags=tags, item=item)


def stroke_icon(canvas, style, x, y, edge, ink, *, tags=(), item=None):
    return canvas.stamp(x, y, art.icon, style, max(8, round(edge)), ink, tags=tags, item=item)


def draw_history(canvas, points, x1, y1, x2, y2, palette, *, total=0, muted=False, small=False):
    """Samples are evenly spaced by round. Missing responses are gaps, never zero latency."""
    if not points or x2 <= x1 or y2 <= y1:
        return ()
    s = round(max(1.0, canvas.winfo_fpixels("1i") / 96), 3)
    ink = palette["subtle"] if muted else palette["chart"]
    fail = palette["subtle"] if muted else palette["danger"]
    peak = max(1, total or max((p.value or 0 for p in points), default=0))
    step = (x2 - x1) / max(1, len(points) - 1)
    pad = round((3 if small else 5)*s)
    canvas.stamp(x1-pad, y1-pad, art.sparkline, max(1, round(x2-x1))+2*pad, max(1, round(y2-y1))+2*pad,
                 tuple(p.value for p in points), s, peak, total, small, ink, ink if muted else palette["warn"], fail)
    return tuple(((x1 + step*i if len(points) > 1 else (x1+x2)/2), y2-(y2-y1)*(p.value or 0)/peak)
                 for i, p in enumerate(points))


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


class RoundPanel(SoftCanvas):
    """Native child widgets live inside the radius; no bitmap text or copied backgrounds."""

    def __init__(self, parent, radius=12, **kwargs):
        super().__init__(parent, width=1, height=1, bd=0, highlightthickness=0, **kwargs)
        self._radius = radius
        self._panel_scale = max(1., self.winfo_fpixels("1i") / 96)
        self._panel_style = None
        self._panel_key = None
        self._panel_focus = False
        self._panel_id = None
        self._parts = ()
        self.bind("<Configure>", self._redraw_panel)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)

    def configure(self, cnf=None, **kw):
        result = super().configure(cnf, **kw)
        # Tk resets a Canvas's geometry request to its width/height options
        # even on a cursor, focus or background change. Re-run its existing
        # pack layout at idle to avoid allocating a 1x1 control.
        if kw or isinstance(cnf, dict) and cnf:
            children = self.pack_slaves()
            if children:
                children[0].pack_configure()
        return result

    config = configure

    def _focus_in(self, _):
        self._panel_focus = True
        self._redraw_panel()

    def _focus_out(self, _):
        self._panel_focus = False
        self._redraw_panel()

    def panel(self, fill, border="", *, outside=None, focus=""):
        if not outside:
            try:
                outside = self.master.cget("bg")
            except tk.TclError:
                outside = fill
        style = fill, border, outside, focus
        if self._panel_style == style:
            return
        if not self._panel_style or outside != self._panel_style[2]:
            self.configure(bg=outside)
        self._panel_style = style
        self._redraw_panel()

    def _redraw_panel(self, event=None):
        if not self._panel_style:
            return
        w, h = (event.width, event.height) if event else (self.winfo_width(), self.winfo_height())
        fill, edge, outside, focus = self._panel_style
        focused = bool(self._panel_focus and focus)
        outline = focus if focused else edge
        radius = min(w//2, h//2, round(self._radius*self._panel_scale))
        key = w, h, fill, outline, focused, radius
        if self._panel_key == key or w < 3 or h < 3:
            return
        previous, self._panel_key = self._panel_key, key
        border = 2 if focused else int(bool(outline))
        # Wide, shallow form cards resize on every drag. Keep only their
        # corners as images, even when their height is below 224 pixels.
        if self._stretch and w*h >= 20_000 and 0 < 2*radius < min(w, h):
            if not self._parts or previous[2:] != key[2:]:
                self.delete("all")
                self._parts = ()
                self._panel_id = None
            self._parts = _panel_parts(self, 0, 0, w, h, radius, border, fill, outline, (), self._parts)
            return
        self._parts = ()
        if w*h < 88_000 or self._stretch:
            if self._panel_id is None:
                self.delete("all")
            self._panel_id = self.stamp(0, 0, art.round_rect, w, h, radius, fill, outline, border,
                                        item=self._panel_id)
        else:
            self.delete("all")
            self._panel_id = None
            draw_rounded_rect(self, 0, 0, w, h, radius, fill=fill, outline=outline, width=border)


def ease(t):
    """Fast response, a soft stop and no overshoot on a delayed Windows event loop."""
    return 1 - (1 - min(1., max(0., t)))**3


class Motion:
    """One finite transition per widget, re-targetable from its last displayed frame."""

    def _init_motion(self, value=None):
        self._animation_enabled = system_animations_enabled()
        self._animation_job = None
        self._animating = False
        self._current = self._goal = value
        self.bind("<Unmap>", self._stop_animation, add="+")

    def set_animation_enabled(self, enabled):
        self._animation_enabled = bool(enabled)
        if not enabled and self._animating:
            self._stop_animation()

    def _cancel_job(self):
        if self._animation_job is not None:
            try:
                self.after_cancel(self._animation_job)
            except tk.TclError:
                pass
            self._animation_job = None
        self._animating = False

    def _stop_animation(self, _=None):
        self._cancel_job()
        if self._goal is not None:
            self._current = self._goal
            self._frame(self._current)

    def _to(self, goal, animate=True, duration=.155):
        if self._goal == goal and self._animating and animate:
            return
        self._cancel_job()
        self._goal = goal
        if not (animate and self._animation_enabled and self._current is not None
                and self._current != goal and self.winfo_viewable()):
            self._current = goal
            self._frame(goal)
            return
        self._animating = True
        self._origin, self._started, self._duration = self._current, _clock(), duration
        self._tick()

    def _tick(self):
        self._animation_job = None
        if not self._animating:
            return
        start = _clock()
        t = (start-self._started) / self._duration
        if t >= 1. or not self.winfo_viewable():
            self._stop_animation()
            return
        progress = ease(t)
        if isinstance(self._origin, tuple):
            self._current = tuple(mix_color(a, b, progress) for a, b in zip(self._origin, self._goal, strict=True))
        else:
            self._current = self._origin + (self._goal - self._origin)*progress
        self._frame(self._current)
        if self._animating:
            self._animation_job = self.after(max(1, round(15 - (_clock()-start)*1000)), self._tick)

    def destroy(self):
        self._cancel_job()
        self._animation_enabled = False
        super().destroy()


class PillButton(Motion, RoundPanel):
    """Native text and hit area with a soft, short press transition."""

    def __init__(self, master, text="", command=None, variant="tonal", font=FONT_SM, padx=14, pady=6):
        super().__init__(master, radius=11, cursor="hand2")
        self._variant, self._command = variant, command
        self._disabled = self._hovered = self._pressed = False
        self._palette = THEMES["dark"]
        self.label = tk.Label(self, text=text, font=font, bd=0, padx=0, pady=0, cursor="hand2")
        self._button_inset = padx + 2
        self.label.pack(padx=self._button_inset, pady=pady+2, expand=True)
        self._init_motion()
        for widget in (self, self.label):
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
            widget.bind("<ButtonPress-1>", self._on_press)
            widget.bind("<ButtonRelease-1>", self._on_click)
        _activation_keys(self, self._on_click)

    def _on_press(self, _=None):
        if not self._disabled:
            self._pressed = True
            self._refresh(False)

    def _on_enter(self, _=None):
        if not self._disabled:
            self._hovered = True
            self._refresh(True)

    def _on_leave(self, event=None):
        if event is not None and _inside_parent(self, event):
            return
        self._hovered = self._pressed = False
        self._refresh(True)

    def _on_click(self, _=None):
        self._pressed = False
        self._refresh(True)
        if not self._disabled and self._command and _release_inside(self, _):
            self._command()

    def content_width(self):
        """Width including padding even before Tk has packed a new caption."""
        return self.label.winfo_reqwidth() + 2 * self._button_inset

    def set_text(self, text):
        if self.label.cget("text") != text:
            self.label.configure(text=text)

    def set_variant(self, variant):
        if variant != self._variant:
            self._variant = variant
            self._refresh(False)

    def configure(self, cnf=None, **kw):
        if cnf:
            kw.update(cnf)
        if "text" in kw:
            self.set_text(kw.pop("text"))
        if "state" in kw:
            self._disabled = kw.pop("state") == "disabled"
            if self._disabled:
                self._hovered = self._pressed = False
            cursor = "" if self._disabled else "hand2"
            super().configure(cursor=cursor, takefocus=not self._disabled)
            self.label.configure(cursor=cursor)
            self._refresh(False)
        if "command" in kw:
            self._command = kw.pop("command")
        if kw:
            super().configure(**kw)

    config = configure

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh(False)

    def _refresh(self, animate):
        p = self._palette
        if self._disabled:
            bg, fg = mix_color(p["card"],p["card_alt"],.48), p["subtle"]
        elif self._variant == "primary":
            bg, fg = p["primary_hover" if self._hovered else "primary"], p["primary_fg"]
        elif self._variant == "active_tonal":
            bg, fg = p["primary_container"], p["on_primary_container"]
            if self._hovered:
                bg = mix_color(bg, fg, .07)
        elif self._variant == "danger":
            bg, fg = p["danger_bg"], p["danger"]
        elif self._variant == "ghost":
            bg, fg = p["card_hover" if self._hovered else "card"], p["text" if self._hovered else "muted"]
        else:
            bg, fg = p["card_hover" if self._hovered else "card_alt"], p["text"]
        if self._pressed and not self._disabled:
            bg = mix_color(bg, fg, .11)
        self._to((bg, fg), animate, .125)

    def _frame(self, colors):
        bg, fg = colors
        self.panel(bg, self._palette["border"] if self._variant == "outline" else "",
                   focus=self._palette["active_border"])
        self.label.configure(bg=bg, fg=fg)

    def destroy(self):
        super().destroy()
        self._command = self.label = None


def _inside_parent(widget, event):
    """Crossing a child label should not interrupt a press or restart a hover."""
    if not hasattr(event, "x_root"):
        return False
    return (0 <= event.x_root-widget.winfo_rootx() < widget.winfo_width()
            and 0 <= event.y_root-widget.winfo_rooty() < widget.winfo_height())


class ToggleSwitch(Motion, SoftCanvas):
    """Single live thumb. A rejected write never travels to the proposed state."""

    def __init__(self, master, variable: tk.BooleanVar, command=None, scale=1.0):
        w, h = max(38, round(42 * scale)), max(22, round(24 * scale))
        super().__init__(master, width=w, height=h, bd=0, highlightthickness=0, cursor="hand2")
        self._sw_w, self._sw_h = w, h
        self._var, self._command = variable, command
        self._palette = THEMES["dark"]
        self._bg_key = "card"
        self._enabled = True
        self._editing = self._focused = False
        self._track = self._thumb = None
        self._init_motion(float(variable.get()))
        self.bind("<ButtonRelease-1>", self._toggle)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        _activation_keys(self, self._toggle)
        self._trace_token = self._var.trace_add("write", self._on_variable)

    def _focus_in(self, _):
        self._focused = True
        self._frame(self._current)

    def _focus_out(self, _):
        self._focused = False
        self._frame(self._current)

    def _on_variable(self, *_):
        if not self._editing:
            self._to(float(self._var.get()), False)

    def destroy(self):
        if self._trace_token is not None:
            try:
                self._var.trace_remove("write", self._trace_token)
            except tk.TclError:
                pass
            self._trace_token = None
        self._enabled = False
        super().destroy()
        self._command = self._var = None

    def set_bg_key(self, key):
        self._bg_key = key

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if enabled != self._enabled:
            self._enabled = enabled
            self.configure(cursor="hand2" if enabled else "arrow", takefocus=enabled)
            self._to(float(self._var.get()), False)

    def _toggle(self, _=None):
        if not self._enabled or not _release_inside(self, _):
            return
        old = bool(self._var.get())
        self._cancel_job()
        self._editing = True
        try:
            self._var.set(not old)
            if self._command:
                self._command()
        finally:
            self._editing = False
            if self._var is not None:
                target = bool(self._var.get())
                self._to(float(target), self._enabled and target != old, .18)

    def apply_theme(self, palette):
        self._palette = palette
        self.configure(bg=palette.get(self._bg_key, palette["card"]))
        self._to(float(self._var.get()), False)

    def _frame(self, value):
        p = self._palette
        w, h = self._sw_w, self._sw_h
        tone = mix_color(p["switch_off"], p["switch_on"], value) if self._enabled else p["border"]
        edge = p["active_border"] if self._focused else ""
        self._track = self.stamp(1, 1, art.round_rect, w-2, h-2, (h-2)//2, tone, edge, 2 if edge else 0,
                                 item=self._track)
        pad = max(3, round(h * .13))
        self._thumb = draw_dot(self, h/2+(w-h)*value, h/2, h/2-pad,
                               p["switch_thumb"] if self._enabled else p["muted"], item=self._thumb)


class SegmentedControl(Motion, SoftCanvas):
    """A single native-text segmented control with a sliding selected surface."""

    def __init__(self, master, options, value="", command=None, bg_key="card", allow_reselect=False):
        super().__init__(master, bd=0, highlightthickness=0, takefocus=True, cursor="hand2")
        self._items = dict(options)
        self._keys = tuple(self._items)
        self._value = value
        self._command = command
        self._allow_reselect = allow_reselect
        self._bg_key = bg_key
        self._option_padding = None
        self._layout_job = self._pending_width = None
        self._hover = self._pressed = None
        self._focused = False
        self._palette = THEMES["dark"]
        self._metrics = []
        self._labels = []
        self._tray = self._slider = None
        self._dpi = max(1., self.winfo_fpixels("1i") / 96)
        self._inset = round(4*self._dpi)
        self._init_motion(self._index())
        self._layout()
        self.bind("<Configure>", self._queue_layout)
        self.bind("<Left>", lambda _: self._move(-1))
        self.bind("<Right>", lambda _: self._move(1))
        self.bind("<Return>", lambda _: self._select(self._value))
        self.bind("<space>", lambda _: self._select(self._value))
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._over)
        self.bind("<Leave>", self._leave)
        self.bind("<FocusIn>", self._focus)
        self.bind("<FocusOut>", self._blur)

    def _index(self):
        return float(self._keys.index(self._value)) if self._value in self._keys else -1.

    def _queue_layout(self, event):
        width = int(event.width)
        if width == self._pending_width or (width == self._actual and self._layout_job is None):
            return
        self._pending_width = width
        if self._layout_job is None:
            self._layout_job = self.after_idle(self._flush_layout)

    def _flush_layout(self):
        self._layout_job = None
        width, self._pending_width = self._pending_width, None
        if width and width != self._actual:
            self._layout(width)

    def _layout(self, width=None):
        if width is None:
            bold = (FONT_FAMILY, 9, "bold")
            padding = self._option_padding if self._option_padding is not None else round(12*self._dpi)
            self._widths = tuple(int(self.tk.call("font", "measure", bold, title)) + 2*padding
                                 for title in self._items.values())
            self._height = int(self.tk.call("font", "metrics", bold, "-linespace")) + round(18*self._dpi)
            desired = sum(self._widths) + 2*self._inset
            self.configure(width=desired, height=self._height)
            width = self.winfo_width() if self.winfo_width() > 2 else desired
        if width <= 2*self._inset:
            return
        x, self._metrics = self._inset, []
        factor = (width-2*self._inset)/max(1, sum(self._widths))
        for size in self._widths:
            cell = size*factor
            self._metrics.append((round(x), max(1, round(x+cell)-round(x))))
            x += cell
        self._actual = width
        self._draw()

    def _draw(self):
        p = self._palette
        try:
            bg = self.master.cget("bg")
        except tk.TclError:
            bg = p[self._bg_key]
        if self.cget("bg") != bg:
            self.configure(bg=bg)
        radius = min(round(11*self._dpi), self._height//2)
        edge = p["active_border"] if self._focused else ""
        self._tray = self.stamp(0, 0, art.round_rect, self._actual, self._height, radius, p["card_alt"],
                                edge, int(bool(edge)), item=self._tray)
        self._frame(self._current)
        for i, (key, (left, width)) in enumerate(zip(self._keys, self._metrics, strict=True)):
            font = (FONT_FAMILY, 9, "bold") if key == self._value else FONT_SM
            title = fit_text(lambda t: int(self.tk.call("font", "measure", font, t)), self._items[key], width-2)
            if i >= len(self._labels):
                self._labels.append(self.create_text(left+width/2, self._height/2,
                                                     font=font, fill=self._ink(key), text=title))
            else:
                item = self._labels[i]
                self.coords(item, left+width/2, self._height/2)
                self.itemconfigure(item, font=font, fill=self._ink(key), text=title)

    def _ink(self, key):
        return self._palette["text" if key in (self._value, self._hover) else "muted"]

    def _frame(self, position):
        if not self._metrics or position < 0:
            if self._slider is not None:
                self.delete(self._slider)
                self._slider = None
            return
        index = min(int(position), len(self._metrics)-1)
        start, end = self._metrics[index], self._metrics[min(index+1, len(self._metrics)-1)]
        left, w = (round(a+(b-a)*(position-index)) for a, b in zip(start, end, strict=True))
        p = self._palette
        face = p["card"] if p["name"] == "light" else "#3c4961"
        first = self._slider is None
        dy = round(3*self._dpi)
        self._slider = self.stamp(left, dy, art.round_rect, w, self._height-2*dy, round(8*self._dpi),
                                  face, "", 0, item=self._slider)
        if first and self._labels:
            self.tag_lower(self._slider, self._labels[0])

    def _at(self, x):
        return next((k for k, (left, w) in zip(self._keys, self._metrics) if left <= x < left+w), None)

    def _press(self, event):
        self._pressed = self._at(event.x)

    def _release(self, event):
        key, self._pressed = self._pressed, None
        if key is not None and self._at(event.x) == key and _release_inside(self, event):
            self._select(key)

    def _over(self, event):
        self._set_hover(self._at(event.x))

    def _leave(self, _):
        self._set_hover(None)

    def _set_hover(self, val):
        if val != self._hover:
            self._hover = val
            for key, item in zip(self._keys, self._labels):
                self.itemconfigure(item, fill=self._ink(key))

    def _focus(self, _):
        self._focused = True
        self._draw()

    def _blur(self, _):
        self._focused = False
        self._draw()

    def set_padding(self, width):
        if self._option_padding != width:
            self._option_padding = width
            self._layout()

    def set_labels(self, labels):
        if self._items != labels:
            self._items.update({k: labels[k] for k in self._keys})
            self._layout()

    def _move(self, direction):
        if self._keys:
            index = self._keys.index(self._value) if self._value in self._keys else (-1 if direction > 0 else 0)
            self._select(self._keys[(index + direction) % len(self._keys)])
        return "break"

    def _select(self, val):
        if val in self._items and (val != self._value or self._allow_reselect):
            self.set(val)
            if self._command:
                self._command(val)
        return "break"

    def get(self):
        return self._value

    def set(self, val):
        if val == self._value:
            return
        self._value = val
        target = self._index()
        self._to(target, target >= 0 and self._current >= 0)
        self._draw()

    def apply_theme(self, palette):
        self._palette = palette
        self._cancel_job()
        self._current = self._goal = self._index()
        self._draw()

    def destroy(self):
        if self._layout_job is not None:
            self.after_cancel(self._layout_job)
            self._layout_job = None
        super().destroy()
        self._command = None


class FilterChip(Motion, RoundPanel):
    """A check and color change without shifting neighboring chips."""

    def __init__(self, master, key, command=None):
        super().__init__(master, radius=24, cursor="hand2")
        self.key = key
        self._selected = self._hovered = False
        self._command = command
        self._palette = THEMES["dark"]
        self._enabled = True
        self.label = tk.Label(self, text=key, font=FONT_SM, bd=0, padx=0, pady=0, cursor="hand2")
        self._strong = (FONT_FAMILY, 9, "bold")
        self._measure_label()
        self._init_motion()
        self._label()
        for w in (self, self.label):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonRelease-1>", self._on_click)
        _activation_keys(self, self._on_click)
        self._refresh(False)

    def _measure_label(self):
        self._widths = [int(self.tk.call("font", "measure", f, text))
                        for f, text in ((FONT_SM, self.key), (self._strong, "✓ " + self.key))]

    def set_text(self, key):
        if self.key != key:
            self.key = key
            self._measure_label()
            self._label()

    def _label(self):
        diff = max(self._widths) - self._widths[self._selected]
        self.label.configure(text="✓ "+self.key if self._selected else self.key,
                             font=self._strong if self._selected else FONT_SM)
        self.label.pack(padx=(9+diff//2, 9+diff-diff//2), pady=6)

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        if not self._enabled:
            self._hovered = False
        cursor = "hand2" if self._enabled else "arrow"
        self.configure(cursor=cursor, takefocus=self._enabled)
        self.label.configure(cursor=cursor)
        self._refresh(False)

    def destroy(self):
        self._enabled = False
        super().destroy()
        self._command = self.label = None

    def _on_enter(self, _=None):
        if self._enabled:
            self._hovered = True
            self._refresh(True)

    def _on_leave(self, event=None):
        if event is None or not _inside_parent(self, event):
            self._hovered = False
            self._refresh(True)

    def _on_click(self, _=None):
        if self._enabled and self._command and _release_inside(self, _):
            self._command(self.key)

    def set_selected(self, selected: bool):
        if bool(selected) != self._selected:
            self._selected = bool(selected)
            self._label()
            self._refresh(True)

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh(False)

    def _refresh(self, animate):
        p = self._palette
        if not self._enabled:
            bg = p["card_alt"]
        elif self._selected:
            bg = p["primary_container"]
        else:
            bg = p["card_hover"] if self._hovered else p["card_alt"]
        self._to((bg,), animate, .14)

    def _frame(self, colors):
        p, bg = self._palette, colors[0]
        fg = p["on_primary_container" if self._selected else "text" if self._hovered else "muted"]
        self.panel(bg, p["active_border"] if self._selected and self._enabled else "",
                   focus=p["active_border"])
        self.label.configure(bg=bg, fg=fg if self._enabled else p["subtle"])


class NavRailItem(Motion, tk.Frame):
    """Rounded sidebar button with static text during state transitions."""

    def __init__(self, master, icon_text, label_text, command=None):
        super().__init__(master, bd=0, cursor="hand2")
        self._selected = self._hovered = self._focused = False
        self._command = command
        self._palette = THEMES["dark"]
        self._init_motion()
        self.pill = RoundPanel(self, radius=15, cursor="hand2")
        self.pill.pack(fill="x", padx=10, pady=2)
        self._glyph = icon_text
        self._edge = round(max(1, self.winfo_fpixels("1i") / 96) * 19)
        self.icon_lbl = SoftCanvas(self.pill, bd=0, highlightthickness=0, width=self._edge,
                                   height=self._edge, cursor="hand2")
        self.icon_lbl.pack(side="left", padx=(14, 0), pady=10)
        self._icon = None
        self.text_lbl = tk.Label(self.pill, text=label_text, font=FONT, anchor="w", cursor="hand2", bd=0)
        self.text_lbl.pack(side="left", padx=(10, 7), fill="x", expand=True, pady=8)
        for w in (self, self.pill, self.icon_lbl, self.text_lbl):
            w.bind("<Enter>", self._on_enter)
            w.bind("<Leave>", self._on_leave)
            w.bind("<ButtonRelease-1>", self._on_click)
        _activation_keys(self, self._on_click)
        self.bind("<FocusIn>", self._focus)
        self.bind("<FocusOut>", self._blur)
        self._refresh(False)

    def destroy(self):
        super().destroy()
        self._command = self.pill = self.icon_lbl = self.text_lbl = None

    def _focus(self, _):
        self._focused = True
        self._frame(self._current)

    def _blur(self, _):
        self._focused = False
        self._frame(self._current)

    def _on_enter(self, _=None):
        if not self._hovered:
            self._hovered = True
            self._refresh(True)

    def _on_leave(self, event=None):
        if event is None or not _inside_parent(self, event):
            self._hovered = False
            self._refresh(True)

    def _on_click(self, _=None):
        if self._command and _release_inside(self, _):
            self._command()

    def set_selected(self, selected: bool):
        if selected != self._selected:
            self._selected = bool(selected)
            self._refresh(True)

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh(False)

    def _refresh(self, animate):
        p = self._palette
        super().configure(bg=p["rail"])
        bg = p["primary_container"] if self._selected else (p["card_hover"] if self._hovered else p["rail"])
        fg = p["on_primary_container"] if self._selected else p["text"] if self._hovered else p["muted"]
        self.text_lbl.configure(fg=fg, font=FONT_BOLD if self._selected else FONT)
        self._icon = stroke_icon(self.icon_lbl, self._glyph, 0, 0, self._edge,
                                 p["chart"] if self._selected else fg, item=self._icon)
        self._to((bg,), animate, .16)

    def _frame(self, colors):
        bg, p = colors[0], self._palette
        self.pill.panel(bg if bg != p["rail"] or self._focused else "",
                        p["active_border"] if self._focused else "", outside=p["rail"])
        self.icon_lbl.configure(bg=bg)
        self.text_lbl.configure(bg=bg)


class CardFrame(RoundPanel):
    """A grouped native form with antialiased outer corners."""

    _stretch = True

    def __init__(self, master, padx=14, pady=12):
        super().__init__(master, radius=17)
        self.body = tk.Frame(self, bd=0)
        self.body.pack(fill="both", expand=True, padx=padx+1, pady=pady+1)
        self._palette = THEMES["dark"]

    def apply_theme(self, palette):
        self._palette = palette
        self.panel(palette["card"], palette["border"], outside=palette["bg"])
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


class PaintSurface(SoftCanvas):
    """Coalesce layout changes. Repaint only visible widgets with new content."""

    _resize_delay = 32

    def __init__(self, master, height, **kwargs):
        self.scale = max(1, master.winfo_fpixels("1i") / 96)
        super().__init__(master, width=1, height=round(height * self.scale), bd=0,
                         highlightthickness=0, **kwargs)
        self._palette = THEMES["dark"]
        self._scheduled = None
        self._painted_size = None
        self._paint_dirty = True
        self._measures = {}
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

    def _size_key(self, width, height):
        return width, height

    def _resized(self, event):
        if self._size_key(event.width, event.height) != self._painted_size:
            self._queue_paint(self._resize_delay)

    def _schedule_paint(self, _event=None):
        self._paint_dirty = True
        self._queue_paint(0)

    def _queue_paint(self, delay):
        if self._scheduled is None and self.winfo_ismapped():
            self._scheduled = self.after(delay, self._flush_paint) if delay else self.after_idle(self._flush_paint)

    def _flush_paint(self):
        self._scheduled = None
        if self.winfo_ismapped():
            width, height = self.winfo_width(), self.winfo_height()
            size = self._size_key(width, height)
            if self._paint_dirty or size != self._painted_size:
                self._paint_dirty = False
                self.paint(width, height)
                self._painted_size = size

    def destroy(self):
        self._stop_pending()
        super().destroy()

    def measure(self, text, font):
        # Repeated labels dominate the cost of a hover or style repaint.
        key = text, font, self.scale
        if key not in self._measures:
            if len(self._measures) >= 512:
                self._measures.clear()
            self._measures[key] = int(self.tk.call("font", "measure", font, text))
        return self._measures[key]

    def label(self, x, y, text, width, font, color, *, anchor="w", tail=False, **kwargs):
        value = fit_text(lambda part: self.measure(part, font), text, width, tail=tail)
        if value:
            self.create_text(x, y, anchor=anchor, text=value, fill=color, font=font, **kwargs)
        return self.measure(value, font)


def accent_for(slot, palette):
    colors = RouteStatusCard.ACCENTS
    return colors.get(slot, colors["other"])[palette["name"] == "dark"]


def service_icon_ink(slot, palette):
    # The ChatGPT silhouette follows the theme's text contrast, independently of the route tint.
    return palette["text"] if slot == "codex" else accent_for(slot, palette)


class RouteStatusCard(Motion, PaintSurface):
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
        self._selected = self._hover = self._focused = False
        self._compact = self._dense = False
        self._status = "待连接"
        self._status_color = "gray"
        self._node = "等待同步"
        self._delay = "—"
        self._badges = ()
        self._series = None
        self._surface = None
        self._init_motion(self._tones())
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

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self._to(self._tones(), False)

    def _tones(self):
        p = self._palette
        base = "active_card" if self._selected else "card_hover" if self._hover else "input_bg"
        edge = "active_border" if self._selected or self._focused or self._hover else "border"
        return p[base], p[edge]

    def _line_width(self):
        return max(1, round(self.scale*(2 if self._selected or self._focused else 1)))

    def _frame(self, tones):
        if self._surface:
            item, w, h = self._surface
            if item is None:
                self._schedule_paint()
            else:
                self.stamp(2, 2, art.round_rect, w, h, min(round(15*self.scale), w//2, h//2),
                           *tones, self._line_width(), item=item)

    def _focus(self, _=None):
        self._focused = True
        self._to(self._tones(), False)

    def _blur(self, _=None):
        self._focused = False
        self._to(self._tones(), False)

    def _enter(self, _=None):
        self._hover = True
        self._to(self._tones(), True, .125)

    def _leave(self, _=None):
        self._hover = False
        self._to(self._tones(), True, .14)

    def set_compact(self, compact, *, dense=False):
        if (self._compact, self._dense) == (compact, dense):
            return
        self._compact, self._dense = compact, dense
        height = (34 if compact else 68) if dense else (46 if compact else 97)
        self.configure(height=round(height * self.scale))
        self._schedule_paint()

    def set_series(self, series):
        if series != self._series:
            self._series = series
            self._schedule_paint()

    def set_state(self, *, status, status_color="gray", node="", delay="—", badges=(), selected=False):
        state = (status or "未知", status_color, node or "未绑定", delay or "—", tuple(badges), bool(selected))
        if state == (self._status, self._status_color, self._node, self._delay, self._badges, self._selected):
            return
        selection_changed = self._selected != state[-1]
        self._status, self._status_color, self._node, self._delay, self._badges, self._selected = state
        if selection_changed:
            self._to(self._tones(), True, .16)
        self._schedule_paint()

    def paint(self, width, height):
        self.delete("all")
        self._surface = None
        p, s = self._palette, self.scale
        if width < 20*s or height < 14*s:
            return
        bg, border = self._current
        panel = draw_rounded_rect(self, 2, 2, width-2, height-2, 15*s, fill=bg, outline=border,
                                  width=self._line_width())
        self._surface = panel, width-4, height-4
        accent = self.ACCENTS.get(self.route_key, self.ACCENTS["other"])[p["name"] == "dark"]
        status_ink = p["status_inks"].get(self._status_color, p["muted"])
        narrow = width < 202*s and not self._compact
        pad = round((10 if narrow else 13)*s)
        left, right = pad, width-pad
        cy = height / 2 if self._compact else (15 if self._dense else 21)*s
        small = (FONT_FAMILY, 8)
        strong = (FONT_FAMILY, 8, "bold")
        title_font = (FONT_FAMILY, 9, "bold") if narrow else FONT_BOLD
        title = self.title
        space = right-left
        state_width = self.measure(self._status, strong)
        if self.route_key == "google" and self.measure(title, title_font)+state_width+47*s > space:
            title = "反重力"
        title_width = self.measure(title, title_font)
        needed = title_width+state_width
        title_x = left
        if self._compact or needed+35*s <= space:
            draw_rounded_rect(self, left, cy-11*s, left+22*s, cy+11*s, 6*s,
                              fill=mix_color(p["input_bg"], accent, .12), outline="")
            stroke_icon(self, self.route_key, left+3*s, cy-8*s, 16*s, service_icon_ink(self.route_key, p))
            title_x += 29*s
        elif needed+26*s <= space:
            stroke_icon(self, self.route_key, left, cy-7*s, 14*s, service_icon_ink(self.route_key, p))
            title_x += 20*s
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
        show_dot = needed+18*s <= right-title_x
        gap = (18 if show_dot else 6)*s
        status_w = min(state_width, max(0, right-title_x-gap-min(36*s, title_width)))
        self.label(title_x, cy, title, right-status_w-title_x-gap, title_font, p["text"])
        self.label(right, cy, self._status, status_w, strong, status_ink, anchor="e")
        if show_dot:
            draw_dot(self, right-status_w-8*s, cy, 3*s, status_ink)
        y = height - (14 if self._dense else 21)*s
        node_y = (34 if self._dense else 47)*s
        if self.route_key == "other" and self._status == "待应用" and "\n" in self._node:
            # The controller's route and the pending choice have separate lines.
            # This state has neither a relevant delay nor a current history.
            current, target = self._node.split("\n", 1)
            self.label(left, node_y, current, right-left-2, FONT_SM, p["text"], tail=True)
            self.label(left, y, target, right-left-2, FONT_SM, status_ink, tail=True)
            return
        node = self._node.replace("\n", "   /   ")
        self.label(left, node_y, node, right-left-2, FONT_SM, p["text"], tail=True)
        delay_font = FONT_BOLD if self._dense else (FONT_FAMILY, 11, "bold")
        delay_w = self.label(left, y, self._delay, right-left, delay_font, status_ink)
        x = left + delay_w + 8*s
        badges = tuple(str(b) for b in self._badges if b)
        if len(badges) > 1:
            priorities = ("不在候选内", "地区无节点", "未选地区", "自动暂停", "已锁定")
            badges = tuple(sorted(badges, key=lambda b: b not in priorities))
        if badges:
            tag = " · ".join(badges)
            if self.measure(tag, small) > right-x-12*s:
                tag = badges[0] + (f" +{len(badges)-1}" if len(badges) > 1 else "")
            if self.measure(tag, small) > right-x-12*s:
                tag = badges[0]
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
        # Give the content an explicit width even before the first Configure.
        # Otherwise a hidden/resized page can size itself from its own wrapping
        # labels, alternating between two layouts forever during idle processing.
        self._win_id = self.canvas.create_window(
            (0, 0), window=self.inner, anchor="nw", width=max(1, self.canvas.winfo_reqwidth()))
        self.inner.bind("<Configure>", self._sync_scrollregion)
        self._inner_size = None
        self._scrollregion_job = None
        self._last_scrollregion = None
        self._pending_width = None
        self._applied_width = None
        self._width_job = None
        self.canvas.bind("<Configure>", self._schedule_width)
        self._wheel_job = self._focus_job = None
        self._scroll_motion = system_animations_enabled()
        self.bind("<Unmap>", self._cancel_wheel, add="+")
        root = self.winfo_toplevel()
        if not getattr(root, "_scroll_wheel_bound", False):
            root._scroll_wheel_bound = True
            root.bind_all("<MouseWheel>", _dispatch_mousewheel)
            root.bind("<FocusIn>", _follow_scroll_focus, add="+")
            root.bind("<ButtonPress-1>", _interrupt_scroll, add="+")

    def protect_combobox(self, combo):
        # Intercept before the Tk class binding can change and save the selection.
        def on_wheel(event):
            self.scroll_delta(event.delta)
            return "break"
        combo.bind("<MouseWheel>", on_wheel)

    def _sync_scrollregion(self, event=None):
        # Scrolling moves the embedded window and also fires Configure.
        if event is not None:
            size = event.width, event.height
            if size == self._inner_size:
                return
            self._inner_size = size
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
        if width <= 1:
            return
        self._pending_width = width
        if self._applied_width is None:
            self._apply_width()
        elif self._width_job is None:
            self._width_job = self.after(24, self._apply_width)

    def _apply_width(self):
        self._width_job = None
        width = self._pending_width
        if width is None or width == self._applied_width:
            return
        self._applied_width = width
        self.canvas.itemconfigure(self._win_id, width=width)
        self._on_canvas_width(width)

    def destroy(self):
        self._cancel_wheel()
        for handle in (self._width_job, self._scrollregion_job, self._focus_job):
            if handle is not None:
                self.after_cancel(handle)
        self._width_job = self._scrollregion_job = self._focus_job = None
        super().destroy()

    def _on_canvas_width(self, width):
        pass

    def set_animation_enabled(self, enabled):
        self._scroll_motion = bool(enabled)
        if not enabled:
            self._cancel_wheel()

    def _cancel_wheel(self, _=None):
        if self._wheel_job is not None:
            self.after_cancel(self._wheel_job)
            self._wheel_job = None

    def _reveal_focus(self, widget):
        self._focus_job = None
        if not widget.winfo_exists() or not widget.winfo_ismapped() or str(self.tk.call('focus')) != str(widget):
            return
        if widget.winfo_height() < self.canvas.winfo_height():
            self.reveal(widget)

    def reveal(self, widget):
        """Move only as far as needed. Explicit navigation can target a whole card."""
        height = self.canvas.winfo_height()
        size = widget.winfo_height()
        if size <= 1 or height <= 1:
            return
        y = widget.winfo_rooty() - self.canvas.winfo_rooty()
        if 0 <= y and y+size <= height:
            return
        self._cancel_wheel()
        bbox = self.canvas.bbox("all")
        if not bbox or bbox[3] - bbox[1] <= height:
            return
        gap = min(10, max(0,(height-size)//2))
        delta = y-gap if y < 0 or size >= height else y+size-height+gap
        self.canvas.yview_moveto(self.canvas.yview()[0]+delta/(bbox[3]-bbox[1]))

    def scroll_delta(self, delta):
        if not self.winfo_ismapped():
            return
        bbox = self.canvas.bbox("all")
        if not bbox or (bbox[3] - bbox[1]) <= self.canvas.winfo_height():
            return
        units = wheel_units(self, delta)
        if not units:
            return
        if not self._scroll_motion:
            self.canvas.yview_scroll(units, "units")
            return
        # Accumulate quick notches, but reverse immediately. A direct jump by
        # a scrollbar, keyboard shortcut or page change always takes priority.
        first, last = self.canvas.yview()
        start = first
        if (self._wheel_job is not None and self._wheel_last == (first,last)
                and (self._wheel_target-first)*units > 0):
            start = self._wheel_target
        self._cancel_wheel()
        goal = max(0.,min(1.-(last-first),start+units*(last-first)/10))
        if abs(goal-first) < 1/(bbox[3]-bbox[1]):
            return
        self._wheel_origin, self._wheel_target = first, goal
        self._wheel_last = (first,last)
        self._wheel_start = _clock()
        self._wheel_job = self.after(8, self._wheel_frame)

    def _wheel_frame(self):
        self._wheel_job = None
        if not self.winfo_ismapped() or self.canvas.yview() != self._wheel_last:
            return
        t = min(1., (_clock()-self._wheel_start)/.105)
        offset = self._wheel_target - self._wheel_origin
        self.canvas.yview_moveto(self._wheel_origin + offset * (1-(1-t)**3))
        self._wheel_last = self.canvas.yview()
        if t < 1.:
            self._wheel_job = self.after(15, self._wheel_frame)

    def apply_theme(self, palette):
        self._palette = palette
        bg = palette.get(self._bg_key, palette["bg"])
        super().configure(bg=bg)
        self.canvas.configure(bg=bg)
        self.inner.configure(bg=bg)
        self.scrollbar.configure(style="Card.Vertical.TScrollbar" if self._bg_key == "card" else "Vertical.TScrollbar")


def _scroll_owner(widget):
    item = widget
    while item is not None:
        if isinstance(item, ScrollArea):
            return item
        item = getattr(item, "master", None)


def _interrupt_scroll(event):
    area = _scroll_owner(event.widget)
    if area is not None:
        area._cancel_wheel()


def _follow_scroll_focus(event):
    widget = event.widget
    area = _scroll_owner(widget)
    if area is None or widget in (area, area.inner, area.canvas, area.scrollbar):
        return
    if area._focus_job is not None:
        area.after_cancel(area._focus_job)
    area._focus_job = area.after_idle(area._reveal_focus, widget)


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

        self.canvas = SoftCanvas(self, bd=0, highlightthickness=0)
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

    def destroy(self):
        for token in (self._redraw_job, self._resize_job):
            if token is not None:
                self.after_cancel(token)
        self._redraw_job = self._resize_job = None
        self._on_switch = self._on_copy = self._on_stale = None
        super().destroy()

    def _scroll(self, *args):
        before = self.canvas.canvasy(0)
        self.canvas.yview(*args)
        if self.canvas.canvasy(0) == before and self._resize_job is None:
            return
        self._set_hover(-1)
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
        # Take the newest size at each frame boundary. A continuous drag
        # cannot postpone all drawing until the mouse button is released.
        if self._resize_job is None:
            self._resize_job = self.after(32, self._apply_resize)

    @staticmethod
    def _columns(width):
        return 1 if width < 480 else (2 if width < 860 else (4 if width >= 1500 else 3))

    def _apply_resize(self):
        self._resize_job = None
        self._cols = self._columns(self.canvas.winfo_width() / max(1, getattr(self, "_scale", 1)))
        self._schedule_redraw()

    def _schedule_redraw(self):
        if self._redraw_job is None:
            self._redraw_job = self.after_idle(self._redraw)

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

    def reveal(self, name):
        """Scroll this exact node into view without invoking the switch callback."""
        index = next((i for i, row in enumerate(self._items) if row[0] == name), None)
        if index is None:
            return False
        width, height, margin, _, _, card_h, stride, cols, _, total = self._geometry()
        self._pressed_key = (None, None)
        self._menu_node = None
        self.canvas.configure(scrollregion=(0, 0, width, max(height, total)))
        center = margin + (index // cols) * stride + card_h / 2
        self._scroll("moveto", max(0, center - height / 2) / max(height, total))
        return True

    def set_items(self, items, *, context=None):
        changed_context = context != self._item_context
        if changed_context:
            self._item_context = context
            self._drawn_items = ()
            self._menu_node = None
            self._set_hover(-1)
            self.canvas.yview_moveto(0)
        titles = getattr(self, 'sources', {})
        changed_titles = titles != getattr(self, '_source_titles', {})
        if changed_titles:
            self._source_titles = dict(titles)
            self._drawn_items = ()
        if changed_context or changed_titles or items != self._items:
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
        self._drawn_items = ()
        self._schedule_redraw()

    def _fit_title(self, text, width):
        return fit_text(self._measure_title, text, width, tail=True)

    @staticmethod
    def row_metrics(scale):
        scale = max(1, scale)
        return round(5 * scale), round(7 * scale), round(64 * scale)

    def _geometry(self):
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        # A real short viewport must be able to scroll to its last row.
        # Only use fallback dimensions before Tk has allocated the canvas.
        width = width if width > 1 else 320
        height = height if height > 1 else 120
        margin, gap, card_h = self.row_metrics(self._scale)
        stride = card_h + gap
        cols = self._columns(width / max(1, self._scale))
        card_w = max(1, (width - margin * 2 - gap * (cols - 1)) / cols)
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

    def _set_hover(self, index):
        if index == self._hover:
            return
        previous, self._hover = self._hover, index
        self.canvas.configure(cursor="hand2" if index >= 0 else "")
        if not self.canvas.restyle(previous, 0) or not self.canvas.restyle(index, 1):
            self._drawn_items = ()
            self._schedule_redraw()

    def _on_motion(self, event):
        index = self._index_at(event)
        self._set_hover(index if index is not None else -1)

    def _on_leave(self, _=None):
        self._set_hover(-1)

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
        self._redraw_job = None
        # Keep resize-only events coalesced. A scroll or data change must
        # repaint the visible band without waiting for a resize storm to end.
        if self._resize_job is not None and not self._viewport_changed:
            return
        old = self._drawn_items
        old_rows, previous = self._drawn_rows, self._drawn_geometry
        p = self._palette
        geometry = self._geometry()
        width, height, margin, gap, card_w, card_h, stride, cols, rows, total_h = geometry
        self._cols = cols
        if previous != geometry:
            top = self.canvas.canvasy(0)
            self.canvas.configure(scrollregion=(0, 0, width, max(height, total_h)))
            if old and previous and previous[7] != cols and not self._viewport_changed and top > margin:
                row, offset = divmod(top - previous[2], previous[6])
                first = int(row) * previous[7]
                self.canvas.yview_moveto((margin + first // cols * stride + offset) / max(height, total_h))
        self._viewport_changed = False
        # set_items replaces its list. Keep that snapshot for hit testing
        # without copying thousands of off-screen tuples on each wheel event.
        self._drawn_items = self._items
        self._drawn_geometry = geometry
        if not old or not self._items or not previous or previous[2:8] != geometry[2:8]:
            self.canvas.delete("all")
            old_rows = self._drawn_rows = range(0)
            self._set_hover(-1)
        if not self._items:
            self.canvas.create_text(
                width / 2, 48,
                text="暂无匹配节点，请核对候选地区与搜索条件",
                fill=p["muted"], font=FONT, anchor="n",
            )
            return

        top = self.canvas.canvasy(0)
        bottom = top + height
        row_start = max(0, int((top - margin) // stride) - 1)
        row_end = min(rows - 1, int((bottom - margin) // stride) + 1)
        self._drawn_rows = range(row_start, row_end + 1)
        # Tk scrolls existing canvas items. Remove only cells that left the
        # buffered band or whose data changed since the previous frame.
        retained = set()
        for row in old_rows:
            for index in range(row * cols, min(len(old), (row + 1) * cols)):
                if row in self._drawn_rows and index < len(self._items) and old[index] == self._items[index]:
                    retained.add(index)
                    continue
                self.canvas.delete(f"face/{index}", f"node/{index}")
                self.canvas._faces.pop(index, None)
                if index == self._hover and (row not in self._drawn_rows or index >= len(self._items)
                                             or old[index][0] != self._items[index][0]):
                    self._set_hover(-1)
        scale = max(1, self._scale)
        for row in self._drawn_rows:
            for col in range(cols):
                index = row * cols + col
                if index >= len(self._items):
                    break
                if index in retained:
                    continue
                tag = f"node/{index}"
                name, area, delay_text, color_key, state_text, is_active, quality_text, _quality_label = self._items[index]
                x1 = margin + col * (card_w + gap)
                y1 = margin + row * stride
                x2 = x1 + card_w
                y2 = y1 + card_h
                colors = (p["active_card"],) if is_active else (p["card"], p["card_hover"])
                borders = (p["active_border"],) if is_active else (p["border"], p["primary"])
                self.canvas.face(index, (x1, y1, x2, y2), 14*scale, colors,
                                 outlines=borders, state=int(index == self._hover))

                pad = 12 * scale
                state_w = self._measure_state(state_text) + pad if state_text else 0
                source = getattr(self, 'sources', {}).get(name)
                caption = (name + ' · ' + source) if source else name
                title = self._fit_title(caption, card_w - 30 * scale - state_w)
                self.canvas.create_text(
                    x1 + pad, y1 + 10 * scale, text=title, fill=p["text"],
                    font=self._title_font, anchor="nw", tags=tag,
                )
                if state_text:
                    bg_badge = p["active_badge_bg"] if is_active else p["card_alt"]
                    fg_badge = p["active_badge_fg"] if is_active else p["muted"]
                    draw_rounded_rect(
                        self.canvas, x2 - pad - state_w, y1 + 8 * scale,
                        x2 - pad, y1 + 28 * scale, 8 * scale, fill=bg_badge, tags=tag,
                    )
                    self.canvas.create_text(
                        x2 - 18 * scale, y1 + 18 * scale, text=state_text, fill=fg_badge,
                        font=self._small_bold, anchor="e", tags=tag,
                    )

                room = card_w - 32 * scale
                area = fit_text(self._measure_area, area, max(20 * scale, room - self._measure_delay(delay_text) - pad))
                area_w = max(32 * scale, self._measure_area(area) + pad)
                draw_rounded_rect(
                    self.canvas, x1 + pad, y2 - 26 * scale,
                    x1 + pad + area_w, y2 - 7 * scale, 8 * scale, fill=p["card_alt"], tags=tag,
                )
                self.canvas.create_text(
                    x1 + 18 * scale, y2 - 16.5 * scale, text=area, fill=p["muted"],
                    font=self._small_font, anchor="w", tags=tag,
                )
                ink = p["status_inks"].get(color_key, p["muted"])
                if quality_text:
                    combined = f"{quality_text} · {delay_text}"
                    if self._measure_delay(combined) <= room - area_w:
                        delay_text = combined
                self.canvas.create_text(
                    x2 - pad, y2 - 16.5 * scale, text=fit_text(self._measure_delay, delay_text, room - area_w),
                    fill=ink, font=self._delay_font, anchor="e", tags=tag,
                )

"""FlClash 节点监控的桌面组件与矢量图标。"""
from collections import OrderedDict
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field, replace
from math import ceil, cos, pi, sin, sqrt
import threading
import time
import sys
from weakref import WeakSet
from ctypes import wintypes
from functools import lru_cache
from page_deck import parked
import tkinter as tk
from tkinter import ttk
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageFilter, ImageTk

import surface_art as art
from motion_timing import FramePacer, Spring, WindowsDisplay


def _clock():
    return time.monotonic()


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
    fraction = min(1., max(0., fraction))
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
# Each row is normal, hover, pressed and text-on-tint. Never blend the
# foreground across a polarity change (a filled button becoming disabled).
ACCENTS = {
    "blue":  (("#2255bb", "#1d489f", "#163e8d", "#184faf"),
              ("#8cb6ff", "#a3c5ff", "#75a6f8", "#a6c8ff")),
    "jade":  (("#006b59", "#005e4e", "#005143", "#006451"),
              ("#57d7b2", "#76e4c4", "#46c6a0", "#70e5c1")),
    "iris":  (("#6042c0", "#5235ad", "#40258b", "#593ab3"),
              ("#bba9ff", "#cdbfff", "#a18afa", "#c1afff")),
    "amber": (("#8d4900", "#793c00", "#673100", "#854200"),
              ("#f4b65b", "#ffc976", "#e9a545", "#ffca7b")),
}


def palette_for(base, accent="blue"):
    """Single derivation path for base themes, preferences and live Tk styles."""
    p = base.copy()
    dark = p["name"] == "dark"
    if accent not in ACCENTS:
        accent = "blue"
    normal, hover, pressed, ink = ACCENTS[accent][dark]
    tint = mix_color(p["card"], ink, .14 if dark else .10)
    p.update(accent=accent, primary=normal, primary_hover=hover, primary_pressed=pressed,
             primary_container=tint, on_primary_container=ink,
             active_card=mix_color(p["card"], ink, .085 if dark else .055),
             active_badge_bg=tint, active_badge_fg=ink, active_border=ink,
             chart=ink, tree_sel=tint, focus_ring=ink, idle=p["muted"],
             tree_head=p["card_alt"], scroll_thumb="#758399" if dark else "#757f91",
             scroll_thumb_hover="#929eb0" if dark else "#59677b",
             scroll_thumb_pressed="#b3bdcd" if dark else "#425572",
             tonal=mix_color(p["card"], ink, .14 if dark else .09),
             tonal_hover=mix_color(p["card"], ink, .20 if dark else .16),
             tonal_ink=mix_color(ink, p["text"], .32),
             switch_off="#6e798d" if dark else p["border_strong"], switch_on=p["success"],
             switch_thumb=p["primary_fg"])
    # These keys also identify tray states. Never replace them with accent IDs.
    p["status_inks"] = {"gray": p["muted"], "#219b67": p["success"],
                        "#deab22": p["warn"], "#db4444": p["danger"]}
    p["silk"] = (p["card"], ink, p["region_inks"][3], p["danger"], p["success"], p["rim"])
    return p


THEMES = {
    "light": palette_for(dict(
        name="light", bg="#f4f6fb", rail="#edf1f8", card="#ffffff", card_alt="#f1f4fa",
        card_hover="#e9edf6", input_bg="#fbfcff", card_elevated="#ffffff",
        border="#d9dfec", border_subtle="#e4e9f3", border_strong="#50617a",
        shade="#e7ebf5", glass="#f8f9fc", rim="#ffffff", primary_fg="#ffffff",
        text="#142038", muted="#45536d", subtle="#51617b",
        success="#00634d", success_bg="#e1f5ef", warn="#834400", warn_bg="#fff1da",
        danger="#a42540", danger_bg="#fde9ee", info="#184faf", info_bg="#e5effd",
        region_inks=("#184faf", "#00634d", "#834400", "#64379d", "#065e74", "#3e5069"))),
    "dark": palette_for(dict(
        name="dark", bg="#0d0e14", rail="#13141b", card="#181921", card_alt="#20222d",
        card_hover="#262836", input_bg="#14151e", card_elevated="#1c1e29",
        border="#313341", border_subtle="#262834", border_strong="#adb6cd",
        shade="#090a10", glass="#222431", rim="#424556", primary_fg="#120f22",
        text="#f6f6ff", muted="#c3c7da", subtle="#a9aec7",
        success="#52dfba", success_bg="#12302b", warn="#ffca7b", warn_bg="#392c20",
        danger="#ff9fae", danger_bg="#3b232e", info="#95c3ff", info_bg="#1d304a",
        region_inks=("#98c2ff", "#72debc", "#ffcd83", "#d0b5ff", "#76d9e8", "#c0cadb"))),
}


def apply_win_titlebar(root, dark: bool):
    """在 Windows 10/11 上同步窗口标题栏深浅色。"""
    try:
        # Never spin a nested event loop while the first Map is in progress.
        if not root.winfo_viewable():
            return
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
    scale = art.AA
    px = max(14, size) * scale
    img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = scale
    border = palette["subtle"] if disabled else (palette["focus_ring"] if (hover or checked) else palette["muted"])
    fill = palette["card_alt"] if disabled else palette["card"]
    draw.ellipse((pad, pad, px - pad - 1, px - pad - 1), fill=fill, outline=border, width=max(3, scale + 1))
    if checked:
        inset = int(px * 0.27)
        dot = palette["subtle" if disabled else "on_primary_container"]
        draw.ellipse((inset, inset, px - inset - 1, px - inset - 1), fill=dot)
    return img.resize((max(14, size), max(14, size)), Image.Resampling.LANCZOS)


# Ttk repeats the *middle* of a bordered image, including the edge strips.
# A 3×3 middle made a single full-width field issue thousands of image copies
# on every expose. Use one reusable strip for the four states, independent
# of the number of entries, their text or the current window width.
_FIELD_TILE = (512, 32)


def _configure_fields(style, owner, p, scale):
    """Nine-slice skins keep the original Tk entry, IME, caret and combobox bindings."""
    radius = max(6, round(9 * scale))
    inset = radius + 1
    # The requested widget size must not grow with the texture (including
    # narrow sidebars, masked fields, and compact comboboxes).
    minimum = radius*2 + 5
    arrow = max(11, round(13 * scale))
    suffix = f"{p['name']}_{p['primary'][1:]}_{radius}_{arrow}"
    field, down = f"Desk_{suffix}.field", f"Desk_{suffix}.downarrow"
    if not hasattr(owner, "_field_sets"):
        owner._field_sets = {}
    if field not in owner._field_sets:
        def photo(image):
            return ImageTk.PhotoImage(image, master=owner)

        def box(edge, fill="input_bg"):
            width, height = _FIELD_TILE
            return photo(art.round_rect(2*inset+width, 2*inset+height, radius, p[fill], edge))

        def glyph(tone):
            # Right gutter is part of the hit area, not a separate button.
            image = Image.new("RGBA", (arrow+5, arrow))
            image.alpha_composite(art.icon("down", arrow, p[tone]))
            return photo(image)
        neutral = mix_color(p["border"], p["border_strong"], .24)
        owner._field_sets[field] = (
            box(neutral), box(p["focus_ring"]), box(p["border_strong"]),
            box(p["border"], "card_alt"), glyph("muted"), glyph("subtle"), glyph("text"))
    normal, focus, hover, disabled, mark, dim, hot = owner._field_sets[field]
    existing = style.element_names()
    if field not in existing:
        style.element_create(field, "image", normal, ("disabled", disabled),
                             ("focus", focus), ("hover", hover), ("active", hover),
                             border=inset, width=minimum, height=minimum, padding=2, sticky="nswe")
    if down not in existing:
        style.element_create(down, "image", mark, ("disabled", dim), ("active", hot))
    for name in ("Entry", "Combobox"):
        children = [(name+".padding", {"sticky": "nswe", "children": [
            (name+".textarea", {"sticky": "nswe"})]})]
        if name == "Combobox":
            children.insert(0, (down, {"side": "right", "sticky": ""}))
        style.layout("T"+name, [(field, {"sticky": "nswe", "children": children})])


def _scroll_thumb(style, owner, palette, axis):
    """Keep the native hit area. Only the ink expands on hover or drag."""
    vertical = axis == "Vertical"
    # The suffix is part of Tk's scrollbar mouse binding contract.
    name = f"Desk_{palette['name']}_{axis}.thumb"
    if not hasattr(owner, "_scroll_thumbs"):
        owner._scroll_thumbs = {}
    if name not in owner._scroll_thumbs:
        def cap(color="", width=4):
            strip = Image.new("RGBA", (8, 128))
            if color:
                strip.paste(art.round_rect(width, 124, width//2, color), ((8-width)//2, 2))
            if not vertical:
                strip = strip.transpose(Image.Transpose.TRANSPOSE)
            return ImageTk.PhotoImage(strip, master=owner)

        owner._scroll_thumbs[name] = (
            cap(palette["scroll_thumb"]), cap(palette["scroll_thumb_hover"], 6),
            cap(palette["scroll_thumb_pressed"], 6), cap())
    if name not in style.element_names():
        normal, hover, pressed, empty = owner._scroll_thumbs[name]
        style.element_create(name, "image", normal, ("disabled", empty),
                             ("pressed", pressed), ("active", hover),
                             border=(0, 5, 0, 5) if vertical else (5, 0, 5, 0),
                             width=8 if vertical else 18, height=18 if vertical else 8,
                             sticky="nswe")
    return name


def configure_ttk_style(root, theme_name="dark"):
    palette = palette_for(THEMES.get(theme_name, THEMES["dark"]), getattr(root, '_desktop_accent', 'blue'))
    root.configure(bg=palette["bg"])
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(".", background=palette["bg"], foreground=palette["text"], font=FONT)
    style.map(".", foreground=[("disabled", palette["subtle"])])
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
    for control in ("TEntry", "TCombobox"):
        neutral = mix_color(palette["border"], palette["border_strong"], .24)
        style.configure(control, insertcolor=palette["text"], bordercolor=neutral,
                        selectbackground=palette["tree_sel"], selectforeground=palette["on_primary_container"])
        style.map(control,
                  fieldbackground=[("disabled", palette["card_alt"]), ("readonly", palette["input_bg"]),
                                   ("!disabled", palette["input_bg"])],
                  foreground=[("disabled", palette["subtle"]), ("!disabled", palette["text"])],
                  selectbackground=[("disabled", palette["card_alt"]), ("!disabled", palette["tree_sel"])],
                  selectforeground=[("disabled", palette["subtle"]), ("!disabled", palette["on_primary_container"])],
                  bordercolor=[("focus", palette["focus_ring"]), ("hover", palette["muted"]),
                               ("!focus", neutral)],
                  lightcolor=[("focus", palette["focus_ring"])])
    style.map("TCombobox", arrowcolor=[("disabled", palette["subtle"]), ("!disabled", palette["text"])],
              background=[("active", palette["card_hover"]), ("!active", palette["card_alt"])])
    root.option_add("*TCombobox*Listbox.background", palette["card"])
    root.option_add("*TCombobox*Listbox.foreground", palette["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", palette["primary_container"])
    root.option_add("*TCombobox*Listbox.selectForeground", palette["on_primary_container"])

    dpi_scale = root.winfo_fpixels("1i") / 96
    ind_size = max(14, round(15 * dpi_scale))
    owner = root._root()
    owner._art_dpi, owner._art_theme = round(96*dpi_scale, 3), palette
    _configure_fields(style, owner, palette, dpi_scale)
    if not hasattr(owner, "_check_sets"):
        owner._check_sets = {}
    elem = f"DotCheck_{theme_name}_{palette['primary'][1:]}_{ind_size}.indicator"
    if elem not in owner._check_sets:
        owner._check_sets[elem] = {
            name: ImageTk.PhotoImage(_make_dot_check(ind_size, palette, checked=name.startswith("on"),
                                                     hover=name.endswith("hover"), disabled=name.endswith("dis")),
                                     master=owner)
            for name in ("off", "on", "off_hover", "on_hover", "off_dis", "on_dis")
        }
    root._check_images = imgs = owner._check_sets[elem]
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
        background=[("selected", palette["tree_sel"]), ("disabled", palette["card_alt"])],
        foreground=[("disabled", palette["subtle"]), ("selected", palette["on_primary_container"])],
        bordercolor=[("focus", palette["focus_ring"])],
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

    # Let the surrounding card own the outline. Preserve the default item
    # layout (including its keyboard focus indicator) and heading hit targets.
    heading = [
        ("Treeheading.cell", {"sticky": "nswe"}),
        ("Treeheading.padding", {"sticky": "nswe", "children": [
            ("Treeheading.image", {"side": "right", "sticky": ""}),
            ("Treeheading.text", {"sticky": "we"}),
        ]}),
    ]
    for name, tight in (("Card.Treeview", False), ("Tight.Card.Treeview", True)):
        style.layout(name, [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure(name, background=palette["card"], fieldbackground=palette["card"],
                        relief="flat", borderwidth=0, rowheight=max(19, row_h-7) if tight else row_h,
                        font=FONT_SM if tight else FONT)
        style.layout(name+".Heading", heading)
        style.configure(name+".Heading", relief="flat", borderwidth=0, background=palette["tree_head"],
                        foreground=palette["muted"], padding=(8, 7), font=FONT_SM)

    # Share the two transparent skins across all three background colors.
    thumbs = {axis: _scroll_thumb(style, owner, palette, axis) for axis in ("Vertical", "Horizontal")}
    for prefix, surface in (("", "bg"), ("Card.", "card"), ("Inset.", "card_alt")):
        for axis, element in thumbs.items():
            name = prefix + axis + ".TScrollbar"
            trough, thumb = palette[surface], palette["scroll_thumb"]
            style.layout(name, [(axis+".Scrollbar.trough", {
                "sticky": "nswe", "children": [(element, {
                    "expand": True, "sticky": "nswe",
                })],
            })])
            style.configure(name, width=8, arrowsize=8, gripcount=0, relief="flat",
                            background=thumb, lightcolor=thumb, darkcolor=thumb,
                            bordercolor=trough, troughcolor=trough, arrowcolor=trough)
            states = [("disabled", trough), ("pressed", palette["scroll_thumb_pressed"]),
                      ("active", palette["scroll_thumb_hover"]), ("!disabled", thumb)]
            style.map(name, **{key: states for key in ("background", "lightcolor", "darkcolor")})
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
    def __init__(self, table, rows, scroll, detail, *, container=None):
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

        self.container = container if container is not None else table.master
        self.container.bind('<Configure>', height, add='+')
        table.configure(yscrollcommand=moved)
        for key in ('<Configure>', '<Map>', '<ButtonRelease-1>'):
            table.bind(key, self.schedule, add='+')
        table.bind('<Unmap>', self._cancel, add='+')
        table.bind('<Destroy>', self._cancel, add='+')

    def _cancel(self, _event=None):
        if self._job is not None:
            self.table.after_cancel(self._job)
            self._job = None

    def schedule(self, _event=None):
        if self._job is None and self.table.winfo_viewable():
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
        tree.bind("<Map>", self.fit_labels, add="+")
        tree.bind("<Unmap>", self._cancel_caption, add="+")
        tree.bind("<Destroy>", self._cancel_caption, add="+")
        self.fit()

    def _cancel_caption(self, _event=None):
        self.clear()
        if self._caption_job is not None:
            self.tree.after_cancel(self._caption_job)
            self._caption_job = None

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
        if self._caption_job is None and self._caption and self.tree.winfo_viewable():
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
        font = self.small if t.cget("style") in ("Tight.Treeview", "Tight.Card.Treeview") else self.text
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
    """Tk handles belong to one interpreter. Reserve space for durable assets."""
    LIMITS = {"static": (2_000_000, 160), "geometry": (1_600_000, 180)}

    def __init__(self):
        self.images = OrderedDict()
        self.pixels = 0
        self._sizes = dict.fromkeys(self.LIMITS, 0)
        self._entries = {name: OrderedDict() for name in self.LIMITS}
        self._tk = None

    @classmethod
    def for_widget(cls, widget):
        root = widget._root()
        if not hasattr(root, "_art_pool"):
            root._art_pool = cls()
            root.bind("<Destroy>", _release_art, add="+")
        return root._art_pool

    def get(self, canvas, painter, args, *, static=None):
        if self._tk is None:
            self._tk = canvas.tk
        elif self._tk is not canvas.tk:
            raise ValueError("Image belongs to a different Tk interpreter")
        if static is None:
            static = painter in (art.icon, art.corner, art.usage_ring)
        kind = "static" if static else "geometry"
        cache = self._entries[kind]
        p = getattr(canvas, "_palette", None) or getattr(canvas._root(), "_art_theme", {})
        # Plain tk.Canvas.scale is a bound method. A cache key must never
        # retain the widget (or distinguish two views at the same DPI).
        scale = getattr(canvas, "scale", None)
        if not isinstance(scale, (int, float)):
            scale = getattr(canvas, "_panel_scale", None)
        # args contain physical dimensions, outline, stroke and both inner edges.
        key = (kind, painter, args, scale, getattr(canvas, "_dpi_key", None), getattr(canvas._root(), "_art_dpi", None),
               p.get("name"), p.get("accent"), p.get("primary"))
        if key in cache:
            cache.move_to_end(key)
            return self.images[key][0]
        image = painter(*args)
        pixels = image.width * image.height
        handle = ImageTk.PhotoImage(image, master=canvas)
        budget, count = self.LIMITS[kind]
        if pixels <= min(budget, 1_900_000):
            cache[key] = pixels
            self.images[key] = handle, pixels
            self._sizes[kind] += pixels
            self.pixels += pixels
            while self._sizes[kind] > budget or len(cache) > count:
                old, size = cache.popitem(last=False)
                self._sizes[kind] -= size
                self.pixels -= size
                del self.images[old]
        return handle

    def clear(self, _=None):
        self.images.clear()
        for name, cache in self._entries.items():
            self._sizes[name] = 0
            cache.clear()
        self.pixels = 0
        self._tk = None


class SoftCanvas(tk.Canvas):
    """Retain images for visible items even after eviction from the common cache."""

    _stretch = False

    def __init__(self, master, **kw):
        super().__init__(master, **kw)
        self._art = _ImagePool.for_widget(self)
        self._dpi_key = round(self.winfo_fpixels("1i"), 3)
        self._pixels = {}
        self._faces = {}
        self._face_tweens = OrderedDict()
        self._hover_enabled = system_animations_enabled()
        self.bind("<Unmap>", self._stop_faces, add="+")
        self._live_slots = {}
        self._live_keys = {}
        self._live_items = {}

    def prepare_live(self, slot, width, height):
        """Reserve a private, mutable Tk image during construction or layout only."""
        if not hasattr(self, "tk"):
            return
        width, height = max(1, round(width)), max(1, round(height))
        photo = self._live_slots.get(slot)
        if photo is None or (photo.width(), photo.height()) != (width, height):
            self.release_live(slot)
            photo = ImageTk.PhotoImage(Image.new("RGBA", (width, height)), master=self)
            self._live_slots[slot] = photo
        return photo

    def release_live(self, slot=None):
        if slot is None:
            self._live_slots.clear()
            self._live_items.clear()
            self._live_keys.clear()
        else:
            self._live_slots.pop(slot, None)
            self._live_items.pop(slot, None)
            self._live_keys.pop(slot, None)

    def _put_image(self, item, x, y, handle, tags):
        x, y = round(x), round(y)
        if item is None:
            item = self.create_image(x, y, anchor="nw", image=handle, tags=tags)
        else:
            if self._pixels.get(item) is not handle:
                self.itemconfigure(item, image=handle)
            self.coords(item, x, y)
        self._pixels[item] = handle
        return item

    def live_stamp(self, slot, item, x, y, key, render, *, tags=()):
        photo = self._live_slots[slot]
        if self._live_keys.get(slot) != key:
            frame = render()
            size = photo.width(), photo.height()
            if frame.size != size:
                if frame.width > size[0] or frame.height > size[1]:
                    raise ValueError(f"Frame {frame.size} exceeds {slot!r} capacity {size}")
                # Erase the previous trailing pixels when the thumb contracts.
                backing = Image.new("RGBA", size)
                backing.paste(frame, (0, 0))
                frame = backing
            photo.paste(frame)
            self._live_keys[slot] = key
        item = self._put_image(item, x, y, photo, tags)
        self._live_items[slot] = item
        return item

    def surface(self, item, bounds, radius, fill, edge="", width=1, *, slot=None, live=False,
                top_highlight="", inner_outline="", tags=()):
        x, y, right, bottom = map(round, bounds)
        w, h = max(1, right-x), max(1, bottom-y)
        radius = max(0, min(round(radius), w//2, h//2))
        args = (w, h, radius, fill, edge, max(1, round(width)) if edge else 0)
        if top_highlight or inner_outline:
            args += (top_highlight if w > 2*radius else "", inner_outline)
        if live and hasattr(self, "tk"):
            return self.live_stamp(slot, item, x, y, args,
                                   lambda: art.round_rect(*args, cache=False), tags=tags)
        item = self.stamp(x, y, art.round_rect, *args, item=item, tags=tags)
        if slot is not None and slot in getattr(self, "_live_slots", ()):
            # A replacement can be at rest while the previous item still owns
            # the last animated frame. Transfer the reservation before delete().
            self._live_items[slot] = item
        return item

    def stamp(self, x, y, painter, *args, tags=(), item=None, static=None):
        handle = self._art.get(self, painter, args, static=static)
        return self._put_image(item, x, y, handle, tags)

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

    def set_hover_enabled(self, enabled):
        self._hover_enabled = bool(enabled)
        if not enabled:
            self._stop_faces()

    def _stop_faces(self, _event=None):
        for key in tuple(self._face_tweens):
            self._finish_face(key)

    def _finish_face(self, key, *, settle=True):
        transition = self._face_tweens.pop(key, None)
        if transition is None:
            return
        channel = ("face", key)
        MotionClock.for_widget(self).cancel(self, channel)
        face, state, _, valid = transition
        if settle and self._faces.get(key) is face and valid():
            self.restyle(key, state)
        self.release_live(channel)

    def hover_face(self, key, state, valid):
        """Retarget a retained face. Never deliver a frame to a recycled row."""
        face = self._faces.get(key)
        if not face or face[0] is None or not self._hover_enabled or not self.winfo_viewable():
            self._finish_face(key, settle=False)
            return self.restyle(key, state)
        item, bounds, radius, colors, outlines = face
        clock = MotionClock.for_widget(self)
        if clock.reduce_motion or not clock._visible(self):
            self._finish_face(key, settle=False)
            return self.restyle(key, state)
        def tones(index):
            fill = colors[min(index, len(colors)-1)]
            edge = outlines[min(index, len(outlines)-1)] if outlines else ""
            return fill, edge or fill

        previous = self._face_tweens.pop(key, None)
        start = previous[2] if previous and previous[0] is face else tones(1-state)
        goal = tones(state)
        if start == goal:
            if previous:
                self._face_tweens[key] = previous
                self._finish_face(key, settle=False)
            return self.restyle(key, state)
        if len(self._face_tweens) >= 2:
            self._finish_face(next(iter(self._face_tweens)))
        channel = ("face", key)
        x, y, r, b = map(round, bounds)
        self.prepare_live(channel, r-x, b-y)
        entry = [face, state, start, valid]
        self._face_tweens[key] = entry

        def paint(value):
            if self._face_tweens.get(key) is not entry:
                return
            if self._faces.get(key) is not face or item not in self._pixels or not valid():
                self._finish_face(key, settle=False)
            elif value == goal:
                self._finish_face(key)
            else:
                entry[2] = value
                self.surface(item, bounds, radius, *value, slot=channel, live=True)

        clock.tween(self, channel, start, goal, duration=.165, frame=paint,
                    interpolate=interpolate_fields(mix_color, mix_color))
        return True

    def delete(self, *tags):
        if "all" in tags:
            for key in tuple(self._face_tweens):
                self._finish_face(key, settle=False)
            super().delete(*tags)
            self._pixels.clear()
            self._faces.clear()
            self.release_live()
        elif self._pixels:
            removed = (tags if all(isinstance(tag, int) for tag in tags) else
                       [index for tag in tags for index in self.find_withtag(tag)])
            for key, entry in tuple(self._face_tweens.items()):
                if entry[0][0] in removed:
                    self._finish_face(key, settle=False)
            super().delete(*tags)
            for slot, item in tuple(self._live_items.items()):
                if item in removed:
                    self.release_live(slot)
            for index in removed:
                self._pixels.pop(index, None)
        else:
            super().delete(*tags)

    def destroy(self):
        for key in tuple(self._face_tweens):
            self._finish_face(key, settle=False)
        self.release_live()
        super().destroy()
        self._pixels.clear()
        self._faces.clear()
        self._art = None


def _release_art(event):
    if isinstance(event.widget, tk.Tk):
        event.widget._art_pool.clear()


def draw_rounded_rect(canvas, x1, y1, x2, y2, r, *, fill="", outline="", width=1, tags=(), stretch=False,
                      top_highlight="", inner_outline=""):
    x, y = round(x1), round(y1)
    w, h = round(x2)-x, round(y2)-y
    if w < 1 or h < 1:
        return None
    stroke = max(1, round(width)) if outline else 0
    radius = max(0, min(round(r), w//2, h//2))
    small = w*h < 20_000 if stretch else w*h < 88_000 or (h < 224 and w*h <= 360_000)
    if small or not radius or min(w, h) <= 2*radius:
        effects = (top_highlight, inner_outline) if top_highlight or inner_outline else ()
        return canvas.stamp(x, y, art.round_rect, w, h, radius, fill, outline, stroke, *effects, tags=tags)
    # Large, resizable panels only need four rasterized corners. No full-window
    # bitmap allocation during a resize and no half-pixel edges along the sides.
    _panel_parts(canvas, x, y, w, h, radius, stroke, fill, outline, tags,
                 top_highlight=top_highlight, inner_outline=inner_outline)
    return None


def _panel_parts(canvas, x, y, w, h, radius, stroke, fill, outline, tags, reuse=(),
                 *, top_highlight="", inner_outline=""):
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
    effects = (top_highlight, inner_outline) if top_highlight or inner_outline else ()
    lines = []
    if inner_outline:
        for a in (x+stroke, right-stroke-1):
            lines.append(((a, y+radius, a, bottom-radius), inner_outline))
        for b in (y+stroke, bottom-stroke-1):
            lines.append(((x+radius, b, right-radius, b), inner_outline))
    if top_highlight:
        b = y + stroke + int(bool(inner_outline))
        lines.append(((x+radius, b, right-radius, b), top_highlight))
    if reuse:
        for item, bounds in zip(reuse, (*rects, *corners, *(line[0] for line in lines)), strict=True):
            canvas.coords(item, *bounds)
        return reuse
    items = [canvas.create_rectangle(*bounds, fill=fill if i < filled else outline, width=0, tags=tags)
             for i, bounds in enumerate(rects)]
    for corner, (a, b) in enumerate(corners):
        items.append(canvas.stamp(a, b, art.corner, radius, stroke, fill, outline, corner, *effects, tags=tags))
    for coords, ink in lines:
        items.append(canvas.create_line(*coords, fill=ink, width=1, tags=tags, state="disabled"))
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

    def panel(self, fill, border="", *, outside=None, focus="", live=False):
        if not outside:
            try:
                outside = self.master.cget("bg")
            except tk.TclError:
                outside = fill
        style = fill, border, outside, focus
        if self._panel_style == style and self._panel_live == live:
            return
        if not self._panel_style or outside != self._panel_style[2]:
            self.configure(bg=outside)
        self._panel_live = live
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
        key = w, h, fill, outline, focused, radius, getattr(self, "_panel_live", False)
        if self._panel_key == key or w < 3 or h < 3:
            return
        previous, self._panel_key = self._panel_key, key
        border = 2 if focused else int(bool(outline))
        if getattr(self, "_live_panel", False):
            self.prepare_live("panel", w-2, h-2)
            self._panel_id = self.surface(self._panel_id, (1, 1, w-1, h-1), radius, fill, outline,
                                          border, slot="panel", live=self._panel_live)
            self.tag_lower(self._panel_id)
            return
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


def clamp01(t):
    return max(0., min(1., t))


def ease_out_cubic(t):
    return 1 - (1 - clamp01(t)) ** 3


def ease_out_quint(t):
    return 1 - (1 - clamp01(t)) ** 5


def ease_out_back_soft(t):
    if t <= 0:
        return 0.
    t = clamp01(t) - 1
    return 1 + 1.9*t**3 + .9*t**2


def pulse_wave(t):
    return .5 - .5*cos(2*pi*t)


ease = ease_out_cubic


def interpolate_number(start, goal, t):
    return start + (goal - start)*t


def interpolate_fields(*interpolators):
    """Declare each field explicitly, e.g. (interpolate_number, mix_color)."""
    def sample(start, goal, t):
        return tuple(fn(a, b, t) for fn, a, b in zip(interpolators, start, goal, strict=True))
    return sample


@dataclass(slots=True)
class _Transition:
    generation: int
    started: float
    duration: float
    start: object
    goal: object
    frame: object
    easing: object
    interpolate: object
    repeating: bool
    restore: bool
    sampled_at: float
    spring: Spring | None = None


def _main_thread():
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("Tk motion is confined to the main thread")


def bind_widget_event(widget, sequence, callback):
    """Keep root lifecycle handlers local, just like ordinary widget bindings."""
    if not isinstance(widget, tk.Tk):
        return widget.bind(sequence, callback, add="+")
    # Tk includes "." in every descendant's bindtags. Binding directly to
    # "." sends every field/label's Map and Unmap across the Tcl/Python bridge.
    # This private tag is attached only to the root in this interpreter.
    tag = "FlClashMonitorRoot"
    tags = widget.bindtags()
    if tag not in tags:
        widget.bindtags((tag, *tags))
    return widget.bind_class(tag, sequence, callback, add="+")


class MotionClock:
    """One interpreter, one visual timer. Business deadlines never register here."""

    @classmethod
    def for_widget(cls, widget):
        _main_thread()
        root = widget._root()
        clock = getattr(root, "_motion_clock", None)
        if clock is None:
            clock = root._motion_clock = cls(root)
        return clock

    def __init__(self, root):
        _main_thread()
        self.root = root
        self._jobs = {}
        self._pending = {}
        self._waiting = WeakSet()
        self._dispatching = False
        self._timer = self._host = None
        self._pacer = FramePacer()
        self._display = self._probe_owner = None
        self._probe_at = 0.
        self._epoch = self._serial = 0
        self._suspended = self._closed = self._reduce = False
        self._watch(root)

    @property
    def _next_due(self):
        return self._pacer.next_due

    @property
    def reduce_motion(self):
        return self._reduce

    @reduce_motion.setter
    def reduce_motion(self, value):
        self.set_animation_enabled(not value)

    def _watch(self, owner):
        if owner.tk is not self.root.tk:
            raise ValueError("Motion owner belongs to another interpreter")
        if getattr(owner, "_motion_watched", False):
            return
        owner._motion_watched = True
        top = owner.winfo_toplevel()
        if top is not owner:
            self._watch(top)
        owner._motion_endpoints = {}
        bind_widget_event(owner, "<Destroy>", self._destroyed)
        bind_widget_event(owner, "<Unmap>", self._unmapped)
        bind_widget_event(owner, "<Map>", self._mapped)

    def _visible(self, owner):
        try:
            return (not self._suspended and not self._closed and not parked(owner)
                    and owner.winfo_viewable())
        except tk.TclError:
            return False

    def _destroyed(self, event):
        owner = event.widget
        if owner is self.root:
            self.close()
        elif getattr(owner, "_motion_watched", False):
            self.cancel(owner)

    def _unmapped(self, event):
        owner = event.widget
        if getattr(owner, "_motion_watched", False):
            # Child Unmap events need not precede the window's own Unmap.
            # Leave independent, still-visible Toplevels running.
            if isinstance(owner, (tk.Tk, tk.Toplevel)):
                owners = {key[0] for key, _ in self._matching(None, None)}
                for child in owners:
                    if child.winfo_toplevel() is owner:
                        self._finish(child, defer=True)
            else:
                self._finish(owner, defer=True)

    def _mapped(self, event):
        owner = event.widget
        if getattr(owner, "_motion_watched", False) and self._visible(owner):
            self._restore(owner)
            if isinstance(owner, (tk.Tk, tk.Toplevel)):
                for child in tuple(self._waiting):
                    if child.winfo_toplevel() is owner:
                        self._restore(child)

    def resume_panel(self, panel):
        """Flush only pending work for this newly revealed, still-mapped tree."""
        if self._closed or self._suspended or not self._waiting:
            return
        prefix = str(panel) + "."
        for owner in tuple(self._waiting):
            if (str(owner) + ".").startswith(prefix):
                self._restore(owner)

    def _restore(self, owner):
        endpoints = owner._motion_endpoints
        for channel, job in tuple(endpoints.items()):
            if endpoints.get(channel) is job and self._visible(owner):
                del endpoints[channel]
                if job.repeating and not self._reduce:
                    self.pulse(owner, channel, job.frame, period=job.duration)
                else:
                    self._deliver((owner, channel), job, job.goal)
        if not endpoints:
            self._waiting.discard(owner)

    def _lookup(self, key):
        return self._pending.get(key, self._jobs.get(key))

    def _change(self, key, job):
        if self._dispatching:
            self._pending[key] = job
        elif job is None:
            self._jobs.pop(key, None)
        else:
            self._jobs[key] = job

    def _disarm(self):
        self._epoch += 1
        host, token = self._host, self._timer
        self._timer = self._host = None
        if token is not None:
            try:
                host.after_cancel(token)
            except tk.TclError:
                pass

    @staticmethod
    def _now():
        # Keep visual time on one high-resolution counter even across window
        # mapping and display changes. Switch receipts use monotonic time.
        return time.perf_counter()

    def _release_timing(self):
        self._probe_owner = None
        self._probe_at = 0.
        self._pacer.reset(60)
        if self._display is not None:
            self._display.precision(False)

    def _sync_display(self):
        if self._display is None:
            return
        # Pulses and long countdowns must not hold a precision request.
        owner = next((widget for (widget, _), job in self._jobs.items()
                      if not job.repeating and job.duration <= .8), None)
        now = self._now()
        if owner is self._probe_owner and (owner is None or now < self._probe_at):
            return
        self._probe_owner, self._probe_at = owner, now + .1
        hz = 60
        if owner is not None:
            try:
                hz = self._display.refresh_rate(owner.winfo_toplevel().winfo_id(), now)
            except (tk.TclError, OSError, ValueError, ctypes.ArgumentError):
                pass
        self._display.precision(hz > 60)
        if self._pacer.hz != hz:
            self._pacer.reset(hz)
            if self._timer is not None:
                self._disarm()

    def _arm(self):
        if self._dispatching:
            return
        if self._timer is not None and not any(owner is self._host for owner, _ in self._jobs):
            self._disarm()
        if not self._jobs or self._closed or self._suspended or self._reduce:
            self._release_timing()
            return
        self._sync_display()
        if self._timer is not None:
            return
        # The first live owner hosts the single Tcl command. Transfer it when
        # that owner goes away, before Tk deletes the widget's Tcl commands.
        self._host = next(iter(self._jobs))[0]
        self._epoch += 1
        epoch = self._epoch
        delay = self._pacer.delay_ms(self._now())
        try:
            self._timer = self._host.after(delay, lambda: self._tick(epoch))
        except tk.TclError:
            self._host = None
            self._release_timing()
            raise

    def _deliver(self, key, job, value):
        try:
            job.frame(value)
        except Exception:
            if self._lookup(key) is job:
                self._change(key, None)
            self.root.report_callback_exception(*sys.exc_info())

    def _tick(self, epoch):
        _main_thread()
        if epoch != self._epoch or self._closed or self._dispatching:
            return
        self._timer = self._host = None
        self._epoch += 1
        self._dispatching = True
        try:
            now = self._now()
            self._pacer.tick(now)
            for key, job in tuple(self._jobs.items()):
                owner, channel = key
                # Pending tombstones and replacements invalidate this generation
                # immediately, even when another callback cancels itself.
                if self._lookup(key) is not job or self._closed:
                    continue
                if not self._visible(owner):
                    self._finish(owner, channel, defer=True)
                    continue
                if self._reduce:
                    self._finish(owner, channel)
                    continue
                try:
                    origin = job.sampled_at if job.spring is not None else job.started
                    elapsed = max(0., now-origin)
                    if job.spring is not None:
                        value = job.spring.advance(elapsed, self._pacer.period)
                        job.sampled_at = now
                        if job.spring.done:
                            self._change(key, None)
                    elif job.repeating:
                        value = pulse_wave(elapsed/job.duration)
                    elif elapsed >= job.duration:
                        self._change(key, None)
                        value = job.goal
                    else:
                        value = job.interpolate(job.start, job.goal, job.easing(elapsed/job.duration))
                except Exception:
                    self._change(key, None)
                    self.root.report_callback_exception(*sys.exc_info())
                    continue
                self._deliver(key, job, value)
        finally:
            self._dispatching = False
            for key, job in self._pending.items():
                self._change(key, job)
            self._pending.clear()
            self._arm()

    def tween(self, owner, channel, start, goal, *, duration=.155, easing=ease_out_cubic,
              frame, interpolate=interpolate_number, restore=True):
        return self._start(owner, channel, start, goal, duration, easing, frame, interpolate, False, restore)

    def spring(self, owner, channel, start, goal, *, frame, frequency=3.45, damping=.82,
               precision=.08, restore=True):
        """Animate a number or tuple. An active channel keeps its position and velocity."""
        _main_thread()
        previous = self._lookup((owner, channel))
        spring = Spring(start, goal, frequency=frequency, damping=damping, precision=precision,
                        previous=previous.spring if previous is not None else None)
        return self._start(owner, channel, start, goal, 0., None, frame, None, False, restore, spring)

    def pulse(self, owner, channel, frame, *, period=1.35):
        return self._start(owner, channel, 0., 0., period, None, frame, None, True, True)

    def _start(self, owner, channel, start, goal, duration, easing, frame, interpolate, repeating, restore,
               spring=None):
        _main_thread()
        if self._closed or not owner.winfo_exists():
            return None
        self._watch(owner)
        key = owner, channel
        visible = self._visible(owner)
        instant = self._reduce or (spring.done if spring is not None else
                                   duration <= 0 or (not repeating and start == goal))
        previous = self._lookup(key)
        if spring is None or previous is None or previous.spring is None or instant or not visible:
            self.cancel(owner, channel)
            previous = None
        if (sys.platform == "win32" and self._display is None and not self._jobs
                and not self._dispatching and visible and not instant and owner.winfo_toplevel().winfo_viewable()):
            try:
                self._display = WindowsDisplay()
            except (OSError, AttributeError):
                pass
        self._serial += 1
        now = sampled_at = self._now()
        if previous is not None:
            # Preserve this channel's existing deadline across repeated input.
            sampled_at = max(previous.sampled_at, now-self._pacer.period)
        job = _Transition(self._serial, now, duration, start, goal, frame,
                          easing, interpolate, repeating, restore, sampled_at, spring)
        if not visible:
            if restore:
                owner._motion_endpoints[channel] = job
                self._waiting.add(owner)
            return None
        if instant:
            self._deliver(key, job, goal)
            return None
        self._change(key, job)
        self._arm()
        return job.generation

    def _matching(self, owner, channel):
        for key, job in (self._jobs | self._pending).items():
            if job is not None and (owner is None or key[0] is owner) and (channel is None or key[1] == channel):
                yield key, job

    def cancel(self, owner, channel=None):
        _main_thread()
        endpoints = getattr(owner, "_motion_endpoints", {})
        if channel is None:
            endpoints.clear()
        else:
            endpoints.pop(channel, None)
        if not endpoints:
            self._waiting.discard(owner)
        for key, _ in self._matching(owner, channel):
            self._change(key, None)
        self._arm()

    def _finish(self, owner=None, channel=None, *, defer=False):
        for key, job in self._matching(owner, channel):
            if self._lookup(key) is not job:
                continue
            widget, name = key
            self._change(key, None)
            if not job.restore:
                continue
            if defer or not self._visible(widget):
                widget._motion_endpoints[name] = job
                self._waiting.add(widget)
                if name == "base" and isinstance(widget, Motion):
                    widget._current = widget._goal
            else:
                self._deliver(key, job, job.goal)
        self._arm()

    def suspend(self):
        _main_thread()
        self._suspended = True
        self._disarm()
        self._finish(defer=True)

    def resume(self):
        _main_thread()
        if self._closed:
            return
        self._suspended = False
        for owner in tuple(self._waiting):
            self._restore(owner)

    def set_animation_enabled(self, enabled):
        _main_thread()
        self._reduce = not enabled
        if self._reduce:
            self._disarm()
            self._finish()

    def close(self):
        _main_thread()
        self._closed = True
        self._disarm()
        self._release_timing()
        self._jobs.clear()
        self._pending.clear()
        for owner in self._waiting:
            owner._motion_endpoints.clear()
        self._waiting.clear()


class Motion:
    """Legacy base transition plus independent, explicitly typed channels."""

    def _init_motion(self, value=None):
        self._animation_enabled = system_animations_enabled()
        self._current = self._goal = value
        self._motion = MotionClock.for_widget(self)
        self._motion._watch(self)

    @property
    def _animating(self):
        return self._motion._lookup((self, "base")) is not None

    @property
    def _animation_job(self):
        return self._motion._timer if self._animating else None

    def set_animation_enabled(self, enabled):
        _main_thread()
        self._animation_enabled = bool(enabled)
        if not enabled:
            self._motion._finish(self)

    def cancel_motion(self, channel=None, *, settle=False, paint=False):
        self._motion.cancel(self, channel)
        if channel in (None, "base"):
            if settle:
                self._current = self._goal
            if paint and self._current is not None:
                self._frame(self._current)

    def _cancel_job(self):
        self.cancel_motion("base")

    def _stop_animation(self, _=None):
        self.cancel_motion("base", settle=True, paint=True)

    def _paint_frame(self, value):
        self._current = value
        self._frame(value)

    def _to(self, goal, animate=True, duration=.155, *, easing=ease_out_cubic,
            channel="base", frame=None, start=None, interpolate=None):
        _main_thread()
        if channel == "base":
            if self._goal == goal and self._animating and animate:
                return
            self._goal = goal
            start = self._current
            frame = frame or self._paint_frame
            if interpolate is None and isinstance(goal, tuple):
                interpolate = interpolate_fields(*(mix_color for _ in goal))
        elif frame is None or start is None:
            raise ValueError("A named motion channel needs start and frame")
        if not (animate and self._animation_enabled and start is not None and start != goal
                and duration > 0 and self.winfo_viewable()):
            self._motion.cancel(self, channel)
            frame(goal)
            return
        self._motion.tween(self, channel, start, goal, duration=duration, easing=easing,
                           frame=frame, interpolate=interpolate or interpolate_number)

    def destroy(self):
        self.cancel_motion()
        self._animation_enabled = False
        super().destroy()


def raised_colors(palette):
    """Opaque edge and top light keep straight runs aligned with AA corners."""
    dark = palette["name"] == "dark"
    face = mix_color(palette["card_elevated"], "#ffffff", .045 if dark else .40)
    edge = mix_color(palette["border"], palette["chart"], .19 if dark else .12)
    return face, edge, mix_color(face, "#ffffff", .10 if dark else .84), palette["shade"]


class _ButtonCaption(tk.Label):
    """Keep the existing label.configure(width=...) sizing API."""
    def configure(self, cnf=None, **kw):
        result = super().configure(cnf, **kw)
        if ({"width", "text", "font", "height"} & kw.keys()
                and hasattr(self.master, "_caption") and not self.master._feedback):
            self.master._request_size()
        return result

    config = configure


class PillButton(Motion, RoundPanel):
    """The business label owns geometry. A transient never changes its request."""
    _live_panel = True
    _feedback = ""

    def __init__(self, master, text="", command=None, variant="tonal", font=FONT_SM, padx=14, pady=6):
        super().__init__(master, radius=11, cursor="hand2")
        self._variant, self._command = variant, command
        self._disabled = self._hovered = self._pressed = False
        self._palette = THEMES["dark"]
        self._feedback = self._feedback_text = ""
        self._op_id = self._deadline = None
        self._sequence = self._last_number = 0
        self._used_ids = set()
        self._shift = self._sink = self._stroke = 0
        self._mark_size = round(13*self._panel_scale)
        self._mark_xy = self._lamp_xy = (0, 0)
        self.prepare_live("confirm", self._mark_size, self._mark_size)
        self.prepare_live("busy", self._mark_size, self._mark_size)
        self._button_inset, self._pady = padx + 2, pady + 2
        self.label = _ButtonCaption(self, text=text, font=font, bd=0, padx=0, pady=0, cursor="hand2")
        self._caption = self.create_window(0, 0, window=self.label)
        self._message = self.create_text(0, 0, font=font, state="hidden")
        self._mark = self.create_image(0, 0, anchor="nw", state="hidden", tags="confirm-stroke")
        self._lamp = self.create_image(0, 0, anchor="nw", state="hidden", tags="busy-dot")
        self._init_motion()
        self._request_size()
        for widget in (self, self.label):
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
            widget.bind("<ButtonPress-1>", self._on_press)
            widget.bind("<ButtonRelease-1>", self._on_click)
        self.bind("<Configure>", self._layout_caption, add="+")
        self.bind("<Unmap>", self._hide_feedback, add="+")
        self.bind("<Map>", self._resume_feedback, add="+")
        _activation_keys(self, self._on_click)
        self._refresh(False)

    def content_width(self):
        return self.label.winfo_reqwidth() + 2*self._button_inset

    def _request_size(self):
        super().configure(width=self.content_width(), height=self.label.winfo_reqheight()+2*self._pady)

    def _layout_caption(self, event=None):
        if getattr(self, "tk", None) is None:
            return
        w = event.width if event else self.winfo_width()
        h = event.height if event else self.winfo_height()
        x, y = round(w/2), round(h/2) + round(self._sink)
        self.coords(self._caption, x, y)
        self.itemconfigure(self._caption, state="hidden" if self._feedback else "normal",
                           width=min(self.label.winfo_reqwidth(), max(1, w-6)))
        self.itemconfigure(self._mark, state="hidden")
        self.itemconfigure(self._lamp, state="hidden")
        if not self._feedback:
            self.itemconfigure(self._message, state="hidden")
            return
        font = self.label.cget("font")
        span = self._mark_size
        gap = span+4 if self._feedback != "error" else 0
        measure = lambda t: int(self.tk.call("font", "measure", font, t))
        title = fit_text(measure, self._feedback_text, w-gap-10)
        self.itemconfigure(self._message, state="disabled", text=title, font=font)
        self.coords(self._message, x+gap//2+self._shift, y)
        left = round(x-(measure(title)+gap)/2) if title else x-span//2
        if self._feedback == "confirm":
            self._mark_xy = left, y-span//2
            self.coords(self._mark, *self._mark_xy)
            self.itemconfigure(self._mark, state="disabled")
        elif self._feedback == "busy":
            self._lamp_xy = left+span//2, y
            self._pulse(1.)
            self.itemconfigure(self._lamp, state="disabled")

    def _sink_frame(self, value):
        self._sink = value
        self._layout_caption()

    def _press_depth(self):
        if hasattr(self, "_motion"):
            self._to(float(self._pressed), True, .075 if self._pressed else .165,
                     channel="press", start=self._sink, frame=self._sink_frame,
                     easing=ease_out_cubic if self._pressed else ease_out_back_soft)

    def _draw_check(self, fraction):
        self._stroke = clamp01(fraction)
        args = self._mark_size, self._current[1], self._stroke
        if self._stroke == 1:
            self.stamp(*self._mark_xy, art.check_stroke, *args, item=self._mark)
        elif "confirm" in self._live_slots:
            self.live_stamp("confirm", self._mark, *self._mark_xy, args,
                            lambda: art.check_stroke(*args))

    def _on_press(self, _=None):
        if not self._disabled and getattr(self, "_feedback", "") != "busy":
            self._pressed = True
            self._press_depth()
            self._refresh(True)

    def _on_enter(self, _=None):
        if not self._disabled:
            self._hovered = True
            self._refresh(True)

    def _on_leave(self, event=None):
        if event is not None and _inside_parent(self, event):
            return
        self._hovered = self._pressed = False
        self._press_depth()
        self._refresh(True)

    def _on_click(self, _=None):
        if getattr(_, "num", None) == 1 and not self._pressed:
            return
        self._pressed = False
        self._press_depth()
        self._refresh(True)
        if not self._disabled and getattr(self, "_feedback", "") != "busy" and self._command and _release_inside(self, _):
            self._command()

    def set_text(self, text):
        if self.label.cget("text") != text:
            self.label.configure(text=text)
            self._layout_caption()

    def set_variant(self, variant):
        if variant != self._variant:
            self._variant = variant
            self._refresh(False)

    def configure(self, cnf=None, **kw):
        if isinstance(cnf, str):
            return super().configure(cnf)
        if cnf:
            kw.update(cnf)
        if "text" in kw:
            self.set_text(kw.pop("text"))
        if "state" in kw:
            disabled = kw.pop("state") == "disabled"
            if disabled != self._disabled:
                self._disabled = disabled
                if disabled:
                    self._hovered = self._pressed = False
                    self.cancel_motion("press")
                    self._sink = 0
                self._sync_cursor()
                self._layout_caption()
                self._refresh(False)
        if "command" in kw:
            self._command = kw.pop("command")
        if kw:
            return super().configure(**kw)

    config = configure

    def _sync_cursor(self):
        blocked = self._disabled or self._feedback == "busy"
        cursor = "" if blocked else "hand2"
        super().configure(cursor=cursor, takefocus=not blocked)
        self.label.configure(cursor=cursor)

    def apply_theme(self, palette):
        self._palette = palette
        self._refresh(False)
        if self._feedback == "confirm":
            self._draw_check(self._stroke)

    def _refresh(self, animate):
        p = self._palette
        if self._feedback == "confirm":
            bg, fg = p["success"], p["primary_fg"]
        elif self._feedback == "error":
            bg, fg = p["danger_bg"], p["danger"]
        elif self._disabled:
            bg, fg = p["card_alt"], p["subtle"]
        elif self._variant == "primary":
            key = "primary_pressed" if self._pressed else "primary_hover" if self._hovered else "primary"
            bg, fg = p[key], p["primary_fg"]
        elif self._variant == "active_tonal":
            bg, fg = p["primary_container"], p["on_primary_container"]
            if self._hovered:
                bg = mix_color(bg, fg, .025)
        elif self._variant == "danger":
            bg, fg = p["danger_bg"], p["danger"]
        elif self._variant == "ghost":
            bg, fg = p["card_hover" if self._hovered else "card"], p["text" if self._hovered else "muted"]
        elif self._variant == "tonal":
            bg, fg = p["tonal_hover" if self._hovered else "tonal"], p["tonal_ink"]
        else:
            bg, fg = p["card_hover" if self._hovered else "card_alt"], p["text"]
        if self._pressed and not self._disabled and not self._feedback and self._variant != "primary":
            bg = mix_color(bg, fg, .04)
        if self._current and (self._current[1] == p["primary_fg"]) != (fg == p["primary_fg"]):
            animate = False
        self._to((bg, fg), animate, .075 if self._pressed else .15 if self._hovered else .165)

    def _frame(self, colors):
        bg, fg = colors
        p = self._palette
        edge = p["danger"] if self._feedback == "error" else p["border_strong"] if self._variant == "outline" else ""
        if self._variant == "tonal" and not self._disabled and not self._feedback:
            edge = mix_color(bg, fg, .31 if self._hovered else .16)
        self.panel(bg, edge, focus=p["focus_ring"], live=colors != self._goal)
        self.label.configure(bg=bg, fg=fg)
        self.itemconfigure(self._message, fill=fg)
        if self._feedback == "busy":
            self._pulse(1.)

    def _claim(self, op_id):
        if op_id is None or isinstance(op_id, bool):
            raise ValueError("A non-reusable operation ID is required")
        if isinstance(op_id, int):
            if op_id <= self._last_number:
                return False
            self._last_number = op_id
        else:
            if op_id in self._used_ids:
                return False
            self._used_ids.add(op_id)
        self._op_id = op_id
        return True

    def _transition(self, phase, text):
        self._sequence += 1
        if self._deadline is not None:
            self.after_cancel(self._deadline)
            self._deadline = None
        self.cancel_motion()
        self._feedback, self._feedback_text = phase, text
        self._shift = self._sink = self._stroke = 0
        self._pressed = False
        self._sync_cursor()
        if not phase:
            self._request_size()
        self._refresh(phase == "confirm")
        self._layout_caption()
        if phase == "confirm":
            self._art.get(self, art.check_stroke, (self._mark_size, self._current[1], 1.))
            self._draw_check(0.)
            self._to(1., True, .245, channel="confirm-stroke", start=0., frame=self._draw_check)

    def set_busy(self, op_id, label=None):
        """Begin a new operation. Pass the same ID to finish or flash a result."""
        if not self._claim(op_id):
            return False
        self._transition("busy", label or self.label.cget("text"))
        self._resume_feedback()
        return True

    def _pulse(self, value):
        if "busy" not in self._live_slots:
            return
        bg, fg = self._current
        x, y = self._lamp_xy
        radius = max(2, self._mark_size//4)
        self.surface(self._lamp, (x-radius, y-radius, x+radius, y+radius), radius,
                     mix_color(bg, fg, .64+.36*value), slot="busy", live=True)

    def _resume_feedback(self, _=None):
        if self._feedback == "busy" and self._animation_enabled and self.winfo_viewable():
            self._motion.pulse(self, "busy", self._pulse)

    def _hide_feedback(self, _):
        self._hovered = self._pressed = False
        self.cancel_motion("press")
        self._sink = 0
        if self._feedback in ("confirm", "error"):
            self.clear_feedback(self._op_id)
        else:
            self._layout_caption()
            self._refresh(False)

    def _shake(self, t):
        self._shift = round(2*sin(4*pi*t)*(1-t))
        self._layout_caption()

    def _flash(self, op_id, phase, text, hold_ms):
        if op_id != self._op_id:
            # A standalone synchronous result can issue a fresh serial. Never
            # let it replace somebody else's in-flight asynchronous operation.
            if self._feedback == "busy" or not self._claim(op_id):
                return False
        elif self._feedback != "busy" or op_id is None:
            return False
        if phase == "confirm":
            text = str(text).translate(str.maketrans("", "", "✓✔☑✅︎️")).strip()
        self._transition(phase, text)
        if not self.winfo_viewable() or self._motion._suspended:
            self.clear_feedback(op_id)
            return True
        if phase == "error" and self._animation_enabled:
            self._motion.tween(self, "attention", 0., 1., duration=.32, easing=clamp01, frame=self._shake)
        serial = self._sequence
        self._deadline = self.after(max(1, int(hold_ms)), lambda: self._expire(op_id, serial))
        return True

    def _expire(self, op_id, serial):
        if serial == self._sequence and self._op_id == op_id:
            # _transition also cancels a still-pending timer on early completion.
            self.clear_feedback(op_id)

    def clear_feedback(self, op_id):
        if op_id is None or op_id != self._op_id:
            return False
        self._op_id = None
        self._transition("", "")
        return True

    def flash_confirm(self, op_id, text, *, hold_ms=1100):
        return self._flash(op_id, "confirm", text, hold_ms)

    def flash_error(self, op_id, text, *, hold_ms=1800):
        return self._flash(op_id, "error", text, hold_ms)

    def destroy(self):
        self._feedback = ""
        if self._deadline is not None:
            self.after_cancel(self._deadline)
            self._deadline = None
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
        self._tint = float(variable.get())
        self._stretch_px = 0.
        self._travel = max(3, round(4*scale))
        self.prepare_live("track", w-2, h-2)
        self.prepare_live("thumb", h+self._travel, h)
        self._init_motion(float(variable.get()))
        self._hot = self._pressed = False
        self._frame(self._current)
        self.bind("<ButtonPress-1>", lambda _: self._pointer(True, True))
        self.bind("<Enter>", lambda _: self._pointer(True, False))
        self.bind("<Leave>", lambda _: self._pointer(False, False))
        self.bind("<ButtonRelease-1>", self._toggle)
        self.bind("<Unmap>", lambda _: self._pointer(False, False), add="+")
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
            self._sync_switch(False)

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
            self._pointer(False, False)
            self._sync_switch(False)

    def _pointer(self, hot, pressed):
        self._hot, self._pressed = hot, pressed and self._enabled
        stretch = self._travel if self._pressed and self._animation_enabled and not self._motion.reduce_motion else 0.
        self._to(stretch, True, .095 if pressed else .24, channel="stretch", frame=self._stretch_frame,
                 start=self._stretch_px, easing=ease_out_cubic if pressed else ease_out_back_soft)
        self._frame(self._current)

    def _stretch_frame(self, size):
        self._stretch_px = max(0., size) if self._animation_enabled and not self._motion.reduce_motion else 0.
        self._frame(self._current)

    def _tint_frame(self, fraction):
        self._tint = clamp01(fraction)
        self._frame(self._current)

    def _sync_switch(self, animate):
        target = float(self._var.get())
        if hasattr(self, "_tint"):
            self._to(target, animate, .18, channel="track", frame=self._tint_frame, start=self._tint)
        self._to(target, animate, .24, easing=ease_out_back_soft)

    def set_animation_enabled(self, enabled):
        super().set_animation_enabled(enabled)
        if not enabled:
            self._stretch_frame(0.)

    def _toggle(self, _=None):
        if hasattr(self, "_hot"):
            self._pointer(self._hot, False)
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
                self._sync_switch(self._enabled and target != old)

    def apply_theme(self, palette):
        self._palette = palette
        self.configure(bg=palette.get(self._bg_key, palette["card"]))
        self._sync_switch(False)

    def _frame(self, value):
        p = self._palette
        w, h = self._sw_w, self._sw_h
        tone = mix_color(p["switch_off"], p["switch_on"], self._tint) if self._enabled else p["border"]
        if self._hot and self._enabled:
            tone = mix_color(tone, p["text"], .08)
        edge = p["focus_ring"] if self._focused else ""
        self._track = self.surface(self._track, (1, 1, w-1, h-1), (h-2)//2, tone, edge, 2,
                                   slot="track", live=0 < self._tint < 1)
        pad = max(3, round(h * .13))
        extra = round(self._stretch_px)
        x = round((w-h-extra)*value) + pad
        fill = p["switch_thumb"] if self._enabled else p["muted"]
        if self._thumb is not None and not extra and self._thumb_face == (fill, 0):
            self.coords(self._thumb, x, pad)
        else:
            self._thumb = self.surface(self._thumb, (x, pad, x+h-2*pad+extra, h-pad),
                                       h//2, fill, slot="thumb", live=bool(extra))
        self._thumb_face = fill, extra


class SegmentedControl(Motion, SoftCanvas):
    """A single native-text segmented control with a sliding selected surface."""

    def __init__(self, master, options, value="", command=None, bg_key="card", allow_reselect=False,
                 *, focus_on_click=False):
        super().__init__(master, bd=0, highlightthickness=0, takefocus=True, cursor="hand2")
        self._items = dict(options)
        self._keys = tuple(self._items)
        self._value = value
        self._command = command
        self._allow_reselect = allow_reselect
        self._focus_on_click = focus_on_click
        self._bg_key = bg_key
        self._option_padding = None
        self._layout_job = self._pending_width = None
        self._hover = self._pressed = None
        self._focused = False
        self._palette = THEMES["dark"]
        self._metrics = []
        self._labels = []
        self._tray = self._slider = self._geometry_now = None
        self._slider_box = None
        self._dpi = max(1., self.winfo_fpixels("1i") / 96)
        self._inset = round(4*self._dpi)
        self._init_motion(self._index())
        self._layout()
        self.bind("<Configure>", self._queue_layout)
        self.bind("<Unmap>", self._cancel_layout, add="+")
        self.bind("<Map>", self._queue_layout, add="+")
        self.bind("<Left>", lambda _: self._move(-1))
        self.bind("<Right>", lambda _: self._move(1))
        if focus_on_click and self._keys:
            self.bind("<Home>", lambda _: self._select(self._keys[0]))
            self.bind("<End>", lambda _: self._select(self._keys[-1]))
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

    def _cancel_layout(self, _event=None):
        if self._layout_job is not None:
            self.after_cancel(self._layout_job)
        self._layout_job = self._pending_width = None
        if self._pressed is not None or self._hover is not None:
            self._pressed = None
            self._set_hover(None)

    def _queue_layout(self, event=None):
        if not self.winfo_viewable():
            return
        raw = getattr(event, "width", None)
        width = raw if isinstance(raw, int) else self.winfo_width()
        if width <= 1 or width == self._pending_width or (width == self._actual and self._layout_job is None):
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
        # The old pixel target is invalid after text, width or DPI changes.
        if self._animating or "base" in self._motion_endpoints:
            self.cancel_motion("base", settle=True)
        self._reserve_slider()
        self._draw()

    def _reserve_slider(self):
        width = max((w for _, w in self._metrics), default=1)
        self.prepare_live("slider", round(width*1.04)+2, self._height)

    def _draw(self):
        p = self._palette
        try:
            bg = self.master.cget("bg")
        except tk.TclError:
            bg = p[self._bg_key]
        if self.cget("bg") != bg:
            self.configure(bg=bg)
        radius = min(round(11*self._dpi), self._height//2)
        dark = p["name"] == "dark"
        tray_bg = p["card_alt"] if dark else mix_color(p["card_alt"], p["text"], .04)
        edge = p["active_border"] if self._focused else (p["border_subtle"] if dark else p["border"])
        self._tray = self.stamp(0, 0, art.round_rect, self._actual, self._height, radius, tray_bg,
                                edge, 1, item=self._tray)
        if not self._animating:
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
        if key == self._pressed == self._hover:
            return self._palette["chart"]
        return self._palette["text" if key in (self._value, self._hover) else "muted"]

    def _geometry_at(self, position):
        index = max(0, min(int(position), len(self._metrics)-1))
        start, end = self._metrics[index], self._metrics[min(index+1, len(self._metrics)-1)]
        t = clamp01(position-index)
        left, width = (interpolate_number(a, b, t) for a, b in zip(start, end, strict=True))
        return left + width/2, width

    def _paint_slide(self, value):
        self._current, center, span = value
        self._frame(self._current, (center, span))

    def _frame(self, position, geometry=None):
        if not self._metrics or self._value not in self._keys:
            if self._slider is not None:
                self.delete(self._slider)
            self._slider = self._geometry_now = self._slider_box = None
            return
        center, span = geometry or self._geometry_at(position)
        w = max(1, min(self._actual-2, round(span)))
        left = min(self._actual-w-1, max(1, round(center-w/2)))
        self._geometry_now = center, span
        dy = round(3*self._dpi)
        old_box, self._slider_box = self._slider_box, (left, dy, w)
        if self._animating and old_box and old_box[1:] == (dy, w):
            # Most settings cells share a width. Move the existing image
            # and skip even that Tcl call when the rounded pixel is unchanged.
            if left != old_box[0]:
                self.coords(self._slider, left, dy)
            return
        args = (w, self._height-2*dy+2, round(8*self._dpi), *raised_colors(self._palette))
        first = self._slider is None
        if position == self._goal and not self._animating:
            self._slider = self.stamp(left, dy, art.raised_pill, *args, item=self._slider)
        else:
            self._slider = self.live_stamp("slider", self._slider, left, dy, args,
                                           lambda: art.raised_pill(*args, cache=False))
        if first and self._labels:
            self.tag_lower(self._slider, self._labels[0])

    def _at(self, x):
        return next((k for k, (left, w) in zip(self._keys, self._metrics) if left <= x < left+w), None)

    def _press(self, event):
        self._pressed = self._at(event.x)
        self._set_hover(self._pressed, force=True)

    def _release(self, event):
        key, self._pressed = self._pressed, None
        target = self._at(event.x) if _release_inside(self, event) and not parked(self) else None
        self._set_hover(target, force=True)
        if key is not None and target == key:
            if self._focus_on_click and not self._focused:
                self.focus_set()
            self._select(key)

    def _over(self, event):
        self._set_hover(self._at(event.x) if 0 <= event.y < self._height else None)

    def _leave(self, _):
        self._set_hover(None)

    def _set_hover(self, val, *, force=False):
        old, self._hover = self._hover, val
        if force or val != old:
            for key, item in zip(self._keys, self._labels):
                if key == val or key == old:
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
        self._goal = self._index()
        self._reserve_slider()
        if (self._goal >= 0 and self._geometry_now and self._animation_enabled
                and not self._motion.reduce_motion and self.winfo_viewable()):
            # Move the center and width together without visiting intervening
            # cells. The logical index remains available to legacy Motion users.
            self._motion.spring(self, "base", (self._current, *self._geometry_now),
                                (self._goal, *self._geometry_at(self._goal)), frame=self._paint_slide)
        else:
            self.cancel_motion("base", settle=True)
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
    _live_panel = True

    def __init__(self, master, key, command=None):
        super().__init__(master, radius=24, cursor="hand2")
        self.key = key
        self._selected = self._hovered = self._pressed = False
        self._sink = 0.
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
            w.bind("<ButtonPress-1>", self._press_chip)
            w.bind("<ButtonRelease-1>", self._on_click)
        self.bind("<Unmap>", self._reset_chip, add="+")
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
        shift = round(self._sink)
        self.label.pack(padx=(9+diff//2, 9+diff-diff//2), pady=(6+shift, 6-shift))

    def _press_chip(self, _):
        if self._enabled:
            self._depth(True)
            self._refresh(True)

    def _reset_chip(self, _):
        self._hovered = False
        self._depth(False)
        self._refresh(False)

    def _depth(self, pressed):
        self._pressed = pressed
        self._to(float(pressed), True, .075 if pressed else .165,
                 start=self._sink, channel="press", frame=self._move_label,
                 easing=ease_out_cubic if pressed else ease_out_back_soft)

    def _move_label(self, value):
        shift = round(value)
        self._sink = value
        self.label.pack_configure(pady=(6+shift, 6-shift))

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        if not self._enabled:
            self._hovered = self._pressed = False
            self.cancel_motion("press")
            self._move_label(0.)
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
            self._depth(False)
            self._refresh(True)

    def _on_click(self, _=None):
        self._depth(False)
        self._refresh(True)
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
            bg = mix_color(p["primary_container"], p["chart"], .025 if self._hovered else 0)
        else:
            bg = p["card_hover"] if self._hovered else p["card_alt"]
        if self._pressed:
            bg = mix_color(bg, p["text"], .035)
        self._to((bg,), animate, .075 if self._pressed else .15 if self._hovered else .165)

    def _frame(self, colors):
        p, bg = self._palette, colors[0]
        fg = p["on_primary_container" if self._selected else "text" if self._hovered else "muted"]
        edge = p["active_border"] if self._selected and self._enabled else p["border"] if self._hovered else ""
        self.panel(bg, edge, focus=p["active_border"], live=colors != self._goal)
        self.label.configure(bg=bg, fg=fg if self._enabled else p["subtle"])


class NavRailItem(Motion, tk.Frame):
    """Rounded sidebar button with static text during state transitions."""

    def __init__(self, master, icon_text, label_text, command=None):
        super().__init__(master, bd=0, cursor="hand2")
        self._selected = self._hovered = self._focused = False
        self._pointer_focus = False
        self._command = command
        self._palette = THEMES["dark"]
        self._init_motion()
        self.pill = RoundPanel(self, radius=15, cursor="hand2", takefocus=False)
        self.pill._live_panel = True
        self.pill.pack(fill="x", padx=10, pady=2)
        self._glyph = icon_text
        self._edge = round(max(1, self.winfo_fpixels("1i") / 96) * 19)
        self.icon_lbl = SoftCanvas(self.pill, bd=0, highlightthickness=0, width=self._edge, takefocus=False,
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
        for key in ("Up", "Down", "Home", "End"):
            self.bind(f"<{key}>", self._focus_neighbor)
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
        self._pointer_focus = False
        self._frame(self._current)

    def _focus_neighbor(self, event):
        # The inventory and subscription entries are added after the other
        # pages. Follow the displayed order and let Enter/Space open a page.
        items = [w for w in self.master.pack_slaves()
                 if isinstance(w, NavRailItem) and w.winfo_viewable()]
        if self in items:
            index = items.index(self)
            target = {"Home": 0, "End": -1, "Up": index-1, "Down": (index+1) % len(items)}
            items[target[event.keysym]].focus_set()
        return "break"

    def _on_enter(self, _=None):
        if not self._hovered:
            self._hovered = True
            self._refresh(True)

    def _on_leave(self, event=None):
        if event is None or not _inside_parent(self, event):
            self._hovered = False
            self._refresh(True)

    def _on_click(self, event=None):
        if self._command and _release_inside(self, event):
            if getattr(event, "num", None) == 1:
                self._pointer_focus = True
                if self._focused:
                    self._frame(self._current)
                else:
                    self.focus_set()
            self._command()

    def set_selected(self, selected: bool, *, animate=True):
        if selected != self._selected:
            self._selected = bool(selected)
            self._refresh(animate)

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
        self._to((bg,), animate, .18)

    def _frame(self, colors):
        bg, p = colors[0], self._palette
        ring = self._focused and not self._pointer_focus
        self.pill.panel(bg if bg != p["rail"] or ring else "",
                        p["active_border"] if ring else "", outside=p["rail"], live=colors != self._goal)
        self.icon_lbl.configure(bg=bg)
        self.text_lbl.configure(bg=bg)


class PageSwap:
    """Keep the previous paint in place while Tk re-packs a visible subtree."""

    def __init__(self):
        self._covers = {}
        self._pending = {}
        self._busy = False

    def _uncover(self, host):
        cover = self._covers.get(host)
        if cover is not None:
            cover.place_forget()

    def _destroyed(self, event):
        host = event.widget
        self._covers.pop(host, None)
        token = self._pending.pop(host, None)
        if token is not None:
            host.after_cancel(token)

    def _settle(self, host, after_layout):
        self._pending.pop(host, None)
        try:
            if host not in self._covers or not host.winfo_viewable():
                return
            # A single idle callback can precede the Map of grandchildren.
            # Drain only layout/paint before uncovering, never timers, keys
            # or new pointer input. An idle callback can also destroy a host.
            host.update_idletasks()
            if host not in self._covers or host in self._pending:
                return
            for ready in after_layout:
                ready()
            if host in self._covers and host not in self._pending:
                PaintSurface.prepare_visible(host)
        finally:
            if host not in self._pending:
                self._uncover(host)

    @contextmanager
    def hold(self, host, *, enabled=True, defer=False, front=None):
        # Opening a particular settings tab from another page is one swap.
        if not enabled or self._busy or not host.winfo_viewable():
            yield
            return
        if front is not None and host not in self._pending:
            # A background-less Tk frame preserves ordinary sibling pixels
            # but hides a separately composited child. Keep that real child
            # on top through layout instead. Do not dispatch user input
            # while it is being retired, even in the deferred page path.
            self._busy = True
            try:
                with front as previous:
                    after_layout = []
                    yield after_layout
                    if parked(previous) and previous.winfo_exists():
                        previous.lift()
                    if host.winfo_exists():
                        host.update_idletasks()
                    if host.winfo_exists():
                        for ready in after_layout:
                            ready()
                        if host.winfo_exists():
                            PaintSurface.prepare_visible(host)
            finally:
                self._busy = False
            return
        cover = self._covers.get(host)
        if cover is None:
            # A borderless frame with no background does not paint over the
            # old pixels. No screen capture, copied text or extra focus stop.
            cover = tk.Frame(host, bg="", bd=0, highlightthickness=0, takefocus=False)
            self._covers[host] = cover
            host.bind("<Destroy>", self._destroyed, add="+")
        self._busy = True
        pending = self._pending.pop(host, None)
        try:
            if pending is not None:
                host.after_cancel(pending)
            else:
                cover.place(x=0, y=0, relwidth=1, relheight=1)
                cover.lift()
                # Map before unmapping the outgoing page so it cannot flash.
                host.update_idletasks()
            after_layout = [] if defer else None
            yield after_layout
            if host not in self._covers:
                return
            if defer:
                # Let Tk batch geometry after the input handler returns.
                # A new destination takes over the still-mapped cover.
                self._pending[host] = host.after_idle(self._settle, host, after_layout)
            else:
                host.update_idletasks()
                if host in self._covers:
                    PaintSurface.prepare_visible(host)
        finally:
            self._busy = False
            if host not in self._pending:
                self._uncover(host)


class NavRail:
    """A movable AA capsule within the rail's existing leading gutter."""
    def __init__(self, rail, items):
        self.rail = rail
        self.items = dict(items) if hasattr(items, "items") else dict(enumerate(items))
        self.clock = MotionClock.for_widget(rail)
        self._selected = self._layout = self._position = None
        self._enabled = system_animations_enabled()
        self._closed = False
        self._palette = THEMES["dark"]
        self.track = SoftCanvas(rail, width=5, bd=0, highlightthickness=0, takefocus=False)
        self._bar = self._bar_y = None
        self._destination = None
        self._drawn_page = None
        self._instant = False
        self._bindings = []
        self._notices = {}
        for widget in (rail, *self.items.values()):
            for event in ("<Map>", "<Configure>", "<Unmap>"):
                token = widget.bind(event, self._arrange, add="+")
                self._bindings.append((widget, event, token))
        self._bindings.append((rail, "<Destroy>", rail.bind("<Destroy>", self._destroyed, add="+")))
        self.apply_theme(self._palette)

    def _destroyed(self, event):
        if event.widget is self.rail:
            self.destroy()

    def _arrange(self, event):
        if self._closed:
            return
        if event.widget is self.rail and not self.rail.winfo_viewable():
            self._cancel()
            self._position = None
        else:
            self.relayout()

    def _cancel(self):
        if self._layout is not None:
            self.rail.after_cancel(self._layout)
            self._layout = None
        self.clock.cancel(self.rail, "rail")

    def select(self, page_id, *, animate=True):
        if page_id not in self.items:
            raise KeyError(page_id)
        if any(item._focused and key != page_id for key, item in self.items.items()):
            # A focused rail button must not retain an outline (or receive
            # Space) for the previous page after mouse/shortcut navigation.
            self.items[page_id].focus_set()
        self._selected = page_id
        for key, item in self.items.items():
            item.set_selected(key == page_id, animate=animate and self._enabled)
        self.relayout(immediate=not animate)

    def relayout(self, *, immediate=False):
        if self._closed or not self.rail.winfo_viewable():
            return
        # A Configure event in the same idle batch must not undo a request
        # for an immediate restore, e.g. after showing the window again.
        self._instant = immediate or (self._layout is not None and self._instant)
        if self._layout is None:
            self._layout = self.rail.after_idle(self._commit)

    def _commit(self):
        self._layout = None
        item = self.items.get(self._selected)
        if self._closed:
            return
        if not item or not item.winfo_exists() or not item.winfo_viewable():
            self.clock.cancel(self.rail, "rail")
            self.track.place_forget()
            self._position = None
            return
        scale = max(1., self.rail.winfo_fpixels("1i")/96)
        gutter = self.rail.winfo_pixels(item.pill.pack_info().get("padx", 5))
        self._thickness = max(3, min(round(5*scale), gutter-1))
        self._length = max(4, min(item.winfo_height()-4, round(27*scale)))
        self.track.place(x=max(2, gutter-self._thickness), y=0, width=self._thickness, relheight=1)
        self.track.tk.call("raise", self.track._w)
        self._bar = self.track.surface(self._bar, (0, 0, self._thickness, self._length),
                                       self._thickness//2, self._palette["chart"])
        self._bar_y = None
        if self._position is not None:
            self._draw(self._position)
        y = item.winfo_rooty()-self.rail.winfo_rooty()+item.winfo_height()/2
        changed = self._selected != self._drawn_page
        self._drawn_page = self._selected
        moving = self.clock._lookup((self.rail, "rail")) is not None
        # Only a real page change moves independently of its label. Responsive
        # layout, DPI and theme changes move the label and marker together.
        if self._position is None or not self._enabled or self._instant or (
                not changed and (self._destination != y or not moving)):
            self.clock.cancel(self.rail, "rail")
            self._draw(y)
        elif self._destination != y or not moving:
            self.clock.spring(self.rail, "rail", self._position, y, frame=self._draw)
        self._destination = y

    def _draw(self, y):
        self._position = y
        pixel = round(y-self._length/2)
        if pixel != self._bar_y:
            self.track.coords(self._bar, 0, pixel)
            self._bar_y = pixel

    def set_notice(self, page_id, tone=None):
        item = self.items[page_id]
        if page_id in self._notices:
            item.icon_lbl.delete("rail-notice")
            del self._notices[page_id]
        if tone:
            self._notices[page_id] = tone
            x = item._edge-3
            dot = draw_dot(item.icon_lbl, x, 3, 3, self._palette[tone], tags="rail-notice")
            item.icon_lbl.itemconfigure(dot, state="disabled")

    def apply_theme(self, palette):
        self._palette = palette
        self.track.configure(bg=palette["rail"])
        self.track._palette = palette
        if self._bar is not None and getattr(self, "_thickness", 0) and getattr(self, "_length", 0):
            self._bar = self.track.surface(self._bar, (0, 0, self._thickness, self._length),
                                           self._thickness//2, palette["chart"])
            self._bar_y = None
            if self._position is not None:
                self._draw(self._position)
        for item in self.items.values():
            item.apply_theme(palette)
        for key, tone in tuple(self._notices.items()):
            self.set_notice(key, tone)
        self.relayout(immediate=True)

    def set_animation_enabled(self, enabled):
        self._enabled = bool(enabled)
        for item in self.items.values():
            item.set_animation_enabled(enabled)
        if not enabled:
            self._cancel()
            self._instant = True
            if self.rail.winfo_viewable():
                self._commit()

    def destroy(self):
        if self._closed:
            return
        self._closed = True
        self._cancel()
        for widget, event, token in self._bindings:
            if widget.winfo_exists():
                widget.unbind(event, token)
        self._bindings.clear()
        if self.track.winfo_exists():
            self.track.destroy()
        self.items.clear()


class CardFrame(RoundPanel):
    """A grouped native form with antialiased outer corners."""

    _stretch = True

    def __init__(self, master, padx=14, pady=12, *, table_inset=False):
        super().__init__(master, radius=17, takefocus=False)
        self.body = tk.Frame(self, bd=0)
        self.inset_x, self.inset_y = padx+1, pady+1
        if table_inset:
            radius = round(self._radius*self._panel_scale)
            safe = ceil(radius*(1-1/sqrt(2)))+1
            self.inset_x = max(safe, round(7*self._panel_scale), self.inset_x)
            self.inset_y = max(safe, round(8*self._panel_scale), self.inset_y)
        self.body.pack(fill="both", expand=True, padx=self.inset_x, pady=self.inset_y)
        self._palette = THEMES["dark"]

    def apply_theme(self, palette):
        self._palette = palette
        self.panel(palette["card"], palette["border"], outside=palette["bg"])
        self.body.configure(bg=palette["card"])


@dataclass(frozen=True, slots=True)
class _Notice:
    key: object
    message: str
    tone: str
    detail: str
    action: object = field(repr=False)
    op_id: object = field(repr=False)
    timeout_ms: int | None

    @property
    def priority(self):
        level = {"info": 0, "success": 1, "warn": 2, "error": 4}[self.tone]
        return max(3, level) if self.action else level


class ActionToast(SoftCanvas):
    """One opaque in-window card, with no focusable or transparent children."""
    def __init__(self, master, manager):
        super().__init__(master, bd=0, highlightthickness=0, takefocus=False)
        self.manager = manager
        self._action_box = self._press_token = None
        self._progress = None
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._hover)
        self.bind("<Enter>", lambda _: manager.pause("hover"))
        self.bind("<Leave>", self._leave)

    def _leave(self, _):
        self._press_token = None
        self.configure(cursor="")
        self.manager.resume("hover")

    def _hit(self, event):
        if self._action_box:
            x, y, r, b = self._action_box
            return x <= event.x < r and y <= event.y < b
        return False

    def _hover(self, event):
        self.configure(cursor="hand2" if self._hit(event) else "")

    def _press(self, event):
        self._press_token = self.manager.current if self._hit(event) else None
        return "break"

    def _release(self, event):
        notice, self._press_token = self._press_token, None
        if notice and notice is self.manager.current and self._hit(event):
            self.manager.dismiss(key=notice.key, immediate=True)
            notice.action[1]()
        return "break"

    def draw(self, notice, palette, width):
        self._palette = p = palette
        self._action_box = self._press_token = None
        self.delete("all")
        s = max(1., self.winfo_fpixels("1i")/96)
        px = lambda value: round(value*s)
        fg = p["danger" if notice.tone == "error" else "chart" if notice.tone == "info" else notice.tone]
        bg = p["card_elevated"]
        line = max(px(21), int(self.tk.call("font", "metrics", FONT_BOLD, "-linespace")))
        height = 2*px(13) + line*(2 if notice.detail else 1)
        self.configure(width=width, height=height, bg=p["bg"])
        self._bounds = (0, 0, width, height)
        self._radius = min(px(13), width//2, height//2)
        self._accent = fg
        self.prepare_live("toast", width, height)
        self._panel = None
        self._light(self.manager._brightness)
        self.surface(None, (px(4), self._radius, px(7), height-self._radius), px(2), fg)
        icon = {"success": "check", "error": "danger"}.get(notice.tone, notice.tone)
        stroke_icon(self, icon, px(13), px(13)+(line-px(19))/2, px(19), fg)
        left, end = px(41), width-px(13)
        if notice.action:
            label = notice.action[0]
            measure = lambda t: int(self.tk.call("font", "measure", FONT_SM, t))
            label = fit_text(measure, label, max(0, width//3-px(12)))
            button_w = measure(label)+px(16)
            cy = height//2
            self._action_box = end-button_w, cy-px(15), end, cy+px(15)
            self.surface(None, self._action_box, px(13), p["primary_container"],
                         mix_color(p["primary_container"], p["active_border"], .25))
            self.create_text(end-button_w/2, cy, text=label, font=FONT_SM, fill=p["on_primary_container"])
            end -= button_w+px(9)
        for i, (value, font, color) in enumerate(((notice.message, FONT_BOLD, p["text"]),
                                                  (notice.detail, FONT_SM, p["muted"]))):
            if value:
                title = fit_text(lambda t: int(self.tk.call("font", "measure", font, t)), value, end-left)
                self.create_text(left, px(13)+line*(i+.5), anchor="w", text=title, fill=color, font=font)
        self._left = self._radius+1
        self._length, self._bottom = max(0, width-2*self._left), height-4
        self._progress = self.create_rectangle(self._left, height-4, width-self._left, height-2, width=0,
                                               fill=fg, state="hidden")

    def _light(self, fraction):
        self.manager._brightness = fraction
        p = self._palette
        base = p["card_elevated"]
        tint = "#ffffff" if p["name"] == "dark" else p["chart"]
        fill = mix_color(base, tint, fraction*.038)
        edge = mix_color(p["border"], self._accent, .42+.3*fraction)
        self._panel = self.surface(self._panel, self._bounds, self._radius, fill, edge,
                                   slot="toast", live=0 < fraction < 1,
                                   top_highlight=mix_color(fill, "#ffffff", .12))

    def progress(self, fraction):
        self.coords(self._progress, self._left, self._bottom,
                    self._left+round(self._length*clamp01(fraction)), self._bottom+2)
        self.itemconfigure(self._progress, state="disabled" if fraction > 0 else "hidden")


class ToastManager:
    """Last Esc consumer. action=(caption, callback). A zero timeout is sticky."""
    def __init__(self, master, palette=None, *, managed=False):
        self.master = master
        self.palette = palette or getattr(master._root(), "_art_theme", THEMES["dark"])
        self.clock = MotionClock.for_widget(master)
        self.current = self._timer = self._started = None
        self._remaining = self._duration = 0.
        self._serial = 0
        self._paused = set() if master.winfo_viewable() else {"hidden"}
        self._queue = OrderedDict()
        self._enabled = system_animations_enabled()
        self._closed = False
        self._offset = self._brightness = 0.
        self._scale = max(1., master.winfo_fpixels("1i")/96)
        self._enter_pending = False
        self.toast = ActionToast(master, self)
        self._width = None
        events = [("<Configure>", self._resize), ("<Destroy>", self._destroyed)]
        if not managed:
            events.extend((("<Map>", self._map), ("<Unmap>", self._unmap)))
        self._bindings = [(seq, master.bind(seq, fn, add="+")) for seq, fn in events]

    def _map(self, event):
        if event.widget is self.master:
            self.resume("hidden")

    def _unmap(self, event):
        if event.widget is self.master:
            self.pause("hidden")

    def _destroyed(self, event):
        if event.widget is self.master:
            self.destroy()

    def _resize(self, event):
        if event.widget is self.master and self.current:
            self._render()

    def _render(self, force=False):
        if not self.current or self._closed:
            return
        s = max(1., self.master.winfo_fpixels("1i")/96)
        available = self.master.winfo_width()
        width = min(round(420*s), max(1, available-round(32*s))) if available > 1 else round(360*s)
        if force or width != self._width:
            self._width = width
            self.toast.draw(self.current, self.palette, width)
            self._progress()
        self._scale = s
        self.toast.place(relx=1, rely=1, x=-round(16*s), y=round((self._offset-16)*s), anchor="se")
        self.toast.tk.call("raise", self.toast._w)

    def _move(self, offset):
        self._offset = offset
        if not self._closed:
            self.toast.place_configure(y=round((offset-16)*self._scale))

    def _enter(self):
        if self._enter_pending and self.current and "hidden" not in self._paused:
            self._enter_pending = False
            if self._enabled and not self.clock.reduce_motion:
                self.clock.tween(self.master, "toast-enter", self._offset, 0., duration=.30,
                                 easing=ease_out_back_soft, frame=self._move)
            else:
                self._move(0.)

    def _exit(self, value):
        if value >= 1:
            self.toast.place_forget()
            self._offset = 0.
        else:
            self._move(self._exit_from + (self._exit_to-self._exit_from)*value**3)

    def _cancel_visuals(self):
        for channel in ("toast-enter", "toast-exit", "toast-hover"):
            self.clock.cancel(self.master, channel)
        if self.current and not self._closed:
            self._move(0.)
        elif not self._closed:
            self.toast.place_forget()

    def _illuminate(self):
        if not self.current or "hidden" in self._paused:
            return
        target = float("hover" in self._paused)
        self.clock.tween(self.master, "toast-hover", self._brightness, target,
                         duration=.12 if self._enabled else 0., frame=self.toast._light)

    def _progress(self):
        if self._duration and self._enabled and not self.clock.reduce_motion:
            self.toast.progress(self.remaining_ms/1000/self._duration)
        else:
            self.toast.progress(0.)

    @property
    def remaining_ms(self):
        elapsed = _clock()-self._started if self._started is not None else 0.
        return max(0., self._remaining-elapsed)*1000

    def show(self, key, message, *, tone="info", detail="", action=None, op_id=None, timeout_ms=None):
        if self._closed:
            return False
        if tone not in ("info", "success", "warn", "error"):
            raise ValueError("Unknown toast tone")
        if action is not None and not (isinstance(action, tuple) and len(action) == 2
                                       and isinstance(action[0], str) and callable(action[1])):
            raise ValueError("action must be a (label, callback) pair")
        if not isinstance(message, str) or not isinstance(detail, str):
            raise TypeError("Toast requires UI text")
        notice = _Notice(key, message, tone, detail, action, op_id, timeout_ms)
        current = self.current
        if current and current.key == key:
            if isinstance(current.op_id, int) and isinstance(op_id, int) and op_id < current.op_id:
                return False
            if current.priority >= 3 and notice.priority < current.priority and (
                    op_id is None or op_id != current.op_id):
                return False
        if current and current.key != key:
            if current.priority > notice.priority or current.priority == notice.priority >= 3:
                if notice.priority >= 2:
                    self._queue[key] = notice
                return False
            if current.priority >= 2:
                self._queue[current.key] = current
        self._queue.pop(key, None)
        self._stop()
        self._cancel_visuals()
        self.current = notice
        self._brightness = float("hover" in self._paused)
        self._enter_pending = True
        self._offset = 22. if self._enabled and not self.clock.reduce_motion else 0.
        if timeout_ms is None:
            timeout_ms = 0 if action else {"info": 3500, "success": 2600, "warn": 5500, "error": 0}[tone]
        self._duration = self._remaining = max(0, timeout_ms)/1000
        self._render(True)
        self._start()
        return True

    def update(self, key, **changes):
        if not self.current or self.current.key != key:
            return False
        if "op_id" in changes and changes["op_id"] != self.current.op_id:
            return False
        n = replace(self.current, **changes)
        return self.show(key, n.message, tone=n.tone, detail=n.detail, action=n.action,
                         op_id=n.op_id, timeout_ms=n.timeout_ms)

    def _stop(self):
        self._serial += 1
        self.clock.cancel(self.master, self)
        if self._timer is not None:
            self.master.after_cancel(self._timer)
            self._timer = None
        self._remaining = self.remaining_ms/1000
        self._started = None

    def _start(self):
        if not self.master.winfo_viewable():
            self._paused.add("hidden")
            return
        self._enter()
        if self._paused or not self.current or not self._duration:
            return
        if self._timer is None:
            self._started = _clock()
            serial = self._serial
            self._timer = self.master.after(max(1, round(self._remaining*1000)), lambda: self._expire(serial))
        # A Map arriving before the interpreter resumes can restore just the timer.
        if self.clock._lookup((self.master, self)) is None:
            self._animate()

    def _animate(self):
        self.clock.cancel(self.master, self)
        if self._enabled and self._timer and not self.clock.reduce_motion:
            seconds = self.remaining_ms/1000
            self.clock.tween(self.master, self, seconds/self._duration, 0., duration=seconds,
                             easing=clamp01, frame=self.toast.progress)
        else:
            self._progress()

    def _expire(self, serial):
        if serial == self._serial and not self._paused and self.current:
            self._timer = None
            self.dismiss()

    def pause(self, reason="manual"):
        if not self._paused:
            self._stop()
            if self.current:
                self._progress()
        self._paused.add(reason)
        if reason == "hidden":
            self._cancel_visuals()
            self._paused.discard("hover")
            if self.current:
                self.toast._light(0.)
        elif reason == "hover":
            self._illuminate()

    def resume(self, reason="manual"):
        self._paused.discard(reason)
        if not self._closed:
            if reason == "hidden" and self.current and self.master.winfo_width() > 1:
                self._render()
            elif reason == "hover":
                self._illuminate()
            self._start()

    def clear_resolved_error(self, key, operation_id):
        """A later verified retry can retire its own sticky error, including a queued one."""
        notice = self.current if self.current and self.current.key == key else self._queue.get(key)
        if (not notice or notice.tone != "error" or notice.action is not None
                or type(notice.op_id) is not int or type(operation_id) is not int
                or notice.op_id >= operation_id):
            return False
        return self.dismiss(key=key, immediate=True)

    def dismiss(self, *, key=None, immediate=False):
        if key is not None and (not self.current or self.current.key != key):
            return self._queue.pop(key, None) is not None
        if not self.current:
            return False
        was_hovered = "hover" in self._paused
        self._stop()
        self.current = None
        self._enter_pending = False
        self.clock.cancel(self.master, "toast-enter")
        self.clock.cancel(self.master, "toast-hover")
        if self._queue:
            n = max(self._queue.values(), key=lambda item: item.priority)
            if not was_hovered:
                self._paused.discard("hover")
            self.show(n.key, n.message, tone=n.tone, detail=n.detail, action=n.action,
                      op_id=n.op_id, timeout_ms=n.timeout_ms)
        else:
            self._paused.discard("hover")
            if immediate or not self._enabled or self.clock.reduce_motion or not self.clock._visible(self.master):
                self.toast.place_forget()
            else:
                self._exit_from = self._offset
                self._exit_to = self.toast.winfo_reqheight()/self._scale+18
                self.clock.tween(self.master, "toast-exit", 0., 1., duration=.20,
                                 easing=clamp01, frame=self._exit)
        return True

    def dismiss_if_unconsumed(self, consumed=False):
        return bool(not consumed and self.current and self.dismiss())

    def set_animation_enabled(self, enabled):
        self._enabled = bool(enabled)
        if not enabled:
            self._cancel_visuals()
            if self.current:
                self.toast._light(float("hover" in self._paused))
        if self.current:
            self._animate()

    def apply_theme(self, palette):
        self.palette = palette
        self._render(True)

    def destroy(self):
        if self._closed:
            return
        self._closed = True
        self._stop()
        self._cancel_visuals()
        self.current = None
        self._queue.clear()
        if self.master.winfo_exists():
            for sequence, token in self._bindings:
                self.master.unbind(sequence, token)
        self._bindings.clear()
        if self.toast.winfo_exists():
            self.toast.destroy()
        self.toast.manager = None


@dataclass(frozen=True, slots=True)
class SwitchTarget:
    """Public opaque handles allocated by the app, never aliases or source paths."""
    mode: str
    session_id: int
    group_id: int
    node_id: int

    def __post_init__(self):
        if self.mode not in ("classic", "independent", "standalone") or not all(
                type(v) is int for v in (self.session_id, self.group_id, self.node_id)):
            raise ValueError("Use a mode and opaque integer IDs")

    @property
    def scope(self):
        return self.mode, self.session_id, self.group_id


class InternalSwitchReceipt:
    """Private in-memory evidence. Deliberately neither a dataclass nor pickleable."""
    __slots__ = ("operation_id", "target", "source_token", "generation", "session",
                 "launch_kind", "started_at")

    def __init__(self, operation_id, target, *, source_token, generation, session, launch_kind):
        if type(operation_id) is not int or operation_id <= 0 or type(target) is not SwitchTarget:
            raise ValueError("Expected a positive operation serial and a SwitchTarget")
        if source_token is None or session is None or not launch_kind:
            raise ValueError("Missing operation provenance")
        for name, value in (("operation_id", operation_id), ("target", target), ("source_token", source_token),
                            ("generation", generation), ("session", session), ("launch_kind", launch_kind),
                            ("started_at", _clock())):
            object.__setattr__(self, name, value)

    def __setattr__(self, name, value):
        raise AttributeError("Receipt is immutable")

    def __delattr__(self, name):
        raise AttributeError("Receipt is immutable")

    def __repr__(self):
        return "<InternalSwitchReceipt redacted>"

    def __reduce_ex__(self, protocol):
        raise TypeError("Private switch receipts cannot be serialized")


_SWITCH_TONES = {"switching": "chart", "confirmed": "success", "pending_verify": "warn",
                 "failed": "danger", "partial_saved": "warn"}


@dataclass(frozen=True, slots=True)
class SwitchFeedbackView:
    operation_id: int
    target: SwitchTarget
    phase: str

    def __post_init__(self):
        if (type(self.operation_id) is not int or self.operation_id <= 0 or
                type(self.target) is not SwitchTarget or self.phase not in _SWITCH_TONES):
            raise ValueError("Invalid switch projection")


class SwitchFeedbackStore:
    """UI-thread coordinator. Only a current readback can establish success.

    Subscribers receive (operation_id, view), with None for a scoped removal.
    Use a new, strictly increasing operation serial for every accepted launch.
    """
    def __init__(self):
        self._latest = 0
        self._records = {}
        self._active = {}
        self._subscribers = []

    def subscribe(self, callback):
        self._subscribers.append(callback)
        def unsubscribe():
            if callback in self._subscribers:
                self._subscribers.remove(callback)
        return unsubscribe

    def _notify(self, op_id, view):
        for callback in tuple(self._subscribers):
            if self.view(op_id) is not view:
                break
            if callback in self._subscribers:
                callback(op_id, view)
        return view

    def view(self, operation_id):
        record = self._records.get(operation_id)
        return record[1] if record else None

    def begin(self, receipt):
        _main_thread()
        if type(receipt) is not InternalSwitchReceipt:
            raise TypeError("Internal receipt required")
        op_id = receipt.operation_id
        if op_id <= self._latest:
            return None
        self._latest = op_id
        scope = receipt.target.scope
        # Retire receipts from the previous session of this mode before any
        # late readback can be accepted, including those for a different group.
        for previous, old in tuple(self._active.items()):
            if previous == scope or (previous[0] == scope[0] and previous[1] != scope[1]):
                self.clear(old)
                if self._latest != op_id:
                    return None
        view = SwitchFeedbackView(op_id, receipt.target, "switching")
        self._records[op_id] = receipt, view, -1, receipt.started_at
        self._active[scope] = op_id
        return self._notify(op_id, view)

    def resolve(self, receipt, *, source_token, generation, session, version, read_at,
                observed=None, failed=False, saved=True):
        """observed is a controller readback mapped to a stable target, never a write result."""
        _main_thread()
        op_id = receipt.operation_id
        record = self._records.get(op_id)
        if not record or record[0] is not receipt:
            return None
        _, previous, last_version, last_read = record
        if (previous.phase not in ("switching", "pending_verify")
                or self._active.get(receipt.target.scope) != op_id
                or receipt.generation != generation or receipt.session != session
                or receipt.source_token != source_token or type(version) is not int or version <= last_version
                or not (last_read <= read_at <= _clock())):
            return None
        if observed is not None and (type(observed) is not SwitchTarget or observed.scope != receipt.target.scope):
            return None
        if observed == receipt.target:
            phase = "confirmed" if saved else "partial_saved"
        elif failed:
            phase = "failed"
        else:
            phase = "pending_verify"
        view = replace(previous, phase=phase)
        self._records[op_id] = receipt, view, version, read_at
        return self._notify(op_id, view)

    def clear(self, operation_id):
        _main_thread()
        if type(operation_id) is not int:
            raise ValueError("Clearing requires a specific operation serial")
        record = self._records.pop(operation_id, None)
        if not record:
            return False
        del self._active[record[1].target.scope]
        self._notify(operation_id, None)
        return True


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
    _retain_on_map = False

    def __init__(self, master, height, **kwargs):
        self.scale = max(1, master.winfo_fpixels("1i") / 96)
        super().__init__(master, width=1, height=round(height * self.scale), bd=0,
                         highlightthickness=0, **kwargs)
        self._palette = THEMES["dark"]
        self._scheduled = None
        self._painted_size = None
        self._paint_dirty = True
        self._measures = {}
        root = self._root()
        if not hasattr(root, "_paint_surfaces"):
            root._paint_surfaces = WeakSet()
        root._paint_surfaces.add(self)
        self.bind("<Configure>", self._resized)
        self.bind("<Map>", self._exposed if self._retain_on_map else self._schedule_paint)
        # Switching pages can hide an ancestor while this canvas remains
        # mapped. On return Tk exposes it without firing Map or Configure.
        self.bind("<Expose>", self._exposed, add="+")
        self.bind("<Unmap>", self._stop_pending)

    @staticmethod
    def prepare_visible(host):
        """Finish newly visible charts and cards at their final layout size."""
        # Children of a re-packed page may never get Map. Waiting for Expose
        # would briefly show their old data. A pending resize timer would also
        # leave an empty chart on the first visit. Only promote work inside the
        # changing page; continuous window resizes retain their normal delay.
        prefix = str(host) + "."
        pending = False
        for surface in tuple(getattr(host._root(), "_paint_surfaces", ())):
            if not surface._paint_dirty and surface._scheduled is None:
                continue
            if not str(surface).startswith(prefix) or parked(surface) or not surface.winfo_viewable():
                continue
            surface._stop_pending()
            surface._exposed()
            pending = True
        if pending:
            host.update_idletasks()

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

    def _exposed(self, _event=None):
        if self._scheduled is not None:
            return
        size = self._size_key(self.winfo_width(), self.winfo_height())
        if self._paint_dirty or self._painted_size != size:
            self._queue_paint(0)

    def _schedule_paint(self, _event=None):
        self._paint_dirty = True
        self._queue_paint(0)

    def _queue_paint(self, delay):
        if self._scheduled is None and not parked(self) and self.winfo_viewable():
            self._scheduled = self.after(delay, self._flush_paint) if delay else self.after_idle(self._flush_paint)

    def _flush_paint(self):
        self._scheduled = None
        if not parked(self) and self.winfo_viewable():
            width, height = self.winfo_width(), self.winfo_height()
            size = self._size_key(width, height)
            if self._paint_dirty or size != self._painted_size:
                self._paint_dirty = False
                self.paint(width, height)
                self._painted_size = size

    def destroy(self):
        self._root()._paint_surfaces.discard(self)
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


class _SwitchLayer:
    """One disposable, bbox-clipped edge overlay per route or virtual grid."""
    def __init__(self, canvas):
        self.canvas = canvas
        self.clock = MotionClock.for_widget(canvas)
        self.enabled = system_animations_enabled()
        self.view = self.bounds = self.path = None
        self._last_operation = 0
        self._style = None
        self._inner = self._sweep = None
        canvas.bind("<Unmap>", self._hide, add="+")
        canvas.bind("<Map>", self._show, add="+")

    def _hide(self, _):
        self.clock.cancel(self.canvas, "switch-effect")
        if self._sweep:
            self.canvas.itemconfigure(self._sweep, state="hidden")
        if self._inner:
            self._breath(1.)

    def _show(self, _):
        if self.view and self.bounds and self.view.phase == "switching":
            self._start(False)

    def accept(self, view):
        if type(view) is not SwitchFeedbackView:
            raise TypeError("Only UI projections are accepted")
        if view == self.view or view.operation_id < self._last_operation:
            return False
        if view.operation_id == self._last_operation:
            if not self.view or self.view.target != view.target or self.view.phase not in ("switching", "pending_verify"):
                return False
            if view.phase == "switching":
                return False
        self.drop()
        self._last_operation = view.operation_id
        self.view = view
        return True

    def clear(self, operation_id):
        if self.view and self.view.operation_id == operation_id:
            self.drop()
            self.view = None
            return True
        return False

    def drop(self):
        self.clock.cancel(self.canvas, "switch-effect")
        if self.bounds:
            self.canvas.delete("switch-effect")
        self._mask = self._band = None
        self.canvas.release_live("switch-ring")
        self.canvas.release_live("switch-glint")
        self.bounds = self.path = self._style = self._inner = self._sweep = None

    def set_animation_enabled(self, enabled):
        self.enabled = bool(enabled)
        if not enabled:
            self._hide(None)
        else:
            self._show(None)

    def place(self, bounds, palette, scale, *, fresh=False):
        if not bounds or not self.view:
            self.drop()
            return
        style = (bounds, palette["name"], palette["accent"], scale, self.view)
        if self._style == style:
            return
        self.drop()
        x, y, r, b = map(round, bounds)
        if min(r-x, b-y) < 18:
            return
        self._style, self.bounds = style, bounds
        self._ink = palette[_SWITCH_TONES[self.view.phase]]
        self._dim = mix_color(palette["card"], self._ink, .46)
        radius = max(3, min(round(14*scale), (r-x)//2-2, (b-y)//2-2))
        c = self.canvas
        tag = "switch-effect"
        c.surface(None, (x+2, y+2, r-2, b-2), radius, "", self._dim, 2, tags=tag)
        self._inner_bounds = x+4, y+4, r-4, b-4
        self._radius = radius-2
        w, h = r-x-8, b-y-8
        self._inner = c.surface(None, self._inner_bounds, self._radius, "", self._ink, tags=tag)
        if self.view.phase == "switching":
            c.prepare_live("switch-ring", w, h)
        if fresh and self.view.phase == "confirmed" and self.enabled and self.clock._visible(c) and not self.clock.reduce_motion:
            self.path = self._inner_bounds
            self._light = mix_color(self._ink, "#ffffff", .60 if palette["name"] == "dark" else .11)
            self._mask, self._band = art.sheen_band(w, h, self._radius, self._light, None)
            photo = c.prepare_live("switch-glint", w, h)
            self._sweep = c._put_image(None, x+4, y+4, photo, tag)
            c._live_items["switch-glint"] = self._sweep
            c.itemconfigure(self._sweep, state="hidden")
        self._start(fresh)

    def _start(self, fresh):
        if (not self.enabled or not self.canvas.winfo_viewable() or self.clock.reduce_motion
                or self.clock._suspended):
            return
        if self.view.phase == "switching":
            self.clock.pulse(self.canvas, "switch-effect", self._breath)
        elif fresh and self.view.phase == "confirmed" and self.path:
            self.clock.tween(self.canvas, "switch-effect", 0., 1., duration=.28,
                             easing=clamp01, frame=self._shine)

    def _breath(self, fraction):
        if self._inner and self.view.phase == "switching":
            color = mix_color(self._dim, self._ink, .55+.45*fraction)
            self.canvas.surface(self._inner, self._inner_bounds, self._radius, "", color,
                                live=fraction != 1., slot="switch-ring")

    def _shine(self, t):
        if not self.path:
            return
        x, y, right, bottom = self.path
        if t >= 1:
            self.canvas.itemconfigure(self._sweep, state="hidden")
            return
        self.canvas.live_stamp("switch-glint", self._sweep, x, y, t, lambda: art.sheen_band(
            right-x, bottom-y, self._radius, self._light, t, mask=self._mask, band=self._band))
        self.canvas.itemconfigure(self._sweep, state="disabled")


class RouteStatusCard(Motion, PaintSurface):
    """Single lightweight surface with semantic status, an exit and recent measurements."""

    DENSE_HEIGHT = 68
    TITLES = {"google": "反重力 / Google", "codex": "Codex", "claude": "Claude",
              "muse": "Muse", "domestic": "国产直连", "other": "其他流量", "quality": "节点质量"}
    ACCENTS = {"google": ("#1c51a8", "#98c2ff"), "codex": ("#006052", "#65ddd1"),
               "claude": ("#99411d", "#ffab86"), "muse": ("#663899", "#ceb1ff"),
               "domestic": ("#00634d", "#72debc"), "other": ("#405c7e", "#aabfdc"),
               "quality": ("#414fa1", "#acbbff")}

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
        self._surface = self._paint_key = self._switch_target = None
        self._init_motion(self._tones())
        self._feedback_layer = _SwitchLayer(self)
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
        self._feedback_layer.drop()
        self._inspect = self._command = None
        super().destroy()

    def set_animation_enabled(self, enabled):
        super().set_animation_enabled(enabled)
        self._feedback_layer.set_animation_enabled(enabled)

    def bind_switch_target(self, target):
        if target != self._switch_target:
            if self._feedback_layer.view:
                self.clear_switch_feedback(self._feedback_layer.view.operation_id)
            self._switch_target = target

    def set_switch_feedback(self, view):
        if type(view) is not SwitchFeedbackView or view.target != self._switch_target:
            return False
        if not self._feedback_layer.accept(view):
            return False
        if self._surface:
            self._feedback_layer.place(self._card_bounds, self._palette, self.scale, fresh=True)
        return True

    def clear_switch_feedback(self, operation_id):
        return self._feedback_layer.clear(operation_id)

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
        return max(1, round(self.scale*(2 if self._focused else 1)))

    def _frame(self, tones):
        if self._surface:
            fill, outline = tones
            live = tones != self._goal
            self.surface(self._surface, self._face_bounds, 15*self.scale, fill, outline,
                         self._line_width(), slot="route", live=live)
            selected = self._focused
            if selected:
                self.surface(self._selection, self._selection_bounds, 14*self.scale, "",
                             mix_color(fill, outline, .54), 2, slot="selection", live=live)
            self.itemconfigure(self._selection, state="disabled" if selected else "hidden")

    def _focus(self, _=None):
        self._focused = True
        self._to(self._tones(), False)

    def _blur(self, _=None):
        self._focused = False
        self._to(self._tones(), False)

    def _enter(self, _=None):
        self._hover = True
        self._to(self._tones(), True, .165)

    def _leave(self, _=None):
        self._hover = False
        self._to(self._tones(), True, .165)

    def set_compact(self, compact, *, dense=False):
        if (self._compact, self._dense) == (compact, dense):
            return
        self._compact, self._dense = compact, dense
        height = (34 if compact else RouteStatusCard.DENSE_HEIGHT) if dense else (46 if compact else 97)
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
        p, s = self._palette, self.scale
        key = (width, height, s, p["name"], p["accent"], self._compact, self._dense, self.title,
               self._status, self._status_color, self._node, self._delay, self._badges, self._series,
               self._selected if self._compact or self._badges else None)
        if key == self._paint_key:
            self._frame(self._current)
            return
        self._feedback_layer.drop()
        self.delete("all")
        self._surface = None
        self._paint_key = key
        if width < 20*s or height < 14*s:
            return
        # Raster material is independent of hover or transition progress.
        self._card_bounds = (1, 1, width-1, height-1)
        self._face_bounds = 3, 3, width-3, height-3
        self._selection_bounds = 5, 5, width-5, height-5
        self.prepare_live("route", width-6, height-6)
        self.prepare_live("selection", width-10, height-10)
        self._surface = self.surface(None, self._face_bounds, 15*s, *self._goal, self._line_width())
        self._selection = self.surface(None, self._selection_bounds, 14*s, "")
        self._frame(self._current)
        self._feedback_layer.place(self._card_bounds, p, s)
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


class WheelMotion:
    """Fractional wheel travel with explicit handoff to keyboard/scrollbar input."""
    _wheel_clock = None
    _wheel_job = _wheel_last = None
    _step_pixels = _invalidate = _changed = None
    programmatic = False

    def __init__(self, canvas, *, invalidate=None, changed=None, step_pixels=None):
        self.canvas = canvas
        self._wheel_clock = MotionClock.for_widget(canvas)
        self._scroll_motion = system_animations_enabled()
        self._invalidate, self._changed = invalidate, changed
        self._step_pixels = step_pixels
        self._wheel_remainder = 0
        for event in ("<ButtonPress-1>", "<KeyPress>", "<Unmap>", "<Destroy>"):
            canvas.bind(event, self._interrupt, add="+")

    def watch_scrollbar(self, scrollbar):
        for event in ("<ButtonPress-1>", "<KeyPress>", "<B1-Motion>"):
            scrollbar.bind(event, self._interrupt, add="+")

    def _interrupt(self, _):
        self.takeover()

    def cancel(self):
        if self._wheel_clock:
            self._wheel_clock.cancel(self.canvas, "scroll")
        self._wheel_job = None

    def takeover(self):
        if not self.programmatic:
            self.cancel()
            self._wheel_remainder = 0

    def set_animation_enabled(self, enabled):
        self._scroll_motion = bool(enabled)
        if not enabled:
            self.cancel()

    def _move_view(self, command, *args):
        if self._invalidate:
            self._invalidate()
        self.programmatic = True
        try:
            command(*args)
            self._wheel_last = self.canvas.yview()
        finally:
            self.programmatic = False
        if self._changed:
            self._changed()

    def jump(self, position):
        self.takeover()
        self._move_view(self.canvas.yview_moveto, clamp01(position))

    def observe(self, first, last):
        """May also be called asynchronously by a custom yscrollcommand."""
        if self.programmatic or self._wheel_job is None:
            return
        if (float(first), float(last)) != self._wheel_last:
            self.takeover()
            if self._invalidate:
                self._invalidate()

    def push(self, delta):
        units = wheel_units(self, delta)
        if not units:
            return
        first, last = self.canvas.yview()
        span = last-first
        if span <= 0 or span >= 1:
            self.cancel()
            return
        pixels = self._step_pixels
        if not self._scroll_motion or (self._wheel_clock and self._wheel_clock.reduce_motion):
            self.cancel()
            self._move_view(self.canvas.yview_scroll, units*(pixels or 1), "units")
            return
        start = first
        if (self._wheel_job is not None and self._wheel_last == (first, last)
                and (self._wheel_target-first)*units > 0):
            start = self._wheel_target
        self.cancel()
        height = max(1, self.canvas.winfo_height())
        step = span*pixels/height if pixels else span/10
        goal = max(0., min(1.-span, start + units*step))
        if abs(goal-first) < span/height:
            return
        if self._invalidate:
            self._invalidate()
        self._wheel_origin, self._wheel_target = first, goal
        self._wheel_last = (first, last)
        self._wheel_start = _clock()
        self._wheel_job = True
        if self._wheel_clock:
            self._wheel_job = self._wheel_clock.tween(
                self.canvas, "scroll", first, goal, duration=.105, frame=self._wheel_frame, restore=False)

    def _wheel_frame(self, value=None):
        if self._wheel_job is None:
            return
        if self.canvas.yview() != self._wheel_last:
            self.takeover()
            if self._invalidate:
                self._invalidate()
            return
        if value is None:
            t = ease_out_cubic((_clock()-self._wheel_start)/.105)
            value = interpolate_number(self._wheel_origin, self._wheel_target, t)
        self._move_view(self.canvas.yview_moveto, value)
        if value == self._wheel_target:
            self._wheel_job = None


class RevealPanel(tk.Frame):
    """Place children in body. Only the clipping frame changes height."""
    def __init__(self, master, *, opened=False, focus_return=None, **kw):
        super().__init__(master, height=1, bd=0, **kw)
        self.body = tk.Frame(self, bd=0, bg=self.cget("bg"))
        self.opened = bool(opened)
        self.focus_return = focus_return
        self._height = 1
        self._measured = None
        self._enabled = system_animations_enabled()
        self._clock = MotionClock.for_widget(self)
        self.bind("<Unmap>", self._unmap, add="+")
        self.body.bind("<Configure>", self.invalidate_measurement, add="+")
        self.finish()

    def _unmap(self, _):
        self.finish()

    def invalidate_measurement(self, _=None):
        self._measured = None

    def set_animation_enabled(self, enabled):
        self._enabled = bool(enabled)
        if not enabled:
            self.finish()

    def _frame(self, height):
        self._height = max(1, round(height))
        self.configure(height=self._height)
        if height == self._goal:
            self.finish()

    def set_open(self, opened, *, animate=True):
        opened = bool(opened)
        if self.opened == opened:
            if not animate:
                self.finish()
            return
        self.opened = opened
        if not opened:
            focus = self.focus_get()
            if focus is not None and (focus is self.body or str(focus).startswith(str(self.body)+".")):
                (self.focus_return or self.master).focus_set()
        self._clock.cancel(self, "reveal")
        if not (animate and self._enabled and not self._clock.reduce_motion and self.winfo_viewable()):
            self.finish()
            return
        origin = max(1, self.winfo_height())
        if self._measured is None:
            self._measured = self.body.winfo_reqheight()
        self._goal = self._measured if opened else 1
        self.pack_propagate(False)
        self.configure(height=origin)
        self.body.pack_forget()
        self.body.place(x=0, y=0, relwidth=1)
        self._clock.tween(self, "reveal", origin, self._goal, duration=.2 if opened else .15,
                          easing=ease_out_quint if opened else ease_out_cubic, frame=self._frame)

    def finish(self):
        self._clock.cancel(self, "reveal")
        self.body.place_forget()
        if self.opened:
            self.pack_propagate(True)
            self.body.pack(fill="x", anchor="n")
        else:
            self.pack_propagate(False)
            self.body.pack_forget()
            self.configure(height=1)

    def destroy(self):
        self._clock.cancel(self)
        self.focus_return = None
        super().destroy()


class ScrollArea(tk.Frame, WheelMotion):
    """支持平滑滚轮与自适应宽度的垂直滚动区域。"""

    def __init__(self, master, bg_key="bg"):
        super().__init__(master, bd=0)
        self._bg_key = bg_key
        self._palette = THEMES["dark"]
        # The canvas listens for wheel cancellation, but has no keyboard
        # action. Tab should reach the first interactive field directly.
        self.canvas = tk.Canvas(self, bd=0, highlightthickness=0, takefocus=False)
        WheelMotion.__init__(self, self.canvas)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._user_scroll)
        self.watch_scrollbar(self.scrollbar)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        # The canvas item is stable even when a subclass exposes a
        # different inner frame as its current content.
        self.canvas_window = self.inner = tk.Frame(self.canvas, bd=0)
        # Give the content an explicit width even before the first Configure.
        # Otherwise a hidden/resized page can size itself from its own wrapping
        # labels, alternating between two layouts forever during idle processing.
        self._win_id = self.canvas.create_window(
            (0, 0), window=self.canvas_window, anchor="nw", width=max(1, self.canvas.winfo_reqwidth()))
        self.canvas_window.bind("<Configure>", self._sync_scrollregion)
        self._inner_size = None
        self._scrollregion_job = None
        self._last_scrollregion = None
        self._pending_width = None
        self._applied_width = None
        self._width_job = None
        self.canvas.bind("<Configure>", self._schedule_width)
        self._focus_job = None
        self.bind("<Unmap>", self._pause_layout, add="+")
        self.canvas.bind("<Map>", self._resume_layout, add="+")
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

    def _resume_layout(self, event):
        # A page hidden during a resize should already fit on its first
        # visible frame. Only continuous visible resizes need coalescing.
        self._schedule_width(event, immediate=True)
        self._sync_scrollregion()

    def _sync_scrollregion(self, event=None):
        if not self.winfo_viewable():
            return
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
        self._set_scrollregion(self.canvas.bbox("all"))

    def _set_scrollregion(self, bbox):
        if bbox and bbox != self._last_scrollregion:
            self._last_scrollregion = bbox
            self.canvas.configure(scrollregion=bbox)

    def _schedule_width(self, event=None, *, immediate=False):
        raw = getattr(event, "width", None)
        width = raw if isinstance(raw, int) else self.canvas.winfo_width()
        if width == self._applied_width and self._width_job is None:
            return
        if width <= 1:
            return
        self._pending_width = width
        if immediate or self._applied_width is None:
            if self._width_job is not None:
                self.after_cancel(self._width_job)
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

    def _pause_layout(self, _event=None):
        self._cancel_wheel()
        for handle in (self._width_job, self._scrollregion_job, self._focus_job):
            if handle is not None:
                self.after_cancel(handle)
        self._width_job = self._scrollregion_job = self._focus_job = None
        self._inner_size = self._pending_width = None

    def destroy(self):
        self._pause_layout()
        super().destroy()

    def _on_canvas_width(self, width):
        pass

    def set_animation_enabled(self, enabled):
        WheelMotion.set_animation_enabled(self, enabled)

    def _cancel_wheel(self, _=None):
        self.takeover()

    def _user_scroll(self, *args):
        self.takeover()
        self.canvas.yview(*args)

    def _reveal_focus(self, widget):
        self._focus_job = None
        if (parked(widget) or not widget.winfo_exists() or not widget.winfo_ismapped()
                or str(self.tk.call('focus')) != str(widget)):
            return
        if widget.winfo_height() < self.canvas.winfo_height():
            self.reveal(widget)

    def reveal(self, widget, *, through=None):
        """Expose a control or a newly opened form, keeping its toggle in view."""
        self._cancel_wheel()
        if through is not None:
            # Only an explicit expansion needs its final geometry now. Never
            # enqueue a delayed scroll that could move another settings tab.
            self.update_idletasks()
            if (not through.winfo_exists() or not through.winfo_viewable()
                    or parked(through) or not widget.winfo_viewable()):
                return
        height = self.canvas.winfo_height()
        size = widget.winfo_height()
        if through is not None:
            size = max(size, through.winfo_rooty() + through.winfo_height() - widget.winfo_rooty())
        if size <= 1 or height <= 1:
            return
        y = widget.winfo_rooty() - self.canvas.winfo_rooty()
        if 0 <= y and y+size <= height:
            return
        bbox = self.canvas.bbox("all")
        if not bbox or bbox[3] - bbox[1] <= height:
            return
        gap = min(10, max(0,(height-size)//2))
        delta = y-gap if y < 0 or size >= height else y+size-height+gap
        self.canvas.yview_moveto(self.canvas.yview()[0]+delta/(bbox[3]-bbox[1]))

    def scroll_delta(self, delta):
        if not self.winfo_viewable():
            return
        bbox = self.canvas.bbox("all")
        if not bbox or (bbox[3] - bbox[1]) <= self.canvas.winfo_height():
            return
        self.push(delta)

    def apply_theme(self, palette):
        self._palette = palette
        bg = palette.get(self._bg_key, palette["bg"])
        super().configure(bg=bg)
        self.canvas.configure(bg=bg)
        self.inner.configure(bg=bg)
        self.scrollbar.configure(style="Card.Vertical.TScrollbar" if self._bg_key == "card" else "Vertical.TScrollbar")


class SectionScroll(ScrollArea):
    """Keep a tab's measured content together under one scrolling canvas."""

    def __init__(self, master, deck):
        super().__init__(master)
        self._deck = deck
        self._sections = []
        self._offsets = {}
        self._reserve = []
        self._fit_job = None
        self.bind("<Destroy>", self._cancel_fit, add="+")
        self.inner = self.add_section()
        self.inner.place(x=0, relwidth=1)
        self.canvas.bind("<Configure>", self._prepare_extra, add="+")

    def add_section(self, *, reserve=False):
        section = tk.Frame(self.canvas_window, bd=0, takefocus=False)
        section.bind("<Configure>", self._fit, add="+")
        self._sections.append(section)
        if reserve:
            self._reserve.append(section)
        return section

    def _prepare_extra(self, event):
        if not self._reserve or event.width <= 1:
            return
        for section in self._reserve:
            if section is self.inner or section.winfo_manager():
                continue
            self._deck.prepare_section(section)
            if section in self._deck.layers:
                self._deck.mark_hidden(section, True)
                section.place(x=-event.width-2, width=event.width)
        self._reserve.clear()

    def _cancel_fit(self, event=None):
        if self._fit_job is not None and (event is None or event.widget is self):
            self.after_cancel(self._fit_job)
            self._fit_job = None

    def _fit_idle(self):
        self._fit_job = None
        self._fit()

    def _fit(self, event=None):
        if event is None or event.widget is self.inner:
            height = self.inner.winfo_reqheight()
            if height != self.canvas_window.winfo_reqheight():
                self.canvas_window.configure(height=height)

    def show(self, cards, *, from_top=False):
        section = cards[0].master
        switching = self.inner is not section
        self.takeover()
        if switching:
            old = self.inner
            self._offsets[old] = max(0, round(self.canvas.canvasy(0)))
            if old.winfo_width() > 1 and old in self._deck.layers:
                width = old.winfo_width()
                self._deck.park(old, x=-width-2, width=width, relwidth=0)
            else:
                old.place_forget()
            self.inner = section
            section.place(x=0, width=0, relwidth=1)
            self._deck.reveal(section)
        self._deck.prepare_section(section)
        # An untouched tab keeps its layout, including scrollable controls.
        current = section.pack_slaves()
        repack = tuple(current) != cards
        if repack:
            for card in current:
                card.pack_forget()
            for card in cards:
                card.pack(fill="x", pady=(0, 12), padx=(0, 6))
        if switching or repack:
            # Pack propagates the new requested height at idle, even if
            # reduced motion skipped an immediate layout flush.
            self._cancel_fit()
            self._fit_job = self.after_idle(self._fit_idle)
        if not repack:
            self._fit()
        if switching or from_top or repack:
            # Restore in pixels, before the first frame. A short outgoing tab
            # would clamp yview_moveto to zero until the next Configure. Use
            # the returning form's measured height, then let Tk handle reflow.
            offset = 0 if from_top or repack else self._offsets.get(section, 0)
            height = max(1, section.winfo_reqheight())
            if offset:
                self._set_scrollregion((0, 0, self.canvas.winfo_width(), height))
            self.jump(offset / height)

    def apply_theme(self, palette):
        super().apply_theme(palette)
        self.canvas_window.configure(bg=palette["bg"])
        for area in self._sections:
            area.configure(bg=palette["bg"])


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
    if area is None or parked(area) or not area.winfo_viewable() or widget in (area, area.inner, area.canvas, area.scrollbar):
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
                if area.winfo_exists() and area.winfo_ismapped() and not parked(area):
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
        self._title_font = tkfont.Font(root=self, family=FONT_FAMILY, size=10, weight="bold")
        self._small_font = tkfont.Font(root=self, family=FONT_FAMILY, size=8)
        self._small_bold = tkfont.Font(root=self, family=FONT_FAMILY, size=8, weight="bold")
        self._delay_font = tkfont.Font(root=self, family=FONT_FAMILY, size=9, weight="bold")
        self._measure_title = lru_cache(maxsize=4096)(self._title_font.measure)
        self._measure_area = lru_cache(maxsize=64)(self._small_font.measure)
        self._measure_state = lru_cache(maxsize=16)(self._small_bold.measure)
        self._measure_delay = lru_cache(maxsize=1024)(self._delay_font.measure)

        self.canvas = SoftCanvas(self, bd=0, highlightthickness=0)
        self._feedback_layer = _SwitchLayer(self.canvas)
        self._target_positions = {}
        self._wheel_motion = WheelMotion(self.canvas, invalidate=self._invalidate_hits, changed=self._moved)
        self.scrollbar = ttk.Scrollbar(self, orient="vertical", command=self._scroll)
        self._wheel_motion.watch_scrollbar(self.scrollbar)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.scrollbar.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", self._schedule_resize)
        self.canvas.bind("<Unmap>", self._pause_grid, add="+")
        self.canvas.bind("<Map>", self._schedule_resize, add="+")
        self.canvas.bind("<Expose>", self._exposed, add="+")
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

    def set_animation_enabled(self, enabled):
        self.canvas.set_hover_enabled(enabled)
        self._feedback_layer.set_animation_enabled(enabled)
        self._wheel_motion.set_animation_enabled(enabled)

    def set_switch_feedback(self, view):
        if type(view) is not SwitchFeedbackView or view.target not in self._target_positions:
            return False
        if not self._feedback_layer.accept(view):
            return False
        self._place_feedback(fresh=True)
        return True

    def clear_switch_feedback(self, operation_id):
        return self._feedback_layer.clear(operation_id)

    def _place_feedback(self, *, fresh=False):
        layer = getattr(self, "_feedback_layer", None)
        if not layer or not layer.view:
            return
        index = self._target_positions.get(layer.view.target)
        face = self.canvas._faces.get(index) if self._drawn_items is self._items else None
        layer.place(face[1] if face else None, self._palette, max(1, self._scale), fresh=fresh)

    def _pause_grid(self, _event=None):
        self._wheel_motion.cancel()
        self._canvas_size = None
        for token in (self._redraw_job, self._resize_job):
            if token is not None:
                self.after_cancel(token)
        self._redraw_job = self._resize_job = None

    def destroy(self):
        self._pause_grid()
        self._feedback_layer.drop()
        self._on_switch = self._on_copy = self._on_stale = None
        super().destroy()

    def _invalidate_hits(self):
        self._pressed_key = (None, None)
        self._menu_node = None
        self._set_hover(-1)

    def _moved(self):
        self._viewport_changed = True
        self._schedule_redraw()

    def _scroll(self, *args):
        if hasattr(self, "_wheel_motion"):
            self._wheel_motion.takeover()
        before = self.canvas.canvasy(0)
        self.canvas.yview(*args)
        self._invalidate_hits()
        if self.canvas.canvasy(0) != before or self._resize_job is not None:
            self._moved()

    def scroll_delta(self, delta):
        if self.winfo_ismapped():
            self._wheel_motion.push(delta)

    def _schedule_resize(self, event=None):
        if not self.canvas.winfo_viewable():
            return
        w, h = getattr(event, "width", None), getattr(event, "height", None)
        size = (w, h) if isinstance(w, int) and isinstance(h, int) else (
            self.canvas.winfo_width(), self.canvas.winfo_height())
        if size == self._canvas_size:
            return
        self._canvas_size = size
        if hasattr(self, "_wheel_motion"):
            self._wheel_motion.takeover()
            self._invalidate_hits()
        # Take the newest size at each frame boundary. A continuous drag
        # cannot postpone all drawing until the mouse button is released.
        if self._resize_job is None:
            self._resize_job = self.after(32, self._apply_resize)

    def _exposed(self, _):
        # Expose describes the damaged rectangle, not the canvas dimensions.
        self._schedule_resize()
        if self._items and self._drawn_items is not self._items:
            self._schedule_redraw()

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
        if hasattr(self, "_wheel_motion"):
            self._wheel_motion.takeover()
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

    def set_items(self, items, *, context=None, targets=None):
        """targets optionally parallels the eight-field rows with opaque SwitchTarget IDs."""
        changed_context = context != self._item_context
        if targets is not None:
            if len(targets) != len(items) or any(type(key) is not SwitchTarget for key in targets):
                raise ValueError("Each row requires a stable target")
            positions = {key: index for index, key in enumerate(targets)}
            if len(positions) != len(items):
                raise ValueError("Duplicate targets")
        else:
            positions = {}
        if hasattr(self, "_feedback_layer") and (changed_context or positions != self._target_positions):
            self._invalidate_hits()
            self._feedback_layer.drop()
            current = self._feedback_layer.view
            if current and (changed_context or current.target not in positions):
                self.clear_switch_feedback(current.operation_id)
            self._target_positions = positions
            self._drawn_items = ()
            self._schedule_redraw()
        if changed_context:
            if hasattr(self, "_wheel_motion"):
                self._wheel_motion.takeover()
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
        self.canvas._palette = palette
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
        def update(i, state):
            if i < 0 or i >= len(self._drawn_items):
                return True
            context, node = self._item_context, self._drawn_items[i][0]
            return self.canvas.hover_face(i, state, lambda: (
                self._item_context == context and i < len(self._items) and self._items[i][0] == node))

        if not update(previous, 0) or not update(index, 1):
            self._drawn_items = ()
            self._schedule_redraw()

    def _on_motion(self, event):
        index = self._index_at(event)
        self._set_hover(index if index is not None else -1)

    def _on_leave(self, _=None):
        self._set_hover(-1)

    def _on_press(self, event):
        if hasattr(self, "_wheel_motion"):
            self._wheel_motion.takeover()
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
            if hasattr(self, "_feedback_layer"):
                self._feedback_layer.drop()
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
        if old is self._items and old_rows == self._drawn_rows and old_rows:
            return
        # Tk scrolls existing canvas items. Remove only cells that left the
        # buffered band or whose data changed since the previous frame.
        retained = set()
        for row in old_rows:
            for index in range(row * cols, min(len(old), (row + 1) * cols)):
                if row in self._drawn_rows and index < len(self._items) and old[index] == self._items[index]:
                    retained.add(index)
                    continue
                layer = getattr(self, "_feedback_layer", None)
                if layer and layer.view and self._target_positions.get(layer.view.target) == index:
                    layer.drop()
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
                colors = ((p["active_card"], mix_color(p["active_card"], p["chart"], .04))
                          if is_active else (p["card"], p["card_hover"]))
                borders = (p["active_border"],) if is_active else (p["border"], p["focus_ring"])
                self.canvas.face(index, (x1, y1, x2, y2), 14*scale, colors,
                                 outlines=borders, state=int(index == self._hover))

                if is_active:
                    self.canvas.surface(None, (x1+5*scale, y1+17*scale, x1+8*scale, y2-17*scale),
                                        2*scale, p["chart"], tags=tag)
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
        self._place_feedback()

import ctypes
from ctypes import wintypes
import json
import os
import math
import queue
import subprocess
import tempfile
import webbrowser
import winreg
from collections import deque
from datetime import datetime
from functools import lru_cache
import sys
import time
import threading
from dataclasses import asdict, replace
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import pystray
import requests
from PIL import ImageTk
from flclash_setup import (
    ROUTES, SCRIPT_NAME, SetupError, change_override, check_current_profile, find_executable, find_root,
    offline_lock, verify_live, wait_verify,
)
from monitor import (APP_VERSION, MODES, active_mode, candidate_regions, Controller, Settings,
                     SwitchInfo, validated, load_settings, discover_controller,
                     check_github_update, download_update, check, members, region)
from ui_kit import (
    CardFrame, FONT, FONT_BOLD, FONT_FAMILY, FONT_HERO, FONT_METRIC, FONT_SM, FONT_TITLE,
    FilterChip, NavRailItem, NodeCardGrid, PillButton, ScrollArea, SegmentedControl,
    THEMES, ToggleSwitch, apply_win_titlebar, configure_ttk_style, render_app_icon,
)


ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CONFIG = ROOT / "config.json"


def override_script_text():
    return (Path(__file__).resolve().parent / "installer" / SCRIPT_NAME).read_text(encoding="utf-8-sig")


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "FlClashMonitor"


def startup_command():
    exe = Path(sys.executable).resolve(strict=True)
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([str(exe)])
    script = Path(__file__).resolve(strict=True)
    pythonw = exe.with_name("pythonw.exe")
    return subprocess.list2cmdline([str(pythonw if pythonw.is_file() else exe), str(script)])


def startup_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return winreg.QueryValueEx(key, RUN_NAME)[0] == startup_command()
    except FileNotFoundError:
        return False


def enable_dpi():
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(1) == 0:
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


@lru_cache(maxsize=16)
def icon_image(color):
    return render_app_icon(color, size=64)


def apply_style(root, theme_name="dark"):
    return configure_ttk_style(root, theme_name)


def metric(value):
    return f"{value} ms" if value is not None else "—"


def latency_color(values, name, threshold):
    if name not in values:
        return "gray"
    delay = values[name]
    if delay is None or delay > threshold:
        return "#db4444"
    return "#deab22" if delay > threshold * 0.7 else "#219b67"


class App:
    def __init__(self, root):
        self.root = root
        self.s = Settings()
        warning = ""
        if CONFIG.exists():
            try:
                cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
                self.s = load_settings(cfg)
            except (ValueError, TypeError, OSError) as exc:
                warning = f"配置读取失败：{exc}"
        self.data = {}
        self.values = {}
        self.current = ""
        self.generation = 0
        self.cancel = threading.Event()
        self.logs = deque(maxlen=200)
        self.log_filter = "all"
        self.sort_key = "delay"
        self.descending = False
        self.dirty = False
        self.events = queue.Queue()
        self.busy = False
        self.pending = None
        self.next_run = 0
        self.fields = {}
        self.region_chips = {}
        self.region_keys = []
        self.form_timer = None
        self.bind_source = ""
        self.override_cancel = None
        self.updating = False
        self.active_page = 0
        self.last_status_color = "gray"
        self.palette = THEMES.get(self.s.theme, THEMES["dark"])
        self._themed_widgets = []
        self._bg_frames = []
        self._card_frames = []
        self._rail_frames = []
        self._text_labels = []
        self._muted_labels = []
        self._bg_text_labels = []
        self._bg_muted_labels = []

        self.scale = root.winfo_fpixels("1i") / 96
        configure_ttk_style(root, self.s.theme)
        root.title(f"FlClash 节点监控 v{APP_VERSION}")
        w = min(int(1040 * self.scale), root.winfo_screenwidth() - 40)
        h = min(int(740 * self.scale), root.winfo_screenheight() - 90)
        root.geometry(f"{w}x{h}")
        root.minsize(760, 540)
        root.protocol("WM_DELETE_WINDOW", self.hide)
        self.window_icon = ImageTk.PhotoImage(render_app_icon("brand", size=64), master=root)
        root.iconphoto(True, self.window_icon)

        self._build_layout(warning)
        self.apply_theme(self.s.theme)
        self.select_page(0)

        root.bind("<Control-f>", self._shortcut_search)
        root.bind("<F5>", lambda _: self.launch("full"))

        menu = pystray.Menu
        item = pystray.MenuItem

        def action(key):
            def callback(icon, menu_item):
                self.events.put(("action", key))
            return callback

        self.tray = pystray.Icon(
            "FlClashMonitor", icon_image("gray"), "FlClash 节点监控",
            menu(
                item("打开设置与监控面板", action("show"), default=True),
                item("立即测速并检查", action("check")),
                item(lambda _: "恢复自动切换" if self.s.paused else "暂停自动切换", action("pause")),
                item("检查更新", action("update")),
                item("退出", action("exit")),
            ),
        )
        self.tray.run_detached()
        if CONFIG.exists() and self.s.group and not warning:
            root.withdraw()
        elif not warning:
            self.next_run = float("inf")
            self.select_page(2)
            self.status.set("首次使用：需要双出站请点击「一键配置双出站」，只监控现有节点可直接绑定 FlClash。")
        if self.s.auto_check_update and self.s.update_repo:
            root.after(4500, lambda: self.check_updates(manual=False))
        root.after(100, self.tick)

    def _build_layout(self, warning):
        self.outer = tk.Frame(self.root, bd=0)
        self.outer.pack(fill="both", expand=True)
        self._bg_frames.append(self.outer)

        # === 左侧 FlClash NavigationRail ===
        rail_w = max(168, round(182 * self.scale))
        self.rail = tk.Frame(self.outer, width=rail_w, bd=0)
        self.rail.pack(side="left", fill="y")
        self.rail.pack_propagate(False)
        self._rail_frames.append(self.rail)

        self.rail_sep = tk.Frame(self.outer, width=1, bd=0)
        self.rail_sep.pack(side="left", fill="y")

        brand = tk.Frame(self.rail, bd=0, padx=14, pady=16)
        brand.pack(fill="x")
        self._rail_frames.append(brand)
        brand_size = max(34, round(38 * self.scale))
        self.brand_img = ImageTk.PhotoImage(render_app_icon("brand", size=brand_size), master=self.root)
        self.brand_icon_lbl = tk.Label(brand, image=self.brand_img, bd=0)
        self.brand_icon_lbl.pack(side="left")
        brand_txt = tk.Frame(brand, bd=0)
        brand_txt.pack(side="left", padx=(10, 0), fill="x")
        self._rail_frames.append(brand_txt)
        self.brand_title = tk.Label(brand_txt, text="FlClash", font=FONT_TITLE, anchor="w")
        self.brand_title.pack(anchor="w")
        self.brand_sub = tk.Label(brand_txt, text=f"节点监控 · v{APP_VERSION}", font=(FONT_FAMILY, 8), anchor="w")
        self.brand_sub.pack(anchor="w")

        self.nav_items = []
        for idx, (ico, title) in enumerate([("◉", "监控面板"), ("☰", "切换日志"), ("⚙", "连接与设置")]):
            nav = NavRailItem(self.rail, ico, title, command=lambda i=idx: self.select_page(i))
            nav.pack(fill="x")
            self.nav_items.append(nav)
            self._themed_widgets.append(nav)

        # 导航栏底部：运行状态 + 主题一键切换
        rail_foot = tk.Frame(self.rail, bd=0, padx=12, pady=14)
        rail_foot.pack(side="bottom", fill="x")
        self._rail_frames.append(rail_foot)

        self.rail_status_card = tk.Frame(rail_foot, bd=0, highlightthickness=1, padx=10, pady=8)
        self.rail_status_card.pack(fill="x", pady=(0, 10))
        rs_row = tk.Frame(self.rail_status_card, bd=0)
        rs_row.pack(fill="x")
        self._rail_status_row = rs_row
        self.rail_lamp = tk.Label(rs_row, text="●", font=(FONT_FAMILY, 9))
        self.rail_lamp.pack(side="left")
        self.rail_state_var = tk.StringVar(value="等待连接")
        self.rail_state_lbl = tk.Label(rs_row, textvariable=self.rail_state_var, font=(FONT_FAMILY, 9, "bold"), anchor="w")
        self.rail_state_lbl.pack(side="left", padx=(5, 0), fill="x", expand=True)
        self.countdown = tk.StringVar(value="待巡检")
        self.rail_countdown_lbl = tk.Label(self.rail_status_card, textvariable=self.countdown, font=(FONT_FAMILY, 8), anchor="w")
        self.rail_countdown_lbl.pack(fill="x", pady=(3, 0))

        self.theme_toggle_btn = PillButton(
            rail_foot, text="☀ 浅色主题", command=self.toggle_theme, variant="tonal", padx=10, pady=6
        )
        self.theme_toggle_btn.pack(fill="x")
        self._themed_widgets.append(self.theme_toggle_btn)

        # === 右侧主内容区 ===
        self.main_area = tk.Frame(self.outer, bd=0, padx=16, pady=14)
        self.main_area.pack(side="left", fill="both", expand=True)
        self._bg_frames.append(self.main_area)

        # 顶部 FlClash 风格 Hero 状态仪表卡片
        self.hero_card = CardFrame(self.main_area, padx=16, pady=12)
        self.hero_card.pack(fill="x", pady=(0, 12))
        self._themed_widgets.append(self.hero_card)
        hb = self.hero_card.body

        hero_left = tk.Frame(hb, bd=0)
        hero_left.pack(side="left", fill="x", expand=True)
        self._card_frames.append(hero_left)

        hero_top = tk.Frame(hero_left, bd=0)
        hero_top.pack(fill="x")
        self._card_frames.append(hero_top)
        self.lamp = tk.Label(hero_top, text="●", font=(FONT_FAMILY, 12))
        self.lamp.pack(side="left")
        self.hero_node_var = tk.StringVar(value="尚未连接 FlClash")
        self.hero_node_lbl = tk.Label(hero_top, textvariable=self.hero_node_var, font=FONT_HERO, anchor="w")
        self.hero_node_lbl.pack(side="left", padx=(8, 0), fill="x", expand=True)
        self._text_labels.append(self.hero_node_lbl)

        self.summary = tk.StringVar(value="等待巡检")
        self.hero_sub_lbl = tk.Label(hero_left, textvariable=self.summary, font=FONT_SM, anchor="w")
        self.hero_sub_lbl.pack(fill="x", pady=(3, 0))
        self._muted_labels.append(self.hero_sub_lbl)

        hero_right = tk.Frame(hb, bd=0)
        hero_right.pack(side="right", padx=(12, 0))
        self._card_frames.append(hero_right)

        self.delay_badge = tk.Frame(hero_right, bd=0, highlightthickness=1, padx=12, pady=4)
        self.delay_badge.pack(side="left", padx=(0, 10))
        self.hero_delay_var = tk.StringVar(value="—")
        self.hero_delay_lbl = tk.Label(self.delay_badge, textvariable=self.hero_delay_var, font=FONT_METRIC)
        self.hero_delay_lbl.pack()

        self.probe_btn = PillButton(
            hero_right, text="立即测速", command=lambda: self.launch("full"), variant="primary", padx=14, pady=7
        )
        self.probe_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.probe_btn)

        self.pause_button = PillButton(
            hero_right, text="暂停自动切换", command=self.toggle_pause, variant="tonal", padx=12, pady=7
        )
        self.pause_button.pack(side="left")
        self._themed_widgets.append(self.pause_button)
        self.update_pause_label()

        # 页面容器
        self.page_host = tk.Frame(self.main_area, bd=0)
        self.page_host.pack(fill="both", expand=True)
        self._bg_frames.append(self.page_host)

        self.pages = [tk.Frame(self.page_host, bd=0) for _ in range(3)]
        for pg in self.pages:
            self._bg_frames.append(pg)

        self._build_monitor_page(self.pages[0])
        self._build_log_page(self.pages[1])
        self._build_settings_page(self.pages[2])

        # 底部状态条（Material 3 圆角提示条）
        self.status_bar = CardFrame(self.main_area, padx=12, pady=7)
        self.status_bar.pack(fill="x", pady=(10, 0))
        self._themed_widgets.append(self.status_bar)
        self.status = tk.StringVar(value=warning or "等待连接")
        self.status_label = tk.Label(
            self.status_bar.body, textvariable=self.status, font=FONT_SM, anchor="w", justify="left"
        )
        self.status_label.pack(fill="x")
        self.status_bar.bind("<Configure>", lambda e: self.status_label.configure(wraplength=max(260, e.width - 28)))

    def _build_monitor_page(self, page):
        # 策略与地区控制卡片
        ctrl_card = CardFrame(page, padx=14, pady=12)
        ctrl_card.pack(fill="x", pady=(0, 10))
        self._themed_widgets.append(ctrl_card)
        cb = ctrl_card.body

        # Row 1: 快捷对象 + 策略组选择
        row1 = tk.Frame(cb, bd=0)
        row1.pack(fill="x", pady=(0, 8))
        self._card_frames.append(row1)
        lbl_g = tk.Label(row1, text="监控策略组", font=FONT_BOLD, width=10, anchor="w")
        lbl_g.pack(side="left")
        self._text_labels.append(lbl_g)

        self.agent_btns = {}
        for name in ("Antigravity", "Codex"):
            target = name + " 出站"
            btn = PillButton(
                row1, text=name, command=lambda g=target: self.activate_group(g),
                variant="tonal", padx=12, pady=4,
            )
            btn.pack(side="left", padx=(0, 6))
            self.agent_btns[target] = btn
            self._themed_widgets.append(btn)

        self.group = ttk.Combobox(row1, state="readonly")
        self.group.set(self.s.group)
        self.group.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.group.bind("<<ComboboxSelected>>", self.select_group)

        # Row 2: 切换模式（SegmentedControl）
        row2 = tk.Frame(cb, bd=0)
        row2.pack(fill="x", pady=(0, 8))
        self._card_frames.append(row2)
        lbl_m = tk.Label(row2, text="切换模式", font=FONT_BOLD, width=10, anchor="w")
        lbl_m.pack(side="left")
        self._text_labels.append(lbl_m)
        self.mode_seg = SegmentedControl(
            row2,
            [(m, m) for m in MODES],
            value=active_mode(self.s),
            command=self.select_mode,
            bg_key="card",
        )
        self.mode_seg.pack(side="left")
        self._themed_widgets.append(self.mode_seg)

        self.mode_desc_var = tk.StringVar()
        self.mode_desc_lbl = tk.Label(row2, textvariable=self.mode_desc_var, font=(FONT_FAMILY, 8), anchor="w")
        self.mode_desc_lbl.pack(side="left", padx=(12, 0), fill="x", expand=True)
        self._muted_labels.append(self.mode_desc_lbl)
        self._refresh_mode_desc()

        # Row 3: 候选国家 / 地区 FilterChips
        row3_head = tk.Frame(cb, bd=0)
        row3_head.pack(fill="x", pady=(2, 4))
        self._card_frames.append(row3_head)
        lbl_r = tk.Label(row3_head, text="候选国家 / 地区", font=FONT_BOLD, anchor="w")
        lbl_r.pack(side="left")
        self._text_labels.append(lbl_r)

        self.bulk_buttons = []
        for label, value in [("全选", True), ("清空", False)]:
            btn = PillButton(
                row3_head, text=label, command=lambda v=value: self.select_all(v),
                variant="ghost", padx=8, pady=2,
            )
            btn.pack(side="left", padx=(8, 0))
            self.bulk_buttons.append(btn)
            self._themed_widgets.append(btn)

        self.chip_grid = tk.Frame(cb, bd=0)
        self.chip_grid.pack(fill="x", pady=(2, 0))
        self._card_frames.append(self.chip_grid)
        self.chip_grid.bind("<Configure>", self.wrap_regions)

        # 工具条：搜索 + 排序 + 隐藏超时 + 视图切换 + 统计
        tools = tk.Frame(page, bd=0)
        tools.pack(fill="x", pady=(0, 8))
        self._bg_frames.append(tools)

        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(tools, textvariable=self.search, width=18)
        self.search_entry.pack(side="left")
        self.search_entry.bind("<Escape>", lambda _: self.search.set(""))
        self.search.trace_add("write", lambda *_: self.render())

        self.clear_search_btn = PillButton(
            tools, text="✕", command=lambda: self.search.set(""), variant="tonal", padx=6, pady=4
        )
        self.clear_search_btn.pack(side="left", padx=(4, 10))
        self._themed_widgets.append(self.clear_search_btn)

        self.sort_seg = SegmentedControl(
            tools,
            [("delay", "延迟 ↑"), ("name", "名称"), ("region", "地区")],
            value=self.sort_key,
            command=self.sort,
            bg_key="bg",
            allow_reselect=True,
        )
        self.sort_seg.pack(side="left", padx=(0, 10))
        self._themed_widgets.append(self.sort_seg)

        self.hide_timeout_var = tk.BooleanVar(value=self.s.hide_timeout)
        ht_box = tk.Frame(tools, bd=0)
        ht_box.pack(side="left", padx=(0, 10))
        self._bg_frames.append(ht_box)
        self.hide_timeout_sw = ToggleSwitch(ht_box, self.hide_timeout_var, command=self.toggle_hide_timeout, scale=self.scale * 0.88)
        self.hide_timeout_sw.set_bg_key("bg")
        self.hide_timeout_sw.pack(side="left")
        self._themed_widgets.append(self.hide_timeout_sw)
        ht_lbl = tk.Label(ht_box, text="隐藏超时", font=FONT_SM)
        ht_lbl.pack(side="left", padx=(5, 0))
        self._bg_muted_labels.append(ht_lbl)

        self.view_seg = SegmentedControl(
            tools,
            [("cards", "卡片"), ("table", "列表")],
            value=self.s.view_mode,
            command=self.switch_view_mode,
            bg_key="bg",
        )
        self.view_seg.pack(side="right")
        self._themed_widgets.append(self.view_seg)

        self.stats = tk.StringVar(value="等待连接")
        stats_lbl = tk.Label(tools, textvariable=self.stats, font=FONT_SM)
        stats_lbl.pack(side="right", padx=(0, 10))
        self._bg_muted_labels.append(stats_lbl)

        # 节点展示区域（卡片网格 + 列表表格双视图）
        self.node_host = tk.Frame(page, bd=0)
        self.node_host.pack(fill="both", expand=True)
        self._bg_frames.append(self.node_host)

        self.card_grid = NodeCardGrid(
            self.node_host,
            on_switch=self.manual_node,
            on_copy=self.copy_node_name,
        )
        self._themed_widgets.append(self.card_grid)

        self.table_card = CardFrame(self.node_host, padx=1, pady=1)
        self._themed_widgets.append(self.table_card)
        self.table = ttk.Treeview(
            self.table_card.body, columns=("name", "region", "delay", "active"), show="headings"
        )
        for col, title, width in zip(
            self.table["columns"], ("节点（双击切换）", "地区", "延迟", "当前"), (340, 90, 100, 86)
        ):
            self.table.heading(col, text=title)
            if col != "active":
                self.table.heading(col, command=lambda key=col: self.sort(key))
            self.table.column(col, width=width, minwidth=50, anchor="w" if col == "name" else "center")
        t_scroll = ttk.Scrollbar(
            self.table_card.body, orient="vertical", command=self.table.yview, style="Card.Vertical.TScrollbar"
        )
        self.table.configure(yscrollcommand=t_scroll.set)
        t_scroll.pack(side="right", fill="y")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<Double-1>", self.manual)
        self.table.bind("<Button-3>", self._table_context_menu)
        self.table_menu = tk.Menu(self.root, tearoff=0)
        self._table_menu_node = None
        self.table_menu.add_command(label="立即切换到此节点", command=lambda: self._table_menu_node and self.manual_node(self._table_menu_node))
        self.table_menu.add_command(label="复制节点名称", command=lambda: self._table_menu_node and self.copy_node_name(self._table_menu_node))

        self._apply_view_mode_visibility()

    def _build_log_page(self, page):
        bar = tk.Frame(page, bd=0)
        bar.pack(fill="x", pady=(0, 10))
        self._bg_frames.append(bar)

        self.log_filter_seg = SegmentedControl(
            bar,
            [("all", "全部"), ("switch", "仅切换"), ("error", "仅异常")],
            value="all",
            command=self._set_log_filter,
            bg_key="bg",
        )
        self.log_filter_seg.pack(side="left")
        self._themed_widgets.append(self.log_filter_seg)

        self.log_count_var = tk.StringVar(value="共 0 条记录")
        lc = tk.Label(bar, textvariable=self.log_count_var, font=FONT_SM)
        lc.pack(side="left", padx=(12, 0))
        self._bg_muted_labels.append(lc)

        exp_btn = PillButton(bar, text="导出文本", command=self.export_log, variant="primary", padx=12, pady=5)
        exp_btn.pack(side="right")
        self._themed_widgets.append(exp_btn)
        clr_btn = PillButton(bar, text="清空日志", command=self.clear_log, variant="tonal", padx=12, pady=5)
        clr_btn.pack(side="right", padx=(0, 8))
        self._themed_widgets.append(clr_btn)

        log_card = CardFrame(page, padx=1, pady=1)
        log_card.pack(fill="both", expand=True)
        self._themed_widgets.append(log_card)

        self.log_table = ttk.Treeview(
            log_card.body, columns=("time", "group", "nodes", "latency", "reason"), show="headings"
        )
        for col, title, width in zip(
            self.log_table["columns"], ("时间", "策略组", "原节点 → 新节点", "延迟变化", "原因"),
            (136, 105, 180, 105, 210),
        ):
            self.log_table.heading(col, text=title)
            self.log_table.column(col, width=width, minwidth=70)
        scroll = ttk.Scrollbar(
            log_card.body, command=self.log_table.yview, style="Card.Vertical.TScrollbar"
        )
        scroll.pack(side="right", fill="y")
        self.log_table.configure(yscrollcommand=scroll.set)
        self.log_table.pack(fill="both", expand=True)

    def _build_settings_page(self, page):
        self.settings_scroll = ScrollArea(page, bg_key="bg")
        self.settings_scroll.pack(fill="both", expand=True)
        self._themed_widgets.append(self.settings_scroll)
        host = self.settings_scroll.inner

        # 卡片 1：控制器与巡检参数
        c1 = CardFrame(host, padx=16, pady=14)
        c1.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c1)
        self._add_card_header(c1.body, "控制器与巡检参数", "连接本地 FlClash 外部控制器并设置测速与切换阈值")

        form = tk.Frame(c1.body, bd=0)
        form.pack(fill="x", pady=(6, 10))
        form.columnconfigure(1, weight=1)
        self._card_frames.append(form)

        labels = [
            ("api", "控制器地址"), ("secret", "Secret"), ("url", "测速 URL"),
            ("interval", "巡检间隔（秒）"), ("threshold", "超时阈值（毫秒）"),
            ("speed_delta", "速度优先防抖差值（毫秒）"),
        ]
        for row, (key, label) in enumerate(labels):
            lbl = tk.Label(form, text=label, font=FONT_SM, anchor="w")
            lbl.grid(row=row, column=0, sticky="w", padx=(0, 14), pady=5)
            self._text_labels.append(lbl)
            var = tk.StringVar(value=getattr(self.s, key))
            self.fields[key] = var
            entry = ttk.Entry(form, textvariable=var, show="●" if key == "secret" else "")
            entry.grid(row=row, column=1, sticky="ew", pady=4)
            if key == "secret":
                self.reveal = tk.BooleanVar(value=False)

                def toggle_secret(e=entry):
                    self.reveal.set(not self.reveal.get())
                    e.configure(show="" if self.reveal.get() else "●")
                    self.reveal_btn.set_text("隐藏" if self.reveal.get() else "显示")

                self.reveal_btn = PillButton(form, text="显示", command=toggle_secret, variant="tonal", padx=10, pady=4)
                self.reveal_btn.grid(row=row, column=2, padx=(8, 0))
                self._themed_widgets.append(self.reveal_btn)
            var.trace_add("write", self.schedule_save)

        actions = tk.Frame(c1.body, bd=0)
        actions.pack(fill="x")
        self._card_frames.append(actions)
        bind_btn = PillButton(actions, text="一键绑定 FlClash 并刷新", command=self.bind_flclash, variant="primary", padx=14, pady=6)
        bind_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(bind_btn)
        ref_btn = PillButton(actions, text="测试连接并刷新节点", command=self.refresh, variant="tonal", padx=14, pady=6)
        ref_btn.pack(side="left")
        self._themed_widgets.append(ref_btn)

        # 卡片 2：FlClash 双出站自动配置
        c2 = CardFrame(host, padx=16, pady=14)
        c2.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c2)
        self._add_card_header(
            c2.body,
            "FlClash 双出站覆写",
            "为当前订阅安装并核验 Antigravity（127.0.0.1:17890）与 Codex（127.0.0.1:17891）双出站",
        )
        s_btns = tk.Frame(c2.body, bd=0)
        s_btns.pack(fill="x", pady=(8, 0))
        self._card_frames.append(s_btns)
        self.setup_button = PillButton(s_btns, text="一键配置双出站", command=self.configure_override, variant="primary", padx=14, pady=6)
        self.setup_button.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.setup_button)
        self.restore_button = PillButton(
            s_btns, text="还原当前订阅覆写", command=lambda: self.configure_override(restore=True),
            variant="tonal", padx=14, pady=6,
        )
        self.restore_button.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.restore_button)
        cp_btn = PillButton(s_btns, text="手动复制脚本", command=self.copy_override_script, variant="tonal", padx=14, pady=6)
        cp_btn.pack(side="left")
        self._themed_widgets.append(cp_btn)

        # 卡片 3：常规与外观
        c3 = CardFrame(host, padx=16, pady=14)
        c3.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c3)
        self._add_card_header(c3.body, "外观与常规行为", "自定义深浅主题、默认节点视图与系统自启")

        pref_rows = tk.Frame(c3.body, bd=0)
        pref_rows.pack(fill="x", pady=(8, 0))
        self._card_frames.append(pref_rows)

        r_theme = tk.Frame(pref_rows, bd=0)
        r_theme.pack(fill="x", pady=5)
        self._card_frames.append(r_theme)
        lt = tk.Label(r_theme, text="界面主题", font=FONT_SM, anchor="w")
        lt.pack(side="left")
        self._text_labels.append(lt)
        self.theme_seg = SegmentedControl(
            r_theme, [("dark", "深色"), ("light", "浅色")],
            value=self.s.theme, command=self.set_theme, bg_key="card",
        )
        self.theme_seg.pack(side="right")
        self._themed_widgets.append(self.theme_seg)

        r_view = tk.Frame(pref_rows, bd=0)
        r_view.pack(fill="x", pady=5)
        self._card_frames.append(r_view)
        lv = tk.Label(r_view, text="默认节点展示方式", font=FONT_SM, anchor="w")
        lv.pack(side="left")
        self._text_labels.append(lv)
        self.settings_view_seg = SegmentedControl(
            r_view, [("cards", "卡片网格"), ("table", "列表表格")],
            value=self.s.view_mode, command=self.switch_view_mode, bg_key="card",
        )
        self.settings_view_seg.pack(side="right")
        self._themed_widgets.append(self.settings_view_seg)

        self.notify = tk.BooleanVar(value=self.s.notify)
        self._add_switch_row(pref_rows, "自动切换节点时发送系统通知", self.notify,
                             lambda: self.save(notify=self.notify.get()))
        try:
            enabled = startup_enabled()
        except OSError:
            enabled = False
        self.startup = tk.BooleanVar(value=enabled)
        self._add_switch_row(pref_rows, "Windows 登录时自动启动", self.startup, self.toggle_startup)

        # 卡片 4：软件更新（GitHub）
        c4 = CardFrame(host, padx=16, pady=14)
        c4.pack(fill="x", pady=(0, 6), padx=(0, 6))
        self._themed_widgets.append(c4)
        self._add_card_header(c4.body, "软件更新（GitHub）", f"当前版本 v{APP_VERSION} · 支持自动检测并覆盖升级（保留本地配置）")

        upd_top = tk.Frame(c4.body, bd=0)
        upd_top.pack(fill="x", pady=(8, 8))
        self._card_frames.append(upd_top)
        lu = tk.Label(upd_top, text="GitHub 仓库", font=FONT_SM, anchor="w")
        lu.pack(side="left", padx=(0, 12))
        self._text_labels.append(lu)
        repo_var = tk.StringVar(value=self.s.update_repo)
        self.fields["update_repo"] = repo_var
        ttk.Entry(upd_top, textvariable=repo_var).pack(side="left", fill="x", expand=True)
        repo_var.trace_add("write", self.schedule_save)

        self.auto_update = tk.BooleanVar(value=self.s.auto_check_update)
        self._add_switch_row(c4.body, "启动时自动检查 GitHub 新版本", self.auto_update,
                             lambda: self.save(auto_check_update=self.auto_update.get()))

        upd_btns = tk.Frame(c4.body, bd=0)
        upd_btns.pack(fill="x", pady=(8, 0))
        self._card_frames.append(upd_btns)
        self.update_btn = PillButton(
            upd_btns, text="检查更新", command=lambda: self.check_updates(manual=True),
            variant="primary", padx=14, pady=6,
        )
        self.update_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.update_btn)
        rel_btn = PillButton(upd_btns, text="打开 Releases", command=self.open_releases, variant="tonal", padx=14, pady=6)
        rel_btn.pack(side="left")
        self._themed_widgets.append(rel_btn)

        self.update_bar = ttk.Progressbar(c4.body, mode="determinate", maximum=100, style="Update.Horizontal.TProgressbar")

    def _add_card_header(self, parent, title, subtitle):
        lbl = tk.Label(parent, text=title, font=FONT_BOLD, anchor="w")
        lbl.pack(fill="x")
        self._text_labels.append(lbl)
        sub = tk.Label(parent, text=subtitle, font=(FONT_FAMILY, 8), anchor="w")
        sub.pack(fill="x", pady=(2, 0))
        self._muted_labels.append(sub)

    def _add_switch_row(self, parent, text, var, command):
        row = tk.Frame(parent, bd=0)
        row.pack(fill="x", pady=5)
        self._card_frames.append(row)
        lbl = tk.Label(row, text=text, font=FONT_SM, anchor="w")
        lbl.pack(side="left")
        self._text_labels.append(lbl)
        sw = ToggleSwitch(row, var, command=command, scale=self.scale * 0.92)
        sw.pack(side="right")
        self._themed_widgets.append(sw)
        return sw

    def select_page(self, idx):
        self.active_page = idx
        for i, page in enumerate(self.pages):
            if i == idx:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()
            self.nav_items[i].set_selected(i == idx)

    def _shortcut_search(self, _=None):
        self.select_page(0)
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")

    def toggle_theme(self):
        self.set_theme("light" if self.s.theme == "dark" else "dark")

    def set_theme(self, theme_name):
        if theme_name not in THEMES:
            return
        if self.s.theme != theme_name:
            self.save(theme=theme_name)
        self.apply_theme(theme_name)

    def apply_theme(self, theme_name):
        p = configure_ttk_style(self.root, theme_name)
        self.palette = p
        apply_win_titlebar(self.root, theme_name == "dark")

        for f in self._bg_frames:
            f.configure(bg=p["bg"])
        for f in self._card_frames:
            f.configure(bg=p["card"])
        for f in self._rail_frames:
            f.configure(bg=p["rail"])
        for lbl in self._text_labels:
            lbl.configure(bg=p["card"], fg=p["text"])
        for lbl in self._muted_labels:
            lbl.configure(bg=p["card"], fg=p["muted"])
        for lbl in self._bg_text_labels:
            lbl.configure(bg=p["bg"], fg=p["text"])
        for lbl in self._bg_muted_labels:
            lbl.configure(bg=p["bg"], fg=p["muted"])

        self.rail_sep.configure(bg=p["border"])
        self.brand_icon_lbl.configure(bg=p["rail"])
        self.brand_title.configure(bg=p["rail"], fg=p["text"])
        self.brand_sub.configure(bg=p["rail"], fg=p["muted"])

        self.rail_status_card.configure(bg=p["card"], highlightbackground=p["border"], highlightcolor=p["border"])
        self._rail_status_row.configure(bg=p["card"])
        self.rail_lamp.configure(bg=p["card"])
        self.rail_state_lbl.configure(bg=p["card"], fg=p["text"])
        self.rail_countdown_lbl.configure(bg=p["card"], fg=p["muted"])

        self.lamp.configure(bg=p["card"])
        self.delay_badge.configure(bg=p["card_alt"], highlightbackground=p["border"], highlightcolor=p["border"])
        self.hero_delay_lbl.configure(bg=p["card_alt"])
        self.status_label.configure(bg=p["card"])

        for w in self._themed_widgets:
            w.apply_theme(p)
        for chip in self.region_chips.values():
            chip.apply_theme(p)

        self.theme_toggle_btn.set_text("☀ 浅色主题" if theme_name == "dark" else "🌙 深色主题")
        self.theme_seg.set(theme_name)

        for tag, ink in p["status_inks"].items():
            self.table.tag_configure(tag, foreground=ink)
        self.table.tag_configure("active", background=p["active_card"])
        self.log_table.tag_configure("switch", foreground=p["success"])
        self.log_table.tag_configure("error", foreground=p["danger"])
        self.log_table.tag_configure("normal", foreground=p["text"])

        self.table_menu.configure(
            bg=p["card"], fg=p["text"],
            activebackground=p["primary_container"],
            activeforeground=p["on_primary_container"],
        )
        self._update_agent_pills()
        self._apply_status_colors(self.last_status_color)
        self.render()
        self._refresh_log_table()

    def _apply_status_colors(self, color):
        self.last_status_color = color
        p = self.palette
        ink = p["status_inks"].get(color, p["danger"])
        self.lamp.configure(foreground=ink)
        self.rail_lamp.configure(foreground=ink)
        self.hero_delay_lbl.configure(fg=ink)
        self.status_label.configure(fg=ink)

    def _refresh_mode_desc(self):
        desc = {
            "阈值切换": "超时或超阈值连续两次时，自动切至池内最快节点",
            "稳住 IP": "单选锁定一个国家，连通则保持不变，连败两次再同区切换",
            "速度优先": f"每轮测速，比当前快至少 {self.s.speed_delta} ms 时自动切至最快节点",
        }
        self.mode_desc_var.set(desc.get(active_mode(self.s), ""))

    def _update_agent_pills(self):
        for target, btn in self.agent_btns.items():
            btn.set_variant("active_tonal" if self.s.group == target else "tonal")

    def _apply_view_mode_visibility(self):
        if self.s.view_mode == "cards":
            self.table_card.pack_forget()
            self.card_grid.pack(fill="both", expand=True)
        else:
            self.card_grid.pack_forget()
            self.table_card.pack(fill="both", expand=True)

    def switch_view_mode(self, mode):
        if mode not in ("cards", "table"):
            return
        if self.s.view_mode != mode:
            self.save(view_mode=mode)
        self.view_seg.set(mode)
        self.settings_view_seg.set(mode)
        self._apply_view_mode_visibility()
        self.render()

    def toggle_hide_timeout(self):
        self.save(hide_timeout=self.hide_timeout_var.get())
        self.render()

    def open_releases(self):
        repo = (self.fields.get("update_repo").get() if "update_repo" in self.fields else self.s.update_repo).strip()
        if repo:
            webbrowser.open(f"https://github.com/{repo}/releases")

    def exit_app(self):
        if self.override_cancel is not None:
            self.override_cancel.set()
            self.display("正在结束双出站设置，请稍候再退出。", "gray")
            return
        self.invalidate()
        self.tray.stop()
        self.root.destroy()

    def check_updates(self, manual=True):
        if self.updating or self.override_cancel is not None:
            if manual:
                self.display("正在检查或下载更新，请稍候…", "gray")
            return
        if manual and not self.commit_form():
            return
        repo = (self.s.update_repo or "").strip()
        if not repo:
            if manual:
                messagebox.showinfo("提示", "请先填写 GitHub 仓库（格式：用户名/仓库名）", parent=self.root)
            return
        self.updating = True
        self.update_btn.configure(state="disabled")
        if manual:
            self.display(f"正在从 GitHub ({repo}) 检查更新…", "gray")

        def worker():
            try:
                info = check_github_update(repo, APP_VERSION)
                self.events.put(("update_checked", manual, info, ""))
            except Exception as exc:
                self.events.put(("update_checked", manual, None, str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def start_upgrade(self, info):
        if not info.download_url:
            webbrowser.open(info.html_url)
            return
        self.updating = True
        self.update_btn.configure(state="disabled")
        self.update_bar.configure(value=0)
        self.update_bar.pack(fill="x", pady=(10, 0))
        self.display(f"正在下载更新 {info.tag}…", "gray")

        def worker():
            try:
                dest = Path(tempfile.gettempdir()) / (info.asset_name or f"FlClashMonitor-{info.tag}.exe")
                last_pct = [-1]

                def on_progress(done, total):
                    pct = int(done * 100 / total) if total > 0 else -1
                    if pct != last_pct[0]:
                        last_pct[0] = pct
                        self.events.put(("update_progress", info.tag, done, total))

                download_update(info.download_url, dest, progress=on_progress)
                self.events.put(("update_downloaded", info, str(dest), ""))
            except Exception as exc:
                self.events.put(("update_downloaded", info, "", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_upgrade(self, info, path_str):
        installer_path = Path(path_str)
        restart_env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        try:
            if info.is_installer:
                subprocess.Popen([
                    str(installer_path),
                    "/SP-", "/SILENT", "/NORESTART",
                    "/CLOSEAPPLICATIONS", "/FORCECLOSEAPPLICATIONS",
                    "/AUTORUN=1", f"/DIR={ROOT}",
                ], env=restart_env)
                self.exit_app()
            elif getattr(sys, "frozen", False):
                target_exe = Path(sys.executable).resolve()
                script = Path(tempfile.gettempdir()) / f"flclash_upgrade_{os.getpid()}.ps1"
                script.write_text(
                    f"$pidToWait = {os.getpid()}\n"
                    "for ($i = 0; $i -lt 60; $i++) {\n"
                    "  if (-not (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue)) { break }\n"
                    "  Start-Sleep -Milliseconds 250\n"
                    "}\n"
                    f"Copy-Item -LiteralPath '{installer_path}' -Destination '{target_exe}' -Force\n"
                    f"Start-Process -FilePath '{target_exe}' -WorkingDirectory '{target_exe.parent}'\n"
                    f"Remove-Item -LiteralPath '{installer_path}' -Force -ErrorAction SilentlyContinue\n"
                    "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n",
                    encoding="utf-8-sig",
                )
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                    env=restart_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.exit_app()
            else:
                messagebox.showinfo(
                    "更新已下载",
                    f"当前为源码运行模式，已将新版本下载到：\n{installer_path}",
                    parent=self.root,
                )
        except OSError as exc:
            messagebox.showerror("启动升级失败", str(exc), parent=self.root)

    def bind_flclash(self):
        if self.override_cancel is not None:
            return
        try:
            api, secret, source = discover_controller()
        except (FileNotFoundError, ValueError) as exc:
            self.display(str(exc), "gray")
            messagebox.showwarning("无法自动绑定", str(exc), parent=self.root)
            return
        self.fields["api"].set(api)
        self.fields["secret"].set(secret)
        if not self.commit_form():
            return
        self.bind_source = source
        self.display(f"已从 {source} 读取地址与 Secret，正在连接并初始化…", "gray")
        self.launch("bind")

    def configure_override(self, restore=False):
        if self.override_cancel is not None:
            self.override_cancel.set()
            return
        if self.updating:
            self.display("正在检查或下载更新，请稍候再配置双出站。", "gray")
            return
        if not self.commit_form():
            return
        cancel = self.override_cancel = threading.Event()
        self.invalidate()
        self.pending = None
        self.setup_button.configure(text="取消等待")
        self.restore_button.configure(state="disabled")
        self.display("正在检查当前 FlClash 订阅和双出站…", "gray")

        def progress(message):
            self.events.put(("override_progress", message))

        def worker():
            try:
                root = find_root()
                exe = find_executable()
                running = False
                deadline = time.monotonic() + 180
                while not cancel.is_set():
                    with_lock = False
                    try:
                        with offline_lock(root):
                            with_lock = True
                            change_override(root, "" if restore else override_script_text(), restore=restore)
                        break
                    except BlockingIOError:
                        if with_lock:
                            raise
                        if not running:
                            running = True
                            if not restore:
                                try:
                                    result = verify_live(root)
                                except (OSError, requests.RequestException, ValueError, KeyError, TypeError):
                                    pass
                                else:
                                    self.events.put(("override_done", result, ""))
                                    return
                            check_current_profile(root)
                            progress("请从 FlClash 托盘菜单选择「退出」。检测到退出后会自动继续。")
                        if time.monotonic() >= deadline:
                            raise SetupError("等待 FlClash 退出超时。请从托盘退出 FlClash 后重试。")
                        cancel.wait(0.5)
                else:
                    raise InterruptedError
                if exe:
                    try:
                        subprocess.Popen([str(exe)], cwd=exe.parent, close_fds=True)
                    except OSError:
                        exe = None
                if restore:
                    message = "已还原当前订阅覆写。" if exe else "已还原当前订阅覆写，请打开 FlClash。"
                    self.events.put(("override_done", None, message))
                    return
                progress("覆写已写入，正在核验双出站…" if exe else "覆写已写入，请打开 FlClash 以完成核验。")
                self.events.put(("override_done", wait_verify(root, cancel, progress), ""))
            except InterruptedError:
                self.events.put(("override_done", None, "已停止等待。若覆写已经写入，可重新核验或还原。"))
            except SetupError as exc:
                self.events.put(("override_error", str(exc)))
            except (OSError, ValueError, TypeError, KeyError):
                self.events.put(("override_error", "无法读取或更新 FlClash 数据。请确认 FlClash 已退出，或使用手动复制入口。"))
            except Exception:
                self.events.put(("override_error", "双出站设置未完成。请检查 FlClash 版本、订阅和本地数据权限。"))

        threading.Thread(target=worker, daemon=True).start()

    def copy_override_script(self):
        try:
            text = override_script_text()
        except OSError:
            messagebox.showerror("脚本读取失败", "请重新安装 FlClash 节点监控。", parent=self.root)
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update_idletasks()
        self.display("已复制脚本。请在 FlClash 新建脚本，并在当前订阅的覆写设置中选中它。", "#219b67")

    def copy_node_name(self, name):
        self.root.clipboard_clear()
        self.root.clipboard_append(name)
        self.root.update_idletasks()
        self.display(f"已复制节点名称：{name}", "#219b67")

    def toggle_startup(self):
        desired = self.startup.get()
        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                if desired:
                    winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, startup_command())
                else:
                    try:
                        winreg.DeleteValue(key, RUN_NAME)
                    except FileNotFoundError:
                        pass
        except OSError as exc:
            self.startup.set(not desired)
            messagebox.showerror("自启设置失败", str(exc), parent=self.root)

    def _set_log_filter(self, kind):
        self.log_filter = kind
        self._refresh_log_table()

    def _refresh_log_table(self):
        self.log_table.delete(*self.log_table.get_children())
        shown = 0
        for row, kind in reversed(self.logs):
            if self.log_filter == "switch" and kind != "switch":
                continue
            if self.log_filter == "error" and kind != "error":
                continue
            self.log_table.insert("", "end", values=row, tags=(kind,))
            shown += 1
        self.log_count_var.set(f"显示 {shown} / 共 {len(self.logs)} 条")

    def record(self, group, reason, switch=None):
        nodes = delay = "—"
        kind = "error"
        if switch:
            nodes = f"{switch.old} → {switch.new}"
            delay = f"{metric(switch.old_delay)} → {metric(switch.new_delay)}"
            kind = "switch"
        row = (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), group or "—", nodes, delay, reason)
        self.logs.append((row, kind))
        self._refresh_log_table()

    def clear_log(self):
        self.logs.clear()
        self._refresh_log_table()

    def export_log(self):
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".txt",
            filetypes=[("文本日志", "*.txt")], initialfile="节点切换日志.txt",
        )
        if path:
            try:
                rows = [("时间", "策略组", "原节点 → 新节点", "延迟变化", "原因"), *(r for r, _ in self.logs)]
                Path(path).write_text("\n".join("\t".join(row) for row in rows), encoding="utf-8-sig")
            except OSError as exc:
                messagebox.showerror("导出失败", str(exc), parent=self.root)

    def update_pause_label(self):
        self.pause_button.configure(text="恢复自动切换" if self.s.paused else "暂停自动切换")
        self.pause_button.set_variant("danger" if self.s.paused else "tonal")

    def toggle_pause(self):
        self.save(paused=not self.s.paused)

    def schedule_save(self, *_):
        self.dirty = True
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
        self.form_timer = self.root.after(650, self.commit_form)

    def commit_form(self):
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        fields = {k: v.get().strip() for k, v in self.fields.items()}
        for key in ("interval", "threshold", "speed_delta"):
            try:
                fields[key] = int(fields[key])
            except ValueError:
                self.status.set("设置未保存：间隔、阈值和防抖差值需要填写整数")
                return False
        if self.save(**fields):
            self.dirty = False
            return True
        return False

    def invalidate(self):
        self.cancel.set()
        self.cancel = threading.Event()
        self.generation += 1
        self.next_run = 0

    def save(self, **updates):
        try:
            old = self.s
            s = validated(replace(old, **updates))
            if s != old or not CONFIG.exists():
                tmp = CONFIG.with_suffix(".tmp")
                tmp.write_text(json.dumps(asdict(s), ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, CONFIG)
                self.s = s
                affected = ("group", "regions", "api", "url", "secret", "threshold", "group_modes", "paused")
                if any(getattr(old, k) != getattr(s, k) for k in affected):
                    self.invalidate()
                elif s.interval != old.interval:
                    self.next_run = time.monotonic() + s.interval
                if (old.api, old.secret) != (s.api, s.secret):
                    self.data, self.values, self.current = {}, {}, ""
                    self.group["values"] = ()
                    self.render()
                self._refresh_mode_desc()
                self.update_pause_label()
                self.tray.update_menu()
            return True
        except (TypeError, OSError, ValueError) as exc:
            self.status.set(f"设置未保存：{exc}")
            return False

    def hide(self):
        if (self.dirty or not CONFIG.exists()) and not self.commit_form():
            discard = messagebox.askyesno(
                "设置未保存",
                "是否放弃未保存修改并最小化到托盘？选择“否”返回修改。", parent=self.root,
            )
            if not discard:
                self.select_page(2)
                return
            for key, var in self.fields.items():
                var.set(getattr(self.s, key))
            if self.form_timer:
                self.root.after_cancel(self.form_timer)
                self.form_timer = None
            self.dirty = False
        self.root.withdraw()

    def select_group(self, _):
        self.activate_group(self.group.get())

    def activate_group(self, target):
        if self.data.get(target, {}).get("type", "").lower() != "selector":
            self.group.set(self.s.group)
            self._update_agent_pills()
            self.status.set(f"未找到策略组「{target}」，请先在连接与设置页刷新节点")
            return
        saved = dict(self.s.group_regions)
        if self.s.group:
            saved[self.s.group] = list(self.s.regions)
        if self.save(group=target, regions=tuple(saved.get(target, ())), group_regions=saved):
            self.group.set(target)
            self._update_agent_pills()
            self.mode_seg.set(active_mode(self.s))
            self._refresh_mode_desc()
            self.values = {}
            self.current = ""
            self.render()
            self.hero_node_var.set(target)
            self.hero_delay_var.set("—")
            self.summary.set(f"{target} · 等待测速")
            self.display(f"{target} | 正在刷新", "gray")
        else:
            self.group.set(self.s.group)
            self._update_agent_pills()

    def select_mode(self, new_mode=None):
        if new_mode is None:
            new_mode = self.mode_seg.get()
        if not self.s.group:
            self.mode_seg.set(active_mode(self.s))
            return
        updates = {"group_modes": {**self.s.group_modes, self.s.group: new_mode}}
        if new_mode == "稳住 IP":
            current_region = region(self.current) if self.current else "其他"
            if len(self.s.regions) == 1:
                chosen = self.s.regions
            elif current_region != "其他" and (not self.s.regions or current_region in self.s.regions):
                chosen = (current_region,)
            elif self.s.regions:
                chosen = (self.s.regions[0],)
            else:
                chosen = (current_region,) if current_region != "其他" else ()
            if chosen != tuple(self.s.regions):
                updates["regions"] = chosen
                updates["group_regions"] = {**self.s.group_regions, self.s.group: list(chosen)}
        if self.save(**updates):
            self.mode_seg.set(new_mode)
            self._refresh_mode_desc()
            self.render()
        else:
            self.mode_seg.set(active_mode(self.s))

    def select_all(self, value):
        if active_mode(self.s) == "稳住 IP":
            return
        if self.save(regions=tuple(self.region_keys) if value else ()):
            self.render()

    def on_chip_click(self, key):
        if active_mode(self.s) == "稳住 IP":
            if self.save(regions=(key,)):
                self.render()
            return
        selected = set(self.s.regions)
        if key in selected:
            selected.discard(key)
        else:
            selected.add(key)
        if self.save(regions=tuple(sorted(selected))):
            self.render()

    def render(self):
        nodes = members(self.data, self.s.group)
        keys = sorted({region(n) for n in nodes})
        is_stable = active_mode(self.s) == "稳住 IP"
        if keys != self.region_keys:
            for widget in self.chip_grid.winfo_children():
                widget.destroy()
            self.region_chips.clear()
            self.region_keys = keys
            for key in keys:
                chip = FilterChip(self.chip_grid, key, command=self.on_chip_click)
                chip.apply_theme(self.palette)
                self.region_chips[key] = chip
        regions = candidate_regions(self.s, self.current)
        for button in self.bulk_buttons:
            if is_stable:
                button.pack_forget()
            elif not button.winfo_manager():
                button.pack(side="left", padx=(8, 0))
        for key, chip in self.region_chips.items():
            chip.set_selected(key in regions)
        self.wrap_regions()

        pool = [n for n in nodes if region(n) in regions]
        pool_set = set(pool)
        query = self.search.get().casefold()
        shown = [n for n in pool if query in (n + " " + region(n)).casefold()]
        if self.s.hide_timeout:
            shown = [n for n in shown if not (n in self.values and self.values[n] is None)]
        if self.current and self.current not in shown:
            shown.append(self.current)

        if self.sort_key == "delay":
            tested = [n for n in shown if self.values.get(n) is not None]
            pending = [n for n in shown if self.values.get(n) is None]
            shown = sorted(tested, key=self.values.get, reverse=self.descending) + pending
        else:
            key_fn = region if self.sort_key == "region" else str.casefold
            shown.sort(key=key_fn, reverse=self.descending)

        self.stats.set(f"组内 {len(nodes)} · 候选 {len(pool)} · 显示 {len(shown)}")

        # 更新卡片网格或表格
        card_items = []
        self.table.delete(*self.table.get_children())
        for n in shown:
            delay = self.values.get(n)
            label = metric(delay) if delay else ("超时" if n in self.values else "待测")
            color_key = latency_color(self.values, n, self.s.threshold)
            is_active = n == self.current
            state = ("当前" if n in pool_set else "当前 · 池外") if is_active else ""
            card_items.append((n, region(n), label, color_key, state, is_active))
            tags = [color_key]
            if is_active:
                tags.append("active")
            self.table.insert("", "end", iid=n, values=(n, region(n), label, state), tags=tags)

        if self.s.view_mode == "cards":
            self.card_grid.set_items(card_items)

    def wrap_regions(self, event=None):
        widgets = [self.region_chips[k] for k in self.region_keys if k in self.region_chips]
        if not widgets:
            return
        width = event.width if event else self.chip_grid.winfo_width()
        if width <= 10:
            width = 680
        max_w = max(w.winfo_reqwidth() + 8 for w in widgets)
        columns = max(1, width // max(60, max_w))
        for i, widget in enumerate(widgets):
            widget.grid(row=i // columns, column=i % columns, sticky="w", padx=(0, 6), pady=(0, 5))

    def sort(self, key):
        self.descending = not self.descending if self.sort_key == key else False
        self.sort_key = key
        arrow = " ↓" if self.descending else " ↑"
        labels = {"delay": "延迟", "name": "名称", "region": "地区"}
        for k, btn in self.sort_seg._buttons.items():
            btn.configure(text=labels[k] + (arrow if k == key else ""))
        self.sort_seg.set(key)
        self.render()

    def refresh(self):
        if self.commit_form():
            self.launch("refresh")

    def manual(self, event):
        node = self.table.identify_row(event.y)
        if node:
            self.manual_node(node)

    def manual_node(self, node):
        if node and node != self.current:
            self.launch("manual", node)

    def _table_context_menu(self, event):
        node = self.table.identify_row(event.y)
        if not node:
            return
        self.table.selection_set(node)
        self._table_menu_node = node
        try:
            self.table_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.table_menu.grab_release()

    def launch(self, mode="check", node=None):
        if self.override_cancel is not None:
            return
        if self.busy:
            if mode != "check" or self.pending is None:
                self.pending = (mode, node, self.generation)
            return
        self.busy = True
        previous_delays = self.values.copy() if mode == "manual" else {}
        s, generation = self.s, self.generation
        token = self.cancel
        full = mode == "full" or self.root.state() not in ("withdrawn", "iconic")

        def valid():
            return not token.is_set()

        def worker():
            def emit(kind, *args):
                self.events.put((kind, generation, *args))
            try:
                api = Controller(s)
                data = api.proxies()
                group = data.get(s.group, {})
                current = group.get("now", "")
                values = {}
                note = ""
                switch = None
                if mode == "bind":
                    emit("bind_result", data)
                    return
                if group.get("type", "").lower() != "selector":
                    note = f"策略组「{s.group}」不可用" if s.group else "请选择监控策略组"
                elif mode == "refresh":
                    note = "连接成功，节点已刷新"
                elif mode == "manual":
                    if node not in members(data, s.group):
                        raise ValueError("节点列表已变化")
                    if not valid() or current == node:
                        return
                    old_delay = previous_delays.get(current)
                    new_delay = previous_delays.get(node)
                    api.switch(node)
                    actual = api.proxies()[s.group]["now"]
                    if actual != node:
                        raise ValueError("手动切换后策略组回读与目标不符")
                    switch = SwitchInfo(current, node, old_delay, new_delay, "手动切换")
                    current = actual
                else:
                    current, values, switch = check(api, data, valid, lambda msg: emit("progress", msg), probe_all=full)
                if switch:
                    emit("audit", s.group, switch.reason, switch)
                elif s.group and not group:
                    emit("audit", s.group, note, None)
                elif current in values and values[current] is None:
                    emit("audit", s.group, "当前节点复测失败", None)
                emit("result", data, current, values, switch, note)
            except Exception as exc:
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret, "•••")
                emit("audit", s.group, error, None)
                emit("error", error)
            finally:
                emit("done")

        threading.Thread(target=worker, daemon=True).start()

    def display(self, text, color):
        self.status.set(text)
        self._apply_status_colors(color)
        self.tray.title = text[:120]
        self.tray.icon = icon_image(color)

    def accept(self, event):
        kind, generation, *args = event
        if kind == "audit":
            self.record(*args)
            return
        if kind == "done":
            self.busy = False
            self.next_run = time.monotonic() + self.s.interval if generation == self.generation else 0
            if self.pending:
                mode, node, old = self.pending
                self.pending = None
                if old == self.generation:
                    self.launch(mode, node)
            return
        if generation != self.generation:
            return
        if kind == "error":
            self.values.clear()
            self.hero_node_var.set(self.current or "连接失败")
            self.hero_delay_var.set("—")
            self.summary.set(f"{self.s.group or '未选择策略组'} · 控制器未连通")
            self.rail_state_var.set("连接失败")
            self.render()
            self.display(f"控制器请求失败 | {args[0]}", "gray")
        elif kind == "progress":
            self.rail_state_var.set(args[0])
            self.display(args[0], "#db4444")
        elif kind == "bind_result":
            data = args[0]
            setup_dual = len(args) > 1 and args[1]
            self.data = data
            selectors = tuple(k for k, v in data.items() if v.get("type", "").lower() == "selector")
            self.group["values"] = selectors
            source = self.bind_source or "本地 FlClash"
            if not selectors:
                self.current = ""
                self.values.clear()
                self.render()
                self.display(f"已从 {source} 连接控制器，但未找到可用策略组，请先在 FlClash 加载订阅", "gray")
                return
            chosen = self.s.group
            dual_groups = tuple(group for _, group, _ in ROUTES)
            if setup_dual and chosen not in dual_groups:
                chosen = dual_groups[0]
            if chosen not in selectors:
                for preferred in ("Antigravity 出站", "Codex 出站"):
                    if preferred in selectors:
                        chosen = preferred
                        break
                else:
                    chosen = selectors[0]
            saved_regions = dict(self.s.group_regions)
            regions = tuple(self.s.regions) if chosen == self.s.group else tuple(saved_regions.get(chosen, ()))
            if not regions and chosen not in saved_regions:
                all_regions = tuple(sorted({region(n) for n in members(data, chosen)}))
                if self.s.group_modes.get(chosen) == "稳住 IP":
                    now_region = region(data.get(chosen, {}).get("now", ""))
                    regions = (now_region,) if now_region in all_regions else all_regions[:1]
                else:
                    regions = all_regions
            changed_cfg = chosen != self.s.group or regions != tuple(self.s.regions)
            if changed_cfg:
                saved_regions[chosen] = list(regions)
                self.save(group=chosen, regions=regions, group_regions=saved_regions)
            else:
                self.pending = ("full", None, self.generation)
            self.group.set(chosen)
            self._update_agent_pills()
            self.mode_seg.set(active_mode(self.s))
            self._refresh_mode_desc()
            self.current = data.get(chosen, {}).get("now", "")
            self.hero_node_var.set(self.current or chosen)
            self.render()
            if setup_dual or all(group in selectors for group in dual_groups):
                self.select_page(0)
                self.display(
                    f"已核验双出站，正在监控「{chosen}」…" if setup_dual else f"已从 {source} 绑定「{chosen}」，正在测速…",
                    "#219b67",
                )
            else:
                self.display(
                    f"已从 {source} 绑定并选中「{chosen}」；如需双出站，可点击「一键配置双出站」",
                    "#219b67",
                )
        elif kind == "result":
            self.data, self.current, values, switch, note = args
            self.values = {n: v for n, v in self.values.items() if n in self.data}
            self.values.update(values)
            self.group["values"] = tuple(k for k, v in self.data.items() if v.get("type", "").lower() == "selector")
            self._update_agent_pills()
            self.render()
            delay = metric(self.values.get(self.current))
            if self.current in self.values and self.values[self.current] is None:
                delay = "超时"
            self.hero_node_var.set(self.current or "未选择节点")
            self.hero_delay_var.set(delay)
            state = "已暂停切换" if self.s.paused else "监控中"
            self.rail_state_var.set(state)
            areas = "、".join(candidate_regions(self.s, self.current)) or "未选择"
            self.summary.set(f"{self.s.group or '未选择策略组'} · {active_mode(self.s)} · {state} · 候选：{areas}")
            color = latency_color(self.values, self.current, self.s.threshold)
            self.display(note or f"{self.s.group or '未选择策略组'} · {self.current or '未知节点'} · {delay} | {active_mode(self.s)} · {state}", color)
            if not note:
                self.tray.title = f"{self.tray.title} | 候选：{areas}"[:120]
            if switch and self.s.notify:
                self.tray.notify(self.current, "FlClash 已切换节点")

    def tick(self):
        while not self.events.empty():
            event = self.events.get()
            if event[0] == "override_progress":
                self.display(event[1], "gray")
            elif event[0] in ("override_done", "override_error"):
                self.override_cancel = None
                self.setup_button.configure(text="一键配置双出站")
                self.restore_button.configure(state="normal")
                if event[0] == "override_error":
                    self.display(event[1], "#db4444")
                    messagebox.showwarning("双出站设置未完成", event[1], parent=self.root)
                elif event[1] is None:
                    self.display(event[2], "gray")
                    messagebox.showinfo("FlClash 双出站", event[2], parent=self.root)
                else:
                    api, secret, data = event[1]
                    self.fields["api"].set(api)
                    self.fields["secret"].set(secret)
                    if self.commit_form():
                        self.accept(("bind_result", self.generation, data, True))
                        messagebox.showinfo(
                            "双出站配置完成",
                            "两个策略组和本地端口均已核验。\n\n"
                            "Antigravity：127.0.0.1:17890\nCodex：127.0.0.1:17891",
                            parent=self.root,
                        )
            elif event[0] == "update_checked":
                _, manual, info, err = event
                self.updating = False
                self.update_btn.configure(state="normal")
                if err:
                    if manual:
                        self.display(f"检查更新失败：{err}", "gray")
                        messagebox.showwarning("检查更新失败", err, parent=self.root)
                elif info is None:
                    if manual:
                        self.display(f"当前已是最新版本 v{APP_VERSION}", "#219b67")
                        messagebox.showinfo("检查更新", f"当前已是最新版本 v{APP_VERSION}。", parent=self.root)
                else:
                    notes = (info.notes[:400] + "…") if len(info.notes) > 400 else (info.notes or "暂无更新说明")
                    self.root.deiconify()
                    self.root.lift()
                    ok = messagebox.askyesno(
                        "发现新版本",
                        f"检测到新版本 {info.tag}（当前 v{APP_VERSION}）\n\n更新内容：\n{notes}\n\n"
                        "是否立即下载并自动覆盖升级？（将保留你的 config.json 配置）",
                        parent=self.root,
                    )
                    if ok:
                        self.start_upgrade(info)
            elif event[0] == "update_progress":
                _, tag, done, total = event
                if total > 0:
                    pct = int(done * 100 / total)
                    mb = done / (1024 * 1024)
                    total_mb = total / (1024 * 1024)
                    self.update_bar.configure(value=pct)
                    self.status.set(f"正在下载更新 {tag}：{pct}%（{mb:.1f} / {total_mb:.1f} MB）")
                else:
                    self.status.set(f"正在下载更新 {tag}：{done / (1024 * 1024):.1f} MB")
            elif event[0] == "update_downloaded":
                _, info, path_str, err = event
                self.updating = False
                self.update_btn.configure(state="normal")
                self.update_bar.pack_forget()
                if err:
                    self.display(f"下载更新失败：{err}", "#db4444")
                    if messagebox.askyesno("下载失败", f"{err}\n\n是否改为在浏览器打开 GitHub Releases 页面手动下载？", parent=self.root):
                        webbrowser.open(info.html_url)
                else:
                    self.apply_upgrade(info, path_str)
                    return
            elif event[0] != "action":
                self.accept(event)
            elif event[1] == "show":
                self.root.deiconify()
                self.root.lift()
            elif event[1] == "exit":
                self.exit_app()
                return
            elif event[1] == "pause":
                self.toggle_pause()
            elif event[1] == "update":
                self.check_updates(manual=True)
            else:
                self.launch("full")
        if self.override_cancel is None and not self.busy and time.monotonic() >= self.next_run:
            self.launch()
        if self.override_cancel is not None:
            self.countdown.set("双出站设置中")
        elif self.busy:
            self.countdown.set("巡检中")
        elif not math.isfinite(self.next_run):
            self.countdown.set("待绑定")
        else:
            self.countdown.set(f"下次巡检 {max(0, math.ceil(self.next_run - time.monotonic()))} 秒")
        self.root.after(180, self.tick)


def run_single():
    # 同一登录会话共用一个自动复位事件。已有实例通过事件唤起设置窗口。
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateEventW(None, False, False, r"Local\FlClashMonitor.Show.3E438C16")
    already_running = ctypes.get_last_error() == 183
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if already_running:
            kernel.SetEvent(handle)
            return
        enable_dpi()
        root = tk.Tk()
        app = App(root)

        def receive_activation():
            if kernel.WaitForSingleObject(handle, 0) == 0:
                root.deiconify()
                root.lift()
                root.attributes("-topmost", True)
                root.after_idle(lambda: root.attributes("-topmost", False))
                root.focus_force()
            root.after(150, receive_activation)

        root.after(150, receive_activation)
        root.mainloop()
    finally:
        kernel.CloseHandle(handle)


if __name__ == "__main__":
    run_single()

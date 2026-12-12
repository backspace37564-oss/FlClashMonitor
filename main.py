import ctypes
from contextlib import nullcontext
from ctypes import wintypes
import json
import os
import math
import queue
import re
import subprocess
import shutil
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
from PIL import ImageTk
from config_store import decode_config, install_backup, restore_candidate, write_config_json
from diagnostics import (
    LEVELS, Finding, diagnostic_repair_plan, error_report, match_target,
    diagnostic_export_payload, redact_text, require_current_evidence, route_rule_findings, run_diagnostics,
)
from flclash_setup import (
    SCRIPT_NAME, SetupError, change_override, check_current_profile, find_executable, find_root,
    offline_lock, start_flclash, stop_flclash, wait_verify,
)
from monitor import (
    APP_VERSION, AUTO_GROUP_TYPES, CORE_MODE_LABELS, CORE_MODES, MODES, ROUTE_ORDER, ROUTE_SPECS,
    RELIABILITY_ROUTES, COOLDOWN_KIND_LABELS,
    DEFAULT_DOMESTIC_DOMAINS, DOMESTIC_PROVIDERS, ProbeCoordinator, ProbeUnavailable, Settings,
    DOMESTIC_DEFAULTS_VERSION, DOMESTIC_HEALTH_DOMAINS,
    SwitchInfo, active_mode, candidate_regions, check_github_update, check_groups,
    Controller, core_mode, detect_system_theme, discover_controller, download_update, effective_group_chain, group_policy,
    confirm_manual_selection, initial_regions, members, normalize_group_policy, probe_domains,
    normalize_cooldowns, reconcile_group_measurements, reconcile_group_snapshot,
    read_windows_proxy_state, region, resolved_theme, route_cooldown_remaining, validated,
    domestic_probe_targets, route_domain_conflicts, validate_route_domains,
    quality_grade,
)
from quality import (
    ProbeResult, QualitySnapshotChanged, QualityStore, node_fingerprint, probe_shard, subscription_signature,
)
from ui_kit import (
    CardFrame, FONT, FONT_BOLD, FONT_FAMILY, FONT_HERO, FONT_METRIC, FONT_SM, FONT_TITLE,
    FilterChip, NavRailItem, NodeCardGrid, PillButton, RouteStatusCard, ScrollArea, SegmentedControl,
    THEMES, ToggleSwitch, apply_win_titlebar, configure_ttk_style, render_app_icon,
    system_animations_enabled,
)
from update_guard import (download_dest, installed_build, normalize_digest, release_kind, releases_page,
                          sha256_file, upgrade_script_text, validate_release_asset, verify_file_digest)
from egress_probe import compare_egress, run_verified_check
from leakguard import fingerprint_config, resolve_terminal


ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CONFIG_DIR = Path(
    os.environ.get("FLCLASHMONITOR_CONFIG_DIR")
    or (os.environ.get("APPDATA") or str(ROOT))
) / "FlClashMonitor"
DEFAULT_CONFIG = CONFIG_DIR / "config.json"
CONFIG = DEFAULT_CONFIG


def migrate_legacy_file(source, destination):
    """Copy once without overwriting or deleting the user's existing file."""
    if not source.is_file() or destination.exists():
        return
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_suffix(".migration.tmp")
    shutil.copyfile(source, tmp)
    os.replace(tmp, destination)


def migrate_user_files():
    if CONFIG != DEFAULT_CONFIG:
        return
    for name in ("config.json", "quality_history.json"):
        migrate_legacy_file(ROOT / name, CONFIG_DIR / name)


def override_script_text(settings=None):
    text = (Path(__file__).resolve().parent / "installer" / SCRIPT_NAME).read_text(encoding="utf-8-sig")
    if settings is None:
        return text

    def replace_block(start_marker, end_marker, payload):
        nonlocal text
        pattern = rf"/\* {start_marker} \*/.*?/\* {end_marker} \*/"
        if len(re.findall(pattern, text, flags=re.S)) != 1:
            raise ValueError(
                f"覆写模板标记 {start_marker} 缺失或重复，已停止生成。"
                "请使用「手动复制脚本」或恢复 installer 模板。"
            )
        text = re.sub(
            pattern,
            lambda _: f"/* {start_marker} */{payload}/* {end_marker} */",
            text,
            flags=re.S,
        )

    for slot, marker in (
        ("google", "GOOGLE"),
        ("codex", "CODEX"),
        ("claude", "CLAUDE"),
        ("muse", "MUSE"),
        ("other", "OTHER"),
    ):
        target = json.dumps(settings.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"]),
                            ensure_ascii=False)
        replace_block(f"MONITOR_{marker}_TARGET", f"MONITOR_{marker}_TARGET_END", target)
    for marker, domains in (
        ("DOMESTIC", settings.domestic_domains),
        ("CODEX", settings.codex_domains),
        ("CLAUDE", settings.claude_domains),
        ("MUSE", settings.muse_domains),
    ):
        payload = json.dumps(list(domains), ensure_ascii=False, indent=2)
        replace_block(f"MONITOR_{marker}_START", f"MONITOR_{marker}_END", payload)
    return text


def parse_domain_text(value):
    return tuple(dict.fromkeys(
        item.strip().lower() for item in re.split(r"[,;\s]+", value) if item.strip()
    ))


def ensure_rule_mode(controller):
    """六路分流依赖 Mihomo 规则模式；应用后自动核对并切换。"""
    runtime = controller.configs()
    if core_mode(runtime) != "rule":
        runtime = controller.set_mode("rule")
    return runtime


def verify_switch_route(api):
    """Automatic writes require fresh evidence that this selector still owns its route."""
    s = api.s
    slot = next((k for k in ROUTE_ORDER if s.route_bindings.get(k) == s.group), None)
    if slot is None or route_cooldown_remaining(s, slot):
        raise ProbeUnavailable("组未绑定或正在冷却，本轮只测速。")
    if core_mode(api.configs()) != "rule":
        raise ProbeUnavailable("当前不在规则模式，本轮只测速。")
    finding = route_rule_findings(s, api.rules())[slot]
    if finding.level != "ok":
        raise ProbeUnavailable(f"{finding.title}未确认，本轮只测速。请运行一键自查。")


def verify_applied_routes(controller, settings):
    ensure_rule_mode(controller)
    findings = route_rule_findings(settings, controller.rules())
    unconfigured = {slot for slot, domains in (("codex", settings.codex_domains),
                                               ("claude", settings.claude_domains),
                                               ("muse", settings.muse_domains),
                                               ("domestic", settings.domestic_domains)) if not domains}
    for slot, result in findings.items():
        if ((slot in unconfigured and result.code == "route.unconfigured")
                or result.code in ("route.history_unknown", "route.broader_direct")):
            continue
        if result.level != "ok":
            raise SetupError(f"{result.title}未通过核验。{result.detail} 可打开「一键自查」查看。")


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


def route_group_options(proxies, slot):
    """Return bindable groups for one route, excluding the global-mode selector."""
    selectable = ("selector", *AUTO_GROUP_TYPES) if slot == "other" else ("selector",)
    options = [
        name for name, item in proxies.items()
        if str(item.get("type", "")).lower() in selectable and name != "GLOBAL"
    ]
    if slot == "other":
        options.append("DIRECT")
    return tuple(dict.fromkeys(options))


def route_policy_support(proxies, slot, group):
    kind = str(proxies.get(group, {}).get("type", "")).lower()
    selector = kind == "selector" and group != "GLOBAL"
    monitor = selector or (slot == "other" and (kind in AUTO_GROUP_TYPES or kind == "direct"))
    return monitor, selector


class App:
    def __init__(self, root):
        migrate_user_files()
        self.root = root
        self.s = Settings()
        self.config_read_failed = False
        warning = ""
        if CONFIG.exists():
            try:
                self.s = decode_config(CONFIG.read_bytes())
            except (ValueError, TypeError, OSError):
                self.config_read_failed = True
                warning = "配置读取失败，原文件已保留。请到「连接与设置」底部从文件恢复配置。"
        self.effective_theme = resolved_theme(self.s)
        self.data = {}
        self.values = {}
        self.current = ""
        self.generation = 0
        self.cancel = threading.Event()
        self.logs = deque(maxlen=200)
        self.route_results = {}
        self.probe_coordinator = ProbeCoordinator()
        self.route_next_due = {}
        self.domestic_health = {}
        self.quality_store = QualityStore(CONFIG.with_name("quality_history.json")).load()
        if self.quality_store.load_warning:
            warning = f"{warning}\n{self.quality_store.load_warning}" if warning else self.quality_store.load_warning
        self.quality_history = self.quality_store.data
        self.quality_signature = ""
        self.quality_save_job = None
        self._quality_cache = None
        self._quality_retry = None
        self._quality_blocked_until = 0
        self.quality_pending = False
        self.quality_skip_count = 0
        self.quality_progress = {"completed": 0, "total": 0, "current": ""}
        self.quality_last_full_scan = None
        self.quality_next_due = time.monotonic() + 120
        self.domestic_next_due = 0
        self.last_launch_kind = ""
        self.log_filter = "all"
        self.sort_key = "delay"
        self.descending = False
        self.dirty = False
        self._loading_form = False
        self.closing = False
        self.events = queue.Queue()
        self.busy = False
        self.pending = None
        self.next_run = 0
        self.fields = {}
        self.region_chips = {}
        self.region_keys = []
        self.form_timer = None
        self.group_timing_vars = {}
        self._loading_group_timing = False
        self._loading_domains = False
        self.bind_source = ""
        self.override_cancel = None
        self.pending_applied_domestic_domains = None
        self.pending_domestic_rules_verified = False
        self.updating = False
        self.runtime = {}
        self.live_other_target = ""
        self.live_rules = None
        self.route_conflicts = {}
        self.runtime_next_due = 0
        self.monitor_retry_at = 0
        self.next_node_sync = 0
        self.connection_stale = False
        self.diagnostic_busy = False
        self.diagnostic_repairing = False
        self.diagnostic_waiting = False
        self.diagnostic_report = None
        self.egress_last = {}
        self.egress_busy = False
        self.egress_next_due = 0.0
        self.leak_fingerprint = ""
        self.evidence_revision = 0
        self.egress_cancel = threading.Event()
        self.egress_note = None
        self.route_evidence = {}
        self._last_clock_second = -1
        self._last_clock_state = None
        self.active_worker_generation = None
        self.switch_lock = threading.Lock()
        self.runtime_busy = False
        self.runtime_loading = False
        self.runtime_revision = 0
        self.active_page = 0
        self.last_status_color = "gray"
        self.palette = THEMES.get(self.effective_theme, THEMES["dark"])
        self._themed_widgets = []
        self._bg_frames = []
        self._card_frames = []
        self._rail_frames = []
        self._text_labels = []
        self._muted_labels = []
        self._bg_text_labels = []
        self._bg_muted_labels = []
        self._variable_traces = []
        root.bind("<Destroy>", self._release_variable_traces, add="+")

        self.scale = root.winfo_fpixels("1i") / 96
        configure_ttk_style(root, self.effective_theme)
        root.title(f"FlClash 节点监控 v{APP_VERSION}")
        w = min(int(1220 * self.scale), root.winfo_screenwidth() - 40)
        h = min(int(860 * self.scale), root.winfo_screenheight() - 90)
        root.geometry(f"{w}x{h}")
        root.minsize(900, 660)
        root.protocol("WM_DELETE_WINDOW", self.hide)
        self.window_icon = ImageTk.PhotoImage(render_app_icon("brand", size=64), master=root)
        root.iconphoto(True, self.window_icon)

        rolled_back = "--update-rolled-back" in sys.argv[1:]
        if rolled_back:
            note = "便携版更新未完成，已恢复原版本。可在「连接与设置」中重新检查更新。"
            warning = f"{warning}\n{note}" if warning else note
        self._build_layout(warning)
        self.apply_theme(self.effective_theme)
        self.select_page(0)

        root.bind("<Control-f>", self._shortcut_search)
        root.bind("<F5>", lambda _: self.launch_multi(allow_switch=False))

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
                item("一键自查", action("diagnostics")),
                item("仅测速", action("check")),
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
            self.status.set("首次使用：点击「一键连接」自动连接已启动的 FlClash。")
        if not self.config_read_failed and not rolled_back and self.s.auto_check_update and self.s.update_repo:
            root.after(4500, lambda: self.check_updates(manual=False))
        if not self.config_read_failed and CONFIG.exists() and self.s.api:
            root.after_idle(self.refresh_runtime)
            root.after_idle(lambda: self.launch("refresh"))
        root.after(4000, self.sync_system_theme)
        root.after(100, self.tick)

    def _watch_value(self, variable, callback):
        token = variable.trace_add("write", callback)
        self._variable_traces.append((variable, token))

    def _release_variable_traces(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        while self._variable_traces:
            variable, token = self._variable_traces.pop()
            try:
                variable.trace_remove("write", token)
            except tk.TclError:
                pass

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
        for idx, (ico, title) in enumerate(
                [("⇄", "路由与托管"), ("☰", "切换日志"), ("⚙", "连接与设置"), ("✓", "一键自查")]):
            command = self.quick_action if idx == 3 else lambda i=idx: self.select_page(i)
            nav = NavRailItem(self.rail, ico, title, command=command)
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
        self.rail_countdown_lbl.configure(wraplength=max(104, rail_w - 54), justify="left")
        self.rail_countdown_lbl.pack(fill="x", pady=(3, 0))

        self.theme_toggle_btn = PillButton(
            rail_foot, text="🌓 跟随系统", command=self.toggle_theme, variant="tonal", padx=10, pady=6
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
        hero_right.pack(side="right", padx=(12, 0), before=hero_left)
        self._card_frames.append(hero_right)

        self.delay_badge = tk.Frame(hero_right, bd=0, highlightthickness=1, padx=12, pady=4)
        self.delay_badge.pack(side="left", padx=(0, 10))
        self.hero_delay_var = tk.StringVar(value="—")
        self.hero_delay_lbl = tk.Label(self.delay_badge, textvariable=self.hero_delay_var, font=FONT_METRIC)
        self.hero_delay_lbl.pack()

        self.quick_button = PillButton(
            hero_right, text="一键自查" if CONFIG.exists() else "一键连接", command=self.quick_action,
            variant="primary", padx=14, pady=7,
        )
        self.quick_button.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.quick_button)
        self.probe_btn = PillButton(
            hero_right, text="仅测速", command=lambda: self.launch_multi(allow_switch=False),
            variant="tonal", padx=10, pady=7,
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

        self.pages = [tk.Frame(self.page_host, bd=0) for _ in range(4)]
        for pg in self.pages:
            self._bg_frames.append(pg)

        self._build_monitor_page(self.pages[0])
        self._build_log_page(self.pages[1])
        self._build_settings_page(self.pages[2])
        self._build_diagnostic_page(self.pages[3])

        # 底部状态条（Material 3 圆角提示条）
        self.status_bar = CardFrame(self.main_area, padx=12, pady=7)
        self.status_bar.pack(side="bottom", fill="x", pady=(10, 0), before=self.page_host)
        self._themed_widgets.append(self.status_bar)
        self.status = tk.StringVar(value=warning or "等待连接")
        self.status_label = tk.Label(
            self.status_bar.body, textvariable=self.status, font=FONT_SM, anchor="w", justify="left"
        )
        self.status_label.pack(fill="x")
        self._status_wrap_job = None
        self._pending_status_width = 0
        self._last_status_width = -1
        self.status_bar.bind("<Configure>", self._schedule_status_wrap)

    def _schedule_status_wrap(self, event):
        self._pending_status_width = int(event.width)
        if self._status_wrap_job is not None:
            self.root.after_cancel(self._status_wrap_job)
        self._status_wrap_job = self.root.after(80, self._apply_status_wrap)

    def _apply_status_wrap(self):
        self._status_wrap_job = None
        width = self._pending_status_width
        if width <= 0 or width == self._last_status_width:
            return
        self._last_status_width = width
        self.status_label.configure(wraplength=max(260, width - 28))

    def _build_monitor_page(self, page):
        self.domestic_probe_count = tk.StringVar()
        self.domestic_probe_vars = {}
        self.domestic_probe_chips = {}
        self.probe_preset_buttons = []
        # Keep the node area usable when route cards wrap or either panel is expanded.
        self.monitor_controls = ScrollArea(page)
        self.monitor_controls.pack(fill="x")
        self.monitor_controls.canvas.configure(height=int(370 * self.scale))
        self._themed_widgets.append(self.monitor_controls)
        self._controls_size_job = None
        self._controls_focus = None
        page.bind("<Configure>", self._queue_controls_size, add="+")
        self.monitor_controls.inner.bind("<Configure>", self._queue_controls_size, add="+")
        route_card = CardFrame(self.monitor_controls.inner, padx=14, pady=11)
        route_card.pack(fill="x", pady=(0, 10))
        self._themed_widgets.append(route_card)
        route_head = tk.Frame(route_card.body, bd=0)
        route_head.pack(fill="x", pady=(0, 8))
        self._card_frames.append(route_head)
        route_title = tk.Label(route_head, text="流量去向", font=FONT_BOLD, anchor="w")
        route_title.pack(side="left")
        self._text_labels.append(route_title)
        self.probe_selector_btn = PillButton(
            route_head, text="国产测速勾选", command=self.open_probe_selector,
            variant="tonal", padx=10, pady=4,
        )
        self.probe_selector_btn.pack(side="right")
        self._themed_widgets.append(self.probe_selector_btn)
        route_hint = tk.Label(
            route_head, text="六路独立托管", font=(FONT_FAMILY, 8), anchor="e"
        )
        route_hint.pack(side="right", padx=(0, 10))
        self._muted_labels.append(route_hint)
        self.route_grid = route_grid = tk.Frame(route_card.body, bd=0)
        route_grid.pack(fill="x")
        self._card_frames.append(route_grid)
        for column in range(3):
            route_grid.columnconfigure(column, weight=1, uniform="route-card")
        route_grid.rowconfigure(0, weight=1, uniform="route-row")
        route_grid.rowconfigure(1, weight=1, uniform="route-row")
        self.route_cards = {}
        icons = {"google": "G · ", "codex": "C · ", "claude": "A · ", "muse": "M · ", "domestic": "CN · ", "other": "↗ · "}
        for index, slot in enumerate(ROUTE_ORDER):
            card = RouteStatusCard(
                route_grid, slot, icons[slot] + ROUTE_SPECS[slot]["title"],
                command=lambda key=slot: self.focus_route(key),
            )
            card.grid(
                row=index // 3, column=index % 3, sticky="nsew",
                padx=(0 if index % 3 == 0 else 4, 4 if index % 3 < 2 else 0),
                pady=(0, 6),
            )
            self.route_cards[slot] = card
            self._themed_widgets.append(card)
        self.quality_card = RouteStatusCard(
            route_grid, "quality", "Q · 节点质量", command=self.toggle_quality_panel,
        )
        self.quality_card.grid(row=1, column=2, sticky="nsew", padx=(4, 0), pady=(0, 6))
        self._themed_widgets.append(self.quality_card)
        self.quality_panel = tk.Frame(route_card.body, bd=0)
        self._card_frames.append(self.quality_panel)
        self.quality_detail_var = tk.StringVar(value="至少 3 轮样本出暂定评价，5 轮形成正式评价。")
        quality_detail = tk.Label(
            self.quality_panel, textvariable=self.quality_detail_var,
            font=FONT_SM, anchor="w", justify="left", wraplength=780,
        )
        quality_detail.pack(fill="x", pady=(4, 5))
        self._text_labels.append(quality_detail)
        quality_actions = tk.Frame(self.quality_panel, bd=0)
        quality_actions.pack(fill="x")
        self._card_frames.append(quality_actions)
        self.quality_run_btn = PillButton(
            quality_actions, text="立即评估", command=self.launch_quality_evaluation,
            variant="tonal", padx=10, pady=4,
        )
        self.quality_run_btn.pack(side="left")
        self._themed_widgets.append(self.quality_run_btn)
        self.quality_fold_btn = PillButton(
            quality_actions, text="收起详情", command=self.toggle_quality_panel,
            variant="ghost", padx=10, pady=4,
        )
        self.quality_fold_btn.pack(side="left", padx=(6, 0))
        self._themed_widgets.append(self.quality_fold_btn)
        self._set_quality_panel_visibility()
        self._route_layout_columns = 0
        self._route_layout_job = None
        route_grid.bind("<Configure>", self._schedule_route_grid_layout)
        self._apply_route_grid_layout()

        self.probe_panel = tk.Frame(route_card.body, bd=0)
        self._card_frames.append(self.probe_panel)
        probe_scope = tk.Label(
            self.probe_panel, text="仅影响测速与自查，不改变 DIRECT 分流",
            font=(FONT_FAMILY, 8), anchor="w",
        )
        probe_scope.pack(fill="x", pady=(3, 0))
        self._muted_labels.append(probe_scope)
        probe_grid = tk.Frame(self.probe_panel, bd=0)
        probe_grid.pack(fill="x", pady=(4, 2))
        self._card_frames.append(probe_grid)
        for column in range(6):
            probe_grid.columnconfigure(column, weight=1, uniform="inline-probe-provider")
        short_labels = {
            "deepseek": "DeepSeek", "kimi": "Kimi", "zhipu": "智谱", "qwen": "通义",
            "modelscope": "ModelScope", "baidu": "千帆", "doubao": "豆包",
            "hunyuan": "混元", "minimax": "MiniMax", "stepfun": "阶跃",
            "spark": "星火", "siliconflow": "SiliconFlow", "baichuan": "百川",
            "lingyi": "零一", "sensenova": "商汤", "modelbest": "面壁", "infini": "无问芯穹",
        }
        for index, (key, _label, _domains) in enumerate(DOMESTIC_PROVIDERS):
            var = tk.BooleanVar(value=False)
            self.domestic_probe_vars[key] = var
            chip = FilterChip(
                probe_grid, short_labels[key],
                command=lambda _text, provider=key: self.toggle_domestic_provider(provider),
            )
            chip.grid(row=index // 6, column=index % 6, sticky="w", padx=2, pady=2)
            chip.provider_label = short_labels[key]
            self.domestic_probe_chips[key] = chip
            self._themed_widgets.append(chip)
        self.custom_probe_var = tk.BooleanVar(value=False)
        self.domestic_probe_vars["custom"] = self.custom_probe_var
        custom_chip = FilterChip(
            probe_grid, "自定义", command=lambda _text: self.toggle_domestic_provider("custom")
        )
        custom_chip.grid(row=2, column=5, sticky="w", padx=2, pady=2)
        self.domestic_probe_chips["custom"] = custom_chip
        self._themed_widgets.append(custom_chip)
        probe_actions = tk.Frame(self.probe_panel, bd=0)
        probe_actions.pack(fill="x", pady=(3, 0))
        self._card_frames.append(probe_actions)
        for text, mode in (("全选当前", "all"), ("推荐", "recommended"), ("清空", "none")):
            button = PillButton(
                probe_actions, text=text,
                command=lambda value=mode: self.select_domestic_probe_preset(value),
                variant="ghost", padx=8, pady=3,
            )
            button.pack(side="left", padx=(0, 4))
            self.probe_preset_buttons.append(button)
            self._themed_widgets.append(button)
        timeout_label = tk.Label(probe_actions, text="超时", font=FONT_SM)
        timeout_label.pack(side="left", padx=(8, 4))
        self._muted_labels.append(timeout_label)
        self.probe_timeout = ttk.Combobox(probe_actions, values=("4 秒", "8 秒", "15 秒", "30 秒"),
                                          width=6, state="readonly")
        self.probe_timeout.pack(side="left")
        self.probe_timeout.bind("<<ComboboxSelected>>", self._change_probe_timeout)
        self.monitor_controls.protect_combobox(self.probe_timeout)
        probe_count = tk.Label(
            probe_actions, textvariable=self.domestic_probe_count,
            font=(FONT_FAMILY, 8), anchor="e",
        )
        probe_count.pack(side="right")
        self._muted_labels.append(probe_count)
        self._refresh_domestic_probe_vars()
        self._set_probe_panel_visibility()

        # 策略与地区控制卡片
        ctrl_card = CardFrame(self.monitor_controls.inner, padx=14, pady=12)
        ctrl_card.pack(fill="x", pady=(0, 10))
        self._themed_widgets.append(ctrl_card)
        cb = ctrl_card.body

        # Row 1: 快捷对象 + 策略组选择
        row1 = tk.Frame(cb, bd=0)
        row1.pack(fill="x", pady=(0, 8))
        self._card_frames.append(row1)
        lbl_g = tk.Label(row1, text="详细查看", font=FONT_BOLD, width=10, anchor="w")
        lbl_g.pack(side="left")
        self._text_labels.append(lbl_g)

        self.group = ttk.Combobox(row1, state="readonly")
        self.group.set(self.s.group)
        self.group.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.group.bind("<<ComboboxSelected>>", self.select_group)
        self.monitor_controls.protect_combobox(self.group)

        # Row 2: 选点策略（SegmentedControl）
        row2 = tk.Frame(cb, bd=0)
        row2.pack(fill="x", pady=(0, 8))
        self._card_frames.append(row2)
        lbl_m = tk.Label(row2, text="选点策略", font=FONT_BOLD, width=10, anchor="w")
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
        self.mode_desc_lbl = tk.Label(row2, textvariable=self.mode_desc_var, font=(FONT_FAMILY, 8), anchor="w",
                                      justify="left", wraplength=int(230 * self.scale))
        self.mode_desc_lbl.pack(side="left", padx=(12, 0), fill="x", expand=True)
        self._muted_labels.append(self.mode_desc_lbl)
        self._refresh_mode_desc()

        timing_row = tk.Frame(cb, bd=0)
        timing_row.pack(fill="x", pady=(0, 5))
        self._card_frames.append(timing_row)
        timing_label = tk.Label(timing_row, text="当前组巡检", font=FONT_BOLD, width=10, anchor="w")
        timing_label.pack(side="left")
        self._text_labels.append(timing_label)
        for key, label, width in (
            ("interval", "间隔(秒)", 6),
            ("threshold", "阈值(ms)", 7),
            ("speed_delta", "防抖(ms)", 6),
        ):
            label_widget = tk.Label(timing_row, text=label, font=FONT_SM)
            label_widget.pack(side="left", padx=(5, 3))
            self._text_labels.append(label_widget)
            var = tk.StringVar()
            self.group_timing_vars[key] = var
            entry = ttk.Entry(timing_row, textvariable=var, width=width)
            entry.pack(side="left")
            entry.bind("<Return>", lambda _event: self.save_group_timing())
            entry.bind("<FocusOut>", lambda _event: self.save_group_timing(quiet=True))
            self._watch_value(var, self._group_timing_changed)
        self.group_timing_button = PillButton(
            timing_row, text="保存", command=self.save_group_timing,
            variant="tonal", padx=10, pady=4,
        )
        self.group_timing_button.pack(side="left", padx=(8, 0))
        self._themed_widgets.append(self.group_timing_button)
        self.group_timing_state = tk.StringVar()
        timing_state = tk.Label(cb, textvariable=self.group_timing_state, font=(FONT_FAMILY, 8), anchor="w",
                                justify="left", wraplength=int(540 * self.scale))
        timing_state.pack(fill="x", pady=(0, 5))
        self._muted_labels.append(timing_state)
        self._refresh_group_timing()

        # Row 3: 候选国家 / 地区 FilterChips
        row3_head = tk.Frame(cb, bd=0)
        row3_head.pack(fill="x", pady=(2, 4))
        self._card_frames.append(row3_head)
        lbl_r = tk.Label(row3_head, text="候选国家 / 地区", font=FONT_BOLD, anchor="w")
        lbl_r.pack(side="left")
        self._text_labels.append(lbl_r)
        self.stats = tk.StringVar(value="等待连接")
        stats_lbl = tk.Label(row3_head, textvariable=self.stats, font=FONT_SM)
        stats_lbl.pack(side="right")
        self._muted_labels.append(stats_lbl)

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
        self._region_wrap_job = None
        self._pending_region_width = 0
        self._region_columns = 0
        self.chip_grid.bind("<Configure>", self._schedule_wrap_regions)

        # 搜索框占满可用空间，窄窗口下其余操作换到第二行。
        tools = self.node_toolbar = tk.Frame(page, bd=0)
        tools.pack(fill="x", pady=(0, 8))
        self._bg_frames.append(tools)

        self.search_box = tk.Frame(tools, bd=0)
        actions = self.node_actions = tk.Frame(tools, bd=0)
        self._bg_frames.extend((self.search_box, actions))
        self._toolbar_compact = None
        self.search = tk.StringVar()
        self.search_entry = ttk.Entry(self.search_box, textvariable=self.search, width=10)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.bind("<Escape>", lambda _: self.search.set(""))
        self._search_job = None
        self._watch_value(self.search, self._queue_search)

        self.clear_search_btn = PillButton(
            self.search_box, text="✕", command=lambda: self.search.set(""), variant="tonal", padx=6, pady=4
        )
        self.clear_search_btn.pack(side="left", padx=(4, 10))
        self._themed_widgets.append(self.clear_search_btn)

        self.sort_seg = SegmentedControl(
            actions,
            [("delay", "延迟 ↑"), ("quality", "质量"), ("name", "名称"), ("region", "地区")],
            value=self.sort_key,
            command=self.sort,
            bg_key="bg",
            allow_reselect=True,
        )
        self.sort_seg.pack(side="left", padx=(0, 10))
        self._themed_widgets.append(self.sort_seg)

        self.hide_timeout_var = tk.BooleanVar(value=self.s.hide_timeout)
        ht_box = tk.Frame(actions, bd=0)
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
            actions,
            [("cards", "卡片"), ("table", "列表")],
            value=self.s.view_mode,
            command=self.switch_view_mode,
            bg_key="bg",
        )
        self.view_seg.pack(side="right")
        self._themed_widgets.append(self.view_seg)

        self._layout_node_toolbar()
        tools.bind("<Configure>", self._layout_node_toolbar, add="+")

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
            self.table_card.body, columns=("name", "region", "quality", "delay", "active"), show="headings"
        )
        self._table_rows = {}
        for col, title, width in zip(
            self.table["columns"], ("节点（双击切换）", "地区", "质量", "延迟", "当前"),
            (280, 80, 105, 85, 86), strict=True,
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
        self.table.bind("<Return>", lambda _: self.manual_node(self.table.focus()))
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
            (136, 105, 180, 105, 210), strict=True,
        ):
            self.log_table.heading(col, text=title)
            self.log_table.column(col, width=width, minwidth=70)
        scroll = ttk.Scrollbar(
            log_card.body, command=self.log_table.yview, style="Card.Vertical.TScrollbar"
        )
        scroll.pack(side="right", fill="y")
        self.log_table.configure(yscrollcommand=scroll.set)
        self.log_table.pack(fill="both", expand=True)

    def _queue_search(self, *_):
        if self._search_job is not None:
            self.root.after_cancel(self._search_job)
        self._search_job = self.root.after(70, self._run_search)

    def _run_search(self):
        self._search_job = None
        self.render()

    def _layout_node_toolbar(self, event=None):
        width = event.width if event else self.node_toolbar.winfo_width()
        compact = width > 1 and width < self.node_actions.winfo_reqwidth() + self.search_box.winfo_reqwidth() + 8
        if compact == self._toolbar_compact:
            return
        self._toolbar_compact = compact
        self.node_toolbar.columnconfigure(0, weight=1)
        self.search_box.grid(row=0, column=0, sticky="ew", pady=(0, 4 if compact else 0))
        self.node_actions.grid(row=int(compact), column=int(not compact), sticky="ew")
        self._queue_controls_size()

    def _queue_controls_size(self, _event=None):
        if self._controls_size_job is not None:
            self.root.after_cancel(self._controls_size_job)
        self._controls_size_job = self.root.after(90, self._fit_controls)

    def _fit_controls(self):
        self._controls_size_job = None
        area = self.monitor_controls
        height = self.pages[0].winfo_height()
        if height < 50:
            return
        toolbar = self.node_toolbar.winfo_reqheight() + 8
        reserved = min(round(205 * self.scale), max(110, round(height * 0.31)))
        available = max(90, height - toolbar - reserved)
        needed = area.inner.winfo_reqheight()
        target = min(needed, available)
        if int(area.canvas.cget("height")) != target:
            area.canvas.configure(height=target)
        panel = self._controls_focus
        self._controls_focus = None
        if needed <= target:
            area.canvas.yview_moveto(0)
        elif panel is not None and panel.winfo_manager():
            y = 0
            current = panel
            while current is not area.inner:
                y += current.winfo_y()
                current = current.master
            area.canvas.yview_moveto(max(0, min(y - 6, needed - target)) / needed)

    def _schedule_route_grid_layout(self, _event=None):
        if self._route_layout_job is not None:
            self.root.after_cancel(self._route_layout_job)
        self._route_layout_job = self.root.after(100, self._apply_route_grid_layout)

    def _apply_route_grid_layout(self):
        self._route_layout_job = None
        width = self.route_grid.winfo_width()
        width /= max(1, self.scale)
        columns = 4 if width >= 1050 else (3 if width >= 720 else 2)
        if columns == self._route_layout_columns:
            return
        self._route_layout_columns = columns
        for row in range(4):
            self.route_grid.rowconfigure(row, weight=0, uniform="")
        for column in range(4):
            active = column < columns
            self.route_grid.columnconfigure(
                column, weight=1 if active else 0,
                uniform="route-card" if active else "",
            )
        cards = [*self.route_cards.values(), self.quality_card]
        for index, card in enumerate(cards):
            row, column = divmod(index, columns)
            colspan = columns - column if index == len(cards) - 1 else 1
            self.route_grid.rowconfigure(row, weight=1, uniform="route-row")
            card.grid_configure(row=row, column=column, columnspan=colspan,
                                sticky="nsew", padx=3, pady=(0, 6))

    def _build_settings_page(self, page):
        self.settings_scroll = ScrollArea(page, bg_key="bg")
        self.settings_scroll.pack(fill="both", expand=True)
        self._themed_widgets.append(self.settings_scroll)
        host = self.settings_scroll.inner

        # 卡片 1：控制器与巡检参数
        c1 = CardFrame(host, padx=16, pady=14)
        c1.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c1)
        self._add_card_header(c1.body, "连接 FlClash", "每组的巡检间隔、阈值和防抖差值在监控页单独保存。")

        form = tk.Frame(c1.body, bd=0)
        form.pack(fill="x", pady=(6, 10))
        form.columnconfigure(1, weight=1)
        self._card_frames.append(form)

        labels = [
            ("api", "控制器地址"), ("secret", "Secret"), ("url", "默认测速 URL"),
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
                self.secret_entry = entry
                self.reveal = tk.BooleanVar(value=False)

                def toggle_secret(e=entry):
                    self.reveal.set(not self.reveal.get())
                    e.configure(show="" if self.reveal.get() else "●")
                    self.reveal_btn.set_text("隐藏" if self.reveal.get() else "显示")

                self.reveal_btn = PillButton(form, text="显示", command=toggle_secret, variant="tonal", padx=10, pady=4)
                self.reveal_btn.grid(row=row, column=2, padx=(8, 0))
                self._themed_widgets.append(self.reveal_btn)
            self._watch_value(var, self.schedule_save)

        actions = tk.Frame(c1.body, bd=0)
        actions.pack(fill="x")
        self._card_frames.append(actions)
        bind_btn = PillButton(actions, text="一键绑定 FlClash 并刷新", command=self.bind_flclash, variant="primary", padx=14, pady=6)
        bind_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(bind_btn)
        ref_btn = PillButton(actions, text="测试连接并刷新节点", command=self.refresh, variant="tonal", padx=14, pady=6)
        ref_btn.pack(side="left")
        self._themed_widgets.append(ref_btn)

        # 卡片 2：FlClash 核心运行控制
        runtime_card = CardFrame(host, padx=16, pady=14)
        runtime_card.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(runtime_card)
        self._add_card_header(
            runtime_card.body,
            "FlClash 运行控制",
            "运行状态以 Mihomo 核心返回为准；重新加载配置后可能变化",
        )

        runtime_bar = tk.Frame(runtime_card.body, bd=0)
        runtime_bar.pack(fill="x", pady=(8, 6))
        self._card_frames.append(runtime_bar)
        mode_lbl = tk.Label(runtime_bar, text="出站模式", font=FONT_SM, anchor="w")
        mode_lbl.pack(side="left", padx=(0, 10))
        self._text_labels.append(mode_lbl)
        self.runtime_mode_seg = SegmentedControl(
            runtime_bar,
            [("rule", "规则"), ("global", "全局"), ("direct", "直连")],
            value="",
            command=self.set_core_mode,
            bg_key="card",
        )
        self.runtime_mode_seg.pack(side="left")
        self._themed_widgets.append(self.runtime_mode_seg)

        runtime_refresh_btn = PillButton(
            runtime_bar, text="刷新运行状态", command=lambda: self.refresh_runtime(manual=True),
            variant="tonal", padx=12, pady=5,
        )
        runtime_refresh_btn.pack(side="right")
        self._themed_widgets.append(runtime_refresh_btn)

        self.runtime_status_var = tk.StringVar(value="尚未读取运行状态")
        runtime_status = tk.Label(
            runtime_card.body, textvariable=self.runtime_status_var,
            font=FONT_SM, anchor="w", justify="left",
        )
        runtime_status.pack(fill="x", pady=(4, 4))
        self._text_labels.append(runtime_status)

        self.tun = tk.BooleanVar(value=False)
        self.runtime_tun_sw = self._add_switch_row(
            runtime_card.body, "TUN 全局虚拟网卡（可能短暂影响全部网络）", self.tun, self.set_tun
        )
        runtime_hint = tk.Label(
            runtime_card.body,
            text="日常节点选择可直接在“监控面板”双击切换；系统代理仅显示 Windows 当前状态。",
            font=(FONT_FAMILY, 8), anchor="w", justify="left",
        )
        runtime_hint.pack(fill="x", pady=(4, 0))
        self._muted_labels.append(runtime_hint)

        # 卡片 3：策略组独立托管与域名分流
        manage_card = CardFrame(host, padx=16, pady=14)
        manage_card.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(manage_card)
        self._add_card_header(
            manage_card.body,
            "策略组托管与分流",
            "每路独立设置监控、切换和节点锁定",
        )
        self.route_group_combos = {}
        self.route_monitor_vars = {}
        self.route_monitor_switches = {}
        self.route_auto_vars = {}
        self.route_auto_switches = {}
        self.route_lock_buttons = {}
        for slot in ("google", "codex", "claude", "muse", "other"):
            row = tk.Frame(manage_card.body, bd=0)
            row.pack(fill="x", pady=5)
            self._card_frames.append(row)
            title = tk.Label(row, text=ROUTE_SPECS[slot]["title"], font=FONT_BOLD, width=18, anchor="w")
            title.pack(side="left")
            self._text_labels.append(title)
            combo = ttk.Combobox(row, state="readonly", width=20)
            combo.pack(side="left", padx=(0, 8))
            combo.set(self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"]))
            combo.bind("<<ComboboxSelected>>", lambda _, key=slot: self.bind_route_group(key))
            self.settings_scroll.protect_combobox(combo)
            combo.configure(postcommand=lambda key=slot: self.prepare_route_group_menu(key))
            self.route_group_combos[slot] = combo

            monitor_var = tk.BooleanVar(value=False)
            self.route_monitor_vars[slot] = monitor_var
            monitor_label = tk.Label(row, text="监控", font=FONT_SM)
            monitor_label.pack(side="left", padx=(4, 0))
            self._text_labels.append(monitor_label)
            monitor_switch = ToggleSwitch(
                row, monitor_var, command=lambda key=slot: self.update_route_policy(key, "monitor_enabled"),
                scale=self.scale * 0.82,
            )
            monitor_switch.pack(side="left", padx=(4, 9))
            self.route_monitor_switches[slot] = monitor_switch
            self._themed_widgets.append(monitor_switch)

            auto_var = tk.BooleanVar(value=False)
            self.route_auto_vars[slot] = auto_var
            auto_label = tk.Label(row, text="自动执行", font=FONT_SM)
            auto_label.pack(side="left", padx=(0, 0))
            self._text_labels.append(auto_label)
            auto_switch = ToggleSwitch(
                row, auto_var, command=lambda key=slot: self.update_route_policy(key, "auto_switch_enabled"),
                scale=self.scale * 0.82,
            )
            auto_switch.pack(side="left", padx=(4, 9))
            self.route_auto_switches[slot] = auto_switch
            self._themed_widgets.append(auto_switch)

            lock_btn = PillButton(
                row, text="锁定节点", command=lambda key=slot: self.toggle_route_node_lock(key),
                variant="tonal", padx=9, pady=4,
            )
            lock_btn.pack(side="right")
            self.route_lock_buttons[slot] = lock_btn
            self._themed_widgets.append(lock_btn)

        self.other_route_hint = tk.StringVar()
        self.other_route_hint.set("选点策略决定怎么选；自动执行决定是否真的替你切节点。关闭后仅监控测速。")
        route_hint = tk.Label(
            manage_card.body, textvariable=self.other_route_hint,
            font=(FONT_FAMILY, 8), anchor="w", justify="left",
        )
        route_hint.pack(fill="x", pady=(3, 4))
        route_hint.configure(wraplength=580)
        self._muted_labels.append(route_hint)

        direct_row = tk.Frame(manage_card.body, bd=0)
        direct_row.pack(fill="x", pady=(8, 5))
        self._card_frames.append(direct_row)
        direct_title = tk.Label(
            direct_row, text="国产模型直连", font=FONT_BOLD, width=18, anchor="w"
        )
        direct_title.pack(side="left")
        self._text_labels.append(direct_title)
        direct_value = tk.Label(direct_row, text="DIRECT · 不使用代理节点", font=FONT_SM, anchor="w")
        direct_value.pack(side="left")
        self._muted_labels.append(direct_value)

        domain_form = tk.Frame(manage_card.body, bd=0)
        domain_form.pack(fill="x", pady=(8, 0))
        self._card_frames.append(domain_form)
        d1 = tk.Label(domain_form, text="国产直连域名", font=FONT_SM, width=14, anchor="w")
        d1.grid(row=0, column=0, sticky="w", pady=4)
        self._text_labels.append(d1)
        self.domestic_domains_var = tk.StringVar(value=", ".join(self.s.domestic_domains))
        ttk.Entry(domain_form, textvariable=self.domestic_domains_var).grid(
            row=0, column=1, columnspan=3, sticky="ew", pady=4
        )
        d2 = tk.Label(domain_form, text="Codex 国际域名", font=FONT_SM, width=14, anchor="w")
        d2.grid(row=1, column=0, sticky="w", pady=4)
        self._text_labels.append(d2)
        self.codex_domains_var = tk.StringVar(value=", ".join(self.s.codex_domains))
        ttk.Entry(domain_form, textvariable=self.codex_domains_var).grid(
            row=1, column=1, columnspan=3, sticky="ew", pady=4
        )
        d3 = tk.Label(domain_form, text="Claude 域名", font=FONT_SM, width=14, anchor="w")
        d3.grid(row=2, column=0, sticky="w", pady=4)
        self._text_labels.append(d3)
        self.claude_domains_var = tk.StringVar(value=", ".join(self.s.claude_domains))
        ttk.Entry(domain_form, textvariable=self.claude_domains_var).grid(
            row=2, column=1, columnspan=3, sticky="ew", pady=4
        )
        d4 = tk.Label(domain_form, text="Muse 域名", font=FONT_SM, width=14, anchor="w")
        d4.grid(row=3, column=0, sticky="w", pady=4)
        self._text_labels.append(d4)
        self.muse_domains_var = tk.StringVar(value=", ".join(self.s.muse_domains))
        ttk.Entry(domain_form, textvariable=self.muse_domains_var).grid(
            row=3, column=1, columnspan=3, sticky="ew", pady=4
        )
        domain_form.columnconfigure(1, weight=1)
        self.domain_status_var = tk.StringVar()
        domain_status = tk.Label(
            manage_card.body, textvariable=self.domain_status_var,
            font=(FONT_FAMILY, 8), anchor="w", justify="left",
        )
        domain_status.pack(fill="x", pady=(6, 0))
        self._muted_labels.append(domain_status)
        self._watch_value(self.domestic_domains_var, lambda *_: self.update_domain_status())
        self._watch_value(self.codex_domains_var, lambda *_: self.update_domain_status())
        self._watch_value(self.claude_domains_var, lambda *_: self.update_domain_status())
        self._watch_value(self.muse_domains_var, lambda *_: self.update_domain_status())
        domain_buttons = tk.Frame(manage_card.body, bd=0)
        domain_buttons.pack(fill="x", pady=(7, 0))
        self._card_frames.append(domain_buttons)
        restore_domains = PillButton(
            domain_buttons, text="恢复国产推荐", command=self.restore_recommended_domains,
            variant="tonal", padx=12, pady=5,
        )
        restore_domains.pack(side="left")
        self._themed_widgets.append(restore_domains)
        self.save_domains_button = PillButton(
            domain_buttons, text="保存分流域名", command=self.save_route_domains,
            variant="primary", padx=12, pady=5,
        )
        self.save_domains_button.pack(side="right")
        self._themed_widgets.append(self.save_domains_button)
        self.update_domain_status()

        # 卡片：六路分流自动配置
        c2 = CardFrame(host, padx=16, pady=14)
        c2.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c2)
        self._add_card_header(
            c2.body,
            "六路分流覆写",
            "自动关闭并重启 FlClash，配置 Google、Codex 国际和国产直连规则",
        )
        s_btns = tk.Frame(c2.body, bd=0)
        s_btns.pack(fill="x", pady=(8, 0))
        self._card_frames.append(s_btns)
        self.setup_button = PillButton(s_btns, text="应用六路分流", command=self.configure_override, variant="primary", padx=14, pady=6)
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

        # 卡片 4：常规与外观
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
            r_theme, [("system", "跟随系统"), ("dark", "深色"), ("light", "浅色")],
            value=self.s.theme_mode, command=self.set_theme_mode, bg_key="card",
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
                             lambda: self._save_toggle("notify", self.notify))
        self.reduce_motion = tk.BooleanVar(value=self.s.reduce_motion)
        self._add_switch_row(
            pref_rows, "减少动态效果（同时遵循 Windows 动画设置）",
            self.reduce_motion, self.set_reduce_motion,
        )
        try:
            enabled = startup_enabled()
        except OSError:
            enabled = False
        self.startup = tk.BooleanVar(value=enabled)
        self._add_switch_row(pref_rows, "Windows 登录时自动启动", self.startup, self.toggle_startup)

        # 卡片 5：软件更新（GitHub）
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
        self._watch_value(repo_var, self.schedule_save)

        self.auto_update = tk.BooleanVar(value=self.s.auto_check_update)
        self._add_switch_row(c4.body, "启动时自动检查 GitHub 新版本", self.auto_update,
                             lambda: self._save_toggle("auto_check_update", self.auto_update))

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

        backups = CardFrame(host, padx=16, pady=14)
        backups.pack(fill="x", pady=(6, 8), padx=(0, 6))
        self._themed_widgets.append(backups)
        self._add_card_header(backups.body, "配置与恢复",
                              "自动备份保留上一次设置。恢复前会另存原文件，不重启 FlClash。")
        backup_row = tk.Frame(backups.body, bd=0)
        backup_row.pack(fill="x", pady=(8, 0))
        self._card_frames.append(backup_row)
        backup_btn = PillButton(backup_row, text="备份配置到文件", command=self.backup_config,
                                variant="tonal", padx=12, pady=5)
        backup_btn.pack(side="left", padx=(0, 8))
        restore_btn = PillButton(backup_row, text="从文件恢复配置", command=self.restore_config,
                                 variant="tonal", padx=12, pady=5)
        restore_btn.pack(side="left")
        self.auto_restore_btn = PillButton(backup_row, text="恢复上次自动备份",
                                           command=lambda: self.restore_config(automatic=True),
                                           variant="primary", padx=12, pady=5)
        self.auto_restore_btn.pack(side="left", padx=(8, 0))
        self._themed_widgets.extend((backup_btn, restore_btn, self.auto_restore_btn))
        self._sync_backup_action()

    def _build_diagnostic_page(self, page):
        card = CardFrame(page, padx=16, pady=14)
        card.pack(fill="both", expand=True)
        self._themed_widgets.append(card)
        self._add_card_header(card.body, "一键自查", "自查不改变节点或重启 FlClash；异常修复需单独确认。")
        self.diagnostic_title = tk.StringVar(value="准备自查")
        title = tk.Label(card.body, textvariable=self.diagnostic_title, font=FONT_BOLD, anchor="w",
                         wraplength=int(510 * self.scale), justify="left")
        title.pack(fill="x", pady=(8, 0))
        self._text_labels.append(title)
        row = self.diagnostic_actions = tk.Frame(card.body, bd=0)
        row.pack(fill="x", pady=(6, 8))
        self._card_frames.append(row)
        self.diagnostic_copy_btn = PillButton(row, text="复制摘要", command=self.copy_diagnostics,
                                              padx=9, pady=5)
        self.diagnostic_copy_btn.pack(side="right")
        self.diagnostic_copy_btn.configure(state="disabled")
        self.diagnostic_export_btn = PillButton(row, text="导出报告", command=self.export_diagnostics,
                                                padx=9, pady=5)
        self.diagnostic_export_btn.pack(side="right", padx=(0, 6))
        self.diagnostic_export_btn.configure(state="disabled")
        self.egress_btn = PillButton(row, text="出口一致性检查", command=self.run_egress_check,
                                     padx=9, pady=5)
        self.egress_btn.pack(side="right", padx=(0, 6))
        self._themed_widgets.append(self.egress_btn)
        self.egress_note = tk.StringVar(value="出口检查为可选项。仅在确认后比较 Claude 与 Muse 的 IPv4 出口。")
        note = tk.Label(card.body, textvariable=self.egress_note, anchor="w", justify="left",
                        font=FONT_SM, wraplength=int(510 * self.scale))
        note.pack(fill="x", pady=(0, 5))
        self._muted_labels.append(note)
        self.diagnostic_next_btn = PillButton(row, text="", command=self.diagnostic_next,
                                              variant="primary", padx=9, pady=5)
        self._themed_widgets.extend((self.diagnostic_copy_btn, self.diagnostic_export_btn,
                                     self.diagnostic_next_btn))
        self.diagnostic_repair_btn = PillButton(
            row, text="一键修复并复查", command=self.repair_diagnostics,
            variant="primary", padx=9, pady=5,
        )
        self._themed_widgets.append(self.diagnostic_repair_btn)

        selection = tk.Frame(card.body, bd=0)
        selection.pack(fill="x", pady=(2, 8))
        self._card_frames.append(selection)
        selection_hint = tk.Label(
            selection, text="国产直连测试（只影响测速与自查，不改变 DIRECT 分流）",
            font=FONT_SM, anchor="w",
        )
        selection_hint.pack(fill="x")
        self._text_labels.append(selection_hint)
        selection_actions = tk.Frame(selection, bd=0)
        selection_actions.pack(fill="x", pady=(3, 0))
        self._card_frames.append(selection_actions)
        self.diagnostic_edit_probe_btn = PillButton(
            selection_actions, text="修改勾选",
            command=lambda: self.open_probe_selector(expand=True), variant="tonal", padx=9, pady=4,
        )
        self.diagnostic_edit_probe_btn.pack(side="left")
        self._themed_widgets.append(self.diagnostic_edit_probe_btn)
        count_label = tk.Label(
            selection_actions, textvariable=self.domestic_probe_count,
            font=(FONT_FAMILY, 8), anchor="e",
        )
        count_label.pack(side="right")
        self._muted_labels.append(count_label)
        body = tk.Frame(card.body, bd=0)
        body.pack(fill="both", expand=True)
        self._card_frames.append(body)
        self.diagnostic_text = tk.Text(body, height=1, width=1, wrap="word", relief="flat", bd=0, padx=10,
                                       pady=8, font=FONT, state="disabled", takefocus=True)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.diagnostic_text.yview)
        scrollbar.pack(side="right", fill="y")
        self.diagnostic_text.configure(yscrollcommand=scrollbar.set)
        self.diagnostic_text.pack(side="left", fill="both", expand=True)

    def _change_probe_timeout(self, _event=None):
        timeout = int(self.probe_timeout.get().split()[0])
        if self.save(domestic_timeout_ms=timeout * 1000):
            self.display(f"国产接口超时已设为 {timeout} 秒，下一次测速与自查生效。", "#219b67")
        self._refresh_domestic_probe_vars()

    def _provider_domains(self):
        configured = set(self.s.domestic_domains)
        groups = {key: configured.intersection(domains) for key, _, domains in DOMESTIC_PROVIDERS}
        groups["custom"] = configured.difference(*groups.values())
        return groups

    def _refresh_domestic_probe_vars(self):
        if not hasattr(self, "domestic_probe_vars"):
            return
        self.probe_timeout.set(f"{self.s.domestic_timeout_ms // 1000} 秒")
        configured = set(self.s.domestic_domains)
        selected = set(self.s.domestic_probe_domains) & configured
        groups = self._provider_domains()
        self.custom_probe_domains = tuple(d for d in self.s.domestic_domains if d in groups["custom"])
        for key, domains in groups.items():
            count = len(domains & selected)
            full = bool(domains) and count == len(domains)
            self.domestic_probe_vars[key].set(full)
            chip = self.domestic_probe_chips[key]
            label = chip.provider_label if key != "custom" else f"自定义({len(domains)})"
            chip.key = f"◐ {label} {count}/{len(domains)}" if count and not full else label
            chip.set_enabled(bool(domains) and not self.diagnostic_busy and not self.diagnostic_repairing)
            chip.set_selected(full)
        count = len(selected)
        self.domestic_probe_selected_count = count
        self.domestic_probe_count.set(f"已选 {count}/{len(configured)} 个域名")
        if hasattr(self, "probe_selector_btn"):
            self._set_probe_panel_visibility()

    def _save_probe_domains(self, domains):
        previous = self.s.domestic_probe_domains
        requested = set(domains)
        selected = tuple(domain for domain in self.s.domestic_domains if domain in requested)
        if self.save(domestic_probe_domains=selected):
            self.domestic_next_due = 0
            self.domestic_health = {}
            self._refresh_domestic_probe_vars()
            self.update_route_cards()
            self.display(
                f"已选择 {len(selected)} 个国产直连测试域名；DIRECT 分流配置未改变。点击一键自查按新选择检测。",
                "#219b67",
            )
            return True
        self._refresh_domestic_probe_vars()
        if self.s.domestic_probe_domains == previous:
            self.display("保存失败，已恢复上次勾选；DIRECT 分流未改变。", "#db4444")
        else:
            self.display("选择已写入，但部分界面反馈未完成；已按最新配置刷新。", "#deab22")
        return False

    def toggle_domestic_provider(self, key):
        if self.diagnostic_busy or self.diagnostic_repairing:
            return
        domains = self._provider_domains().get(key, set())
        if not domains:
            self.display("该服务还没有配置直连域名，请到设置中添加。", "#deab22")
            return
        selected = set(self.s.domestic_probe_domains)
        enable = not domains.issubset(selected)
        if self._save_probe_domains((selected | domains) if enable else (selected - domains)):
            label = self.domestic_probe_chips[key].key
            self.display(
                f"{label} · {'已选中' if enable else '已取消'} · "
                f"{self.domestic_probe_count.get()} · DIRECT 分流不变",
                "#219b67",
            )

    def save_domestic_probe_selection(self):
        selected = set(self.s.domestic_probe_domains)
        for key, domains in self._provider_domains().items():
            var = self.custom_probe_var if key == "custom" else self.domestic_probe_vars[key]
            if var.get():
                selected.update(domains)
            elif domains.issubset(selected):
                selected.difference_update(domains)
        return self._save_probe_domains(selected)

    def select_domestic_probe_preset(self, mode):
        if mode == "all":
            domains = self.s.domestic_domains
        elif mode == "recommended":
            recommended_providers = [set(domains) for _key, _label, domains in DOMESTIC_PROVIDERS
                                     if set(domains) & set(DOMESTIC_HEALTH_DOMAINS)]
            domains = tuple(domain for domain in self.s.domestic_domains
                            if any(domain in provider for provider in recommended_providers))
        else:
            domains = ()
        return self._save_probe_domains(domains)

    def _set_diagnostic_selection_enabled(self, enabled):
        available = self._provider_domains()
        for name, chip in self.domestic_probe_chips.items():
            chip.set_enabled(enabled and bool(available.get(name)))
        self.probe_timeout.configure(state="readonly" if enabled else "disabled")
        for button in self.probe_preset_buttons:
            button.configure(state="normal" if enabled else "disabled")
        self.probe_selector_btn.configure(state="normal" if enabled else "disabled")
        self.diagnostic_edit_probe_btn.configure(state="normal" if enabled else "disabled")

    def open_probe_selector(self, expand=None):
        if self.diagnostic_busy or self.diagnostic_repairing:
            self.display("正在自查或修复，完成后再调整国产测速选择。", "gray")
            return
        desired = (not self.s.probe_panel_expanded) if expand is None else bool(expand)
        if desired:
            self.select_page(0)
        if self.save(probe_panel_expanded=desired):
            self._set_probe_panel_visibility()
            self._controls_focus = self.probe_panel if desired else self.route_grid
            self._queue_controls_size()

    def _set_probe_panel_visibility(self):
        expanded = self.s.probe_panel_expanded
        if expanded:
            self.probe_panel.pack(fill="x", pady=(2, 0))
        else:
            self.probe_panel.pack_forget()
        self.probe_selector_btn.set_text(
            "收起国产测速 ▾" if expanded
            else f"国产测速勾选（已选 {getattr(self, 'domestic_probe_selected_count', 0)}）▸"
        )
        self.update_route_cards()

    def repair_diagnostics(self):
        if any(getattr(self, name, False) for name in ("busy", "runtime_busy", "egress_busy", "updating")):
            self.display("当前有任务进行中，完成后即可修复。", "#deab22")
            return
        report = self.diagnostic_report
        plan = diagnostic_repair_plan(report)
        expected = report.evidence if report else ""
        if not plan or self.diagnostic_busy or self.diagnostic_repairing or self.override_cancel is not None:
            return
        self.diagnostic_repairing = True
        if not messagebox.askyesno("一键修复", plan.detail + "\n\n继续？", parent=self.root):
            self.diagnostic_repairing = False
            return
        if self.diagnostic_report is not report:
            self.diagnostic_repairing = False
            self.display("确认期间状态已变化，本次未修改。请重新自查。", "#deab22")
            return
        if plan.kind == "override":
            self.diagnostic_waiting = True
            self._set_diagnostic_selection_enabled(False)
            self.configure_override(confirmed=True, repair_evidence=expected)
            if self.override_cancel is None:
                self.diagnostic_waiting = False
                self.diagnostic_repairing = False
                self._set_diagnostic_selection_enabled(True)
            return
        self.diagnostic_busy = True
        self._diagnostic_revision = getattr(self, "evidence_revision", 0)
        self.quick_button.configure(text="修复并复查…", state="disabled")
        self._set_diagnostic_selection_enabled(False)
        self.show_diagnostics(None)
        settings = self.s
        generation, revision = self.generation, self.runtime_revision

        def worker():
            stage = "切换规则模式"
            try:
                api = Controller(settings)
                require_current_evidence(api, settings, expected)
                api.set_mode("rule")
                stage = "复查"
                report = run_diagnostics(settings)
            except Exception as exc:
                detail = str(exc)
                if settings.secret:
                    detail = detail.replace(settings.secret, "•••")
                report = error_report(f"{stage}失败：{detail}", "settings")
            self.events.put(("diagnostics_done", generation, revision, report))

        threading.Thread(target=worker, daemon=True).start()

    def quick_action(self):
        if self.config_read_failed:
            self.select_page(2)
            self.display("配置暂不可用，请在页面底部选择「从文件恢复配置」。", "#deab22")
            return
        if not CONFIG.exists():
            self.bind_flclash(diagnose=True)
        else:
            self.start_diagnostics()

    def start_diagnostics(self, after_repair=False):
        if getattr(self, "config_read_failed", False):
            self.quick_action()
            return
        if getattr(self, "egress_busy", False):
            self.display("正在检查出口，完成后即可自查。", "gray")
            return
        if self.diagnostic_repairing and not after_repair:
            self.display("正在修复并复查，请稍候。", "gray")
            return
        self.root.deiconify()
        self.root.lift()
        self.select_page(3)
        if self.diagnostic_busy:
            return
        if self.override_cancel is not None or self.runtime_busy:
            self.diagnostic_waiting = False
            self.quick_button.configure(text="一键自查", state="normal")
            self.show_diagnostics(error_report("FlClash 正在应用设置，完成后请重新自查。"))
            return
        self.diagnostic_waiting = self.busy
        self._diagnostic_revision = self.evidence_revision
        self.quick_button.configure(text="自查中…", state="disabled")
        self.show_diagnostics(None)
        if self.diagnostic_waiting:
            return
        self.diagnostic_busy = True
        self._set_diagnostic_selection_enabled(False)
        settings = self.s
        generation, revision = self.generation, self.runtime_revision

        def worker():
            try:
                report = run_diagnostics(settings)
            except Exception:
                report = error_report("无法完成自查。请检查控制器是否仍然在线，再试一次。")
            self.events.put(("diagnostics_done", generation, revision, report))

        threading.Thread(target=worker, daemon=True).start()

    def show_diagnostics(self, report):
        if report and report.evidence and report.evidence == getattr(self, "_last_override_evidence", ""):
            plan = diagnostic_repair_plan(report)
            if plan and plan.kind == "override":
                unchanged = Finding("覆写后规则仍未变化", "warning",
                                    "请核对原订阅或自定义脚本中优先匹配的规则，已暂停重复修复。",
                                    "settings", "route.repair_unchanged")
                report = replace(report, findings=(unchanged, *report.findings))
        self.diagnostic_report = report
        if report:
            cooldowns = dict(self.s.route_cooldowns)
            changed = False
            for item in report.findings:
                if item.retry_after > 0 and item.action in RELIABILITY_ROUTES and item.code != "service.cooldown":
                    retry = min(86400, max(1, item.retry_after))
                    deadline = time.time() + retry
                    if deadline > cooldowns.get(item.action, 0):
                        cooldowns[item.action] = deadline
                        cooldowns[item.action + ":kind"] = item.cooldown_kind
                        changed = True
            cooldowns = normalize_cooldowns(cooldowns)
            if changed:
                if self.save(route_cooldowns=cooldowns):
                    self.update_route_cards()
        self.diagnostic_title.set(report.headline if report else "正在读取并检测…")
        self.diagnostic_copy_btn.configure(state="normal" if report else "disabled")
        self.diagnostic_export_btn.configure(state="normal" if report else "disabled")
        self.diagnostic_next_btn.pack_forget()
        self.diagnostic_repair_btn.pack_forget()
        action_labels = {"bind": "重新连接", "settings": "打开设置",
                         "google": "查看 Google", "codex": "查看 Codex", "claude": "查看 Claude",
                         "muse": "查看 Muse", "other": "其他流量", "domestic": "国产直连"}
        if report and report.action in action_labels:
            self.diagnostic_next_btn.set_text(action_labels[report.action])
            self.diagnostic_next_btn.pack(side="left", padx=(0, 6))
        if report and not self.diagnostic_busy and not self.diagnostic_repairing and diagnostic_repair_plan(report):
            self.diagnostic_repair_btn.pack(side="left", padx=(0, 6))
        self.diagnostic_text.configure(state="normal")
        self.diagnostic_text.delete("1.0", "end")
        if report:
            self.diagnostic_text.insert("end", report.time.strftime("%Y-%m-%d %H:%M:%S") + "\n\n", "info")
            for item in report.ordered_findings:
                self.diagnostic_text.insert("end", f"{LEVELS[item.level]}  {item.title}\n", item.level)
                self.diagnostic_text.insert("end", item.detail + "\n\n")
        self.diagnostic_text.configure(state="disabled")
        self.diagnostic_text.yview_moveto(0)

    def copy_diagnostics(self):
        if self.diagnostic_report:
            self.root.clipboard_clear()
            self.root.clipboard_append(redact_text(self.diagnostic_report.summary(), self.s.secret))
            self.display("自查摘要已复制", "#219b67")

    def export_diagnostics(self):
        if not self.diagnostic_report:
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="导出诊断报告", defaultextension=".json",
            initialfile=f"flclash-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.json",
            filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        try:
            payload = diagnostic_export_payload(self.diagnostic_report, self.s)
            Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
            self.display(f"诊断报告已导出：{path}", "#219b67")
        except (OSError, ValueError) as exc:
            self.display(f"诊断报告导出失败：{exc}", "#db4444")

    def _invalidate_evidence(self, reason):
        self.evidence_revision = getattr(self, "evidence_revision", 0) + 1
        self.leak_fingerprint = ""
        if getattr(self, "egress_cancel", None) is not None:
            self.egress_cancel.set()
        if getattr(self, "egress_last", None):
            self.egress_last.clear()
            if getattr(self, "egress_note", None) is not None:
                self.egress_note.set("运行路径已变化，旧的出口基准已清除。")
        if getattr(self, "diagnostic_report", None) is not None:
            self.show_diagnostics(None)
            self.diagnostic_title.set(reason)

    def _observe_evidence(self):
        if not getattr(self, "runtime", None) or not self.data:
            return
        key = fingerprint_config(self.runtime, self.live_rules, self.s.route_bindings, self.data)
        if self.leak_fingerprint and key != self.leak_fingerprint:
            self._invalidate_evidence("规则或节点已变化，请重新自查。")
        self.leak_fingerprint = key

    def run_egress_check(self):
        if self.egress_busy:
            return
        if (self.busy or self.diagnostic_busy or self.diagnostic_repairing or self.runtime_busy
                or self.override_cancel is not None or self.config_read_failed):
            self.egress_note.set("请等待当前任务结束并确认配置可用，再检查出口。")
            return
        remaining = math.ceil(self.egress_next_due - time.monotonic())
        if remaining > 0:
            self.egress_note.set(f"出口检查冷却中，约 {remaining} 秒后可再试。")
            return
        if not messagebox.askyesno(
            "出口一致性检查",
            "将核对本机端口与代理节点，通过专用端口访问 api.ipify.org。\n"
            "该网站可见代理出口 IPv4。监控器只在本次运行中保存用于比对的摘要，"
            "不发送直连对照请求，也不切换节点。继续？",
            parent=self.root,
        ):
            return
        self.egress_busy = True
        self.egress_btn.configure(state="disabled", text="核对出口中…")
        self.egress_note.set("正在核对控制器、专用端口和当前节点…")
        settings = self.s
        generation, revision = self.generation, self.evidence_revision
        token = self.egress_cancel = threading.Event()

        def worker():
            try:
                results, retry, note = run_verified_check(settings, cancelled=token.is_set)
            except Exception:
                results, retry, note = {}, 0, "出口检查未完成，请重新自查。"
            self.events.put(("egress_result", generation, revision, results, retry, note))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_egress(self, generation, revision, results, retry, note):
        self.egress_busy = False
        self.egress_btn.configure(state="normal", text="出口一致性检查")
        self.egress_next_due = time.monotonic() + max(60 if results else 0, retry)
        if generation != self.generation or revision != self.evidence_revision:
            status, detail = "skipped", "配置已变化，结果已丢弃。请重新检查。"
        elif note:
            status, detail = "skipped", note
        else:
            status, detail = compare_egress(results, self.egress_last)
            self.egress_last.update({slot: value for slot, value in results.items() if value})
        if retry:
            detail += f" 回显服务要求等待 {retry} 秒。"
        self.egress_note.set(detail)
        color = "#219b67" if status in ("ok", "baseline") else "#deab22"
        self.display(f"出口检查 · {detail}", color)

    def diagnostic_next(self):
        action = self.diagnostic_report.action
        if action == "bind":
            self.bind_flclash(diagnose=True)
        elif action == "settings":
            self.select_page(2)
        else:
            self.focus_route(action)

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
        if idx == 0:
            self._queue_controls_size()
        elif idx == 1:
            self._refresh_log_table()
        elif idx == 2:
            self._sync_backup_action()
            self.refresh_route_settings()
            if self.config_read_failed:
                self.settings_scroll.canvas.yview_moveto(1)
                return
            self.refresh_runtime(manual=False)
            if not self.data and CONFIG.exists() and not self.busy:
                self.launch("refresh")

    def _shortcut_search(self, _=None):
        self.select_page(0)
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")

    def toggle_theme(self):
        order = ("system", "dark", "light")
        try:
            index = order.index(self.s.theme_mode)
        except ValueError:
            index = 0
        self.set_theme_mode(order[(index + 1) % len(order)])

    def set_theme_mode(self, mode):
        if mode not in ("system", "dark", "light"):
            return
        updates = {"theme_mode": mode}
        if mode != "system":
            updates["theme"] = mode
        if self.save(**updates):
            self.effective_theme = resolved_theme(self.s)
            self.apply_theme(self.effective_theme)
        else:
            self.theme_seg.set(self.s.theme_mode)

    def set_theme(self, theme_name):
        self.set_theme_mode(theme_name)

    def _save_toggle(self, name, variable):
        if not self.save(**{name: variable.get()}):
            variable.set(getattr(self.s, name))

    def set_reduce_motion(self):
        enabled = bool(self.reduce_motion.get())
        if not self.save(reduce_motion=enabled):
            self.reduce_motion.set(self.s.reduce_motion)
        else:
            self._apply_animation_preferences()
            self.display(
                "已减少界面动画，状态颜色与文字反馈保留。" if enabled
                else "已启用轻量交互动画；Windows 关闭动画时仍会跳过。", "#219b67",
            )

    def _apply_animation_preferences(self):
        enabled = system_animations_enabled() and not self.s.reduce_motion
        self.animations_enabled = enabled
        for widget in (*self.nav_items, *self._themed_widgets, *self.region_chips.values()):
            setter = getattr(widget, "set_animation_enabled", None)
            if setter:
                setter(enabled)

    def apply_theme(self, theme_name):
        self.effective_theme = theme_name
        p = configure_ttk_style(self.root, theme_name)
        self.palette = p
        self.root.configure(bg=p["bg"])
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

        theme_text = (
            f"🌓 跟随系统 · {'深色' if theme_name == 'dark' else '浅色'}"
            if self.s.theme_mode == "system"
            else ("🌙 深色主题" if theme_name == "dark" else "☀ 浅色主题")
        )
        self.theme_toggle_btn.set_text(theme_text)
        self.theme_seg.set(self.s.theme_mode)

        for tag, ink in p["status_inks"].items():
            self.table.tag_configure(tag, foreground=ink)
        self.table.tag_configure("active", background=p["active_card"])
        self.log_table.tag_configure("switch", foreground=p["success"])
        self.log_table.tag_configure("error", foreground=p["danger"])
        self.log_table.tag_configure("normal", foreground=p["text"])
        self.diagnostic_text.configure(bg=p["card_alt"], fg=p["text"], selectbackground=p["primary_container"],
                                       selectforeground=p["on_primary_container"])
        for tag, color in (("error", p["danger"]), ("warning", p["status_inks"]["#deab22"]),
                           ("ok", p["success"]), ("info", p["muted"])):
            self.diagnostic_text.tag_configure(tag, foreground=color, font=FONT_BOLD)

        self.table_menu.configure(
            bg=p["card"], fg=p["text"],
            activebackground=p["primary_container"],
            activeforeground=p["on_primary_container"],
        )
        self._apply_status_colors(self.last_status_color)
        self._apply_animation_preferences()
        self.render()
        self._refresh_log_table()

    def sync_system_theme(self):
        if self.s.theme_mode == "system":
            actual = detect_system_theme()
            if actual != self.effective_theme:
                self.apply_theme(actual)
        self.root.after(4000, self.sync_system_theme)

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
            "阈值切换": "连续两次超时或超阈值才换节点",
            "稳住 IP": "在所选地区优先保持当前节点",
            "速度优先": f"延迟至少降低 {group_policy(self.s, self.s.group)['speed_delta']} ms 才换节点",
        }
        policy = group_policy(self.s, self.s.group)
        if not policy["monitor_enabled"] or self.s.group not in self.s.route_bindings.values():
            state = "监控关闭"
        elif policy["pinned_node"]:
            state = "已锁定节点"
        elif not policy["auto_switch_enabled"]:
            state = "仅监控"
        elif self.s.paused:
            state = "全局已暂停切换"
        else:
            state = "自动执行"
        hint = desc.get(policy["mode"], "")
        if state != "自动执行":
            hint = f"自动执行时，{hint}"
        self.mode_desc_var.set(f"{state} · {hint}")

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
        if self.s.view_mode != mode and not self.save(view_mode=mode):
            mode = self.s.view_mode
        self.view_seg.set(mode)
        self.settings_view_seg.set(mode)
        self._apply_view_mode_visibility()
        self.render()

    def toggle_hide_timeout(self):
        if not self.save(hide_timeout=self.hide_timeout_var.get()):
            self.hide_timeout_var.set(self.s.hide_timeout)
        self.render()

    def open_releases(self):
        repo = (self.fields.get("update_repo").get() if "update_repo" in self.fields else self.s.update_repo).strip()
        try:
            webbrowser.open(releases_page(repo))
        except (OSError, ValueError) as exc:
            self.display(f"无法打开发布页：{exc}", "#db4444")

    def backup_config(self):
        if not self.commit_form():
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="备份配置", defaultextension=".json",
            initialfile=f"flclash-config-backup-{datetime.now():%Y%m%d-%H%M%S}.json",
            filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        try:
            write_config_json(Path(path), self.s)
            self.display(f"配置已备份：{path}（含控制器 Secret，请妥善保管）", "#219b67")
        except (OSError, ValueError) as exc:
            self.display(f"配置备份失败：{exc}", "#db4444")

    def _sync_backup_action(self):
        if hasattr(self, "auto_restore_btn"):
            available = CONFIG.with_suffix(".backup.json").is_file()
            self.auto_restore_btn.configure(state="normal" if available else "disabled")

    def restore_config(self, *, automatic=False):
        if any(getattr(self, name, False) for name in (
            "override_cancel", "runtime_busy", "diagnostic_busy", "diagnostic_repairing",
            "egress_busy", "updating",
        )):
            self.display("另一项操作尚未结束，请完成后再恢复配置。", "#deab22")
            return
        path = CONFIG.with_suffix(".backup.json") if automatic else filedialog.askopenfilename(
            parent=self.root, title="恢复配置", filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        try:
            candidate = restore_candidate(self.s, Path(path).read_bytes())
        except (OSError, ValueError, TypeError) as exc:
            self.display(f"无法读取备份：{exc}。当前配置未修改。", "#db4444")
            return
        old_data, new_data = asdict(self.s), asdict(candidate)
        changed = [key for key in new_data if new_data[key] != old_data.get(key)]
        if not messagebox.askyesno(
            "恢复配置",
            f"将从 {Path(path).name} 恢复 {len(changed)} 项设置。未保存的输入将被替换。\n"
            "恢复前会单独备份当前文件，包括损坏的原文件。保留扩展设置与已删除的推荐域名记录。\n"
            "只恢复监控器设置，不重启 FlClash，也不应用覆写。继续？",
            parent=self.root,
        ):
            return
        try:
            archive = install_backup(CONFIG, self.s, candidate)
        except (OSError, ValueError, TypeError) as exc:
            self.display(f"配置恢复失败：{exc}。当前配置未修改。", "#db4444")
            return
        self.s = candidate
        self.config_read_failed = False
        self._reload_preferences()
        self.display(f"配置已恢复，正在重新读取运行状态。恢复前备份在 {archive.name}", "#219b67")

    def _reload_preferences(self):
        """Redraw the committed snapshot without scheduling a write of stale form values."""
        if not hasattr(self, "fields"):
            return
        self.invalidate()
        self.pending = None
        self.runtime_revision += 1
        if self.form_timer is not None:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        self.dirty = False
        self._loading_form = self._loading_domains = True
        try:
            self.reveal.set(False)
            self.secret_entry.configure(show="●")
            self.reveal_btn.set_text("显示")
            for name, var in self.fields.items():
                var.set(getattr(self.s, name))
            for slot in ("domestic", "codex", "claude", "muse"):
                name = slot + "_domains"
                getattr(self, name + "_var").set(", ".join(getattr(self.s, name)))
            for var, key in ((self.notify, "notify"), (self.reduce_motion, "reduce_motion"),
                             (self.hide_timeout_var, "hide_timeout"), (self.auto_update, "auto_check_update")):
                var.set(getattr(self.s, key))
            self.group.set(self.s.group)
            self.mode_seg.set(active_mode(self.s))
            self.view_seg.set(self.s.view_mode)
            self.settings_view_seg.set(self.s.view_mode)
            self.theme_seg.set(self.s.theme_mode)
        finally:
            self._loading_form = self._loading_domains = False
        self._reset_connection()
        self.update_pause_label()
        self._refresh_group_timing()
        self._refresh_mode_desc()
        self._refresh_domestic_probe_vars()
        self._set_quality_panel_visibility()
        self._apply_view_mode_visibility()
        self._apply_animation_preferences()
        self.apply_theme(resolved_theme(self.s))
        self.tray.update_menu()
        self.quick_button.configure(text="一键自查", state="normal")
        self.refresh_runtime()
        self.launch("refresh")

    def _reset_connection(self):
        self.data, self.values, self.current = {}, {}, ""
        self.group["values"] = ()
        self.live_other_target, self.live_rules = "", None
        self.route_conflicts.clear()
        self.route_evidence.clear()
        self.runtime = {}
        self.runtime_next_due = self.monitor_retry_at = self.next_node_sync = 0
        self.connection_stale = True
        self.route_results.clear()
        self.route_next_due.clear()
        self.domestic_health.clear()
        self.domestic_next_due = 0
        self.probe_coordinator = ProbeCoordinator()
        self.quality_signature = ""
        self._quality_blocked_until = 0
        self._quality_retry = None
        self._quality_cache = None
        self.quality_skip_count = 0
        self.quality_pending = False
        self.quality_progress = {"completed": 0, "total": 0, "current": ""}
        self.quality_last_full_scan = None
        self.quality_next_due = time.monotonic() + 120
        self._invalidate_evidence("控制器或配置已切换，请重新自查。")
        self.runtime_mode_seg.set("")
        self.tun.set(False)
        self.runtime_status_var.set("等待读取运行状态")
        self.sync_focused_node()
        self.update_domain_status()
        self.refresh_route_settings()
        self.render()

    def exit_app(self):
        if self.override_cancel is not None:
            self.override_cancel.set()
            self.display("正在结束六路分流设置，请稍候再退出。", "gray")
            return
        if self.dirty and not self.config_read_failed and not self.commit_form():
            if not messagebox.askyesno("退出", "设置未能保存，仍要退出吗？", parent=self.root):
                return False
        self.closing = True
        self.invalidate()
        if self.quality_save_job is not None:
            self.root.after_cancel(self.quality_save_job)
        self.save_quality_history()
        self.tray.stop()
        self._release_variable_traces()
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
                prefer_setup = installed_build(sys.executable) if getattr(sys, "frozen", False) else None
                info = check_github_update(repo, APP_VERSION, prefer_installer=prefer_setup)
                self.events.put(("update_checked", manual, info, "", repo))
            except Exception as exc:
                self.events.put(("update_checked", manual, None, redact_text(exc), repo))

        threading.Thread(target=worker, daemon=True).start()

    def start_upgrade(self, info):
        if not info.download_url or not info.digest:
            self.display("此版本没有可自动校验的安装包，请到 GitHub 发布页自行核验。", "#deab22")
            self.open_releases()
            return
        try:
            validate_release_asset(self.s.update_repo.strip(), info.tag, info.asset_name, info.download_url)
            normalize_digest(info.digest)
        except ValueError as exc:
            self.display(f"已停止自动更新：{exc}", "#db4444")
            return
        self.updating = True
        self.update_btn.configure(state="disabled")
        self.update_bar.configure(value=0)
        self.update_bar.pack(fill="x", pady=(10, 0))
        self.display(f"正在下载更新 {info.tag}…", "gray")

        def worker():
            try:
                updates_dir = (Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
                               / "FlClashMonitor" / "updates")
                dest = download_dest(updates_dir, info.asset_name or "FlClashMonitor.exe")
                last_pct = [-1]

                def on_progress(done, total):
                    pct = int(done * 100 / total) if total > 0 else -1
                    if pct != last_pct[0]:
                        last_pct[0] = pct
                        self.events.put(("update_progress", info.tag, done, total))

                download_update(info.download_url, dest, progress=on_progress,
                                expected_digest=info.digest, expected_size=info.size)
                self.events.put(("update_downloaded", info, str(dest), ""))
            except Exception as exc:
                self.events.put(("update_downloaded", info, "", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def apply_upgrade(self, info, path_str):
        installer_path = Path(path_str)
        restart_env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        try:
            if self.dirty and not self.commit_form():
                return
            if self.override_cancel is not None:
                self.display("正在应用分流，暂不安装更新。", "#deab22")
                return
            validate_release_asset(self.s.update_repo.strip(), info.tag, info.asset_name, info.download_url)
            digest = verify_file_digest(installer_path, info.digest)
            if not getattr(sys, "frozen", False):
                messagebox.showinfo(
                    "更新已下载", f"当前为源码运行模式。已校验新版本，保存到\n{installer_path}", parent=self.root,
                )
                return
            wants_installer = installed_build(sys.executable)
            if (info.is_installer != wants_installer
                    or (release_kind(info.asset_name, info.tag) == "installer") != wants_installer):
                raise ValueError("更新文件与当前安装方式不一致，请到发布页核对。")
            if wants_installer:
                subprocess.Popen([
                    str(installer_path),
                    "/SP-", "/SILENT", "/NORESTART",
                    "/CLOSEAPPLICATIONS",
                    "/AUTORUN=1", f"/DIR={ROOT}",
                ], env=restart_env)
                self.exit_app()
            else:
                target_exe = Path(sys.executable).resolve()
                updates_dir = (Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
                               / "FlClashMonitor" / "updates")
                updates_dir.mkdir(parents=True, exist_ok=True)
                script = updates_dir / f"flclash_upgrade_{os.getpid()}.ps1"
                script.write_text(upgrade_script_text(), encoding="utf-8-sig")
                subprocess.Popen(
                    ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
                     "-File", str(script),
                     "-PidToWait", str(os.getpid()),
                     "-Installer", str(installer_path.resolve()),
                     "-Target", str(target_exe),
                     "-ExpectedSha256", digest, "-OriginalSha256", sha256_file(target_exe)],
                    env=restart_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.exit_app()
        except (OSError, ValueError) as exc:
            self.display(f"更新未安装：{exc}。监控将继续运行。", "#db4444")
            messagebox.showerror("启动升级失败", str(exc), parent=self.root)

    def bind_flclash(self, diagnose=False):
        if self.config_read_failed:
            self.quick_action()
            return
        if self.override_cancel is not None or self.egress_busy or self.diagnostic_busy or self.runtime_busy:
            self.display("请等待当前网络操作结束，再连接 FlClash。", "#deab22")
            return
        self.display("正在自动连接 FlClash…", "gray")
        self.quick_button.configure(text="连接中…", state="disabled")
        self.launch("auto_bind", diagnose)

    def _policy_defaults(self, settings, selectors):
        policies = dict(settings.group_policies)
        modes = dict(settings.group_modes)
        areas = dict(settings.group_regions)
        updates = {}
        for slot in ROUTE_ORDER:
            group = settings.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
            if group == "DIRECT" or group not in selectors:
                continue
            if group in policies:
                normalized = group_policy(settings, group)
            else:
                stable = slot in ("google", *RELIABILITY_ROUTES)
                mode = modes.get(group, "稳住 IP" if stable else MODES[0])
                chosen = areas.get(group)
                if chosen is None:
                    chosen = (settings.regions if group == settings.group and settings.regions
                              else initial_regions(self.data, group, mode))
                normalized = normalize_group_policy({
                    "monitor_enabled": slot not in ("other", "muse"),
                    "auto_switch_enabled": False,
                    "mode": mode,
                    "probe_url": ROUTE_SPECS[slot]["probe_url"],
                    "regions": chosen,
                }, {**settings.__dict__, "group": group})
            policies[group] = normalized
            modes[group] = normalized["mode"]
            areas[group] = list(normalized["regions"])
            if group == settings.group and tuple(areas[group]) != settings.regions:
                updates["regions"] = tuple(areas[group])
        if (policies, modes, areas) != (settings.group_policies, settings.group_modes, settings.group_regions):
            updates.update(group_policies=policies, group_modes=modes, group_regions=areas)
        return updates

    def ensure_route_policies(self, selectors):
        updates = self._policy_defaults(self.s, selectors)
        return not updates or self.save(**updates)

    def refresh_route_settings(self):
        if not hasattr(self, "route_group_combos"):
            return
        for slot in ("google", "codex", "claude", "muse", "other"):
            combo = self.route_group_combos[slot]
            options = route_group_options(self.data, slot)
            if tuple(combo["values"]) != options:
                combo["values"] = options
            target = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
            if combo.get() != target:
                combo.set(target)
            policy = group_policy(self.s, target)
            monitorable, selector = route_policy_support(self.data, slot, target)
            monitor_on = monitorable and policy["monitor_enabled"]
            auto_on = selector and policy["auto_switch_enabled"]
            if self.route_monitor_vars[slot].get() != monitor_on:
                self.route_monitor_vars[slot].set(monitor_on)
            if self.route_auto_vars[slot].get() != auto_on:
                self.route_auto_vars[slot].set(auto_on)
            self.route_monitor_switches[slot].set_enabled(monitorable)
            self.route_auto_switches[slot].set_enabled(selector)
            self.route_lock_buttons[slot].configure(
                text="解除锁定" if policy["pinned_node"] else "锁定节点",
                state="normal" if selector or policy["pinned_node"] else "disabled",
            )
            if slot == "other":
                if not monitorable:
                    hint = "其他流量：等待策略组数据，可点击「刷新节点」重试。"
                elif target == "DIRECT":
                    hint = "其他流量当前为直连，可监控延迟。要使用自动切换，请选「节点选择」等手动策略组。"
                elif not selector:
                    hint = "其他流量由 FlClash 自动选节点。要由本软件自动切换，请选「节点选择」等手动策略组。"
                elif auto_on and (self.s.paused or policy["pinned_node"]):
                    hint = "其他流量已开启自动切换，当前受全局暂停或节点锁定限制。"
                else:
                    hint = "其他流量：开启自动切换会同时开启监控，关闭监控会同时关闭自动切换。"
                live_target = self.active_other_target()
                if live_target and live_target != target:
                    hint = f"实际出口为「{live_target}」。选回该组即可调整当前出口的托管。"
                hint = "选点策略管怎么选，自动执行管是否切换。" + hint
                if self.other_route_hint.get() != hint:
                    self.other_route_hint.set(hint)

    def prepare_route_group_menu(self, slot):
        combo = self.route_group_combos[slot]
        current = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        options = route_group_options(self.data, slot)
        if current not in options:
            options = (*options, current)
        combo["values"] = options

    def bind_route_group(self, slot):
        group = self.route_group_combos[slot].get().strip()
        if not group:
            return
        if group not in route_group_options(self.data, slot):
            self.display(f"「{group}」当前无法绑定，请刷新节点后重试。", "#db4444")
            self.refresh_route_settings()
            return
        duplicate = next(
            (
                other for other in ROUTE_ORDER
                if other != slot and self.s.route_bindings.get(other) == group
            ),
            None,
        )
        if duplicate and group != "DIRECT":
            self.display(
                f"策略组「{group}」已被 {ROUTE_SPECS[duplicate]['title']} 使用；不同路由必须绑定不同组。",
                "#db4444",
            )
            self.route_group_combos[slot].set(
                self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
            )
            return
        bindings = dict(self.s.route_bindings)
        if bindings.get(slot) == group:
            return
        bindings[slot] = group
        candidate = replace(self.s, route_bindings=bindings)
        selector = route_policy_support(self.data, slot, group)[1]
        changes = self._policy_defaults(candidate, (group,)) if selector else {}
        if selector and group_policy(candidate, group)["auto_switch_enabled"]:
            if not messagebox.askyesno(
                "确认沿用自动切换",
                f"「{group}」曾启用自动切换。绑定到 {ROUTE_SPECS[slot]['title']} 后，"
                "故障时可能自动更换出口。确认沿用该组设置并绑定？", parent=self.root,
            ):
                self.refresh_route_settings()
                return
        if self.save(route_bindings=bindings, **changes):
            self.route_next_due[group] = 0
            self.next_run = self.earliest_due()
            self.render()
            self.status.set("策略组绑定已保存。实际流量去向将在重新应用分流规则后更新。")
        self.refresh_route_settings()

    def update_route_policy(self, slot, key):
        group = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        monitorable, selector = route_policy_support(self.data, slot, group)
        if not monitorable or (key == "auto_switch_enabled" and not selector):
            self.refresh_route_settings()
            reason = ("当前出口只能监控。请选择可手动选点的策略组。" if monitorable
                      else "此组尚未加载，请先刷新节点。")
            self.display(reason, "#deab22")
            return
        if (key == "auto_switch_enabled" and slot in RELIABILITY_ROUTES
                and self.route_auto_vars[slot].get()):
            if not messagebox.askyesno(
                "确认自动切换",
                f"{ROUTE_SPECS[slot]['title']} 开启自动切换后，节点故障时可能改变出口 IP。\n\n"
                "为减少异常信号，建议保持当前 IP，仅在确认需要时开启。继续？",
                parent=self.root,
            ):
                self.refresh_route_settings()
                return
        policies = dict(self.s.group_policies)
        policy = group_policy(self.s, group)
        if key == "monitor_enabled":
            policy[key] = bool(self.route_monitor_vars[slot].get())
            if not policy[key]:
                policy["auto_switch_enabled"] = False
                self.route_auto_vars[slot].set(False)
        elif key == "auto_switch_enabled":
            policy[key] = bool(self.route_auto_vars[slot].get())
            if policy[key]:
                policy["monitor_enabled"] = True
                if not policy["regions"] and group not in self.s.group_regions:
                    areas = sorted({region(node) for node in members(self.data, group)})
                    if policy["mode"] == "稳住 IP":
                        current = region(self.data.get(group, {}).get("now", ""))
                        areas = [current] if current in areas and current != "其他" else []
                    policy["regions"] = areas
        if not selector:
            policy["auto_switch_enabled"] = False
        policies[group] = policy
        if self.save(
            group_policies=policies,
            group_modes={**self.s.group_modes, group: policy["mode"]},
            group_regions={**self.s.group_regions, group: list(policy["regions"])},
            regions=tuple(policy["regions"]) if group == self.s.group else self.s.regions,
        ):
            self.route_next_due[group] = 0
            self.next_run = self.earliest_due()
            self.render()
            enabled = policy[key]
            if key == "monitor_enabled":
                feedback = "已开启监控，将按该组巡检间隔测速。" if enabled else "已关闭监控与自动执行，不再定时测速或切换。"
            else:
                feedback = "已允许按选点策略自动切节点。" if enabled else "已关闭自动执行，只保留监控测速。"
            if key == "auto_switch_enabled" and enabled:
                if self.s.paused or policy["pinned_node"]:
                    feedback = "已保存自动执行，当前受全局暂停或节点锁定限制。"
                elif not policy["regions"]:
                    feedback = "已保存自动执行。请先选择候选地区。"
            self.display(f"{group} · {feedback}", "#219b67")
            if self.s.group == group and hasattr(self, "group_timing_vars"):
                self._show_timing_state()
        self.refresh_route_settings()

    def toggle_route_node_lock(self, slot):
        group = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        policies = dict(self.s.group_policies)
        policy = group_policy(self.s, group)
        if policy["pinned_node"]:
            policy["pinned_node"] = ""
        else:
            if not route_policy_support(self.data, slot, group)[1]:
                self.display("自动组或直连出口无法锁定，请选择可手动选点的策略组。", "#deab22")
                self.refresh_route_settings()
                return
            node, kind = resolve_terminal(group, self.data)
            if (self.connection_stale or kind != "node" or self.data[group].get("now") != node
                    or node not in members(self.data, group)):
                self.display("当前出口尚未确认。请刷新并选择具体代理节点后再锁定。", "#deab22")
                return
            policy["pinned_node"] = node
        policies[group] = policy
        if self.save(group_policies=policies):
            self.refresh_route_settings()
            self.render()
            self.display(
                f"{group} · {'已锁定' if policy['pinned_node'] else '已解除节点锁定'}",
                "#deab22" if policy["pinned_node"] else "#219b67",
            )

    def _route_domain_updates(self):
        domestic = parse_domain_text(self.domestic_domains_var.get())
        codex = parse_domain_text(self.codex_domains_var.get())
        claude = parse_domain_text(self.claude_domains_var.get())
        muse = parse_domain_text(self.muse_domains_var.get())
        exclusions = tuple(domain for domain in DEFAULT_DOMESTIC_DOMAINS if domain not in domestic)
        return dict(
            domestic_domains=domestic,
            domestic_domain_exclusions=exclusions,
            domestic_defaults_version=max(self.s.domestic_defaults_version, DOMESTIC_DEFAULTS_VERSION),
            domestic_rules_verified=(self.s.domestic_rules_verified and domestic == self.s.domestic_domains),
            codex_domains=codex,
            claude_domains=claude,
            muse_domains=muse,
        )

    def save_route_domains(self):
        updates = self._route_domain_updates()
        if self.save(**updates):
            self.domestic_next_due = 0
            self._refresh_domestic_probe_vars()
            self.update_domain_status()
            self.display(
                f"已保存域名 · 国产 {len(self.s.domestic_domains)} · Codex {len(self.s.codex_domains)} · "
                f"Claude {len(self.s.claude_domains)} · Muse {len(self.s.muse_domains)}。请查看运行规则核验结果。", "#219b67",
            )
            return True
        self.update_domain_status()
        return False

    def restore_recommended_domains(self):
        self._loading_domains = True
        try:
            self.domestic_domains_var.set(", ".join(DEFAULT_DOMESTIC_DOMAINS))
        finally:
            self._loading_domains = False
        self.update_domain_status()
        self.display("已填入国产模型推荐域名，点击“保存分流域名”后才会写入配置。", "#deab22")

    def update_domain_status(self):
        if not hasattr(self, "domain_status_var") or getattr(self, "_loading_domains", False):
            return
        draft = replace(self.s, **self._route_domain_updates())
        conflicts = route_domain_conflicts(draft)
        if conflicts:
            text = "域名冲突 · " + next(iter(conflicts.values()))
        elif any(getattr(draft, k) != getattr(self.s, k)
                 for k in ("domestic_domains", "codex_domains", "claude_domains", "muse_domains")):
            text = f"待保存 · 当前输入 {len(draft.domestic_domains)} 个国产域名。保存不会自动重启 FlClash"
        elif self.live_rules is not None and self.runtime.get("mode") == "rule":
            findings = route_rule_findings(self.s, self.live_rules)
            codes = {findings[key].code for key in ("domestic", "codex", "claude", "muse")}
            if "route.stale" in codes:
                text = "已保存 · " + findings["domestic"].detail
            elif "route.mismatch" in codes:
                text = "已保存 · 部分规则指向其他策略组，请打开一键自查核对"
            elif "route.uncertain" in codes:
                text = "已保存 · 前置规则集可能影响命中，请核对实际连接"
            elif "route.incomplete" in codes:
                text = "已保存 · 可读规则不完整，请先核对规则集。确认缺失后可重新应用覆写"
            elif "route.unconfigured" in codes:
                text = "已保存 · 部分分组未配置域名，请按需补充"
            elif "route.history_unknown" in codes:
                text = "当前域名规则一致 · 缺少历史记录，旧域名残留情况未知"
            else:
                text = "已回读确认 · 国产 DIRECT、Codex、Claude 与 Muse 规则一致"
        else:
            text = "已保存 · 请在规则模式下回读核验，保存不会重启 FlClash"
        if self.domain_status_var.get() != text:
            self.domain_status_var.set(text)

    def active_other_target(self):
        return self.live_other_target if self.runtime.get("mode") == "rule" else ""

    def update_live_route_conflicts(self):
        if self.runtime.get("mode") != "rule" or self.live_rules is None:
            self.route_conflicts = {}
            self.route_evidence = {}
        else:
            findings = route_rule_findings(self.s, self.live_rules)
            self.route_evidence = findings
            self.route_conflicts = {slot: finding for slot, finding in findings.items()
                                    if finding.level == "error"}
        self.update_domain_status()

    def managed_group_names(self, proxies, settings=None, *, include_unmonitored=False):
        s = self.s if settings is None else settings
        if self.runtime.get("mode") in ("direct", "global") and not include_unmonitored:
            return ()
        live_target = self.active_other_target()
        names = []
        for slot in ROUTE_ORDER:
            group = s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
            if slot in RELIABILITY_ROUTES and route_cooldown_remaining(s, slot) > 0:
                continue
            if slot in getattr(self, "route_conflicts", {}) and not include_unmonitored:
                continue
            if slot == "other":
                if (self.runtime_loading and not self.runtime) or (live_target and live_target != group):
                    continue
            if not route_policy_support(proxies, slot, group)[0]:
                continue
            policy = group_policy(s, group)
            if include_unmonitored or policy["monitor_enabled"]:
                names.append(group)
        return tuple(dict.fromkeys(names))

    def due_groups(self):
        now = time.monotonic()
        return tuple(
            group for group in self.managed_group_names(self.data)
            if self.route_next_due.get(group, 0) <= now
        )

    def earliest_due(self):
        groups = self.managed_group_names(self.data)
        if not groups:
            return float("inf")
        return min(self.route_next_due.get(group, 0) for group in groups)

    def route_for_group(self, group):
        return next((slot for slot in ROUTE_ORDER
                     if self.s.route_bindings.get(slot) == group), group)

    def record_quality_values(self, group, values, source="light"):
        # Light monitoring samples are not scored. Stop persisting dead data;
        # full read-only evaluations remain the only quality history source.
        if source == "light":
            return
        route = self.route_for_group(group)
        url = group_policy(self.s, group)["probe_url"]
        for node, delay in values.items():
            status = "success" if type(delay) is int and delay > 0 else "failed"
            self.quality_store.record(
                route, self.data.get(node, {}).get("provider-name", ""), node, url,
                ProbeResult(status, delay if status == "success" else None, "light", url),
                self.quality_signature, node_fingerprint(self.data.get(node, {})), source=source,
            )
        self._quality_cache = None
        self.schedule_quality_save()

    def schedule_quality_save(self):
        if self.quality_save_job is not None:
            return
        self.quality_save_job = self.root.after(500, self.save_quality_history)

    def save_quality_history(self):
        self.quality_save_job = None
        try:
            self.quality_store.save()
            self.quality_history = self.quality_store.data
        except (OSError, tk.TclError) as exc:
            self.display(f"质量历史暂未保存：{exc}", "#deab22")

    def prune_quality_history(self, data):
        valid = set()
        for slot in ROUTE_ORDER:
            group = self.s.route_bindings.get(slot, "")
            if not group or group == "DIRECT":
                continue
            url = group_policy(self.s, group)["probe_url"]
            for node in members(data, group):
                provider = data.get(node, {}).get("provider-name", "")
                valid.add(QualityStore.key(slot, provider, node, url))
        self.quality_store.prune(valid)
        self._quality_cache = None

    def quality_for(self, group, node, *, route=None, policy=None):
        route = route or self.route_for_group(group)
        policy = policy or group_policy(self.s, group)
        return self.quality_store.score(
            route, self.data.get(node, {}).get("provider-name", ""), node, policy["probe_url"],
            policy["threshold"], self.quality_signature,
            node_fingerprint(self.data.get(node, {})), now=time.time(),
        )

    def _quality_groups(self):
        for slot in ROUTE_ORDER:
            if slot == "domestic" or slot in RELIABILITY_ROUTES:
                continue
            group = self.s.route_bindings.get(slot, "")
            if self.data.get(group, {}).get("type", "").lower() != "selector":
                continue
            nodes = members(self.data, group)
            if nodes:
                yield slot, group, nodes

    def quality_summary(self):
        cache = getattr(self, "_quality_cache", None)
        if cache and cache[0] == self.quality_signature and cache[1] > time.monotonic():
            return cache[2]
        scored, total = [], 0
        for slot, group, nodes in self._quality_groups():
            policy = group_policy(self.s, group)
            total += len(nodes)
            for node in nodes:
                meta = self.data.get(node, {})
                result = self.quality_store.score(
                    slot, meta.get("provider-name", ""), node, policy["probe_url"],
                    policy["threshold"], self.quality_signature, node_fingerprint(meta), now=time.time())
                if result["score"] is not None and not result.get("stale"):
                    scored.append(result["score"])
        average = round(sum(scored) / len(scored)) if scored else None
        grade, label = quality_grade(average) if scored else ("—", "样本收集中")
        result = {"score": average, "grade": grade, "label": label,
                  "count": len(scored), "total": total}
        self._quality_cache = self.quality_signature, time.monotonic() + 30, result
        return result

    def launch_quality_evaluation(self):
        if getattr(self, "config_read_failed", False):
            self.display("请先从备份恢复配置，再进行质量评估。", "#db4444")
            return
        remaining = getattr(self, "_quality_blocked_until", 0) - time.monotonic()
        if remaining > 0:
            self.quality_next_due = max(self.quality_next_due, self._quality_blocked_until)
            self.display(f"控制器要求稍后重试，{math.ceil(remaining)} 秒后可以继续评估。", "#deab22")
            return
        if (self.busy or self.override_cancel is not None or self.runtime_busy or
                getattr(self, "diagnostic_busy", False) or getattr(self, "egress_busy", False)):
            self.quality_pending = True
            self.quality_next_due = time.monotonic() + 3
            self.display("正在执行其他操作，空闲后开始评估。", "#deab22")
            return
        if not self.data:
            self.quality_pending = True
            self.quality_next_due = time.monotonic() + 10
            self.launch("refresh")
            return
        s, data, generation, token = self.s, self.data, self.generation, self.cancel
        signature = subscription_signature(data, s.route_bindings)
        shards = {}
        for slot, group, _ in self._quality_groups():
            policy = group_policy(s, group)
            shards.setdefault(policy["probe_url"], []).append((slot, group))
        if not shards:
            self.quality_pending = False
            self.quality_next_due = time.monotonic() + 300
            self.quality_progress = {"completed": 0, "total": 0, "current": ""}
            self.display("没有可批量评估的组。Claude 和 Muse 仅测当前节点。", "gray")
            self.update_route_cards()
            return
        resume = getattr(self, "_quality_retry", None)
        plan = tuple((url, tuple(groups)) for url, groups in shards.items())
        if resume and resume[0] == (signature, plan):
            start, previous = resume[1:]
        else:
            start, previous = 0, ()
            self._quality_retry = None
        self.busy = True
        self.active_worker_generation = generation
        self.quality_pending = False
        self.last_launch_kind = "quality"
        if not start and not previous:
            self.quality_skip_count = 0
        self.quality_progress = {"completed": start, "total": len(shards), "current": ""}
        self.display("正在评估节点，Claude 和 Muse 不参与批量测速。", "gray")
        self.update_route_cards()

        def valid():
            return not token.is_set()

        def worker():
            try:
                total = len(shards)
                for completed, (url, groups) in enumerate(shards.items(), start=1):
                    if completed <= start:
                        continue
                    if not valid():
                        break
                    skipped = previous if completed == start + 1 else ()
                    results = probe_shard(s, groups, data, valid, Controller, expected_signature=signature,
                                          skip_nodes=skipped)
                    if not valid():
                        break
                    if not any(item.status in ("success", "timeout", "failed") for item in results.values()):
                        raise ValueError("本批没有可用样本，请检查控制器。")
                    self.events.put(("quality_result", generation, signature, results,
                                     completed, total, url, "", plan))
            except QualitySnapshotChanged as exc:
                self.events.put(("quality_changed", generation, exc.snapshot))
            except Exception as exc:
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret, "•••")
                self.events.put(("quality_result", generation, signature, getattr(exc, "partial_results", {}),
                                 completed - 1, total, url, error or "控制器暂不可用。", plan,
                                 getattr(exc, "retry_after", 0), skipped))
            finally:
                self.events.put(("done", generation))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_quality_panel(self):
        expanded = not self.s.quality_panel_expanded
        if self.save(quality_panel_expanded=expanded):
            self._set_quality_panel_visibility()
            self._controls_focus = self.quality_panel if expanded else self.route_grid
            self._queue_controls_size()
            self.update_route_cards()

    def _set_quality_panel_visibility(self):
        if self.s.quality_panel_expanded:
            self.quality_panel.pack(fill="x", pady=(2, 0))
        else:
            self.quality_panel.pack_forget()

    def update_route_cards(self):
        if not hasattr(self, "route_cards"):
            return
        live_target = self.active_other_target()
        mode = self.runtime.get("mode")
        for slot in ROUTE_ORDER:
            target = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
            card = self.route_cards[slot]
            remaining = route_cooldown_remaining(self.s, slot)
            if (slot in RELIABILITY_ROUTES and remaining > 0 and mode not in ("global", "direct")
                    and not getattr(self, "connection_stale", False)):
                remaining = max(1, math.ceil(remaining))
                kind = self.s.route_cooldowns.get(slot + ":kind", "rate_limit")
                card.set_state(
                    status="探测暂停", status_color="#deab22",
                    node=self.data.get(target, {}).get("now") or target,
                    delay=f"{remaining // 60}:{remaining % 60:02d}",
                    badges=("不切节点", COOLDOWN_KIND_LABELS.get(kind, kind)),
                    selected=self.s.group == target,
                )
                continue
            if getattr(self, "connection_stale", False):
                chain = effective_group_chain(self.data, target)
                card.set_state(status="状态待同步", status_color="gray", node=" → ".join(chain),
                               delay="—", badges=("上次已知状态",), selected=False)
                continue
            if mode in ("direct", "global"):
                chain = effective_group_chain(self.data, "GLOBAL") if mode == "global" else ["DIRECT"]
                card.set_state(status=CORE_MODE_LABELS[mode] + "模式", status_color="#deab22",
                               node=" → ".join(chain), delay="—", badges=("独立分流暂未生效",), selected=False)
                continue
            if slot == "other" and live_target and live_target != target:
                chain = effective_group_chain(self.data, live_target)
                current = " → ".join(chain) or live_target
                card.set_state(
                    status="待应用", status_color="#deab22",
                    node=f"当前：{current}\n待改为：{target}", delay="—",
                    badges=("当前出口", "待重新应用"), selected=False,
                )
                continue
            if slot in getattr(self, "route_conflicts", {}):
                card.set_state(status="待应用", status_color="#deab22", node=f"待应用：{target}",
                               delay="—", badges=("一键自查查看规则",), selected=False)
                continue
            if target == "DIRECT":
                health = self.domestic_health if slot == "domestic" else {}
                ok_count = sum(1 for item in health.values() if item.get("ok"))
                total = len(health)
                if slot != "domestic":
                    result = self.route_results.get(target)
                    values = result.values if result else {}
                    policy = group_policy(self.s, target)
                    status, color, delay = "直连", "#219b67", "—"
                    if policy["monitor_enabled"]:
                        status = "直连监控"
                        delay = "超时" if target in values and values[target] is None else metric(values.get(target))
                        color = latency_color(values, target, policy["threshold"])
                else:
                    selected = set(self.s.domestic_domains).intersection(self.s.domestic_probe_domains)
                    status = ("等待测速" if selected else "未选择") if not total else (
                        "直连" if ok_count == total else "部分异常")
                    color = "gray" if not total else ("#219b67" if ok_count == total else "#deab22")
                    delay = "—" if not total else f"{ok_count}/{total} 可达"
                card.set_state(
                    status=status, status_color=color, node="DIRECT", delay=delay,
                    badges=(
                        ("▾ 收起测速" if self.s.probe_panel_expanded else "▸ 勾选测速",)
                        if slot == "domestic" else ("不自动代理",)
                    ),
                    selected=slot == "domestic" and self.s.probe_panel_expanded,
                )
                continue
            if slot == "muse" and not group_policy(self.s, target)["monitor_enabled"]:
                card.set_state(
                    status="未启用 · 去设置", status_color="gray", node=target, delay="—",
                    badges=("按需启用", "不做全节点扫描"), selected=False,
                )
                continue
            if target not in self.data:
                card.set_state(
                    status="未加载", status_color="#db4444", node=target,
                    delay="—", badges=("等待绑定",), selected=False,
                )
                continue
            chain = effective_group_chain(self.data, target)
            effective = chain[-1] if chain else target
            display_node = " → ".join(chain[1:]) if len(chain) > 2 else effective
            result = self.route_results.get(target)
            values = result.values if result else (self.values if self.s.group == target else {})
            policy = group_policy(self.s, target)
            group_type = str(self.data[target].get("type", "")).lower()
            monitored = policy["monitor_enabled"]
            delay_key = target if group_type in AUTO_GROUP_TYPES else self.data[target].get("now")
            delay_value = values.get(delay_key)
            delay = "超时" if delay_key in values and delay_value is None else metric(delay_value)
            if group_type in AUTO_GROUP_TYPES:
                labels = {
                    "urltest": ("自动测速", "FlClash 自动测速"),
                    "fallback": ("故障转移", "FlClash 故障转移"),
                    "loadbalance": ("负载均衡", "FlClash 负载均衡"),
                }
                status, badge = labels[group_type]
                card.set_state(
                    status=status, status_color="#219b67", node=display_node or target,
                    delay=delay if monitored else "—",
                    badges=(badge, "锁定不适用" if policy["pinned_node"] else "监控中" if monitored else "监控关闭"),
                    selected=self.s.group == target,
                )
                continue
            if slot in RELIABILITY_ROUTES and (
                    resolve_terminal(target, self.data)[1] != "node" or
                    self.data[target].get("now") not in members(self.data, target)):
                card.set_state(status="请选代理节点", status_color="#db4444", node=display_node or target,
                               delay="—", badges=("探测已暂停",), selected=self.s.group == target)
                continue
            if policy["pinned_node"]:
                if effective != policy["pinned_node"]:
                    status, color = "外部变更", "#db4444"
                else:
                    status, color = "节点锁定", "#deab22"
            elif policy["monitor_enabled"]:
                status, color = "监控中", latency_color(values, effective, policy["threshold"])
            else:
                status, color = "手动", "gray"
            badges = []
            if policy["monitor_enabled"]:
                if policy["auto_switch_enabled"] and (self.s.paused or policy["pinned_node"]):
                    badges.append("自动已暂停")
                else:
                    badges.append("自动切换" if policy["auto_switch_enabled"] else "仅监控")
            else:
                badges.append("手动选择")
            if result and result.error:
                status, color = "巡检异常", "#db4444"
                badges.append("查看日志")
            elif getattr(self, "route_evidence", {}).get(slot) and self.route_evidence[slot].level != "ok":
                status, color = "规则待核验", "#deab22"
                badges = ["仅监控" if monitored else "手动选择", "请自查"]
            elif not mode or (mode == "rule" and getattr(self, "live_rules", None) is None):
                status, color = "路由待确认", "#deab22"
                badges = ["仅监控" if monitored else "手动选择"]
            if policy["pinned_node"]:
                badges.append("已锁定")
                if effective != policy["pinned_node"]:
                    badges.append("自动控制暂停")
            card.set_state(
                status=status, status_color=color,
                node=display_node or target, delay=delay,
                badges=badges, selected=self.s.group == target,
            )
        if not hasattr(self, "quality_card"):
            return
        summary = self.quality_summary()
        evaluating = self.busy and self.last_launch_kind == "quality"
        score = summary["score"]
        color = "gray" if score is None else (
            "#219b67" if score >= 70 else ("#deab22" if score >= 55 else "#db4444")
        )
        self.quality_card.set_state(
            status="评估中" if evaluating else ("质量总评" if score is not None else "样本收集中"),
            status_color=color,
            node=(f"{summary['grade']} · {score} 分 · {summary['label']}" if score is not None
                  else "至少 3 轮样本后评分"),
            delay=f"{summary['count']}/{summary['total']} 项",
            badges=("只读评分", "点击展开" if not self.s.quality_panel_expanded else "点击收起"),
            selected=self.s.quality_panel_expanded,
        )
        progress = self.quality_progress
        last = self.quality_last_full_scan.strftime("%H:%M:%S") if self.quality_last_full_scan else "尚未完成"
        self.quality_detail_var.set(
            f"按组和节点计数。3 轮暂定，5 轮正式。Claude、Muse 不参与批量测速。\n"
            f"本轮进度 {progress.get('completed', 0)}/{progress.get('total', 0)} 批 · "
            f"跳过 {self.quality_skip_count} 项 · 最近完成 {last} · 评分不触发切换。"
        )

    def apply_runtime(self, data, proxy):
        self.runtime = {**data, "mode": core_mode(data)} if isinstance(data, dict) else {}
        mode = self.runtime.get("mode", "")
        if mode in CORE_MODES:
            self.runtime_mode_seg.set(mode)
        else:
            self.runtime_mode_seg.set("")
        tun_on = self._current_tun()
        self.tun.set(tun_on is True)
        port = (self.runtime.get("mixed-port") or self.runtime.get("port")
                or self.runtime.get("socks-port") or "—")
        enabled = proxy.get("enabled")
        proxy_text = "未知" if enabled is None else ("启用" if enabled else "禁用")
        server = proxy.get("server") or "未设置"
        mode_text = CORE_MODE_LABELS.get(mode, mode or "未知")
        tun_text = {True: "开启", False: "关闭", None: "未知"}[tun_on]
        self.runtime_status_var.set(
            f"核心模式：{mode_text}  ·  TUN：{tun_text}  ·  混合端口：{port}\n"
            f"Windows 系统代理：{proxy_text}（{server}）"
        )

    def refresh_runtime(self, manual=False):
        if (self.runtime_loading or not self.s.api or self.runtime_busy or self.config_read_failed
                or self.override_cancel is not None):
            if manual:
                self.display("暂时无法刷新，请先恢复配置或等待当前任务结束。", "#deab22")
            return
        self.runtime_loading = True
        self.runtime_next_due = time.monotonic() + 30
        if manual:
            self.display("正在读取 FlClash 运行状态…", "gray")
        s = self.s
        generation = self.generation
        revision = self.runtime_revision

        def worker():
            try:
                api = Controller(s)
                data = api.configs()
                rules = None
                if core_mode(data) == "rule":
                    try:
                        rules = api.rules()
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                self.events.put(("runtime_loaded", generation, revision, manual, data,
                                 read_windows_proxy_state(), rules, ""))
            except Exception as exc:
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret, "•••")
                self.events.put(("runtime_loaded", generation, revision, manual, None, None, None, error))

        threading.Thread(target=worker, daemon=True).start()

    def _current_tun(self):
        tun = self.runtime.get("tun")
        value = tun.get("enable") if isinstance(tun, dict) else None
        return value if type(value) is bool else None

    def set_core_mode(self, mode):
        previous = self.runtime.get("mode", "")
        self.runtime_mode_seg.set(previous)
        if mode not in CORE_MODES or mode == previous:
            return
        self._request_runtime_change("mode", mode)

    def set_tun(self):
        target = bool(self.tun.get())
        previous = self._current_tun()
        self.tun.set(previous is True)
        if previous is not target:
            self._request_runtime_change("tun", target)

    def _request_runtime_change(self, kind, target):
        if not self.runtime or self.config_read_failed:
            self.display("请先刷新 FlClash 运行状态，再更改网络设置。", "#deab22")
            return
        if (self.runtime_busy or self.override_cancel is not None or self.egress_busy
                or self.diagnostic_busy or self.diagnostic_repairing or self.diagnostic_waiting
                or (self.busy and self.last_launch_kind in ("manual", "auto_bind"))):
            self.display("网络操作尚未完成，请稍后重试。", "#deab22")
            return
        if kind == "tun":
            label = "开启 TUN" if target else "关闭 TUN"
            caution = "此操作会改变整机网络接管范围，网络可能短暂中断。"
        else:
            label = f"切换到{CORE_MODE_LABELS[target]}模式"
            caution = {"direct": "独立分流会暂停，应用请求可能直接使用本机网络。",
                       "global": "独立分流会暂停，所有流量受全局出口影响。"}.get(target, "")
        self.runtime_busy = True
        if caution and not messagebox.askyesno(label, f"{caution}确认{label}？", parent=self.root):
            self.runtime_busy = False
            return
        self.invalidate()
        self.runtime_revision += 1
        s, token = self.s, self.cancel
        generation, revision = self.generation, self.runtime_revision
        self.display(f"正在{label}，等待控制器回读…", "gray")

        def worker():
            try:
                with self.switch_lock:
                    if token.is_set():
                        raise ValueError("设置已变化，此次请求已取消。")
                    api = Controller(s)
                    data = api.set_tun(target) if kind == "tun" else api.set_mode(target)
                self.events.put(("runtime_changed", generation, revision, data, f"已{label}并确认", ""))
            except Exception as exc:
                self.events.put(("runtime_changed", generation, revision, None, "", redact_text(exc, s.secret)))

        threading.Thread(target=worker, daemon=True).start()

    def configure_override(self, restore=False, confirmed=False, *, repair_evidence=None):
        if self.override_cancel is not None:
            self.override_cancel.set()
            return
        if self.config_read_failed:
            self.display("监控设置读取失败，请先恢复配置。", "#db4444")
            return
        if (self.updating or self.runtime_busy or self.egress_busy or self.diagnostic_busy
                or (self.busy and self.last_launch_kind in ("manual", "auto_bind"))):
            self.display("正在处理其他操作，请稍后再配置六路分流。", "gray")
            return
        expected = repair_evidence
        if expected is not None and (not expected or not self.diagnostic_report
                                     or expected != self.diagnostic_report.evidence):
            self.display("缺少本次修复的自查依据，请重新自查。", "#deab22")
            return
        changes = {k: var.get().strip() for k, var in self.fields.items()}
        if not restore:
            changes.update(self._route_domain_updates())
        if expected and any(getattr(self.s, key) != value for key, value in changes.items()
                            if key in ("api", "secret", "codex_domains", "domestic_domains", "claude_domains", "muse_domains")):
            self.display("存在未保存的连接或域名修改，请先保存后重新自查。", "#deab22")
            return
        try:
            candidate = validated(replace(self.s, **changes))
            script = "" if restore else override_script_text(validate_route_domains(candidate))
        except (ValueError, TypeError, OSError) as exc:
            self.display(f"未应用分流，FlClash 保持运行。{exc}", "#db4444")
            return
        action = "还原订阅覆写" if restore else "应用六路分流"
        if not confirmed and not messagebox.askyesno(
            action, "此操作会保存当前设置并自动重启 FlClash，网络可能暂时中断。继续？", parent=self.root
        ):
            return
        if not self.save(**changes):
            return
        self.dirty = False
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        self._refresh_domestic_probe_vars()
        settings = self.s
        self.pending_applied_domestic_domains = () if restore else settings.domestic_domains
        self.pending_domestic_rules_verified = not restore
        cancel = self.override_cancel = threading.Event()
        self.invalidate()
        self.pending = None
        self.setup_button.configure(text="取消等待")
        self.restore_button.configure(state="disabled")
        self.display("正在检查当前 FlClash 订阅；必要时会自动重启 FlClash…", "gray")

        def progress(message):
            self.events.put(("override_progress", message))

        def worker():
            exe = None
            stopped = started = written = False
            outcome = ("override_error", "分流设置未完成，请重新自查。")
            try:
                root = find_root()
                profile = check_current_profile(root, restore=restore, managed_only=bool(expected))
                if expected:
                    try:
                        require_current_evidence(Controller(settings), settings, expected)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise SetupError("无法再次确认自查时的规则和节点，未执行修复。请重新自查。") from exc
                if cancel.is_set():
                    raise InterruptedError
                exe = find_executable()
                if exe:
                    stopped = stop_flclash(exe, cancel, progress)
                else:
                    progress("未找到 FlClash 程序路径，正在检查配置锁…")
                with offline_lock(root):
                    if cancel.is_set():
                        raise InterruptedError
                    history_verified = change_override(root, script, restore=restore, expected_profile=profile,
                                                       managed_only=bool(expected))
                    written = True
                if restore:
                    if exe:
                        start_flclash(exe)
                        started = True
                    message = "已还原当前订阅覆写，并重新启动 FlClash。" if exe else "已还原当前订阅覆写，请手动启动 FlClash。"
                    outcome = ("override_done", None, message, True)
                    return
                if exe:
                    progress("覆写已写入，正在重新启动 FlClash…")
                    start_flclash(exe)
                    started = True
                progress("正在核验六路分流…" if exe else "覆写已写入，请手动打开 FlClash 以完成核验。")
                verified = wait_verify(
                    root, cancel, progress, bindings=settings.route_bindings, settings=settings
                )
                if cancel.is_set():
                    raise InterruptedError
                progress("正在确认 FlClash 规则模式…")
                controller = Controller(replace(settings, api=verified[0], secret=verified[1]))
                verify_applied_routes(controller, settings)
                outcome = ("override_done", verified, "", history_verified)
            except InterruptedError:
                message = ("已停止等待，覆写已写入。请重新核验或还原。" if written
                           else "已取消应用，本次未写入覆写。")
                outcome = ("override_done", None, message, False)
            except SetupError as exc:
                outcome = ("override_error", str(exc))
            except (OSError, ValueError, TypeError, KeyError):
                outcome = ("override_error", "无法读取或更新 FlClash 数据，请核对当前订阅和数据目录权限。")
            except Exception:
                outcome = ("override_error", "六路分流设置未完成，请检查版本、订阅和数据权限。")
            finally:
                if stopped and not started and exe:
                    try:
                        start_flclash(exe)
                    except Exception:
                        outcome = ("override_error", "未能重新启动 FlClash，请手动启动后执行一键自查。")
                if written and expected:
                    self.events.put(("override_written", expected))
                self.events.put(outcome)

        threading.Thread(target=worker, daemon=True).start()

    def copy_override_script(self):
        try:
            text = override_script_text(validate_route_domains(self.s))
        except (OSError, ValueError):
            messagebox.showerror("脚本读取失败", "请检查分流模板与设置后重试。", parent=self.root)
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
        self.logs.append((tuple(redact_text(value, self.s.secret) for value in row), kind))
        if self.active_page == 1:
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
                def field(value):
                    return re.sub(r"[\r\n\t]+", " ", redact_text(value, self.s.secret))

                Path(path).write_text("\n".join("\t".join(map(field, row)) for row in rows), encoding="utf-8-sig")
                self.display(f"已导出 {len(rows) - 1} 条日志。网址和凭据已遮盖，仍包含节点及组名。", "#219b67")
            except OSError as exc:
                messagebox.showerror("导出失败", str(exc), parent=self.root)

    def update_pause_label(self):
        self.pause_button.configure(text="恢复自动切换" if self.s.paused else "暂停自动切换")
        self.pause_button.set_variant("danger" if self.s.paused else "tonal")

    def toggle_pause(self):
        paused = not self.s.paused
        if paused:
            self.cancel.set()
        if not self.save(paused=paused):
            if paused:
                self.invalidate()
            return
        self.update_route_cards()
        self._show_timing_state()
        self.display("已暂停自动切换，监控测速继续。" if paused else "已恢复各组原有的自动执行设置。", "#219b67")

    def schedule_save(self, *_):
        if getattr(self, "_loading_form", False):
            return
        self.dirty = True
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
        self.form_timer = self.root.after(650, self.commit_form)

    def commit_form(self):
        if self.form_timer:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        fields = {k: v.get().strip() for k, v in self.fields.items()}
        if self.save(**fields):
            self.dirty = False
            return True
        return False

    def invalidate(self):
        if self.busy and self.last_launch_kind == "quality":
            self.quality_pending = True
            self.quality_next_due = time.monotonic() + 10
        self.cancel.set()
        self.cancel = threading.Event()
        self.generation += 1
        self.next_run = 0

    def save(self, *, confirmed_pin=None, **updates):
        if self.config_read_failed:
            self.display("配置读取失败，已停止自动保存以保护原文件。请先修复或恢复配置。", "#db4444")
            return False
        try:
            old = self.s
            s = validated(replace(old, **updates))
            if self.override_cancel is not None and any(getattr(s, key) != getattr(old, key) for key in
                    ("api", "secret", "route_bindings", "domestic_domains", "codex_domains", "claude_domains", "muse_domains")):
                raise ValueError("分流正在应用，请等待完成后再修改控制器、域名或绑定")
            if any(k in updates for k in ("domestic_domains", "codex_domains", "claude_domains", "muse_domains")):
                validate_route_domains(s)
            if s != old or not CONFIG.exists():
                write_config_json(CONFIG, s)
                self.s = s
                self._sync_backup_action()
                self._quality_cache = None
                affected = (
                    "group", "regions", "api", "url", "secret", "threshold",
                    "group_modes", "paused", "route_bindings", "group_policies",
                    "domestic_domains", "codex_domains", "claude_domains", "muse_domains",
                    "domestic_probe_domains", "domestic_timeout_ms",
                )
                # Browsing a different card must not cancel other routes' probes
                # or detach a pending manual result from its original group.
                focus_only = (s.group != old.group and updates.keys() <= {
                    "group", "regions", "group_regions", "group_modes", "group_policies",
                } and all(
                    group_policy(old, g) == group_policy(s, g)
                    for g in old.route_bindings.values()
                    if g in old.group_policies or g != s.group
                ))
                # A confirmed manual switch only moves an existing pin. The
                # automation guard was active both before and after the write.
                repinned = False
                if confirmed_pin and updates.keys() == {"group_policies"}:
                    prior = group_policy(old, confirmed_pin)
                    pin = group_policy(s, confirmed_pin)["pinned_node"]
                    repinned = bool(prior["pinned_node"] and pin and s.group_policies == {
                        **old.group_policies, confirmed_pin: {**prior, "pinned_node": pin},
                    })
                if not focus_only and not repinned and any(getattr(old, k) != getattr(s, k) for k in affected):
                    self.invalidate()
                elif s.interval != old.interval:
                    self.next_run = time.monotonic() + s.interval
                if (old.api, old.secret) != (s.api, s.secret):
                    self._last_override_evidence = ""
                    self._reset_connection()
                elif (old.route_bindings != s.route_bindings or old.codex_domains != s.codex_domains
                      or old.claude_domains != s.claude_domains or old.muse_domains != s.muse_domains
                      or old.domestic_domains != s.domestic_domains):
                    self._last_override_evidence = ""
                    self._invalidate_evidence("分流设置已变化，请重新自查。")
                    self.update_live_route_conflicts()
                    self.quality_signature = subscription_signature(self.data, s.route_bindings)
                if (old.domestic_domains != s.domestic_domains or
                        old.domestic_probe_domains != s.domestic_probe_domains or
                        old.domestic_timeout_ms != s.domestic_timeout_ms):
                    self.domestic_health.clear()
                    self.domestic_next_due = 0
                    if self.diagnostic_report:
                        self.show_diagnostics(None)
                        self.diagnostic_title.set("测速范围或超时已变化，请重新自查。")
                for group in tuple(self.route_results):
                    if group_policy(old, group)["probe_url"] != group_policy(s, group)["probe_url"]:
                        self.route_results.pop(group)
                        self.route_next_due[group] = 0
                if not self.diagnostic_busy and not self.diagnostic_waiting:
                    self.quick_button.set_text("一键自查")
                self._refresh_mode_desc()
                self.update_pause_label()
                self.tray.update_menu()
            return True
        except (TypeError, OSError, ValueError) as exc:
            self.display(f"设置未保存：{exc}；输入已保留。", "#db4444")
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

    def _group_timing_changed(self, *_):
        if not self._loading_group_timing and hasattr(self, "group_timing_state"):
            self.group_timing_state.set(f"未保存 · 将应用于「{self.s.group or '未选择策略组'}」")

    def _refresh_group_timing(self):
        if not self.group_timing_vars:
            return
        policy = group_policy(self.s, self.s.group)
        self._loading_group_timing = True
        try:
            for key in ("interval", "threshold", "speed_delta"):
                self.group_timing_vars[key].set(str(policy[key]))
        finally:
            self._loading_group_timing = False
        self._show_timing_state()

    def _show_timing_state(self):
        policy = group_policy(self.s, self.s.group)
        if any(v.get().strip() != str(policy[k]) for k, v in self.group_timing_vars.items()):
            self._group_timing_changed()
            return
        state = "监控开启" if policy["monitor_enabled"] else "监控关闭"
        if policy["pinned_node"]:
            state += " · 节点锁定"
        elif self.s.paused and policy["auto_switch_enabled"]:
            state += " · 自动切换已暂停"
        else:
            state += " · 自动切换开启" if policy["auto_switch_enabled"] else " · 自动切换关闭"
        self.group_timing_state.set(
            f"「{self.s.group or '未选择策略组'}」每 {policy['interval']} 秒巡检 · {state}"
        )

    def save_group_timing(self, quiet=False):
        if not self.group_timing_vars or self._loading_group_timing:
            return True
        group = self.s.group
        if not group:
            if not quiet:
                self.display("请先选中一个已加载的策略组。", "#deab22")
            return quiet
        policy = group_policy(self.s, group)
        current = {key: str(policy[key]) for key in self.group_timing_vars}
        if all(var.get().strip() == current[key] for key, var in self.group_timing_vars.items()):
            if not quiet:
                self._refresh_group_timing()
            return True
        values = {}
        ranges = {"interval": (1, 86400, "巡检间隔"),
                  "threshold": (1, 120000, "超时阈值"),
                  "speed_delta": (0, 5000, "防抖差值")}
        for key, var in self.group_timing_vars.items():
            low, high, label = ranges[key]
            try:
                values[key] = int(var.get().strip())
                if not low <= values[key] <= high:
                    raise ValueError
            except ValueError:
                message = f"{label}需为 {low}–{high} 的整数；输入已保留，未覆盖原设置。"
                self.group_timing_state.set(message)
                self.display(message, "#db4444")
                return False
        policies = dict(self.s.group_policies)
        policies[group] = {**policy, **values}
        if not self.save(group_policies=policies):
            self.group_timing_state.set("保存失败 · 输入已保留，原巡检设置未改变")
            return False
        self.route_next_due[group] = time.monotonic() + values["interval"]
        self.next_run = self.earliest_due()
        self._refresh_group_timing()
        state = "监控开启" if policy["monitor_enabled"] else "监控关闭，暂不自动巡检"
        switching = "自动切换开启" if policy["auto_switch_enabled"] else "仅测速，不自动切换"
        if self.s.paused and policy["auto_switch_enabled"]:
            switching = "自动切换已全局暂停"
        message = (
            f"已保存「{group}」：每 {values['interval']} 秒巡检，阈值 {values['threshold']} ms，"
            f"防抖 {values['speed_delta']} ms；{state}，{switching}。"
        )
        self.group_timing_state.set(message)
        self.display(message, "#219b67")
        return True

    def focus_route(self, slot):
        if slot == "domestic":
            self.open_probe_selector()
            return
        self.select_page(0)
        target = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        if slot == "other":
            target = self.active_other_target() or target
        if slot == "muse" and not group_policy(self.s, target)["monitor_enabled"]:
            self.select_page(2)
            self.display("Muse 监控当前关闭，可在「流量去向」中启用。", "#deab22")
            return
        if target == "DIRECT":
            self.select_page(0)
            self.display(f"{ROUTE_SPECS[slot]['title']}当前走 DIRECT 直连。", "#219b67")
            return
        if target not in self.data:
            self.display(f"路由「{ROUTE_SPECS[slot]['title']}」绑定的「{target}」尚未加载，请刷新。", "#db4444")
            return
        if str(self.data[target].get("type", "")).lower() != "selector":
            self.select_page(0)
            self.display(
                f"「{target}」由 FlClash 自动维护；如需手动选择节点，请把其他流量改绑为可选策略组。",
                "#219b67",
            )
            return
        self.activate_group(target)

    def activate_group(self, target):
        if target != self.s.group and not self.save_group_timing(quiet=True):
            self.group.set(self.s.group)
            return
        if not route_policy_support(self.data, "google", target)[1]:
            self.group.set(self.s.group)
            self.status.set(f"未找到策略组「{target}」，请先在连接与设置页刷新节点")
            return
        saved = dict(self.s.group_regions)
        if self.s.group:
            saved[self.s.group] = list(group_policy(self.s, self.s.group)["regions"])
        policy = group_policy(self.s, target)
        regions = tuple(policy["regions"])
        if target not in self.s.group_policies and target not in saved:
            regions = initial_regions(self.data, target, policy["mode"])
        policies = dict(self.s.group_policies)
        policy["regions"] = list(regions)
        modes = dict(self.s.group_modes)
        if target in policies or target in self.s.route_bindings.values():
            policies[target] = policy
            modes[target] = policy["mode"]
        if self.save(
            group=target,
            regions=regions,
            group_regions={**saved, target: list(regions)},
            group_modes=modes,
            group_policies=policies,
        ):
            self.group.set(target)
            self.mode_seg.set(active_mode(self.s))
            self._refresh_group_timing()
            self._refresh_mode_desc()
            self.sync_focused_node()
            self.render()
            self.summary.set(f"{target} · {'状态待同步' if self.connection_stale else '当前出口已同步'}")
            self.display(f"正在查看「{target}」", "gray")
            self.next_node_sync = 0
        else:
            self.group.set(self.s.group)

    def select_mode(self, new_mode=None):
        if new_mode is None:
            new_mode = self.mode_seg.get()
        if not self.s.group:
            self.mode_seg.set(active_mode(self.s))
            return
        if new_mode not in MODES:
            self.mode_seg.set(active_mode(self.s))
            return
        policy = group_policy(self.s, self.s.group)
        chosen = tuple(policy["regions"])
        if new_mode == "稳住 IP":
            current_region = region(self.current) if self.current else "其他"
            if current_region != "其他" and (not chosen or current_region in chosen):
                chosen = (current_region,)
            else:
                chosen = chosen[:1]
        policy["mode"] = new_mode
        policy["regions"] = list(chosen)
        updates = {
            "group_modes": {**self.s.group_modes, self.s.group: new_mode},
            "group_regions": {**self.s.group_regions, self.s.group: list(chosen)},
            "group_policies": {**self.s.group_policies, self.s.group: policy},
        }
        if chosen != tuple(self.s.regions):
            updates["regions"] = chosen
        if self.save(**updates):
            self.mode_seg.set(new_mode)
            self._refresh_mode_desc()
            self.render()
        else:
            self.mode_seg.set(active_mode(self.s))

    def select_all(self, value):
        if active_mode(self.s) == "稳住 IP":
            return
        regions = tuple(self.region_keys) if value else ()
        policy = group_policy(self.s, self.s.group)
        policy["regions"] = list(regions)
        if self.save(
            regions=regions,
            group_regions={**self.s.group_regions, self.s.group: list(regions)},
            group_policies={**self.s.group_policies, self.s.group: policy},
        ):
            self.render()

    def on_chip_click(self, key):
        if active_mode(self.s) == "稳住 IP":
            policy = group_policy(self.s, self.s.group)
            policy["regions"] = [key]
            if self.save(
                regions=(key,),
                group_regions={**self.s.group_regions, self.s.group: [key]},
                group_policies={**self.s.group_policies, self.s.group: policy},
            ):
                self.render()
            return
        selected = set(self.s.regions)
        if key in selected:
            selected.discard(key)
        else:
            selected.add(key)
        regions = tuple(sorted(selected))
        policy = group_policy(self.s, self.s.group)
        policy["regions"] = list(regions)
        if self.save(
            regions=regions,
            group_regions={**self.s.group_regions, self.s.group: list(regions)},
            group_policies={**self.s.group_policies, self.s.group: policy},
        ):
            self.render()

    def render(self):
        nodes = members(self.data, self.s.group)
        policy = group_policy(self.s, self.s.group)
        route = self.route_for_group(self.s.group)
        threshold = policy["threshold"]
        keys = sorted({region(n) for n in nodes})
        is_stable = active_mode(self.s) == "稳住 IP"
        if keys != self.region_keys:
            for widget in self.chip_grid.winfo_children():
                widget.destroy()
            self.region_chips.clear()
            self.region_keys = keys
            self._region_columns = 0
            for key in keys:
                chip = FilterChip(self.chip_grid, key, command=self.on_chip_click)
                chip.apply_theme(self.palette)
                chip.set_animation_enabled(getattr(self, "animations_enabled", False))
                self.region_chips[key] = chip
        regions = candidate_regions(self.s, self.current)
        for button in self.bulk_buttons:
            if is_stable and button.winfo_manager():
                button.pack_forget()
            elif not is_stable and not button.winfo_manager():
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

        scores = {n: self.quality_for(self.s.group, n, route=route, policy=policy) for n in shown}
        if self.sort_key == "quality":
            rated = [n for n in shown if scores[n]["score"] is not None and not scores[n].get("stale")]
            ordered = sorted(rated, key=lambda n: scores[n]["score"], reverse=self.descending)
            scored = set(rated)
            shown = ordered + [n for n in shown if n not in scored]
        elif self.sort_key == "delay":
            tested = [n for n in shown if self.values.get(n) is not None]
            pending = [n for n in shown if self.values.get(n) is None]
            shown = sorted(tested, key=self.values.get, reverse=self.descending) + pending
        else:
            key_fn = region if self.sort_key == "region" else str.casefold
            shown.sort(key=key_fn, reverse=self.descending)

        self.stats.set(f"组内 {len(nodes)} · 候选 {len(pool)} · 显示 {len(shown)}")

        card_items = []
        for n in shown:
            delay = self.values.get(n)
            label = metric(delay) if delay else ("超时" if n in self.values else "待测")
            color_key = latency_color(self.values, n, threshold)
            is_active = n == self.current
            state = ("当前" if n in pool_set else "当前 · 池外") if is_active else ""
            if is_active and self.connection_stale:
                state = "上次节点"
                is_active = False
            quality = scores[n]
            quality_text = (
                f"n{quality['count']}" if quality["score"] is None and quality["count"]
                else "" if quality["score"] is None else f"{quality['grade']}{quality['score']}"
            )
            quality_label = (
                quality["label"] if quality["score"] is None
                else f"{quality['label']} {quality['score']}"
            )
            if quality.get("stale"):
                quality_text, quality_label = "过期", "数据过期"
            card_items.append((n, region(n), label, color_key, state, is_active,
                               quality_text, quality_label))

        context = (self.s.group, self.quality_signature)
        if context != getattr(self, "_node_context", None):
            self._node_context = context
            self._table_menu_node = None
            self.table.selection_remove(self.table.selection())
            self.table.focus("")
        if self.s.view_mode == "cards":
            self.card_grid.set_items(card_items, context=context)
        else:
            self.update_node_table(card_items)
        self.update_route_cards()

    def update_node_table(self, items):
        old_rows = self._table_rows
        new_rows = {item[0]: item[1:] for item in items}
        removed = old_rows.keys() - new_rows.keys()
        if removed:
            self.table.delete(*removed)
        for name, row in new_rows.items():
            if row == old_rows.get(name):
                continue
            area, delay, color, state, active, quality_text, quality_label = row
            values = (name, area, quality_label, delay, state)
            tags = (color, "active") if active else (color,)
            if name in old_rows:
                self.table.item(name, values=values, tags=tags)
            else:
                self.table.insert("", "end", iid=name, values=values, tags=tags)
        if tuple(old_rows) != tuple(new_rows):
            self.table.set_children("", *new_rows)
        self._table_rows = new_rows

    def wrap_regions(self, width=None):
        widgets = [self.region_chips[k] for k in self.region_keys if k in self.region_chips]
        if not widgets:
            return
        if width is None:
            width = self.chip_grid.winfo_width()
        if width <= 10:
            width = 680
        max_w = max(w.winfo_reqwidth() + 8 for w in widgets)
        columns = max(1, width // max(60, max_w))
        if columns == self._region_columns:
            return
        self._region_columns = columns
        for i, widget in enumerate(widgets):
            widget.grid(row=i // columns, column=i % columns, sticky="w", padx=(0, 6), pady=(0, 5))

    def _schedule_wrap_regions(self, event):
        self._pending_region_width = int(event.width)
        if self._region_wrap_job is not None:
            self.root.after_cancel(self._region_wrap_job)
        self._region_wrap_job = self.root.after(80, self._apply_wrap_regions)

    def _apply_wrap_regions(self):
        self._region_wrap_job = None
        self.wrap_regions(self._pending_region_width)

    def sort(self, key):
        self.descending = not self.descending if self.sort_key == key else key == "quality"
        self.sort_key = key
        arrow = " ↓" if self.descending else " ↑"
        labels = {"delay": "延迟", "quality": "质量", "name": "名称", "region": "地区"}
        for k, btn in self.sort_seg._buttons.items():
            btn.configure(text=labels[k] + (arrow if k == key else ""))
        self.table.heading("quality", text="质量" + (arrow if key == "quality" else ""))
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
        if self.override_cancel is not None or self.runtime_busy:
            self.display("FlClash 正在应用设置，完成后即可切换节点。", "gray")
            return
        if not node or node not in members(self.data, self.s.group):
            self.display("节点不在当前组可切换列表内，请刷新后重选。", "#deab22")
            return
        if self.config_read_failed or self.egress_busy or self.diagnostic_repairing or self.diagnostic_busy:
            self.display("请先恢复监控配置。" if self.config_read_failed else "正在核对出口，完成后即可手动切换。", "#deab22")
            return
        self.display(f"正在切换「{self.s.group}」到 {node}…", "gray")
        if self.busy and self.last_launch_kind in ("multi", "measure", "quality", "sync", "refresh", "manual"):
            # Obsolete reads can finish in the background. A stale done event must
            # not release the new worker. Writes still share the same lock.
            self.invalidate()
            self.busy = False
            self.pending = None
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

    def launch_multi(self, probe_all=True, groups=None, *, allow_switch=True):
        if self.config_read_failed:
            self.display("配置读取失败，请先从备份恢复。", "#db4444")
            return
        if self.override_cancel is not None:
            return
        if self.diagnostic_busy or self.diagnostic_repairing or self.egress_busy or self.runtime_busy:
            if not allow_switch:
                self.display("当前操作正在核对网络状态，请稍后再测速。", "#deab22")
            return
        if self.busy:
            if not allow_switch and (not self.pending or self.pending[0] == "measure"):
                self.pending = ("measure", None, self.generation)
                self.display("已排队，当前操作完成后仅测速。", "gray")
            return
        requested_groups = None if groups is None else tuple(groups)
        domestic_due = not allow_switch or time.monotonic() >= self.domestic_next_due
        self.busy = True
        self.active_worker_generation = self.generation
        self.last_launch_kind = "multi" if allow_switch else "measure"
        s, generation = self.s, self.generation
        token = self.cancel
        coordinator = self.probe_coordinator if allow_switch else ProbeCoordinator()

        def valid():
            return not token.is_set()

        def worker():
            def emit(kind, *args):
                self.events.put((kind, generation, *args))
            try:
                api = Controller(s)
                data = api.proxies()
                available = self.managed_group_names(data, s, include_unmonitored=not allow_switch)
                focused_slot = next((k for k, g in s.route_bindings.items() if g == s.group), "")
                if (not allow_switch and route_policy_support(data, "google", s.group)[1]
                        and not route_cooldown_remaining(s, focused_slot)):
                    available = tuple(dict.fromkeys((*available, s.group)))
                selected = available if requested_groups is None else tuple(
                    group for group in requested_groups if group in available
                )
                results = check_groups(
                    s, selected, data, valid,
                    lambda message: emit("progress", message),
                    probe_all=probe_all,
                    coordinator=coordinator,
                    max_workers=min(4, max(1, len(selected))),
                    allow_switch=allow_switch, before_switch=verify_switch_route, write_lock=self.switch_lock,
                )
                if not valid():
                    return
                data, snapshot_error = reconcile_group_snapshot(data, results, api.proxies)
                for group, result in results.items():
                    if result.error:
                        emit("audit", group, result.error, None)
                    elif result.switch:
                        emit("audit", group, result.switch.reason, result.switch)
                emit("multi_result", data, results, snapshot_error, allow_switch)
                if valid() and domestic_due and s.domestic_probe_domains:
                    health_domains = domestic_probe_targets(s)
                    emit("domestic_result", probe_domains(api, health_domains, timeout_ms=s.domestic_timeout_ms))
            except Exception as exc:
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret, "•••")
                emit("audit", s.group, error, None)
                emit("error", error)
            finally:
                emit("done")

        threading.Thread(target=worker, daemon=True).start()

    def launch(self, mode, node=None):
        if self.override_cancel is not None:
            return
        if self.busy:
            if mode in ("refresh", "sync") and self.pending and self.pending[0] == "manual":
                return
            self.pending = (mode, node, self.generation)
            return
        self.busy = True
        self.active_worker_generation = self.generation
        self.last_launch_kind = mode
        previous_delays = self.values.copy() if mode == "manual" else {}
        clicked = getattr(self, "data", {}).get(node) if mode == "manual" else None
        s, generation = self.s, self.generation
        token = self.cancel

        def valid():
            return not token.is_set()

        def worker():
            def emit(kind, *args):
                self.events.put((kind, generation, *args))
            try:
                if mode == "auto_bind":
                    try:
                        address, secret, source = discover_controller()
                        data = Controller(replace(s, api=address, secret=secret)).proxies()
                    except Exception:
                        emit("auto_bind_failed")
                    else:
                        emit("auto_bound", address, secret, source, data, node)
                    return
                api = Controller(s)
                data = api.proxies()
                if mode == "sync":
                    emit("node_snapshot", data)
                    return
                group = data.get(s.group, {})
                current = group.get("now", "")
                note = ""
                switch = None
                if group.get("type", "").lower() != "selector":
                    note = f"策略组「{s.group}」不可用" if s.group else "请选择监控策略组"
                elif mode == "refresh":
                    note = "连接成功，节点已刷新"
                elif mode == "manual":
                    if node not in members(data, s.group):
                        emit("result", data, None, "节点列表已变化，请重新选择。", False, s.group)
                        return
                    if not valid():
                        return
                    with getattr(self, "switch_lock", nullcontext()):
                        if not valid():
                            return
                        # A cancelled automatic write may have finished after our first read.
                        data = api.proxies()
                        current = data.get(s.group, {}).get("now", "")
                        if (data.get(s.group, {}).get("type", "").lower() != "selector"
                                or node not in members(data, s.group) or not valid()
                                or (clicked and node_fingerprint(clicked) != node_fingerprint(data[node]))):
                            emit("result", data, None, "节点列表已变化，请重新选择。", False, s.group)
                            return
                        if current != node:
                            try:
                                api.switch(node)
                            except Exception:
                                emit("audit", s.group, "未确认手动切换请求", None)
                    if current != node:
                        data, confirmed = confirm_manual_selection(api, s.group, node, data)
                        if confirmed:
                            switch = SwitchInfo(current, node, previous_delays.get(current),
                                                previous_delays.get(node), "手动切换")
                        else:
                            emit("audit", s.group, "切换后未能确认目标节点", None)
                            emit("result", data, None, "切换请求已发送，暂未确认，正在重新读取。", False, s.group)
                            return
                    else:
                        note = f"FlClash 当前已使用 {node}"
                if switch:
                    emit("audit", s.group, switch.reason, switch)
                elif s.group and not group:
                    emit("audit", s.group, note, None)
                emit("result", data, switch, note, True, s.group)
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

    def sync_focused_node(self):
        result = self.route_results.get(self.s.group)
        self.current = self.data.get(self.s.group, {}).get("now", "") or ""
        self.values = dict(result.values) if result and not self.connection_stale else {}
        delay = self.values.get(self.current)
        self.hero_node_var.set(self.current or "未选择节点")
        self.hero_delay_var.set("超时" if self.current in self.values and delay is None else metric(delay))

    def apply_node_snapshot(self, data, results=None, *, quiet=False):
        old = self.data
        changed = (self.connection_stale or old.keys() != data.keys() or any(
            any(item.get(key) != old[name].get(key) for key in ("type", "now", "all"))
            for name, item in data.items()
        ))
        self.data = data
        signature = subscription_signature(data, self.s.route_bindings)
        if signature != self.quality_signature:
            changed = True
            if self.quality_signature:
                self.route_results.clear()
                self.route_next_due.clear()
                self.quality_last_full_scan = None
                self.quality_progress = {"completed": 0, "total": 0, "current": ""}
                self.quality_skip_count = 0
                self._quality_retry = None
                self.quality_next_due = min(self.quality_next_due, time.monotonic() + 120)
            self.quality_signature = signature
            if data:
                self.prune_quality_history(data)
            self.probe_coordinator = ProbeCoordinator()
        if changed:
            self._observe_evidence()
        self.connection_stale = False
        self.monitor_retry_at = 0
        self.next_node_sync = time.monotonic() + (25 if self.root.state() in ("withdrawn", "iconic") else 5)
        self.route_results = reconcile_group_measurements(data, self.route_results, results or {})
        if changed or not quiet:
            self.group["values"] = route_group_options(data, "google")
            self.sync_focused_node()
            self.render()
            if self.active_page == 2:
                self.refresh_route_settings()
        return changed

    def accept(self, event):
        kind, generation, *args = event
        if kind == "done":
            if getattr(self, "active_worker_generation", None) not in (None, generation):
                return
            self.active_worker_generation = None
            self.busy = False
            self.next_run = self.earliest_due()
            if generation != self.generation:
                self.next_node_sync = 0
            if self.last_launch_kind == "quality":
                self.update_route_cards()
            if self.pending:
                mode, node, old = self.pending
                self.pending = None
                if old == self.generation:
                    if mode == "measure":
                        self.launch_multi(allow_switch=False)
                    else:
                        self.launch(mode, node)
                elif mode == "auto_bind":
                    self.quick_button.configure(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            if not self.busy and self.diagnostic_waiting and self.override_cancel is None:
                self.start_diagnostics(after_repair=self.diagnostic_repairing)
            return
        if generation != self.generation:
            if kind in ("auto_bound", "auto_bind_failed"):
                self.quick_button.configure(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            return
        if kind == "audit":
            self.record(*args)
            return
        if kind == "error":
            self.monitor_retry_at = time.monotonic() + 15
            self.connection_stale = True
            self._invalidate_evidence("连接中断，请重新连接后自查。")
            self.route_results.clear()
            self.sync_focused_node()
            self.hero_node_var.set(self.current or "连接失败")
            self.hero_delay_var.set("—")
            self.summary.set(f"{self.s.group or '未选择策略组'} · 控制器未连通")
            self.rail_state_var.set("连接失败")
            self.render()
            self.display(f"控制器请求失败 | {args[0]}", "gray")
        elif kind == "progress":
            self.rail_state_var.set(args[0])
            self.display(args[0], "#db4444")
        elif kind == "domestic_result":
            self.domestic_health = dict(args[0])
            self.domestic_next_due = time.monotonic() + 300
            self.update_route_cards()
        elif kind == "node_snapshot":
            if self.apply_node_snapshot(args[0], quiet=True):
                self.rail_state_var.set("策略组已同步")
                self.summary.set(f"{self.s.group or '未选择策略组'} · 当前出口已同步")
                self.display(f"{self.s.group or 'FlClash'} · {self.current or '策略组已刷新'}", "#219b67")
        elif kind == "multi_result":
            data, results = args[:2]
            snapshot_error = args[2] if len(args) > 2 else ""
            scheduled = args[3] if len(args) > 3 else True
            for group, result in results.items():
                self.record_quality_values(group, result.values)
            self.apply_node_snapshot(data, results)
            now = time.monotonic()
            for group, result in results.items():
                if scheduled or result.retry_after:
                    policy = group_policy(self.s, group)
                    delay = policy["interval"] if not result.error else max(15, policy["interval"])
                    self.route_next_due[group] = now + max(delay, result.retry_after)
            if snapshot_error:
                self.next_node_sync = now + 1
            self.next_run = self.earliest_due()
            failures = [result for result in results.values() if result.error]
            switches = [result.switch for result in results.values() if result.switch]
            state = "已暂停切换" if self.s.paused else "多组监控中"
            if not scheduled:
                state = "仅测速完成"
            self.rail_state_var.set("同步降级" if snapshot_error else ("部分异常" if failures else state))
            self.summary.set(
                f"{len(results)} 路独立巡检 · {len(switches)} 次切换 · "
                f"{len(failures)} 个异常" if results else "暂无托管策略组"
            )
            color = "#db4444" if failures else ("#deab22" if snapshot_error else "#219b67")
            summary = (f"巡检完成 · {len(results)} 组 · {len(switches)} 次切换"
                       if scheduled else f"仅测速完成 · {len(results)} 组")
            if not scheduled and any(self.s.route_bindings.get(slot) in results for slot in RELIABILITY_ROUTES):
                summary += " · Claude/Muse 仅测当前节点"
            self.display(
                summary
                + (f" · {len(failures)} 组异常，请查看日志" if failures else "")
                + (f" · {snapshot_error}" if snapshot_error else ""),
                color,
            )
            if switches and self.s.notify:
                first = switches[0]
                self.tray.notify(
                    f"{first.old} → {first.new}",
                    "FlClash 已完成独立策略组自动切换",
                )
        elif kind == "auto_bind_failed":
            self.quick_button.configure(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            self.select_page(3)
            self.show_diagnostics(error_report(
                "未能自动连接。请确认 FlClash 已启动，或在设置中手动测试控制器。", "settings"))
        elif kind == "auto_bound":
            address, secret, source, data, diagnose = args
            self.quick_button.configure(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            if self.save(api=address, secret=secret):
                self.fields["api"].set(address)
                self.fields["secret"].set(secret)
                if self.form_timer:
                    self.root.after_cancel(self.form_timer)
                    self.form_timer = None
                self.dirty = False
                self.bind_source = source
                self.accept(("bind_result", self.generation, data))
                if diagnose:
                    self.start_diagnostics()
        elif kind == "bind_result":
            data = args[0]
            setup_dual = len(args) > 1 and args[1]
            self.apply_node_snapshot(data)
            selectors = route_group_options(data, "google")
            self.group["values"] = selectors
            source = self.bind_source or "本地 FlClash"
            if not self.ensure_route_policies(selectors):
                self.refresh_route_settings()
                return
            self.refresh_route_settings()
            self.route_next_due = {
                group: 0 for group in self.managed_group_names(data)
            }
            self.next_run = 0
            if not selectors:
                self.current = ""
                self.values.clear()
                self.render()
                self.display(f"已从 {source} 连接控制器，但未找到可用策略组，请先在 FlClash 加载订阅", "gray")
                return
            chosen = self.s.group
            dual_groups = tuple(
                self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
                for slot in ("google", "codex", "claude", "muse")
            )
            if setup_dual and chosen not in dual_groups:
                chosen = dual_groups[0]
            if chosen not in selectors:
                for preferred in ("Antigravity 出站", "Codex 出站", "Claude 出站", "Muse 出站"):
                    if preferred in selectors:
                        chosen = preferred
                        break
                else:
                    chosen = selectors[0]
            saved_regions = dict(self.s.group_regions)
            policy = group_policy(self.s, chosen)
            regions = (
                tuple(self.s.regions) if chosen == self.s.group
                else tuple(policy["regions"]) if chosen in self.s.group_policies
                else tuple(saved_regions.get(chosen, ()))
            )
            if not regions and chosen not in saved_regions and chosen not in self.s.group_policies:
                regions = initial_regions(data, chosen, policy["mode"])
            policy["regions"] = list(regions)
            policies = {**self.s.group_policies, chosen: policy}
            changed_cfg = chosen != self.s.group or regions != tuple(self.s.regions)
            if changed_cfg:
                saved_regions[chosen] = list(regions)
                if not self.save(
                    group=chosen, regions=regions, group_regions=saved_regions,
                    group_modes={**self.s.group_modes, chosen: policy["mode"]},
                    group_policies=policies,
                ):
                    self.group.set(self.s.group)
                    return
            self.group.set(chosen)
            self.mode_seg.set(active_mode(self.s))
            self._refresh_group_timing()
            self._refresh_mode_desc()
            self.sync_focused_node()
            self.render()
            self.refresh_runtime(manual=False)
            if setup_dual or all(group in selectors for group in dual_groups):
                self.select_page(0)
                self.display(
                    f"已核验六路分流，正在监控「{chosen}」…" if setup_dual else f"已从 {source} 绑定「{chosen}」，正在测速…",
                    "#219b67",
                )
            else:
                self.display(
                    f"已从 {source} 绑定并选中「{chosen}」；如未应用六路规则，请点击「应用六路分流」",
                    "#219b67",
                )
        elif kind == "result":
            data, switch, note, confirmed, *context = args
            origin = context[0] if context else self.s.group
            self.apply_node_snapshot(data)
            selected = data.get(origin, {}).get("now", "")
            pin_failed = False
            if confirmed and switch and self.last_launch_kind == "manual":
                policy = group_policy(self.s, origin)
                if policy["pinned_node"] and selected:
                    policy["pinned_node"] = selected
                    pin_failed = not self.save(confirmed_pin=origin,
                                               group_policies={**self.s.group_policies, origin: policy})
                    self.update_route_cards()
                    if self.active_page == 2:
                        self.refresh_route_settings()
            if not confirmed:
                self.next_node_sync = time.monotonic() + 0.8
            delay = self.hero_delay_var.get()
            state = "待回读" if not confirmed else ("已暂停切换" if self.s.paused else "已同步")
            self.rail_state_var.set(state)
            areas = "、".join(candidate_regions(self.s, self.current)) or "未选择"
            self.summary.set(f"{self.s.group or '未选择策略组'} · {active_mode(self.s)} · {state} · 候选：{areas}")
            color = "#deab22" if not confirmed else latency_color(
                self.values, self.current, group_policy(self.s, self.s.group)["threshold"])
            if switch:
                suffix = f" · {delay}" if origin == self.s.group else ""
                note = f"已切换「{origin}」到 {selected}{suffix}"
                if pin_failed:
                    note += "。锁定记录保存失败，请核对设置。"
                    color = "#deab22"
            self.display(note or f"{self.s.group or '未选择策略组'} · {self.current or '未知节点'} · {delay} | {active_mode(self.s)} · {state}", color)
            if not note:
                self.tray.title = f"{self.tray.title} | 候选：{areas}"[:120]
            if switch and self.s.notify:
                self.tray.notify(selected, f"FlClash 已切换「{origin}」")
        elif kind == "quality_changed":
            self.apply_node_snapshot(args[0])
            self._quality_retry = None
            self.quality_pending = True
            self.quality_next_due = time.monotonic() + 15
            self.display("订阅节点已变化，本批结果已丢弃，15 秒后重新评估。", "#deab22")
        elif kind == "quality_result":
            self._accept_quality_batch(*args)

    def _accept_quality_batch(self, signature, results, completed, total, url, error, plan, retry=0, previous=()):
        if signature != self.quality_signature:
            self.quality_next_due = time.monotonic() + 15
            self._quality_retry = None
            return
        finished = set(previous)
        for (route, node), result in results.items():
            if result.status not in ("success", "timeout", "failed"):
                if not error:
                    self.quality_skip_count += 1
                continue
            self.quality_store.record(
                route, self.data.get(node, {}).get("provider-name", ""), node, result.url,
                result, signature, node_fingerprint(self.data.get(node, {})), source="full",
            )
            finished.add(node)
        if results:
            self.schedule_quality_save()
            self._quality_cache = None
        self._quality_retry = ((signature, plan), completed, tuple(sorted(finished)) if error else ())
        self.quality_progress = {"completed": completed, "total": total, "current": url}
        if error:
            self.quality_pending = True
            now = time.monotonic()
            self._quality_blocked_until = now + max(0, retry)
            self.quality_next_due = now + max(120, retry)
            saved = f"本批已保留 {len(finished)} 个节点的样本，" if finished else ""
            self.display(f"质量评估暂停，{saved}{math.ceil(max(120, retry))} 秒后续测。{error}", "#db4444")
        elif completed >= total:
            self._quality_retry = None
            self.quality_last_full_scan = datetime.now()
            self.quality_pending = False
            interval = 3600 if self.root.state() in ("withdrawn", "iconic") else 1800
            self.quality_next_due = time.monotonic() + interval
            skipped = self.quality_skip_count
            self.display(f"质量评估完成，{skipped} 项未取得有效样本，已跳过。" if skipped else
                         "质量评估完成，仅更新评分，未切换节点。", "#deab22" if skipped else "#219b67")
        self.render()

    def tick(self):
        """Keep the pump alive even if one event fails or an upgrade is declined."""
        try:
            for _ in range(64):
                try:
                    event = self.events.get_nowait()
                except queue.Empty:
                    break
                self._handle_event(event)
                if self.closing:
                    return
            self._schedule_background()
        except Exception as exc:
            # Report the exception class only. Request URLs and profile content
            # must never be echoed into the UI or the exportable log.
            self.monitor_retry_at = time.monotonic() + 15
            message = f"本次操作未完成（{type(exc).__name__}），请运行一键自查。"
            self.record("监控器", message)
            self.display(message, "#db4444")
        finally:
            if not self.closing:
                self.root.after(180, self.tick)

    def _handle_event(self, event):
        if event[0] == "diagnostics_done":
            _, generation, revision, report = event
            self.diagnostic_busy = False
            retry_repair = self.diagnostic_repairing and (
                generation != self.generation or revision != self.runtime_revision
            )
            self.diagnostic_repairing = False
            self._set_diagnostic_selection_enabled(True)
            self.runtime_next_due = 0
            if retry_repair:
                self.start_diagnostics()
                return
            self.quick_button.configure(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            if (generation != self.generation or revision != self.runtime_revision or
                    getattr(self, "_diagnostic_revision", self.evidence_revision) != self.evidence_revision):
                report = error_report("检测期间配置或节点发生变化，请重新自查。")
            if report.evidence:
                if self.leak_fingerprint and report.evidence != self.leak_fingerprint:
                    self._invalidate_evidence("自查已读取新的节点或规则。")
                self.leak_fingerprint = report.evidence
            self.show_diagnostics(report)
        elif event[0] == "override_written":
            self._last_override_evidence = event[1]
        elif event[0] == "override_progress":
            self.display(event[1], "gray")
        elif event[0] == "egress_result":
            self._finish_egress(*event[1:])
        elif event[0] in ("override_done", "override_error"):
            self.override_cancel = None
            self.setup_button.configure(text="应用六路分流")
            self.restore_button.configure(state="normal")
            if event[0] == "override_error":
                self.pending_applied_domestic_domains = None
                self.pending_domestic_rules_verified = False
                self.runtime_next_due = self.next_node_sync = 0
                self._invalidate_evidence("覆写未完成，等待重新读取配置。")
                if self.diagnostic_repairing:
                    self.diagnostic_repairing = False
                    self.diagnostic_waiting = False
                    self._set_diagnostic_selection_enabled(True)
                    self.show_diagnostics(error_report("一键修复未完成：" + event[1], "settings"))
                self.display(event[1], "#db4444")
                messagebox.showwarning("六路分流设置未完成", event[1], parent=self.root)
            elif event[1] is None:
                self.diagnostic_repairing = False
                self.diagnostic_waiting = False
                self._set_diagnostic_selection_enabled(True)
                if (len(event) > 3 and event[3] and self.pending_applied_domestic_domains == ()
                        and not self.pending_domestic_rules_verified):
                    self.save(domestic_rules_verified=False, applied_domestic_domains=())
                self.pending_applied_domestic_domains = None
                self.pending_domestic_rules_verified = False
                self.runtime_next_due = self.next_node_sync = 0
                self._invalidate_evidence("覆写状态已变化，请重新自查。")
                self.display(event[2], "gray")
                messagebox.showinfo("FlClash 六路分流", event[2], parent=self.root)
            else:
                api, secret, data = event[1]
                changes = {"api": api, "secret": secret}
                if self.pending_applied_domestic_domains is not None:
                    changes["applied_domestic_domains"] = self.pending_applied_domestic_domains
                    changes["domestic_rules_verified"] = bool(self.pending_domestic_rules_verified
                                                               and len(event) >= 4 and event[3])
                self.pending_applied_domestic_domains = None
                self.pending_domestic_rules_verified = False
                if not self.save(**changes):
                    self.diagnostic_waiting = self.diagnostic_repairing = False
                    self._set_diagnostic_selection_enabled(True)
                    self.show_diagnostics(error_report("分流已应用，但本地配置未保存。请核对设置后自查。", "settings"))
                    return
                self._loading_form = True
                try:
                    self.fields["api"].set(api)
                    self.fields["secret"].set(secret)
                    self.reveal.set(False)
                    self.secret_entry.configure(show="●")
                    self.reveal_btn.set_text("显示")
                finally:
                    self._loading_form = False
                self.accept(("bind_result", self.generation, data, True))
                if self.diagnostic_waiting and not self.busy:
                    self.start_diagnostics(after_repair=self.diagnostic_repairing)
                bindings = self.s.route_bindings
                messagebox.showinfo(
                    "六路分流配置完成",
                    "专用策略组、端口和六路分流规则已核验。\n\n"
                    "FlClash 已切换到规则模式。\n"
                    f"Google/Antigravity：127.0.0.1:17890 → {bindings.get('google')}\n"
                    f"Codex：127.0.0.1:17891 → {bindings.get('codex')}\n"
                    f"Claude：127.0.0.1:17892 → {bindings.get('claude')}\n"
                    f"Muse：127.0.0.1:17893 → {bindings.get('muse')}\n"
                    "国产模型：DIRECT\n"
                    f"其他流量：{bindings.get('other')}",
                    parent=self.root,
                )
        elif event[0] == "runtime_loaded":
            _, generation, revision, manual, data, proxy, rules, err = event
            self.runtime_loading = False
            if generation != self.generation or revision != self.runtime_revision:
                self.runtime_next_due = 0
                return
            if err:
                self._invalidate_evidence("运行状态读取失败，请重新自查。")
                self.runtime, self.live_rules, self.live_other_target = {}, None, ""
                self.runtime_mode_seg.set("")
                self.tun.set(False)
                self.update_live_route_conflicts()
                self.update_route_cards()
                self.runtime_status_var.set(f"运行状态读取失败：{err}")
                if manual:
                    self.display(f"读取 FlClash 运行状态失败：{err}", "#db4444")
            else:
                previous_state = (self.runtime.get("mode"), self.active_other_target(), self.route_conflicts)
                self.live_rules = rules
                self.live_other_target = match_target(rules) if rules is not None else ""
                self.apply_runtime(data, proxy)
                self._observe_evidence()
                self.update_live_route_conflicts()
                if (previous_state != (self.runtime.get("mode"), self.active_other_target(), self.route_conflicts)
                        and self.busy and self.last_launch_kind == "multi"
                        and not (self.pending and self.pending[0] == "manual")):
                    self.invalidate()
                self.update_route_cards()
                if self.active_page == 2:
                    self.refresh_route_settings()
                if manual:
                    self.display("FlClash 运行状态已刷新", "#219b67")
        elif event[0] == "runtime_changed":
            _, generation, revision, data, message, err = event
            self.runtime_busy = False
            if generation != self.generation or revision != self.runtime_revision:
                self.runtime_next_due = 0
                return
            if err:
                proxy = read_windows_proxy_state()
                if self.runtime:
                    self.apply_runtime(self.runtime, proxy)
                else:
                    self.tun.set(False)
                    self.runtime_mode_seg.set("")
                self.runtime_next_due = 0
                self._invalidate_evidence("运行配置回读失败，请重新核对。")
                self.runtime_status_var.set("运行设置待核验 · 正在重新读取，开关暂显示上次状态")
                self.display(f"运行设置未确认，正在重新读取。{err}", "#db4444")
                self.refresh_runtime(manual=False)
            else:
                self.live_rules = None
                self.live_other_target = ""
                self.apply_runtime(data, read_windows_proxy_state())
                self._observe_evidence()
                self.update_live_route_conflicts()
                self.update_route_cards()
                self.runtime_next_due = 0
                self.refresh_runtime(manual=False)
                self.display(message, "#219b67")
        elif event[0] == "update_checked":
            _, manual, info, err, *origin = event
            self.updating = False
            self.update_btn.configure(state="normal")
            if origin and origin[0] != self.s.update_repo.strip():
                self.display("仓库设置已变化，已忽略之前的检查结果。请重新检查更新。", "#deab22")
                return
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
                if not (info.download_url and info.digest):
                    question = "没有适合当前版本且可校验的更新文件，是否打开发布页？"
                elif not getattr(sys, "frozen", False):
                    question = "当前为源码模式，是否仅下载并校验新版本？"
                else:
                    channel = "安装版" if info.is_installer else "便携版"
                    question = f"是否下载并校验{channel}更新？完成后会重启监控器，保留已有配置。"
                ok = messagebox.askyesno(
                    "发现新版本",
                    f"检测到新版本 {info.tag}（当前 v{APP_VERSION}）\n\n更新内容：\n{notes}\n\n"
                    + question,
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
                    self.open_releases()
            else:
                self.apply_upgrade(info, path_str)
                return
        elif event[0] != "action":
            self.accept(event)
        elif event[1] == "show":
            self.root.deiconify()
            self.root.lift()
            self.next_node_sync = 0
        elif event[1] == "exit":
            self.exit_app()
            return
        elif event[1] == "pause":
            self.toggle_pause()
        elif event[1] == "update":
            self.check_updates(manual=True)
        elif event[1] == "diagnostics":
            self.quick_action()
        else:
            self.launch_multi(allow_switch=False)

    def _schedule_background(self):
        now = time.monotonic()
        connected = (not self.config_read_failed and not self.egress_busy
                     and not self.diagnostic_repairing and CONFIG.exists())
        if (connected and self.override_cancel is None and not self.busy
                and not self.runtime_busy and not self.diagnostic_busy
                and now >= max(self.quality_next_due, self.monitor_retry_at, self._quality_blocked_until)):
            self.launch_quality_evaluation()
        if (connected and not self.runtime_busy and self.override_cancel is None
                and now >= self.runtime_next_due and not self.diagnostic_busy):
            self.refresh_runtime()
        if (connected and self.override_cancel is None and not self.busy and not self.runtime_busy
                and not self.diagnostic_busy and now >= self.monitor_retry_at):
            due = self.due_groups()
            domestic_due = (
                now >= self.domestic_next_due and bool(domestic_probe_targets(self.s))
            )
            if due or domestic_due:
                self.launch_multi(probe_all=False, groups=due)
            elif now >= self.next_node_sync:
                self.launch("sync")
        second = int(now)
        if second != self._last_clock_second:
            self._last_clock_second = second
            remaining = tuple(math.ceil(route_cooldown_remaining(self.s, slot)) for slot in RELIABILITY_ROUTES)
            if remaining != self._last_clock_state:
                self._last_clock_state = remaining
                self.update_route_cards()
            self.next_run = self.earliest_due()
            self._refresh_countdown(now)

    def _refresh_countdown(self, now):
        group = self.s.group
        slot = self.route_for_group(group)
        policy = group_policy(self.s, group)
        remaining = math.ceil(route_cooldown_remaining(self.s, slot))
        if self.config_read_failed:
            label = "配置待恢复"
        elif self.override_cancel is not None:
            label = "六路分流设置中"
        elif self.runtime_busy:
            label = "应用运行配置"
        elif self.diagnostic_busy or self.diagnostic_repairing:
            label = "正在自查"
        elif self.egress_busy:
            label = "正在检查出口"
        elif self.busy:
            label = {"quality": "只读评估中", "manual": "正在手动切换", "sync": "同步组状态",
                     "refresh": "刷新节点", "auto_bind": "正在连接"}.get(self.last_launch_kind, "正在测速")
        elif not group:
            label = "请选择策略组" if self.data else "待绑定"
        elif self.connection_stale:
            label = "连接待恢复"
        elif self.runtime.get("mode") in ("global", "direct"):
            label = "独立分流暂停"
        elif not policy["monitor_enabled"] or group not in self.s.route_bindings.values():
            label = f"{group} · 监控关闭"
        elif remaining:
            label = f"{group} · 暂停探测 {remaining} 秒"
        elif slot in self.route_conflicts:
            label = f"{group} · 绑定待应用"
        elif group not in self.data:
            label = f"{group} · 等待加载"
        else:
            due = self.route_next_due.get(group, 0)
            state = "仅监控"
            if policy["pinned_node"]:
                state = "节点锁定"
            elif self.s.paused:
                state = "自动已暂停"
            elif policy["auto_switch_enabled"]:
                finding = self.route_evidence.get(slot)
                state = "自动执行" if finding and finding.level == "ok" else "规则待核验"
            seconds = max(0, math.ceil(due - now))
            when = f"{seconds} 秒后测速" if seconds else "即将测速"
            label = f"{group} · {when} · {state}"
        if self.countdown.get() != label:
            self.countdown.set(label)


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
        root.monitor_app = App(root)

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

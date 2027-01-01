import ctypes
from contextlib import nullcontext, suppress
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
from functools import lru_cache, partial
from itertools import count
import sys
import time
import threading
from threading import current_thread as _current_thread, main_thread as _main_thread
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, filedialog

import pystray
from PIL import ImageTk
from app_rules import AppRuleError
from app_routes import inspect_live, read_state
from app_routes_ui import AppRoutesPane
from classic_multisub import ClassicMultiSubState, HydrationGuard, hydration_status, mount_warning, retry_hydration
from config_store import (
    ConfigConflictError, config_revision, read_config_snapshot,
    decode_config, export_settings, install_backup, restore_candidate, write_config_json, write_user_export,
)
from diagnostics import (
    SERVICE_SLOTS,
    LEVELS, NETWORK_CODES, Finding, RepairComparison, diagnostic_next_action, diagnostic_repair_plan, error_report, first_pool_readings, match_target, minimax_gap_finding,
    diagnostic_export_payload, diagnostic_share_summary, redact_text, require_current_evidence,
    route_rule_findings, run_diagnostics,
)
from file_ops import replace_staged, retry_if_busy
from github_cli import AccountState
from flclash_setup import (
    SCRIPT_NAME, ClientExited, SetupError, SelectionRestore, capture_selections, change_override, check_current_profile, current_selection_choices,
    find_executable, find_root, offline_lock, pending_legacy_upgrade, remember_current_selections, selection_origin,
    current_profile_id, require_other_group, selection_feedback, start_flclash, stop_flclash,
    wait_reconnect, wait_verify,
)
from monitor import (
    APP_VERSION, AUTO_GROUP_TYPES, CORE_MODE_LABELS, CORE_MODES, MODES, MODE_LABELS, ROUTE_ORDER, ROUTE_SPECS,
    RELIABILITY_ROUTES, COOLDOWN_KIND_LABELS, runtime_node_identity,
    DEFAULT_DOMESTIC_DOMAINS, DOMESTIC_PROVIDERS, ProbeCoordinator, ProbeUnavailable, Settings, controller_backoff,
    DOMESTIC_DEFAULTS_VERSION, DOMESTIC_HEALTH_DOMAINS,
    SwitchInfo, active_mode, candidate_pool, check_github_update, check_groups, checked_group_results,
    direct_member, pool_state, startup_region,
    Controller, core_mode, detect_system_theme, discover_controller, download_update, effective_group_chain, github_account, group_policy,
    confirm_manual_selection, settings_for_group, initial_regions, members, normalize_group_policy, probe_domains,
    measurement_members, nested_candidate_pool, nested_leaf_owners, nested_node, nested_stamp, switch_nested_leaf,
    normalize_cooldowns, reconcile_group_measurements, reconcile_group_snapshot,
    read_strict_route, read_windows_proxy_state, region, region_label, match_node, resolved_theme, route_cooldown_remaining, route_group_options, route_policy_support, validated,
    MINIMAX_API, MINIMAX_HOSTS, domestic_probe_host, domestic_probe_targets, local_controller_port,
    minimax_rule_missing, route_domain_conflicts, validate_route_domains, with_minimax_rule,
    quality_grade,
)
from observations import RouteWatch, current_sample, matching_trail, path_identity, recent_series
from recovery import StartupRegions, can_offer, choose_offer, offer_current, target_for
from overview import HomePage
from overview_state import ActionState, NAMES as HOME_NAMES, Signals, controller_failure_caption
from service_evidence import merge_service_reports, merged_checks
from switching import SwitchingState
from subscription_summary import StartupProfile, Subscription, Subscriptions, read_startup_profile, read_subscriptions
from tun_policy import StrictChange, StrictRoute, capture_change, strict_change, strict_route_state
from network_care import ProtectionPanel, protection_error
from page_motion import PageMotion
from page_deck import PageDeck
from route_insights import ObservationPage
from quality_feedback import History, Scan
from quality import (
    ProbeResult, QualitySnapshotChanged, QualityStore, background_deferred_nodes, node_fingerprint, probe_shard, subscription_signature,
    layout_signature, quality_score, runtime_source_key, subscription_layout,
)
from ui_kit import (
    CardFrame, RoundPanel, FONT, FONT_BOLD, FONT_FAMILY, FONT_HERO, FONT_METRIC, FONT_SM, FONT_TITLE,
    MotionClock, NavRail, PageSwap, ToastManager, SwitchTarget, InternalSwitchReceipt, SwitchFeedbackStore,
    FilterChip, NavRailItem, NodeCardGrid, PillButton, RouteStatusCard, ScrollArea, SectionScroll, SegmentedControl,
    THEMES, ToggleSwitch, apply_win_titlebar, configure_ttk_style, render_app_icon,
    bind_widget_event, fit_text, system_animations_enabled, LogTableLayout, NodeTableLayout,
)
from update_guard import (download_dest, installed_build, normalize_digest, read_upgrade_status,
                          release_kind, releases_page, sha256_file, upgrade_event_name,
                          upgrade_script_text, upgrade_status_message, upgrade_status_path,
                          validate_release_asset, verify_file_digest, write_upgrade_status)
from egress_probe import compare_egress, run_verified_check
from leakguard import fingerprint_config, resolve_terminal


_OPERATION_IDS = count(1)
ROOT = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
CONFIG_DIR = Path(
    os.environ.get("FLCLASHMONITOR_CONFIG_DIR")
    or (os.environ.get("APPDATA") or str(ROOT))
) / "FlClashMonitor"
LOG_HEADERS = ("时间", "事件或策略组", "节点或服务", "延迟或可达数", "详情")
WAITING_FOR_SYNC = ("等待同步", "muted")
DASHBOARD_STYLES = (('orbit', '星轨'), ('native', '轻量'), ('classic', '经典'))
DEFAULT_CONFIG = CONFIG_DIR / "config.json"
CONFIG = DEFAULT_CONFIG


def migrate_legacy_file(source, destination):
    """Copy once without overwriting or deleting the user's existing file."""
    if not source.is_file() or destination.exists():
        return
    if source.resolve() == destination.resolve():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".migration-", delete=False) as out:
        tmp = Path(out.name)
    try:
        retry_if_busy(lambda: shutil.copyfile(source, tmp))
        # Never replace a profile created by another startup after the first check.
        replace_staged(tmp, destination, expected=None)
    except FileExistsError:
        if not destination.is_file():
            raise
    finally:
        retry_if_busy(lambda: tmp.unlink(missing_ok=True))


def migrate_user_files():
    if CONFIG != DEFAULT_CONFIG:
        return ""
    migrate_legacy_file(ROOT / "config.json", CONFIG)
    try:
        migrate_legacy_file(ROOT / "quality_history.json", CONFIG_DIR / "quality_history.json")
    except OSError:
        return "旧版质量历史暂时无法迁移，原文件已保留。监控配置不受影响。"
    return ""


def read_startup_settings():
    return _startup_snapshot()[:3]


def _startup_snapshot():
    """A migration failure may not turn a returning user into a fresh install."""
    try:
        warning = migrate_user_files()
    except OSError:
        return Settings(), True, "旧设置迁移失败，已停止自动保存。请检查文件权限或在设置中从原文件恢复。", None
    try:
        options, revision = read_config_snapshot(CONFIG)
    except OSError:
        return Settings(), True, "配置暂时无法读取，已停止自动保存。请检查占用或权限后点「重新读取配置」。", None
    except (ValueError, TypeError):
        return Settings(), True, "配置格式异常，原文件已保留。请重新读取配置，或到「设置」→「备份」从文件恢复。", None
    return options, False, warning if isinstance(warning, str) else "", revision


def _only_restrictions(old, new):
    """Allow a running classic monitor to yield control, never grant new permissions."""
    if (old.paused and not new.paused) or (new.regions and old.regions != new.regions):
        return False
    if replace(new, paused=old.paused, regions=old.regions,
               group_regions=old.group_regions, group_policies=old.group_policies) != old:
        return False
    if old.group_policies.keys() != new.group_policies.keys():
        return False
    for name in old.group_regions.keys() | new.group_regions.keys():
        if old.group_regions.get(name) != new.group_regions.get(name) and new.group_regions.get(name):
            return False
    for name in old.group_policies:
        before, after = group_policy(old, name), group_policy(new, name)
        for key in ("auto_switch_enabled", "monitor_enabled", "regions", "awaiting_initial_regions"):
            prior, next_value = before.pop(key, None), after.pop(key, None)
            if next_value and next_value != prior:
                return False
        if before != after:
            return False
    return True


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
                "请使用「复制分流脚本」或恢复 installer 模板。"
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


def monitor_window_geometry(area, scale):
    """Fit the client area plus native frame inside the Windows work area."""
    left, top, right, bottom = area
    width, height = right-left, bottom-top
    w = max(1, min(round(1220*scale), width-round(40*scale)))
    h = max(1, min(round(860*scale), height-round(62*scale)))
    x = left + max(0, (width-w-round(14*scale))//2)
    y = top + max(0, (height-h-round(40*scale))//2)
    return w, h, x, y


def initial_work_area(root):
    try:
        rect = wintypes.RECT()
        if (ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
                and rect.right > rect.left and rect.bottom > rect.top):
            return rect.left, rect.top, rect.right, rect.bottom
    except (AttributeError, OSError, ctypes.ArgumentError):
        pass
    return 0, 0, root.winfo_screenwidth(), max(1, root.winfo_screenheight()-40)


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


TRAY_ERRORS = (OSError, RuntimeError, TypeError, ValueError, ctypes.ArgumentError)
PREFERENCE_REFRESH_ERRORS = (OSError, RuntimeError, TypeError, ValueError, tk.TclError)


def tray_text(value, capacity):
    """Windows NOTIFYICONDATA counts UTF-16 code units including the terminator."""
    text = str(value).replace("\0", " ")
    encoded = text.encode("utf-16-le", errors="replace")
    if len(encoded) < 2 * capacity:
        return encoded.decode("utf-16-le")
    return encoded[:2 * (capacity - 2)].decode("utf-16-le", errors="ignore") + "…"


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


class _SelectionSnapshot(dict):
    def __init__(self, data, origin, *, confirmed=None, unverified=(), manual=False):
        super().__init__(data)
        self.origin = origin
        self.ownership = getattr(data, "ownership", None)
        if hasattr(data, "priority_scope"):
            self.priority_scope = data.priority_scope
        self.confirmed = dict(confirmed or {})
        self.manual = manual
        self.unverified = frozenset(unverified)


def _classic_profile(data):
    origin = getattr(data, "origin", None)
    if origin:
        return origin[1]
    return getattr(getattr(data, "priority_scope", None), "profile", None)


def _mounts_changed(before, after):
    """An unobserved File is neither a match nor proof that the File changed."""
    from source_priority import same_source
    a, b = (getattr(rows, "priority_scope", None) for rows in (before, after))
    if (a is None or b is None or any(hasattr(v, "revision") and
            (not v.revision or getattr(v, "unavailable", ())) for v in (a, b))):
        return "unknown"
    return "unchanged" if same_source(a, b) else "changed"


def _known_client(app, settings):
    from resident_priority import endpoint
    from source_priority import origin_matches
    if getattr(app, "independent", False) or not local_controller_port(settings.api):
        return False
    return bool((getattr(app, "_classic_endpoint", None) is not None
                 and app._classic_endpoint == endpoint(settings))
                or origin_matches(settings, getattr(getattr(app, "data", None), "origin", None))
                or getattr(getattr(app, "_hydration", None), "managed", False))


def _file_required(app, rows):
    from source_priority import has_file_providers
    return bool(getattr(getattr(app, "_hydration", None), "managed", False)
                or getattr(app, "_last_file_scope", None)
                or getattr(getattr(getattr(app, "data", None), "priority_scope", None), "revision", ())
                or has_file_providers(rows))


def _authorize_snapshot(app, settings, data, origin, session):
    if app.independent:
        return data
    from source_priority import managed_endpoint, source_ownership
    snapshot = _SelectionSnapshot(data, origin)
    managed = "managed" if _known_client(app, settings) or origin else managed_endpoint(settings)
    scope = getattr(snapshot, "priority_scope", None)
    # Quota scans can also report profiles for unrelated controllers.
    profile = None if managed == "unmanaged" and not origin else session[3]
    snapshot.ownership = source_ownership(
        settings, origin, scope, managed=managed, profile=profile,
        file_required=managed != "unmanaged" and _file_required(app, data))
    return snapshot


@dataclass
class _ProbeRefresh:
    groups: tuple
    focus: str
    scheduled: bool
    profile: object
    deadline: float
    confirmed: bool = False


@dataclass(frozen=True, repr=False)
class _ProbeTicket:
    session: tuple
    startup: object = None
    version: int = 0


@dataclass(frozen=True)
class _ProfileUpgrade:
    generation: int
    session: tuple
    startup: object
    identity: int

    def current(self, generation, session, startup):
        return (self.startup is startup and self.generation == generation
                and self.session[:3] == session[:3])


@dataclass(frozen=True)
class _OverrideState:
    refresh: bool = False
    restored: bool = False
    subscriptions: bool = False
    warning: str = ""


def _probe_profile(app):
    # The first quota poll is often later than the controller snapshot. The
    # first confirmation of the *same* ID must not interrupt a user's task.
    known = getattr(app, "_subscription_identity", None)
    if known is not None or getattr(app, "independent", False):
        return known
    observed = _classic_profile(getattr(app, "data", None))
    if observed is not None:
        return observed
    startup = getattr(getattr(app, "_startup_regions", None), "profile", None)
    return getattr(startup, "identity", None)


def _same_selection_read(settings, origin, data, *, display_only=False):
    """Check both ends of a Classic read, including the time spent on File hydration."""
    if not origin:
        return True
    scope = getattr(data, "priority_scope", None)
    # A missing File proof must not hide the entire subscription. A plain
    # list can be displayed if the two independent profile reads still match.
    if hasattr(data, "priority_scope") and scope is None and not display_only:
        return False
    if getattr(scope, "profile", origin[1]) != origin[1]:
        return False
    latest = selection_origin(settings)
    return bool(latest and origin[:5] == latest[:5])


def _with_source_scope(data, settings, valid):
    """Attach local file evidence in a worker, including read-only measurements.

    A manual refresh, a startup probe and an automatic pass can each be the
    first snapshot after a profile change. Only the automatic pass may need
    to repair File caches. All three need matching source identities.
    """
    if not isinstance(data, dict) or not valid():
        return data
    from source_priority import classic_scope
    scoped = _SelectionSnapshot(data, getattr(data, "origin", None))
    scoped.priority_scope = classic_scope(settings)
    return scoped


WORKER_UNAVAILABLE = "无法启动后台任务，请稍后重试。"


def start_worker(target, **options):
    """Retain the lease if work has entered, even if start() raised afterwards."""
    from threading import Lock
    gate = Lock()
    entered = cancelled = False
    thread = None

    def run():
        nonlocal entered
        with gate:
            if cancelled:
                return
            entered = True
        target()

    try:
        thread = threading.Thread(target=run, daemon=True, **options)
        thread.start()
    except (RuntimeError, OSError):
        with gate:
            if entered or isinstance(getattr(thread, "ident", None), int):
                return True
            # Revoke admission before releasing the UI lease. A thread whose
            # start outcome is ambiguous cannot enter the old target later.
            cancelled = True
            return False
    return True


class _JobEvent(tuple):
    """Keep the public event tuple layout. Match completions by private request ID."""
    def __new__(cls, job, *args):
        event = super().__new__(cls, args)
        event.job = job
        return event

    def __repr__(self):
        return "<_JobEvent redacted>"


class _QualityGuard:
    """Worker snapshot. No filenames, credentials or controller details in event repr."""
    def __init__(self, app, settings, data, session, generation):
        self.app, self.settings, self.session = app, settings, session
        self.generation = generation
        self.origin = getattr(data, "origin", None)
        self.scope = getattr(data, "priority_scope", None)
        self.managed = _known_client(app, settings) or bool(self.origin)
        self.file_required = len(session) == 4 and _file_required(app, data)
        self.instance = session[4:] if len(session) > 4 else self.runtime()
        self.bound = False
        self.rows = data

    def runtime(self):
        if len(self.session) > 4:
            return self.app._quality_session()[4:]
        from egress_probe import controller_instance
        return controller_instance(self.settings)

    def current(self):
        return (self.generation == self.app.generation and self.app._valid_probe_session(self.session)
                and self.instance == self.runtime())

    def __call__(self, fresh):
        if not self.current():
            return False
        if len(self.session) > 4:
            return True
        from source_priority import classic_scope, same_source, managed_endpoint, origin_matches
        if not self.bound:
            self.managed = self.managed or managed_endpoint(self.settings) == "managed"
        if not self.managed and not getattr(self.scope, "revision", ()):
            self.bound = True
            return True
        if self.origin:
            origin = selection_origin(self.settings)
            if (not origin_matches(self.settings, origin, self.session[3])
                    or origin[:5] != self.origin[:5]):
                return False
            if not self.file_required and not getattr(self.scope, "revision", ()):
                self.bound = True
                return self.current()
        scope = classic_scope(self.settings)
        if scope is None or self.session[3] not in (None, getattr(scope, "profile", scope)):
            return False
        # A profile-only read can support measurements. It cannot replace
        # a previously verified File revision, even during a retry gap.
        prior = getattr(self.app, "_last_file_scope", None)
        if prior and not same_source(prior, scope):
            return False
        if self.scope is not None and not same_source(self.scope, scope):
            return False
        if not self.bound:
            self.scope, self.bound = scope, True
        shown = getattr(self.app.data, "priority_scope", self.scope)
        if shown is None:
            shown = getattr(self.app, "_last_file_scope", None)
        return shown is not None and same_source(shown, self.scope) and self.current()

    def checkpoint(self):
        if not self(self.rows):
            raise QualitySnapshotChanged(self.rows)

    def compatible(self, previous):
        from source_priority import same_source
        return (previous is not None and self.session == previous.session and self.instance == previous.instance
                and (self.scope is previous.scope or same_source(self.scope, previous.scope)))


def _recover_client(exe, root, profile, progress, client=None):
    """Keep cancellation of a config write separate from restoring an interrupted network."""
    try:
        if client is None:
            client = start_flclash(exe)
        if client:
            client.recover(root, profile, progress)
        return ""
    except Exception:
        return "未确认 FlClash 代理已恢复，请在设置中点「重启并重连」。"


def _begin_client_change(app):
    """Retire the UI slot now. An old socket timeout must not hold up the new connection."""
    cancel = app.override_cancel = threading.Event()
    app.invalidate()
    app.pending = app._startup_regions = None
    app.active_worker_generation = None
    app.busy = False
    app._home_measuring = ""
    app._runtime_job = None
    app.runtime_loading = False
    app.runtime_next_due = app.next_node_sync = 0
    return cancel


@dataclass(frozen=True, slots=True)
class _Action:
    """Only opaque handles travel with Tk callbacks and worker completions."""
    mode: str
    revision: int
    operation_id: int
    launch_kind: str


class _SwitchViews:
    """Join runtime identities on the UI thread. Views only receive opaque projections."""
    captions = {
        "switching": "正在切换节点",
        "confirmed": "已确认目标节点",
        "pending_verify": "切换待核对",
        "failed": "未能切换到目标节点",
        "partial_saved": "节点已切换，锁定未保存",
    }

    def __init__(self, app):
        self.app = app
        self.store = SwitchFeedbackStore()
        self.groups, self.nodes, self.receipts = {}, {}, {}
        self.serial = 0
        self.store.subscribe(self._home)
        self.store.subscribe(self._routes)
        self.store.subscribe(self._grid)
        self.store.subscribe(self._inventory)
        self.store.subscribe(self._detail)
        if getattr(app, "independent", False):
            self.store.subscribe(self._local)

    def reset(self):
        for op_id in tuple(self.receipts):
            self.store.clear(op_id)
        self.receipts.clear()
        self.groups.clear()
        self.nodes.clear()

    def target(self, group, alias, data):
        # A new provider may reuse both the runtime alias and the display name.
        identity = runtime_node_identity(data.get(alias, {}))
        prior = self.nodes.get((group, alias))
        if not prior or prior[0] != identity:
            self.serial += 1
            group_id = self.groups.setdefault(group, len(self.groups) + 1)
            target = SwitchTarget(self.app._ui_mode(), self.app._ui_revision, group_id, self.serial)
            self.nodes[group, alias] = identity, target
        return self.nodes[group, alias][1]

    def begin(self, op, group, alias, session, generation):
        if _current_thread() is not _main_thread():
            return
        target = self.target(group, alias, self.app.data)
        receipt = InternalSwitchReceipt(
            op.operation_id, target, source_token=runtime_node_identity(self.app.data.get(alias, {})),
            generation=generation, session=session, launch_kind=op.launch_kind)
        self.receipts[op.operation_id] = (receipt, group, alias)
        self.store.begin(receipt)
        for previous in tuple(self.receipts):
            if self.store.view(previous) is None:
                self.receipts.pop(previous)

    def resolve(self, op, data, *, read_at, confirmed=False, failed=False, saved=True):
        if _current_thread() is not _main_thread():
            return None
        entry = self.receipts.get(op.operation_id)
        if not entry or not self.app._action_current(op):
            return None
        receipt, group, alias = entry
        if receipt.launch_kind != op.launch_kind:
            return None
        source = runtime_node_identity(data.get(alias, {})) if data is not None else receipt.source_token
        selected = (nested_node(data, group, self.app.s) or data.get(group, {}).get("now")) if data else None
        if source != receipt.source_token:
            # This answer belongs to another source. Never certify the reused name.
            self.store.clear(op.operation_id)
            self.receipts.pop(op.operation_id, None)
            self.app._toast("switch", "节点来源已变化，请重新核对", "warn", op)
            return None
        observed = self.target(group, selected, data) if confirmed and selected == alias else None
        view = self.store.resolve(
            receipt, source_token=source, generation=self.app.generation, session=self.app._quality_session(),
            version=self.app._next_operation_id(), read_at=read_at, observed=observed,
            failed=failed or (confirmed and observed is None), saved=saved)
        if view:
            tone = {"confirmed": "success", "failed": "error"}.get(view.phase, "warn")
            self.app._toast("switch", self.captions[view.phase], tone, op)
        return view

    def reconcile(self, data):
        """Retire old halos when a verified snapshot reports a different exit."""
        if _current_thread() is not _main_thread():
            return
        for op_id, (_, group, alias) in tuple(self.receipts.items()):
            view = self.store.view(op_id)
            if not view or view.phase not in ("confirmed", "partial_saved"):
                continue
            observed = nested_node(data, group, self.app.s) or data.get(group, {}).get("now")
            if (observed != alias or alias not in data
                    or self.target(group, alias, data) != view.target):
                self.store.clear(op_id)
                self.receipts.pop(op_id, None)

    def pending_read(self, data, read_at):
        """A later GET can settle an uncertain write. It must never issue another PUT."""
        if _current_thread() is not _main_thread():
            return
        for op_id, (receipt, group, alias) in tuple(self.receipts.items()):
            view = self.store.view(op_id)
            if not view or view.phase != "pending_verify" or read_at < receipt.started_at:
                continue
            target = receipt.target
            op = _Action(target.mode, target.session_id, op_id, receipt.launch_kind)
            if group not in data or not data[group].get("now") or not self.app._action_current(op):
                continue
            if (not self.app._valid_probe_session(receipt.session)
                    or data[group].get("type", "").lower() != "selector"
                    or alias not in members(data, group) and
                    alias not in nested_leaf_owners(data, group, self.app.s)):
                continue
            policy = group_policy(self.app.s, group)
            saved = not policy["pinned_node"] or policy["pinned_node"] == alias
            self.resolve(op, data, read_at=read_at, confirmed=True, saved=saved)

    def replay(self, *subscribers):
        for op_id in tuple(self.receipts):
            view = self.store.view(op_id)
            if view:
                for subscriber in subscribers:
                    subscriber(op_id, view)

    def _matches(self, group, view):
        return self.groups.get(group) == view.target.group_id

    @staticmethod
    def _send(widget, op_id, view, *, bind=False):
        if widget is None or not hasattr(widget, "set_switch_feedback"):
            return
        if view is None:
            widget.clear_switch_feedback(op_id)
        else:
            if bind:
                widget.bind_switch_target(view.target)
            widget.set_switch_feedback(view)

    def _home(self, op_id, view):
        surface = getattr(getattr(self.app, "home", None), "surface", None)
        model = getattr(surface, "model", None)
        slot = getattr(surface, "slot", None)
        if not view or (surface and model and slot and hasattr(model, "line") and self._matches(model.line(slot).group, view)):
            self._send(surface, op_id, view, bind=True)

    def _routes(self, op_id, view):
        for slot, card in getattr(self.app, "route_cards", {}).items():
            group = self.app.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
            if not view or self._matches(group, view):
                self._send(card, op_id, view, bind=True)

    def _grid(self, op_id, view):
        self._send(getattr(self.app, "card_grid", None), op_id, view)
        # The list and card layouts share the same source-checked runtime alias.
        entry = self.receipts.get(op_id)
        if not entry or getattr(self.app.s, "view_mode", "") != "table":
            return
        receipt, group, alias = entry
        row = getattr(self.app, "_table_rows", {}).get(alias)
        if not row or self.app.s.group != group:
            return
        if view and self.target(group, alias, self.app.data) != receipt.target:
            return
        labels = {"switching": "切换中", "confirmed": "已确认", "pending_verify": "待核对",
                  "failed": "未切换", "partial_saved": "锁定未保存"}
        self.app.table.set(alias, "#5", labels[view.phase] if view else row[3])

    def _inventory(self, op_id, view):
        self._send(getattr(self.app, "inventory", None), op_id, view)

    def _caption(self, label, op_id, view):
        if label is None:
            return
        if view:
            label.operation_id = op_id
            label.configure(text=self.captions[view.phase])
        elif getattr(label, "operation_id", None) == op_id:
            label.configure(text="")
            label.operation_id = None

    def _detail(self, op_id, view):
        label = getattr(self.app, "_detail_feedback", None)
        slot = getattr(getattr(self.app, "observation", None), "slot", "")
        group = self.app.s.route_bindings.get(slot)
        if view is None or self._matches(group, view):
            self._caption(label, op_id, view)

    def _local(self, op_id, view):
        self._caption(getattr(self.app, "_local_feedback", None), op_id, view)


class App:
    independent = False
    restart_in_other_mode = False

    def _persisted(self, settings):
        return settings

    def __init__(self, root):
        self.root = root
        self._initializing = True
        self._tray_started = False
        self.s, self.config_read_failed, warning, self._config_revision = _startup_snapshot()
        self._next_config_poll = 0.
        self._cooldown_dirty = self._pause_dirty = False
        self._waiting_first_bind = False
        self.effective_theme = resolved_theme(self.s)
        self.data = {}
        self.values = {}
        self.current = ""
        self.form_revision = 0
        self.generation = 0
        self.cancel = threading.Event()
        self.logs = deque(maxlen=200)
        self._health_history = History(self.backend.root) if self.independent else None
        if self._health_history is not None:
            self.logs.extend(self._health_history.rows())
        self._quality_scan = Scan()
        self.watch = RouteWatch()
        self._home_started = time.monotonic()
        self._home_runtime_read = 0.
        self._home_proxy = None
        self._reset_subscriptions()
        self._home_measuring = ""
        self._home_pools = {}
        self._home_failed_runtime = False
        self._home_exit_note = ""
        self.route_results = {}
        self.initial_pools = {}
        self._startup_regions = None
        self._remembered_selection_signature = None
        self._selection_memory_ready = not self.independent and CONFIG.exists()
        self.probe_coordinator = ProbeCoordinator()
        self.switching = SwitchingState()
        self.route_next_due = {}
        self.group_retry_until = {}
        self._probe_refresh = None
        self._reload_until = 0.
        self.domestic_retry_until = 0
        self.domestic_health = {}
        self._repair_request = None
        self._recovery_focus = ""
        self._recovery_confirming = False
        self._pending_minimax = None
        self.quality_store = QualityStore(CONFIG.with_name("quality_history.json")).load()
        if self.quality_store.load_warning:
            warning = f"{warning}\n{self.quality_store.load_warning}" if warning else self.quality_store.load_warning
        self.quality_history = self.quality_store.data
        self.quality_signature = ""
        self._quality_layout = None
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
        self._client_progress = ""
        self.pending_applied_domestic_domains = None
        self.pending_domestic_rules_verified = False
        self.updating = False
        self.downloading_update = False
        self._pending_upgrade = None
        self._upgrade_status_path = upgrade_status_path(sys.executable)
        self._github_seq = 0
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
        self._diagnostic_snapshot = None
        self._diagnostic_endpoint = None
        self.egress_last = {}
        self.egress_busy = False
        self.egress_next_due = 0.0
        self.leak_fingerprint = ""
        self.evidence_revision = 0
        self.egress_cancel = None
        self.egress_note = None
        self.route_evidence = {}
        self._last_clock_second = -1
        self._last_clock_state = None
        self.active_worker_generation = None
        self.switch_lock = threading.Lock()
        self._hydration = None if self.independent else HydrationGuard()
        self.runtime_busy = False
        self.runtime_loading = False
        self._runtime_job = None
        self.runtime_revision = 0
        self.active_page = 0
        self.last_status_color = "gray"
        self.rail_tone = "muted"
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

        from desk_preferences import Preferences
        self.views = Preferences(CONFIG.parent)
        if self.views.values.get("dashboard") in ("orbit", "native"):
            from orbit_art import warm_plates
            warm_plates()
        self.view_controls = {}
        root._desktop_accent = self.views.values["accent"]
        self.scale = root.winfo_fpixels("1i") / 96
        configure_ttk_style(root, self.effective_theme)
        root.title(f"{'独立代理' if self.independent else 'FlClash 节点监控'} v{APP_VERSION}")
        w, h, x, y = monitor_window_geometry(initial_work_area(root), self.scale)
        root.geometry(f"{w}x{h}+{x}+{y}")
        # Leave room for the navigation rail plus at least 350 logical pixels.
        root.minsize(min(w, max(900, round(586*self.scale))),
                     min(h, max(660, round(456*self.scale))))
        root.protocol("WM_DELETE_WINDOW", self.hide)
        self.window_icon = ImageTk.PhotoImage(render_app_icon("brand", size=64), master=root)
        root.iconphoto(True, self.window_icon)

        rolled_back = "--update-rolled-back" in sys.argv[1:]
        upgrade_note = self._consume_upgrade_warning(rolled_back)
        if upgrade_note:
            warning = f"{warning}\n{upgrade_note}" if warning else upgrade_note
        if self.views.warning:
            warning = (warning + "\n" if warning else "") + self.views.warning
        self.startup_warning = warning
        self._build_layout(warning)
        if not self.independent:
            from subscription_strip import ClassicSources
            self.source_hub = ClassicSources(self)
        from all_nodes import AllNodes
        self.inventory = AllNodes(self)
        from system_proxy import ProxyBar
        self.proxy_bar = ProxyBar(self)
        from network_rescue import RescuePanel
        self.rescue = RescuePanel(self, CONFIG.parent / 'quiet-networks.json')
        self._switch_views = _SwitchViews(self)
        self._session_revision()
        self.nav_rail = NavRail(self.rail, self.nav_items)
        self.toasts = ToastManager(root, self.palette, managed=True)
        # NavRail owns theme and animation changes for each of its items.
        self._themed_widgets[:] = [w for w in self._themed_widgets if w not in self.nav_items]
        self._themed_widgets.extend((self.nav_rail, self.toasts))
        self._detail_feedback = tk.Label(self.observation.head, bd=0, font=FONT_SM, anchor="e")
        self._detail_feedback.pack(side="right")
        self._bg_muted_labels.append(self._detail_feedback)
        self._motion_clock = MotionClock.for_widget(root)
        self._theme_job = None
        self.animations_enabled = not self.s.reduce_motion and system_animations_enabled()
        self._visual_hidden = not root.winfo_viewable()
        if self._visual_hidden:
            self._motion_clock.suspend()
        bind_widget_event(root, "<Map>", self._map_visuals)
        bind_widget_event(root, "<Unmap>", self._unmap_visuals)
        root.bind("<Escape>", self._escape, add="+")
        root.bind("<Control-Return>", self._primary_shortcut)
        self._restore_mode_drafts()
        root.bind("<Control-F8>", lambda _: self.open_rescue())
        self._arrange_navigation()
        self.apply_theme(self.effective_theme)
        self.select_page(5 if self.independent else self._first_page())
        self._initializing = False
        if not self._visual_hidden:
            apply_win_titlebar(root, self.effective_theme == "dark")

        root.bind("<Control-f>", self._shortcut_search)
        root.bind("<F5>", lambda _: self.launch_multi(allow_switch=False))

        menu = pystray.Menu
        item = pystray.MenuItem

        def action(key):
            def callback(icon, menu_item):
                # The tray callback must never query Tk on its worker thread.
                origin = _Action(self._ui_mode(), self._ui_revision, next(_OPERATION_IDS), key)
                self.events.put(_JobEvent(origin, "action", key))
            return callback

        self.tray = pystray.Icon(
            "FlClashMonitor", icon_image("gray"), "FlClash 节点监控",
            menu(
                item("打开设置与监控面板", action("show"), default=True),
                item("网络急救", action("rescue")),
                item("一键自查", action("diagnostics")),
                item("独立急救工具…", action("rescue_tool")),
                item("各组测速（不换点）", action("check")),
                item(lambda _: "恢复各组自动切换" if self.s.paused else "暂停各组自动切换", action("pause")),
                item(lambda _: self.update_label, action("update")),
                item("退出", action("exit")),
            ),
        )
        self._start_tray()
        if self.independent:
            self.next_run = float("inf")
        elif self._tray_started and CONFIG.exists() and self.s.group and not warning:
            if "--mode-changed" not in sys.argv[1:]:
                root.withdraw()
        elif self._tray_started and not warning:
            self.next_run = float("inf")
            self.status.set("首次使用：点击「一键连接」自动连接已启动的 FlClash。")
        if not self.config_read_failed and not rolled_back and self.s.auto_check_update and self.s.update_repo:
            self._startup_update_job = root.after(4500, lambda: self.check_updates(manual=False))
        if not self.independent and not self.config_read_failed and CONFIG.exists() and self.s.api:
            self._startup_regions = StartupRegions(self.s, time.monotonic(), require_profile=True)
            self._startup_runtime_job = root.after_idle(self.refresh_runtime)
            self._startup_read_job = root.after_idle(lambda: self.launch("refresh"))
        self._schedule_theme_poll()
        self._tick_job = root.after(100, self.tick)

    def _ui_mode(self):
        return "independent" if getattr(self, "independent", False) else "classic"

    @staticmethod
    def _next_operation_id():
        return next(_OPERATION_IDS)

    def _session_revision(self):
        backend = getattr(self, "backend", None)
        source = getattr(backend, "sources", None)
        profile = getattr(self, "_subscription_identity", None)
        if profile is None:
            origin = getattr(getattr(self, "data", None), "origin", None)
            if isinstance(origin, tuple) and len(origin) > 1:
                profile = origin[1]
        core = getattr(backend, "core", None)
        catalog = getattr(source, "revision", None)
        if core is not None and getattr(self, "independent", False):
            catalog = getattr(source, "live_revision", catalog)
        stamp = (self._ui_mode(), getattr(self, "generation", 0), getattr(self, "_probe_epoch", 0),
                 profile, id(core), catalog)
        if stamp != getattr(self, "_ui_stamp", None):
            self._ui_stamp = stamp
            self._ui_revision = getattr(self, "_ui_revision", 0) + 1
            if hasattr(self, "_switch_views"):
                self._switch_views.reset()
        return self._ui_revision

    def _action_state(self, kind, *, target=None, blocked=False, reason="", recovery=""):
        """Read-only UI eligibility. Commands recheck their own authority at dispatch."""
        closing = getattr(self, "closing", False)
        blocked = bool(blocked or closing)
        state = ActionState((self._ui_mode(), kind, target), not blocked,
                            "正在退出。" if closing else reason if blocked else "",
                            "closing" if closing else "blocked" if blocked else "",
                            getattr(self, "local_kind", "") if blocked else "",
                            self._session_revision(), recovery if blocked else "")
        self.__dict__.setdefault("action_states", {})[kind] = state
        return state

    def _new_action(self, kind):
        return _Action(self._ui_mode(), self._session_revision(), self._next_operation_id(), kind)

    def _action_current(self, op):
        return (not getattr(self, "closing", False) and op.mode == self._ui_mode()
                and op.revision == self._session_revision())

    def _toast(self, key, text, tone="info", op=None, *, detail=""):
        manager = getattr(self, "toasts", None)
        if manager is not None:
            manager.show(key, text, tone=tone, detail=detail,
                         op_id=op.operation_id if op else self._next_operation_id())

    def _start_feedback(self, op, *buttons):
        if not hasattr(self, "_feedback_buttons"):
            self._feedback_buttons = {}
        self._feedback_buttons[op.operation_id] = tuple(b for b in buttons if b is not None)
        for button in self._feedback_buttons[op.operation_id]:
            button.set_busy(op.operation_id)

    def _end_feedback(self, op, caption="", *, error=False):
        if op is None:
            return
        for button in getattr(self, "_feedback_buttons", {}).pop(op.operation_id, ()):
            if not caption:
                button.clear_feedback(op.operation_id)
            elif error:
                button.flash_error(op.operation_id, caption)
            else:
                button.flash_confirm(op.operation_id, caption)

    def _begin_probe_action(self, kind, group, node, session):
        self._end_feedback(getattr(self, "_probe_action", None))
        op = self._probe_action = self._new_action(kind)
        if kind == "manual":
            if not hasattr(self, "_switch_views"):
                self._switch_views = _SwitchViews(self)
            self._switch_views.begin(op, group, node, session, self.generation)
            self._start_feedback(op, getattr(self, "manual_pick_action", None))
        elif kind == "measure":
            self._start_feedback(op, getattr(self, "probe_btn", None))
        elif kind == "refresh":
            self._start_feedback(op, getattr(self, "refresh_button", None),
                                 getattr(getattr(self, "source_hub", None), "refresh_btn", None))
        elif kind == "auto_bind":
            self._start_feedback(op, getattr(self, "bind_button", None), getattr(self, "quick_button", None))
        return op

    def _bind_inventory_targets(self, inventory):
        self._session_revision()
        # An ambiguous alias cannot authorize an association with either source.
        from collections import Counter
        aliases = Counter(inventory.live.values())
        group = inventory._route()
        targets = {token: self._switch_views.target(group, alias, self.data)
                   for token, alias in inventory.live.items()
                   if aliases[alias] == 1 and alias in self.data and token in inventory.tokens}
        inventory.bind_switch_targets(targets)
        self._switch_views.replay(self._switch_views._inventory)

    def _watch_value(self, variable, callback):
        token = variable.trace_add("write", callback)
        self._variable_traces.append((variable, token))

    def _release_variable_traces(self, event=None):
        if event is not None and event.widget is not self.root:
            return
        # Tcl owns deferred work separately from Python widget commands.
        # Disarm this instance's timers before those commands are destroyed.
        inventory = getattr(self, "inventory", None)
        if inventory and inventory.job is not None:
            self.root.after_cancel(inventory.job)
            inventory.job = None
        pane = getattr(self, "app_routes", None)
        if pane:
            pane.watch.cancel_pending()
            if pane.expiry is not None:
                self.root.after_cancel(pane.expiry)
                pane.expiry = None
        for attr in ("_hero_labels_job", "_status_wrap_job", "_search_job", "_controls_size_job",
                     "_route_layout_job", "_region_wrap_job", "_reveal_protection_job", "_tick_job",
                     "_theme_job", "_startup_update_job", "_startup_runtime_job", "_startup_read_job",
                     "form_timer", "quality_save_job"):
            job = getattr(self, attr, None)
            if job is not None:
                self.root.after_cancel(job)
                setattr(self, attr, None)
        while self._variable_traces:
            variable, token = self._variable_traces.pop()
            try:
                variable.trace_remove("write", token)
            except tk.TclError:
                pass

    def _unmap_visuals(self, event):
        if event.widget is not self.root or self._visual_hidden:
            return
        self._visual_hidden = True
        self._motion_clock.suspend()
        web = getattr(getattr(self, "home", None), "accelerator", None)
        if web:
            web.leave()
        self.toasts.pause("hidden")
        for name in ("_theme_job", "import_job", "_hero_labels_job", "_status_wrap_job",
                     "_controls_size_job", "_region_wrap_job", "_route_layout_job"):
            token = getattr(self, name, None)
            if token is not None:
                self.root.after_cancel(token)
                setattr(self, name, None)
        if getattr(self, "_quality_expiry_job", None) is not None:
            self._cancel_quality_expiry()
        if hasattr(self, "traffic"):
            self.traffic.stop(self)
        if hasattr(self, "source_hub"):
            self.source_hub.suspend_display()

    def _map_visuals(self, event):
        if (event is not None and event.widget is not self.root) or not self._visual_hidden or self.closing:
            return
        self._visual_hidden = False
        self._motion_clock.resume()
        self.toasts.resume("hidden")
        if self._initializing:
            return
        web = getattr(getattr(self, "home", None), "accelerator", None)
        if web and self.active_page == 5:
            web.enter()
        self._page_deck.warm(self.pages[2])
        apply_win_titlebar(self.root, self.effective_theme == "dark")
        self.nav_rail.select(self.active_page, animate=False)
        if getattr(self, "_theme_job", None) is None:
            self.sync_system_theme()
        self._last_clock_second = -1
        self._schedule_route_grid_layout()
        self._apply_wrap_regions()
        self._apply_status_wrap()
        self.render()
        self._queue_hero()
        self._queue_controls_size()
        if hasattr(self, "source_hub"):
            self.source_hub.resume_display()
        if self.independent and getattr(self, "ready", False):
            self._local_view()
            if self.local_kind in ("add", "cached", "cache_list") and self.import_job is None:
                self._import_progress(self._import_started)
        self._refresh_home()
        self._refresh_observation()

    def _primary_shortcut(self, event):
        if self.closing or self.root.grab_current() is not None:
            return "break"
        if self.active_page == self.inventory.index and self.independent:
            return self.inventory.apply_key(event)
        return "break"

    def _escape(self, event=None):
        """Tk gives a modal grab and widget-local editors first refusal."""
        if self.root.grab_current() is not None:
            return "break"
        page = self.active_page
        if page == 6 and self.independent:
            if self._switch_offer is not None:
                return self._cancel_switch()
            if self.editing_id is not None:
                self._close_more()
                return "break"
            if not self.local_task and (self.cache_options or self.show_import and self.backend.sources.items):
                return self._escape_import()
            if self._capture_open:
                self._toggle_capture_center()
                return "break"
            if self._return_to_primary():
                return "break"
        elif page == 6 and hasattr(self, "source_hub"):
            hub = self.source_hub
            if hub._return_to_primary():
                return "break"
            if hub._details_open:
                hub._toggle_details()
                return "break"
        elif page == self.inventory.index:
            inv = self.inventory
            if inv.query.get() or inv.scope != "all" or inv._source_key is not None:
                return inv.clear_filters()
        elif page == 0:
            if self.app_routes.expanded:
                self.app_routes.close()
                return "break"
            if self.search.get():
                return self._clear_node_search()
            if self._toolbar_open:
                self._toggle_toolbar()
                return "break"
        elif page == 1 and getattr(self, "_pinned_log", False):
            return self._follow_log()
        elif page == 2:
            if self._settings_key == "connect" and self._connection_form.winfo_manager():
                self._show_connection_form(False)
                return "break"
            if self._settings_key == "routes" and self._domain_form.winfo_manager():
                self._show_domains(False)
                return "break"
        elif page == 3 and self._diagnostic_expanded:
            self._toggle_diagnostic_details()
            return "break"
        elif page == 4:
            self._back_to_routes()
            return "break"
        elif page == 5 and self.home.surface.dismiss_details():
            return "break"
        if getattr(getattr(self, "rescue", None), "advice", None):
            if getattr(self.rescue, "_history_open", False):
                self.rescue._toggle_history()
                return "break"
            self.rescue.close()
            return "break"
        if self.toasts.dismiss_if_unconsumed():
            return "break"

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

        self.brand = brand = tk.Frame(self.rail, bd=0, padx=14, pady=16)
        brand.pack(fill="x")
        self._rail_frames.append(brand)
        self.brand_icon_lbl = tk.Label(brand, bd=0)
        self._sync_home_brand()
        self.brand_icon_lbl.pack(side="left")
        self.brand_text = brand_txt = tk.Frame(brand, bd=0)
        brand_txt.pack(side="left", padx=(10, 0), fill="x")
        self._rail_frames.append(brand_txt)
        self.brand_title = tk.Label(brand_txt, text="节点监控", font=FONT_TITLE, anchor="w")
        self.brand_title.pack(anchor="w")
        self.brand_sub = tk.Label(brand_txt, text=f"FlClash · v{APP_VERSION}", font=(FONT_FAMILY, 8), anchor="w")
        self.brand_sub.pack(anchor="w")

        self.nav_items = []
        for idx, (ico, title) in enumerate(
                [("routes", "策略组"), ("history", "运行日志"), ("settings", "设置"),
                 ("check", "自查与修复"), ("watch", "测速趋势"), ("home", "首页")]):
            if idx == 4:
                command = self._observe_focused
            else:
                command = partial(self.select_page, idx)
            nav = NavRailItem(self.rail, ico, title, command=command)
            if idx == 5:
                nav.pack(fill="x", before=self.nav_items[0])
            elif idx == 4:
                nav.pack(fill="x", before=self.nav_items[1])
            else:
                nav.pack(fill="x")
            self.nav_items.append(nav)
            self._themed_widgets.append(nav)

        # 导航栏底部：运行状态 + 主题一键切换
        self.rail_foot = rail_foot = tk.Frame(self.rail, bd=0, padx=12, pady=12)
        rail_foot.pack(side="bottom", fill="x")
        self._rail_frames.append(rail_foot)

        self.rail_status_card = tk.Frame(rail_foot, bd=0, highlightthickness=0, padx=10, pady=8)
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
            rail_foot, text="跟随系统", command=self.toggle_theme, variant="tonal", padx=10, pady=6
        )
        self.theme_toggle_btn.pack(fill="x")
        self._themed_widgets.append(self.theme_toggle_btn)

        # === 右侧主内容区 ===
        self.main_area = tk.Frame(self.outer, bd=0, padx=16, pady=14)
        self.main_area.pack(side="left", fill="both", expand=True)
        self._bg_frames.append(self.main_area)

        # Keep the viewport fixed when the policy header appears. If it is
        # packed above page_host, changing pages also resizes the dashboard
        # and every descendant of the incoming page a second time.
        self.page_host = tk.Frame(self.main_area, bd=0)
        self.page_host.pack(fill="both", expand=True)
        self._bg_frames.append(self.page_host)
        self._page_swap = PageSwap()
        self._page_motion = PageMotion(self.root, self._page_swap)
        self._page_body = tk.Frame(self.page_host, bd=0, takefocus=False)
        self._page_motion.mount(self._page_body)
        self._bg_frames.append(self._page_body)

        self._page_deck = PageDeck(self._page_body, lambda: self.nav_items[self.active_page],
                                   on_reveal=self._page_motion.clock.resume_panel)
        self._policy_layer = tk.Frame(self._page_body, bd=0, takefocus=False)
        self._bg_frames.append(self._policy_layer)
        self.hero_card = CardFrame(self._policy_layer, padx=16, pady=12)
        self.hero_card.pack(fill="x", pady=(0, 12))
        self._themed_widgets.append(self.hero_card)
        hb = self.hero_card.body

        self._hero_compact = False
        self._hero_labels_job = None
        self._hero_ink_pending = True
        self._measure_hero = lru_cache(maxsize=256)(
            lambda font, text: int(self.root.tk.call("font", "measure", font, text)))
        self.hero_left = hero_left = tk.Frame(hb, bd=0)
        hero_left.pack(side="left", fill="x", expand=True)
        self._card_frames.append(hero_left)

        hero_top = tk.Frame(hero_left, bd=0)
        hero_top.pack(fill="x")
        self._card_frames.append(hero_top)
        self.lamp = tk.Label(hero_top, text="●", font=(FONT_FAMILY, 12))
        self.lamp.pack(side="left")
        self.hero_node_var = tk.StringVar(value="尚未连接 FlClash")
        self.hero_node_lbl = tk.Label(hero_top, width=1, font=FONT_HERO, anchor="w")
        self.hero_node_lbl.pack(side="left", padx=(8, 0), fill="x", expand=True)
        self._text_labels.append(self.hero_node_lbl)

        self.summary = tk.StringVar(value="等待巡检")
        self.hero_sub_lbl = tk.Label(hero_left, width=1, font=FONT_SM, anchor="w")
        self.hero_sub_lbl.pack(fill="x", pady=(3, 0))
        self._muted_labels.append(self.hero_sub_lbl)

        for variable in (self.hero_node_var, self.summary):
            self._watch_value(variable, self._queue_hero)
        self.hero_node_lbl.bind("<Configure>", self._queue_hero)
        self.hero_sub_lbl.bind("<Configure>", self._queue_hero)
        hb.bind("<Configure>", self._queue_hero)
        self.hero_right = hero_right = tk.Frame(hb, bd=0)
        hero_right.pack(side="right", padx=(12, 0), before=hero_left)
        self._card_frames.append(hero_right)

        self.delay_badge = RoundPanel(hero_right, radius=13)
        self.delay_badge.pack(side="left", padx=(0, 10))
        self.hero_delay_var = tk.StringVar(value="—")
        self._watch_value(self.hero_delay_var, self._queue_hero)
        self.hero_delay_lbl = tk.Label(self.delay_badge, textvariable=self.hero_delay_var, font=FONT_METRIC)
        self.hero_delay_lbl.pack(padx=12, pady=4)

        self.quick_button = PillButton(
            hero_right, text="重新读取配置" if self.config_read_failed else ("一键自查" if CONFIG.exists() else "一键连接"),
            command=self.quick_action,
            variant="primary", padx=14, pady=7,
        )
        self.quick_button.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.quick_button)
        self.probe_btn = PillButton(
            hero_right, text="各组测速", command=lambda: self.launch_multi(allow_switch=False),
            variant="tonal", padx=10, pady=7,
        )
        self.probe_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.probe_btn)

        self.pause_button = PillButton(
            hero_right, text="暂停各组自动切换", command=self.toggle_pause, variant="tonal", padx=12, pady=7
        )
        self.pause_button.pack(side="left")
        self._themed_widgets.append(self.pause_button)
        self.update_pause_label()

        self.pages = [tk.Frame(self._policy_layer if i == 0 else self._page_body, bd=0)
                      for i in range(6)]
        for pg in self.pages:
            self._bg_frames.append(pg)

        self._build_monitor_page(self.pages[0])
        self._build_log_page(self.pages[1])
        self._build_settings_page(self.pages[2])
        self._build_diagnostic_page(self.pages[3])
        self.observation = ObservationPage(self.pages[4], self._refresh_observation, self._back_to_routes,
                                           self._copy_observations)
        self.observation.pack(fill="both", expand=True)
        self._themed_widgets.append(self.observation)
        self.home = HomePage(self.pages[5], self._home_action)
        from traffic_panel import Meter
        self.traffic = Meter()
        self.home.surface.slot = self.views.home_service
        self.home.surface.remember = self._remember_service
        self.home.surface.set_dashboard(self.views.values.get('dashboard', 'orbit'))
        self.home.surface.traffic_mode = self.views.values['traffic']
        self.home.surface.route_first = self.views.values['layout'] == 'routes'
        self.home.pack(fill="both", expand=True)
        self._themed_widgets.append(self.home)
        from orbit_view import install_dashboard
        install_dashboard(self)

        # 底部状态条（Material 3 圆角提示条）
        self.status_bar = CardFrame(self.main_area, padx=12, pady=7)
        self.status_bar.pack(side="bottom", fill="x", pady=(10, 0), before=self.page_host)
        self._themed_widgets.append(self.status_bar)
        self.status = tk.StringVar(value=warning or "等待连接")
        self.recovery_button = PillButton(self.status_bar.body, text="一键修复", command=self.recover,
                                          variant="tonal", padx=10, pady=5)
        self.recovery_button.pack(side="right", padx=(8, 0))
        self._themed_widgets.append(self.recovery_button)
        self.status_label = tk.Label(
            self.status_bar.body, textvariable=self.status, font=FONT_SM, anchor="w", justify="left"
        )
        self.status_label.pack(side="left", fill="x", expand=True)
        self._status_wrap_job = None
        self._pending_status_width = 0
        self._last_status_width = -1
        self.status_label.bind("<Configure>", self._schedule_status_wrap)
        self._watch_value(self.status, self._plain_status_changed)

    def _first_page(self):
        key = self.views.values['start']
        return {'home':5, 'library':self.inventory.index, 'groups':0,
                'sources':6}.get(key, 5)

    def _arrange_navigation(self):
        for nav in self.nav_items:
            nav.pack_forget()
        order = [5, 0, self.inventory.index]
        order.append(6)
        order.extend((4, 1, 3, 2))
        for index, key in enumerate(order, 1):
            item = self.nav_items[key]
            item.full_title = item.text_lbl.cget('text')
            item.pack(fill='x', pady=(9 if key == 4 else 0, 0))
            # Tk traverses siblings in stacking order, not pack order.
            item.lift()
            self.root.bind(f'<Control-Key-{index}>', lambda e, nav=item: (nav._command(), 'break')[1])
        self.rail_foot.lift()
        self.root.bind('<Control-comma>', self._shortcut_appearance)
        self.root.bind('<Control-q>', self._confirm_exit)
        self.outer.bind('<Configure>', self._fit_rail)

    def _confirm_exit(self, _=None):
        if not self.root.winfo_viewable():
            return 'break'
        if self._has_inventory_draft() or self.downloading_update:
            self.exit_app()
            return 'break'
        note = ('将断开独立代理并还原由本软件接管的系统代理。' if self.independent and self.backend.core
                else '监控和自动切换会停止。')
        if messagebox.askyesno('退出节点监控',note+'要保存并退出吗？',parent=self.root,default='no'):
            self.exit_app()
        return 'break'

    def _fit_rail(self, event):
        if event.widget != self.outer:
            return
        w, h = event.width/self.scale, event.height/self.scale
        narrow, tiny = w < 716, w < 565
        # At 125% a 900px window still fits full rail captions, provided
        # some of the side padding goes to the six group cards.
        laptop = 716 <= w < 866
        short, low = h < 190+46*len(self.nav_items), h < 389
        roomy = w >= 1220 and h >= 700
        state = narrow, tiny, short, low, roomy, laptop
        if state == getattr(self, '_rail_layout', None):
            return
        self._rail_layout = state
        rail_width = 82 if tiny else 127 if narrow else 144 if laptop else 210 if roomy else 182
        self.rail.configure(width=round(rail_width*self.scale))
        self.brand.configure(padx=7 if narrow or laptop else 23 if roomy else 14,
                             pady=6 if low else 13 if short else 28 if roomy else 16)
        if tiny:
            self.brand_text.pack_forget()
            self.brand_icon_lbl.pack_configure(expand=True)
        else:
            self.brand_icon_lbl.pack_configure(expand=False)
            self.brand_text.pack(side='left',padx=(6 if narrow or laptop else 10,0),fill='x')
        self.brand_title.configure(font=FONT_BOLD if narrow or laptop else FONT_TITLE)
        if narrow:
            self.brand_sub.pack_forget()
        else:
            self.brand_sub.pack(anchor='w')
        short_titles = {0:'策略', 1:'日志', 2:'设置', 3:'自查', 4:'趋势', 5:'首页',
                        self.inventory.index:'节点'}
        short_titles[6] = '订阅'
        for i,item in enumerate(self.nav_items):
            item.pill.pack_configure(padx=5 if narrow else 14 if roomy else 10,
                                     pady=1 if low else 4 if roomy else 2)
            item.icon_lbl.pack_configure(padx=(14 if tiny else 11 if narrow else 16,0),
                                         pady=5 if short else 13 if roomy else 10)
            item.text_lbl.configure(text=short_titles[i] if tiny else item.full_title)
            item.text_lbl.pack_configure(padx=(6 if narrow else 10,6),pady=3 if low else 5 if short else 8)
        self.rail_foot.configure(padx=6 if narrow or laptop else 12,pady=5 if low else 12)
        self.rail_countdown_lbl.configure(wraplength=max(80, round(rail_width*self.scale) - (34 if laptop else 54)))
        if short or narrow:
            self.rail_status_card.pack_forget()
        elif not self.rail_status_card.winfo_manager():
            self.rail_status_card.pack(fill='x', pady=(0,10), before=self.theme_toggle_btn)
        self.theme_toggle_btn.set_text('主题' if tiny else getattr(self, '_theme_text', '跟随系统'))
        self.main_area.configure(padx=9 if narrow else 12 if laptop else 28 if roomy else 16,pady=7 if low else 14)
        self._compact_groups = laptop or narrow
        font = FONT_BOLD if self._compact_groups else FONT_METRIC
        self.hero_delay_lbl.configure(font=font)
        self._delay_reserve = self._measure_hero(font, "参考 88888 ms") + 4
        self._short_monitor = low or narrow and short
        self._queue_hero()
        self._layout_node_toolbar()
        self._show_page_header()

    def _sync_home_brand(self):
        if not hasattr(self, 'brand_icon_lbl'):
            return  # Preferences can be applied before the sidebar is mounted.
        use_orbit = self.views.values.get('dashboard', 'orbit') != 'classic'
        if getattr(self, '_orbit_mark', None) == use_orbit:
            return
        from orbit_art import rail_mark
        size = max(34, round(40 * self.scale))
        image = rail_mark(size) if use_orbit else render_app_icon("brand", size=size)
        self.brand_img = ImageTk.PhotoImage(image, master=self.root)
        self.brand_icon_lbl.configure(image=self.brand_img)
        self._orbit_mark = use_orbit

    def _show_page_header(self):
        # The header travels with the retained policy panel. Detaching it
        # would resize the table twice and redraw every row on each return.
        if self.active_page != 0:
            if self._policy_layer not in self._page_deck.layers or not self._policy_layer.winfo_viewable():
                self.hero_card.pack_forget()
        elif not self.hero_card.winfo_manager():
            before = self.pages[0] if self.pages[0].winfo_manager() == "pack" else None
            self.hero_card.pack(fill="x", pady=(0, 12), before=before)

    def _shortcut_appearance(self, _=None):
        if self.active_page != 2 or self._settings_key != 'appearance' or self.config_read_failed:
            self.select_page(2, settings_section='appearance')
        if self.active_page == 2 and self._settings_key == 'appearance':
            self.settings_scroll.takeover()
            self.settings_scroll.canvas.yview_moveto(0)
            self.theme_seg.focus_set()
        return 'break'

    def _remember_service(self, slot):
        from standalone.sources import Problem
        try:
            self.views.remember_service(slot)
            self._sync_view_undo()
        except Problem as exc:
            self.display(str(exc), '#deab22')

    def _view_settings(self, parent, columns):
        start = [('home','首页'), ('groups','策略组'), ('library','全部节点')]
        start.append(('sources','订阅'))
        for key, label, choices in (
            ('accent', '强调色', [('blue','海蓝'),('jade','青松'),('iris','鸢尾'),('amber','琥珀')]),
            ('start', '启动时打开', start),
            ('dashboard', '首页样式', DASHBOARD_STYLES),
            ('layout', '首页顺序', [('usage','订阅在前'),('routes','线路在前')]),
            ('traffic', '首页流量', [('off','关闭'),('rates','速率'),('graph','速率与曲线')]),
            ('view', '全部节点视图', [('cards','卡片'),('list','列表')]),
            ('density', '全部节点间距', [('normal','舒展'),('compact','紧凑')]),
            ('gesture', '全部节点切换方式', [('double','双击切换'),('single','单击切换')]),
        ):
            line = tk.Frame(columns.left if key in ('accent', 'start') else columns.right, bd=0)
            line.pack(fill='x', pady=5)
            self._card_frames.append(line)
            if key == 'layout':
                pref = tk.Frame(columns.right, bd=0)
                pref.pack(fill='x', pady=5)
                self._card_frames.append(pref)
                service_label = tk.Label(pref, text='首页默认服务', font=FONT, anchor='w')
                service_label.pack(side='left')
                self._text_labels.append(service_label)
                self.service_keys = ('last', *ROUTE_ORDER)
                choices_text = ('记住上次浏览', *(HOME_NAMES[s] for s in ROUTE_ORDER))
                self.service_combo = ttk.Combobox(pref, state='readonly', width=16, values=choices_text)
                self.service_combo.pack(side='right')
                self.service_combo.current(self.service_keys.index(self.views.values['focus']))
                self.service_combo.bind('<MouseWheel>', lambda _:'break')
                self.service_combo.bind('<<ComboboxSelected>>', lambda _:
                    self.set_view_option('focus', self.service_keys[self.service_combo.current()]))
            control = SegmentedControl(line, choices, value=self.views.values[key],
                                       command=partial(self.set_view_option, key),
                                       allow_reselect=key == 'dashboard')
            control.pack(side='right')
            self._themed_widgets.append(control)
            self.view_controls[key] = control
            text = tk.Label(line, text=label, font=FONT, anchor='w')
            text.pack(side='left')
            self._text_labels.append(text)
        actions = tk.Frame(parent, bd=0)
        actions.pack(fill='x', pady=5)
        self._card_frames.append(actions)
        reset = PillButton(actions, text='重置视图', command=lambda:self.set_view_option('reset'),
                           variant='tonal', padx=10, pady=5)
        reset.pack(side='right')
        self.view_undo = PillButton(actions, command=lambda:self.set_view_option('undo'),
                                    variant='tonal', padx=10, pady=5)
        self.view_undo.pack(side='right', padx=(0, 6))
        self._themed_widgets.extend((reset, self.view_undo))
        self._sync_view_undo()
        note = tk.Label(parent, text='星轨使用流畅动效，轻量版使用原生绘制，经典版保留旧布局。'
                        '\nCtrl + 数字 切页    Ctrl + F 搜索    Ctrl + , 外观',
                        font=FONT_SM, anchor='w', justify='left')
        note.pack(fill='x', pady=(0, 5))
        note.bind('<Configure>', lambda e: note.configure(wraplength=max(100, e.width-6)))
        self._muted_labels.append(note)

    def _sync_view_undo(self):
        if not hasattr(self, 'view_undo'):
            return
        labels = {'accent':'强调色', 'start':'启动页', 'layout':'首页顺序', 'traffic':'流量显示', 'dashboard':'首页样式',
                  'focus':'默认服务', 'last_service':'服务记忆', 'gesture':'切换方式',
                  'view':'节点视图', 'density':'节点间距', 'sort':'排序', 'reset':'重置'}
        key = self.views.undo_key
        self.view_undo.configure(text='撤销' + labels.get(key, '视图调整'),
                                 state='normal' if key else 'disabled')

    def use_card_layout(self):
        if not messagebox.askyesno('使用星轨与卡片布局',
                '启动页改为星轨首页，策略组与全部节点使用卡片，强调色改为鸢尾。'
                '在首页显示实时流量曲线，数据来自本机代理。\n\n'
                '保留明暗主题、收藏、订阅和网络设置。继续吗？', parent=self.root,default='no'):
            return
        if self.set_view_option('cards_home'):
            self.switch_view_mode('cards')
            if self.s.view_mode == 'cards':
                self.select_page(5)
                self.display('已应用星轨与卡片布局。','#219b67')

    def _sync_dashboard_retry(self):
        control = self.view_controls.get('dashboard')
        if control is not None:
            view = getattr(self.home, 'accelerator', None)
            labels = dict(DASHBOARD_STYLES)
            if view and view.blocked and self.views.values['dashboard'] == 'orbit':
                labels['orbit'] = '重试星轨'
            control.set_labels(labels)

    def set_view_option(self, key, value=None):
        if key == 'dashboard' and value == self.views.values[key]:
            # Fallback is temporary. A direct retry must not write the same
            # preference again or displace the user's last undoable change.
            view = getattr(self.home, 'accelerator', None)
            if value == 'orbit' and view and view.retry():
                self._sync_dashboard_retry()
                self.select_page(5)
            return True
        from standalone.sources import Problem
        recovered = False
        previous_service = self.views.home_service
        try:
            if key == 'reset' and self.views.warning:
                if not messagebox.askyesno('重建视图偏好',
                        '无法读取原偏好。将保留原文件备份，重新创建默认布局。原收藏和方案暂时不可用。'
                        '订阅和网络设置不受影响。继续吗？', parent=self.root, default='no'):
                    return False
                self.views.recover()
                recovered = True
            elif key == 'reset':
                if not messagebox.askyesno('重置视图',
                        '将重置强调色、启动页、首页显示和全部节点的视图、间距、排序及切换方式。'
                        '保留界面主题、策略组视图、收藏和节点方案。继续吗？',
                        parent=self.root, default='no'):
                    return False
                self.views.reset()
            elif key == 'cards_home':
                self.views.cards_home()
            elif key == 'undo':
                self.views.undo()
            else:
                self.views.set(key, value)
        except Problem as exc:
            self.display(str(exc), '#deab22')
            ok = False
        else:
            ok = True
        options = self.views.values
        for k, control in self.view_controls.items():
            control.set(options[k])
        self.service_combo.current(self.service_keys.index(options['focus']))
        self._sync_view_undo()
        if ok and (key in ('reset', 'focus') or
                   (key == 'undo' and previous_service != self.views.home_service)):
            if self.home.surface.model:
                self.home.surface.activate('pick/' + self.views.home_service)
            else:
                self.home.surface.slot = self.views.home_service
        if recovered and hasattr(self,'view_warning'):
            self.view_warning.pack_forget()
        self.home.surface.set_dashboard(options.get('dashboard', 'orbit'))
        self._sync_home_brand()
        if hasattr(self.home, 'accelerator'):
            self.home.accelerator.preference_changed()
            self._sync_dashboard_retry()
        self.home.surface.route_first = options['layout'] == 'routes'
        self.home.surface.traffic_mode = options['traffic']
        self.traffic.poll(self)
        if self.root._desktop_accent != options['accent']:
            self.root._desktop_accent = options['accent']
            self.apply_theme(self.effective_theme)
            if ok and key == "accent" and not self._initializing:
                self._toast("appearance", "已更换强调色", "success", self._new_action("accent"))
        self.inventory.options_changed()
        self.home.surface._schedule_paint()
        if ok and self.active_page == 2:
            note = ('已备份原文件并重建视图偏好。' if recovered else
                    '已重置视图，收藏和方案均已保留。' if key == 'reset' else
                    '已撤销上次视图调整。' if key == 'undo' else '视图偏好已保存。')
            self.display(note, '#219b67')
        return ok

    def _queue_hero(self, *args):
        # Configure supplies one event. Variable traces supply three arguments.
        resizing = len(args) == 1
        if not resizing:
            self._hero_ink_pending = True
        if self._hero_labels_job is None and not getattr(self, "_visual_hidden", False):
            self._hero_labels_job = (self.root.after(24, self._fit_hero) if resizing
                                     else self.root.after_idle(self._fit_hero))

    def _set_patrol_summary(self, total, switches, problems, unknown, skipped):
        if total:
            self._route_summary_widths = (
                f"{total} 路独立巡检 · {switches} 次切换 · {problems} 个异常"
                + (f" · {unknown} 组待确认" if unknown else ""),
                f"巡检 {total} · 切换 {switches} · 异常 {problems}"
                + (f" · 待确认 {unknown}" if unknown else ""),
                f"巡检{total} 切换{switches} 异常{problems}"
                + (f" 待定{unknown}" if unknown else ""),
            )
            self.summary.set(self._route_summary_widths[0])
        else:
            self._route_summary_widths = ()
            self.summary.set(f"{skipped} 组等待重试" if skipped else "本轮没有可测速的策略组")

    def _fit_hero(self):
        self._hero_labels_job = None
        width = self.hero_card.body.winfo_width()
        if self._hero_ink_pending:
            self._hero_ink_pending = False
            self._set_latency_ink()
        if width < 2:
            return
        # Switching from an unsampled node to a measured/reference value
        # must not move the actions and the entire group grid down a row.
        right = self.hero_right.winfo_reqwidth()
        if getattr(self, "_delay_reserve", 0):
            right += max(0, self._delay_reserve - self.hero_delay_lbl.winfo_reqwidth())
        left = 140 if getattr(self, "_compact_groups", False) else 200
        compact = width < max(round(500*self.scale), right + round(self.scale * left))
        thin = compact and getattr(self, '_short_monitor', False)
        if thin != getattr(self, '_hero_thin', False):
            self._hero_thin = thin
            if thin:
                self.hero_left.pack_forget()
            else:
                self.hero_left.pack(side="left", fill="x", expand=True)
            self._hero_compact = None
        if compact != self._hero_compact:
            self._hero_compact = compact
            self.hero_right.pack_configure(side="bottom" if compact else "right",
                                           fill="x" if compact else "none",
                                           padx=0 if compact else (12, 0),
                                           pady=(8, 0) if compact and not thin else 0)
        if thin:
            return
        for widget, var, font in ((self.hero_node_lbl, self.hero_node_var, FONT_HERO),
                                  (self.hero_sub_lbl, self.summary, FONT_SM)):
            measure = partial(self._measure_hero, font)
            width = widget.winfo_width()-8
            source = var.get()
            choices = getattr(self, '_route_summary_widths', ())
            if var is self.summary and choices and choices[0] == source:
                source = next((line for line in choices if measure(line) <= width), choices[-1])
            value = fit_text(measure, source, width, tail=True)
            if widget.cget("text") != value:
                widget.configure(text=value)

    def _schedule_status_wrap(self, event):
        self._pending_status_width = int(event.width)
        if self._status_wrap_job is None and not getattr(self, "_visual_hidden", False):
            self._status_wrap_job = self.root.after(38, self._apply_status_wrap)

    def _apply_status_wrap(self):
        self._status_wrap_job = None
        width = self._pending_status_width
        if width <= 0 or width == self._last_status_width:
            return
        self._last_status_width = width
        self.status_label.configure(wraplength=max(96, width - 4))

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
        self._controls_sizes = {}
        self._controls_focus = None
        page.bind("<Configure>", self._queue_controls_size, add="+")
        self.monitor_controls.inner.bind("<Configure>", self._queue_controls_size, add="+")
        route_card = CardFrame(self.monitor_controls.inner, padx=10, pady=4)
        self._route_top_inset = route_card.inset_y
        route_card.pack(fill="x", pady=(0, 3))
        self._themed_widgets.append(route_card)
        # Opening a panel must not move its toggle onto a region checkbox.
        # Keep all three disclosure buttons outside the scrolling content.
        route_head = self.route_head = tk.Frame(page, bd=0)
        self._route_head_gap = 4
        route_head.pack(fill="x", pady=(0, self._route_head_gap), before=self.monitor_controls)
        route_head.bind("<Configure>", self._queue_controls_size, add="+")
        self._bg_frames.append(route_head)
        route_title = tk.Label(route_head, text="流量去向", font=FONT_BOLD, anchor="w")
        route_title.pack(side="left", padx=(6, 0))
        self._bg_text_labels.append(route_title)
        self.probe_selector_btn = PillButton(
            route_head, text="国产测速 ▸", command=self.open_probe_selector,
            variant="tonal", padx=10, pady=4,
        )
        # Tk label widths use the font's zero glyph as one unit. Reserve the
        # larger caption so neither the active button nor its neighbours move.
        measure = partial(self._measure_hero, FONT_SM)
        digits = max(3, len(str(len(self.s.domestic_domains))))
        longest = max(measure(f"国产测速 · 已选 {'8' * digits} ▸"), measure("收起国产测速 ▾"))
        self.probe_selector_btn.label.configure(width=math.ceil(longest / max(1, measure("0"))))
        self.probe_selector_btn.pack(side="right")
        self._themed_widgets.append(self.probe_selector_btn)
        self.app_routes = AppRoutesPane(self, route_card.body, route_head)
        self.policy_toggle = PillButton(
            route_head, text="策略与地区 ▸", command=self._toggle_policy_controls,
            variant="tonal", padx=10, pady=4)
        self.policy_toggle.pack(side="right", padx=(0, 2))
        self._themed_widgets.append(self.policy_toggle)
        route_hint = tk.Label(
            route_head, text="单击查看节点   ·   右键看趋势", font=(FONT_FAMILY, 8), anchor="w"
        )
        self._bg_muted_labels.append(route_hint)

        def fit_route_hint(event):
            needed = (route_title.winfo_reqwidth() + self.probe_selector_btn.winfo_reqwidth()
                      + self.policy_toggle.winfo_reqwidth() + self.app_routes.toggle.winfo_reqwidth()
                      + route_hint.winfo_reqwidth() + round(48 * self.scale))
            if event.width < needed:
                if route_hint.winfo_manager():
                    route_hint.pack_forget()
            elif not route_hint.winfo_manager():
                route_hint.pack(side="left", padx=(12, 0))
        route_head.bind("<Configure>", fit_route_hint, add="+")
        self.route_grid = route_grid = tk.Frame(route_card.body, bd=0)
        route_grid.pack(fill="x")
        self._card_frames.append(route_grid)
        self.route_cards = {}
        for slot in ROUTE_ORDER:
            card = RouteStatusCard(
                route_grid, slot, ROUTE_SPECS[slot]["title"],
                command=(lambda: self.focus_route("other", open_apps=False)) if slot == "other"
                else lambda key=slot: self.focus_route(key),
                inspect=lambda key=slot: self.open_observation(key),
            )
            self.route_cards[slot] = card
            self._themed_widgets.append(card)
        self.quality_card = RouteStatusCard(
            route_grid, "quality", "节点质量", command=self.toggle_quality_panel,
        )
        self._themed_widgets.append(self.quality_card)
        self.quality_panel = tk.Frame(route_card.body, bd=0)
        self._card_frames.append(self.quality_panel)
        self.quality_detail_var = tk.StringVar(value="测满 3 轮给初评分，5 轮后显示正式评分。")
        quality_detail = tk.Label(
            self.quality_panel, textvariable=self.quality_detail_var,
            font=FONT_SM, anchor="w", justify="left", wraplength=780,
        )
        quality_detail.pack(fill="x", pady=(4, 5))
        self._wrap_text(quality_detail)
        self._text_labels.append(quality_detail)
        quality_actions = tk.Frame(self.quality_panel, bd=0)
        quality_actions.pack(fill="x")
        self._card_frames.append(quality_actions)
        self.quality_run_btn = PillButton(
            quality_actions, text="评估节点", command=self.launch_quality_evaluation,
            variant="tonal", padx=10, pady=4,
        )
        self.quality_run_btn.pack(side="left")
        self._themed_widgets.append(self.quality_run_btn)
        self.quality_select = ttk.Combobox(quality_actions, state='readonly', font=FONT_SM, width=16)
        self.quality_select.pack(side='left', fill='x', expand=True, padx=8)
        self.quality_select.bind('<<ComboboxSelected>>', self._choose_quality_subject)
        self.quality_select.bind('<MouseWheel>', lambda _: 'break')
        self._quality_subject = self._quality_options = None
        self.quality_fold_btn = PillButton(
            quality_actions, text="收起详情", command=self.toggle_quality_panel,
            variant="ghost", padx=10, pady=4,
        )
        self.quality_fold_btn.pack(side="left", padx=(6, 0))
        self._themed_widgets.append(self.quality_fold_btn)
        self._set_quality_panel_visibility()
        self._route_dense = False
        self._route_layout_columns = 0
        self._route_layout_job = None
        route_grid.bind("<Configure>", self._schedule_route_grid_layout)
        self._apply_route_grid_layout()

        self.probe_panel = tk.Frame(route_card.body, bd=0)
        self._card_frames.append(self.probe_panel)
        probe_scope = tk.Label(
            self.probe_panel, text="勾选项只用于测速和自查，国产模型仍按原规则直连。",
            font=(FONT_FAMILY, 8), anchor="w",
        )
        probe_scope.pack(fill="x", pady=(3, 0))
        self._wrap_text(probe_scope)
        self._muted_labels.append(probe_scope)
        probe_grid = self._probe_grid = tk.Frame(self.probe_panel, bd=0)
        probe_grid.pack(fill="x", pady=(4, 2))
        self._card_frames.append(probe_grid)
        short_labels = {
            "deepseek": "DeepSeek", "kimi": "Kimi", "zhipu": "智谱", "qwen": "通义",
            "modelscope": "ModelScope", "baidu": "千帆", "doubao": "豆包",
            "hunyuan": "混元", "minimax": "MiniMax", "stepfun": "阶跃",
            "spark": "星火", "siliconflow": "SiliconFlow", "baichuan": "百川",
            "lingyi": "零一", "sensenova": "商汤", "modelbest": "面壁", "infini": "无问芯穹",
        }
        for key, _label, _domains in DOMESTIC_PROVIDERS:
            var = tk.BooleanVar(value=False)
            self.domestic_probe_vars[key] = var
            chip = FilterChip(
                probe_grid, short_labels[key],
                command=lambda _text, provider=key: self.toggle_domestic_provider(provider),
            )
            chip.provider_label = short_labels[key]
            self.domestic_probe_chips[key] = chip
            self._themed_widgets.append(chip)
        self.custom_probe_var = tk.BooleanVar(value=False)
        self.domestic_probe_vars["custom"] = self.custom_probe_var
        custom_chip = FilterChip(
            probe_grid, "自定义", command=lambda _text: self.toggle_domestic_provider("custom")
        )
        self.domestic_probe_chips["custom"] = custom_chip
        self._themed_widgets.append(custom_chip)
        self._probe_columns = 0
        self._layout_probe_chips(probe_grid)
        probe_grid.bind("<Configure>", lambda e: self._layout_probe_chips(probe_grid), add="+")
        # A partial provider count can change width without resizing the panel.
        for chip in self.domestic_probe_chips.values():
            chip.bind("<Configure>", lambda e: self._layout_probe_chips(probe_grid), add="+")
        probe_actions = tk.Frame(self.probe_panel, bd=0)
        probe_actions.pack(fill="x", pady=(3, 0))
        self._card_frames.append(probe_actions)
        for text, mode in (("全选域名", "all"), ("推荐项", "recommended"), ("清空", "none")):
            button = PillButton(
                probe_actions, text=text,
                command=lambda value=mode: self.select_domestic_probe_preset(value),
                variant="ghost", padx=8, pady=3,
            )
            self.probe_preset_buttons.append(button)
            self._themed_widgets.append(button)
        timeout_label = tk.Label(probe_actions, text="测速超时", font=FONT_SM)
        self._muted_labels.append(timeout_label)
        self.probe_timeout = ttk.Combobox(probe_actions, values=("4 秒", "8 秒", "15 秒", "30 秒"),
                                          width=6, state="readonly")
        self.probe_timeout.bind("<<ComboboxSelected>>", self._change_probe_timeout)
        self.monitor_controls.protect_combobox(self.probe_timeout)
        probe_count = tk.Label(
            probe_actions, textvariable=self.domestic_probe_count,
            font=(FONT_FAMILY, 8), anchor="e",
        )
        self._flow_controls(probe_actions, (tuple(self.probe_preset_buttons),
                                           (timeout_label, self.probe_timeout), (probe_count,)))
        self._muted_labels.append(probe_count)

        self.direct_note = tk.StringVar()
        footer = tk.Frame(self.probe_panel, bd=0)
        self._card_frames.append(footer)
        footer.pack(fill="x", pady=(4, 3))
        footer.columnconfigure(0, weight=1)
        direct_note = tk.Label(footer, textvariable=self.direct_note, font=FONT_SM, anchor="w")
        direct_note.grid(row=0, column=0, sticky="ew")
        self._wrap_text(direct_note)
        self._muted_labels.append(direct_note)
        repair_bar = tk.Frame(footer, bd=0)
        self._card_frames.append(repair_bar)
        self.repair_direct_btn = PillButton(repair_bar, text="修复并复测", variant="tonal", padx=9, pady=4,
                                            command=lambda: self.recover("domestic"))
        self.repair_minimax_btn = PillButton(repair_bar, text="核对直连规则…", variant="tonal", padx=9,
                                             pady=4, command=lambda: self.recover("minimax"))
        self._themed_widgets.extend((self.repair_direct_btn, self.repair_minimax_btn))
        self.repair_direct_btn.grid(row=0, column=0, sticky="w")
        # Selecting the first provider must not push the action below the viewport.
        footer.rowconfigure(0, minsize=self.repair_direct_btn.winfo_reqheight())
        footer.bind("<Configure>", self._fit_direct_actions, add="+")
        self._refresh_domestic_probe_vars()
        self._set_probe_panel_visibility()

        # 策略与地区控制卡片
        self._policy_card = ctrl_card = CardFrame(self.monitor_controls.inner, padx=10, pady=6)
        self._themed_widgets.append(ctrl_card)
        cb = ctrl_card.body

        # Row 1: 快捷对象 + 策略组选择
        self.group_head = row1 = tk.Frame(cb, bd=0)
        row1.pack(fill="x", pady=(0, 8))
        self._card_frames.append(row1)
        lbl_g = tk.Label(row1, text="查看策略组", font=FONT_BOLD, width=10, anchor="w")
        lbl_g.pack(side="left")
        self._text_labels.append(lbl_g)

        self.group = ttk.Combobox(row1, state="readonly")
        self.group.set(self.s.group)
        self.group.pack(side="left", fill="x", expand=True, padx=(6, 0))
        self.group.bind("<<ComboboxSelected>>", self.select_group)
        self.monitor_controls.protect_combobox(self.group)
        from source_priority import SourcePriorityPanel
        self.source_priority = SourcePriorityPanel(cb, self, on_saved=self.render)
        self._priority_toggle = PillButton(row1, text="主备来源 ▾", command=self._toggle_priority,
                                           variant="tonal", padx=9, pady=3)
        self._themed_widgets.append(self._priority_toggle)
        self._priority_toggle.pack(side="right", padx=(6, 0), before=self.group)

        # Row 2: 选点策略（SegmentedControl）
        row2 = tk.Frame(cb, bd=0)
        row2.pack(fill="x", pady=(0, 8))
        self._card_frames.append(row2)
        lbl_m = tk.Label(row2, text="选点策略", font=FONT_BOLD, width=10, anchor="w")
        self._text_labels.append(lbl_m)
        self.mode_seg = SegmentedControl(
            row2,
            [(m, MODE_LABELS[m]) for m in MODES],
            value=active_mode(self.s),
            command=self.select_mode,
            bg_key="card",
        )
        self._themed_widgets.append(self.mode_seg)

        self.mode_desc_var = tk.StringVar()
        self.mode_desc_lbl = tk.Label(row2, textvariable=self.mode_desc_var, font=(FONT_FAMILY, 8), anchor="w",
                                      justify="left", wraplength=int(230 * self.scale))
        self._mode_flow = self._flow_controls(row2, ((lbl_m,), (self.mode_seg,), (self.mode_desc_lbl,)))
        self._muted_labels.append(self.mode_desc_lbl)
        self._refresh_mode_desc()

        timing_row = tk.Frame(cb, bd=0)
        timing_row.pack(fill="x", pady=(0, 5))
        self._card_frames.append(timing_row)
        timing_label = tk.Label(timing_row, text="本组巡检", font=FONT_BOLD, width=10, anchor="w")
        timing_parts = [(timing_label,)]
        self._text_labels.append(timing_label)
        for key, label, width in (
            ("interval", "间隔（秒）", 6),
            ("threshold", "延迟上限（ms）", 7),
            ("speed_delta", "最小降幅（ms）", 6),
        ):
            label_widget = tk.Label(timing_row, text=label, font=FONT_SM)
            self._text_labels.append(label_widget)
            var = tk.StringVar()
            self.group_timing_vars[key] = var
            entry = ttk.Entry(timing_row, textvariable=var, width=width)
            timing_parts.append((label_widget, entry))
            entry.bind("<Return>", lambda _event: self.save_group_timing())
            entry.bind("<FocusOut>", lambda _event: self.save_group_timing(quiet=True))
            self._watch_value(var, self._group_timing_changed)
        self.group_timing_button = PillButton(
            timing_row, text="保存", command=self.save_group_timing,
            variant="tonal", padx=10, pady=4,
        )
        timing_parts[-1] += (self.group_timing_button,)
        self._flow_controls(timing_row, timing_parts)
        self._themed_widgets.append(self.group_timing_button)
        self.group_timing_state = tk.StringVar()
        timing_state = tk.Label(cb, textvariable=self.group_timing_state, font=(FONT_FAMILY, 8), anchor="w",
                                justify="left", wraplength=int(540 * self.scale))
        timing_state.pack(fill="x", pady=(0, 5))
        self._wrap_text(timing_state)
        self._muted_labels.append(timing_state)
        self._refresh_group_timing()

        # Row 3: 候选国家 / 地区 FilterChips
        self.region_head = row3_head = tk.Frame(cb, bd=0)
        row3_head.pack(fill="x", pady=(2, 4))
        self._card_frames.append(row3_head)
        lbl_r = tk.Label(row3_head, text="候选地区", font=FONT_BOLD, anchor="w")
        self.region_title = lbl_r
        self._text_labels.append(lbl_r)
        self.stats = tk.StringVar(value="等待连接")
        stats_lbl = tk.Label(row3_head, textvariable=self.stats, font=FONT_SM)
        stats_lbl.configure(wraplength=round(250 * self.scale), justify="left")
        self._muted_labels.append(stats_lbl)

        self.bulk_buttons = []
        for label, value in [("全选", True), ("清空", False)]:
            btn = PillButton(
                row3_head, text=label, command=lambda v=value: self.select_all(v),
                variant="ghost", padx=8, pady=2,
            )
            self.bulk_buttons.append(btn)
            self._themed_widgets.append(btn)

        self._region_flow = self._flow_controls(row3_head, ((lbl_r, *self.bulk_buttons), (stats_lbl,)),
            visible=lambda w: w not in self.bulk_buttons or not getattr(self, '_hide_bulk', False))
        self.chip_grid = tk.Frame(cb, bd=0)
        self.chip_grid.pack(fill="x", pady=(2, 0))
        self._card_frames.append(self.chip_grid)
        self._region_wrap_job = None
        self._pending_region_width = 0
        self._region_columns = 0
        self.chip_grid.bind("<Configure>", self._schedule_wrap_regions)

        # 搜索框占满可用空间，窄窗口下其余操作换到第二行。
        tools = self.node_toolbar = tk.Frame(page, bd=0)
        self._toolbar_gap = 4
        tools.pack(fill="x", pady=(0, self._toolbar_gap))
        self._bg_frames.append(tools)

        self.search_box = tk.Frame(tools, bd=0)
        actions = self.node_actions = tk.Frame(tools, bd=0)
        self._bg_frames.extend((self.search_box, actions))
        self._toolbar_compact = None
        self.search = tk.StringVar()
        search_label = tk.Label(self.search_box, text="搜索", font=FONT_SM)
        search_label.pack(side="left", padx=(0, 6))
        self._bg_muted_labels.append(search_label)
        self.search_entry = ttk.Entry(self.search_box, textvariable=self.search, width=6)
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.search_entry.bind("<Escape>", self._escape)
        self._search_job = None
        self._watch_value(self.search, self._queue_search)

        self.clear_search_btn = PillButton(
            self.search_box, text="清空", command=self._clear_node_search, variant="ghost", padx=5, pady=4
        )
        self.clear_search_btn.pack(side="left", padx=(4, 2))
        self.clear_search_btn.configure(state="disabled")
        self.locate_btn = PillButton(
            self.search_box, text="定位当前", command=self.locate_current, variant="tonal", padx=8, pady=4)
        self.locate_btn.pack(side="left", padx=(0, 7))
        self._themed_widgets.extend((self.clear_search_btn, self.locate_btn))

        self.sort_seg = SegmentedControl(
            actions,
            [("delay", "延迟 ↑"), ("quality", "质量"), ("name", "名称"), ("region", "地区")],
            value=self.sort_key,
            command=self.sort,
            bg_key="bg",
            allow_reselect=True,
        )
        self._themed_widgets.append(self.sort_seg)

        self.hide_timeout_var = tk.BooleanVar(value=self.s.hide_timeout)
        ht_box = tk.Frame(actions, bd=0)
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
        self._timeout_controls = ht_box
        self._actions_stacked = None
        self._themed_widgets.append(self.view_seg)
        self._toolbar_folding = self._toolbar_open = False
        self.view_toggle = PillButton(tools, text="排序 / 视图 ▸", command=self._toggle_toolbar,
                                      variant="tonal", padx=7, pady=4)
        self._themed_widgets.append(self.view_toggle)

        self._layout_node_toolbar()
        tools.bind("<Configure>", self._layout_node_toolbar, add="+")

        # 节点展示区域（卡片 + 列表双视图）
        self.node_host = tk.Frame(page, bd=0)
        self.node_host.pack(fill="both", expand=True)
        self._bg_frames.append(self.node_host)
        empty = self.node_empty = tk.Frame(self.node_host, bd=0)
        self._bg_frames.append(empty)
        middle = tk.Frame(empty, bd=0)
        middle.place(relx=.5, rely=.5, relwidth=.98, anchor="center")
        self._bg_frames.append(middle)
        self.empty_note = tk.Label(middle, font=FONT_SM, bd=0, anchor="center")
        self.empty_note.pack(fill="x", pady=(0, 4))
        self._wrap_text(self.empty_note)
        self._bg_muted_labels.append(self.empty_note)
        actions = tk.Frame(middle, bd=0)
        actions.pack()
        self._bg_frames.append(actions)
        self.empty_action = PillButton(actions, text="", command=self._resolve_empty_nodes,
                                       variant="tonal", padx=9, pady=3)
        self.empty_action.pack(side="left")
        self.manual_pick_action = PillButton(actions, text="手动选点", command=lambda: self.inventory.pick_live(),
                                             variant="tonal", padx=9, pady=3)
        self._themed_widgets.extend((self.empty_action, self.manual_pick_action))
        self._empty_reason = ""
        self._reveal_current = None

        self.card_grid = NodeCardGrid(
            self.node_host,
            on_switch=self.manual_node,
            on_copy=self.copy_node_name,
            on_stale=self._node_list_changed,
        )
        self._themed_widgets.append(self.card_grid)

        self.table_card = CardFrame(self.node_host, padx=1, pady=1, table_inset=True)
        self._themed_widgets.append(self.table_card)
        self.table = ttk.Treeview(
            self.table_card.body, columns=("name", "region", "quality", "delay", "active"), show="headings", style="Card.Treeview"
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
        self._route_table_layout = NodeTableLayout(self.table, lambda: self.palette,
                                                  scrollbar=t_scroll, caption=self._route_row_caption)
        self._table_press = (None, None)
        self.table.bind("<Button-1>", self._remember_table_press)
        self.table.bind("<Double-1>", self.manual)
        self.table.bind("<Return>", self._table_return)
        self.table.bind("<Button-3>", self._table_context_menu)
        self.table_menu = tk.Menu(self.root, tearoff=0)
        self._table_menu_node = None
        self.table_menu.add_command(label="立即切换到此节点", command=lambda: self._table_action(self.manual_node))
        self.table_menu.add_command(label="复制节点名称", command=lambda: self._table_action(self.copy_node_name))

        self._apply_view_mode_visibility()

    def _build_log_page(self, page):
        bar = tk.Frame(page, bd=0)
        bar.pack(fill="x", pady=(0, 10))
        self._bg_frames.append(bar)

        self.log_filter_seg = SegmentedControl(
            bar,
            [("all", "全部"), ("switch", "节点切换"), ("error", "仅异常")],
            value="all",
            command=self._set_log_filter,
            bg_key="bg",
        )
        self.log_filter_seg.pack(side="left")
        self._themed_widgets.append(self.log_filter_seg)
        log_title = tk.Label(bar, text="运行日志", font=FONT_TITLE, anchor="w")
        self._bg_text_labels.append(log_title)

        def fit_title(event):
            if event.width >= 760 * self.scale:
                if not log_title.winfo_manager():
                    log_title.pack(side="left", before=self.log_filter_seg, padx=(2, 18))
            elif log_title.winfo_manager():
                log_title.pack_forget()
        bar.bind("<Configure>", fit_title, add="+")

        self.log_count_var = tk.StringVar(value="共 0 条记录")
        lc = tk.Label(bar, textvariable=self.log_count_var, font=FONT_SM)
        lc.pack(side="left", padx=(12, 0))
        self._bg_muted_labels.append(lc)

        self.log_card = log_card = CardFrame(page, padx=1, pady=1, table_inset=True)
        log_card.pack(fill="both", expand=True)
        self.exp_btn = PillButton(bar, text="导出文本", command=self.export_log,
                                  variant="primary", padx=12, pady=5)
        self.exp_btn.pack(side="right", padx=(0, log_card.inset_x))
        self.clr_btn = PillButton(bar, text="清空日志", command=self.clear_log,
                                  variant="tonal", padx=12, pady=5)
        self.clr_btn.pack(side="right", padx=(0, 8))
        self._themed_widgets.extend((self.exp_btn, self.clr_btn, log_card))

        self._log_rows = {}
        self._log_text = ""
        detail = tk.Frame(log_card.body, bd=0)
        detail.pack(side="bottom", fill="x", pady=(round(7*self.scale), 0))
        # The 1px row reserves space inside the body. Its overlay is a sibling
        # of the body so Tk cannot clip the two ends at the corner insets.
        divider_row = tk.Frame(log_card.body, height=1, bd=0)
        divider_row.pack(side="bottom", fill="x")
        self.log_divider = tk.Frame(log_card, height=1, bd=0, bg=self.palette["border"])
        extension = log_card.inset_x-1
        self.log_divider.place(in_=divider_row, x=-extension, relwidth=1, width=2*extension, height=1)
        upper = tk.Frame(log_card.body, bd=0)
        upper.pack(fill="both", expand=True)
        self._card_frames.extend((upper, detail, divider_row))
        tools = tk.Frame(detail, bd=0)
        tools.pack(side="right", anchor="n", padx=(10, 0))
        self._card_frames.append(tools)
        self.copy_log_btn = PillButton(tools, text="复制这条", command=self._copy_log_entry,
                                       variant="tonal", padx=10, pady=4)
        self.copy_log_btn.pack(fill="x")
        self.latest_log_btn = PillButton(tools, text="跟随最新", command=self._follow_log,
                                         variant="tonal", padx=10, pady=4)
        self._themed_widgets.extend((self.copy_log_btn, self.latest_log_btn))
        self.log_detail = tk.Text(detail, height=5, width=1, wrap="char", relief="flat", bd=0, highlightthickness=0,
                                  padx=6, pady=4, font=FONT_SM, state="disabled", takefocus=True)
        scroll_detail = ttk.Scrollbar(detail, command=self.log_detail.yview, style="Card.Vertical.TScrollbar")
        scroll_detail.pack(side="right", fill="y")
        self.log_detail.configure(yscrollcommand=scroll_detail.set)
        self.log_detail.pack(fill="both", expand=True)
        self.log_table = ttk.Treeview(
            upper, style="Card.Treeview", columns=("time", "group", "nodes", "latency", "reason"), show="headings",
            selectmode="browse", height=5,
        )
        self.log_table.bind("<<TreeviewSelect>>", self._show_log_entry, add="+")
        for widget in (self.log_table, self.log_detail, self.latest_log_btn, self.copy_log_btn):
            widget.bind("<Escape>", self._escape, add="+")
        for col, title, width in zip(
            self.log_table["columns"], LOG_HEADERS,
            (140, 115, 139, 122, 220), strict=True,
        ):
            self.log_table.heading(col, text=title)
            self.log_table.column(col, width=width, minwidth=70)
        scroll = ttk.Scrollbar(
            upper, command=self.log_table.yview, style="Card.Vertical.TScrollbar"
        )
        scroll.pack(side="right", fill="y")
        self._log_layout = LogTableLayout(self.log_table, self._log_rows, scroll, self.log_detail,
                                          container=log_card.body)
        self.log_table.pack(fill="both", expand=True)

    def _clear_node_search(self, _event=None):
        self.search.set("")
        self.search_entry.focus_set()
        return "break"

    def _show_regions(self):
        self._controls_focus = self.region_head
        self._queue_controls_size()

    def _hidden_timeout(self, name, query):
        if not self.s.hide_timeout or name not in self.values or self.values[name] is not None:
            return False
        # A specific name search can reveal a timeout. A region query keeps the filter.
        return not query or query == region(name, self.data).casefold() or query not in name.casefold()

    def _focused_pool(self, policy, owners=None):
        group = self.s.group
        if owners is None:
            owners = nested_leaf_owners(self.data, group, self.s)
        if owners:
            return nested_candidate_pool(self.data, group, policy, self.s, owners=owners)
        return candidate_pool(self.data, group, policy)

    def locate_current(self):
        """Reveal only an eligible current node. Never add regions or change proxy settings."""
        pool = self._focused_pool(group_policy(self.s, self.s.group))
        if self.connection_stale or not self.current or self.current != pool.current:
            self.display("当前节点还未确认，请刷新连接后再定位。", "#deab22")
            return
        if self.current not in pool.nodes:
            self._show_regions()
            self.display("当前节点不在候选列表中，请核对已选地区。未更改选点范围。", "#deab22")
            return
        if self._search_job is not None:
            self.root.after_cancel(self._search_job)
            self._run_search()
        if self._reveal_current is not None:
            self._reveal_current = None
            self.render()
            self.display("已恢复原筛选，当前节点未变。", "gray")
            return
        query = self.search.get().strip().casefold()
        hidden = self._hidden_timeout(self.current, query)
        source = getattr(self, "_leaf_owners", {}).get(self.current, "")
        filtered = query and not match_node(self.current, query, self.data, source)
        if hidden or filtered:
            self._reveal_current = (self.s.group, self.current, query, self.s.hide_timeout)
            self.render()
        if self.s.view_mode == "cards":
            if not self.card_grid.reveal(self.current):
                self._node_list_changed()
                return
        elif self.table.exists(self.current):
            self.table.selection_set(self.current)
            self.table.focus(self.current)
            self.table.see(self.current)
        else:
            self._node_list_changed()
            return
        if self._reveal_current:
            reason = "搜索或超时筛选" if filtered and hidden else "搜索条件" if filtered else "隐藏超时"
            self.display(f"已临时显示「{self.current}」，原{reason}保留。点「恢复筛选」可还原列表。", "gray")
        else:
            self.display(f"已定位当前节点「{self.current}」。双击其他节点可切换。", "gray")

    def _empty_nodes(self, pool, query, contains_matches, unresolved=()):
        if self.connection_stale or self.s.group not in self.data:
            return "connection", "暂时没有可查看的节点，请核对连接和策略组。", "查看连接"
        if unresolved and (not query or any(match_node(n,query,self.data) for n in unresolved)):
            return "provider", "策略组列出了节点，但还没读到唯一的节点详情。请刷新，仍找不到时检查来源或重名。", "重新读取"
        if query and not contains_matches:
            areas = sorted({region(n,self.data) for n in pool.members if match_node(n,query,self.data)})
            if areas:
                where = "、".join(areas[:3]) + ("等地区" if len(areas) > 3 else "")
                return "regions", f"在「{where}」找到匹配节点。勾选对应地区后才会加入候选。", "选择地区"
        if not pool.members:
            return "group", "当前组没有可直接选择的节点。请换到包含节点的策略组。", "查看策略组"
        if not pool.nodes:
            text = "所选地区暂无节点，已保留原选择。" if pool.regions else "还没选候选地区。勾选后，这里会列出对应节点。"
            return "regions", text, "选择地区"
        if query and not contains_matches:
            return "search", "候选地区内没有符合搜索条件的节点。", "清空搜索"
        return "timeouts", "符合条件的节点都因测速超时被隐藏。", "显示超时节点"

    def _resolve_empty_nodes(self):
        if not self.node_empty.winfo_manager():
            return
        if self._empty_reason == "search":
            self._clear_node_search()
        elif self._empty_reason == "timeouts" and self.s.hide_timeout:
            self.hide_timeout_var.set(False)
            self.toggle_hide_timeout()
        elif self._empty_reason == "regions":
            self._show_regions()
        elif self._empty_reason == "provider":
            self.launch("refresh")
        elif self._empty_reason == "group":
            self._controls_focus = self.group_head
            self._queue_controls_size()
        elif self._empty_reason == "connection":
            self.select_page(2, settings_section="connect")

    def _queue_search(self, *_):
        self._reveal_current = None
        self.clear_search_btn.configure(state="normal" if self.search.get() else "disabled")
        if self._search_job is not None:
            self.root.after_cancel(self._search_job)
        self._search_job = self.root.after(70, self._run_search)

    def _run_search(self):
        self._search_job = None
        self.render()

    def _layout_probe_chips(self, grid, *, width=None):
        chips = tuple(self.domestic_probe_chips.values())
        if width is None:
            width = grid.winfo_width()
        size = max(chip.winfo_reqwidth() for chip in chips) + 6
        columns = min(6, max(1, width // size)) if width > 8 else 6
        if self._probe_columns == columns:
            return
        self._probe_columns = columns
        for col in range(6):
            grid.columnconfigure(col, weight=int(col < columns),
                                 uniform="inline-probe-provider" if col < columns else "")
        for index, chip in enumerate(chips):
            chip.grid(row=index // columns, column=index % columns, sticky="w", padx=2, pady=2)

    @staticmethod
    def _flow_controls(frame, groups, *, visible=None):
        """Keep a label and its inputs together, using their natural DPI-scaled widths."""
        previous = None
        frame.columnconfigure(0, weight=1)

        def resize(_event=None):
            nonlocal previous
            if not frame.winfo_exists() or any(not w.winfo_exists() for group in groups for w in group):
                return
            width = frame.winfo_width()
            # A shared grid column with independent insets lets each row
            # flow naturally. Tk computes row heights, including wrapped text.
            row = offset = 0
            positions = []
            for group in groups:
                if visible:
                    group = [w for w in group if visible(w)]
                    if not group:
                        continue
                sizes = [w.winfo_reqwidth() for w in group]
                required = sum(sizes) + 4 * (len(group) - 1)
                if width > 8 and offset and offset + required > width:
                    row, offset = row + 1, 0
                for widget, size in zip(group, sizes):
                    positions.append((widget, row, offset))
                    offset += size + 4
                offset += 4
            if previous == positions:
                return
            if visible and previous:
                for widget, _, _ in previous:
                    if not visible(widget):
                        widget.grid_remove()
            previous = positions
            for widget, row, offset in positions:
                widget.grid(row=row, column=0, sticky="w", padx=(offset, 0), pady=(4 if row else 0, 0))

        resize()
        frame.bind("<Configure>", resize, add="+")
        for group in groups:
            for widget in group:
                widget.bind("<Configure>", resize, add="+")
        return resize

    def _toggle_toolbar(self):
        if self._toolbar_folding:
            self._toolbar_open = not self._toolbar_open
            self._layout_node_toolbar(force=True)

    def _layout_node_toolbar(self, event=None, *, force=False):
        width = event.width if event else self.node_toolbar.winfo_width()
        controls = (self.sort_seg, self._timeout_controls, self.view_seg, self.search_box)
        if any(not w.winfo_exists() for w in controls):
            return
        natural = sum(w.winfo_reqwidth() for w in controls[:3]) + 20
        compact = 1 < width < natural + self.search_box.winfo_reqwidth() + 8
        stacked = 1 < width < natural
        folding = compact and getattr(self, '_short_monitor', False)
        if not force and (compact, stacked, folding) == (
                self._toolbar_compact, self._actions_stacked, self._toolbar_folding):
            return
        self._toolbar_compact, self._actions_stacked = compact, stacked
        if folding != self._toolbar_folding:
            # The trigger stays under the pointer when opening the sort controls.
            order = {"before" if folding else "after": self.monitor_controls}
            self.node_toolbar.pack_configure(**order)
        self._toolbar_folding = folding
        if not folding:
            self._toolbar_open = False
        self.sort_seg.grid(row=0, column=0, columnspan=2 if stacked else 1, sticky="w",
                           padx=(0, 0 if stacked else 10), pady=(0, 4 if stacked else 0))
        self._timeout_controls.grid(row=int(stacked), column=int(not stacked), sticky="w", padx=(0, 10))
        self.view_seg.grid(row=int(stacked), column=1 if stacked else 2, sticky="e")
        self.node_actions.columnconfigure(1, weight=1)
        self.node_toolbar.columnconfigure(0, weight=1)
        self.search_box.grid(row=0, column=0, sticky="ew", pady=(0, 4 if compact and not folding else 0))
        if folding:
            self.view_toggle.set_text("排序 / 视图 ▾" if self._toolbar_open else "排序 / 视图 ▸")
            self.view_toggle.grid(row=0, column=1, sticky="e")
        else:
            self.view_toggle.grid_remove()
        if folding and not self._toolbar_open:
            self.node_actions.grid_remove()
        else:
            self.node_actions.grid(row=int(compact), column=int(not compact),
                                   columnspan=2 if folding else 1, sticky="ew")
        self._queue_controls_size()

    def _toggle_policy_controls(self):
        if getattr(self, '_toolbar_open', False):
            self._toggle_toolbar()
        if self._policy_card.winfo_manager():
            self.policy_toggle.focus_set()
            self._policy_card.pack_forget()
            self.policy_toggle.set_text("策略与地区 ▸")
            self._controls_focus = None
            self.monitor_controls.canvas.yview_moveto(0)
        else:
            self._controls_focus = self.group_head
        self._queue_controls_size()

    def _queue_controls_size(self, event=None):
        if event is not None:
            # The embedded window also gets Configure on every scroll.
            size = event.width, event.height
            if self._controls_sizes.get(event.widget) == size:
                return
            self._controls_sizes[event.widget] = size
        if self._controls_size_job is None and not getattr(self, "_visual_hidden", False):
            self._controls_size_job = self.root.after(38, self._run_fit_controls)

    def _run_fit_controls(self):
        self._controls_size_job = None
        self._fit_controls()

    def _fit_controls(self):
        if getattr(self, "_controls_size_job", None) is not None:
            self.root.after_cancel(self._controls_size_job)
            self._controls_size_job = None
        area = self.monitor_controls
        height = self.pages[0].winfo_height()
        if height < 50:
            return
        panel = self._controls_focus
        opening = panel in (self.group_head, self.region_head) and not self._policy_card.winfo_manager()
        if opening:
            self._policy_card.pack(fill="x", pady=(0, 3))
            self.policy_toggle.set_text("策略与地区 ▾")

        room = max(2, height - self.route_head.winfo_reqheight() - self._route_head_gap
                   - self.node_toolbar.winfo_reqheight() - self._toolbar_gap)
        dense = room < round(540 * self.scale)
        resized = dense != self._route_dense
        if resized:
            self._route_dense = dense
            self._size_route_cards()

        expanded = (opening or self.app_routes.expanded or self._policy_card.winfo_manager()
                    or self.quality_panel.winfo_manager() or self.probe_panel.winfo_manager())
        margin, gap, row = NodeCardGrid.row_metrics(self.scale)
        first_row = row + 2 * margin
        rows = 2 if expanded else 3
        reserved = max(120, first_row, min(room // 2, first_row + (rows - 1) * (row + gap)))
        available = max(min(room // 2, round(50 * self.scale)), room - reserved)
        if getattr(self, '_toolbar_folding', False) and room > first_row:
            # Do not leave two partly visible first rows on a short, scaled screen.
            available = min(room-first_row, max(available, round(99*self.scale)))
        needed = area.inner.winfo_reqheight()
        if not expanded and self._route_layout_columns == 3 and available < needed:
            # Fit the complete overview when two node rows still fit. Otherwise
            # stop at the two service rows, leaving the quality strip scrollable.
            if room - needed >= first_row + row + gap:
                available = needed
            elif dense:
                stride = round(RouteStatusCard.DENSE_HEIGHT * self.scale) + round(self.scale)
                groups = self._route_top_inset + 2 * stride
                if room >= groups + first_row:
                    available = groups
        target = min(needed, available)
        height_changed = int(area.canvas.cget("height")) != target
        if height_changed:
            area.canvas.configure(height=target)
        if opening or resized or (height_changed and panel is not None and panel is not self.route_grid):
            # Wrapped chip rows and the scroll region settle after the new viewport.
            # Do not consume the scroll target with the old row count.
            self._queue_controls_size()
            return
        self._controls_focus = None
        if panel is self.group_head and self.group.winfo_viewable():
            self.group.focus_set()
        if needed <= target or panel is self.route_grid:
            area.canvas.yview_moveto(0)
        elif panel is not None and panel.winfo_manager():
            y = 0
            current = panel
            while current is not area.inner:
                y += current.winfo_y()
                current = current.master
            area.canvas.yview_moveto(max(0, min(y - 6, needed - target)) / needed)

    def _size_route_cards(self):
        for card in self.route_cards.values():
            card.set_compact(False, dense=self._route_dense)
        self.quality_card.set_compact(self._route_layout_columns < 4, dense=self._route_dense)

    def _route_columns(self, width):
        width /= max(1, self.scale)
        # The narrow card already has reduced type and icon spacing.
        minimum = 528 if getattr(self, '_compact_groups', False) else 618
        return 4 if width >= 1050 else (3 if width >= minimum else 2)

    def _schedule_route_grid_layout(self, event=None):
        if event is not None and self._route_columns(event.width) == self._route_layout_columns:
            return
        if self._route_layout_job is None and not getattr(self, "_visual_hidden", False):
            # Resolve the breakpoint before the cards' pending resize paints.
            self._route_layout_job = self.root.after_idle(self._apply_route_grid_layout)

    def _apply_route_grid_layout(self):
        self._route_layout_job = None
        columns = self._route_columns(self.route_grid.winfo_width())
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
        self._size_route_cards()
        for index, card in enumerate(cards):
            row, column = divmod(index, columns)
            colspan = columns - column if card is self.quality_card else 1
            if card is not self.quality_card or columns == 4:
                self.route_grid.rowconfigure(row, weight=1, uniform="route-row")
            card.grid_configure(row=row, column=column, columnspan=colspan,
                                sticky="nsew", padx=round(3 * self.scale), pady=(0, round(self.scale)))

    def _fit_policy_rows(self, event):
        if event.width < 2:
            return
        # Use unconstrained widths, even after wrapping. Reflowing a narrow
        # row must not change the threshold for returning to a single row.
        sizes = [s.winfo_reqwidth()+b.winfo_reqwidth()+6 for s, b in self._policy_controls]
        # On first display a nested Tk frame may still request just one
        # pixel. Leave room for both labels and switches until Tk measures it.
        stacked = event.width < max(round(324 * self.scale), *sizes)
        compact = stacked or event.width < round(620 * self.scale) or any(
            event.width < row[0].winfo_reqwidth() + n + 8 for row, n in zip(self._policy_rows, sizes)
        )
        if str(self._policy_hint.cget("wraplength")) != str(max(120, event.width-8)):
            self._policy_hint.configure(wraplength=max(120, event.width-8))
        if (compact, stacked) == (self._policy_compact, self._policy_stacked):
            return
        self._policy_compact, self._policy_stacked = compact, stacked
        for identity, actions in self._policy_rows:
            identity.pack_configure(side="top" if compact else "left", fill="x", expand=not compact)
            actions.pack_configure(side="top" if compact else "right", fill="x" if compact else "none",
                                   pady=(4, 0) if compact else 0)
        for switches, lock in self._policy_controls:
            switches.pack_configure(side="top" if stacked else "left", anchor="w")
            lock.pack_configure(side="top" if stacked else "right", anchor="w", pady=(3, 0) if stacked else 0)

    def _mode_controls(self, host):
        """Each tab owns its controls, both trigger the same mode-change flow."""
        mode_card = CardFrame(host, padx=16, pady=14)
        self._themed_widgets.append(mode_card)
        self._add_card_header(
            mode_card.body, "独立代理 · 无需 FlClash" if self.independent else "当前使用 FlClash",
            "在「连接与订阅」管理来源、选择连接方式或核对接管状态。" if self.independent else
            "沿用 FlClash 的订阅与策略组。也可以切到独立模式，直接在这里导入订阅。",
        )
        mode_actions = tk.Frame(mode_card.body, bd=0)
        mode_actions.pack(fill="x", pady=(8, 0))
        self._card_frames.append(mode_actions)
        button = PillButton(
            mode_actions, text="切回 FlClash 模式" if self.independent else "使用独立代理（无需 FlClash）",
            command=self.switch_client_mode, variant="tonal", padx=12, pady=6,
        )
        button.pack(side="right" if self.independent else "left")
        self._themed_widgets.append(button)
        return mode_card, button, mode_actions

    def _build_settings_page(self, page):
        self.settings_tabs = SegmentedControl(
            page, (("connect", "连接"), ("routes", "分流"), ("appearance", "外观"),
                   ("update", "更新"), ("backup", "备份")),
            value="connect", command=self._show_settings_section, bg_key="bg", focus_on_click=True)
        self.settings_tabs.pack(fill="x", padx=(0, 6), pady=(0, 10))
        self._themed_widgets.append(self.settings_tabs)
        self._settings_viewport = tk.Frame(page, bd=0, takefocus=False)
        self._settings_viewport.pack(fill="both", expand=True)
        self._bg_frames.append(self._settings_viewport)
        self.settings_scroll = SectionScroll(self._settings_viewport, self._page_deck)
        self._page_motion.mount(self.settings_scroll)
        self._themed_widgets.append(self.settings_scroll)
        host = self.settings_scroll.inner

        mode_card, self.mode_button, mode_actions = self._mode_controls(host)

        # 卡片 1：控制器与巡检参数
        c1 = mode_card
        if not self.independent:
            c1 = CardFrame(host, padx=16, pady=14)
            self._themed_widgets.append(c1)
            self._add_card_header(c1.body, "连接 FlClash", "先点「一键连接」。代理未启动或重载后仍无法连接，可用「重启并重连」保留当前分流。")

        form = self._connection_form = tk.Frame(c1.body, bd=0)
        form.columnconfigure(1, weight=1)
        self._card_frames.append(form)

        labels = [
            ("api", "控制器地址"), ("secret", "控制器密钥"), ("url", "默认测速网址"),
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

        actions = mode_actions
        if not self.independent:
            actions = tk.Frame(c1.body, bd=0)
            actions.pack(fill="x", pady=(8, 0))
            self._card_frames.append(actions)
        bind_btn = PillButton(actions, text="一键连接", command=self.bind_flclash, variant="primary", padx=12, pady=6)
        self.bind_button = bind_btn
        bind_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(bind_btn)
        ref_btn = PillButton(actions, text="测试连接", command=self.refresh, variant="tonal", padx=10, pady=6)
        self.refresh_button = ref_btn
        ref_btn.pack(side="left")
        self._connection_toggle = PillButton(
            actions, text="手动设置", padx=9, pady=6,
            command=lambda: self._show_connection_form(not self._connection_form.winfo_manager()))
        self._connection_toggle.pack(side="right")
        self._themed_widgets.extend((ref_btn, self._connection_toggle))
        if self.independent:
            self._connection_toggle.pack_forget()
            bind_btn.configure(text="连接与订阅", command=lambda: self.select_page(6))
            self.local_check_btn = ref_btn
        else:
            self.restart_client_btn = PillButton(actions, text="重启并重连", command=self.restart_client,
                                                 variant="tonal", padx=10, pady=6)
            self.restart_client_btn.pack(side="left", padx=(8, 0))
            self._themed_widgets.append(self.restart_client_btn)

        # 卡片 2：FlClash 核心运行控制
        runtime_card = CardFrame(host, padx=16, pady=14)
        runtime_card.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(runtime_card)
        self.runtime_caption = self._add_card_header(
            runtime_card.body,
            "代理模式与 TUN",
            "全局代理和全部直连会暂停分流。「只查分流」检查连接、TUN 和规则，不测速。",
        )
        self._runtime_caption_text = self.runtime_caption.cget("text")
        runtime_body = self.runtime_controls = tk.Frame(runtime_card.body, bd=0)
        self._card_frames.append(runtime_body)
        runtime_body.pack(fill="x")
        if self.independent:
            self.idle_runtime = tk.Frame(runtime_card.body, bd=0)
            self._card_frames.append(self.idle_runtime)
            self.idle_tun_note = tk.Label(self.idle_runtime, anchor="w", font=FONT_SM, justify="left")
            self.idle_tun_note.pack(fill="x", pady=(8, 0))
            self._wrap_text(self.idle_tun_note)
            self._muted_labels.append(self.idle_tun_note)
            self.idle_tun_btn = PillButton(self.idle_runtime, text="TUN 接管…", command=self._tun_button,
                                           variant="tonal", padx=10, pady=5)
            self._themed_widgets.append(self.idle_tun_btn)

        runtime_bar = tk.Frame(runtime_body, bd=0)
        runtime_bar.pack(fill="x", pady=(8, 6))
        self._card_frames.append(runtime_bar)
        self.runtime_mode_seg = SegmentedControl(
            runtime_bar,
            [("rule", "规则分流"), ("global", "全局代理"), ("direct", "全部直连")],
            value="",
            command=self.set_core_mode,
            bg_key="card",
        )
        self._themed_widgets.append(self.runtime_mode_seg)

        runtime_refresh_btn = PillButton(
            runtime_bar, text="刷新状态", command=lambda: self.refresh_runtime(manual=True),
            variant="tonal", padx=12, pady=5,
        )
        self.routing_check_btn = PillButton(
            runtime_bar, text="只查分流", command=self.check_routing, variant="tonal", padx=12, pady=5)
        self._button_row(runtime_bar, self.runtime_mode_seg, runtime_refresh_btn, self.routing_check_btn)
        self._themed_widgets.extend((runtime_refresh_btn, self.routing_check_btn))

        self.runtime_status_var = tk.StringVar(value="尚未读取运行状态")
        runtime_status = tk.Label(
            runtime_body, textvariable=self.runtime_status_var,
            font=FONT_SM, anchor="w", justify="left",
        )
        runtime_status.pack(fill="x", pady=(4, 4))
        self._wrap_text(runtime_status)
        self._text_labels.append(runtime_status)

        self.tun = tk.BooleanVar(value=False)
        self.runtime_tun_sw = self._add_switch_row(
            runtime_body, "TUN 虚拟网卡（接管整机网络）", self.tun, self.set_tun
        )
        self.runtime_tun_sw.set_enabled(False)
        self.protection = ProtectionPanel(self, runtime_body)
        self._show_strict_route(strict_route_state({}))

        # 卡片 3：策略组独立托管与域名分流
        routes_host = self.settings_scroll.add_section(reserve=True)
        manage_card = CardFrame(routes_host, padx=16, pady=14)
        manage_card.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(manage_card)
        self._policy_caption = self._add_card_header(
            manage_card.body, "分组测速与自动切换", self._policy_summary(),
        )
        self.route_group_combos = {}
        self.route_monitor_vars = {}
        self.route_monitor_switches = {}
        self.route_auto_vars = {}
        self.route_auto_switches = {}
        self.route_lock_buttons = {}
        self._policy_rows = []
        self._policy_controls = []
        self._policy_compact = self._policy_stacked = None
        route_titles = []
        for slot in ("google", "codex", "claude", "muse", "other"):
            row = tk.Frame(manage_card.body, bd=0)
            row.pack(fill="x", pady=5)
            self._card_frames.append(row)
            identity = tk.Frame(row, bd=0)
            actions = tk.Frame(row, bd=0)
            self._card_frames.extend((identity, actions))
            self._policy_rows.append((identity, actions))
            identity.pack(side="left", fill="x", expand=True)
            actions.pack(side="right")
            title = tk.Label(identity, text=ROUTE_SPECS[slot]["title"], font=FONT_BOLD, anchor="w")
            title.pack(side="left")
            route_titles.append(title)
            self._text_labels.append(title)
            combo = ttk.Combobox(identity, state="readonly", width=17)
            combo.pack(side="left", fill="x", expand=True, padx=(0, 8))
            combo.set(self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"]))
            combo.bind("<<ComboboxSelected>>", lambda _, key=slot: self.bind_route_group(key))
            self.settings_scroll.protect_combobox(combo)
            combo.configure(postcommand=lambda key=slot: self.prepare_route_group_menu(key))
            self.route_group_combos[slot] = combo

            switches = tk.Frame(actions, bd=0)
            switches.pack(side="left", anchor="w")
            self._card_frames.append(switches)
            monitor_var = tk.BooleanVar(value=False)
            self.route_monitor_vars[slot] = monitor_var
            monitor_label = tk.Label(switches, text="定时测速", font=FONT_SM)
            monitor_label.pack(side="left", padx=(4, 0))
            self._text_labels.append(monitor_label)
            monitor_switch = ToggleSwitch(
                switches, monitor_var, command=lambda key=slot: self.update_route_policy(key, "monitor_enabled"),
                scale=self.scale * 0.82,
            )
            monitor_switch.pack(side="left", padx=(4, 9))
            self.route_monitor_switches[slot] = monitor_switch
            self._themed_widgets.append(monitor_switch)

            auto_var = tk.BooleanVar(value=False)
            self.route_auto_vars[slot] = auto_var
            auto_label = tk.Label(switches, text="本组自动切换", font=FONT_SM)
            auto_label.pack(side="left", padx=(0, 0))
            self._text_labels.append(auto_label)
            auto_switch = ToggleSwitch(
                switches, auto_var, command=lambda key=slot: self.update_route_policy(key, "auto_switch_enabled"),
                scale=self.scale * 0.82,
            )
            auto_switch.pack(side="left", padx=(4, 9))
            self.route_auto_switches[slot] = auto_switch
            self._themed_widgets.append(auto_switch)

            lock_btn = PillButton(
                actions, text="锁定节点", command=lambda key=slot: self.toggle_route_node_lock(key),
                variant="tonal", padx=9, pady=4,
            )
            lock_btn.pack(side="right")
            self._policy_controls.append((switches, lock_btn))
            self.route_lock_buttons[slot] = lock_btn
            self._themed_widgets.append(lock_btn)

        self.other_route_hint = tk.StringVar()
        self.other_route_hint.set("开启本组自动切换会同时开启定时测速。关闭定时测速也会关闭本组自动切换。")
        route_hint = tk.Label(
            manage_card.body, textvariable=self.other_route_hint,
            font=(FONT_FAMILY, 8), anchor="w", justify="left",
        )
        route_hint.pack(fill="x", pady=(3, 4))
        route_hint.configure(wraplength=580)
        self._policy_hint = route_hint
        manage_card.body.bind("<Configure>", self._fit_policy_rows, add="+")
        self._muted_labels.append(route_hint)

        direct_row = tk.Frame(manage_card.body, bd=0)
        direct_row.pack(fill="x", pady=(8, 5))
        self._card_frames.append(direct_row)
        direct_title = tk.Label(direct_row, text="国产模型直连", font=FONT_BOLD, anchor="w")
        direct_title.pack(side="left")
        # Measure once in the actual UI font. A fixed character count can
        # clip the longest title or leave it flush against the combobox.
        route_titles.append(direct_title)
        column = max(t.winfo_reqwidth() for t in route_titles) + round(10*self.scale)
        for label in route_titles:
            label.pack_configure(padx=(0, column-label.winfo_reqwidth()))
        self._text_labels.append(direct_title)
        direct_value = tk.Label(direct_row, text="DIRECT · 直连", font=FONT_SM, anchor="w")
        direct_value.pack(side="left")
        self._muted_labels.append(direct_value)

        domain_form = self._domain_form = tk.Frame(manage_card.body, bd=0)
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
        domain_header = tk.Frame(manage_card.body, bd=0)
        domain_header.pack(fill="x", pady=(8, 0))
        self._card_frames.append(domain_header)
        self._domain_toggle = PillButton(
            domain_header, text="编辑域名", padx=10, pady=5,
            command=lambda: self._show_domains(not self._domain_form.winfo_manager()))
        self._domain_toggle.pack(side="right", padx=(8, 0))
        self._themed_widgets.append(self._domain_toggle)
        self.domain_status_var = tk.StringVar()
        domain_status = tk.Label(
            domain_header, textvariable=self.domain_status_var,
            font=(FONT_FAMILY, 8), anchor="w", justify="left",
        )
        domain_status.pack(side="left", expand=True, fill="x")
        self._wrap_text(domain_status)
        self._muted_labels.append(domain_status)
        self._watch_value(self.domestic_domains_var, lambda *_: self.update_domain_status())
        self._watch_value(self.codex_domains_var, lambda *_: self.update_domain_status())
        self._watch_value(self.claude_domains_var, lambda *_: self.update_domain_status())
        self._watch_value(self.muse_domains_var, lambda *_: self.update_domain_status())
        domain_buttons = self._domain_buttons = tk.Frame(manage_card.body, bd=0)
        self._card_frames.append(domain_buttons)
        restore_domains = PillButton(
            domain_buttons, text="恢复推荐域名", command=self.restore_recommended_domains,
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
        c2 = CardFrame(routes_host, padx=16, pady=14)
        c2.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c2)
        self._add_card_header(
            c2.body,
            "应用分流规则",
            "保存后自动应用到新连接，旧连接保留。若上次应用失败，可在这里重试。" if self.independent else
            "应用或还原后自动重启 FlClash、启动代理并恢复监控。网络会短暂中断。",
        )
        s_btns = tk.Frame(c2.body, bd=0)
        s_btns.pack(fill="x", pady=(8, 0))
        self._card_frames.append(s_btns)
        self.setup_button = PillButton(s_btns, text="应用六路分流", command=self.configure_override, variant="primary", padx=14, pady=6)
        self._themed_widgets.append(self.setup_button)
        self.restore_button = PillButton(
            s_btns, text="恢复原规则", command=lambda: self.configure_override(restore=True),
            variant="tonal", padx=14, pady=6,
        )
        self._themed_widgets.append(self.restore_button)
        cp_btn = PillButton(s_btns, text="复制分流脚本", command=self.copy_override_script, variant="tonal", padx=14, pady=6)
        self.copy_script_button = cp_btn
        if self.independent:
            self._button_row(s_btns, self.setup_button)
            self.setup_button.configure(text="立即应用分流", command=self.configure_override)
        else:
            self._button_row(s_btns, self.setup_button, self.restore_button, cp_btn)
        self._themed_widgets.append(cp_btn)

        # 卡片 4：常规与外观
        c3 = CardFrame(self.settings_scroll.add_section(reserve=True), padx=16, pady=14)
        c3.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c3)
        self._add_card_header(c3.body, "外观与启动", "设置主题、节点视图、动画和开机启动。")

        pref_rows = tk.Frame(c3.body, bd=0)
        pref_rows.pack(fill="x", pady=(8, 0))
        self._card_frames.append(pref_rows)
        if self.views.warning:
            notice = self.view_warning = tk.Frame(pref_rows, bd=0)
            notice.pack(fill='x', pady=(0, 8))
            self._card_frames.append(notice)
            recover = PillButton(notice, text='备份并重建', variant='primary',
                                 command=lambda:self.set_view_option('reset'), padx=10, pady=5)
            recover.pack(side='right',padx=(6,0))
            self._themed_widgets.append(recover)
            label = tk.Label(notice, text='视图偏好无法读取，已保留原文件。', font=FONT_SM,
                             justify='left', anchor='w')
            label.pack(side='left',fill='x',expand=True)
            label.bind('<Configure>',lambda e,w=label:w.configure(wraplength=max(100,e.width-6)))
            self._text_labels.append(label)

        from orbit_panels import LayoutPreview, PreferenceColumns
        preview = LayoutPreview(pref_rows, self.use_card_layout)
        preview.pack(fill="x", pady=(0, 8))
        self._themed_widgets.append(preview)
        columns = PreferenceColumns(pref_rows, self)
        columns.pack(fill="x", pady=(4, 10))
        r_theme = tk.Frame(columns.left, bd=0)
        r_theme.pack(fill="x", pady=5)
        self._card_frames.append(r_theme)
        lt = tk.Label(r_theme, text="界面主题", font=FONT, anchor="w")
        lt.pack(side="left")
        self._text_labels.append(lt)
        self.theme_seg = SegmentedControl(
            r_theme, [("system", "跟随系统"), ("dark", "深色"), ("light", "浅色")],
            value=self.s.theme_mode, command=self.set_theme_mode, bg_key="card",
        )
        self.theme_seg.pack(side="right")
        self._themed_widgets.append(self.theme_seg)

        r_view = tk.Frame(columns.right, bd=0)
        r_view.pack(fill="x", pady=5)
        self._card_frames.append(r_view)
        lv = tk.Label(r_view, text="策略组节点视图", font=FONT, anchor="w")
        lv.pack(side="left")
        self._text_labels.append(lv)
        self.settings_view_seg = SegmentedControl(
            r_view, [("cards", "卡片"), ("table", "列表")],
            value=self.s.view_mode, command=self.switch_view_mode, bg_key="card",
        )
        self.settings_view_seg.pack(side="right")
        self._themed_widgets.append(self.settings_view_seg)

        self._view_settings(pref_rows, columns)
        self.notify = tk.BooleanVar(value=self.s.notify)
        self._add_switch_row(columns.left, "自动切换节点时发送系统通知", self.notify,
                             lambda: self._save_toggle("notify", self.notify))
        self.reduce_motion = tk.BooleanVar(value=self.s.reduce_motion)
        self._add_switch_row(
            columns.left, "减少动态效果（同时遵循 Windows 动画设置）",
            self.reduce_motion, self.set_reduce_motion,
        )
        try:
            enabled = startup_enabled()
        except OSError:
            enabled = False
        self.startup = tk.BooleanVar(value=enabled)
        self._add_switch_row(columns.left, "Windows 登录时自动启动", self.startup, self.toggle_startup)

        # 卡片 5：软件更新（GitHub）
        update_host = self.settings_scroll.add_section(reserve=True)
        c4 = CardFrame(update_host, padx=16, pady=14)
        c4.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(c4)
        self._add_card_header(c4.body, "软件更新（GitHub）", f"当前版本 v{APP_VERSION} · 两种模式共用正式版更新，升级保留订阅和设置。")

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

        self.github_enabled = tk.BooleanVar(value=self.s.use_github_cli)
        self.github_switch = self._add_switch_row(
            c4.body, "用本机 GitHub CLI 登录的账号检查更新", self.github_enabled, self._toggle_github,
        )
        account_row = tk.Frame(c4.body, bd=0)
        account_row.pack(fill="x", pady=(1, 5))
        self._card_frames.append(account_row)
        self.github_refresh = PillButton(
            account_row, text="查更新额度", command=self.refresh_github_account, variant="tonal", padx=10, pady=5,
        )
        self._themed_widgets.append(self.github_refresh)
        self.github_status = tk.StringVar()
        self.github_label = tk.Label(
            account_row, textvariable=self.github_status, anchor="w", justify="left",
            font=(FONT_FAMILY, 9), wraplength=360,
        )
        self.github_label.pack(side="left", fill="x", expand=True)
        self.github_label.bind("<Configure>", self._size_github_status)
        self._muted_labels.append(self.github_label)
        self._reset_github_account()

        upd_btns = tk.Frame(c4.body, bd=0)
        upd_btns.pack(fill="x", pady=(8, 0))
        self._card_frames.append(upd_btns)
        self.update_label = "检查更新"
        self.update_btn = PillButton(
            upd_btns, text=self.update_label, command=lambda: self.check_updates(manual=True),
            variant="primary", padx=14, pady=6,
        )
        self.update_btn.pack(side="left", padx=(0, 8))
        self._themed_widgets.append(self.update_btn)
        rel_btn = PillButton(upd_btns, text="打开 GitHub 发布页", command=self.open_releases, variant="tonal", padx=14, pady=6)
        rel_btn.pack(side="left")
        self._themed_widgets.append(rel_btn)

        self.update_bar = ttk.Progressbar(c4.body, mode="determinate", maximum=100, style="Update.Horizontal.TProgressbar")

        backups = CardFrame(self.settings_scroll.add_section(reserve=True), padx=16, pady=14)
        backups.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._themed_widgets.append(backups)
        self._add_card_header(backups.body, "监控器设置备份", self._backup_summary())
        backup_row = tk.Frame(backups.body, bd=0)
        backup_row.pack(fill="x", pady=(8, 0))
        self._card_frames.append(backup_row)
        self.backup_btn = PillButton(backup_row, text="导出设置备份", command=self.backup_config,
                                variant="tonal", padx=12, pady=5)
        restore_btn = PillButton(backup_row, text="从备份恢复设置", command=self.restore_config,
                                 variant="tonal", padx=12, pady=5)
        self.auto_restore_btn = PillButton(backup_row, text="恢复上次备份",
                                           command=lambda: self.restore_config(automatic=True),
                                           variant="primary", padx=12, pady=5)
        self._button_row(backup_row, self.backup_btn, restore_btn, self.auto_restore_btn)
        self._themed_widgets.extend((self.backup_btn, restore_btn, self.auto_restore_btn))
        self._sync_backup_action()
        update_mode, self.update_mode_button, _ = self._mode_controls(update_host)
        # Keep the final card order from the start. Repacking the first
        # card on first use otherwise uncovers the blank canvas behind it.
        update_mode.pack(fill="x", pady=(0, 12), padx=(0, 6))
        self._settings_cards = {
            "connect": (mode_card, runtime_card) if self.independent else (mode_card, c1, runtime_card),
            "routes": (manage_card, c2),
            "appearance": (c3,), "update": (c4, update_mode), "backup": (backups,),
        }
        self._settings_key = ""
        self._show_settings_section("backup" if self.config_read_failed else "connect")

    def _focus_before_hide(self, destination, *containers):
        """Do not let an unmapped entry continue accepting keystrokes."""
        # Tcl popdowns need not have a Python widget, so compare paths.
        focused = str(self.root.tk.call("focus", "-displayof", self.root))
        if not focused:
            focused = str(self.root.tk.call("focus", "-lastfor", self.root))
        if any(focused == str(parent) or focused.startswith(str(parent)+".") for parent in containers):
            destination.focus_set()

    def _show_settings_section(self, key, *, animate=True, from_top=False):
        if key not in self._settings_cards:
            return
        previous = self._settings_key
        changing = previous != key
        if changing:
            self._conceal_secret()
            if previous:
                self._page_motion.before_hide(self.settings_scroll)
                self._focus_before_hide(self.settings_tabs, self.settings_scroll)
        if key == "routes":
            # Do not rebuild five controller-backed choices on every visit
            # to unrelated settings. Keep them current when opened directly.
            self.refresh_route_settings()
        elif key == "backup":
            self._sync_backup_action()
        elif key == "appearance":
            self._sync_dashboard_retry()
        switching = changing and bool(previous) and animate
        front = self._page_deck.front(self.settings_scroll.inner) if switching else None
        with self._page_motion.hold(self._settings_viewport, self.settings_scroll,
                                    enabled=switching, scale=self.scale, front=front) as enter:
            if changing or from_top:
                self.settings_scroll.show(self._settings_cards[key], from_top=from_top)
                self._settings_key = key
                self.settings_tabs.set(key)
            self._sync_recovery_button()
            if key == "routes" and self._has_domain_draft() and not self._domain_form.winfo_manager():
                self._show_domains(True, reveal=False)
            if switching and self.animations_enabled and not self._visual_hidden:
                enter()
        if (key == "update" and not self.config_read_failed and self.s.use_github_cli
                and (not self._github_checked_at or time.monotonic() - self._github_checked_at > 300)):
            self.refresh_github_account()

    def _show_connection_form(self, opened):
        if opened:
            self._connection_form.pack(fill="x", pady=(8, 0))
        else:
            self._conceal_secret()
            self._focus_before_hide(self._connection_toggle, self._connection_form)
            self._connection_form.pack_forget()
        self._connection_toggle.set_text("收起设置" if opened else "手动设置")
        if opened:
            self.settings_scroll.reveal(self._connection_toggle, through=self._connection_form)

    def _show_domains(self, opened, *, reveal=True):
        if opened:
            self._domain_form.pack(fill="x", pady=(6, 0))
            self._domain_buttons.pack(fill="x", pady=(6, 0))
        else:
            self._focus_before_hide(self._domain_toggle, self._domain_form, self._domain_buttons)
            self._domain_form.pack_forget()
            self._domain_buttons.pack_forget()
        self._domain_toggle.set_text("收起域名" if opened else "编辑域名")
        if opened and reveal:
            self.settings_scroll.reveal(self._domain_toggle, through=self._domain_buttons)

    def open_rescue(self):
        self.root.deiconify()
        self.root.lift()
        self.rescue.request()

    def _build_diagnostic_page(self, page):
        card = CardFrame(page, padx=16, pady=14)
        card.pack(fill="both", expand=True)
        self._themed_widgets.append(card)
        top = self.diagnostic_header = tk.Frame(card.body, bd=0)
        top.pack(fill="x")
        self._card_frames.append(top)
        self.full_check_btn = PillButton(top, text="完整自查", command=self.quick_action,
                                         variant="primary", padx=10, pady=5)
        self.routes_check_btn = PillButton(top, text="只查分流", command=self.check_routing,
                                           variant="tonal", padx=10, pady=5)
        self._themed_widgets.extend((self.full_check_btn, self.routes_check_btn))
        aid = PillButton(top, text="网络急救", command=self.open_rescue, variant="tonal", padx=10, pady=5)
        self._themed_widgets.append(aid)
        aid.pack(side="right", padx=(6, 0))
        self.full_check_btn.pack(side="right")
        self.routes_check_btn.pack(side="right", padx=(4, 6))
        heading = tk.Label(top, text="自查与修复", font=FONT_TITLE, anchor="w")
        heading.pack(side="left", fill="x", expand=True)
        self._text_labels.append(heading)
        self._wrap_text(heading)
        self._set_quick(text=self.quick_button.label.cget("text"), state="normal")
        note = tk.Label(card.body, font=FONT_SM, anchor="w",
                        text="只查分流会跳过测速。完整自查还会测试服务连通性。修复前会请你确认。")
        note.pack(fill="x", pady=(4, 0))
        self._wrap_text(note)
        self._muted_labels.append(note)
        headline = self._diagnostic_headline = tk.Frame(card.body, bd=0)
        self.diagnostic_title = tk.StringVar()
        self._diagnostic_expanded = False
        self._repair_comparison = None
        self.diagnostic_details_btn = PillButton(
            headline, text="展开明细 ▸", command=self._toggle_diagnostic_details, padx=9, pady=5)
        self._themed_widgets.append(self.diagnostic_details_btn)
        title = self._diagnostic_title_label = tk.Label(
            headline, textvariable=self.diagnostic_title, font=FONT_BOLD, anchor="w",
            wraplength=int(510 * self.scale), justify="left")
        title.pack(side="left", fill="x", expand=True)
        self._text_labels.append(title)
        actions = self.diagnostic_actions = tk.Frame(card.body, bd=0)
        actions.pack(fill="x", pady=(6, 8))
        self._diagnostic_primary = tk.Frame(actions, bd=0)
        self._diagnostic_primary.pack(side="left")
        row = self._diagnostic_tools = tk.Frame(actions, bd=0)
        row.pack(side="right")
        self._diagnostic_compact = False
        self._card_frames.extend((headline, actions, self._diagnostic_primary, row))
        self.diagnostic_copy_btn = PillButton(row, text="复制摘要", command=self.copy_diagnostics,
                                              padx=9, pady=5)
        self.diagnostic_copy_btn.configure(state="disabled")
        self.diagnostic_export_btn = PillButton(row, text="导出报告", command=self.export_diagnostics,
                                                padx=9, pady=5)
        self.diagnostic_export_btn.configure(state="disabled")
        self.egress_btn = PillButton(row, text="核对出口 IP", command=self.run_egress_check,
                                     padx=9, pady=5)
        self.egress_btn.pack(side="right", padx=(0, 6))
        self._themed_widgets.append(self.egress_btn)
        self.egress_note = tk.StringVar(value="通过 Claude 和 Muse 分别查询公网 IPv4，联网前会请你确认。")
        note = self._diagnostic_note = tk.Label(card.body, textvariable=self.egress_note, anchor="w", justify="left",
                        font=FONT_SM, wraplength=int(510 * self.scale))
        self._wrap_text(note)
        self._muted_labels.append(note)
        row = self._diagnostic_primary
        self.diagnostic_next_btn = PillButton(row, text="", command=self.diagnostic_next,
                                              variant="primary", padx=9, pady=5)
        self._themed_widgets.extend((self.diagnostic_copy_btn, self.diagnostic_export_btn,
                                     self.diagnostic_next_btn))
        self.diagnostic_repair_btn = PillButton(
            row, text="修复并复查", command=self.repair_diagnostics,
            variant="primary", padx=9, pady=5,
        )
        self._themed_widgets.append(self.diagnostic_repair_btn)
        for target in (actions, row, self._diagnostic_tools):
            target.bind("<Configure>", self._fit_diagnostic_actions, add="+")

        selection = tk.Frame(card.body, bd=0)
        selection.pack(fill="x", pady=(2, 8))
        self._card_frames.append(selection)
        self.diagnostic_edit_probe_btn = PillButton(
            selection, text="选择测速项",
            command=lambda: self.open_probe_selector(expand=True), variant="tonal", padx=9, pady=4,
        )
        self.diagnostic_edit_probe_btn.pack(side="right", padx=(8, 6))
        self._themed_widgets.append(self.diagnostic_edit_probe_btn)
        count_label = tk.Label(
            selection, textvariable=self.domestic_probe_count, font=FONT_SM, anchor="e",
        )
        count_label.pack(side="right")
        self._muted_labels.append(count_label)
        selection_hint = tk.Label(selection, text="国产模型 · 勾选只影响测速，不改变直连规则。",
                                  font=FONT_SM, anchor="w")
        selection_hint.pack(fill="x", expand=True)
        self._wrap_text(selection_hint)
        self._muted_labels.append(selection_hint)
        body = tk.Frame(card.body, bd=0)
        body.pack(fill="both", expand=True)
        self._card_frames.append(body)
        self.diagnostic_text = tk.Text(body, height=1, width=1, wrap="word", relief="flat", bd=0, padx=10,
                                       pady=8, font=FONT, state="disabled", takefocus=True,
                                       highlightthickness=0, spacing2=2)
        scrollbar = ttk.Scrollbar(body, orient="vertical", command=self.diagnostic_text.yview,
                                  style="Inset.Vertical.TScrollbar")
        scrollbar.pack(side="right", fill="y")
        self.diagnostic_text.configure(yscrollcommand=scrollbar.set)
        self.diagnostic_text.pack(side="left", fill="both", expand=True)
        self.diagnostic_text.tag_bind("route-link", "<Enter>", lambda _: self.diagnostic_text.configure(cursor="hand2"))
        self.diagnostic_text.tag_bind("route-link", "<Leave>", lambda _: self.diagnostic_text.configure(cursor="xterm"))
        self.diagnostic_text.tag_bind("network-care", "<Button-1>", lambda _: self._open_network_care())
        for slot in ROUTE_ORDER:
            for prefix in ("home/", "route/"):
                self.diagnostic_text.tag_bind(
                    prefix + slot, "<Button-1>",
                    lambda _, name=slot, home=prefix == "home/": self._diagnostic_route(name, home))
        from orbit_panels import CheckGuide
        self.diagnostic_guide = CheckGuide(body, self, aid)
        self._render_diagnostic_text()

    def _diagnostic_layout(self, report):
        # Keep the result actions out of the initial tab order. A previous
        # snapshot remains readable but cannot be shared as a live diagnosis.
        headline, actions = self._diagnostic_headline, self.diagnostic_actions
        note = self._diagnostic_note
        if report or self.diagnostic_title.get():
            if not headline.winfo_manager():
                headline.pack(fill="x", pady=(6, 0), before=actions)
        else:
            headline.pack_forget()
        if report and not report.stale:
            if not self.diagnostic_copy_btn.winfo_manager():
                self.diagnostic_copy_btn.pack(side="right", before=self.egress_btn)
                self.diagnostic_export_btn.pack(side="right", padx=(0, 6), before=self.egress_btn)
        else:
            self.diagnostic_copy_btn.pack_forget()
            self.diagnostic_export_btn.pack_forget()
        inline = not report and not self._diagnostic_primary.pack_slaves()
        if getattr(self, "_diagnostic_inline", None) != inline:
            self._diagnostic_inline = inline
            note.pack_forget()
            if inline:
                note.pack(in_=actions, side="left", fill="x", expand=True, padx=(0, 8))
            else:
                note.pack(in_=actions.master, after=actions, fill="x", pady=(0, 5))

    def _fit_direct_actions(self, event=None):
        button = self.repair_minimax_btn
        if not button.winfo_exists() or not self.repair_direct_btn.winfo_exists():
            return
        bar = button.master
        if not domestic_probe_targets(self.s):
            if button.winfo_manager():
                button.grid_remove()
            if bar.winfo_manager():
                bar.grid_remove()
            return
        width = event.width if event else bar.master.winfo_width()
        actions = self.repair_direct_btn.winfo_reqwidth()
        if self._offer_minimax:
            actions += button.winfo_reqwidth() + 8
        below = width < actions + round(280 * self.scale)
        if not bar.winfo_manager() or bar.grid_info()["row"] != int(below):
            bar.grid(row=int(below), column=int(not below), sticky="w" if below else "e",
                     padx=(0 if below else 8, 0), pady=(4 if below else 0, 0))
        stack = width < actions
        if not self._offer_minimax:
            if button.winfo_manager():
                button.grid_remove()
        elif button.winfo_manager() != "grid" or button.grid_info()["row"] != int(stack):
            button.grid(row=int(stack), column=int(not stack), sticky="w",
                        padx=(0 if stack else 6, 0), pady=(4 if stack else 0, 0))

    def _direct_feedback(self):
        if not hasattr(self, "direct_note"):
            return
        targets = domestic_probe_targets(self.s)
        health = self.domestic_health
        failed = [d for d in targets if d in health and not health[d].get("ok")]
        suggested = self._direct_timeout_suggestion()
        measured = bool(targets) and all(d in health for d in targets)
        if suggested:
            caption = f"改为 {suggested // 1000} 秒并复测"
        elif failed:
            caption = "修复并复测"
        else:
            caption = "重新测速" if measured else "测试已选模型"
        if self.repair_direct_btn.label.cget("text") != caption:
            self.repair_direct_btn.set_text(caption)
        text = []
        if suggested:
            late = [domestic_probe_host(d) for d in failed if health[d].get("suggested_timeout_ms")]
            text.append("、".join(late[:3]) + f" 响应较慢。建议把国产测速超时改为 {suggested // 1000} 秒。")
        elif failed:
            names = "、".join(domestic_probe_host(d) for d in failed[:3])
            more = f" 等 {len(failed)} 项" if len(failed) > 3 else ""
            hint = ("修复时会给失败项更长时间，不改保存的超时。" if self.s.domestic_timeout_ms < 30000
                    else "已使用 30 秒超时，可点修复重试。")
            text.append(f"未测通 {names}{more}。" + hint)
        elif measured:
            text.append(f"已选 {len(targets)} 项直连测速通过。未验证账号和模型回复。")
        elif not targets:
            text.append("点上方模型名称勾选，或点「推荐项」快速选择。")
        else:
            text.append("只测试已选 API，不切换节点。")
        gap = (minimax_gap_finding(self.s, self.live_rules)
               if self.runtime.get("mode") == "rule" and self.live_rules and not self.connection_stale else None)
        self._offer_minimax = bool(gap and gap.code == "domestic.minimax_missing" and gap.level == "warning")
        if self._offer_minimax:
            text.append(f"已选模型的国内接口 {MINIMAX_API} 暂无直连规则。")
        elif any(d in MINIMAX_HOSTS for d in targets):
            text.append("MiniMax 测试 API 入口，不测官网。")
        detail = " ".join(text)
        if self.direct_note.get() != detail:
            self.direct_note.set(detail)
        self._fit_direct_actions()

    def _direct_timeout_suggestion(self):
        return max((self.domestic_health.get(d, {}).get("suggested_timeout_ms", 0)
                    for d in domestic_probe_targets(self.s)
                    if self.domestic_health.get(d, {}).get("suggested_timeout_ms") in (8000, 15000, 30000)
                    and self.domestic_health[d]["suggested_timeout_ms"] > self.s.domestic_timeout_ms), default=0)

    def _change_probe_timeout(self, _event=None):
        timeout = int(self.probe_timeout.get().split()[0])
        if self.save(domestic_timeout_ms=timeout * 1000):
            self.domestic_health.clear()
            self.domestic_next_due = 0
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
            chip.set_text(f"◐ {label} {count}/{len(domains)}" if count and not full else label)
            chip.set_enabled(bool(domains) and not self.diagnostic_busy and not self.diagnostic_repairing)
            chip.set_selected(full)
        count = len(selected)
        self.domestic_probe_selected_count = count
        self._direct_feedback()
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
                f"已选 {len(selected)} 个国产测速域名，直连规则保持不变。点「一键自查」立即测试。",
                "#219b67",
            )
            return True
        self._refresh_domestic_probe_vars()
        if self.s.domestic_probe_domains == previous:
            self.display("保存失败，已恢复上次勾选。直连规则保持不变。", "#db4444")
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
                f"{self.domestic_probe_count.get()} · 直连规则不变",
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
            self._recovery_focus = "domestic" if desired else ""
            self._sync_recovery_button()
            self._set_probe_panel_visibility()
            self._controls_focus = self.probe_panel if desired else self.route_grid
            self._queue_controls_size()

    def _set_probe_panel_visibility(self):
        expanded = self.s.probe_panel_expanded
        if expanded:
            # Until scrolled into view a newly packed canvas child can still be
            # 1px wide. Its sibling already knows the actual card body width.
            if not self.probe_panel.winfo_manager():
                self._layout_probe_chips(self._probe_grid, width=self.route_grid.winfo_width())
            self.probe_panel.pack(fill="x", pady=(2, 0))
        else:
            self.probe_panel.pack_forget()
        count = getattr(self, 'domestic_probe_selected_count', 0)
        self.probe_selector_btn.set_text("收起国产测速 ▾" if expanded else f"国产测速 · 已选 {count} ▸")
        self.update_route_cards()

    def _recovery_target(self):
        page = self.active_page
        focus = getattr(self, "_recovery_focus", "")
        return target_for(
            page, settings_section=self._settings_key, home=self.home.surface.slot, trend=self.observation.slot,
            group=next((key for key in ROUTE_ORDER if self.s.route_bindings.get(key) == self.s.group), ""),
            direct_open=self.s.probe_panel_expanded and focus in ("", "domestic"),
            quality_open=self.s.quality_panel_expanded and focus in ("", "quality"),
            apps_open=focus == "apps" and self.app_routes.expanded,
            read_failed=self.config_read_failed,
        )

    def _sync_recovery_button(self):
        if hasattr(self, "recovery_button"):
            label = ("重新自查" if self.active_page == 3 and self._diagnostic_history()
                     and not self.config_read_failed else self._recovery_target().label)
            if self.recovery_button.label.cget("text") != label:
                self.recovery_button.set_text(label)

    def recover(self, scope=None):
        """Use only the current page and verified state, never parse user-facing log text."""
        scope = scope or self._recovery_target().scope
        if scope == "quality" and not self.config_read_failed:
            # The footer is a second entry to the same read-only evaluation.
            self.launch_quality_evaluation()
            return
        if self._recovery_confirming or self.diagnostic_repairing or self._restore_blocked():
            self.display("另一项操作正在处理，完成后再修复。", "gray")
            return
        if scope == "backup":
            self.restore_config(automatic=CONFIG.with_suffix(".backup.json").is_file())
            return
        if self.config_read_failed:
            self.retry_config_read()
            return
        if scope == "appearance":
            self.apply_theme(resolved_theme(self.s))
            self._queue_hero()
            self._queue_controls_size()
            self.display("已按当前主题重绘界面，保留所有外观设置。", "#219b67")
            return
        if self._repair_blocked():
            self.display("正在处理其他任务，请完成后再修复。未排队修改网络。", "gray")
            return
        if self._repair_draft():
            self.display("还有未保存的输入。请先保存或撤销，修复不会替你提交。", "#deab22")
            return
        if scope == "diagnostics" and self.active_page == 3 and (old := self._diagnostic_history()):
            self.start_diagnostics(routing_only=old.routing_only)
            return
        if scope == "apps":
            self.check_routing()
            return
        if scope == "update":
            self.check_updates(manual=True)
            return
        if scope == "connect" or self.connection_stale or not self.data:
            if local_controller_port(self.s.api) and (self.connection_stale or not self.data):
                self.bind_flclash(diagnose=True)
            else:
                # Keep a manually configured controller and its credentials.
                self.runtime_next_due = 0
                self.launch("refresh")
                self.refresh_runtime(manual=True)
            return
        if self._home_failed_runtime or not self.runtime:
            self.refresh_runtime(manual=True)
            return
        if scope == "diagnostics" and self.active_page == 3 and self._shareable_diagnostics():
            report = self.diagnostic_report
            plan = diagnostic_repair_plan(report, independent=self.independent)
            if plan and plan.kind != "minimax":
                self.repair_diagnostics()
                return
            if not plan and diagnostic_next_action(report) == "network":
                self._open_network_care()
                return
            if report.action == "bind":
                if report.routing_only:
                    self.bind_flclash(diagnose="routes")
                else:
                    self.recover("connect")
                return
            if report.routing_only and not plan and report.action not in ROUTE_ORDER:
                self.check_routing()
                return
            if report.action in ROUTE_ORDER:
                scope = report.action
            elif plan and plan.kind == "minimax":
                self.display("如需修改直连规则，请点「修复直连」查看范围并确认。", "gray")
                return
        if scope in ("minimax", "routes", "diagnostics"):
            if scope == "minimax" and (not minimax_rule_missing(self.s) or not any(
                    domain in MINIMAX_HOSTS for domain in domestic_probe_targets(self.s))):
                self.display("已选接口无需新增直连规则。可在「国产测速」中检查连通性。", "gray")
                return
            self.start_diagnostics(repair_scope=scope)
            return
        if scope not in ROUTE_ORDER:
            return
        if (self.runtime.get("mode") != "rule" or scope in self.route_conflicts
                or (scope == "other" and self.active_other_target() != self.s.route_bindings.get(scope))):
            self.start_diagnostics(repair_scope="routes")
            return
        if scope == "domestic":
            wait = math.ceil(self.domestic_retry_until - time.monotonic())
            if wait > 0:
                self.display(f"控制器暂时限制测速，{wait} 秒后再修复直连。", "#deab22")
                return
            if "domestic" in route_domain_conflicts(self.s):
                self.select_page(2, settings_section="routes")
                self._show_domains(True)
                self.display("国产域名与其他组重叠，请先核对域名。未改动直连规则。", "#deab22")
                return
            if not domestic_probe_targets(self.s):
                self.open_probe_selector(True)
                self.display("请先选择要测试的国产接口。已保留你的空选择。", "#deab22")
                return
            suggested = self._direct_timeout_suggestion()
            if suggested:
                if not self._confirm_recovery(
                        "延长国产测速超时",
                        f"部分接口在更长时间内有响应。将所有国产测速的等待上限从 "
                        f"{self.s.domestic_timeout_ms // 1000} 秒改为 {suggested // 1000} 秒并复测。"
                        "保留原有勾选和分流。确认修改？"):
                    return
                if suggested != self._direct_timeout_suggestion() or not self.save(domestic_timeout_ms=suggested):
                    return
                self.domestic_health.clear()
                self._refresh_domestic_probe_vars()
        else:
            group = self.s.route_bindings.get(scope)
            if group not in self.data and group != "DIRECT":
                self.start_diagnostics(repair_scope="routes")
                return
        self.launch_multi(probe_all=False, allow_switch=False, only_slot=scope, recovery=True)

    def _confirm_recovery(self, title, detail):
        if self._recovery_confirming or self._repair_blocked():
            return False
        before = self._repair_state()
        self._recovery_confirming = True
        try:
            confirmed = messagebox.askyesno(title, detail, parent=self.root, default="no")
        finally:
            self._recovery_confirming = False
        if not confirmed:
            self.display("已取消修复，未修改设置或节点。", "gray")
            return False
        if (before != self._repair_state() or self._repair_blocked()
                or self.diagnostic_repairing or self._repair_draft()):
            self.display("确认期间状态已改变，未执行修复。", "#deab22")
            return False
        return True

    def _finish_repair_scan(self, request, report):
        scope, state = request
        if self._repair_state(scanning=True) != state or self.active_page != 3 or not self._shareable_diagnostics():
            self.display("核对期间页面或配置发生变化，已取消修复。", "#deab22")
            return
        plan = diagnostic_repair_plan(report, independent=self.independent)
        if ((scope == "minimax" and (not plan or plan.kind != "minimax"))
                or (plan and plan.kind == "minimax" and scope != "minimax")):
            if plan and plan.kind == "minimax":
                self.display("直连规则需要单独确认。请点「修复直连」查看具体变更。", "#deab22")
            else:
                self.display("已复查，未找到可单独修复的直连规则。没有更改设置。", "gray")
        elif plan:
            self.repair_diagnostics()
        elif scope == "diagnostics" and diagnostic_next_action(report) == "network":
            self._open_network_care()
        elif report.important_findings:
            self.display("已复查。没有可安全自动修改的规则，请按提示处理。", "#deab22")
        else:
            self.display("当前检查范围内未发现需要修复的问题，未改动设置。", "#219b67")

    def _repair_blocked(self):
        return any(getattr(self, name, False) for name in (
            "busy", "runtime_busy", "egress_busy", "updating", "diagnostic_busy", "diagnostic_waiting",
            "override_cancel", "closing", "config_read_failed", "pending",
        ))

    def _repair_draft(self):
        return bool(getattr(self, "dirty", False) or self._has_domain_draft()
                    or (hasattr(self, "group_timing_vars") and self._timing_edited())
                    or any(var.get().strip() != str(getattr(self.s, key))
                           for key, var in getattr(self, "fields", {}).items()))

    def _repair_state(self, *, scanning=False):
        # diagnostics_done rejects external evidence changes before publishing
        # a scan. Publishing new evidence can itself invalidate the prior one.
        keys = ("s", "generation", "runtime_revision", "form_revision", "quality_signature",
                "connection_stale", "active_page")
        if not scanning:
            keys += ("evidence_revision",)
        return tuple(getattr(self, key, None) for key in keys)

    def _diagnostic_options(self, scope=""):
        if scope in ("minimax", "routes"):
            return {"routing_only": True}
        remaining = getattr(self, "domestic_retry_until", 0) - time.monotonic()
        options = {"domestic_retry_after": math.ceil(remaining)} if remaining > 0 else {}
        # Home and the full report must consume the same model evidence.
        # A quota read alone cannot assign a log event to the new exit.
        if getattr(self, "_profile_confirming", False):
            options["model_log_after"] = math.inf
        elif getattr(self, "_google_log_after", None) is not None:
            options["model_log_after"] = self._google_log_after
        startup = getattr(self, "_startup_regions", None)
        if startup and (status := startup.status()):
            options["startup_status"] = status
        return options

    def _wait_to_confirm_repair(self, token, report, remaining=40):
        # The callback can only request a fresh confirmation, never apply a plan.
        if getattr(self, "_waiting_repair", None) is not token:
            return
        if (self.closing or self.diagnostic_report is not report or not self._shareable_diagnostics()
                or self.diagnostic_repairing):
            self._waiting_repair = None
            return
        if not self._repair_blocked():
            self._waiting_repair = None
            self.repair_diagnostics()
        elif remaining and (self.busy or self.pending):
            self.root.after(250, self._wait_to_confirm_repair, token, report, remaining-1)
        else:
            self._waiting_repair = None
            self.display("后台操作尚未完成，未修改网络。请稍后再点修复。", "#deab22")

    def repair_diagnostics(self):
        if self.diagnostic_repairing or self.diagnostic_busy or self.override_cancel is not None:
            return
        if getattr(self, "_waiting_repair", None) is not None:
            return
        if self._repair_blocked():
            if ((getattr(self, "busy", False) or getattr(self, "pending", None))
                    and self._shareable_diagnostics() and not self.diagnostic_waiting
                    and not self._restore_blocked()):
                self._waiting_repair = object()
                self.display("正在等后台同步结束，随后会请你确认修复。离开本页可取消。", "gray")
                self._wait_to_confirm_repair(self._waiting_repair, self.diagnostic_report)
                return
            self.display("当前有任务进行中，完成后即可修复。", "#deab22")
            return
        report = self.diagnostic_report
        plan = diagnostic_repair_plan(report, independent=self.independent)
        if not plan or not self._shareable_diagnostics():
            return
        if self._repair_draft():
            self.display("有尚未保存的修改，请先确认输入再修复。未更改网络。", "#deab22")
            return
        previous = self._repair_state()
        self.diagnostic_repairing = True
        self._prepare_diagnostic_repair(plan, report, previous)

    def _confirm_diagnostic_repair(self, plan, report, previous):
        if not messagebox.askyesno(plan.summary, plan.detail + "\n\n确认修改并重新自查？",
                                   parent=self.root, default="no"):
            self.diagnostic_repairing = False
            self.display("已取消修复，未修改设置或节点。", "gray")
            return
        if (self.diagnostic_report is not report or not self._shareable_diagnostics()
                or previous != self._repair_state()
                or self._repair_blocked() or self._repair_draft()):
            self.diagnostic_repairing = False
            self.display("确认期间状态已变化，本次未修改。请重新自查。", "#deab22")
            return
        self._repair_comparison = RepairComparison.start(plan, report)
        return True

    def _prepare_diagnostic_repair(self, plan, report, previous):
        if self.independent or report.independent:
            self.diagnostic_repairing = False
            self.display("自查模式与当前连接不符，请重新自查。", "#deab22")
            return
        if not self._confirm_diagnostic_repair(plan, report, previous):
            return
        expected = report.evidence
        if plan.kind in ("override", "minimax"):
            self.diagnostic_waiting = True
            self._set_diagnostic_selection_enabled(False)
            self.configure_override(confirmed=True, repair_evidence=expected)
            if self.override_cancel is None:
                self._repair_comparison = None
                self.diagnostic_waiting = False
                self.diagnostic_repairing = False
                self._set_diagnostic_selection_enabled(True)
            return
        self.diagnostic_busy = True
        job = self._diagnostic_job = object()
        self._diagnostic_revision = getattr(self, "evidence_revision", 0)
        self._set_quick(text="修复并复查…", state="disabled")
        self._set_diagnostic_selection_enabled(False)
        self.show_diagnostics(None)
        initial_pools = dict(getattr(self, "initial_pools", {}))
        settings = self.s
        generation, revision = self.generation, self.runtime_revision

        options = self._diagnostic_options("routes" if report.routing_only else "")

        def worker():
            stage = "切换规则模式"
            try:
                api = Controller(settings)
                require_current_evidence(api, settings, expected)
                api.set_mode("rule")
                stage = "复查"
                report = run_diagnostics(settings, initial_pools=initial_pools, **options)
            except Exception as exc:
                detail = str(exc)
                if settings.secret:
                    detail = detail.replace(settings.secret, "•••")
                prefix = "已切回规则模式，复查失败" if stage == "复查" else "切换规则模式未确认"
                report = error_report(f"{prefix}：{detail}", "settings")
            self.events.put(("diagnostics_done", generation, revision, report, settings, job))

        if not start_worker(worker) and self._diagnostic_job is job:
            self._diagnostic_job = None
            self.diagnostic_busy = self.diagnostic_repairing = False
            self._set_diagnostic_selection_enabled(True)
            self._set_quick(text="一键自查", state="normal")
            self.display(WORKER_UNAVAILABLE, "#deab22")

    def retry_config_read(self):
        """Recover the current file after a transient read failure, without restoring a backup."""
        if not self.config_read_failed or self._restore_blocked():
            self.display("请等待当前操作完成再重新读取配置。", "#deab22")
            return
        revision = self.form_revision
        if (self.dirty or self._timing_edited() or self._has_domain_draft()) and not messagebox.askyesno(
                "重新读取配置", "重新读取磁盘上的监控器设置后，未保存的输入将丢失。继续？",
                parent=self.root, default="no"):
            return
        if not self.config_read_failed or self._restore_blocked() or self.form_revision != revision:
            self.display("确认期间设置或任务已变化，请再次核对。", "#deab22")
            return
        settings, failed, warning, revision = _startup_snapshot()
        if failed or not CONFIG.is_file():
            self.select_page(2)
            self.display(warning or "未找到原配置，已保持停写。请核对原文件或从备份恢复。", "#deab22")
            return
        self._config_revision = revision
        if self._activate_preferences(settings, reread=True):
            self.display("已从磁盘重新读取监控器设置。" + warning, "#deab22" if warning else "#219b67")

    def _set_quick(self, *, text, state=None):
        """Keep the global shortcut and the self-check page in the same state."""
        if state is None:
            self.quick_button.set_text(text)
        else:
            self.quick_button.configure(text=text, state=state)
        if not hasattr(self, "full_check_btn"):
            return
        disabled = self.quick_button._disabled
        checking = text == "检查分流…"
        self.full_check_btn.configure(
            text="完整自查" if checking or text == "一键自查" else "连接并自查" if text == "一键连接" else text,
            state="disabled" if disabled else "normal")
        self.routes_check_btn.configure(
            text=text if checking else "只查分流",
            state="disabled" if disabled or text in ("一键连接", "重新读取配置") else "normal")
        if hasattr(self, "diagnostic_guide"):
            self.diagnostic_guide.sync()

    def quick_action(self):
        if self.config_read_failed:
            self.retry_config_read()
            return
        if not CONFIG.exists():
            self.bind_flclash(diagnose=True)
        else:
            self.start_diagnostics()

    def check_routing(self):
        """Inspect the active controller without service probes or queued repairs."""
        if self.config_read_failed or not self.s.api or self._repair_draft():
            self.display("请先确认连接并保存输入，再检查当前分流。", "#deab22")
            return
        if self.diagnostic_busy or self.diagnostic_waiting or self.override_cancel is not None or self.runtime_busy:
            self.display("正在处理其他任务，请完成后再查分流。", "gray")
            return
        self.start_diagnostics(routing_only=True)

    def _cancel_service_wait(self):
        """Release only a queued Home check, never a route check or repair."""
        if not getattr(self, "_waiting_service", None) or not self.diagnostic_waiting:
            return False
        self._waiting_service = None
        self.diagnostic_waiting = False
        return True

    def start_diagnostics(self, after_repair=False, *, repair_scope="", routing_only=False, service_slot=""):
        # Quick service checks stay on Home. A queued request retains the
        # precise slot and exit; it must never expand into the full scan.
        waiting = getattr(self, "_waiting_service", None) if self.diagnostic_waiting else None
        if waiting:
            slot, generation, identity = waiting
            if service_slot and service_slot != slot:
                self.display(f"正在等待检查 {HOME_NAMES[slot]}，完成后可查其他入口。", "gray")
                return
            service_slot = slot
            if generation != self.generation or identity != self._service_identity(slot):
                self._cancel_service_wait()
                self.display("当前出口或设置已变化，请重新检查服务入口。", "#deab22")
                self._refresh_home()
                return
        if service_slot:
            if (service_slot not in SERVICE_SLOTS or after_repair or repair_scope or routing_only
                    or self.diagnostic_busy or (self.diagnostic_waiting and not waiting)):
                self.display("已有检查任务，请完成后再试。", "gray")
                return
            if (self.override_cancel is not None or self.runtime_busy or self.config_read_failed
                    or self.connection_stale or self.egress_busy):
                if self._cancel_service_wait():
                    self._refresh_home()
                self.display("正在核对连接设置，请稍后再检查服务入口。", "#deab22")
                return
        if getattr(self, "config_read_failed", False):
            self.quick_action()
            return
        if getattr(self, "egress_busy", False):
            self.display("正在检查出口，完成后即可自查。", "gray")
            return
        if self.diagnostic_repairing and not after_repair:
            self.display("正在修复并复查，请稍候。", "gray")
            return
        # Open only on the user's initial request. A queued completion must
        # not bring a window back after the user has minimized it.
        if not self.diagnostic_waiting and not after_repair and not service_slot:
            if not repair_scope and not routing_only:
                self.root.deiconify()
                self.root.lift()
            self.select_page(3)
        if self.diagnostic_busy:
            return
        if self.override_cancel is not None or self.runtime_busy:
            self.diagnostic_waiting = False
            self._set_quick(text="一键自查", state="normal")
            self.show_diagnostics(error_report("正在应用设置，完成后请重新自查。"))
            return
        if not service_slot and self.busy and self.last_launch_kind == "quality" and not self.pending:
            # The scan is read-only and may be waiting on a large subscription.
            self.invalidate()
            self.busy = False
            self.active_worker_generation = None
        if self.diagnostic_waiting:
            routing_only = getattr(self, "_waiting_routes_only", False)
        comparison = getattr(self, "_repair_comparison", None)
        if after_repair and comparison:
            routing_only = comparison.routing_only
        self.diagnostic_waiting = self.busy
        self._waiting_service = ((service_slot, self.generation, self._service_identity(service_slot))
                                 if self.busy and service_slot else None)
        self._waiting_routes_only = self.busy and (routing_only or repair_scope in ("minimax", "routes"))
        if not after_repair:
            self._repair_comparison = None
        self._repair_request = (repair_scope, self._repair_state(scanning=True)) if repair_scope and not self.busy else None
        self._diagnostic_revision = self.evidence_revision
        narrow = routing_only or repair_scope in ("routes", "minimax")
        if service_slot:
            self._active_service = service_slot if not self.busy else ""
            self.display(("空闲后检查 " if self.busy else "正在检查 ") + HOME_NAMES[service_slot]
                         + " 服务入口，不切换节点。", "gray")
            self._refresh_home()
            if self.busy:
                return
        else:
            self._set_quick(text="检查分流…" if narrow else "自查中…", state="disabled")
            self.show_diagnostics(None)
        if narrow:
            self.diagnostic_title.set("正在核对连接、TUN 和规则，跳过测速…")
        if self.diagnostic_waiting:
            self.diagnostic_title.set("等待当前操作完成，随后只查分流…" if self._waiting_routes_only else "等待当前操作完成，随后自动自查…")
            return
        self.diagnostic_busy = True
        job = self._diagnostic_job = object()
        self._set_diagnostic_selection_enabled(False)
        initial_pools = dict(getattr(self, "initial_pools", {}))
        settings = self.s
        generation, revision = self.generation, self.runtime_revision

        options = self._diagnostic_options("routes" if routing_only else repair_scope)
        if not service_slot and not self.independent and (load := hydration_status(self)):
            options["subscription_status"] = load
        self._service_start = None
        if service_slot:
            options["service_slot"] = service_slot
            self._service_start = self._service_identity(service_slot)

        def worker():
            try:
                report = run_diagnostics(settings, initial_pools=initial_pools, **options)
            except Exception:
                report = replace(error_report("无法完成自查。请检查控制器是否仍然在线，再试一次。"),
                                 routing_only=bool(options.get("routing_only")), service_slot=service_slot,
                                 independent=self.independent)
            self.events.put(("diagnostics_done", generation, revision, report, settings, job))

        if not start_worker(worker):
            failed = replace(error_report(WORKER_UNAVAILABLE), routing_only=narrow,
                             service_slot=service_slot, independent=self.independent)
            self.events.put(("diagnostics_done", generation, revision, failed, settings, job))

    def _service_identity(self, slot):
        group = self.s.route_bindings.get(slot)
        return (self._quality_session(), group, path_identity(self.data, group),
                self.runtime_revision, self.evidence_revision)

    def _finish_service_check(self, slot, report, previous, superseded):
        self._active_service = ""
        same_endpoint = previous and (previous.api, previous.secret) == (self.s.api, self.s.secret)
        current = (same_endpoint and not superseded and report.service_slot == slot
                   and self._diagnostic_revision == self.evidence_revision)
        if not current or report.stale or self._service_start != self._service_identity(slot):
            if same_endpoint:
                self._record_diagnostic_limits(report, origin=previous)
            if current:
                # Either the controller saw a change before Home, or Home has
                # already observed a new path but still holds the old evidence.
                self._invalidate_evidence("检查期间出口或规则已变化，请重新自查。")
                self.next_node_sync = 0
            self.display("检查期间线路发生变化，本次结果未沿用。请重新检查入口。", "#deab22")
            self._refresh_home()
            return
        report = self._record_diagnostic_limits(report)
        issue = next((f for f in report.important_findings if f.level in ("error", "warning")), None)
        if report.evidence and self.leak_fingerprint and report.evidence != self.leak_fingerprint:
            self._invalidate_evidence("服务检查发现线路已变化，请重新自查。")
            self.next_node_sync = 0
            self.display("检测到新的出口或规则，正在同步，请核对后重试。", "#deab22")
        elif report.evidence:
            self.leak_fingerprint = report.evidence
            now = time.time()
            self._service_cache = merge_service_reports(getattr(self, "_service_cache", {}), report, now)
            card = merged_checks(self._service_cache, now).get(slot)
            if issue:
                note, color = issue.detail, "#deab22"
            elif card:
                note = card.entry
                color = "#219b67" if card.tone in ("success", "text") else "gray"
            else:
                note, color = "没有有效的入口结果，请重新检查。", "#deab22"
            self.display(f"{HOME_NAMES[slot]} 服务入口 · {note}", color)
        else:
            getattr(self, "_service_cache", {}).pop(slot, None)
            self.display(issue.detail if issue else "服务入口检查未完成，请核对连接。", "#db4444")
        self._refresh_home()

    def _record_diagnostic_limits(self, report, *, origin=None):
        if not report.read_only:
            cooldowns = dict(self.s.route_cooldowns)
            changed = False
            for item in report.findings:
                if origin is not None:
                    # A late reply can still contain a real backoff. Never replay
                    # a countdown, or transfer it to another probe or binding.
                    if item.code == "domestic.paused" and item.action == "domestic":
                        if domestic_probe_targets(origin) != domestic_probe_targets(self.s):
                            continue
                    elif (item.code not in {"controller.rate_limit", "service.rate_limit",
                                           "service.spend_limit", "service.transient"}
                          or item.action not in RELIABILITY_ROUTES
                          or origin.route_bindings.get(item.action) != self.s.route_bindings.get(item.action)):
                        continue
                if item.code == "domestic.paused" and item.action == "domestic" and item.retry_after > 0:
                    retry = min(86400, max(1, item.retry_after))
                    self.domestic_retry_until = max(self.domestic_retry_until, time.monotonic() + retry)
                if item.retry_after > 0 and item.action in RELIABILITY_ROUTES and item.code != "service.cooldown":
                    retry = min(86400, max(1, item.retry_after))
                    deadline = time.time() + retry
                    if deadline > cooldowns.get(item.action, 0):
                        cooldowns[item.action] = deadline
                        cooldowns[item.action + ":kind"] = item.cooldown_kind
                        changed = True
            cooldowns = normalize_cooldowns(cooldowns)
            if changed:
                if not self.save(route_cooldowns=cooldowns):
                    # Rate limits still apply while storage is unavailable.
                    self.s = replace(self.s, route_cooldowns=cooldowns)
                    self._cooldown_dirty = True
                    item = Finding("冷却时间未能写入配置", "warning",
                                   "本次运行仍会暂停相关探测。请检查配置文件权限并重新保存。",
                                   "settings", "storage.cooldown")
                    report = replace(report, findings=(item, *report.findings))
                self.update_route_cards()
        return report

    def show_diagnostics(self, report):
        previous = getattr(self, "diagnostic_report", None)
        if report and report.stale and not report.read_only:
            reason = next((item.detail for item in report.findings if item.code == "route.result_stale"), "")
            report = report.expired(reason)
        elif report and report is not previous:
            if report.evidence and report.evidence == getattr(self, "_last_override_evidence", ""):
                plan = diagnostic_repair_plan(report, independent=self.independent)
                if plan and plan.kind == "override":
                    detail = ("请核对独立内核的域名和组绑定。已暂停重复修复。" if self.independent else
                              "请确认当前订阅已加载最新覆写，并核对原订阅或自定义脚本的规则顺序。已暂停重复修复。")
                    unchanged = Finding("应用后规则仍未变化", "warning", detail, "settings", "route.repair_unchanged")
                    report = replace(report, findings=(unchanged, *report.findings))
            report = self._record_diagnostic_limits(report)
            if report.evidence and getattr(self, "_profile_confirming", False):
                report = report.expired("订阅节点尚未确认。本次结果仅供回顾，请同步后重新自查。")
        if report:
            self._service_cache = merge_service_reports(getattr(self, "_service_cache", {}), report, time.time())
        self._diagnostic_snapshot = None
        self._diagnostic_endpoint = (self.s.api, self.s.secret) if report else None
        self.diagnostic_report = report
        if report is not previous or not report:
            self._diagnostic_expanded = False
        if report and report.stale:
            self.diagnostic_title.set(f"{report.time:%m-%d %H:%M:%S} · 上次自查（只读），请重新自查")
        else:
            self.diagnostic_title.set(f"{report.time:%m-%d %H:%M:%S} · {report.headline}" if report else "正在读取并检测…")
        share = "normal" if self._shareable_diagnostics() else "disabled"
        self.diagnostic_copy_btn.configure(state=share)
        self.diagnostic_export_btn.configure(state=share)
        self.diagnostic_next_btn.pack_forget()
        self.diagnostic_repair_btn.pack_forget()
        action_labels = {"bind": "重新连接", "settings": "打开设置", "recheck": "重新自查",
                         "apps": "查看应用分流", "network": "检查接管",
                         "subscriptions": "核对订阅", "hydrate": "补载附加来源",
                         "google": "查看 Google", "codex": "查看 Codex", "claude": "查看 Claude",
                         "muse": "查看 Muse", "other": "其他流量", "domestic": "国产直连"}
        plan = diagnostic_repair_plan(report, independent=self.independent)
        self._capture_offer = None
        action = diagnostic_next_action(report)
        if (action in action_labels and not (plan and plan.kind == "minimax" and action == "domestic")):
            label = action_labels[action]
            self._capture_offer = self._network_offer() if action == "network" and not plan else None
            if self._capture_offer:
                label = "开启 TUN 接管"
            elif action == "network" and all(item.code == "leak.tun_strict_route" for item in report.important_findings):
                label = "复查保护"
            self.diagnostic_next_btn.set_text(label)
            self.diagnostic_next_btn.pack(side="left", padx=(0, 6))
        if plan and not self.diagnostic_busy and not self.diagnostic_repairing:
            self.diagnostic_repair_btn.set_text({"override": "修复分流", "minimax": "修复直连",
                                                 "rule_mode": "切回规则模式"}[plan.kind])
            self.diagnostic_repair_btn.pack(side="left", padx=(0, 6))
        self._render_diagnostic_text()
        if hasattr(self, "diagnostic_actions"):
            self._fit_diagnostic_actions()
        if hasattr(self, "recovery_button"):
            self._sync_recovery_button()

    def _fit_diagnostic_actions(self, _event=None):
        # Tk may deliver a final Configure while destroying sibling widgets.
        row = self.diagnostic_actions
        if (self.closing or not row.winfo_exists() or not self._diagnostic_title_label.winfo_exists()
                or not self._diagnostic_note.winfo_exists() or not self._diagnostic_tools.winfo_exists()
                or not self._diagnostic_primary.winfo_exists()):
            return
        available = row.winfo_width()
        if available < 2:
            return
        if getattr(self, "_diagnostic_width", None) != available:
            self._diagnostic_width = available
            self._diagnostic_title_label.configure(wraplength=max(120, available-round(118*self.scale)))
        primary, tools = self._diagnostic_primary, self._diagnostic_tools
        # The action may have just changed from a short navigation caption
        # to a longer repair. Frame widths still describe the previous row.
        buttons = primary.pack_slaves()
        primary_width = sum(button.content_width() + 6 for button in buttons)
        tools_width = sum(button.content_width() for button in tools.pack_slaves()) + 12
        compact = bool(buttons) and available < primary_width + tools_width + 6
        if compact != self._diagnostic_compact:
            self._diagnostic_compact = compact
            primary.pack_configure(side="top" if compact else "left", anchor="w")
            tools.pack_configure(side="top" if compact else "right", anchor="w", pady=(5, 0) if compact else 0)

    def _toggle_diagnostic_details(self):
        if self.diagnostic_report is not None or getattr(self, "_diagnostic_snapshot", None) is not None:
            self._diagnostic_expanded = not self._diagnostic_expanded
            self._render_diagnostic_text()

    def _diagnostic_route(self, slot, home=False):
        # A link may have been rendered before a controller refresh. Only
        # navigate within the app; never run a fix, test or switch from text.
        if (slot not in ROUTE_ORDER or not self._shareable_diagnostics()
                or not any(item.action == slot for item in self.diagnostic_report.important_findings)):
            return
        if home:
            self.select_page(5)
            self.home.surface.activate("pick/" + slot)
        elif slot == "domestic":
            self.open_probe_selector(True)
        elif slot == "other":
            self.focus_route(slot, open_apps=False)
        else:
            self.focus_route(slot)

    def _render_diagnostic_text(self, snapshot=None):
        report = snapshot or self.diagnostic_report or getattr(self, "_diagnostic_snapshot", None)
        expanded = self._diagnostic_expanded
        interactive = snapshot is None and self._shareable_diagnostics()
        view = self.diagnostic_text
        if getattr(self, "closing", False) or not view.winfo_exists():
            return
        if hasattr(self, "_diagnostic_headline"):
            self._diagnostic_layout(report)
        if hasattr(self, "diagnostic_guide"):
            self.diagnostic_guide.present(not report and not self.diagnostic_busy
                                          and not self.diagnostic_waiting)
        details = getattr(self, "diagnostic_details_btn", None)
        if details is not None and details.winfo_exists() and self._diagnostic_title_label.winfo_exists():
            details.pack_forget()
            if report and (len(report.important_findings) < len(report.findings)
                           or any(item.history for item in report.findings)):
                details.set_text("收起明细 ▾" if expanded else f"展开 {len(report.findings)} 项 ▸")
                details.pack(side="right", before=self._diagnostic_title_label)
        view.configure(state="normal", cursor="xterm")
        view.delete("1.0", "end")
        if report:
            passed = sum(item.level == "ok" for item in report.findings)
            info = sum(item.level == "info" for item in report.findings)
            scope = "只查分流（未测速）" if report.routing_only else "完整自查"
            view.insert("end", f"{report.time:%m-%d %H:%M:%S}   ·   {scope}   ·   {passed} 项正常   ·   {info} 项说明\n\n", "info")
            if report.review:
                view.insert("end", report.review + "\n\n", "info")
            rows = report.ordered_findings if expanded else report.important_findings
            if not rows:
                view.insert("end", "上次自查未发现异常或提醒。\n" if report.stale else
                            "当前没有需要处理的异常或提醒。\n", "ok")
                if report.findings:
                    view.insert("end", "展开明细查看规则和接管详情。" if report.routing_only else
                                "展开明细查看各线路测速和检查范围。")
            for item in rows:
                view.insert("end", f"{LEVELS[item.level]}  {item.title}", item.level)
                if item.code in NETWORK_CODES and interactive:
                    label = "查看保护" if item.code == "leak.tun_strict_route" else "检查接管"
                    view.insert("end", f"    {label} ›", ("route-link", "network-care"))
                elif item.level in ("error", "warning") and item.action in ROUTE_ORDER and interactive:
                    probe = item.code == "probe.unverified"
                    tag = ("home/" if probe else "route/") + item.action
                    label = "首页复测" if probe else ("选择测速项" if item.action == "domestic" else "查看线路")
                    view.insert("end", f"    {label} ›", ("route-link", tag))
                view.insert("end", "\n" + item.detail + "\n")
                if expanded and item.history:
                    view.insert("end", "历史对照 · " + item.history + "。\n", "info")
                view.insert("end", "\n")
        elif getattr(self, "diagnostic_busy", False) or getattr(self, "diagnostic_waiting", False):
            view.insert("end", "正在核对当前连接", "guide-title")
            view.insert("end", "\n可以先去其他页面，完成后在这里查看结果。", "guide-body")
        else:
            for title, suggestion in (
                ("某个服务打不开", "选「完整自查」，查看哪些服务能连上，以及下一步怎么处理。"),
                ("切换节点后走错线路", "选「只查分流」，核对域名规则、策略组和实际选择的节点。"),
                ("所有节点都超时", "打开「网络急救」，先排查基础网络和代理接管冲突。"),
            ):
                view.insert("end", title + "\n", "guide-title")
                view.insert("end", suggestion + "\n", "guide-body")
        view.configure(state="disabled")
        view.yview_moveto(0)

    def _copy_text(self, text, button=None):
        op = self._new_action("copy")
        self._start_feedback(op, button)
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
        except tk.TclError:
            self._end_feedback(op, "复制失败", error=True)
            self._toast("copy", "剪贴板暂时不可用", "error", op)
            self.display("剪贴板暂时不可用，请稍后重试。", "#deab22")
            return False
        self._end_feedback(op, "已复制")
        self._toast("copy", "已复制到剪贴板", "success", op)
        return True

    def _diagnostic_history(self):
        report = getattr(self, "diagnostic_report", None)
        return report if report and report.stale else getattr(self, "_diagnostic_snapshot", None)

    def _shareable_diagnostics(self):
        report = self.diagnostic_report
        if not report or report.stale:
            return False
        if self.diagnostic_repairing and (getattr(self, "diagnostic_waiting", False)
                                          or getattr(self, "runtime_busy", False)):
            return False
        return not hasattr(self, "_diagnostic_endpoint") or self._diagnostic_endpoint == (self.s.api, self.s.secret)

    def copy_diagnostics(self):
        if self._shareable_diagnostics() and self._copy_text(diagnostic_share_summary(self.diagnostic_report, self.s), getattr(self, "diagnostic_copy_btn", None)):
            self.display("已复制脱敏摘要，分享前请核对内容。", "#219b67")

    def export_diagnostics(self):
        report = self.diagnostic_report
        if not self._shareable_diagnostics():
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="导出诊断报告", defaultextension=".json",
            initialfile=f"flclash-diagnostics-{datetime.now():%Y%m%d-%H%M%S}.json",
            filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        if self.diagnostic_report is not report or not self._shareable_diagnostics():
            self.display("自查结果已变化，未写入文件。请重新自查后导出。", "#deab22")
            return
        try:
            payload = diagnostic_export_payload(report, self.s)
            write_user_export(path, CONFIG, json.dumps(payload, ensure_ascii=False, indent=2,
                                                        allow_nan=False).encode("utf-8"))
            self.display(f"脱敏报告已导出，分享前请核对内容。{path}", "#219b67")
        except (OSError, ValueError) as exc:
            self.display(f"诊断报告导出失败：{exc}", "#db4444")

    def _invalidate_evidence(self, reason):
        self._show_evidence_reset(reason, self._discard_evidence(keep_snapshot=True))

    def _discard_evidence(self, *, keep_snapshot=False):
        """Forget the old endpoint before any Tcl calls that may fail."""
        self.evidence_revision = getattr(self, "evidence_revision", 0) + 1
        self._home_exit_note = ""
        self.leak_fingerprint = ""
        self._cancel_egress()
        had_egress = bool(getattr(self, "egress_last", None))
        if had_egress:
            self.egress_last.clear()
        return had_egress, *self._discard_diagnostics(keep_snapshot)

    def _discard_diagnostics(self, keep_snapshot, *, keep_services=False):
        if not keep_services:
            self._service_cache = {}
        old = getattr(self, "diagnostic_report", None) or getattr(self, "_diagnostic_snapshot", None)
        endpoint = (self.s.api, self.s.secret)
        same = getattr(self, "_diagnostic_endpoint", endpoint) == endpoint
        snapshot = None
        if old and keep_snapshot and same:
            snapshot = old if old.read_only else old.expired()
        self.diagnostic_report = None
        self._diagnostic_snapshot = self._diagnostic_endpoint = self._capture_offer = None
        return old is not None, snapshot

    def _expire_diagnostics(self, reason, *, keep_services=False):
        self._show_evidence_reset(reason, (False, *self._discard_diagnostics(True, keep_services=keep_services)))

    def _confirm_diagnostic_profile(self):
        # Retire only checks started in the gap between the catalog change
        # and the confirmed snapshot. Keep the previous read-only details.
        self._google_log_after = time.time()
        self._diagnostic_revision = None
        if getattr(self, "diagnostic_report", None) or getattr(self, "_service_cache", None):
            self._expire_diagnostics("订阅节点已同步，请重新自查。")

    def _check_diagnostic_exits(self, old):
        if not old:
            return
        # The public fingerprint deliberately omits runtime IDs. A replacement
        # of the selected node still invalidates the old report and pending job.
        replaced = False
        for slot, group in self.s.known_bindings.items():
            if slot == "domestic":
                continue
            node, kind = resolve_terminal(group, self.data)
            rotated = (kind == "node" and resolve_terminal(group, old) == (node, kind)
                       and runtime_source_key(old[node]) != runtime_source_key(self.data[node]))
            if slot == "google" and (rotated or path_identity(old, group) != path_identity(self.data, group)):
                self._google_log_after = time.time()
            if rotated:
                replaced = True
        if replaced:
            self._invalidate_evidence("当前出口节点已替换，请重新自查。")

    def _show_evidence_reset(self, reason, cleared):
        had_egress, had_report, snapshot = cleared
        if had_egress and getattr(self, "egress_note", None) is not None:
            self.egress_note.set("运行路径已变化，旧的出口基准已清除。")
        if had_report:
            expanded = getattr(self, "_diagnostic_expanded", False) if snapshot else False
            self.show_diagnostics(None)
            if snapshot:
                self._diagnostic_snapshot = snapshot
                self._diagnostic_endpoint = (self.s.api, self.s.secret)
                self._diagnostic_expanded = expanded
                self.diagnostic_title.set(f"上次自查（只读） · {reason}")
                self._render_diagnostic_text(snapshot=snapshot)
                if hasattr(self, "recovery_button"):
                    self._sync_recovery_button()
            else:
                self.diagnostic_title.set(reason)

    def _observe_evidence(self):
        if not getattr(self, "runtime", None) or not self.data:
            return
        key = fingerprint_config(self.runtime, self.live_rules, self.s.route_bindings, self.data)
        if self.leak_fingerprint and key != self.leak_fingerprint:
            self._invalidate_evidence("规则或节点已变化，请重新自查。")
        self.leak_fingerprint = key

    def _egress_identity(self):
        from egress_probe import controller_instance
        active = tuple((slot, path_identity(self.data, self.s.route_bindings.get(slot, "")))
                       for slot in ("claude", "muse"))
        return (self.generation, self.evidence_revision, getattr(self, "_network_epoch", 0),
                self._quality_session(), controller_instance(self.s), active)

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
        request = self._egress_identity()
        if not messagebox.askyesno(
            "核对出口 IP",
            "将分别通过 Claude 和 Muse 的专用代理端口访问 api.ipify.org，核对公网 IPv4。"
            "对方可以看到代理出口地址。\n\n"
            "本次只保留用于比较的摘要，退出监控器后清除。不会切换节点或额外直连测试。确认联网？",
            parent=self.root, default="no",
        ):
            return
        if (request != self._egress_identity() or self.egress_busy or self.busy or self.runtime_busy
                or self.diagnostic_busy or self.diagnostic_repairing or self.override_cancel is not None
                or self.config_read_failed or self.closing or self.connection_stale
                or self.egress_next_due > time.monotonic()):
            self.egress_note.set("确认期间连接或任务发生变化，请重新检查。")
            return
        self.egress_busy = True
        self.egress_btn.configure(state="disabled", text="核对出口中…")
        self.egress_note.set("正在核对控制器、专用端口和当前节点…")
        settings = self.s
        generation, revision = self.generation, self.evidence_revision
        token = self.egress_cancel = threading.Event()

        def worker():
            try:
                results, retry, note = run_verified_check(
                    settings, cancelled=lambda: token.is_set() or request != self._egress_identity())
            except Exception:
                results, retry, note = {}, 0, "出口检查未完成，请重新自查。"
            self.events.put(("egress_result", generation, revision, results, retry, note, token, request))

        if not start_worker(worker):
            self._finish_egress(generation, revision, {}, 0, WORKER_UNAVAILABLE, token, request)

    def _cancel_egress(self):
        job = getattr(self, "egress_cancel", None)
        if job is not None:
            job.set()
        self.egress_cancel = None
        if getattr(self, "egress_busy", False):
            self.egress_busy = False
            if not getattr(self, "closing", False) and hasattr(self, "egress_btn"):
                self.egress_btn.configure(state="normal", text="核对出口 IP")

    def _finish_egress(self, generation, revision, results, retry, note, job=None, request=None):
        if job is not None:
            if job is not getattr(self, "egress_cancel", None):
                if getattr(self, "egress_cancel", None) is None:
                    self._cancel_egress()
                return
            self.egress_cancel, self.egress_busy = None, False
            if job.is_set() or request != self._egress_identity():
                results, retry, note = {}, 0, "连接或网络已变化，已丢弃出口结果。"
        elif getattr(self, "egress_cancel", None) is not None:
            return
        self.egress_busy = False
        if getattr(self, "closing", False):
            return
        self.egress_btn.configure(state="normal", text="核对出口 IP")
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
        if status in ("ok", "baseline") and results and all(results.values()):
            self._toast("egress", "出口已确认", "success")
        elif status != "skipped":
            self._toast("egress", "出口仍需核对", "warn")
        self.egress_note.set(detail)
        self._home_exit_note = detail
        self._refresh_home()
        color = "#219b67" if status in ("ok", "baseline") else "#deab22"
        self.display(f"出口检查 · {detail}", color)

    def _network_offer(self):
        """Only offer TUN after two matching, local, explicit snapshots."""
        report = self.diagnostic_report
        if self.independent and getattr(getattr(self.backend.core, "capture", None), "port_only_selected", False) is True:
            return None
        if (not self._shareable_diagnostics() or not report.evidence
                or not any(item.code == "runtime.capture_disabled" and item.level == "warning"
                           for item in report.findings)
                or not local_controller_port(self.s.api) or self.connection_stale
                or self._home_failed_runtime or self._home_proxy is not False
                or self.runtime.get("mode") != "rule" or self._strict_route != report.protection):
            return None
        return capture_change(report.protection)

    def _open_network_care(self, *, offer=False):
        if not self._shareable_diagnostics():
            return
        report = self.diagnostic_report
        change = self._network_offer() if offer else None
        self.select_page(2, settings_section="connect")

        def reveal():
            if self.closing or self.active_page != 2 or self._settings_key != "connect":
                return
            area = self.settings_scroll
            height = area.inner.winfo_height()
            if height > 1:
                y = self.runtime_tun_sw.master.winfo_rooty() - area.inner.winfo_rooty()
                area.canvas.yview_moveto(max(0, y - 16) / height)

        if getattr(self, "_reveal_protection_job", None) is not None:
            self.root.after_cancel(self._reveal_protection_job)
        self._reveal_protection_job = self.root.after_idle(reveal)
        if change and self.diagnostic_report is report and change == self._network_offer():
            self._request_runtime_change("protection", change)
        else:
            self.display("正在核对 TUN 和严格路由，仅查看不会改变网络。", "gray")

    def diagnostic_next(self):
        if not self._shareable_diagnostics():
            return
        action = diagnostic_next_action(self.diagnostic_report)
        if action in ("hydrate", "subscriptions") and not self.independent:
            profile = self.diagnostic_report.subscription_profile
            self.select_page(6)
            load = hydration_status(self)
            if action == "hydrate" and load and load.profile_id == profile:
                retry_hydration(self)
        elif action == "network":
            self._open_network_care(offer=bool(self._capture_offer and self._capture_offer == self._network_offer()))
        elif action == "apps":
            self.app_routes.open(show=True)
        elif action == "recheck":
            if self.diagnostic_report.routing_only:
                self.check_routing()
            else:
                self.start_diagnostics()
        elif action == "bind":
            self.bind_flclash(diagnose="routes" if self.diagnostic_report.routing_only else True)
        elif action == "settings":
            item = next(x for x in self.diagnostic_report.important_findings if x.action == action)
            section = ("backup" if item.code.startswith("storage.") else
                       "routes" if item.code.startswith("route.") else "connect")
            self.select_page(2, settings_section=section)
        elif action in ROUTE_ORDER:
            item = next(x for x in self.diagnostic_report.important_findings if x.action == action)
            self._diagnostic_route(action, home=item.code == "probe.unverified")

    @staticmethod
    def _wrap_text(label):
        # React only to width changes. Rewrapping on a height-only Configure can
        # feed the requested size back into Tk's geometry manager indefinitely.
        def resize(event):
            width = max(96, event.width - 4)
            if event.width > 8 and label.winfo_exists() and str(label.cget("wraplength")) != str(width):
                label.configure(wraplength=width)
        label.configure(justify="left")
        label.bind("<Configure>", resize, add="+")

    @staticmethod
    def _button_row(frame, *buttons):
        # Size each column from every row. Only a lone final action spans
        # columns (e.g. four buttons in two rows must form a true 2 x 2).
        previous = None
        def resize(event=None):
            nonlocal previous
            if not frame.winfo_exists() or any(not button.winfo_exists() for button in buttons):
                return
            width = frame.winfo_width()
            sizes = [button.winfo_reqwidth() for button in buttons]
            columns = len(buttons)
            if width > 8:
                while columns > 1:
                    required = sum(max(sizes[i::columns]) for i in range(columns)) + 8*(columns-1)
                    if required <= width:
                        break
                    columns -= 1
            if columns == previous:
                return
            previous = columns
            for index, button in enumerate(buttons):
                row, col = divmod(index, columns)
                span = columns if row and col == 0 and index == len(buttons)-1 else 1
                button.grid(row=row, column=col, columnspan=span, sticky="w",
                            padx=(0, 8) if col+span < columns else 0, pady=(6, 0) if row else 0)
        resize()
        for widget in (frame, *buttons):
            widget.bind("<Configure>", resize, add="+")

    def _add_card_header(self, parent, title, subtitle):
        lbl = tk.Label(parent, text=title, font=(FONT_FAMILY, 12, "bold"), anchor="w")
        lbl.pack(fill="x")
        self._text_labels.append(lbl)
        sub = tk.Label(parent, text=subtitle, font=FONT_SM, anchor="w")
        sub.pack(fill="x", pady=(2, 0))
        self._wrap_text(sub)
        self._muted_labels.append(sub)
        return sub

    def _add_switch_row(self, parent, text, var, command):
        row = tk.Frame(parent, bd=0)
        row.pack(fill="x", pady=5)
        self._card_frames.append(row)
        lbl = tk.Label(row, text=text, font=FONT_SM, anchor="w")
        self._text_labels.append(lbl)
        sw = ToggleSwitch(row, var, command=command, scale=self.scale * 0.92)
        sw.pack(side="right", padx=(6, 0))
        lbl.pack(side="left", fill="x", expand=True)
        self._wrap_text(lbl)
        self._themed_widgets.append(sw)
        return sw

    def _conceal_secret(self):
        if hasattr(self, "reveal") and self.reveal.get():
            self.reveal.set(False)
            self.secret_entry.configure(show="●")
            self.reveal_btn.set_text("显示")

    def _new_probe_session(self, *, network_changed=False):
        # Profile IDs and runtime proxy IDs are deliberately absent from the
        # on-disk quality signature. They still scope in-flight measurements.
        self._probe_epoch = getattr(self, '_probe_epoch', 0) + 1
        if hasattr(self, "_ui_stamp"):
            self._session_revision()
        self._probe_refresh = None
        self._pending_quota = self._profile_upgrade = None
        self._last_file_scope = None
        self._file_retry_at = self._file_misses = 0
        self._retire_quality_limits()
        self._quality_retry_guard = None
        if network_changed:
            self._network_epoch = getattr(self, "_network_epoch", 0) + 1
            self.group_retry_until = {}
            self._quality_blocked_until = 0
        if getattr(self, "pending", None) and self.pending[0] in ("manual", "measure"):
            # A node name or queued probe belongs to the File set shown at
            # click time. Only connection and refresh requests may carry over.
            self._retire_pending(force=True)
        self._priority_scope = None
        if getattr(self, "_runtime_job", None) is not None:
            # A refresh for the old profile must not block a new profile, nor
            # clear its loading indicator when the older response arrives.
            self._runtime_job = None
            self.runtime_loading = False
            self.runtime_next_due = 0
        self._service_cache = {}
        self.switching = SwitchingState()
        self._quality_manual_requested = False
        self._quality_deferred_count = 0
        self._quality_scan = Scan()
        self._quality_retry = None
        self._quality_cache = None
        if getattr(self, "inventory", None) is not None:
            self.inventory.probe.reset()
        if hasattr(self, "traffic"):
            self.traffic.stop(self)
        if network_changed:
            # Keep the chosen nodes and persisted history. A latency or success
            # on the previous Wi-Fi is not evidence about the new connection.
            self.route_results.clear()
            self.domestic_health.clear()
            self.domestic_next_due = 0
            self.watch.reset()
            self.quality_last_full_scan = None
            self.quality_progress = {"completed": 0, "total": 0, "current": ""}
            self.sync_focused_node()
            self.render()

    def _reset_subscriptions(self, *, new_session=True, keep_confirmation=False):
        # A caption or quota change invalidates the summary, not in-flight probes.
        if new_session:
            waiting = keep_confirmation and self._quality_waiting_for_profile()
            self._new_probe_session()
            if waiting:
                # Keep the ID the user clicked on. The still-visible proxy
                # list may belong to the previous profile during a retry.
                self._quality_manual_requested = True
            else:
                self._subscription_identity = None
            if not keep_confirmation:
                self._profile_confirming = False
        self._home_subscription = Subscription()
        self._subscription_due = 0.
        self._subscription_request = None

    def _poll_subscriptions(self, now):
        # This is a local DB read only. Do not gate it on the network/quality jobs
        # or on a change in node names: two profiles can have identical layouts.
        if (getattr(self, "active_page", None) not in (5, 6, getattr(getattr(self, "inventory", None), "index", -1)) or now < self._subscription_due
                or self._subscription_request is not None or self.closing
                or self.connection_stale or self.config_read_failed or self._home_failed_runtime
                or self.override_cancel is not None or self.runtime_busy
                or not self.data or not self.runtime or not self.root.winfo_ismapped()):
            return
        ticket = self._subscription_request = object()
        self._subscription_due = now + 5
        context = (self.generation, self.runtime_revision, self.quality_signature)
        settings = self.s

        def worker():
            try:
                result = read_subscriptions(settings)
            except Exception:
                # No database diagnostics or potentially private labels in the app log.
                result = Subscriptions()
            self.events.put(("subscriptions", ticket, context, result))

        if not start_worker(worker):
            self._subscription_request = None
            self._subscription_due = now + 3

    def _accept_subscriptions(self, ticket, context, result):
        if ticket is not self._subscription_request:
            return
        self._subscription_request = None
        if (context != (self.generation, self.runtime_revision, self.quality_signature)
                or self.connection_stale or self._home_failed_runtime
                or self.override_cancel is not None or not self._subscription_due):
            self._subscription_due = 0.
            return
        if result == self._home_subscription and not getattr(self, "_profile_upgrade", None):
            return
        self._home_subscription = result
        if hasattr(self, "inventory") and self.active_page == self.inventory.index:
            self.inventory.queue()
        if result.current:
            # Keep the last confirmed ID across a temporary database lock. Two
            # subscriptions can have identical names, nodes and routing rules.
            previous = _probe_profile(self)
            identity = result.current.identity
            startup = getattr(self, "_startup_regions", None)
            if previous is None and startup and not self.independent and identity is not None:
                # An unpaired quota receipt has no controller snapshot. It cannot
                # upgrade the worker's session, even for one event-loop turn.
                pending = _ProfileUpgrade(self.generation, self._quality_session(), startup, identity)
                prior = getattr(self, "_pending_quota", None)
                if (prior and prior.current(self.generation, pending.session, startup)
                        and prior.identity != identity):
                    self._profile_conflict()
                else:
                    self._pending_quota = pending
            else:
                upgrade = getattr(self, "_profile_upgrade", None)
                if upgrade and identity is not None:
                    self._profile_upgrade = None
                    if (upgrade.current(self.generation, self._quality_session(), startup)
                            and upgrade.identity != identity):
                        self._profile_conflict()
                        return
                self._subscription_identity = identity
                if previous is not None and previous != identity:
                    self._discard_profile_state()
        self._refresh_home()

    def _profile_conflict(self):
        self._subscription_identity = None
        self._reset_subscriptions(new_session=False)
        self._discard_profile_state("配额与启动订阅不一致，正在重新核对。")
        self.record("启动选点", "订阅身份冲突，本次启动选点已取消。")

    def _discard_profile_state(self, reason="代理订阅已更换，请重新自查。"):
        self.invalidate()
        self._new_probe_session()
        # Quota and controller reads can finish in either order. A quota
        # receipt alone does not make the previous provider list current.
        self._profile_confirming = not self.independent
        self.route_results.clear()
        self.values = {}
        self.domestic_health = {}
        self.domestic_next_due = max(0, getattr(self, "domestic_retry_until", 0))
        self.quality_last_full_scan = None
        self.quality_skip_count = 0
        self.quality_progress = {"completed": 0, "total": 0, "current": ""}
        self.quality_next_due = max(getattr(self, "_quality_blocked_until", 0), time.monotonic() + 10)
        self.quality_pending = True
        self.route_next_due = {}
        self._reference_nodes = set()
        self.initial_pools.clear()
        self._startup_regions = None
        self.watch.reset()
        self._invalidate_evidence(reason)
        if hasattr(self, "app_routes"):
            self.app_routes.reload(reset=True)
        self.runtime_next_due = self.next_node_sync = 0
        panel = getattr(self, "source_priority", None)
        if panel is not None and panel.winfo_manager():
            panel.refresh()

    def _refresh_home(self):
        if getattr(self, 'active_page', None)==6 and hasattr(self,'source_hub'):
            self.source_hub.refresh()
            return
        if getattr(self, "active_page", None) != 5 or not hasattr(self, "home"):
            return
        tick = time.monotonic()
        problem = ""
        if self.connection_stale:
            problem = "控制器未连通"
        elif self._home_failed_runtime:
            problem = "未读到运行状态"
        elif (getattr(self, "_profile_confirming", False)
              or getattr(self, "_watch_degraded", False) or self.override_cancel is not None
              or self.runtime_busy or self.diagnostic_repairing
              or (self._home_runtime_read and tick - self._home_runtime_read > 95)):
            problem = "状态待同步"
        waits, errors = {}, set()
        for slot, group in self.s.route_bindings.items():
            if slot == "domestic":
                waits[slot] = self.domestic_retry_until - tick
                continue
            waits[slot] = self.group_retry_until.get(group, 0) - tick
            result = self.route_results.get(group)
            if result and result.error:
                errors.add(slot)
        service = getattr(self, "_active_service", "")
        if getattr(self, "diagnostic_waiting", False) and getattr(self, "_waiting_service", None):
            service = self._waiting_service[0]
        model = Signals(
            self.s, self.data, self.watch, self.quality_signature, time.time(), self._home_started, tick,
            mode=self.runtime.get("mode", ""), findings=self.route_evidence, errors=errors, waits=waits,
            pools=self._home_pools, other=self.active_other_target(), problem=problem,
            config=CONFIG.exists(), failed=self.config_read_failed,
            checking=self.runtime_loading or self.busy or self.diagnostic_busy,
            system_proxy=self._home_proxy, tun=self._current_tun(), subscription=self._home_subscription,
            quota_confirmed=bool(getattr(self, "_profile_confirming", False)
                                 and getattr(self, "_subscription_identity", None) is not None
                                 and getattr(getattr(self._home_subscription, "current", None),
                                             "identity", None) == self._subscription_identity),
            temporary=self._pause_dirty, measuring="service/"+service if service else self._home_measuring,
            exit_note=self._home_exit_note,
            independent=self.independent,
        )
        snapshot = model.snapshot()
        if not self.independent:
            snapshot = self._classic_home_controls(snapshot)
        if hasattr(self, "_service_cache"):
            checks = {} if problem else merged_checks(self._service_cache, time.time())
            if getattr(self.home.surface, "service_checks", {}) != checks:
                self.home.surface.service_checks = checks
                self.home.surface._schedule_paint()
        surface = self.home.surface
        if hasattr(surface, "set_session_revision"):
            surface.set_session_revision(self._session_revision())
        surface.present(snapshot)
        if getattr(surface, 'picker', None):
            surface.picker.guard()
        if hasattr(self, "_switch_views"):
            self._switch_views.replay(self._switch_views._home)

    def _classic_home_controls(self, snapshot):
        """The overview counts direct selectors. Add only validated manual submenus."""
        lines = list(snapshot.lines)
        automatic, startup = snapshot.automatic, snapshot.startup_groups
        for i, line in enumerate(lines):
            group = self.s.known_bindings.get(line.slot)
            leaf = nested_node(self.data, group, self.s)
            if not leaf:
                continue
            enabled = group_policy(self.s, group)["auto_switch_enabled"]
            on_start = enabled and bool(startup_region(self.s, group))
            automatic += int(enabled)
            startup += int(on_start)
            # Signals withholds controls if the connection or route is unverified.
            if line.controls and line.group == group and line.node == leaf:
                controls = replace(line.controls, automatic=True, can_lock=True, startup=on_start,
                                   mode="auto" if enabled else line.controls.mode)
                lines[i] = replace(line, controls=controls)
        return replace(snapshot, lines=tuple(lines), automatic=automatic, startup_groups=startup)

    def _home_action(self, key, slot):
        if (getattr(self, "closing", False)
                or (key.startswith("desk-") and not self.independent)):
            return
        model = getattr(getattr(self, "home", None), "surface", None)
        model = getattr(model, "model", None)
        if isinstance(getattr(model, "independent", None), bool) and model.independent != self.independent:
            self._refresh_home()
            return
        if key == 'policies':
            self.focus_route(slot, open_apps=False)
        elif key == 'pick-node':
            if self.active_page == 5 and self.home.surface.slot == slot:
                self._refresh_home()
                self.home.choose_node(self, slot)
        elif key == 'desk-sources':
            self.select_page(6)
        elif key in ('traffic-toggle','traffic-graph'):
            mode = self.views.values['traffic']
            if key == 'traffic-toggle':
                self.set_view_option('traffic','rates' if mode=='off' else 'off')
            else:
                self.set_view_option('traffic','rates' if mode=='graph' else 'graph')
        elif key == "library":
            self.inventory.clear_filters()
            self.select_page(self.inventory.index)
        elif key in ("quick", "connect"):
            self.quick_action()
        elif key == "import-subscription":
            self._refresh_home()
            if self.active_page == 5 and self.home.surface.model.offer_import:
                self.switch_client_mode()
            return
        elif key in ("settings", "group-settings"):
            self.select_page(2, settings_section="routes" if key == "group-settings" else "connect")
        elif key == "pause":
            self.toggle_pause()
        elif key.startswith("mode/") or key == "lock":
            self._set_home_policy(slot, key)
        elif key == "subscriptions":
            self._subscription_due = 0.
            self._poll_subscriptions(time.monotonic())
        elif key == "manage" and slot == "domestic":
            self.open_probe_selector(True)
        elif key == "manage" and slot == "other":
            self.app_routes.open(show=True)
        elif key == "manage":
            self.focus_route(slot)
        elif key == "observe":
            self.open_observation(slot)
        elif key in ("measure", "service"):
            before = self.home.surface.model.line(slot)
            self._refresh_home()
            state = self.home.surface.model.line(slot)
            if not state.checkable or (before.group, before.node) != (state.group, state.node):
                self.display("线路状态已变化，请先核对当前策略组。", "#deab22")
                return
            if key == "service":
                if self.independent and not self._live():
                    self.display("本机连接尚未就绪，请连接后再检查服务入口。", "#deab22")
                    return
                if slot in SERVICE_SLOTS:
                    self.start_diagnostics(service_slot=slot)
                return
            if self.busy or self.override_cancel is not None:
                self.display("当前任务完成后可复测本组，不会额外排队全量测速。", "gray")
                return
            self.launch_multi(probe_all=False, allow_switch=False, only_slot=slot)
        self._refresh_home()

    def _set_home_policy(self, slot, key):
        before = self.home.surface.model.line(slot)
        self._refresh_home()
        current = self.home.surface.model.line(slot)
        group = self.s.route_bindings.get(slot)
        controls = current.controls
        if (not controls or group != current.group or before.group != group or slot == "domestic"
                or before.controls != controls or before.node != current.node or self.config_read_failed):
            self.display("线路状态已改变，请核对本组后再操作。", "#deab22")
            return
        if key == "lock":
            if controls.locked or controls.can_lock:
                self.toggle_route_node_lock(slot)
            return
        mode = key.partition("/")[2]
        if mode not in ("manual", "monitor", "auto") or mode == controls.mode:
            return
        if mode == "auto" and not controls.automatic:
            return
        # The same guarded save path is used by both the inline toolbar and Settings.
        self.refresh_route_settings()
        if mode == "manual" or (mode == "monitor" and controls.mode == "manual"):
            self.route_monitor_vars[slot].set(mode == "monitor")
            self.update_route_policy(slot, "monitor_enabled")
        else:
            self.route_auto_vars[slot].set(mode == "auto")
            self.update_route_policy(slot, "auto_switch_enabled")

    def _copy_observations(self, text):
        if self._copy_text(text):
            self.display("已复制本组测速统计，不含节点名、地址或订阅信息。", "#219b67")

    def _observe_focused(self):
        if self.active_page == 4:
            self._refresh_observation()
            return
        key = self.home.surface.slot if self.active_page == 5 else self.route_for_group(self.s.group)
        self.open_observation(key if key in ROUTE_ORDER else self.observation.slot)

    def _back_to_routes(self):
        if getattr(self, "_watch_origin", 0) == 5:
            self.home.surface.activate("pick/" + self.observation.slot)
            self.select_page(5)
        else:
            self.select_page(0)

    def open_observation(self, slot):
        if slot in ROUTE_ORDER:
            if self.active_page != 4:
                self._watch_origin = 5 if self.active_page == 5 else 0
            self.observation.back.configure(text="返回首页" if getattr(self, "_watch_origin", 0) == 5 else "返回线路")
            self.observation._choose(slot)
            self.select_page(4)

    def _refresh_observation(self):
        if getattr(self, "active_page", None) != 4 or not hasattr(self, "observation"):
            return
        slot = self.observation.slot
        self._sync_recovery_button()
        mode = self.runtime.get("mode")
        group = self.s.route_bindings.get(slot, "")
        reason = ""
        if self.connection_stale or getattr(self, "_watch_degraded", False):
            reason = "状态待同步"
        elif mode in ("direct", "global"):
            reason = CORE_MODE_LABELS[mode] + "模式"
        elif slot == "other" and self.active_other_target() and group != self.active_other_target():
            reason = "其他流量待应用"
        elif slot in self.route_conflicts:
            reason = "待应用"
        elif mode != "rule" or self.live_rules is None:
            reason = "路由待确认"
        self.observation.show_readings(
            self.s, self.data, self.quality_signature, self.watch, self.quality_store,
            self.route_cards[slot], stale=self.connection_stale, unavailable=reason,
        )
        if hasattr(self, "_detail_feedback"):
            self._detail_feedback.configure(text="")
            self._switch_views.replay(self._switch_views._detail)

    def select_page(self, idx, *, settings_section=None):
        # The independent desktop can replace a page with its offline
        # equivalent. Keep that final layout inside the same visual change.
        previous = self.active_page
        changing = idx != previous and not self._initializing and not self._visual_hidden
        # The rail owns cross-page motion. Moving a whole hierarchy of
        # Windows child windows on every frame makes input and painting
        # contend with one another, particularly during a fast reversal.
        front = self._page_deck.front(self._panel(previous)) if changing and previous is not None else None
        with self._page_swap.hold(self.page_host, enabled=changing, defer=True, front=front) as after_layout:
            self._select_page(idx, settings_section=settings_section)
            web = getattr(self.home, "accelerator", None)
            if web and self.active_page != previous:
                if self.active_page == 5:
                    web.enter()
                elif previous == 5:
                    web.leave()
            showing = changing and self.active_page != previous
            for page in self._page_body.pack_slaves() + self._page_body.place_slaves():
                if page not in self._page_deck.hidden:
                    self._page_motion.prepare_page(page, showing=showing, after_layout=after_layout)
            if self.active_page != 2:
                self._page_deck.warm(self.pages[2])

    def _panel(self, idx):
        return self._policy_layer if idx == 0 else self.pages[idx]

    def _mount_panel(self, idx):
        if idx == 0 and not self.pages[0].winfo_manager():
            self.pages[0].pack(fill="both", expand=True)
        # WebView2 has its own compositor and keyboard hand-off. A native
        # backing surface must never be an ancestor of the browser.
        web = getattr(self.home, "accelerator", None)
        native_home = idx == 5 and (not web or
                                    (self.views.values.get("dashboard") != "orbit" and web.host is None))
        self._page_deck.show(self._panel(idx), retain=idx != 5 or native_home)

    def _select_page(self, idx, *, settings_section=None):
        previous = getattr(self, "active_page", None)
        if previous is not None and previous != idx and not self._initializing:
            self._page_motion.before_hide(self.page_host)
            self._page_motion.stop_scroll(self._panel(previous))
            self._focus_before_hide(self.nav_items[idx], self.page_host)
        if idx != 2:
            self._conceal_secret()
        if idx != 0 and hasattr(self, "app_routes"):
            self.app_routes.watch.clear()
            if self._reveal_current:
                self._reveal_current = None
                self.render()
        if idx != 5 and getattr(self, 'active_page', None) == 5 and hasattr(self, 'traffic'):
            self.traffic.stop(self)
        if idx != getattr(self, 'active_page', None):
            self._waiting_repair = None
        self.active_page = idx
        self._sync_recovery_button()
        self._show_page_header()
        if previous is not None and previous != idx:
            if previous == 5 and self.pages[5] in self._page_deck.layers:
                self.home.suspend()
            self._page_deck.hide(self._panel(previous))
        self._mount_panel(idx)
        animate = not self._visual_hidden and not self._initializing
        self.nav_rail.select(idx, animate=animate)
        if idx == getattr(getattr(self, 'inventory', None), 'index', -1):
            self.inventory.refresh()
            if not self.independent:
                self._sync_empty_navigation()
        elif idx == 5 or (idx==6 and hasattr(self,'source_hub')):
            # Navigation does not invalidate a local subscription read. A
            # zero deadline deliberately discards even in-flight results.
            self._refresh_home()
        elif idx == 4:
            self._refresh_observation()
        elif idx == 0:
            self._queue_controls_size()
        elif idx == 1:
            self._refresh_log_table()
        elif idx == 2:
            if self.config_read_failed:
                self._show_settings_section("backup", animate=previous == idx)
                return
            # A direct shortcut (for example, a repair action) starts at the
            # requested section. Normal navigation returns to the user's place.
            self._show_settings_section(settings_section or self._settings_key, animate=previous == idx,
                                        from_top=settings_section is not None)
            now = time.monotonic()
            retrying = self.connection_stale and now < self.monitor_retry_at
            if not (retrying and self._home_failed_runtime) and not self._runtime_fresh_for_settings(now):
                self.refresh_runtime(manual=False)
            self._sync_empty_navigation()

    def _sync_empty_navigation(self):
        # Entering a view is a background read. A forced refresh also
        # rebuilds providers and emits button feedback on every failed hop.
        if (self._initializing or self.data or self.busy or not self.s.api
                or self.config_read_failed or not CONFIG.exists()):
            return
        if time.monotonic() < self.monitor_retry_at or controller_backoff(self.s, 'snapshot'):
            return
        self.launch("sync")

    def _shortcut_search(self, _=None):
        if hasattr(self, "inventory") and (self.active_page != 0 or
                (getattr(self, 'independent', False) and self.backend.core is None)):
            if self.active_page != self.inventory.index:
                self.select_page(self.inventory.index)
            if self.active_page == self.inventory.index:
                self.inventory.focus_search()
            return "break"
        self.select_page(0)
        if self.active_page != 0:
            return "break"
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")
        return "break"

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
            if not self._initializing:
                self._toast("appearance", "已切换界面主题", "success", self._new_action("theme"))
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

    def _apply_animation_preferences(self, enabled=None):
        if enabled is None:
            enabled = not self.s.reduce_motion and system_animations_enabled()
        self.animations_enabled = enabled
        if hasattr(self, "_motion_clock"):
            self._motion_clock.set_animation_enabled(enabled)
        for widget in (*self._themed_widgets, *self.region_chips.values()):
            setter = getattr(widget, "set_animation_enabled", None)
            if setter:
                setter(enabled)

    def apply_theme(self, theme_name):
        self.effective_theme = theme_name
        p = configure_ttk_style(self.root, theme_name)
        self.palette = p
        self.root.configure(bg=p["bg"])
        if not self._initializing and not self._visual_hidden:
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

        self.rail_status_card.configure(bg=p["rail"])
        self._rail_status_row.configure(bg=p["rail"])
        self.rail_lamp.configure(bg=p["rail"])
        self.rail_state_lbl.configure(bg=p["rail"], fg=p["text"])
        self.rail_countdown_lbl.configure(bg=p["rail"], fg=p["muted"])
        if hasattr(self, "inventory"):
            self.inventory.paint_rows(p)

        self.lamp.configure(bg=p["card"])
        self.delay_badge.panel(p["card_alt"], p["border"], outside=p["card"])
        self.hero_delay_lbl.configure(bg=p["card_alt"])
        self.status_label.configure(bg=p["card"])

        for w in self._themed_widgets:
            w.apply_theme(p)
        for chip in self.region_chips.values():
            chip.apply_theme(p)

        theme_text = (
            f"跟随系统 · {'深色' if theme_name == 'dark' else '浅色'}"
            if self.s.theme_mode == "system"
            else ("深色主题" if theme_name == "dark" else "浅色主题")
        )
        self._theme_text = theme_text
        self.theme_toggle_btn.set_text('主题' if getattr(self, '_rail_layout', (False,False))[1] else theme_text)
        self.theme_seg.set(self.s.theme_mode)

        for tag, ink in p["status_inks"].items():
            self.table.tag_configure(tag, foreground=ink)
        self.table.tag_configure("active", background=p["active_card"])
        self.log_divider.configure(bg=p["border"])
        self.log_table.tag_configure("switch", foreground=p["success"])
        self.log_table.tag_configure("error", foreground=p["danger"])
        self.log_table.tag_configure("normal", foreground=p["text"])
        self.log_detail.configure(bg=p["card"], fg=p["text"], selectbackground=p["primary_container"],
                                  selectforeground=p["on_primary_container"])
        self.log_detail.tag_configure("heading", font=FONT_BOLD, foreground=p["muted"], spacing3=4)
        self.diagnostic_text.configure(bg=p["card_alt"], fg=p["text"], selectbackground=p["primary_container"],
                                       selectforeground=p["on_primary_container"])
        for tag, color in (("error", p["danger"]), ("warning", p["status_inks"]["#deab22"]),
                           ("ok", p["success"]), ("info", p["muted"])):
            self.diagnostic_text.tag_configure(tag, foreground=color, font=FONT_BOLD)
        self.diagnostic_text.tag_configure("route-link", foreground=p["on_primary_container"], font=FONT_SM, underline=True)
        self.diagnostic_text.tag_configure("guide-title", foreground=p["text"], font=FONT_BOLD,
                                            spacing1=round(14*self.scale), lmargin1=8, lmargin2=8)
        self.diagnostic_text.tag_configure("guide-body", foreground=p["muted"], font=FONT_SM,
                                            spacing1=round(4*self.scale), lmargin1=8, lmargin2=8)

        self.table_menu.configure(
            bg=p["card"], fg=p["text"],
            activebackground=p["primary_container"],
            activeforeground=p["on_primary_container"],
        )
        self._apply_status_colors(self.last_status_color)
        self._apply_animation_preferences()
        self.render()
        self._refresh_log_table()

    def _schedule_theme_poll(self):
        if not (self.closing or self._initializing or self._visual_hidden) and self._theme_job is None:
            self._theme_job = self.root.after(4000, self._poll_theme)

    def _poll_theme(self):
        self._theme_job = None
        self.sync_system_theme()

    def sync_system_theme(self):
        if self.closing or self._initializing:
            return
        if self.s.theme_mode == "system":
            actual = detect_system_theme()
            if actual != self.effective_theme:
                self.apply_theme(actual)
        enabled = not self.s.reduce_motion and system_animations_enabled()
        if enabled != self.animations_enabled:
            self._apply_animation_preferences(enabled)
        self._schedule_theme_poll()

    def _set_latency_ink(self):
        # A successful save, scan or import says nothing about the selected node's delay.
        tone = latency_color(self.values, self.current, group_policy(self.s, self.s.group)['threshold'])
        if self.hero_delay_var.get() == '—':
            tone = 'gray'
        ink = self.palette['status_inks'].get(tone, self.palette['muted'])
        self.hero_delay_lbl.configure(fg=ink)
        self.lamp.configure(foreground=ink)

    def _set_rail_state(self, text, tone='muted'):
        # Persist the connection status across unrelated messages and theme changes.
        self._rail_status = text, tone
        if (tone == "success" and text in ("已同步", "策略组已同步", "多组监控中")
                and self.s.paused):
            text, tone = "自动切换已暂停", "muted"
        self.rail_tone = tone
        self.rail_state_var.set(text)
        if hasattr(self, 'rail_lamp'):
            self.rail_lamp.configure(foreground=self.palette[tone])

    def _plain_status_changed(self, *_):
        # A plain hint (e.g. a search result) must not inherit the last
        # operation's warning or success. Keep the rail and tray independent.
        if self.last_status_color != "gray" and self.status.get() != self._tinted_status:
            self._status_ink("gray")

    def _status_ink(self, color):
        self.last_status_color = color
        self._tinted_status = self.status.get()
        self.status_label.configure(fg=self.palette["status_inks"].get(color, self.palette["danger"]))

    def _apply_status_colors(self, color):
        self._status_ink(color)
        p = self.palette
        self.rail_lamp.configure(foreground=p[getattr(self, 'rail_tone', 'muted')])
        self._set_latency_ink()

    def _refresh_mode_desc(self, selection=None):
        desc = {
            "阈值切换": "连续两次超时或超过延迟上限才换点",
            "稳住 IP": "当前节点连续失败才换点，优先同地区备用，同区不可用时切到其他已选地区",
            "速度优先": f"新节点延迟至少降低 {group_policy(self.s, self.s.group)['speed_delta']} ms 才换节点",
        }
        policy = group_policy(self.s, self.s.group)
        if not policy["monitor_enabled"] or self.s.group not in self.s.known_bindings.values():
            state = "仅手动测速"
        elif policy["pinned_node"]:
            state = "已锁定节点"
        elif (not policy["auto_switch_enabled"]
              or not route_policy_support(self.data, self.route_for_group(self.s.group), self.s.group)[1]):
            state = "仅测速"
        elif self.s.paused:
            state = "总开关已关闭"
        else:
            state = "自动切换"
        hint = desc.get(policy["mode"], "")
        if state != "自动切换":
            hint = f"自动切换时，{hint}"
        if getattr(self, "data", None) and not self.connection_stale:
            pool = selection or self._focused_pool(policy)
            slot = self.route_for_group(self.s.group)
            if pool.state == "outside":
                if policy["pinned_node"]:
                    hint = "节点已锁定，启动时也不会换点"
                elif self.s.paused:
                    hint = "总开关已暂停，启动时也不会换点"
                elif (route_cooldown_remaining(self.s, slot)
                      or self.group_retry_until.get(self.s.group, 0) > time.monotonic()):
                    hint = "正在冷却，启动时也不会换点"
                elif (self.runtime.get("mode") != "rule"
                      or getattr(self.route_evidence.get(slot), "level", None) != "ok"):
                    hint = "不在候选内，请先核对规则模式和分流绑定"
                elif not policy["auto_switch_enabled"] and getattr(self, "_leaf_owners", None):
                    hint = "当前节点不在候选内，可双击候选节点切换"
                elif state != "自动切换":
                    hint = "启动按所选地区选点，当前可双击候选节点切换"
                else:
                    hint = "不在候选内，巡检后只改选合格的候选节点"
            elif pool.state == "empty" and pool.members:
                hint = ("还没有可自动切换的地区，请勾选候选地区" if policy["auto_switch_enabled"]
                        else "不自动选点，可在「全部节点」手动选择")
            elif pool.state == "unavailable":
                hint = "所选地区暂无节点，请刷新订阅或更改地区"
            elif (pool.state == "inside" and policy["mode"] != "稳住 IP" and state in ("仅测速", "仅手动测速")
                  and not getattr(self, "_leaf_owners", None)
                  and startup_region(self.s, self.s.group) and route_policy_support(self.data, slot, self.s.group)[1]):
                hint = "启动按所选地区选点，平时不自动换点"
        if policy.get("ssh_pair"):
            hint = "同机备用 · 仅在连续失败且备用可用时换会话。点「主备来源」可解除"
            if state != "自动切换":
                hint = "同机备用已绑定，当前不会自动换会话"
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
            self.display(f"无法打开 GitHub 发布页：{exc}", "#db4444")

    def _backup_summary(self):
        if self.independent:
            return "备份本机设置和选点策略。恢复前会另存当前设置，保留现有订阅和系统代理。"
        return "仅备份监控器设置。恢复前会另存当前设置，不会重启 FlClash 或应用覆写。"

    def backup_config(self):
        if getattr(self, "config_read_failed", False):
            self.retry_config_read()
            return
        if not self.save_group_timing(quiet=True) or not self.commit_form():
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="备份配置", defaultextension=".json",
            initialfile=f"flclash-config-backup-{datetime.now():%Y%m%d-%H%M%S}.json",
            filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        try:
            saved = self._persisted(self.s)
            export_settings(path, CONFIG, saved)
            note = "（含控制器密钥，请妥善保管）" if saved.secret else "（请妥善保管）"
            self.display(f"配置已备份：{path}{note}", "#219b67")
        except (OSError, ValueError) as exc:
            self.display(f"配置备份失败：{exc}", "#db4444")

    def _sync_backup_action(self):
        if hasattr(self, "backup_btn"):
            self.backup_btn.set_text("重新读取配置" if self.config_read_failed else "导出设置备份")
        if hasattr(self, "auto_restore_btn"):
            available = CONFIG.with_suffix(".backup.json").is_file()
            self.auto_restore_btn.configure(state="normal" if available else "disabled")

    def _restore_blocked(self):
        return any(getattr(self, name, False) for name in (
            "override_cancel", "runtime_busy", "diagnostic_busy", "diagnostic_repairing",
            "egress_busy", "updating", "closing",
        )) or (getattr(self, "busy", False)
               and (self.last_launch_kind == "manual" or self._binding_in_progress()))

    def restore_config(self, *, automatic=False):
        if self._restore_blocked():
            self.display("另一项操作尚未结束，请完成后再恢复配置。", "#deab22")
            return
        path = CONFIG.with_suffix(".backup.json") if automatic else filedialog.askopenfilename(
            parent=self.root, title="恢复配置", filetypes=[("JSON 文件", "*.json")],
        )
        if not path:
            return
        original = self.s
        try:
            try:
                disk, restore_revision = read_config_snapshot(CONFIG)
            except ValueError as damaged:
                # Even an undecodable file has a revision bound to those exact bytes.
                restore_revision = getattr(damaged, "revision", None)
                if restore_revision is None:
                    raise
                disk = original
            if not restore_revision.exists:
                disk = original
            candidate = restore_candidate(disk, retry_if_busy(Path(path).read_bytes))
            warnings = ""
            if getattr(self, 'independent', False):
                catalog = self._restore_token()
                incoming = candidate
                candidate, warnings = self._plan_restore(incoming)
        except (OSError, ValueError, TypeError) as exc:
            self.display(f"无法读取备份：{exc}。当前配置未修改。", "#db4444")
            return
        old_data, new_data = asdict(disk), asdict(candidate)
        changed = [key for key in new_data if new_data[key] != old_data.get(key)]
        connection = "地址将变更" if candidate.api != disk.api else "地址不变"
        if candidate.secret == disk.secret:
            credentials = "密钥不变"
        else:
            credentials = "将恢复备份中的密钥" if candidate.secret else "密钥将清空"
        if not messagebox.askyesno(
            "恢复配置",
            ((warnings + "\n\n" if warnings else "") +
             "将恢复偏好和选点策略，分流将在连接中重新核验。保留当前订阅和系统代理，恢复前会备份设置。继续？"
             if getattr(self,'independent',False) else
            f"将从 {Path(path).name} 恢复 {len(changed)} 项设置。未保存的输入将被替换。\n"
            f"控制器{connection}，{credentials}。若备份未包含控制器地址，将保留现有密钥。\n"
            "恢复前会单独备份当前文件，包括损坏的原文件。保留扩展设置与已删除的推荐域名记录。\n"
            "只恢复监控器设置，不重启 FlClash，也不应用覆写。继续？"),
            parent=self.root,
        ):
            return
        if self.s != original or self._restore_blocked():
            self.display("确认期间设置或任务已变化，未恢复配置。请重新核对后再试。", "#deab22")
            return
        try:
            if getattr(self, 'independent', False):
                # Re-evaluate the original input, including warnings the user
                # already saw. The adjusted candidate is not a new backup.
                confirmed, pending_warning = self._plan_restore(incoming)
                if confirmed != candidate or pending_warning != warnings or self._restore_token() != catalog:
                    raise ValueError("当前订阅发生变化，请重新核对后恢复")
            archive, self._config_revision = install_backup(
                CONFIG, self._persisted(disk) if getattr(self,'independent',False) else disk,
                candidate, expected=restore_revision, return_revision=True)
        except ConfigConflictError:
            self._external_config_conflict()
            return
        except (OSError, ValueError, TypeError) as exc:
            self.display(f"配置恢复失败：{exc}。当前配置未修改。", "#db4444")
            return
        if self._activate_preferences(candidate):
            self.display(f"配置已恢复，正在重新读取运行状态。恢复前备份在 {archive.name}", "#219b67")

    def _activate_preferences(self, settings, *, reread=False):
        self.s = settings
        self._cooldown_dirty = self._pause_dirty = False
        self.config_read_failed = False
        try:
            self._reload_preferences()
        except PREFERENCE_REFRESH_ERRORS as exc:
            self._report_preference_refresh_error(exc, reread=reread, restored=not reread)
            return False
        return True

    def _reload_preferences(self):
        """Redraw the committed snapshot without scheduling a write of stale form values."""
        if not hasattr(self, "fields"):
            return
        # A partially populated form must never overwrite the committed file.
        self.config_read_failed = True
        self.invalidate()
        self.pending = None
        self.runtime_revision += 1
        self._last_override_evidence = ""
        self._github_seq += 1
        cleared = self._clear_connection_state()
        if self.form_timer is not None:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        self.dirty = False
        self._loading_form = self._loading_domains = True
        try:
            self._conceal_secret()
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
        self._refresh_group_timing()
        self._refresh_domestic_probe_vars()
        self._reset_github_account()
        self._show_connection_reset(cleared)
        self.config_read_failed = False
        self.protection.render()
        self._set_update_notice()
        self.update_pause_label()
        self._refresh_mode_desc()
        self._set_quality_panel_visibility()
        self._apply_view_mode_visibility()
        self._apply_animation_preferences()
        self.apply_theme(resolved_theme(self.s))
        self._refresh_tray_menu()
        self._set_quick(text="一键自查", state="normal")
        self._sync_backup_action()
        self.refresh_runtime()
        self.launch("refresh")

    def _reset_connection(self, *, same_controller=False):
        self._show_connection_reset(self._clear_connection_state(same_controller=same_controller))

    def _clear_connection_state(self, *, same_controller=False):
        self._startup_regions = None
        if not same_controller:
            self._classic_endpoint = None
        self._reload_until = 0.
        self._waiting_first_bind = False
        if hasattr(self, "watch"):
            self.watch.reset()
        self._watch_degraded = False
        self._home_runtime_read = 0.
        self._runtime_read_scope = None
        self._home_proxy = None
        self._home_failed_runtime = False
        self._reset_subscriptions()
        self._home_pools = {}
        self._home_exit_note = ""
        self.initial_pools = {}
        self.data, self.values, self.current = {}, {}, ""
        self.live_other_target, self.live_rules = "", None
        self.route_conflicts.clear()
        self.route_evidence.clear()
        self.runtime = {}
        self.runtime_next_due = self.next_node_sync = 0
        self.connection_stale = True
        self.route_results.clear()
        self.route_next_due.clear()
        if not same_controller:
            self.group_retry_until.clear()
            self.monitor_retry_at = self.domestic_retry_until = self._quality_blocked_until = 0
        self.domestic_health.clear()
        self.domestic_next_due = 0
        self.probe_coordinator = ProbeCoordinator()
        self.quality_signature = ""
        self._quality_layout = None
        self._quality_retry = None
        self._quality_cache = None
        self.quality_skip_count = 0
        self.quality_pending = False
        self.quality_progress = {"completed": 0, "total": 0, "current": ""}
        self.quality_last_full_scan = None
        self.quality_next_due = time.monotonic() + 120
        return self._discard_evidence(keep_snapshot=same_controller)

    def _show_connection_reset(self, cleared):
        if hasattr(self, 'rail_state_var'):
            self._set_rail_state(*WAITING_FOR_SYNC)
        if hasattr(self, "app_routes"):
            self.app_routes.watch.clear()
            self.app_routes.forget_connections()
        self.group["values"] = ()
        self._show_evidence_reset("控制器或配置已切换，请重新自查。", cleared)
        self.runtime_mode_seg.set("")
        self.tun.set(False)
        self.runtime_tun_sw.set_enabled(False)
        self.runtime_status_var.set("等待读取运行状态")
        self.protection.clear()
        self._show_strict_route(strict_route_state({}))
        self.sync_focused_node()
        self.update_domain_status()
        self.refresh_route_settings()
        self.render()

    def _mode_draft_pages(self):
        pages = []
        for name, caption in (("source_hub", "多订阅"), ("strip", "常驻订阅"), ("app_routes", "应用分流")):
            if getattr(getattr(self, name, None), "has_draft", False) is True:
                pages.append(caption)
        if self._has_inventory_draft():
            pages.append("全部节点")
        if self._has_domain_draft():
            pages.append("分流域名")
        return tuple(pages)

    def _choose_mode_drafts(self, pages):
        dialog = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.transient(self.root)
        dialog.title("切换运行模式")
        dialog.resizable(False, False)
        p = self.palette
        dialog.configure(bg=p["card"])
        text = ("、".join(pages) + "还有未提交的更改。\n"
                "保留后，切回当前模式时可继续编辑。切换只重启节点监控，不会应用草稿。")
        tk.Label(dialog, text=text, font=FONT, bg=p["card"], fg=p["text"],
                 justify="left", wraplength=round(440*self.scale)).pack(padx=20, pady=(20, 14))
        row = tk.Frame(dialog, bg=p["card"])
        row.pack(padx=16, pady=(0, 16))
        choice = "return"

        def finish(value):
            nonlocal choice
            choice = value
            dialog.destroy()

        buttons = []
        for caption, key in (("保留草稿并切换", "keep"), ("返回处理", "return"), ("放弃草稿并切换", "discard")):
            button = PillButton(row, caption, partial(finish, key),
                                variant="primary" if key == "keep" else "tonal", padx=10, pady=6)
            button.apply_theme(p)
            button.set_animation_enabled(self.animations_enabled)
            button.pack(side="left", padx=4)
            buttons.append(button)
        dialog.protocol("WM_DELETE_WINDOW", lambda: finish("return"))
        dialog.bind("<Escape>", lambda _: finish("return"))
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - dialog.winfo_reqheight()) // 2
        dialog.geometry(f"+{max(0,x)}+{max(0,y)}")
        dialog.deiconify()
        dialog.grab_set()
        buttons[0].focus_set()
        self.root.wait_window(dialog)
        return choice

    def _mode_draft_path(self):
        return CONFIG.with_name("pending-" + self._ui_mode() + ".bin")

    def _mode_draft_data(self):
        """Store explicit edits only. Do not persist runtime handles or launch authorizations."""
        payload = {"mode": self._ui_mode(), "version": 1}
        hub = getattr(self, "source_hub", None)
        if hub and hub.has_draft:
            edits = hub._drafts.copy()
            current = hub._draft_edits()
            if current:
                edits[current[0]] = current
            payload["profiles"] = list(edits.values())
        if self._has_inventory_draft():
            payload["nodes"] = [(key, name, enabled)
                                for (key, name), enabled in self.inventory._selection_edits.items()]
            payload["order"] = list(self.inventory.ids)
        if self.independent and self.strip.has_draft:
            payload["residents"] = [(key, enabled)
                                    for key, (enabled, _) in self.strip.action_bar.pending.items()]
        routes = getattr(self, "app_routes", None)
        if routes and routes.has_draft:
            routes._remember_edit()
            if routes.edited and routes._scope not in routes._drafts:
                raise ValueError("规则所属配置尚未确认")
            for key, edits in (("rules", routes._drafts), ("conflicts", routes._conflicts)):
                payload[key] = [(scope, edit.name, edit.baseline, edit.changes) for scope, edit in edits.items()]
        if self._has_domain_draft():
            payload["domains"] = {key: getattr(self, key + "_var").get()
                                  for key in ("domestic_domains", "codex_domains", "claude_domains", "muse_domains")
                                  if hasattr(self, key + "_var") and
                                  parse_domain_text(getattr(self, key + "_var").get()) != getattr(self.s, key)}
        return payload

    def _store_mode_drafts(self):
        from standalone.sources import atomic, seal
        path = self._mode_draft_path()
        if path.exists() and path.read_bytes():
            raise OSError("已有尚未恢复的草稿")
        payload = json.dumps(self._mode_draft_data(), ensure_ascii=False).encode("utf-8")
        encrypted = seal(payload)
        atomic(path, encrypted)
        return encrypted

    def _restore_mode_drafts(self):
        from standalone.sources import Problem, atomic, seal
        from app_routes_ui import _RuleEdit
        path = self._mode_draft_path()
        try:
            if not path.exists():
                return
            encrypted = path.read_bytes()
            if not encrypted:
                return
            data = json.loads(seal(encrypted, decrypt=True))
            if data.get("mode") != self._ui_mode() or data.get("version") != 1:
                raise ValueError
            if self.independent:
                edits = {(tuple(source), name): enabled for source, name, enabled in data.get("nodes", ())}
                if edits:
                    self.inventory._selection_edits = edits
                    self.inventory.ids = data.get("order", [])
                    self.inventory.dirty = True
                if data.get("residents"):
                    bar = self.strip.action_bar or self.strip.attach_standalone(self)
                    # A restored proposal is intentionally unconfirmed until reviewed.
                    bar.pending.update((key, (enabled, None)) for key, enabled in data["residents"])
            else:
                for identity, local, pins, keep in data.get("profiles", ()):
                    self.source_hub._drafts[identity] = (
                        identity, {int(k): v for k, v in local.items()},
                        {int(k): v for k, v in pins.items()}, keep)
            for key, target in (("rules", self.app_routes._drafts), ("conflicts", self.app_routes._conflicts)):
                for scope, name, baseline, changes in data.get(key, ()):
                    if scope[0] == self.independent:
                        target[tuple(scope)] = _RuleEdit(name, tuple(baseline), tuple(map(tuple, changes)))
            for key, value in data.get("domains", {}).items():
                if key in ("domestic_domains", "codex_domains", "claude_domains", "muse_domains"):
                    getattr(self, key + "_var").set(value)
            if path.read_bytes() != encrypted:
                raise OSError
            atomic(path, b"")
        except (OSError, Problem, ValueError, TypeError, KeyError, IndexError, AttributeError):
            self._toast("draft", "草稿未能完整恢复，已保留原记录", "warn")
            return
        self._toast("draft", "已恢复上次切换前的草稿", detail="请核对后再应用。")

    def _has_domain_draft(self):
        return any(parse_domain_text(getattr(self, key + "_var").get()) != getattr(self.s, key)
                   for key in ("domestic_domains", "codex_domains", "claude_domains", "muse_domains")
                   if hasattr(self, key + "_var"))

    def _has_inventory_draft(self):
        return getattr(getattr(self, "inventory", None), "dirty", False) is True

    def _change_blocked(self, *, mode_switch=False):
        if getattr(self, "runtime_busy", False):
            return "运行设置正在写入或回读，请完成后再更新或切换模式。"
        if isinstance(getattr(getattr(getattr(self,'inventory',None),'geo',None),'stop',None),threading.Event):
            return '正在识别地区，请等待完成或点击「停止识别」。'
        if self._has_inventory_draft() and not mode_switch:
            return "「全部节点」有未应用的勾选，请先应用或撤销。"
        if self.override_cancel is not None or getattr(getattr(self, "app_routes", None), "writing", False):
            return "正在应用分流，请完成后重试。"
        bar = getattr(self, "proxy_bar", None)
        if not self.independent and bar is not None:
            if bar.busy:
                return "系统代理正在核对，请稍后重试。"
            if bar.lease_tag and bar.lease.path.exists():
                return "请先点「系统代理」还原本次接管的代理，再更新或切换模式。"
            if bar.guard is not None and bar.guard.poll() is None:
                return "系统代理还原进程正在退出，请稍后重试。"
        if self.independent:
            if self.local_task:
                return "请等待订阅或连接操作完成。"
            if self.backend.core is not None:
                return "请先在「连接与订阅」断开本机代理，避免正在使用的连接被中断。"
            guard = getattr(self.backend, "_guard_process", None)
            if guard and guard.poll() is None:
                return "系统代理还原进程正在退出，请稍后重试。"
        return ""

    def request_installer_exit(self):
        """A manual installer can ask this instance to quit, never authorize its own request."""
        if self.closing:
            return
        self.root.deiconify()
        problem = ("已在下载更新，请等待本次更新结束。" if self.downloading_update else
                   self._change_blocked())
        if problem:
            self.display(problem, "#deab22")
            messagebox.showinfo("暂时无法退出升级", problem + " 请完成后再运行安装包。", parent=self.root)
            return
        # UpgradeWait.iss waits up to 240 x 250 ms after signalling this instance.
        deadline = time.monotonic() + 55
        if not messagebox.askyesno("安装更新", "安装器请求退出此目录下的节点监控。\n\n"
                                   "如果你正在安装新版，是否保存设置并退出？FlClash 会继续运行。",
                                   parent=self.root, default="no"):
            return
        if self.downloading_update or self._change_blocked() or self._has_domain_draft() or (
                self.config_read_failed and (self.dirty or self._timing_edited())):
            self.display("请先处理未完成的操作或保存修改，再退出升级。", "#deab22")
            return
        if not self.config_read_failed and not self._commit_before_leaving():
            self.display("设置尚未保存，本次升级已暂停。", "#deab22")
            return
        if self.closing or time.monotonic() >= deadline:
            self.display("安装器的等待时间已过，请重新运行安装包。", "#deab22")
            return
        self.exit_app(installer_deadline=deadline)

    def switch_client_mode(self):
        if self.closing:
            return
        if self.downloading_update:
            self.display("正在下载更新，请稍后再切换。", "#deab22")
            return
        drafts = self._mode_draft_pages()
        choice = self._choose_mode_drafts(drafts) if drafts else None
        if drafts and choice not in ("keep", "discard"):
            if self._has_inventory_draft():
                self.select_page(self.inventory.index)
            return
        self._mode_draft_choice = choice
        try:
            problem = self._change_blocked(mode_switch=bool(choice))
            if problem:
                self.display(problem, "#deab22")
                if self.independent and self.backend.core is not None:
                    self.select_page(6)
                    self._local_view(problem)
                return
            prompt = ("切回后将按原有设置监控 FlClash，独立订阅仍保留在本机。" if self.independent else
                      "切换到独立代理后，可直接导入订阅链接、本地文件或 FlClash 副本，"
                      "无需再启动 FlClash。不会关闭 FlClash 或自动接管系统代理，请避免两个客户端同时接管网络。")
            if choice or messagebox.askyesno("切换运行模式", prompt + "\n\n只重启节点监控，两种模式的设置分别保留。继续吗？",
                                             parent=self.root, default="no"):
                self.exit_app(change_mode=True)
        finally:
            self._mode_draft_choice = None

    def _remember_node_choices(self, data):
        if (not getattr(self, '_selection_memory_ready', False) or self.independent or self.config_read_failed
                or not isinstance(data, _SelectionSnapshot) or not data or not self.s.api):
            return False
        origin = data.origin
        if not origin or self.connection_stale or data is not self.data:
            return False
        from source_priority import depends_on_unavailable, origin_matches
        scope = getattr(data, "priority_scope", None)
        if not origin_matches(self.s, origin, _probe_profile(self)):
            # Legacy snapshots have no endpoint digest. Require a fresh exact read.
            if (type(origin) is not tuple or len(origin) != 5 or origin[3:] != ("", "")
                    or _probe_profile(self) not in (None, origin[1]) or selection_origin(self.s) != origin):
                return False
        if (hasattr(scope, "matches") and not scope.matches(self.s, origin[1], origin)):
            return False
        missing_file = _file_required(self, data) and not getattr(scope, "revision", ())
        startup = getattr(self, '_startup_regions', None)
        if startup and startup.profile_wait:
            return False
        if startup and startup.profile and origin[1:3] != (startup.profile.identity, startup.profile.revision):
            return False
        blocked = startup.memory_blocked if startup else set()
        manual = data.confirmed if data.manual else {}
        eligible = current_selection_choices(self.s, data, manual=manual)
        baseline = getattr(origin, "selected", {})
        evidence = getattr(self, "route_evidence", {})
        retries = getattr(self, "group_retry_until", {})
        rule_mode = getattr(self, "runtime", {}).get("mode") == "rule"
        choices, confirmed = {}, set()
        now = time.monotonic()
        for slot, group in self.s.known_bindings.items():
            node = eligible.get(group)
            if (not node or group in data.unverified or retries.get(group, 0) > now
                    or depends_on_unavailable(scope, data, group)):
                continue
            if data.confirmed.get(group) == node:
                confirmed.add(group)
            elif missing_file or group in blocked or baseline.get(group) not in (None, node):
                continue
            elif group_policy(self.s, group)["regions"] and (
                    not rule_mode or getattr(evidence.get(slot), "level", None) != "ok"):
                continue
            choices[group] = node
        if not choices:
            return False
        signature = (origin, tuple(sorted(choices.items())))
        if not confirmed and signature == self._remembered_selection_signature:
            return True
        if not self._selection_authorized():
            return False
        if not remember_current_selections(origin[0], self.s, data, expected=origin,
                                           groups=choices, confirmed=confirmed, manual=manual):
            return False
        # A later exit callback must never replay this snapshot's write authority.
        for group in confirmed:
            data.confirmed.pop(group, None)
        self._remembered_selection_signature = signature
        return True

    def exit_app(self, *, change_mode=False, installer_deadline=None):
        scan = getattr(getattr(getattr(self, 'inventory', None), 'geo', None),'stop',None)
        if isinstance(scan,threading.Event):
            scan.set()
            self.display('正在结束地区识别，请稍后再退出。','#deab22')
            return False
        if getattr(self, "downloading_update", False):
            self.display("正在下载更新，请完成后再退出。", "#deab22")
            return False
        decided = change_mode and getattr(self, "_mode_draft_choice", None) in ("keep", "discard")
        if self._has_inventory_draft() and not decided:
            note = "「全部节点」有未应用的勾选。退出会放弃这些更改，"
            note += ("断开本机代理并还原接管的系统代理。" if self.independent and self.backend.core
                     else "监控和自动切换也会停止。")
            if (change_mode or getattr(self, "_pending_upgrade", None)
                    or not messagebox.askyesno("放弃勾选并退出", note + "继续退出吗？",
                                               parent=self.root, default="no")):
                self.root.deiconify()
                self.select_page(self.inventory.index)
                self.inventory.tell("已保留勾选。请先应用或撤销后再继续。")
                return False
        if getattr(self, "app_routes", None) and self.app_routes.writing:
            self.display("正在核对应用分流，请完成后再退出。", "gray")
            return
        if self.override_cancel is not None:
            self.override_cancel.set()
            self.display("正在结束操作。已退出的 FlClash 会尝试重新启动，请稍候再退出监控器。", "gray")
            return
        if self.config_read_failed:
            unsaved = self.dirty or self._timing_edited()
        else:
            unsaved = not self._commit_before_leaving()
        if (change_mode or getattr(self, "_pending_upgrade", None) is not None) and (
                unsaved or (not decided and self._has_domain_draft())):
            self.display("设置未保存，请先检查当前输入再更新或切换模式。", "#deab22")
            return False
        if unsaved and not messagebox.askyesno(
                "退出", "设置未能保存。退出后将丢失未保存的更改，仍要退出吗？",
                parent=self.root, default="no"):
            return False
        if not decided and self._has_domain_draft() and not messagebox.askyesno(
                "退出", "分流域名有未保存的修改。放弃这些输入并退出吗？", parent=self.root, default="no"):
            self.select_page(2, settings_section="routes")
            self.display("已保留分流域名输入，确认后可点击「保存分流域名」。", "#deab22")
            return False
        if getattr(getattr(self, "file_source", None), "busy", False):
            self.display("正在核对本地节点，请稍后退出。", "gray")
            return False
        # The independent handoff warning can run a second, nested dialog.
        # Expired installer requests must never release the proxy or close the UI.
        if installer_deadline is not None and time.monotonic() >= installer_deadline:
            self.display("安装器的等待时间已过，请重新运行安装包。", "#deab22")
            return False
        if installer_deadline is not None or change_mode or getattr(self, "_pending_upgrade", None) is not None:
            problem = self._change_blocked(mode_switch=decided)
            if problem:
                self.display(problem, "#deab22")
                return False
        if hasattr(self, "proxy_bar") and not self.proxy_bar.close():
            self.root.deiconify()
            self.display("系统代理核对或还原未完成，已取消退出。请稍后重试。", "#deab22")
            return False
        self._remember_node_choices(getattr(self, "data", None))
        if change_mode:
            from standalone.mode import select_independent
            staged = None
            problem = self._change_blocked(mode_switch=decided)
            if self.downloading_update or problem:
                self.display(problem or "更新进行中，请稍后再切换。", "#deab22")
                return False
            try:
                if decided and self._mode_draft_choice == "keep":
                    from standalone.sources import Problem
                    try:
                        staged = self._store_mode_drafts()
                    except (OSError, ValueError, TypeError, Problem):
                        self.display("草稿未能安全保存，已取消切换，当前输入仍保留。", "#db4444")
                        return False
                select_independent(not self.independent)
            except OSError:
                if staged is not None:
                    from standalone.sources import atomic
                    path = self._mode_draft_path()
                    with suppress(OSError):
                        if path.read_bytes() == staged:
                            atomic(path, b"")
                self.display("无法保存运行模式。请检查本机存储空间和文件权限，当前模式已保留。", "#db4444")
                return False
            self.restart_in_other_mode = True
        # A launcher failure must leave our tray, event loop, and subscriptions alive.
        pending = getattr(self, "_pending_upgrade", None)
        if pending is not None and not change_mode:
            self._pending_upgrade = None
            self._run_pending_upgrade(pending)
        self.closing = True
        if hasattr(self, 'traffic'):
            self.traffic.stop(self)
        if getattr(self, "app_routes", None):
            self.app_routes.watch.clear()
        self.invalidate()
        if self.quality_save_job is not None:
            self.root.after_cancel(self.quality_save_job)
        self.save_quality_history()
        try:
            self.tray.stop()
        except TRAY_ERRORS:
            pass  # Explorer may already have gone away during shutdown.
        self._release_variable_traces()
        self.root.destroy()

    def _size_github_status(self, event):
        width = max(110, event.width - 6)
        if abs(int(float(self.github_label.cget("wraplength"))) - width) > 3:
            self.github_label.configure(wraplength=width)

    def _set_github_state(self, state):
        self._github_state = state
        if state.code in ("disabled", "idle"):
            self._github_checked_at = 0.0
        elif state.code != "pending":
            self._github_checked_at = time.monotonic()
        self.github_status.set(state.message())
        if self.s.use_github_cli:
            if not self.github_refresh.winfo_manager():
                self.github_refresh.pack(side="right", padx=(8, 0), before=self.github_label)
            self.github_refresh.configure(state="disabled" if state.code == "pending" else "normal")
        else:
            self.github_refresh.pack_forget()

    def _reset_github_account(self):
        self._github_seq += 1
        self.github_enabled.set(self.s.use_github_cli)
        self._set_github_state(AccountState("idle" if self.s.use_github_cli else "disabled"))

    def _toggle_github(self):
        enabled = self.github_enabled.get()
        if not self.save(use_github_cli=enabled):
            self.github_enabled.set(self.s.use_github_cli)
            return
        if enabled:
            self.refresh_github_account()

    def _begin_github_query(self):
        self._github_seq += 1
        self._set_github_state(AccountState("pending"))
        return self._github_seq

    def refresh_github_account(self):
        if (not self.s.use_github_cli or self.closing or self.config_read_failed
                or self._github_state.code == "pending"):
            return
        seq = self._begin_github_query()

        def worker():
            try:
                state, _ = github_account()
            except Exception:
                state = AccountState("error")
            self.events.put(("github_account", seq, state))

        if not start_worker(worker) and seq == self._github_seq:
            self._set_github_state(AccountState("error"))
            self.display(WORKER_UNAVAILABLE, "#deab22")

    def _set_update_notice(self, tag=""):
        if hasattr(self, "nav_rail"):
            self.nav_rail.set_notice(2, "chart" if tag else None)
        label = f"检查更新 · {tag} 可用" if tag else "检查更新"
        if label != self.update_label:
            self.update_label = label
            self.update_btn.set_text(label)
            self._refresh_tray_menu()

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

        # Startup needs only the version redirect. Account queries are opt-in
        # and never pass the user's session into the download path.
        use_cli = manual and self.s.use_github_cli and not self._github_state.cooling
        seq = self._begin_github_query() if use_cli else None
        job = self._update_job = object()

        def worker():
            states = []
            info, error = None, ""
            try:
                prefer_setup = installed_build(sys.executable) if getattr(sys, "frozen", False) else None
                info = check_github_update(
                    repo, APP_VERSION, prefer_installer=prefer_setup, notice_only=not manual,
                    use_github_cli=use_cli, account_callback=states.append,
                )
            except Exception as exc:
                error = redact_text(exc)
            if seq is not None:
                self.events.put(("github_account", seq, states[-1] if states else AccountState("error")))
            self.events.put(_JobEvent(job, "update_checked", manual, info, error, repo, seq))

        if not start_worker(worker) and job is self._update_job:
            self._update_job = None
            self.updating = False
            self.update_btn.configure(state="normal")
            if seq is not None and seq == self._github_seq:
                self._set_github_state(AccountState("error"))
            self.display(WORKER_UNAVAILABLE, "#deab22")

    @staticmethod
    def _update_problem(info):
        if not info.download_url:
            return f"{info.tag} 尚无匹配当前安装方式的文件。请稍后重试。"
        if not info.digest:
            return f"{info.tag} 缺少对应文件的 SHA-256 校验值，已停止更新。请稍后重试。"
        return ""

    def start_upgrade(self, info):
        if getattr(self, "downloading_update", False) or getattr(self, "_update_job", None) is not None:
            self.display("正在检查或下载更新，请稍候…", "gray")
            return
        problem = self._update_problem(info) or self._change_blocked()
        if problem:
            self.display(problem, "#deab22")
            return
        try:
            validate_release_asset(self.s.update_repo.strip(), info.tag, info.asset_name, info.download_url)
            normalize_digest(info.digest)
        except ValueError as exc:
            self.display(f"已停止自动更新：{exc}", "#db4444")
            return
        repo = self.s.update_repo.strip()
        self.updating = True
        job = self._update_job = object()
        self.downloading_update = True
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
                        self.events.put(_JobEvent(job, "update_progress", info.tag, done, total))

                download_update(info.download_url, dest, progress=on_progress,
                                expected_digest=info.digest, expected_size=info.size)
                self.events.put(_JobEvent(job, "update_downloaded", info, str(dest), "", repo))
            except Exception as exc:
                self.events.put(_JobEvent(job, "update_downloaded", info, "", redact_text(exc) or "下载未完成", repo))

        if not start_worker(worker) and self._update_job is job:
            self._update_job = None
            self.updating = self.downloading_update = False
            self.update_btn.configure(state="normal")
            self.update_bar.pack_forget()
            self.display(WORKER_UNAVAILABLE, "#deab22")

    def _consume_upgrade_warning(self, rolled_back=False):
        status = read_upgrade_status(self._upgrade_status_path)
        generation = os.environ.pop("FLCLASHMONITOR_UPGRADE", "")
        if (not rolled_back and getattr(sys, "frozen", False) and status
                and status["state"] == "unconfirmed" and re.fullmatch(r"[0-9a-f]{32}", generation)
                and status["generation"] == generation
                and isinstance(status.get("target"), str)
                and os.path.normcase(status["target"]) == os.path.normcase(sys.executable)
                and status.get("tag") in (APP_VERSION, "v" + APP_VERSION, "V" + APP_VERSION)):
            self._portable_start = status
            return ""
        if generation and not rolled_back:
            if not status or status["generation"] != generation or status["state"] != "unconfirmed":
                return "无法确认本次更新的批次，请核对当前版本。"
            return upgrade_status_message(status, APP_VERSION)
        if status is not None:
            try:
                Path(self._upgrade_status_path).unlink(missing_ok=True)
            except OSError:
                pass
        if rolled_back:
            return "便携版更新未完成，已恢复原版本。可在「设置」中重新检查更新。"
        return upgrade_status_message(status, APP_VERSION)

    def _confirm_portable_start(self):
        status = getattr(self, "_portable_start", None)
        if not status or self.closing or not self.root.winfo_exists():
            return
        if read_upgrade_status(self._upgrade_status_path) != status:
            return
        try:
            write_upgrade_status(self._upgrade_status_path, "confirmed", status["generation"],
                                 sys.executable, tag=status["tag"], detail=status.get("detail", ""))
        except (OSError, ValueError):
            self.display("未能记录本次更新的启动确认，请核对当前版本。", "#deab22")

    def _run_pending_upgrade(self, launcher):
        """Single launch gate, called only after every exit guard passed."""
        generation = uuid.uuid4().hex
        status = self._upgrade_status_path
        tag = getattr(self, "_pending_upgrade_tag", "")
        target = Path(sys.executable)
        try:
            write_upgrade_status(status, "waiting", generation, target, tag=tag)
            launcher(generation, status, target)
        except BaseException:
            try:
                write_upgrade_status(status, "failed", generation, target, tag=tag)
            except OSError:
                pass
            raise
        return True

    def _queue_upgrade(self, tag, launcher):
        self._pending_upgrade_tag = tag
        self._pending_upgrade = launcher
        try:
            self.exit_app()
        finally:
            if self._pending_upgrade is launcher:
                self._pending_upgrade = None

    def apply_upgrade(self, info, path_str):
        installer_path = Path(path_str)
        restart_env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        try:
            if not self._commit_before_leaving():
                return
            if self._has_domain_draft():
                self.display("分流域名有未保存的修改。请保存或还原输入后再安装更新。", "#deab22")
                return
            blocked = self._change_blocked()
            if blocked:
                self.display(blocked, "#deab22")
                return
            validate_release_asset(self.s.update_repo.strip(), info.tag, info.asset_name, info.download_url)
            digest = verify_file_digest(installer_path, info.digest)
            if not getattr(sys, "frozen", False):
                messagebox.showinfo(
                    "更新已下载", f"当前从源码运行，不会自动安装。新版本已校验，请按需手动更新。文件保存在\n{installer_path}", parent=self.root,
                )
                return
            wants_installer = installed_build(sys.executable)
            if (info.is_installer != wants_installer
                    or (release_kind(info.asset_name, info.tag) == "installer") != wants_installer):
                raise ValueError("更新文件与当前安装方式不一致，请到发布页核对。")
            if wants_installer:
                def launch_installer(generation, status, target):
                    verify_file_digest(installer_path, digest)
                    write_upgrade_status(status, "unconfirmed", generation, target,
                                         tag=info.tag, detail="installer")
                    subprocess.Popen([
                        str(installer_path),
                        "/SP-", "/SILENT", "/NORESTART",
                        "/NOCLOSEAPPLICATIONS",
                        "/AUTORUN=1", f"/RWGEN={generation}", f"/DIR={ROOT}",
                    ], env=restart_env)
                self._queue_upgrade(info.tag, launch_installer)
            else:
                target_exe = Path(sys.executable).resolve()
                updates_dir = (Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
                               / "FlClashMonitor" / "updates")
                updates_dir.mkdir(parents=True, exist_ok=True)
                if shutil.disk_usage(target_exe.parent).free < installer_path.stat().st_size:
                    raise ValueError("程序所在磁盘空间不足，无法暂存新版。已有备份均保留。")
                original_digest = sha256_file(target_exe)

                def launch_portable(generation, status, target):
                    script = updates_dir / f"flclash_upgrade_{generation}.ps1"
                    with script.open("x", encoding="utf-8-sig") as stream:
                        stream.write(upgrade_script_text())
                    restart_env["FLCLASHMONITOR_SCRIPT_SHA256"] = sha256_file(script)
                    restart_env["FLCLASHMONITOR_DOWNLOAD"] = str(installer_path.absolute())
                    subprocess.Popen(
                        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
                         "-File", str(script),
                         "-PidToWait", str(os.getpid()),
                         "-Installer", str(installer_path.resolve()),
                         "-Target", str(target),
                         "-ExpectedSha256", digest, "-OriginalSha256", original_digest,
                         "-StatePath", str(status), "-Generation", generation,
                         "-Tag", info.tag],
                        env=restart_env,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                self._queue_upgrade(info.tag, launch_portable)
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
        if not self.save_group_timing(quiet=True):
            return
        if self._binding_in_progress():
            self.display("正在连接 FlClash，请稍候。", "gray")
            return
        self.display("正在自动连接 FlClash…", "gray")
        self._set_quick(text="连接中…", state="disabled")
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
                if normalized.get("awaiting_initial_regions") and (
                        members(self.data, group) or nested_leaf_owners(self.data, group, settings)):
                    # Only a first bind made before providers were ready can be
                    # completed here. Never infer a pool for automated policies.
                    normalized.pop("awaiting_initial_regions")
                    if (not normalized["regions"] and not normalized["auto_switch_enabled"]
                            and not normalized["pinned_node"]):
                        normalized["regions"] = list(initial_regions(self.data, group, normalized["mode"], settings=settings))
            else:
                stable = slot in ("google", *RELIABILITY_ROUTES)
                mode = modes.get(group, "稳住 IP" if stable else MODES[0])
                chosen = areas.get(group)
                if chosen is None:
                    chosen = (settings.regions if group == settings.group and settings.regions
                              else initial_regions(self.data, group, mode, settings=settings))
                normalized = normalize_group_policy({
                    "monitor_enabled": slot not in ("other", "muse"),
                    "auto_switch_enabled": False,
                    "mode": mode,
                    "probe_url": ROUTE_SPECS[slot]["probe_url"],
                    "regions": chosen,
                }, {**settings.__dict__, "group": group})
                if (group not in areas and not chosen and not members(self.data, group)
                        and not nested_leaf_owners(self.data, group, settings)):
                    normalized["awaiting_initial_regions"] = True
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

    def _route_options(self, slot):
        if getattr(self, 'independent', False):
            # The standalone core has fixed group names even while disconnected.
            from standalone.policy_scope import choices
            return choices(slot)
        return route_group_options(self.data, slot, settings=self.s)

    def refresh_route_settings(self):
        if not hasattr(self, "route_group_combos"):
            return
        self._refresh_policy_caption()
        # The first four monitor rows share the same manual selectors. Do
        # not keep this snapshot across changes to subscriptions or routes.
        manual = None
        for slot in ("google", "codex", "claude", "muse", "other"):
            combo = self.route_group_combos[slot]
            if slot == "other" or getattr(self, "independent", False):
                options = self._route_options(slot)
            else:
                if manual is None:
                    manual = self._route_options(slot)
                options = manual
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
                standby = self._route_settings_pending()
                if standby:
                    hint = "「其他流量」用于没有命中专用规则的连接。"
                elif not monitorable:
                    hint = "其他流量暂未加载，可在「策略组」刷新后重试。"
                elif target == "DIRECT":
                    hint = "其他流量当前为直连，可监控延迟。要使用自动切换，请选「节点选择」等手动策略组。"
                elif not selector:
                    hint = "其他流量由 FlClash 自动选节点。要由本软件自动切换，请选「节点选择」等手动策略组。"
                elif auto_on and (self.s.paused or policy["pinned_node"]):
                    hint = "其他流量已开启自动切换，当前受总开关或节点锁定限制。"
                else:
                    hint = "其他流量开启自动切换时也会开始定时测速。关闭定时测速会同时关闭本组自动切换。"
                live_target = None if standby else self.active_other_target()
                if live_target and live_target != target:
                    hint = f"其他流量实际走「{live_target}」。选回该组可调整定时测速和自动切换。"
                if self.other_route_hint.get() != hint:
                    self.other_route_hint.set(hint)

    def prepare_route_group_menu(self, slot):
        combo = self.route_group_combos[slot]
        current = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        options = self._route_options(slot)
        if current not in options:
            options = (*options, current)
        combo["values"] = options

    def _route_confirmation_state(self, group):
        item = self.data.get(group, {})
        return (asdict(self.s), getattr(self, "quality_signature", ""), item.get("type"), item.get("now"),
                getattr(self, "connection_stale", False), getattr(self, "form_revision", 0))

    def _same_route_confirmation(self, group, previous):
        if self._route_confirmation_state(group) == previous:
            return True
        self.refresh_route_settings()
        self.display("确认期间策略组、订阅或设置已变化。本次未应用，请重新确认。", "#deab22")
        return False

    def bind_route_group(self, slot):
        group = self.route_group_combos[slot].get()
        if not group:
            return
        if group != group.strip() or "," in group:
            self.display("分流规则不支持首尾空格或逗号，请选择名称有效的策略组。", "#deab22")
            self.refresh_route_settings()
            return
        if group not in self._route_options(slot):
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
            previous = self._route_confirmation_state(group)
            if not messagebox.askyesno(
                "确认沿用自动切换",
                f"「{group}」曾启用自动切换。绑定到 {ROUTE_SPECS[slot]['title']} 后，"
                "故障时可能自动更换出口。确认沿用该组设置并绑定？", parent=self.root,
            ):
                self.refresh_route_settings()
                return
            if not self._same_route_confirmation(group, previous):
                return
        if self.save(route_bindings=bindings, **changes):
            if not self.independent:
                self.group["values"] = route_group_options(self.data, "google", settings=self.s)
            self.route_next_due[group] = 0
            self.next_run = self.earliest_due()
            self.render()
            if not self.independent:
                self.status.set("策略组绑定已保存。实际流量去向将在重新应用分流规则后更新。")
        self.refresh_route_settings()

    def update_route_policy(self, slot, key):
        group = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        monitorable, selector = route_policy_support(self.data, slot, group)
        if not monitorable or (key == "auto_switch_enabled" and not selector):
            self.refresh_route_settings()
            reason = ("当前出口只支持定时测速。请选择可手动选点的策略组。" if monitorable
                      else "此组尚未加载，请先刷新节点。")
            self.display(reason, "#deab22")
            return
        if (key == "auto_switch_enabled" and slot in RELIABILITY_ROUTES
                and self.route_auto_vars[slot].get()):
            previous = self._route_confirmation_state(group)
            if not messagebox.askyesno(
                "确认自动切换",
                f"{ROUTE_SPECS[slot]['title']} 开启自动切换后，节点故障时可能改变出口 IP。\n\n"
                "更换出口可能需要重新登录或验证账号。确认允许本组自动切换？",
                parent=self.root, default="no",
            ):
                self.refresh_route_settings()
                return
            if not self._same_route_confirmation(group, previous):
                return
        policies = dict(self.s.group_policies)
        policy = group_policy(self.s, group)
        if key == "monitor_enabled":
            policy[key] = bool(self.route_monitor_vars[slot].get())
            if not policy[key]:
                policy["auto_switch_enabled"] = False
                self.route_auto_vars[slot].set(False)
        elif key == "auto_switch_enabled":
            policy.pop("awaiting_initial_regions", None)
            policy[key] = bool(self.route_auto_vars[slot].get())
            if policy[key]:
                policy["monitor_enabled"] = True
                if not policy["regions"] and group not in self.s.group_regions:
                    policy["regions"] = list(initial_regions(self.data, group, policy["mode"], settings=self.s))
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
                feedback = "已按本组巡检间隔开启定时测速。" if enabled else "本组已关闭定时测速和日常换点。"
            else:
                feedback = "已允许按选点策略自动切节点。" if enabled else "已关闭日常换点，继续定时测速。"
            if (not enabled and startup_region(self.s, group) and route_policy_support(self.data, slot, group)[1]
                    and not nested_leaf_owners(self.data, group, self.s)):
                feedback += "下次启动仍会核对所选地区。"
            if key == "auto_switch_enabled" and enabled:
                if self.s.paused:
                    feedback = "已保存本组设置。首页「自动切换总开关」已关闭，定时测速继续。"
                elif policy["pinned_node"]:
                    feedback = "已保存本组设置。节点已锁定，解锁后才会自动切换。"
                elif not policy["regions"]:
                    feedback = "本组已开启自动切换。请先选择候选地区。"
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
            leaf = nested_node(self.data, group, self.s)
            if (self.connection_stale or kind != "node" or (leaf or self.data[group].get("now")) != node
                    or (not leaf and node not in members(self.data, group))):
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
        # A new recommendation absent from a v2 file is not a user deletion.
        exclusions = tuple(domain for domain in dict.fromkeys((*self.s.domestic_domain_exclusions,
                                                               *DEFAULT_DOMESTIC_DOMAINS))
                           if domain not in domestic and (domain in self.s.domestic_domains
                                                          or domain in self.s.domestic_domain_exclusions))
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
        op = self._new_action("domains")
        self._start_feedback(op, getattr(self, "save_domains_button", None))
        if self.save(**updates):
            self._end_feedback(op, "已保存")
            self._toast("domains", "分流域名已保存", "success", op)
            self.domestic_next_due = 0
            self._refresh_domestic_probe_vars()
            self.update_domain_status()
            self.display(
                f"已保存域名 · 国产 {len(self.s.domestic_domains)} · Codex {len(self.s.codex_domains)} · "
                f"Claude {len(self.s.claude_domains)} · Muse {len(self.s.muse_domains)}。请查看运行规则核验结果。", "#219b67",
            )
            return True
        self._end_feedback(op, "未保存", error=True)
        self._toast("domains", "域名未保存，输入已保留", "error", op)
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
            text = f"待保存 · 当前输入 {len(draft.domestic_domains)} 个国产域名。" + (
                "保存后在线应用，未连接时下次连接生效" if self.independent else "保存不会自动重启 FlClash")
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
            text = ("已保存 · 连接本机代理并切到规则模式后核验" if self.independent else
                    "已保存 · 请在规则模式下回读核验，保存不会重启 FlClash")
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

    def _next_group_due(self, group):
        return max(self.route_next_due.get(group, 0), getattr(self, "group_retry_until", {}).get(group, 0))

    def due_groups(self):
        now = time.monotonic()
        return tuple(
            group for group in self.managed_group_names(self.data)
            if self._next_group_due(group) <= now
        )

    def earliest_due(self):
        groups = self.managed_group_names(self.data)
        if not groups:
            return float("inf")
        return min(self._next_group_due(group) for group in groups)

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
        valid, pending = set(), set()
        for slot in ROUTE_ORDER:
            group = self.s.route_bindings.get(slot, "")
            if not group or group == "DIRECT":
                continue
            # A reload may briefly expose only DIRECT or empty selectors.
            # Keep their histories dormant until their real members arrive.
            nodes = measurement_members(data, group, self.s)
            if not nodes or any(name not in data for name in data[group].get("all", ())):
                pending.add(slot)
                continue
            url = group_policy(self.s, group)["probe_url"]
            for node in nodes:
                provider = data.get(node, {}).get("provider-name", "")
                valid.add(QualityStore.key(slot, provider, node, url))
        self.quality_store.prune(valid, pending_routes=pending)
        self._quality_cache = None

    def quality_for(self, group, node, *, route=None, policy=None):
        route = route or self.route_for_group(group)
        policy = policy or group_policy(self.s, group)
        return self.quality_store.display_score(
            route, self.data.get(node, {}).get("provider-name", ""), node, policy["probe_url"],
            policy["threshold"], self.quality_signature,
            node_fingerprint(self.data.get(node, {})), now=time.time(),
        )

    def _quality_groups(self, *, background=False):
        protected = {self.s.route_bindings.get(slot) for slot in RELIABILITY_ROUTES}
        for slot in ROUTE_ORDER:
            if slot == "domestic" or slot in RELIABILITY_ROUTES:
                continue
            group = self.s.route_bindings.get(slot, "")
            if group in protected or self.data.get(group, {}).get("type", "").lower() != "selector":
                continue
            if background and not group_policy(self.s, group)["monitor_enabled"]:
                continue
            nodes = measurement_members(self.data, group, self.s)
            if nodes:
                yield slot, group, nodes

    def quality_summary(self):
        cache = getattr(self, "_quality_cache", None)
        if cache and cache[0] == self.quality_signature and cache[1] > time.monotonic():
            return cache[2]
        scored, total, recheck = [], 0, 0
        now = time.time()
        for slot, group, nodes in self._quality_groups():
            total += len(nodes)
            if not self.quality_store.data:
                continue
            policy = group_policy(self.s, group)
            for node in nodes:
                meta = self.data.get(node, {})
                result = self.quality_store.display_score(
                    slot, meta.get("provider-name", ""), node, policy["probe_url"],
                    policy["threshold"], self.quality_signature, node_fingerprint(meta), now=now)
                if result["score"] is not None and not result.get("stale"):
                    scored.append(result["score"])
                    if result.get("recent_text"):
                        recheck += 1
        average = round(sum(scored) / len(scored)) if scored else None
        grade, label = quality_grade(average) if scored else ("—", "样本收集中")
        result = {"score": average, "grade": grade, "label": label,
                  "count": len(scored), "total": total, "recheck": recheck}
        self._quality_cache = self.quality_signature, time.monotonic() + 30, result
        return result

    def _quality_plan(self, scan_groups):
        from quality import probe_policy
        shards = {}
        identities = {}
        for slot, group, nodes in scan_groups:
            key = probe_policy(group_policy(self.s, group))
            shards.setdefault(key, []).append((slot, group))
            identities.update((name, runtime_source_key(self.data[name])) for name in nodes)
        # A provider can reuse the whole layout while replacing individual IDs.
        stamp = layout_signature(identities)
        return tuple((key, tuple(groups), stamp) for key, groups in shards.items())

    def _quality_session(self):
        session = (self.s.api, hash(self.s.secret), getattr(self, '_probe_epoch', 0),
                   _probe_profile(self))
        if getattr(self, 'independent', False):
            from traffic_watch import ControllerSource
            session += (ControllerSource.capture(self),)
        return session

    def _quality_waiting_for_profile(self):
        return (getattr(self, "_profile_confirming", False)
                and getattr(self, "_quality_manual_requested", False))

    def launch_quality_evaluation(self, *, automatic=False):
        if getattr(self, "closing", False):
            return
        if getattr(self, "config_read_failed", False):
            self.display("请先点「重新读取配置」，再进行质量评估。", "#db4444")
            return
        if getattr(self, "_profile_confirming", False):
            # The catalog can advance before /proxies. Never start a scan of
            # the previous nodes under the new profile, even if names match.
            if not automatic:
                self._quality_manual_requested = True
                self.display("正在同步新订阅的节点，确认后继续评估。", "gray")
            self.quality_pending = True
            self.quality_next_due = max(time.monotonic() + 1, getattr(self, "_quality_blocked_until", 0))
            return
        if (not automatic and self.busy and getattr(self, "last_launch_kind", "") == "quality"
                and getattr(self, "_manual_quality_run", None) == (self.generation, self._quality_session())):
            # A second click is covered by this full scan. A cancelled worker
            # or a background scan must still allow a new manual request.
            self.display("正在评估节点，无需重复点击。", "gray")
            return
        self._expire_controller_limit()
        remaining = getattr(self, "_quality_blocked_until", 0) - time.monotonic()
        if remaining > 0:
            self.quality_next_due = max(self.quality_next_due, self._quality_blocked_until)
            self.display(f"控制器要求稍后重试，{math.ceil(remaining)} 秒后可以继续评估。", "#deab22")
            return
        if not automatic:
            self._quality_manual_requested = True
        automatic = automatic and not getattr(self, "_quality_manual_requested", False)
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
        session = self._quality_session()
        resume = getattr(self, "_quality_retry", None)
        previous_guard = getattr(self, "_quality_retry_guard", None)
        if (automatic and resume and not getattr(self, "_quality_background", False)
                and resume[0][0] == signature and resume[0][2] == session):
            # A timer may be resuming an explicit scan. Keep its manual-only
            # routes when validating the old plan, including after HTTP 429.
            automatic = False
        scan_groups = list(self._quality_groups(background=automatic))
        if automatic and not scan_groups:
            # "仅手动测速" also covers quality batches. Do not overwrite a
            # previous manual result or fill the footer with idle messages.
            self.quality_pending = False
            self.quality_next_due = time.monotonic() + 60
            self._quality_retry = None
            return
        # A full quality scan can share nodes across routes. Defer the batch
        # while any included route is in backoff, leaving other monitoring free.
        retries = getattr(self, "group_retry_until", {})
        retry_at = max((retries.get(group, 0) for _, group, _ in scan_groups), default=0)
        now = time.monotonic()
        if retry_at > now:
            self.quality_pending = True
            self.quality_next_due = retry_at
            self.display(f"部分策略组正在等待重试，{math.ceil(retry_at - now)} 秒后继续质量评估。", "#deab22")
            return
        plan = self._quality_plan(scan_groups)
        if not plan:
            self.quality_pending = False
            self._quality_manual_requested = False
            self._quality_deferred_count = 0
            self.quality_next_due = time.monotonic() + 300
            self.quality_progress = {"completed": 0, "total": 0, "current": ""}
            self.display("没有可批量评估的组。Claude 和 Muse 仅测当前节点。", "gray")
            self.update_route_cards()
            return
        if (resume and resume[0] == (signature, plan, session)
                and (automatic or not getattr(self, "_quality_background", False))):
            start, previous = resume[1:]
            automatic = getattr(self, "_quality_background", False)
        else:
            start, previous = 0, ()
            self._quality_empty_attempts = 0
            self._quality_retry = None
        self._quality_manual_requested = False
        self._quality_background = automatic
        self._manual_quality_run = None if automatic else (generation, session)
        # History belongs to the UI thread. The worker gets only the immutable plan.
        wall = time.time()
        deferred = {key: background_deferred_nodes(self.quality_store, s, groups, data, signature, now=wall)
                    for key, groups, _stamp in plan} if automatic else {}
        # Pin the instance before start_worker can yield to a new controller.
        guard = _QualityGuard(self, s, data, session, generation)
        self.busy = True
        self.active_worker_generation = generation
        self.quality_pending = False
        self.last_launch_kind = "quality"
        if not start and not previous:
            self.quality_skip_count = 0
            self._quality_deferred_count = 0
            self._quality_scan = Scan()
        self.quality_progress = {"completed": start, "total": len(plan), "current": ""}
        self.display("正在评估节点，Claude 和 Muse 不参与批量测速。", "gray")
        self.update_route_cards()

        def valid():
            return not token.is_set() and self._valid_probe_session(session)

        def worker(guard=guard):
            completed, target_hash, skipped = start + 1, "", ()
            try:
                total = len(plan)
                guard.checkpoint()
                if (start or previous) and previous_guard and not guard.compatible(previous_guard):
                    raise QualitySnapshotChanged(data)
                for completed, ((target_hash, _threshold), groups, _stamp) in enumerate(plan, start=1):
                    if completed <= start:
                        continue
                    if not valid():
                        break
                    skipped = previous if completed == start + 1 else ()
                    later = deferred.get((target_hash, _threshold), ())
                    results = probe_shard(s, list(groups), data, valid, Controller, expected_signature=signature,
                                          snapshot_guard=guard, skip_nodes=skipped,
                                          **({"deferred_nodes": later} if later else {}))
                    if not valid():
                        break
                    guard.checkpoint()
                    empty = not any(item.status in ("success", "timeout", "failed") for item in results.values())
                    pause = empty and getattr(self, "_quality_empty_attempts", 0) < 1
                    self.events.put(("quality_result", generation, signature, results,
                                     completed - int(pause), total, target_hash,
                                     "本批暂无有效读数。" if pause else "", plan, 0, skipped, session, guard))
                    if pause:
                        break
            except QualitySnapshotChanged as exc:
                self.events.put(("quality_changed", generation, exc.snapshot, session))
            except Exception as exc:
                # Transport errors can echo query strings and controller credentials.
                retry = getattr(exc, "retry_after", 0) or 0
                error = "控制器要求稍后重试。" if retry else "未能核对本批测速结果，请检查控制器。"
                self.events.put(("quality_result", generation, signature, getattr(exc, "partial_results", {}),
                                 completed - 1, total, target_hash, error, plan, retry, skipped, session, guard))
            finally:
                self.events.put(("done", generation))

        if not start_worker(worker):
            self.quality_pending = True
            self._quality_manual_requested = not automatic
            self.quality_next_due = time.monotonic() + 30
            self.events.put(("done", generation))
            self.display("暂时无法启动质量评估，30 秒后重试。", "#deab22")

    def toggle_quality_panel(self):
        expanded = not self.s.quality_panel_expanded
        if self.save(quality_panel_expanded=expanded):
            self._recovery_focus = "quality" if expanded else ""
            self._sync_recovery_button()
            self._set_quality_panel_visibility()
            self._controls_focus = self.quality_panel if expanded else self.route_grid
            self._queue_controls_size()
            self.update_route_cards()

    def _choose_quality_subject(self, _event=None):
        opts = self._quality_options
        index = self.quality_select.current()
        if opts and 0 <= index <= len(opts[1]):
            self._quality_subject = (opts[0], opts[1][index - 1]) if index else None
            self.update_route_cards()

    def _quality_explanation(self):
        if not self.s.quality_panel_expanded or not hasattr(self, 'quality_select'):
            return ''
        group = self.s.group
        slot = self.route_for_group(group)
        key = (group, self.quality_signature)
        names = tuple(measurement_members(self.data, group, self.s)) if not self.connection_stale and slot not in RELIABILITY_ROUTES else ()
        if self._quality_options != (key, names):
            self._quality_options = key, names
            self.quality_select.configure(values=('跟随当前节点', *names),
                                          state='readonly' if names else 'disabled')
        current = nested_node(self.data, group, self.s) or self.data.get(group, {}).get('now')
        chosen = self._quality_subject
        if chosen and chosen[0] == key and chosen[1] in names:
            current = chosen[1]
            self.quality_select.current(names.index(current) + 1)
        else:
            self._quality_subject = None
            self.quality_select.current(0)
        if current not in names:
            return ''
        assessment = self.quality_for(group, current, route=slot).get('assessment')
        return ('\n本组所选节点 · ' + assessment['text']) if assessment else ''

    def _set_quality_panel_visibility(self):
        if self.s.quality_panel_expanded:
            self.quality_panel.pack(fill="x", pady=(2, 0))
        else:
            self.quality_panel.pack_forget()

    def _schedule_quality_expiry(self, deadline):
        """Redraw at the first expiry even when polling is paused. Never request a probe."""
        if getattr(self, "_visual_hidden", False):
            return
        if not hasattr(self, '_quality_expiry_job'):
            if deadline is None:
                return
            self._quality_expiry_job = None
            self.quality_card.bind('<Destroy>', self._cancel_quality_expiry, add='+')
        if self._quality_expiry_job is not None:
            if deadline is not None and self._quality_expiry_at <= deadline:
                return
            self._cancel_quality_expiry()
        if deadline is not None and not getattr(self, 'closing', False):
            self._quality_expiry_at = deadline
            delay = max(1, int((deadline - time.monotonic()) * 1000) + 1)
            self._quality_expiry_job = self.quality_card.after(delay, self._expire_quality_display)

    def _cancel_quality_expiry(self, _event=None):
        if self._quality_expiry_job is not None:
            self.quality_card.after_cancel(self._quality_expiry_job)
            self._quality_expiry_job = None

    def _expire_quality_display(self):
        self._quality_expiry_job = None
        if not getattr(self, 'closing', False):
            self.update_route_cards()

    def update_route_cards(self, *, references=None):
        if getattr(self, "direct_note", None) is not None and self.s.probe_panel_expanded:
            self._direct_feedback()
        if not hasattr(self, "route_cards"):
            return
        live_target = self.active_other_target()
        if references is None:
            references = self._catalog_reader()
        mode = self.runtime.get("mode")
        now, tick = time.time(), time.monotonic()
        watch = None if getattr(self, "_watch_degraded", False) else getattr(self, "watch", None)
        expiry = None
        self._home_pools = {}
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
                        delay = ("未连通" if self.independent else "超时") if target in values and values[target] is None else metric(values.get(target))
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
            branch = nested_node(self.data, target, self.s)
            delay_key = target if group_type in AUTO_GROUP_TYPES else branch or self.data[target].get("now")
            delay_value = values.get(delay_key)
            delay = ("未连通" if self.independent else "超时") if delay_key in values and delay_value is None else metric(delay_value)
            if delay_key in values and delay_key not in getattr(values, 'own', values):
                delay = "参考 " + delay
            elif references and group_type == "selector" and delay_key not in values:
                hint = references(target, delay_key)
                if hint:
                    delay = "参考 " + metric(hint)
            if slot != "other" and (
                    group_type != "selector" or resolve_terminal(target, self.data) != (delay_key, "node")
                    or (not branch and not direct_member(self.data, target, delay_key))):
                card.set_state(status="请选代理节点" if group_type == "selector" else "请绑定选择组",
                               status_color="#db4444", node=display_node or target,
                               delay="—", badges=("探测已暂停",), selected=self.s.group == target)
                continue
            sample = current_sample(self.data, self.s, result)
            failed_exit = sample is not None and sample[1] is None
            trail = matching_trail(watch, getattr(self, "quality_signature", None), slot,
                                   self.data, target, policy)
            point = trail.latest if trail else None
            remaining = point.remaining(policy, now, tick) if point else None
            expired = remaining is not None and remaining < 0
            if remaining is not None and not expired:
                expiry = tick + remaining if expiry is None else min(expiry, tick + remaining)
            assessment = point is not None and point is trail.assessment and not expired
            if expired:
                delay, failed_exit = "待复测", False
            elif assessment:
                failed_exit = point.value is None
                delay = "评估未连通" if failed_exit else f"评估 {metric(point.value)}"
            if group_type in AUTO_GROUP_TYPES:
                labels = {
                    "urltest": ("自动测速", "FlClash 自动测速"),
                    "fallback": ("故障转移", "FlClash 故障转移"),
                    "loadbalance": ("负载均衡", "FlClash 负载均衡"),
                }
                status, badge = labels[group_type]
                card.set_state(
                    status="测速未通过" if failed_exit else status,
                    status_color="#db4444" if failed_exit else "gray" if expired else "#219b67",
                    node=display_node or target,
                    delay=delay if monitored else "—",
                    badges=(badge, "锁定不适用" if policy["pinned_node"] else "监控中" if monitored else "仅手动测速"),
                    selected=self.s.group == target,
                )
                continue
            if policy["pinned_node"]:
                if effective != policy["pinned_node"]:
                    status, color = "外部变更", "#db4444"
                else:
                    status, color = "节点锁定", "#deab22"
            elif policy["monitor_enabled"]:
                status = "监控中"
                color = "gray" if expired or assessment else latency_color(values, effective, policy["threshold"])
            else:
                status, color = "手动", "gray"
            badges = []
            if policy["monitor_enabled"]:
                if policy["auto_switch_enabled"] and (self.s.paused or policy["pinned_node"]):
                    badges.append("自动暂停")
                else:
                    badges.append(("同机备用" if policy.get("ssh_pair") else "自动切换")
                                  if policy["auto_switch_enabled"] else "仅测速")
            else:
                badges.append("仅手动测速")
            if result and result.error:
                issue = getattr(result, "issue", "")
                status, color = {
                    "loading": ("节点未载入", "#deab22"),
                    "changed": ("节点已变化", "#deab22"),
                    "incomplete": ("测速未完成", "#deab22"),
                    "limited": ("控制器限流", "#deab22"),
                    "auth": ("连接未授权", "#db4444"),
                }.get(issue, ("巡检异常", "#db4444"))
                badges.append("等待重试" if issue in ("limited", "incomplete") else "查看日志")
            elif getattr(self, "route_evidence", {}).get(slot) and self.route_evidence[slot].level != "ok":
                status, color = "规则待核验", "#deab22"
                badges = ["仅测速" if monitored else "仅手动测速", "请自查"]
            elif not mode or (mode == "rule" and getattr(self, "live_rules", None) is None):
                status, color = "路由待确认", "#deab22"
                badges = ["仅测速" if monitored else "仅手动测速"]
            elif failed_exit and not (policy["pinned_node"] and effective != policy["pinned_node"]):
                status, color = "测速未通过", "#db4444"
            elif assessment and not policy["pinned_node"]:
                status, color = "评估有响应", "gray"
            if group_type == "selector":
                state = (nested_candidate_pool(self.data, target, policy, self.s).state if branch
                         else pool_state(self.data, target, policy))
                self._home_pools[slot] = state
                if state == "outside":
                    badges.append("不在候选内")
                elif state == "unavailable":
                    badges.append("地区无节点")
                elif state == "empty" and policy["auto_switch_enabled"]:
                    badges.append("未选地区")
            if policy["pinned_node"]:
                badges.append("已锁定")
                if effective != policy["pinned_node"]:
                    badges.append("自动控制暂停")
            if policy.get("source_priority") and status in ("监控中", "手动", "节点锁定"):
                from priority_feedback import status as priority_status
                source = priority_status(self, target)
                if source:
                    badges.insert(0, "首选来源" if source.using_preferred else "正在用备用")
            card.set_state(
                status=status, status_color=color,
                node=display_node or target, delay=delay,
                badges=badges, selected=self.s.group == target,
            )
        if hasattr(self, "_switch_views"):
            self._session_revision()
            self._switch_views.replay(self._switch_views._routes)
        if not hasattr(self, "quality_card"):
            return
        self._schedule_quality_expiry(expiry)
        if hasattr(self, "watch"):
            recent = self.watch.trails
            now = time.time()
            for key, tile in self.route_cards.items():
                usable = (not self.connection_stale and not getattr(self, "_watch_degraded", False)
                          and mode not in ("direct", "global")
                          and key not in self.route_conflicts and tile._status not in (
                              "待应用", "未加载", "探测暂停", "等待测速", "未选择", "巡检异常", "规则待核验",
                              "节点未载入", "节点已变化", "测速未完成", "控制器限流", "连接未授权"))
                tile.set_series(recent_series(recent.get(key), now) if usable else None)
            self._refresh_observation()
            self._refresh_home()
        summary = self.quality_summary()
        evaluating = self.busy and self.last_launch_kind == "quality"
        score = summary["score"]
        color = "gray" if score is None else (
            "#219b67" if score >= 70 else ("#deab22" if score >= 55 else "#db4444")
        )
        caption = "满 3 个样本后初评"
        if score is not None:
            if summary.get("recheck"):
                caption = f"历史均分 {score} · {summary['recheck']} 项待复测"
                if score >= 70:
                    color = "#deab22"
            else:
                caption = f"历史均分 {score} · {summary['grade']} 级 · {summary['label']}"
        self.quality_card.set_state(
            status="评估中" if evaluating else ("质量总评" if score is not None else "样本收集中"),
            status_color=color,
            node=caption,
            delay=f"已评 {summary['count']}/{summary['total']} 项",
            badges=("只读评分", "点击展开" if not self.s.quality_panel_expanded else "点击收起"),
            selected=self.s.quality_panel_expanded,
        )
        progress = self.quality_progress
        last = self.quality_last_full_scan.strftime("%H:%M:%S") if self.quality_last_full_scan else "尚未完成"
        latest = self._quality_scan.summary() if hasattr(self, "_quality_scan") else ""
        deferred_count = getattr(self, "_quality_deferred_count", 0)
        deferred = (f"长期未连通 {deferred_count} 项已延后，点「评估节点」可立即全测。\n"
                    if deferred_count else "")
        self.quality_detail_var.set(
            (f"本轮可达 · {latest}\n" if latest else "")
            + deferred
            + "满 3 次初评，满 5 次正式评分。后台只评估开启监控的组。Claude、Muse 不参与批量测速。\n"
            f"本轮进度 {progress.get('completed', 0)}/{progress.get('total', 0)} 批 · "
            f"跳过 {self.quality_skip_count} 项 · 最近完成 {last} · 评分不触发切换。"
            + self._quality_explanation()
        )

    def _show_strict_route(self, status):
        self._strict_route = status
        self.protection.render()

    def _unconfirmed_runtime(self, reason, status):
        # A timed-out write might have succeeded. The old state is no
        # longer evidence that a line or a network setting is still active.
        self._home_failed_runtime = True
        self._home_proxy = None
        self._home_runtime_read = 0.
        self._runtime_read_scope = None
        self.runtime, self.live_rules, self.live_other_target = {}, None, ""
        self._invalidate_evidence(reason)
        self.runtime_mode_seg.set("")
        self.tun.set(False)
        self.runtime_tun_sw.set_enabled(False)
        self._show_strict_route(strict_route_state({}))
        self.runtime_status_var.set(status)
        self.update_live_route_conflicts()
        self.update_route_cards()
        self._refresh_mode_desc()

    def _runtime_fresh_for_settings(self, now):
        # Only coalesce back-to-back visits to the same controller. A
        # requested recheck, failed read, profile change or manual refresh
        # must still take the normal path.
        return (self._home_runtime_read > 0 and 0 <= now - self._home_runtime_read < 3
                and self.runtime_next_due > now and bool(self.runtime)
                and not self.connection_stale and not self._home_failed_runtime
                and not getattr(self, "_profile_confirming", False)
                and getattr(self, "_runtime_read_scope", None) ==
                (self.generation, self.runtime_revision, self.quality_signature, self._quality_session()))

    def apply_runtime(self, data, proxy, *, strict=None):
        self.runtime = {**data, "mode": core_mode(data)} if isinstance(data, dict) else {}
        self._home_runtime_read = time.monotonic()
        self._runtime_read_scope = (self.generation, self.runtime_revision,
                                    self.quality_signature, self._quality_session())
        self._home_proxy = proxy.get("enabled")
        self._home_pac = bool(proxy.get("pac"))
        self._home_failed_runtime = False
        mode = self.runtime.get("mode", "")
        if mode in CORE_MODES:
            self.runtime_mode_seg.set(mode)
        else:
            self.runtime_mode_seg.set("")
        tun_on = self._current_tun()
        self.tun.set(tun_on is True)
        self.runtime_tun_sw.set_enabled(tun_on is not None)
        self._show_strict_route(strict if isinstance(strict, StrictRoute) else strict_route_state(self.runtime))
        port = (self.runtime.get("mixed-port") or self.runtime.get("port")
                or self.runtime.get("socks-port") or "—")
        enabled = proxy.get("enabled")
        proxy_text = "未知" if enabled is None else ("启用" if enabled else "禁用")
        if proxy.get("pac"):
            proxy_text = "PAC 自动配置" + (" + 手动代理" if enabled else "")
        server = proxy.get("server") or ""
        if not enabled:
            server = "点击底栏「系统代理」管理" if enabled is False else "请重新检测"
        elif not re.fullmatch(r"(?:127\.0\.0\.1|localhost):\d{1,5}", server, re.I):
            server = "地址已隐藏"
        mode_text = CORE_MODE_LABELS.get(mode, mode or "未知")
        tun_text = {True: "开启", False: "关闭", None: "未知"}[tun_on]
        self.runtime_status_var.set(
            f"核心模式：{mode_text}  ·  TUN：{tun_text}  ·  混合端口：{port}\n"
            f"Windows 系统代理 · {proxy_text}（{server}）"
            + ("\n独立 TUN 需管理员权限。点击开关可申请本次授权。" if self.independent
               and tun_on is False and getattr(self,'_requires_tun_admin',False) else "")
        )

    def refresh_runtime(self, manual=False):
        if (self.runtime_loading or not self.s.api or self.runtime_busy or self.config_read_failed
                or self.override_cancel is not None):
            if manual:
                self.display("暂时无法刷新，请重新读取配置或等待当前任务结束。", "#deab22")
            return
        job = self._runtime_job = (object(), self._quality_session())
        self.runtime_loading = True
        self.runtime_next_due = time.monotonic() + 30
        if manual:
            self.display("正在读取本机内核运行状态…" if self.independent else "正在读取 FlClash 运行状态…", "gray")
        s = self.s
        generation = self.generation
        revision = self.runtime_revision
        signature = self.quality_signature

        def worker():
            try:
                api = Controller(s)
                data = api.configs()
                strict = read_strict_route(api, data)
                rules = None
                if core_mode(data) == "rule":
                    try:
                        rules = api.rules()
                    except (OSError, ValueError, KeyError, TypeError):
                        pass
                self.events.put(("runtime_loaded", generation, revision, manual, data,
                                 read_windows_proxy_state(), rules, "", None, signature, strict, job))
            except Exception as exc:
                error = str(exc).strip() or type(exc).__name__
                if s.secret:
                    error = error.replace(s.secret, "•••")
                self.events.put(("runtime_loaded", generation, revision, manual, None, None, None,
                                 error, None, signature, None, job))

        if not start_worker(worker):
            self.events.put(("runtime_loaded", generation, revision, manual, None, None, None,
                             WORKER_UNAVAILABLE, None, signature, None, job))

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

    def set_strict_tun(self):
        target = bool(self.strict_tun.get())
        status = self._strict_route
        # A click is a request. The switch always shows the last confirmed state.
        self.strict_tun.set(status.value is True)
        if not status.adjustable or self._home_failed_runtime or self.connection_stale:
            self.display("请先刷新状态，确认 TUN 和自动路由已开启。", "#deab22")
        elif status.value is not target:
            self._request_runtime_change("strict", target)

    def _request_runtime_change(self, kind, target):
        if not self.runtime or self.config_read_failed or self._home_failed_runtime or self.connection_stale:
            self.display("请先刷新 FlClash 运行状态，再更改网络设置。", "#deab22")
            return
        if (self.runtime_busy or self.override_cancel is not None or self.egress_busy
                or self.diagnostic_busy or self.diagnostic_repairing or self.diagnostic_waiting
                or (self.busy and self.last_launch_kind in ("manual", "auto_bind"))):
            self.display("网络操作尚未完成，请稍后重试。", "#deab22")
            return
        strict_before = self._strict_route
        change = None
        if kind in ("strict", "protection"):
            if (self.protection.checking or self._repair_draft() or self.closing or self.updating or self._recovery_confirming):
                self.display("请先确认已保存的输入和连接状态，等待当前任务完成后再试。", "#deab22")
                return
            if kind == "strict" and strict_before.adjustable and type(target) is bool and strict_before.value is not target:
                change = strict_change(strict_before)
            elif kind == "protection" and isinstance(target, StrictChange) and target.before == strict_before:
                if (target.restoring and self.protection.undo is target) or (
                        strict_before.can_prepare and not target.restoring):
                    change = target
            if not change:
                self.display("请刷新状态后再修改严格路由。", "#deab22")
                return
            label, caution = change.title, change.confirmation()
        elif kind == "tun":
            label = "开启 TUN" if target else "关闭 TUN"
            caution = "此操作会改变整机网络接管范围，网络可能短暂中断。"
            if target:
                if self.independent and self.backend.lease.path.exists():
                    caution += ("高级模式会保留当前系统代理，两种接管会同时开启。"
                                if getattr(self,"advanced_capture",False) else
                                "将先还原本软件的系统代理，切换期间应用可能直连。")
                caution += "将沿用已有的自动路由和严格路由设置。"
                if (self.runtime.get("tun") or {}).get("strict-route") is True:
                    caution += "当前已保存严格路由开启值，可能限制普通 DNS 查询并影响虚拟机联网。"
            caution += "\n\n"
        else:
            label = f"切换到{CORE_MODE_LABELS[target]}模式"
            caution = {"direct": "独立分流会暂停，应用请求可能直接使用本机网络。",
                       "global": "独立分流会暂停，所有流量受全局出口影响。"}.get(target, "")
        connection = (self.s.api, self.s.secret, self.runtime_revision, self.runtime.get("mode"), self._current_tun())
        capture_report = self.diagnostic_report if change and change.capture_only and not change.restoring else None
        if change and change.capture_only and not change.restoring and change != self._network_offer():
            self.display("接管状态已变化，请重新自查。", "#deab22")
            return
        revision_before = self._repair_state() if change else None
        self.runtime_busy = True
        if change:
            self.protection.render()
        prompt = caution if change else f"{caution}确认{label}？"
        if caution and not messagebox.askyesno(label, prompt, parent=self.root, default="no"):
            self.runtime_busy = False
            if change:
                self.protection.render()
            self.display("已取消，未更改网络。", "gray")
            return
        if (connection != (self.s.api, self.s.secret, self.runtime_revision,
                           self.runtime.get("mode"), self._current_tun()) or self.closing
                or self._home_failed_runtime or self.connection_stale or self.config_read_failed
                or (change and (self._strict_route != strict_before or self._repair_draft()
                                or self._repair_state() != revision_before
                                or (capture_report and (self.diagnostic_report is not capture_report
                                                        or self._network_offer() != change))
                                or (change.restoring and self.protection.undo is not change)))):
            self.runtime_busy = False
            if change:
                self.protection.render()
            self.display("确认期间连接或运行状态发生变化，请刷新后重试。", "#deab22")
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
                    if change:
                        if capture_report:
                            require_current_evidence(api, s, capture_report.evidence)
                            if read_windows_proxy_state().get("enabled") is not False:
                                raise ValueError("确认期间运行配置发生变化，已停止修改。")
                        if kind == "strict":
                            data, strict = api.set_strict_route(target, strict_before, cancelled=token.is_set)
                        else:
                            data, strict = api.apply_protection(change, cancelled=token.is_set)
                        if not change.confirmed(strict):
                            raise ValueError("未能确认保护设置。请重新检测。")
                        message = "运行设置已核对 · " + "，".join(change.changes)
                    else:
                        if kind == "tun" and strict_before.guard:
                            current = read_strict_route(api, api.configs())
                            if current != strict_before or token.is_set():
                                raise ValueError("确认期间网卡设置发生变化，未修改。请重新核对。")
                        data = api.set_tun(target) if kind == "tun" else api.set_mode(target)
                        strict = read_strict_route(api, data)
                        message = f"已{label}并确认"
                self.events.put(("runtime_changed", generation, revision, data, message, "", strict, change))
            except Exception as exc:
                detail = protection_error(exc) if change else redact_text(exc, s.secret)
                state = getattr(exc, 'health_state', getattr(exc.__cause__, 'health_state', 'unknown'))
                self.events.put(("runtime_changed", generation, revision, None, "", detail, None, change, state))

        if not start_worker(worker):
            self.events.put(("runtime_changed", generation, revision, None, "", WORKER_UNAVAILABLE,
                             None, change, "unknown"))

    def apply_classic_resident_marker(self, plan):
        """Cancel residency without changing the running combination or stopping FlClash."""
        if self.independent or not plan.resident:
            return

        def eligible():
            return self._action_state("resident", blocked=(
                self.config_read_failed or self.override_cancel is not None or self.runtime_busy
                or self.updating or self.app_routes.writing or self._binding_in_progress()
                or self.busy and self.last_launch_kind == "manual"),
                reason="请等待其他操作完成，再核对常驻设置。", recovery="sources")

        state = eligible()
        if not state.enabled:
            self.display(state.reason, "#deab22")
            return
        intent = self._new_action("resident")
        if not messagebox.askyesno("取消常驻并保留当前组合",
                                   "当前主配置的节点组合不变，无需重启 FlClash。\n\n" + plan.resident.note,
                                   parent=self.root, default="no"):
            return
        if not self._action_current(intent) or not eligible().enabled:
            self.display("确认期间状态已变化，请重新核对。", "#deab22")
            return
        cancel = _begin_client_change(self)
        op = self._override_action = self._new_action("resident")
        self._start_feedback(op, self.source_hub.multisub_apply)
        self._client_progress = "正在核对常驻标记与当前组合…"
        settings = self.s

        def worker():
            from resident_sources import CommitConflict
            from classic_multisub import cancel_resident_marker
            try:
                with self.switch_lock:
                    cancel_resident_marker(find_root(), plan, override_script_text(settings),
                                           valid=lambda: not cancel.is_set() and self._selection_authorized())
            except CommitConflict:
                result = "review"
            except Exception:
                result = "error"
            else:
                result = "confirmed"
            self.events.put(_JobEvent(op, "resident_result", result))

        if not start_worker(worker):
            self._handle_event(_JobEvent(op, "resident_result", "error"))

    def _override_receipt(self, op, event):
        if event[0] == "override_stage":
            self._override_stages.append(event[1])
            self._toast("override", " · ".join(self._override_stages), "info", op)
            return
        if event[0] == "resident_result":
            ok = event[1] == "confirmed"
            text = ("已取消常驻，当前组合保持不变" if ok else
                    "提交结果待核对，已保留现场" if event[1] == "review" else "常驻设置未确认，请刷新后核对")
            self._end_feedback(op, "已取消常驻" if ok else "待核对", error=not ok)
            self._toast("resident", text, "success" if ok else "warn", op)
            self.display(text, "#219b67" if ok else "#deab22")
            self._end_client_change()
            self._subscription_due = 0.
            self.source_hub._scan_key = None
            self.source_hub.refresh()
        else:
            stages = self._override_stages
            complete = event[0] == "client_ready" or event[0] == "override_done" and event[1] is not None
            pending = isinstance(event[-1], _OverrideState) and bool(event[-1].warning)
            if complete and not pending:
                self._end_feedback(op, "已核对")
                self.setup_button.flash_confirm(op.operation_id, "已核对")
                self._toast("override", " · ".join(stages) or "控制器已连接", "success", op)
            else:
                self._end_feedback(op, "待核对", error=True)
                self.setup_button.flash_error(op.operation_id, "待核对")
                self._toast("override", " · ".join(stages) or "覆写未确认",
                            "warn" if stages else "error", op,
                            detail="提供器仍需核对" if pending else "请核对当前配置和连接状态。")
        self._override_action = None

    def apply_classic_multisub(self, plan):
        self.configure_override(multisub=plan)

    def _end_client_change(self):
        self.override_cancel = None
        self._client_progress = ""
        self.setup_button.configure(text="应用六路分流")
        self.restore_button.configure(state="normal")
        if hasattr(self, "restart_client_btn"):
            self.restart_client_btn.configure(text="重启并重连", state="normal")

    def restart_client(self):
        """Manual recovery shares the lifecycle but never installs the six-route override."""
        if self.independent:
            return
        if self.override_cancel is not None:
            self.override_cancel.set()
            self.display("正在结束等待。已经退出的 FlClash 会重新打开。", "gray")
            return

        def blocked():
            return (self.closing or self.config_read_failed or self.dirty or self.runtime_busy
                    or self.diagnostic_busy or self.diagnostic_repairing or self.egress_busy
                    or self.updating or self._binding_in_progress()
                    or (self.busy and self.last_launch_kind == "manual")
                    or getattr(getattr(self, "app_routes", None), "writing", False))

        if blocked():
            self.display("请先保存连接设置或等待当前操作完成，再重启 FlClash。", "#deab22")
            return
        old, known = self.s, _probe_profile(self)
        if not messagebox.askyesno(
            "重启并重连 FlClash",
            "将正常退出并重新打开本机 FlClash，启动代理后重新读取订阅、策略组和节点。"
            "网络会短暂中断。保留当前分流和监控设置，继续吗？", parent=self.root, default="no"
        ):
            return
        if (blocked() or self.override_cancel is not None or self.s != old or _probe_profile(self) != known):
            self.display("确认期间订阅或设置已变化，未重启。", "#deab22")
            return
        cancel = _begin_client_change(self)
        self.setup_button.configure(text="取消等待")
        self.restore_button.configure(state="disabled")
        self.restart_client_btn.configure(text="取消等待")
        self._client_progress = "正在检查本机 FlClash…"
        self.display(self._client_progress, "gray")

        def progress(message):
            self.events.put(("override_progress", message))

        def worker():
            stopped = started = False
            client = None
            try:
                root, exe = find_root(), find_executable()
                if not exe:
                    raise SetupError("未找到 FlClash 安装位置，未关闭客户端。请检查本机安装或注册路径。")
                profile = current_profile_id(root)
                if known is not None and profile != known:
                    raise SetupError("主订阅已变化，未重启。请等待节点同步后再试。")
                with self.switch_lock:
                    if cancel.is_set():
                        raise InterruptedError
                stopped = stop_flclash(exe, cancel, progress)
                if cancel.is_set():
                    raise InterruptedError
                progress("正在启动 FlClash 并重新连接…")
                client = start_flclash(exe)
                started = True
                result = wait_reconnect(root, profile, client, cancel, progress)
                outcome = ("client_ready", result, "FlClash 已重连，正在刷新节点和巡检。", False)
            except InterruptedError:
                outcome = ("client_cancelled", "已停止等待，正在重新读取 FlClash 状态。", stopped or started)
            except ClientExited as exc:
                stopped = True
                outcome = ("client_failed", str(exc), True)
            except SetupError as exc:
                outcome = ("client_failed", str(exc), stopped or started)
            except Exception:
                outcome = ("client_failed", "未确认 FlClash 连接。请检查本机安装位置和权限。", stopped or started)
            if stopped and (not started or outcome[0] == "client_cancelled"):
                note = _recover_client(exe, root, profile, progress, client)
                if note:
                    outcome = ("client_failed", outcome[1] + note, True)
            self.events.put(outcome)

        if not start_worker(worker):
            self._end_client_change()
            self.display(WORKER_UNAVAILABLE, "#deab22")

    def _client_ready(self, result, note, restored):
        """Refresh only runtime state. Restoring an original profile must not infer new bindings."""
        api, secret, data = result
        changes = {"api": api, "secret": secret}
        if restored:
            changes.update(domestic_rules_verified=False, applied_domestic_domains=())
        if not self.save(**changes):
            self._reset_connection()
            self.display("FlClash 已启动，但连接信息未保存。请检查设置后重新连接。", "#deab22")
            return
        self._loading_form = True
        try:
            self.fields["api"].set(api)
            self.fields["secret"].set(secret)
            self._conceal_secret()
        finally:
            self._loading_form = False
        self._reset_connection()
        self._hydration = HydrationGuard()
        self._selection_memory_ready = False
        self._reload_until = time.monotonic() + 30
        self.apply_node_snapshot(data)
        self._selection_memory_ready = CONFIG.exists()
        self.runtime_next_due = self.next_node_sync = 0
        self._profile_confirming = self._selection_memory_ready
        self._set_rail_state("正在同步策略组", "muted")
        self.summary.set("已连接 FlClash · 正在读取最新分流")
        self.refresh_runtime()
        self.display(note, "#219b67")
        self.record("FlClash", note, normal=True)

    def configure_override(self, restore=False, confirmed=False, *, repair_evidence=None, apps=None, multisub=None,
                           restore_preview=None):
        if restore_preview is not None and (not restore or not restore_preview.managed):
            return
        if multisub is not None and (restore or repair_evidence is not None or apps is not None):
            return
        if apps is not None and (restore or confirmed or repair_evidence is not None or self.override_cancel is not None):
            return
        if self.override_cancel is not None:
            if restore or multisub is not None or repair_evidence is not None:
                self.display("FlClash 正在重连，请等待本次操作完成。", "gray")
                return
            self.override_cancel.set()
            return
        decision = self._action_state("routing", target="restore" if restore else "apply",
                                      blocked=self.config_read_failed, reason="设置未能读取。", recovery="settings")
        if not decision.enabled:
            self.display("监控设置读取失败，请先点「重新读取配置」。", "#db4444")
            return
        if (self.updating or self.runtime_busy or self.egress_busy or self.diagnostic_busy
                or self._binding_in_progress() or (self.busy and self.last_launch_kind == "manual")):
            self.display("正在处理其他操作，请稍后再配置六路分流。", "gray")
            return
        expected = repair_evidence
        if expected is not None and (not expected or not self.diagnostic_report
                                     or expected != self.diagnostic_report.evidence):
            self.display("缺少本次修复的自查依据，请重新自查。", "#deab22")
            return
        migration = self.diagnostic_report.legacy_upgrade if expected else ""
        plan = diagnostic_repair_plan(self.diagnostic_report) if expected else None
        if expected and (not plan or plan.kind not in ("override", "minimax") or restore):
            self.display("修复依据已失效，请重新自查。", "#deab22")
            return
        add_minimax = bool(plan and plan.kind == "minimax")
        changes = {k: var.get().strip() for k, var in self.fields.items()}
        if not restore:
            changes.update(self._route_domain_updates())
        if expected and self._repair_draft():
            self.display("存在未保存的连接或域名修改，请先保存后重新自查。", "#deab22")
            return
        try:
            # A repair never commits a form or an unrelated preference.
            candidate = self.s if expected else validated(replace(self.s, **changes))
            if add_minimax:
                candidate = validated(with_minimax_rule(candidate))
            if (not restore and self.data and not self.connection_stale
                    and (candidate.api, candidate.secret) == (self.s.api, self.s.secret)):
                require_other_group(candidate, self.data)
            script = "" if restore else override_script_text(validate_route_domains(candidate))
        except (ValueError, TypeError, OSError) as exc:
            self.display(f"未应用分流，FlClash 保持运行。{exc}", "#db4444")
            return
        original = self.s
        # A user can switch profiles in the other client while the confirmation
        # dialog is open. Do not close that client for an outdated preview.
        observed = _probe_profile(self)
        expected_id = observed if type(observed) is int else None
        revision = getattr(multisub, "revision", ())
        if isinstance(revision, tuple) and revision:
            requested_id = getattr(revision[0], "identity", None)
            if type(requested_id) is int:
                if expected_id is not None and expected_id != requested_id:
                    self.display("当前主订阅与勾选页面不一致，请刷新后重新确认。", "#deab22")
                    return
                expected_id = requested_id
        restore_identity = None
        if restore and restore_preview is None:
            known = _probe_profile(self)
            restore_identity = known if type(known) is int else None
            shown = getattr(getattr(self, "source_hub", None), "multisub_state", None)
            if (isinstance(shown, ClassicMultiSubState) and shown.managed
                    and restore_identity in (None, shown.current_profile_id)):
                restore_preview = shown
        action = "恢复原规则" if restore else "应用六路分流"
        note = ("仅还原本程序保存后未被更改的启动选点，后续手动选择会保留。"
                "本订阅的应用分流也将停用，保留已保存的应用列表。" if restore else
                "只把四个专用组已确认的池内选点记入本订阅。重启后会核对已选地区，"
                "符合条件的组即使关闭日常换点也会尝试回到所选地区。")
        if restore:
            target = f"「{restore_preview.current.name}」" if restore_preview is not None else "当前主配置"
            note = (f"只还原{target}的覆写，移除本程序在该配置添加的挂载。其他主配置不变。"
                    "要在各主配置取消常驻，请在「常驻订阅」取消勾选，再点「应用多订阅到 FlClash」。\n\n" + note)
        if multisub is not None:
            action = getattr(multisub, "action_title", "应用多订阅到 FlClash")
            note = "\n\n".join(filter(None, (getattr(multisub, "confirm_note", ""), note)))
            change = getattr(multisub, "resident", None)
            if change:
                active = change.catalog.recipients[0]
                mounted = set(active.pins) | set(active.local)
                removed = mounted.intersection(change.catalog.pins).difference(change.pins, change.local,
                                                                                (active.profile,))
                labels = "、".join(p.name for p in change.profiles if p.identity in removed)
                if labels:
                    note += f"\n本次取消常驻后，当前主配置将移除附加订阅「{labels}」。"
                note += "\n「还原原覆写」只影响当前主配置，不会取消其他主配置的常驻设置。"
        if apps is not None:
            action = "启用当前订阅的应用分流"
            mode = ("并为 FlClash 开启按需进程识别（所有订阅共用）"
                    if apps.before.process_mode == "off" else "，保留现有进程识别设置")
            note = (f"将应用六路分流{mode}。本订阅将启用 {len(apps.after.rules)} 条应用规则。"
                    "今后在这里换通道不需要重启。\n\n" + note)
        if not confirmed and not messagebox.askyesno(
            action, f"{note}\n\n将正常退出 FlClash，保存后自动重启、启动代理并恢复监控。网络会短暂中断。确认继续？",
            parent=self.root, default="no"
        ):
            return
        # Tk continues to dispatch timers and controller replies inside a native dialog.
        if restore_identity is not None and restore_identity != _probe_profile(self):
            self.display("确认期间已切换主订阅，未还原。请刷新后再次核对。", "#deab22")
            return
        if expected_id is not None and _probe_profile(self) not in (observed, expected_id):
            self.display("确认期间主订阅已变化，未退出 FlClash。请刷新后重新核对。", "#deab22")
            return
        if restore_preview is not None:
            latest = self.source_hub.multisub_state
            if (not latest or not latest.managed or latest.current != restore_preview.current
                    or latest.script_revision != restore_preview.script_revision):
                self.display("确认期间主配置或覆写已变化，未还原。请刷新后重新核对。", "#deab22")
                return
        current = {k: var.get().strip() for k, var in self.fields.items()}
        if not restore:
            current.update(self._route_domain_updates())
        if (current != changes or self.s != original or self.closing or self._binding_in_progress()
                or self.runtime_busy or self.egress_busy or self.updating or self.diagnostic_busy
                or self.override_cancel is not None or (self.busy and self.last_launch_kind == "manual")):
            self.display("确认期间设置或任务发生变化，未修改分流。请重新核对。", "#deab22")
            return
        if not expected:
            if not self.save(**changes):
                return
            self.dirty = False
            if self.form_timer:
                self.root.after_cancel(self.form_timer)
                self.form_timer = None
        self._refresh_domestic_probe_vars()
        settings = candidate if expected else self.s
        self._pending_minimax = self.s.domestic_domains if add_minimax else None
        self.pending_applied_domestic_domains = () if restore else settings.domestic_domains
        self.pending_domestic_rules_verified = not restore
        seed_groups = set(settings.known_bindings.values()).difference(getattr(self.data, "unverified", ()))
        if self._startup_regions:
            seed_groups.difference_update(self._startup_regions.memory_blocked)
        cancel = _begin_client_change(self)
        op = self._override_action = self._new_action("restore" if restore else "routing")
        self._override_stages = []
        # Keep the setup button available for cancellation during the wait.
        source_button = getattr(getattr(self, "source_hub", None), "multisub_apply", None)
        self._start_feedback(op, self.restore_button if restore else source_button if multisub else None)
        self.setup_button.configure(text="取消等待")
        self.restore_button.configure(state="disabled")
        if hasattr(self, "restart_client_btn"):
            self.restart_client_btn.configure(state="disabled")
        self._client_progress = "正在核对主订阅和配置，随后会自动重启 FlClash…"
        self.display(self._client_progress, "gray")

        def progress(message):
            self.events.put(_JobEvent(op, "override_progress", message))

        def worker():
            exe = client = None
            stopped = started = written = False
            outcome = ("override_error", "分流设置未完成，请重新自查。")
            try:
                root = find_root()
                preview = {"restore_preview": restore_preview} if restore_preview is not None else {}
                profile = check_current_profile(root, restore=restore, managed_only=bool(expected), **preview)
                if restore_identity is not None and profile[0] != restore_identity:
                    raise SetupError("FlClash 已切换主订阅，未执行还原。请刷新后再次核对。")
                if expected_id is not None and profile[0] != expected_id:
                    raise SetupError("FlClash 已切换主订阅，未退出客户端或更改配置。请刷新后重新确认。")
                if getattr(multisub, "resident", None):
                    from resident_sources import preflight
                    preflight(root, multisub, profile[0])
                if apps is not None:
                    apps.preflight(root)
                if expected:
                    try:
                        require_current_evidence(Controller(settings), settings, expected)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise SetupError("无法再次确认自查时的规则和节点，未执行修复。请重新自查。") from exc
                if cancel.is_set():
                    raise InterruptedError
                selections, selection_note = None, ""
                # Drain a previously authorized write for both apply and
                # restore. Never hold this lock while waiting for the client.
                with self.switch_lock:
                    if cancel.is_set():
                        raise InterruptedError
                    if not restore:
                        selections, selection_note = capture_selections(
                            root, settings, profile, controller=Controller, seed_groups=seed_groups)
                if cancel.is_set():
                    raise InterruptedError
                if migration and pending_legacy_upgrade(root, settings) != migration:
                    raise SetupError("旧版覆写或订阅已变化，未重启 FlClash。请重新自查。")
                exe = find_executable()
                if exe:
                    stopped = stop_flclash(exe, cancel, progress)
                else:
                    progress("未找到 FlClash 程序路径，正在检查配置锁…")
                with offline_lock(root, cancel=cancel, wait=4 if stopped else 0):
                    if cancel.is_set():
                        raise InterruptedError
                    progress("正在恢复原有分流规则…" if restore else "正在保存订阅和分流规则…")
                    history_verified = change_override(
                        root, script, restore=restore, expected_profile=profile,
                        managed_only=bool(expected), selections=selections, expected_legacy=migration,
                        **preview,
                        **({"apps": apps} if apps is not None else {}),
                        **({"multisub": multisub} if multisub is not None else {}),
                    )
                    written = True
                    self.events.put(_JobEvent(op, "override_stage", "原覆写已恢复" if restore else "覆写已保存"))
                if exe:
                    progress("配置已保存，正在重新启动 FlClash…")
                    client = start_flclash(exe)
                    started = True
                if restore:
                    suffix = "启动选点备份无法核验，已保留当前订阅选点。" if history_verified is SelectionRestore.UNVERIFIED or history_verified is False else ""
                    if exe:
                        verified = wait_reconnect(root, profile[0], client, cancel, progress)
                        outcome = ("client_ready", verified, "已恢复原规则，FlClash 已重连。" + suffix, True)
                    else:
                        outcome = ("override_done", None, "已恢复原有分流规则，请手动启动 FlClash。" + suffix, True)
                    return
                progress("正在核验六路分流…" if exe else "覆写已写入，请手动打开 FlClash 以完成核验。")
                hydration = None
                hydration_tries = 0
                requested = getattr(multisub, "extra_profile_ids", ())

                def on_connected(address, secret):
                    nonlocal hydration, hydration_tries
                    if cancel.is_set():
                        raise InterruptedError
                    bound = replace(settings, api=address, secret=secret)
                    if client:
                        client.confirm(root, Controller(bound), profile[0], cancel, progress)
                    if not self._hydration:
                        return False
                    with self.switch_lock:
                        result = self._hydration.check(
                            bound, controller=Controller, root=root, profile_id=profile[0],
                            force=(hydration_tries == 0 or (hydration_tries == 5 and requested
                                   and not self._hydration.managed)),
                            valid=lambda: not cancel.is_set())
                    hydration_tries += 1
                    if result is not None:
                        hydration = result
                        if result.summary():
                            progress(result.summary())
                    # During a provider cooldown check() may intentionally return
                    # None. An already working primary is not proof of attachment.
                    if (requested and hydration_tries < 7 and not getattr(hydration, "blocked", ())
                            and mount_warning(requested, hydration)):
                        raise SetupError("主订阅已连接，正在等待附加订阅载入…")
                    return bool(result and result.hydrated)

                verified = wait_verify(
                    root, cancel, progress, bindings=settings.route_bindings, settings=settings,
                    on_connected=on_connected if client or (multisub is not None and self._hydration) else None,
                    **({"wake": lambda: client.wake(root, profile[0], cancel, progress)} if client else {}),
                )
                if cancel.is_set():
                    raise InterruptedError
                progress("正在确认 FlClash 规则模式…")
                controller = Controller(replace(settings, api=verified[0], secret=verified[1]))
                if client:
                    client.confirm(root, controller, profile[0], cancel, progress)
                verify_applied_routes(controller, settings)
                if apps is not None:
                    current_apps = read_state(root)
                    if current_apps.saved != apps.after:
                        raise AppRuleError("此订阅的应用规则未通过核对，请刷新应用分流。")
                    inspect_live(root, controller, current_apps)
                if cancel.is_set():
                    raise InterruptedError
                latest = controller.proxies()
                if client:
                    client.confirm(root, controller, profile[0], cancel, progress)
                require_other_group(settings, latest)
                warning = mount_warning(requested, hydration, latest)
                if requested and not warning and hydration is not None:
                    self.events.put(_JobEvent(op, "override_stage", "提供器已载入"))
                self.events.put(_JobEvent(op, "override_stage", "控制器已连接"))
                summary = selection_feedback(settings, selections, latest)
                note = "\n".join(part for part in (
                    selection_note, summary, hydration.summary() if hydration else "") if part)
                if apps is not None:
                    note += "\n应用分流已核对，后续通道变更只影响新连接，无需重启。"
                outcome = ("override_done", (*verified[:2], latest), note, history_verified,
                           _OverrideState(subscriptions=multisub is not None, warning=warning))
            except InterruptedError:
                message = ("已停止等待，原规则已恢复。请核对连接。" if written and restore else
                           "已停止等待，覆写已写入。请重新核验或还原。" if written else
                           "已取消，本次未写入覆写。")
                outcome = ("override_done", None, message, False)
            except ClientExited as exc:
                stopped = True
                outcome = ("override_error", str(exc))
            except (SetupError, AppRuleError) as exc:
                outcome = ("override_error", str(exc))
            except BlockingIOError:
                outcome = ("override_error", "FlClash 仍占用配置，本次未修改。请核对是否有另一个 FlClash 实例。")
            except (OSError, ValueError, TypeError, KeyError):
                outcome = ("override_error", "无法读取或更新 FlClash 数据，请核对当前订阅和数据目录权限。")
            except Exception:
                outcome = ("override_error", "六路分流设置未完成，请检查版本、订阅和数据权限。")
            finally:
                if stopped and exe and (not started or cancel.is_set()):
                    note = _recover_client(exe, root, profile[0], progress, client)
                    if note:
                        cause = outcome[1] if outcome[0] == "override_error" else ""
                        outcome = ("override_error", cause + note)
                if written and expected:
                    self.events.put(_JobEvent(op, "override_written", expected))
                if outcome[0] == "override_error" and (stopped or written):
                    prefix = ("原规则已恢复，但" if restore else "配置已写入，但") if written else ""
                    outcome = ("override_error", prefix + outcome[1], _OverrideState(True, written and restore))
                elif outcome[0] == "override_done" and outcome[1] is None:
                    outcome += (_OverrideState(stopped or written, written and restore),)
                self.events.put(_JobEvent(op, *outcome))

        if not start_worker(worker):
            self._handle_event(_JobEvent(op, "override_error", WORKER_UNAVAILABLE))

    def copy_override_script(self):
        try:
            text = override_script_text(validate_route_domains(self.s))
        except (OSError, ValueError):
            messagebox.showerror("脚本读取失败", "请检查分流模板与设置后重试。", parent=self.root)
            return
        if not self._copy_text(text, getattr(self, "copy_script_button", None)):
            return
        self.display("已复制脚本。请在 FlClash 新建脚本，并在当前订阅的覆写设置中选中它。", "#219b67")

    def copy_node_name(self, name):
        if self._copy_text(name):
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
        history = getattr(self, "_health_history", None)
        note = " · 摘要未保存" if history is not None and not history.saved else ""
        # Reopening the log should keep the user's exact viewport and pin.
        # Compare record identity: a full deque can roll over to equal text.
        state = (self.log_filter, note)
        entries = tuple(self.logs)
        if (getattr(self, "_log_render_state", None) == state
                and len(entries) == len(self._log_render_entries)
                and all(a is b for a, b in zip(entries, self._log_render_entries))):
            self._log_layout.schedule()
            return
        selection = self.log_table.selection()
        selected = self._log_rows.get(selection[0]) if selection else None
        self.log_table.delete(*self.log_table.get_children())
        self._log_rows.clear()
        shown = 0
        for row, kind in reversed(entries):
            if self.log_filter == "switch" and kind != "switch":
                continue
            if self.log_filter == "error" and kind != "error":
                continue
            when = row[0]
            # Full timestamp remains in the detail pane, clipboard and export.
            if len(when) == 19 and when[4] == "-" and when[10] == " ":
                when = when[5:]
            key = self.log_table.insert("", "end", values=(when, *row[1:]), tags=(kind,))
            self._log_rows[key] = row
            if row is selected:
                self.log_table.selection_set(key)
                self.log_table.focus(key)
            shown += 1
        columns = ["time", "group"]
        for index, field in ((2, "nodes"), (3, "latency")):
            if any(row[index] and row[index] != "—" for row in self._log_rows.values()):
                columns.append(field)
        self.log_table.configure(displaycolumns=(*columns, "reason"))
        self._log_layout.schedule()
        if self.log_table.selection():
            self.log_table.see(self.log_table.selection()[0])
        self._show_log_entry()
        self.log_count_var.set(f"显示 {shown} / 共 {len(entries)} 条" + note)
        self._log_render_state = state
        self._log_render_entries = entries

    def _show_log_entry(self, _event=None):
        selected = self.log_table.selection()
        if selected and not self.latest_log_btn.winfo_manager():
            self.latest_log_btn.pack(fill="x", pady=(6, 0))
        elif not selected:
            self.latest_log_btn.pack_forget()
        row = self._log_rows.get(selected[0]) if selected else next(iter(self._log_rows.values()), None)
        if row:
            when, group, nodes, latency, reason = row
            header = "  ·  ".join(value for value in (when, group, nodes, latency) if value and value != "—")
            text = header + "\n" + reason
        else:
            text = ""
        self.copy_log_btn.configure(state="normal" if text else "disabled")
        if text and text == self._log_text and bool(selected) == getattr(self, "_pinned_log", False):
            return  # Preserve selection and scroll while new events arrive.
        self._log_text = text
        self._pinned_log = bool(selected)
        view = self.log_detail
        view.configure(state="normal")
        view.delete("1.0", "end")
        if text:
            view.insert("end", ("已选" if selected else "最新") + "  ·  " + header + "\n", "heading")
            view.insert("end", reason)
        else:
            view.insert("end", "当前筛选下没有记录。" if self.logs else "暂无记录。连接、测速或切换后可在这里查看详情。", "heading")
        view.configure(state="disabled")
        view.yview_moveto(0)

    def _follow_log(self, _event=None):
        self.log_table.selection_remove(*self.log_table.selection())
        if self._log_rows:
            first = next(iter(self._log_rows))
            self.log_table.focus(first)
            self.log_table.see(first)
        self._show_log_entry()
        self.log_table.focus_set()
        return "break"

    def _copy_log_entry(self):
        if self._log_text and self._copy_text(self._log_text, self.copy_log_btn):
            self.status.set("已复制这条记录。")
            self._status_ink("#219b67")

    def _health_event(self, action, state, batch=None):
        history = getattr(self, "_health_history", None)
        if history is None:
            return
        runtime_read = getattr(self, "_home_runtime_read", 0)
        recent = runtime_read and 0 <= time.monotonic() - runtime_read <= 95
        row = history.append(action, state, self._current_tun() if recent else None,
                             self._home_proxy if recent else None, batch)
        if row:
            self.logs.append(row)
            if self.active_page == 1:
                self._refresh_log_table()

    def record(self, group, reason, switch=None, *, normal=False):
        nodes = delay = "—"
        kind = "normal" if normal else "error"
        if switch:
            nodes = f"{switch.old} → {switch.new}"
            delay = f"{metric(switch.old_delay)} → {metric(switch.new_delay)}"
            kind = "switch"
        row = (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), group or "—", nodes, delay, reason)
        self.logs.append((tuple(redact_text(value, self.s.secret) for value in row), kind))
        if self.active_page == 1:
            self._refresh_log_table()

    def clear_log(self):
        op = self._new_action("clear-log")
        self._start_feedback(op, getattr(self, "clr_btn", None))
        history = getattr(self, "_health_history", None)
        partial = False
        if history is not None:
            try:
                history.clear()
                partial = not history.saved
            except OSError:
                partial = True
        self.logs.clear()
        self._refresh_log_table()
        if partial:
            note = "本次日志已清空，本地摘要未能删除，请重试。"
            self.display(note, "#db4444")
            self._end_feedback(op, "部分清空", error=True)
            self._toast("clear-log", note, "warn", op)
        else:
            self._end_feedback(op, "已清空")
            self._toast("clear-log", "运行日志已清空", "success", op)

    def export_log(self):
        path = filedialog.asksaveasfilename(
            parent=self.root, defaultextension=".txt",
            filetypes=[("文本日志", "*.txt")], initialfile="节点运行日志.txt",
        )
        if path:
            op = self._new_action("export-log")
            self._start_feedback(op, getattr(self, "exp_btn", None))
            try:
                rows = [LOG_HEADERS, *(r for r, _ in self.logs)]
                def field(value):
                    return re.sub(r"[\r\n\t]+", " ", redact_text(value, self.s.secret))

                content = "\n".join("\t".join(map(field, row)) for row in rows)
                write_user_export(path, CONFIG, content.encode("utf-8-sig"))
                self.display(f"已导出 {len(rows) - 1} 条日志。网址和凭据已遮盖，仍包含节点及组名。", "#219b67")
                self._end_feedback(op, "已导出")
                self._toast("export-log", f"已导出 {len(rows)-1} 条日志", "success", op,
                            detail="网址和凭据已遮盖，仍包含节点及组名。")
            except (OSError, ValueError) as exc:
                self._end_feedback(op, "导出失败", error=True)
                self._toast("export-log", "日志导出失败，请检查目标路径和写入权限。", "error", op)
                self.display(f"日志导出失败：{exc}", "#db4444")

    def _route_settings_pending(self):
        if self.independent:
            return self.backend.core is None or bool(self.connection_loss)
        return self.connection_stale or not self.data

    def _policy_summary(self):
        if self._route_settings_pending():
            if self.independent:
                return "请先在「连接与订阅」启动本机代理，再设置各组测速和自动切换。"
            return "尚未同步策略组。请在「连接」中确认 FlClash 已连接，再设置各组测速和自动切换。"
        if self.s.paused:
            return "首页总开关已暂停启动选点和日常换点，定时测速继续。"
        return "启动按已选地区选点。本组自动切换只管平时，总开关可暂停两者。"

    def _refresh_policy_caption(self):
        caption = getattr(self, "_policy_caption", None)
        if caption is not None:
            text = self._policy_summary()
            if caption.cget("text") != text:
                caption.configure(text=text)

    def update_pause_label(self):
        self._refresh_policy_caption()
        label = "恢复各组自动切换" if self.s.paused else "暂停各组自动切换"
        self.pause_button.configure(text="临时暂停 · 恢复" if getattr(self, "_pause_dirty", False) else label)
        self.pause_button.set_variant("danger" if self.s.paused else "tonal")
        if hasattr(self, "_rail_status"):
            self._set_rail_state(*self._rail_status)

    def toggle_pause(self):
        paused = not self.s.paused
        if paused:
            self.cancel.set()
        if not self.save(paused=paused):
            if paused:
                self.invalidate()
                if not self.config_read_failed:
                    # The user's stop request takes effect even on read-only media.
                    self.s = replace(self.s, paused=True)
                    if getattr(self, "_startup_regions", None):
                        self._startup_regions.keep_unchanged(self.s)
                    self._pause_dirty = True
                    if self.diagnostic_report:
                        self._expire_diagnostics("已临时暂停自动切换，请重新自查。")
                    self.update_pause_label()
                    self._refresh_mode_desc()
                    self._refresh_tray_menu()
                    self._show_timing_state()
                    self.update_route_cards()
                    self.display("本次运行已暂停自动切换，写入失败。请检查文件权限，保存成功前重启可能恢复自动切换。", "#db4444")
            elif not self.config_read_failed:
                self.display("恢复失败，仍处于暂停状态。请检查设置文件的写入权限。", "#db4444")
            return
        self.update_route_cards()
        self._show_timing_state()
        self.display("已暂停启动选点和日常自动切换，定时测速继续。" if paused else "已恢复按设置换点，下次启动会核对所选地区。", "#219b67")

    def schedule_save(self, *_):
        if getattr(self, "_loading_form", False):
            return
        self.dirty = True
        self.form_revision += 1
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

    def _retire_pending(self, *, force=False):
        request = getattr(self, "pending", None)
        if not request or (not force and request[2] == self.generation):
            return
        self.pending = None
        kind = request[0]
        label = {"auto_bind": "连接", "measure": "测速", "manual": "选点",
                 "sync": "同步", "refresh": "刷新"}.get(kind, "任务")
        if kind == "auto_bind":
            self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
        self.display(f"设置或订阅已变化，已取消排队{label}。", "#deab22")

    def invalidate(self):
        self._probe_refresh = None
        if self.busy and self.last_launch_kind == "quality":
            self.quality_pending = True
            self.quality_next_due = time.monotonic() + 10
        self.cancel.set()
        self.cancel = threading.Event()
        self._cancel_egress()
        # A new operation never waits on a probe belonging to a cancelled generation.
        self.probe_coordinator = ProbeCoordinator()
        self.generation += 1
        if hasattr(self, "_ui_stamp"):
            self._session_revision()
        self._end_feedback(getattr(self, "_probe_action", None))
        self._retire_quality_limits()
        self._retire_pending()
        self._pending_quota = self._profile_upgrade = None
        # A queued service belongs to that generation. Retire it even if
        # the independent controller goes offline before the worker finishes.
        self._cancel_service_wait()
        self.next_run = 0

    def _start_tray(self):
        self._tray_warning = False
        try:
            self.tray.run_detached()
            self._tray_started = True
        except TRAY_ERRORS:
            self._tray_started = False
            self.status.set("系统托盘暂时不可用，监控器将保留主窗口。")
            self.record("系统托盘", self.status.get())
        return self._tray_started

    def _tray_unavailable(self):
        # A failure in Explorer must not turn a confirmed write into an error.
        if not getattr(self, "_tray_warning", False):
            self._tray_warning = True
            self.record("系统托盘", "托盘更新暂时不可用，请以监控面板为准。")

    def _refresh_tray_menu(self):
        try:
            self.tray.update_menu()
        except TRAY_ERRORS:
            self._tray_unavailable()

    def _notify_tray(self, message, title):
        try:
            self.tray.notify(tray_text(message, 256), tray_text(title, 64))
        except TRAY_ERRORS:
            self._tray_unavailable()

    def _selection_authorized(self):
        """Called from workers at the final write boundary. No Tk calls here."""
        if getattr(self, "config_read_failed", False):
            return False
        rev = getattr(self, "_config_revision", None)
        if rev is None:
            return True
        try:
            return config_revision(CONFIG, force=True) == rev
        except OSError:
            return False

    def _external_config_conflict(self, reason="其他程序已更改监控设置"):
        if self.config_read_failed:
            return
        self.config_read_failed = True
        self.invalidate()
        self.pending = self._startup_regions = None
        if self.form_timer is not None:
            self.root.after_cancel(self.form_timer)
            self.form_timer = None
        self._set_quick(text="重新读取配置", state="normal")
        self._sync_backup_action()
        note = reason + "。已停止换点和保存，保留当前连接与输入。请点「重新读取配置」核对。"
        self.record("设置", note)
        self.display(note, "#deab22")

    def _check_disk_policy(self, now):
        rev = getattr(self, "_config_revision", None)
        if (rev is None or self.config_read_failed or self.closing
                or now < getattr(self, "_next_config_poll", 0)):
            return
        self._next_config_poll = now + 1.5
        try:
            disk = config_revision(CONFIG, rev)
            if disk == rev:
                self._config_revision = disk
                return
            incoming, disk = read_config_snapshot(CONFIG)
        except (OSError, ValueError, TypeError):
            self._external_config_conflict("监控配置暂时不可读")
            return
        if not disk.exists:
            self._external_config_conflict("监控配置已移走")
            return
        # Never import a different controller, new permissions, expanded regions
        # or independent routing automatically. Keep draft inputs intact.
        if (self.independent or not rev.exists or self._restore_blocked()
                or self._repair_draft() or self._has_inventory_draft()
                or self._pause_dirty or self._cooldown_dirty
                or not _only_restrictions(self.s, incoming)):
            self._external_config_conflict()
            return
        self._config_revision = disk
        if incoming != self.s and self._activate_preferences(incoming, reread=True):
            note = "已同步外部设置，按最新分组限制巡检。保留当前节点，未重启 FlClash。"
            self.record("设置", note)
            self.display(note, "gray")

    def save(self, *, confirmed_pin=None, **updates):
        if self.config_read_failed:
            self.display("已停止自动保存以保护原文件。请点「重新读取配置」，或从备份恢复。", "#db4444")
            return False
        try:
            old = self.s
            s = validated(replace(old, **updates))
            if self.override_cancel is not None and any(getattr(s, key) != getattr(old, key) for key in
                    ("api", "secret", "route_bindings", "domestic_domains", "codex_domains", "claude_domains", "muse_domains")):
                raise ValueError("分流正在应用，请等待完成后再修改控制器、域名或绑定")
            if self.override_cancel is not None and any(
                group_policy(s, group) != group_policy(old, group)
                for group in old.known_bindings.values()
            ):
                raise ValueError("正在应用分流，请完成后再更改选点策略")
            if any(k in updates for k in ("domestic_domains", "codex_domains", "claude_domains", "muse_domains")):
                validate_route_domains(s)
            if (s == old and not getattr(self, "_cooldown_dirty", False)
                    and not getattr(self, "_pause_dirty", False) and CONFIG.exists()):
                return True
            revision = getattr(self, "_config_revision", None)
            options = {"expected": revision} if revision is not None else {}
            self._config_revision = write_config_json(CONFIG, self._persisted(s), **options)
        except ConfigConflictError:
            self._external_config_conflict()
            return False
        except PermissionError:
            self.display("设置未保存。请检查文件是否被占用或缺少写入权限，解除后重试。", "#db4444")
            return False
        except (TypeError, OSError, ValueError) as exc:
            self.display(f"设置未保存：{exc}；输入已保留。", "#db4444")
            return False

        # The commit is final. A failed Tk update cannot undo it or make
        # callers revert the control to an older, potentially unsafe state.
        self._cooldown_dirty = self._pause_dirty = False
        self.s = s
        if any(getattr(old, key) != getattr(s, key) for key in
               ("api", "secret", "route_bindings", "group_policies", "url", "threshold")):
            self._quality_cache = None
        try:
            self._apply_saved_settings(old, updates, confirmed_pin)
        except PREFERENCE_REFRESH_ERRORS as exc:
            self._report_preference_refresh_error(exc)
        return True

    def _report_preference_refresh_error(self, exc, *, reread=False, restored=False):
        self.runtime_next_due = self.next_node_sync = 0
        state = "配置已重新读取" if reread else "配置已恢复并已保存" if restored else "设置已保存"
        action = "请刷新节点核对。"
        if self.config_read_failed:
            action = "已暂停写入，请点「重新读取配置」。"
            for repair in (lambda: self._set_quick(text="重新读取配置", state="normal"),
                           self._sync_backup_action, self.render):
                with suppress(*PREFERENCE_REFRESH_ERRORS):
                    repair()
        message = f"{state}，部分界面未刷新（{type(exc).__name__}）。{action}"
        for action in (self.update_pause_label, self._refresh_tray_menu):
            with suppress(*PREFERENCE_REFRESH_ERRORS):
                action()
        with suppress(*PREFERENCE_REFRESH_ERRORS):
            self.record("监控器", message)
        with suppress(*PREFERENCE_REFRESH_ERRORS):
            self.display(message, "#deab22")

    def _apply_saved_settings(self, old, updates, confirmed_pin):
        s = self.s
        endpoint_changed = (old.api, old.secret) != (s.api, s.secret)
        startup = getattr(self, "_startup_regions", None)
        if startup:
            startup.keep_unchanged(s)
        if not endpoint_changed and hasattr(self, "watch"):
            self.watch.settings_changed(old, s)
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
            for g in old.known_bindings.values()
            if g in old.group_policies or g != s.group
        ))
        # A confirmed manual switch only moves an existing pin. The
        # automation guard was active both before and after the write.
        repinned = False
        if confirmed_pin and updates.keys() == {"group_policies"}:
            prior = group_policy(old, confirmed_pin)
            pin = group_policy(s, confirmed_pin)["pinned_node"]
            if getattr(self, 'independent', False) and "pinned_origin" in s.group_policies.get(confirmed_pin, {}):
                prior = {**prior, "pinned_origin": s.group_policies[confirmed_pin]["pinned_origin"]}
            repinned = bool(prior["pinned_node"] and pin and s.group_policies == {
                **old.group_policies, confirmed_pin: {**prior, "pinned_node": pin},
            })
        if not focus_only and not repinned and any(getattr(old, k) != getattr(s, k) for k in affected):
            self.invalidate()
        elif s.interval != old.interval:
            self.next_run = time.monotonic() + s.interval
        if endpoint_changed:
            self._last_override_evidence = ""
            self.runtime_revision += 1
            self._reset_connection()
            if hasattr(self, "app_routes"):
                self.app_routes.reload(reset=True)
        elif (old.route_bindings != s.route_bindings or old.codex_domains != s.codex_domains
              or old.claude_domains != s.claude_domains or old.muse_domains != s.muse_domains
              or old.domestic_domains != s.domestic_domains):
            self._last_override_evidence = ""
            self._invalidate_evidence("分流设置已变化，请重新自查。")
            self.update_live_route_conflicts()
            self._quality_layout = subscription_layout(self.data, s.route_bindings)
            self.quality_signature = layout_signature(self._quality_layout)
        if (old.domestic_domains != s.domestic_domains or
                old.domestic_probe_domains != s.domestic_probe_domains or
                old.domestic_timeout_ms != s.domestic_timeout_ms):
            self.domestic_health.clear()
            self.domestic_next_due = 0
            getattr(self, "_service_cache", {}).pop("domestic", None)
            if self.diagnostic_report:
                self._expire_diagnostics("测速范围或超时已变化，请重新自查。", keep_services=True)
        if self.diagnostic_report and (old.paused != s.paused or any(
                group_policy(old, g) != group_policy(s, g) for g in s.known_bindings.values())):
            self._expire_diagnostics("选点或监控设置已变化，请重新自查。")
        checked_groups = set(self.route_results) | set(getattr(self, "route_next_due", ()))
        if old.route_bindings != s.route_bindings:
            checked_groups.update((*old.known_bindings.values(), *s.known_bindings.values()))
        if s.group:
            checked_groups.add(s.group)
        retire = False
        for group in checked_groups:
            previous, current = group_policy(old, group), group_policy(s, group)
            rebound = any((old.route_bindings.get(slot) == group) != (s.route_bindings.get(slot) == group)
                          for slot in ROUTE_ORDER)
            policy_changed = any(previous.get(k) != current.get(k) for k in (
                "regions", "auto_switch_enabled", "monitor_enabled", "pinned_node", "mode",
                "source_priority", "ssh_pair", "awaiting_initial_regions"))
            prior = self.route_results.get(group)
            if rebound or policy_changed:
                self.route_next_due[group] = 0
            if (previous["probe_url"] != current["probe_url"]
                    or previous["threshold"] != current["threshold"]
                    or rebound or (policy_changed and prior and prior.error and not prior.pending and not prior.retry_after
                                   and getattr(prior, "issue", "") not in ("limited", "auth"))
                    or (previous["monitor_enabled"] and not current["monitor_enabled"])):
                self.route_results.pop(group, None)
                self.route_next_due[group] = 0
                retire = True
        if retire:
            # A sender's old values may also have been shown by a sibling group.
            synced = reconcile_group_measurements(self.data, self.route_results, {}, settings=s)
            self.route_results = {g: result for g, result in synced.items() if g in self.route_results}
            self.sync_focused_node()
        if not self.diagnostic_busy and not self.diagnostic_waiting:
            self._set_quick(text="一键自查")
        if s.update_repo != old.update_repo:
            self._set_update_notice()
        if s.use_github_cli != old.use_github_cli or s.update_repo != old.update_repo:
            self._reset_github_account()
        self.update_pause_label()
        self._refresh_tray_menu()
        self._sync_backup_action()
        self._refresh_mode_desc()

    def _commit_before_leaving(self, *, ensure_file=False):
        # Tray, keyboard and upgrade actions can run before Tk delivers FocusOut.
        if not self.save_group_timing(quiet=True):
            return False
        if self.dirty or (ensure_file and not CONFIG.exists()):
            return self.commit_form()
        if getattr(self, "_pause_dirty", False) or getattr(self, "_cooldown_dirty", False):
            return self.save()
        return True

    def hide(self):
        self._conceal_secret()
        if not getattr(self, "_tray_started", True):
            if messagebox.askyesno("系统托盘不可用", "无法最小化到托盘，是否退出监控器？",
                                   parent=self.root, default="no"):
                self.exit_app()
            return
        if not self._commit_before_leaving(ensure_file=True):
            message = "是否放弃未保存修改并最小化到托盘？选择“否”返回修改。"
            if self._pause_dirty or self._cooldown_dirty:
                decision = ("是否放弃尚未保存的表单输入并最小化到托盘？"
                            if self.dirty or self._timing_edited() else "是否仍最小化到托盘？")
                message = "尚未写入的暂停或冷却状态仍然生效，下次保存时会重试。\n" + decision
            discard = messagebox.askyesno("设置未保存", message, parent=self.root, default="no")
            if not discard:
                self.select_page(0 if self._timing_edited() else 2)
                return
            self._loading_form = True
            try:
                for key, var in self.fields.items():
                    var.set(getattr(self.s, key))
                self._refresh_group_timing()
            finally:
                self._loading_form = False
            if self.form_timer:
                self.root.after_cancel(self.form_timer)
                self.form_timer = None
            self.dirty = False
        self.app_routes.watch.clear()
        if hasattr(self, 'traffic'):
            self.traffic.stop(self)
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

    def _timing_edited(self):
        policy = group_policy(self.s, self.s.group)
        return bool(self.s.group) and any(
            v.get().strip() != str(policy[k]) for k, v in self.group_timing_vars.items()
        )

    def _timing_status(self, policy):
        if not policy["monitor_enabled"]:
            return "仅手动测速"
        data = getattr(self, 'data', {})
        if not policy["auto_switch_enabled"] or not route_policy_support(
                data, self.route_for_group(self.s.group), self.s.group)[1]:
            return "定时测速，不自动换点"
        if policy["pinned_node"]:
            return "节点已锁定，只定时测速"
        if self.s.paused:
            return "总开关已关闭，继续定时测速"
        return "只允许切到同机备用" if policy.get("ssh_pair") else "本组允许自动切换"

    def _show_timing_state(self):
        policy = group_policy(self.s, self.s.group)
        if self._timing_edited():
            self._group_timing_changed()
            return
        self.group_timing_state.set(
            f"「{self.s.group or '未选择策略组'}」巡检间隔 {policy['interval']} 秒 · {self._timing_status(policy)}"
        )

    def save_group_timing(self, quiet=False):
        if not getattr(self, "group_timing_vars", None) or self._loading_group_timing:
            return True
        group = self.s.group
        if not group:
            if not quiet:
                self.display("请先选中一个已加载的策略组。", "#deab22")
            return quiet
        policy = group_policy(self.s, group)
        if not self._timing_edited():
            if not quiet:
                self._refresh_group_timing()
            return True
        values = {}
        ranges = {"interval": (1, 86400, "巡检间隔"),
                  "threshold": (1, 120000, "超时阈值"),
                  "speed_delta": (0, 5000, "最小延迟降幅")}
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
        op = self._new_action("timing") if not quiet else None
        if op:
            self._start_feedback(op, getattr(self, "group_timing_button", None))
        if not self.save(group_policies=policies):
            self._end_feedback(op, "未保存", error=True)
            self.group_timing_state.set("保存失败 · 输入已保留，原巡检设置未改变")
            return False
        self.route_next_due[group] = time.monotonic() + values["interval"]
        self.next_run = self.earliest_due()
        self._refresh_group_timing()
        state = self._timing_status(policy)
        message = (
            f"已保存「{group}」巡检间隔 {values['interval']} 秒，延迟上限 {values['threshold']} ms，"
            f"最小降幅 {values['speed_delta']} ms。{state}。"
        )
        self.group_timing_state.set(message)
        if not quiet:
            self._end_feedback(op, "已保存")
            self._toast("timing", "巡检设置已保存", "success", op)
            self.display(message, "#219b67")
        return True

    def focus_route(self, slot, *, open_apps=True):
        if hasattr(self, "app_routes"):
            if slot == "other" and open_apps:
                self.app_routes.open(show=True)
            else:
                self.app_routes.close()
        if slot == "domestic":
            self.open_probe_selector()
            return
        self.select_page(0)
        target = self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
        if slot == "other":
            target = self.active_other_target() or target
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
                f"「{target}」由 FlClash 自动维护。要手动选点，请在「设置 → 分流」为"
                f"「{ROUTE_SPECS[slot]['title']}」绑定可选策略组。",
                "#219b67",
            )
            return
        self.activate_group(target)

    def activate_group(self, target):
        if not self.save_group_timing(quiet=True):
            self.group.set(self.s.group)
            return
        if not route_policy_support(self.data, "google", target)[1]:
            self.group.set(self.s.group)
            self.status.set(f"未找到策略组「{target}」，请先在设置页刷新节点")
            return
        saved = dict(self.s.group_regions)
        if self.s.group:
            saved[self.s.group] = list(group_policy(self.s, self.s.group)["regions"])
        policy = group_policy(self.s, target)
        regions = tuple(policy["regions"])
        if target not in self.s.group_policies and target not in saved:
            regions = initial_regions(self.data, target, policy["mode"], settings=self.s)
        policies = dict(self.s.group_policies)
        policy["regions"] = list(regions)
        modes = dict(self.s.group_modes)
        if target in policies or target in self.s.known_bindings.values():
            policies[target] = policy
            modes[target] = policy["mode"]
        if self.save(
            group=target,
            regions=regions,
            group_regions={**saved, target: list(regions)},
            group_modes=modes,
            group_policies=policies,
        ):
            self._recovery_focus = self.route_for_group(target)
            self._sync_recovery_button()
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
        if group_policy(self.s, self.s.group).get("ssh_pair"):
            self.mode_seg.set(active_mode(self.s))
            self.display("本组已限定同机备用，请先点「主备来源」解除，再改策略。", "#deab22")
            return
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
        # Older releases kept a hidden multi-selection while in stable mode.
        # The visible selection is now authoritative in every mode.
        policy.pop("previous_multi_regions", None)
        policy["mode"] = new_mode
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

    def _region_edited(self):
        self.render()
        group = self.s.group
        scope = self._startup_regions
        if scope:
            scope.cancel(group)
        policy = group_policy(self.s, group)
        pool = self._focused_pool(policy)
        if pool.state == "inside":
            self.display("所选地区已更新，当前节点仍在范围内。", "#219b67")
            return
        if pool.state != "outside" or not pool.nodes:
            if not pool.regions:
                self.display("已清空候选地区，保留当前连接。", "gray")
            else:
                self.display("已保存地区，暂无可选节点。保留当前连接。", "#deab22")
            return
        if not policy["auto_switch_enabled"] and nested_leaf_owners(self.data, group, self.s):
            self.display("地区已保存。当前节点不在候选内，可双击候选节点切换。", "gray")
            return
        goal = startup_region(self.s, group)
        if not goal or self.runtime.get("mode") != "rule" or self.connection_stale or (
                getattr(self.route_evidence.get(goal[0]), "level", None) != "ok"
                or not route_policy_support(self.data, goal[0], group)[1]
                or self.group_retry_until.get(group,0) > time.monotonic()):
            self.display("地区已保存。请核对节点锁定、暂停、冷却或分流状态，当前连接保持不变。", "#deab22")
            return
        now = time.monotonic()
        if not scope or not scope.active(now):
            self._startup_regions = scope = StartupRegions(self.s, now, require_profile=True, on_connect=False)
        scope.region_edit(self.s, group, now)
        self.next_node_sync = min(self.next_node_sync, scope.next_read)
        self.display("当前节点不在所选地区，正在核对本组可用节点。不会开启日常自动切换。", "gray")

    def select_all(self, value):
        if self._legacy_line_filter():
            return
        if value:
            before = group_policy(self.s, self.s.group)["regions"]
            regions = tuple(sorted(set(before) | set(self.region_keys)))
        else:
            regions = ()
        self._save_regions(regions)

    def _save_regions(self, regions):
        policy = group_policy(self.s, self.s.group)
        policy.pop("awaiting_initial_regions", None)
        policy.pop("previous_multi_regions", None)
        policy["regions"] = list(regions)
        if self.save(
            regions=regions,
            group_regions={**self.s.group_regions, self.s.group: list(regions)},
            group_policies={**self.s.group_policies, self.s.group: policy},
        ):
            self._region_edited()

    def _legacy_line_filter(self):
        # Older views dispatch preview clicks through the same callbacks.
        # Never persist their synthetic "全部线路" entry as a candidate region.
        return bool(getattr(self, "_visible_branches", None) and self.region_keys[:1] == ["全部线路"])

    def on_chip_click(self, key):
        if self._legacy_line_filter():
            if key in self.region_keys:
                self._branch_area = "" if key in ("全部线路", self._branch_area) else key
                self._reveal_current = None
                self.render()
            return
        selected = set(group_policy(self.s, self.s.group)["regions"])
        self._save_regions(tuple(sorted(selected ^ {key})))

    @staticmethod
    def _node_quality_labels(quality):
        """Card and table captions for full-scan history, independent of live delay."""
        if quality.get("stale"):
            return "", "评分待更新"
        score, count = quality["score"], quality["count"]
        if score is None:
            return "", f"样本 {count}/3" if count else "—"
        if score and (recent := quality.get("recent_text")):
            return recent, f"{recent} · 历史 {score} 分"
        prefix = "初评" if count < 5 else "质量"
        return f"{prefix} {score} 分", f"{score}分 {quality['label']}"

    def _catalog_reader(self):
        probe = getattr(getattr(self, 'inventory', None), 'probe', None)
        return probe.reference_reader(self) if probe and getattr(probe, 'samples', None) else None

    def _visible_delays(self, shown, references):
        if not references:
            return self.values, set()
        overlay = {}
        for n in shown:
            if n not in self.values:
                ms = references(self.s.group, n)
                if ms:
                    overlay[n] = ms
        return {**self.values, **overlay}, set(overlay)

    def _toggle_priority(self):
        if getattr(self, '_leaf_owners', None):
            self.inventory.pick_live()
            return
        panel = self.source_priority
        if panel.winfo_manager():
            panel.pack_forget()
            self._priority_toggle.set_text("主备来源 ▾")
        else:
            panel.refresh()
            panel.pack(fill="x", pady=(0, 7), after=self.group_head)
            self._priority_toggle.set_text("收起主备 ▴")
        self._controls_focus = self.group_head
        self._queue_controls_size()

    def render(self):
        panel = getattr(self, 'source_priority', None)
        if panel is not None and panel.winfo_manager():
            panel.refresh()
        policy = group_policy(self.s, self.s.group)
        owners = self._leaf_owners = nested_leaf_owners(self.data, self.s.group, self.s)
        selection = self._focused_pool(policy, owners)
        nodes = selection.members
        if panel is not None:
            toggle = self._priority_toggle
            if owners and panel.winfo_manager():
                panel.pack_forget()
            toggle.configure(state="normal")
            if not panel.winfo_manager():
                title = "主备来源"
                if self.independent:
                    pairs = getattr(getattr(self.backend, 'core', None), 'session_pairs', {})
                    if policy.get("ssh_pair") or selection.current in pairs:
                        title = "主备来源 · 已配对" if policy.get("ssh_pair") else "主备来源 · 可配对"
                toggle.set_text(f"查看 {len(nodes)} 个节点 ↗" if owners else title + " ▾")
        route = self.route_for_group(self.s.group)
        threshold = policy["threshold"]
        keys = sorted({region(n, self.data) for n in nodes})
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
        regions = selection.regions
        self._hide_bulk = False
        if hasattr(self, '_region_flow'):
            self._region_flow()
            self._mode_flow()
        for key, chip in self.region_chips.items():
            chip.set_selected(key in regions)
        self.wrap_regions()

        # The header and route card show the actual controller exit. Never
        # manufacture an eligible row or a selection outside this pool.
        pool = selection.nodes
        query = self.search.get().strip().casefold()
        shown = [n for n in pool if not query or match_node(n, query, self.data, owners.get(n, ""))]
        contains_matches = bool(shown)
        unresolved = set(self.data.get(self.s.group, {}).get("all", ())).difference(self.data)
        # Explicit search may reveal timed-out members. It never broadens a region
        # selection, changes a setting or changes the automatic candidate pool.
        if self.s.hide_timeout:
            shown = [n for n in shown if not self._hidden_timeout(n, query)]
        if (self._reveal_current and not self.connection_stale and self.current == selection.current
                and self.current in pool and self.current not in shown
                and self._reveal_current == (self.s.group, self.current, query, self.s.hide_timeout)):
            shown.insert(0, self.current)
        else:
            self._reveal_current = None
        self.locate_btn.set_text("恢复筛选" if self._reveal_current else "定位当前")
        if shown:
            if self._empty_reason:
                self.node_empty.place_forget()
                self._empty_reason = ""
        else:
            reason, explanation, label = self._empty_nodes(selection, query, contains_matches, unresolved)
            manual = (reason == "regions" and not regions and nodes and hasattr(self, "inventory")
                      and not policy["auto_switch_enabled"] and not policy.get("pinned_node")
                      and not query and self.data[self.s.group].get("type") == "Selector")
            if manual:
                explanation = "未选候选地区，启动和巡检会保留当前线路。也可直接手动选点。"
                if not self.manual_pick_action.winfo_manager():
                    self.manual_pick_action.pack(side="left", padx=(8, 0))
            elif self.manual_pick_action.winfo_manager():
                self.manual_pick_action.pack_forget()
            if reason != self._empty_reason or self.empty_note.cget("text") != explanation:
                self._empty_reason = reason
                self.empty_note.configure(text=explanation)
                self.empty_action.set_text(label)
                self.node_empty.place(x=0, y=0, relwidth=1, relheight=1)
            self.node_empty.lift()

        references = self._catalog_reader()
        display_values, supplemental = self._visible_delays(shown, references)
        if self.quality_store.data:
            scores = {n: self.quality_for(self.s.group, n, route=route, policy=policy) for n in shown}
        else:
            scores = dict.fromkeys(shown, quality_score((), threshold))
        if self.sort_key == "quality":
            rated = [n for n in shown if scores[n]["score"] is not None and not scores[n].get("stale")]
            ordered = sorted(rated, key=lambda n: scores[n]["score"], reverse=self.descending)
            scored = set(rated)
            shown = ordered + [n for n in shown if n not in scored]
        elif self.sort_key == "delay":
            tested = [n for n in shown if display_values.get(n) is not None]
            pending = [n for n in shown if display_values.get(n) is None]
            shown = sorted(tested, key=display_values.get, reverse=self.descending) + pending
        else:
            key_fn = (lambda n: region(n, self.data)) if self.sort_key == "region" else str.casefold
            shown.sort(key=key_fn, reverse=self.descending)

        counts = f"组内 {len(nodes)} · 候选 {len(pool)} · 显示 {len(shown)}"
        if not self.connection_stale and self.s.group in self.data:
            state = selection.state
            if state == "outside":
                counts = f"不在候选内 · 候选 {len(pool)} · 显示 {len(shown)}"
            elif state == "empty":
                counts = "未选地区 · 点选下方地区添加候选" if nodes else "等待节点加载"
            elif state == "unavailable":
                counts = "已选地区暂无节点 · 已保留选择"
            elif state == "indirect":
                counts = f"当前并非本组节点 · 候选 {len(pool)}"
            elif pool and not shown:
                counts = f"候选 {len(pool)} · 当前筛选无结果"
        if self._reveal_current:
            counts = f"临时显示当前节点 · 显示 {len(shown)}"
        elif query and self.s.hide_timeout and any(n in self.values and self.values[n] is None for n in shown):
            counts = f"搜索到 {len(shown)} 个 · 含超时节点"
        elif unresolved and not self.connection_stale:
            counts = f"显示 {len(shown)} · {len(unresolved)} 个未读到详情"
        self.stats.set(counts)
        self._refresh_mode_desc(selection)

        card_items = []
        for n in shown:
            delay = display_values.get(n)
            label = metric(delay) if delay is not None else (("未连通" if self.independent else "超时") if n in self.values else "暂无延迟")
            if delay and (n in supplemental or n in getattr(self, '_reference_nodes', ())):
                label = "参考 " + label
            color_key = latency_color(self.values, n, threshold)
            is_active = n == (selection.current if owners else self.current)
            state = "当前" if is_active else ""
            if is_active and self.connection_stale:
                state = "上次节点"
                is_active = False
            quality_text, quality_label = self._node_quality_labels(scores[n])
            card_items.append((n, region_label(n, self.data), label, color_key, state, is_active,
                               quality_text, quality_label))

        context = (self.s.group, self.quality_signature, regions, tuple(owners.items()))
        if context != getattr(self, "_node_context", None):
            self._node_context = context
            self._table_menu_node = None
            self.table.selection_remove(self.table.selection())
            self.table.focus("")
        if self.s.view_mode == "cards":
            from all_nodes import node_source_titles
            self.card_grid.sources = owners or node_source_titles(self, shown)
            if hasattr(self, "_switch_views"):
                revision = self._session_revision()
                targets = [self._switch_views.target(self.s.group, item[0], self.data) for item in card_items]
                self.card_grid.set_items(card_items, context=(revision, context), targets=targets)
                self._switch_views.replay(self._switch_views._grid)
            else:
                self.card_grid.set_items(card_items, context=context)
        else:
            self.update_node_table(card_items)
        self.update_route_cards(references=references)
        if hasattr(self, "inventory") and self.active_page == self.inventory.index:
            self.inventory.queue()

    def _route_row_caption(self, iid):
        row = self._table_rows.get(iid)
        if row:
            return iid, ("  ·  " + row[-1]) if row[-1] else ""

    def update_node_table(self, items):
        old_rows = self._table_rows
        from all_nodes import node_source_titles
        items = list(items)
        sources = getattr(self, "_leaf_owners", None) or node_source_titles(self, (item[0] for item in items))
        new_rows = {item[0]: (*item[1:], sources.get(item[0], '')) for item in items}
        removed = old_rows.keys() - new_rows.keys()
        if self._table_menu_node not in new_rows:
            self._table_menu_node = None
        if old_rows != new_rows or tuple(old_rows) != tuple(new_rows):
            self._route_table_layout.clear()
            self._route_table_layout.fit_labels()
        if removed:
            self.table.delete(*removed)
        for name, row in new_rows.items():
            if row == old_rows.get(name):
                continue
            area, delay, color, state, active, quality_text, quality_label, source = row
            caption = f"{name}  ·  {source}" if source else name
            values = (caption, area, quality_label, delay, state)
            tags = (color, "active") if active else (color,)
            if name in old_rows:
                self.table.item(name, values=values, tags=tags)
            else:
                self.table.insert("", "end", iid=name, values=values, tags=tags)
        if tuple(old_rows) != tuple(new_rows):
            self.table.set_children("", *new_rows)
        self._table_rows = new_rows
        if hasattr(self, "_switch_views"):
            self._session_revision()
            self._switch_views.replay(self._switch_views._grid)

    def wrap_regions(self, width=None):
        widgets = [self.region_chips[k] for k in self.region_keys if k in self.region_chips]
        if not widgets:
            return
        if width is None:
            width = self.chip_grid.winfo_width()
        if width <= 10:
            width = 680
        # Flow using each chip's real width. A single long label should not
        # force a final chip below the visible part of a short window.
        positions = []
        row = left = 0
        for widget in widgets:
            size = widget.winfo_reqwidth()
            if left and left + size > width:
                row, left = row + 1, 0
            positions.append((row, left))
            left += size + 6
        if positions == self._region_columns:
            return
        self._region_columns = positions
        for widget, (row, left) in zip(widgets, positions):
            widget.grid(row=row, column=0, sticky="w", padx=(left, 0), pady=(0, 5))

    def _schedule_wrap_regions(self, event):
        self._pending_region_width = int(event.width)
        if self._region_wrap_job is None and not getattr(self, "_visual_hidden", False):
            self._region_wrap_job = self.root.after(38, self._apply_wrap_regions)

    def _apply_wrap_regions(self):
        self._region_wrap_job = None
        self.wrap_regions(self._pending_region_width)

    def sort(self, key):
        self.descending = not self.descending if self.sort_key == key else key == "quality"
        self.sort_key = key
        arrow = " ↓" if self.descending else " ↑"
        labels = {"delay": "延迟", "quality": "质量", "name": "名称", "region": "地区"}
        self.sort_seg.set_labels({k: title + (arrow if k == key else "") for k, title in labels.items()})
        self.table.heading("quality", text="质量" + (arrow if key == "quality" else ""))
        self.sort_seg.set(key)
        self.render()

    def refresh(self):
        if self.commit_form():
            self.launch("refresh")

    def _node_list_changed(self):
        self.display("节点列表已变化，请重新选择。", "#deab22")

    def _table_return(self, event):
        table = self.table
        # Shift, Control, Mod1 and the Windows Alt flag. Keep lock keys usable.
        if (event.state & 0x2000D or self.active_page != 0
                or self.s.view_mode != "table" or not table.winfo_viewable()):
            return "break"
        node = table.focus()
        if (self._search_job is not None or node not in self._table_rows
                or table.selection() != (node,)):
            self.display("请在当前列表中选中一个节点，再按 Enter 切换。", "#deab22")
            return "break"
        bounds = table.bbox(node)
        if bounds:
            _, top, _, height = bounds
            if (0 <= top and top + height <= table.winfo_height()
                    and table.identify_row(top + 1) == node):
                self.manual_node(node)
                return "break"
        self.display("选中行未完整显示，请重新选择可见的节点。", "#deab22")
        return "break"

    def _remember_table_press(self, event):
        self._table_press = (self._node_context, self.table.identify_row(event.y))

    def manual(self, event):
        node = self.table.identify_row(event.y)
        if node:
            if self._table_press != (self._node_context, node):
                self._node_list_changed()
                return
            self.manual_node(node)

    def _table_action(self, callback):
        node, self._table_menu_node = self._table_menu_node, None
        if node and node in self._table_rows:
            callback(node)
        else:
            self._node_list_changed()

    def _binding_in_progress(self):
        return self.busy and (self.last_launch_kind == "auto_bind"
                              or bool(self.pending and self.pending[0] == "auto_bind"))

    def manual_node(self, node, *, inventory_group=None):
        if self._binding_in_progress():
            self.display("正在连接 FlClash，完成后请在新列表选择节点。", "gray")
            return
        decision = self._action_state("switch", target=self.s.group,
                                      blocked=self.override_cancel is not None or self.runtime_busy,
                                      reason="正在应用设置，完成后即可切换节点。", recovery="refresh")
        if not decision.enabled:
            self.display("FlClash 正在应用设置，完成后即可切换节点。", "gray")
            return
        policy = group_policy(self.s, self.s.group)
        owners = nested_leaf_owners(self.data, self.s.group, self.s)
        pool = self._focused_pool(policy, owners)
        child = owners.get(node)
        if policy.get("ssh_pair"):
            from standalone.pair_policy import partner
            pairs = getattr(getattr(getattr(self, 'backend', None), 'core', None), 'session_pairs', {})
            if not partner(pairs, node, policy["ssh_pair"]):
                self.display("本组只允许这对会话。请先到「主备来源」解除同机备用。", "#deab22")
                return
        if child and (self.connection_stale or (inventory_group is None and
                      child != getattr(self, "_leaf_owners", {}).get(node))):
            self._node_list_changed()
            return
        if child and inventory_group is None and policy["pinned_node"] not in ("", node):
            self.display("本组已有锁定节点，请先核对并解除锁定。", "#deab22")
            return
        if not node or node not in pool.members:
            self.display("节点不在当前组可切换列表内，请刷新后重选。", "#deab22")
            return
        # An explicit pick from a fresh inventory row is not an old card click.
        # Never add a candidate region or confer write access on the scheduler.
        manual_only = not pool.regions and not policy["auto_switch_enabled"] and not policy["pinned_node"]
        direct_pick = (inventory_group == self.s.group and not self.connection_stale
                       and (bool(child) or manual_only))
        if ((inventory_group is not None and not direct_pick)
                or (node not in pool.nodes and not direct_pick
                    and (pool.regions or self.s.group in self.s.group_regions))):
            self.display("候选地区已变化，请在当前列表中重新选择。", "#deab22")
            return
        if self.config_read_failed or self.egress_busy or self.diagnostic_repairing or self.diagnostic_busy:
            self.display("请先点「重新读取配置」。" if self.config_read_failed else "正在核对出口，完成后即可手动切换。", "#deab22")
            return
        notice = ""
        if self.busy and self.last_launch_kind in ("multi", "measure", "quality", "inventory", "sync", "refresh", "manual"):
            # Obsolete reads can finish in the background. A stale done event must
            # not release the new worker. Writes still share the same lock.
            if self.pending:
                notice = "已取消排队测速，" if self.pending[0] == "measure" else "已取消排队刷新，"
            if self._startup_regions:
                self._startup_regions.interrupt(self.s, time.monotonic())
                self.next_node_sync = min(self.next_node_sync, self._startup_regions.next_read)
            self.invalidate()
            self.busy = False
            self.active_worker_generation = None
            self.pending = None
        self.display(f"{notice}正在切换「{self.s.group}」到 {node}…", "gray")
        self.launch("manual", node)

    def _table_context_menu(self, event):
        node = self.table.identify_row(event.y)
        if not node:
            return
        self.table.focus(node)
        self.table.selection_set(node)
        self._table_menu_node = node
        try:
            self.table_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.table_menu.grab_release()

    def _connected_proxies(self, api, settings, valid, emit, *, force=False):
        data = api.proxies()
        guard = getattr(self, "_hydration", None)
        if self.independent or not valid():
            return data
        if guard:
            with self.switch_lock:
                if not valid() or self.override_cancel is not None or self.closing or not self._selection_authorized():
                    # An unverified read must not inherit the last subscription's
                    # File or inline provider evidence from the UI.
                    unverified = _SelectionSnapshot(data, getattr(data, "origin", None))
                    unverified.priority_scope = None
                    return unverified
                result = guard.check(settings, controller=Controller, force=force, valid=valid,
                                     reconnected=getattr(self, "connection_stale", False), snapshot=data)
            if result and result.summary():
                emit("audit", "多订阅", result.summary(), None)
            if result and result.hydrated and valid():
                data = api.proxies()
        if not force and time.monotonic() < getattr(self, "_file_retry_at", 0):
            pending = _SelectionSnapshot(data, getattr(data, "origin", None))
            pending.priority_scope = None
            return pending
        return _with_source_scope(data, settings, valid)

    def _resume_probe(self, now):
        """Replay one read-only probe after a fresh sync, never a switch or an old recovery offer."""
        task = getattr(self, "_probe_refresh", None)
        if not task:
            return False
        if (now >= task.deadline or task.profile not in (None, _probe_profile(self))
                or (task.focus and self.s.route_bindings.get(task.focus) not in task.groups)):
            self._probe_refresh = None
            return False
        if (not task.confirmed or self.connection_stale or getattr(self, "_profile_confirming", False)
                or self.closing or self.dirty or self.updating or self.diagnostic_waiting
                or self.busy or self.pending or self.override_cancel is not None
                or self.runtime_busy or self.diagnostic_busy or self.diagnostic_repairing or self.egress_busy):
            return False
        eligible = self.managed_group_names(self.data, include_unmonitored=not task.scheduled)
        groups = tuple(g for g in task.groups if g in eligible and now >= self.group_retry_until.get(g, 0))
        if not groups:
            return False
        dispatched = self.launch_multi(probe_all=not task.scheduled, groups=groups, allow_switch=False,
                                       only_slot=task.focus or None, repeat=True)
        if not dispatched:
            return False
        # A successful Thread.start owns exactly the submitted subset. A
        # reentrant callback may already have installed a different request.
        if self._probe_refresh is task:
            claimed = dispatched if isinstance(dispatched, tuple) else groups
            remaining = tuple(g for g in task.groups if g not in claimed)
            self._probe_refresh = replace(task, groups=remaining) if remaining else None
        return True

    def _probe_emitter(self, generation, session, *, startup_token=None, operation=None):
        # Keep the whole worker on one epoch, not just the final latency rows.
        # A late error must not mark the new controller offline.
        ticket = _ProbeTicket(session)

        def emit(kind, *args):
            nonlocal ticket
            if kind == "startup_profile":
                source, = args
                args = (startup_token, source)
            if kind != "multi_result" and (kind != "done" or args):
                args = (*args, ticket)
            event = _JobEvent(operation, kind, generation, *args)
            event.read_at = time.monotonic()
            self.events.put(event)
            if (kind == "startup_profile" and startup_token is not None
                    and len(session) == 4 and session[3] is None):
                # The first receipt for this exact GET installs the verified
                # profile. Pair the following snapshot with that ID, never
                # treat an unknown ID as a wildcard for another session.
                identity = getattr(source, "identity", None)
                if identity is not None:
                    ticket = _ProbeTicket((*session[:3], identity), startup_token, 1)

        return emit

    def launch_multi(self, probe_all=True, groups=None, *, allow_switch=True, only_slot=None, recovery=False,
                     startup=False, repeat=False):
        self._retire_pending()
        if startup and (not groups or only_slot or recovery or not allow_switch or not self._startup_regions):
            return
        if only_slot is not None:
            # A local retest cannot become a queued all-route scan or a failover.
            if only_slot not in ROUTE_ORDER or self.busy:
                return
            allow_switch = probe_all = False
            groups = () if only_slot == "domestic" else (self.s.route_bindings[only_slot],)
        if self.config_read_failed:
            self.display("配置暂时不可用，请先点「重新读取配置」。", "#db4444")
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
            elif not allow_switch:
                reason = "连接" if self.pending[0] == "auto_bind" else "刷新"
                self.display(f"已有排队{reason}任务，请完成后再点「各组测速」。", "#deab22")
            return
        requested_groups = None if groups is None else tuple(groups)
        now = time.monotonic()
        blocked = {group for group, deadline in self.group_retry_until.items() if deadline > now}
        domestic_wait = max(0, math.ceil(self.domestic_retry_until - now)) if self.s.domestic_probe_domains else 0
        domestic_due = (not startup and not repeat and only_slot in (None, "domestic") and not domestic_wait
                        and (not allow_switch or now >= self.domestic_next_due))
        startup_window = self._startup_regions if startup else None
        startup_check = None
        if startup:
            bound_settings = self.s
            startup_check = startup_window.begin(
                self.data, requested_groups, lambda: self.s, now,
                read_profile=lambda: read_startup_profile(bound_settings), classic=not self.independent,
            )
            if startup_check is None:
                return
            self.display(f"正在核对 {len(requested_groups)} 组的出口，只测速已选地区。", "gray")
        if only_slot:
            if ((only_slot == "domestic" and (domestic_wait or not domestic_probe_targets(self.s)))
                    or any(g in blocked for g in requested_groups)
                    or route_cooldown_remaining(self.s, only_slot)):
                self.display("当前组暂不可测速，请检查冷却时间和已选测速项。", "#deab22")
                return
            self._home_measuring = only_slot
            message = (f"正在检查 {HOME_NAMES[only_slot]} 和候选节点，换点前会先询问。"
                       if recovery and can_offer(self.s, self.data, only_slot)
                       else f"正在复测 {HOME_NAMES[only_slot]}，不切换节点。")
            self.display(message, "gray")
        if not allow_switch and not repeat:
            self._probe_refresh = None
        self.busy = True
        self.active_worker_generation = self.generation
        self.last_launch_kind = "multi" if allow_switch else "measure"
        s, generation = self.s, self.generation
        token = self.cancel
        coordinator = self.probe_coordinator if allow_switch else ProbeCoordinator()
        session = self._quality_session()
        op = self._begin_probe_action("multi" if allow_switch else "measure", s.group, None, session)
        switching = None
        if allow_switch and not startup and not probe_all and only_slot is None:
            if not hasattr(self, "switching"):
                self.switching = SwitchingState()
            switching = self.switching.begin(history=getattr(self, "quality_store", None),
                                             signature=getattr(self, "quality_signature", ""))
        active_group = requested_groups[0] if only_slot and requested_groups else ""
        expected = path_identity(self.data, active_group) if active_group else ()
        inspect_pool = bool(recovery and active_group and can_offer(s, self.data, only_slot))
        failed_direct = (tuple(d for d in domestic_probe_targets(s) if not self.domestic_health.get(d, {}).get("ok"))
                         if recovery and only_slot == "domestic" else ())
        origin = (self.active_page, self._recovery_target().scope) if inspect_pool else None

        def probe_domestic(api):
            targets = domestic_probe_targets(s)
            if not targets:
                return
            try:
                options = {"extend": failed_direct} if failed_direct else {}
                health = probe_domains(api, targets, timeout_ms=s.domestic_timeout_ms, valid=valid, **options)
            except ProbeUnavailable as exc:
                self.events.put(("domestic_error", generation, max(1, exc.retry_after or 60), session))
            except (OSError, ValueError, TypeError, RuntimeError):
                self.events.put(("domestic_error", generation, 60, session))
            else:
                if valid():
                    self.events.put(("domestic_result", generation, health, only_slot or "", recovery, session))

        def valid():
            return (not token.is_set() and self._valid_probe_session(session)
                    and (not startup or self._startup_regions is startup_window))

        def worker():
            offer = None

            emit = self._probe_emitter(generation, session, startup_token=startup_window, operation=op)
            try:
                api = Controller(s)
                # A domestic-only tick has no group result. Do not replace the
                # monitored routes' summary or fetch an unnecessary proxy list.
                if (allow_switch or only_slot == "domestic") and requested_groups == ():
                    if valid() and domestic_due:
                        probe_domestic(api)
                    return
                pick_origin = selection_origin(s) if getattr(self, '_selection_memory_ready', False) else None
                if allow_switch and not startup:
                    data = self._connected_proxies(api, s, valid, emit)
                else:
                    data = api.proxies()
                    if not self.independent:
                        data = _with_source_scope(data, s, valid)
                if pick_origin and not startup and (
                        session[3] not in (None, pick_origin[1])
                        or not _same_selection_read(s, pick_origin, data, display_only=True)):
                    emit("selection_stale")
                    return
                if active_group and (not expected or path_identity(data, active_group) != expected):
                    emit("retest_moved", only_slot, data)
                    return
                available = self.managed_group_names(data, s, include_unmonitored=startup or not allow_switch)
                focused_slot = next((k for k, g in s.known_bindings.items() if g == s.group), "")
                if (not allow_switch and route_policy_support(data, "google", s.group)[1]
                        and not route_cooldown_remaining(s, focused_slot)):
                    available = tuple(dict.fromkeys((*available, s.group)))
                selected = available if requested_groups is None else tuple(
                    group for group in requested_groups if group in available
                )
                skipped = sum(group in blocked for group in selected)
                selected = tuple(group for group in selected if group not in blocked)
                options = {"current_only": True} if only_slot and not inspect_pool else {}
                if startup:
                    options["startup"] = startup_check
                if switching:
                    options["switching"] = switching
                if allow_switch and getattr(self, "_config_revision", None) is not None:
                    options["write_valid"] = self._selection_authorized
                # Keep the pre-GET profile with the probe snapshot. A provider
                # name can be identical in two different FlClash subscriptions.
                probes = _authorize_snapshot(self, s, data, pick_origin, session)
                # StartupCheck has a separate, single-use verified native profile
                # and selection. It cannot stand in for a previous or active File.
                if (startup and startup_check and getattr(startup_window, "profile", None)
                        and startup_window.profile.identity is not None
                        and getattr(probes, "ownership", None) == "confirmed"
                        and not getattr(getattr(probes, "priority_scope", None), "revision", ())):
                    probes.ownership = "startup"
                if getattr(probes, "ownership", None) == "unknown":
                    if allow_switch:
                        emit("audit", "来源核对", "订阅来源待确认，本轮仅测速，暂不自动换点。", None)
                    allow_write = False
                    options.pop("switching", None)
                else:
                    allow_write = allow_switch
                results = check_groups(
                    s, selected, probes, valid,
                    lambda message: emit("progress", message),
                    probe_all=probe_all,
                    coordinator=coordinator,
                    max_workers=min(4, max(1, len(selected))),
                    allow_switch=allow_write, before_switch=verify_switch_route, write_lock=self.switch_lock, **options,
                )
                if not valid():
                    return
                measured = data
                data, snapshot_error = reconcile_group_snapshot(measured, results, api.proxies)
                if data is not measured and not snapshot_error and hasattr(measured, "priority_scope"):
                    data = _with_source_scope(_SelectionSnapshot(data, pick_origin), s, valid)
                    # A startup write is fenced by StartupCheck (profile,
                    # native selection and members). Its acknowledgement
                    # still has to reach the UI if optional File attribution
                    # was unavailable on both sides of that operation.
                    if not _same_selection_read(s, pick_origin, data, display_only=True):
                        emit("selection_stale")
                        return
                if active_group and not snapshot_error and path_identity(data, active_group) != expected:
                    emit("retest_moved", only_slot, data)
                    return
                results = checked_group_results(measured, data, results, snapshot_error=snapshot_error)
                mount_state = _mounts_changed(measured, data)
                if mount_state == "changed":
                    # Some providers reuse names and IDs. The local script or
                    # attached File changed while the requests were running.
                    results = {g: r if getattr(r, "issue", "") in ("limited", "auth") else
                               r._replace(values={}, switch=None, pending=None, issue="changed",
                                          error="测速期间附加订阅已变化，旧结果已丢弃。")
                               for g, r in results.items()}
                if not valid():
                    return
                if (switching and allow_write and not snapshot_error and
                        (mount_state != "unknown" or getattr(probes, "ownership", None) != "confirmed"
                         or not _file_required(self, probes))):
                    switching.commit(results)
                for group, result in results.items():
                    deferred = (not (startup or result.pending or snapshot_error)
                                and getattr(result, "issue", "") in ("loading", "changed"))
                    if result.error and not deferred:
                        emit("audit", group, result.error, None)
                    elif result.switch:
                        emit("audit", group, result.switch.reason, result.switch)
                if inspect_pool and not snapshot_error and valid():
                    offer = choose_offer(s, data, only_slot, results.get(active_group))
                if pick_origin and not snapshot_error:
                    data = _SelectionSnapshot(
                        data, pick_origin,
                        confirmed={g: r.current for g, r in results.items() if r.switch and not r.error},
                        unverified={g for g, r in results.items() if r.pending or r.error},
                    )
                emit("multi_result", data, results, snapshot_error, allow_switch, skipped,
                     domestic_wait if not only_slot else 0, only_slot or "", inspect_pool, startup, session, repeat)
                if valid() and domestic_due:
                    probe_domestic(api)
            except Exception as exc:
                if startup_check and startup_check.can_retry_read(exc):
                    startup_check.failed_read()
                elif startup_check:
                    # Authentication, configuration and unknown errors do not authorize a retry.
                    for group in requested_groups:
                        startup_check.finish(group)
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret, "•••")
                emit("audit", s.route_bindings.get(only_slot, s.group), error, None)
                limited = isinstance(exc, ProbeUnavailable) and controller_backoff(s, 'snapshot')
                emit("snapshot_limited" if limited else "error", error)
            finally:
                if offer:
                    emit("done", "offer", offer, origin)
                else:
                    emit("done")

        if not start_worker(worker):
            self.display("暂时无法启动测速，请稍后重试。", "#deab22")
            self.events.put(_JobEvent(op, "done", generation))
            return ()
        return tuple(g for g in (requested_groups or ()) if g not in blocked) if repeat else True

    def _offer_recovery_node(self, offer, origin):
        if ((self.active_page, self._recovery_target().scope) != origin or self._repair_blocked()
                or self.runtime.get("mode") != "rule" or self.connection_stale
                or offer.slot in self.route_conflicts or not offer_current(offer, self.s, self.data)):
            self.display("线路或页面已变化，已取消建议，不切换节点。", "#deab22")
            return
        if not self._confirm_recovery(
                f"修复 {HOME_NAMES[offer.slot]} 线路",
                f"当前节点未通过本次检查或不在候选范围内。只更改「{offer.group}」当前选点。"
                f"\n\n{offer.current} → {offer.target}（{offer.delay} ms）\n\n"
                "公网出口可能变化，现有连接可能中断。保留监控、地区和选点策略。确认切换并复测？"):
            return
        if ((self.active_page, self._recovery_target().scope) != origin
                or not offer_current(offer, self.s, self.data)):
            self.display("确认期间目标已变化，未修改节点。", "#deab22")
            return
        self.display(f"正在重新核对 {HOME_NAMES[offer.slot]} 的规则和候选节点…", "gray")
        self.launch("manual", offer.target, repair_offer=offer)

    def launch(self, mode, node=None, *, repair_offer=None):
        self._retire_pending()
        shared = None
        managed_child = _known_client(self, self.s)
        if mode == "manual" and node and managed_child and not self.busy:
            from monitor import submenu_dependents
            branch = nested_leaf_owners(self.data, self.s.group, self.s).get(node)
            if branch and self.data[branch].get("now") != node:
                shared = submenu_dependents(self.data, self.s, branch)
                if shared:
                    before = (self.generation, self._quality_session(), self.s.group)
                    names = "、".join(name for _, name in shared)
                    if (not messagebox.askyesno("共用子组", f"此选点也会改变「{names}」的出口，继续？",
                                                parent=self.root, default="no")
                            or self.busy or before != (self.generation, self._quality_session(), self.s.group)):
                        return
        if repair_offer is not None and (self.busy or mode != "manual" or repair_offer.target != node):
            return
        if self.override_cancel is not None:
            return
        startup = getattr(self, "_startup_regions", None)
        if mode == "manual" and startup:
            startup.cancel(repair_offer.group if repair_offer else self.s.group)
        if self.busy:
            if mode in ("refresh", "sync") and (self.pending or self.last_launch_kind == "auto_bind"):
                return
            if self.pending and self.pending[0] == "measure" and mode == "auto_bind":
                self.display("已取消排队测速，将优先连接 FlClash。", "gray")
            self.pending = (mode, node, self.generation)
            return
        self.busy = True
        self.active_worker_generation = self.generation
        self.last_launch_kind = mode
        form_revision = getattr(self, "form_revision", 0)
        # Switch history must never turn a displayed peer estimate into a local test.
        previous_delays = self.values.copy() if mode == "manual" else {}
        if previous_delays:
            for name in getattr(self, "_reference_nodes", ()):
                previous_delays.pop(name, None)
        clicked = getattr(self, "data", {}).get(node) if mode == "manual" else None
        s, generation = self.s, self.generation
        child = (nested_leaf_owners(self.data, s.group, s).get(node)
                 if clicked and repair_offer is None else None)
        if child:
            shown_parent = self.data[s.group]["now"]
            shown_branch = nested_stamp(self.data, s.group, child, s)
            shown_active = nested_stamp(self.data, s.group, shown_parent, s)
        recovery_settings = s
        if repair_offer is not None:
            # The controller needs the target group. Its derived "paused"
            # also reflects disabled automation, not an explicit user pause.
            s = settings_for_group(s, repair_offer.group)
            previous_delays = {node: repair_offer.delay}
        token = self.cancel
        classic = not self.independent
        shown = getattr(self.data, "origin", None) if classic else None
        shown_files = getattr(self.data, "priority_scope", None) if classic and mode == "manual" else None
        known_id = getattr(self, "_subscription_identity", None) if classic else None
        if classic and known_id is None and startup:
            known_id = getattr(startup.profile, "identity", None)
        if known_id is None and shown:
            known_id = shown[1]

        session = self._quality_session()
        op = self._begin_probe_action(mode, s.group, node, session)

        def valid():
            return not token.is_set() and self._valid_probe_session(session)

        def same_manual_profile(origin, *, latest_rows=None):
            if not classic:
                return True
            if getattr(shown_files, "revision", ()):
                # A File attachment can be replaced without changing the
                # main profile, selected_map, node names or even proxy IDs.
                from source_priority import classic_scope, mounts_changed
                files = (getattr(latest_rows, "priority_scope", None)
                         if latest_rows is not None else classic_scope(s))
                if mounts_changed(shown_files, files):
                    return False
            if shown and (not origin or shown[:5] != origin[:5]):
                return False
            if origin:
                latest = selection_origin(s)
                return (latest and (known_id is None or origin[1] == known_id) and latest[:5] == origin[:5]
                        and getattr(latest, "selected", {}).get(s.group) ==
                        getattr(origin, "selected", {}).get(s.group))
            if known_id is None:
                return True
            # A local controller alias can have a verified ID but no writable origin.
            return getattr(read_startup_profile(s), "identity", None) == known_id

        def selectable(snapshot):
            if child:
                return (snapshot.get(s.group, {}).get("now") == shown_parent
                        and nested_stamp(snapshot, s.group, shown_parent, s) == shown_active
                        and nested_stamp(snapshot, s.group, child, s) == shown_branch
                        and nested_leaf_owners(snapshot, s.group, s).get(node) == child)
            return node in members(snapshot, s.group)

        def worker():
            confirmed_repair = False

            emit = self._probe_emitter(generation, session, startup_token=startup, operation=op)
            try:
                if mode == "auto_bind":
                    try:
                        address, secret, source = discover_controller()
                        bound = replace(s, api=address, secret=secret)
                        data = self._connected_proxies(Controller(bound), bound, valid, emit, force=True)
                    except Exception:
                        emit("auto_bind_failed")
                    else:
                        emit("auto_bound", address, secret, source, data, node, form_revision)
                    return
                api = Controller(s)
                pick_origin = selection_origin(s) if getattr(self, '_selection_memory_ready', False) else None
                data = (self._connected_proxies(api, s, valid, emit, force=mode == "refresh")
                        if mode in ("refresh", "sync") else api.proxies())
                if (not startup and mode in ("sync", "refresh") and valid()
                        and not _same_selection_read(s, pick_origin, data, display_only=True)):
                    emit("selection_stale")
                    return
                if startup and mode in ("sync", "refresh") and valid():
                    source = read_startup_profile(s)
                    identity = getattr(source, "identity", None)
                    if classic and source is None and (pick_origin or known_id is not None):
                        source = StartupProfile()
                    if classic and identity is not None and (
                            (pick_origin and pick_origin[1:3] != (identity, source.revision))
                            or (known_id is not None and known_id != identity)):
                        emit("selection_stale")
                        return
                    emit("startup_profile", source)
                if mode == "sync":
                    emit("node_snapshot", _SelectionSnapshot(data, pick_origin) if pick_origin else data)
                    return
                group = data.get(s.group, {})
                current = group.get("now", "")
                note = ""
                switch = None
                if group.get("type", "").lower() != "selector":
                    note = f"策略组「{s.group}」不可用" if s.group else "请选择监控策略组"
                    if mode == "manual":
                        emit("result", data, None, note, False, s.group)
                        return
                elif mode == "refresh":
                    note = "连接成功，节点已刷新"
                elif mode == "manual":
                    if not selectable(data):
                        emit("result", data, None, "节点列表已变化，请重新选择。", False, s.group)
                        return
                    if not valid():
                        return
                    with getattr(self, "switch_lock", nullcontext()):
                        if not valid():
                            return
                        if repair_offer is not None:
                            try:
                                verify_switch_route(api)
                            except Exception:
                                emit("result", data, None, "无法核实当前分流规则，未切换节点。", False, s.group)
                                return
                        # A cancelled automatic write may have finished after our first read.
                        data = api.proxies()
                        if repair_offer is not None and not offer_current(repair_offer, recovery_settings, data):
                            emit("result", data, None, "候选或现用节点已变化，已取消修复。", False, s.group)
                            return
                        current = (nested_node(data, s.group, s) if child
                                   else data.get(s.group, {}).get("now", ""))
                        if (data.get(s.group, {}).get("type", "").lower() != "selector"
                                or not selectable(data) or not valid()
                                or (clicked and runtime_node_identity(clicked) != runtime_node_identity(data[node]))):
                            emit("result", data, None, "节点列表已变化，请重新选择。", False, s.group)
                            return
                        if not same_manual_profile(pick_origin):
                            emit("selection_stale")
                            return
                        if not valid():
                            return
                        if current != node:
                            if not self._selection_authorized() or not valid():
                                emit("result", data, None, "设置已变化或暂不可读，未切换。请重新读取配置。", False, s.group)
                                return
                            if child:
                                data, confirmed = switch_nested_leaf(
                                    api, data, child, node, valid=valid, controller=Controller,
                                    managed=managed_child, confirmed_routes=shared,
                                    write_valid=lambda: self._selection_authorized() and same_manual_profile(pick_origin),
                                )
                            else:
                                try:
                                    api.switch(node)
                                except Exception:
                                    emit("audit", s.group, "未确认手动切换请求", None)
                                data, confirmed = confirm_manual_selection(api, s.group, node, data, valid=valid)
                    if not valid():
                        return
                    if classic:
                        # One final origin read covers the PUT, selector
                        # confirmation and the worker-side source lookup.
                        data = _with_source_scope(data, s, valid)
                        if not valid():
                            return
                        scope = getattr(data, "priority_scope", None)
                        if (not same_manual_profile(pick_origin, latest_rows=data)
                                or (pick_origin and getattr(scope, "profile", pick_origin[1]) != pick_origin[1])):
                            emit("selection_stale")
                            return
                    if current != node:
                        if confirmed:
                            confirmed_repair = repair_offer is not None
                            switch = SwitchInfo(current, node, previous_delays.get(current),
                                                previous_delays.get(node), "确认修复" if confirmed_repair else "手动切换")
                        else:
                            emit("audit", s.group, "切换后未能确认目标节点", None)
                            emit("result", data, None, "切换请求已发送，暂未确认，正在重新读取。", False, s.group, node)
                            return
                    else:
                        note = f"FlClash 当前已使用 {node}"
                if switch:
                    emit("audit", s.group, switch.reason, switch)
                elif s.group and not group:
                    emit("audit", s.group, note, None)
                if pick_origin:
                    # FlClash remembers only a direct member of the parent selector.
                    data = _SelectionSnapshot(data, pick_origin, manual=mode == "manual",
                                              confirmed={s.group: child or node} if mode == "manual" else None)
                emit("result", data, switch, note, True, s.group, node if mode == "manual" else None)
            except Exception as exc:
                error = str(exc)
                if s.secret:
                    error = error.replace(s.secret, "•••")
                emit("audit", s.group, error, None)
                limited = isinstance(exc, ProbeUnavailable) and controller_backoff(s, 'snapshot')
                emit("snapshot_limited" if limited else "error", error)
            finally:
                if confirmed_repair:
                    emit("done", "recheck", repair_offer)
                else:
                    emit("done")

        if not start_worker(worker):
            self.events.put(_JobEvent(op, "worker_unavailable", generation, mode))
            self.events.put(_JobEvent(op, "done", generation))

    def display(self, text, color, *, tray_suffix=""):
        self.status.set(text)
        self._apply_status_colors(color)
        if not getattr(self, "_tray_started", True):
            return
        try:
            self.tray.title = tray_text(text + tray_suffix, 128)
            image = icon_image(color)
            if self.tray.icon is not image:
                self.tray.icon = image
            self._tray_warning = False
        except TRAY_ERRORS:
            self._tray_unavailable()

    def sync_focused_node(self):
        result = self.route_results.get(self.s.group)
        selected = self.data.get(self.s.group, {}).get("now", "") or ""
        self.values = dict(result.values) if result and not self.connection_stale else {}
        own = getattr(getattr(result, 'values', None), 'own', self.values)
        self._reference_nodes = self.values.keys() - own.keys()
        leaf = nested_node(self.data, self.s.group, self.s)
        active = self.current = leaf or selected
        delay = self.values.get(active)
        self.hero_node_var.set(f"{selected} → {leaf}" if leaf else self.current or "未选择节点")
        supplemental = False
        if active and active not in self.values and not self.connection_stale:
            references = self._catalog_reader()
            if references:
                delay = references(self.s.group, active)
                supplemental = bool(delay)
        caption = ("未连通" if self.independent else "超时") if active in self.values and delay is None else metric(delay)
        prefix = "参考 " if supplemental or active in self._reference_nodes else ""
        self.hero_delay_var.set(prefix + caption)

    def apply_node_snapshot(self, data, results=None, *, quiet=False, manual=False, degraded=False,
                            current_only=False):
        old = self.data
        if not degraded and hasattr(self, "_switch_views"):
            self._switch_views.reconcile(data)
        # A sync specifically requested by the retry can be the first read
        # with the replacement File's actual IDs. Carry only the read request
        # across this snapshot, never the previous results or a write.
        refresh = getattr(self, "_probe_refresh", None) if quiet and not degraded else None
        profile_changed = False
        if not self.independent and not degraded:
            observed = _classic_profile(data)
            # A profile switch can happen while the subscription view is
            # closed, even with identical labels, topology and node IDs.
            if observed is not None and _probe_profile(self) not in (None, observed):
                self._reset_subscriptions(new_session=False)
                self._subscription_identity = observed
                self._discard_profile_state()
                profile_changed = True
                # This receipt was issued for the previous primary profile.
                # The latest list is useful, its measurements are not.
                results = None
        if not degraded:
            for group, previous in self.route_results.items():
                if (previous.error and not previous.pending and not previous.retry_after
                        and previous.current != data.get(group, {}).get("now", "")):
                    self.route_next_due[group] = 0
        preserve_siblings = current_only and manual and not (degraded or self.connection_stale)
        # This request was made while waiting for THIS subscription, after
        # invalidating the old one. A changed runtime id or node list below
        # invalidates old measurements but must not drop the requested click.
        queued_manual = self._quality_waiting_for_profile()
        changed = (profile_changed or self.connection_stale or old.keys() != data.keys() or any(
            any(item.get(key) != old[name].get(key) for key in ("type", "now", "all", "hidden"))
            for name, item in data.items()
        ))
        self.data = data
        if changed:
            waiting = tuple(g for g in self.s.known_bindings.values()
                            if self.s.group_policies.get(g, {}).get("awaiting_initial_regions")
                            and data.get(g, {}).get("type", "").lower() == "selector")
            if waiting and not getattr(self, "config_read_failed", False):
                self.ensure_route_policies(waiting)
            if not old:
                self.initial_pools = first_pool_readings(self.s, data, "本次连接后")
            elif any((slot, group) not in self.initial_pools and
                     data.get(group, {}).get("type", "").lower() == "selector"
                     for slot, group in self.s.known_bindings.items()):
                for key, value in first_pool_readings(self.s, data, "本次连接后").items():
                    self.initial_pools.setdefault(key, value)
        # Keep current-exit changes live without serializing and hashing an
        # unchanged subscription on every five-second controller refresh.
        layout = subscription_layout(data, self.s.route_bindings)
        if self.quality_signature and layout == getattr(self, "_quality_layout", None):
            signature = self.quality_signature
        else:
            signature = layout_signature(layout)
            self._quality_layout = layout
        from source_priority import same_source
        prior_file = getattr(self, "_last_file_scope", None) or getattr(old, "priority_scope", None)
        incoming = getattr(data, "priority_scope", None)
        file_known = bool(getattr(incoming, "revision", ()) and not getattr(incoming, "unavailable", ()))
        changed_mounts = (not self.independent and not degraded and file_known
                          and bool(getattr(prior_file, "revision", ()))
                          and not same_source(prior_file, incoming))
        if changed_mounts:
            self._reload_until = time.monotonic() + 30
        if (signature == self.quality_signature and old and not profile_changed and
                (changed_mounts or any(runtime_source_key(item) != runtime_source_key(old.get(n, {}))
                                       for n, item in data.items() if 'all' not in item))):
            # Some file providers replace a node without changing its public metadata.
            self._new_probe_session()
            self.route_results.clear()
            self.route_next_due = {}
            self.runtime_next_due = 0
            self._reference_nodes = set()
            self.quality_last_full_scan = None
            self.quality_skip_count = 0
            self.quality_progress = {"completed": 0, "total": 0, "current": ""}
            self.quality_pending = True
            self.quality_next_due = max(getattr(self, "_quality_blocked_until", 0), time.monotonic() + 10)
            if changed_mounts:
                self._reset_subscriptions(new_session=False)
                self._invalidate_evidence("附加订阅已更新，正在核对新的节点和规则。")
            self.values = {}
            if hasattr(self, 'watch'):
                self.watch.reset()
            self.probe_coordinator = ProbeCoordinator()
            changed = True
        if signature != self.quality_signature:
            changed = True
            if self.quality_signature:
                self._reset_subscriptions(keep_confirmation=True)
                self.runtime_next_due = 0
                self._quality_cache = None
                # A controller retry deadline still applies to a new subscription.
                self.quality_pending = False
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
            self._check_diagnostic_exits(old)
            self._observe_evidence()
        was_stale = self.connection_stale
        self.connection_stale = False
        if (was_stale and data and not degraded and getattr(self, "_rail_status", None) == WAITING_FOR_SYNC):
            self._set_rail_state("本机已连接" if self.independent else "策略组已同步", "success")
        if was_stale and hasattr(self, "protection"):
            self.protection.render()
        self.monitor_retry_at = 0
        now = time.monotonic()
        tray = self.root.state() in ("withdrawn", "iconic")
        self.next_node_sync = now + (25 if tray and not getattr(
            getattr(self, "_hydration", None), "managed", False) else 5)
        startup = getattr(self, "_startup_regions", None)
        if startup and not degraded and startup.active(now):
            settled = startup.observe(self.s, data, now, self.route_evidence)
            if settled and isinstance(data, _SelectionSnapshot):
                data.confirmed.update(settled)
            self.next_node_sync = min(self.next_node_sync, startup.next_read)
            if any(getattr(self.route_evidence.get(slot), "level", None) != "ok"
                   for slot, _ in startup.remaining.values()):
                self.runtime_next_due = min(self.runtime_next_due, startup.next_read)
        if not degraded:
            self._remember_node_choices(data)
            if (refresh and not profile_changed and refresh.profile == _probe_profile(self)
                    and (self.independent or file_known or not _known_client(self, self.s)
                         or not _file_required(self, data))):
                refresh.confirmed = True
                self._probe_refresh = refresh
        if not self.independent:
            previous_scope = getattr(self, "_priority_scope", None)
            scope = incoming
            from source_priority import origin_matches
            from resident_priority import ClassicScope, endpoint
            if not degraded and (origin_matches(self.s, getattr(data, "origin", None))
                                 or isinstance(scope, ClassicScope) and scope.endpoint == endpoint(self.s)):
                self._classic_endpoint = endpoint(self.s)
            if not degraded and file_known:
                self._last_file_scope = scope
                self._file_retry_at = self._file_misses = 0
            elif not degraded and _known_client(self, self.s) and (
                    _file_required(self, data) or getattr(prior_file, "revision", ())):
                if getattr(prior_file, "revision", ()) and not profile_changed:
                    self._last_file_scope = prior_file
                if now >= getattr(self, "_file_retry_at", 0):
                    self._file_misses = min(5, getattr(self, "_file_misses", 0) + 1)
                    self._file_retry_at = now + min(30, 2 ** self._file_misses)
                self.next_node_sync = self._file_retry_at
            if degraded:
                scope = None
            elif getattr(self, "_profile_confirming", False) and (
                    _classic_profile(data) is not None or not getattr(self, "_selection_memory_ready", False)):
                self._confirm_diagnostic_profile()
                self._profile_confirming = False
                if queued_manual:
                    self._quality_manual_requested = self.quality_pending = True
                    self.quality_next_due = max(now, self.quality_next_due, getattr(self, "_quality_blocked_until", 0))
                changed = True
            self._priority_scope = scope
            if profile_changed and not degraded and scope is None:
                # The profile was confirmed while FlClash was still writing
                # its runtime YAML. Do not wait for the next tray interval.
                self.next_node_sync = 0
            if getattr(old, "unverified", frozenset()) != getattr(data, "unverified", frozenset()):
                changed = True
            if (scope is not None and previous_scope is not None and scope is not previous_scope
                    and not same_source(scope, previous_scope)):
                changed = True
        before_results = self.route_results
        self.route_results = reconcile_group_measurements(
            data, before_results, results or {}, current_only=preserve_siblings, settings=self.s)
        if not changed and quiet:
            changed = any(getattr(v.values, 'expires', float('inf')) !=
                          getattr(getattr(self.route_results.get(g), 'values', None), 'expires', float('inf'))
                          for g,v in before_results.items())
        if hasattr(self, "watch"):
            if getattr(self, "_watch_degraded", False) != degraded:
                changed = True
            self._watch_degraded = degraded
            if not degraded and (changed or results or self.watch.signature != signature):
                self.watch.observe(self.s, data, signature, results, manual=manual)
        # An expired reading can already look expired in both snapshots. Keep
        # the previous display labels, including the measured / inferred distinction.
        areas = {name: region_label(name, data) for name, row in data.items()
                 if row.get("_exit") or row.get("_region_name")}
        if not changed and quiet:
            changed = (areas != getattr(self, "_shown_node_areas", {})
                       or any((row.get("_exit") or row.get("_region_name")) and name not in areas
                              for name, row in old.items()))
        self._shown_node_areas = areas
        if changed or not quiet:
            self.group["values"] = route_group_options(data, "google", settings=self.s)
            self.sync_focused_node()
            self.render()
            if self.active_page == 2:
                self.refresh_route_settings()
        elif was_stale and self.active_page == 2 and self._settings_key == "routes":
            # The same list can reappear after an outage without a data diff.
            self.refresh_route_settings()
        status = getattr(getattr(self, "_hydration", None), "status", None)
        if status != getattr(self, "_shown_hydration", None):
            self._shown_hydration = status
            if self.active_page == 6 and hasattr(self, "source_hub"):
                self.source_hub.refresh()
            elif self.active_page == getattr(getattr(self, "inventory", None), "index", -1):
                self.inventory.refresh()
        return changed

    def accept(self, event):
        kind, generation, *args = event
        op = getattr(event, "job", None)
        if not isinstance(op, _Action):
            op = None
        read_at = getattr(event, "read_at", time.monotonic())
        if op is not None:
            if op is not getattr(self, "_probe_action", None):
                return
            # A startup ticket may upgrade an initially unknown profile once.
            # Only the existing versioned ticket can authorize that transition.
            upgraded = (args and isinstance(args[-1], _ProbeTicket) and args[-1].version == 1
                        and args[-1].startup is getattr(self, "_startup_regions", None)
                        and generation == self.generation and op.mode == self._ui_mode()
                        and self._valid_probe_session(args[-1].session))
            if not self._action_current(op) and not upgraded:
                self._end_feedback(op)
                if kind != "done":
                    return
                args.clear()
        if args and isinstance(args[-1], _ProbeTicket):
            ticket = args.pop()
            if (not self._valid_probe_session(ticket.session)
                    or (ticket.version and ticket.startup is not getattr(self, "_startup_regions", None))):
                if kind != "done":
                    return
                args.clear()  # Release the worker, without replaying an old offer.
        if op and kind in ("selection_stale", "worker_unavailable", "error", "snapshot_limited", "auto_bind_failed"):
            self._end_feedback(op, "未完成", error=True)
            if op.launch_kind == "manual":
                self._switch_views.resolve(op, None, read_at=read_at, failed=True)
            elif op.launch_kind in ("refresh", "measure", "auto_bind"):
                self._toast("probe", "操作未完成，请核对连接", "error", op)
        if kind == "done":
            if getattr(self, "active_worker_generation", None) != generation:
                return
            if op:
                self._end_feedback(op)
                self._probe_action = None
            self.active_worker_generation = None
            self.busy = False
            startup = getattr(self, "_startup_regions", None)
            if startup and startup.batch is not None:
                startup.interrupt(self.s, time.monotonic(), preempted=False)
                self.next_node_sync = min(self.next_node_sync, startup.next_read)
            if getattr(self, "_home_measuring", "") and generation != self.generation:
                self.display(f"{HOME_NAMES[self._home_measuring]} 复测已取消，设置发生变化。", "#deab22")
            self._home_measuring = ""
            self._refresh_home()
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
                    self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
                    self.display("设置已变化，已取消排队连接，请重新连接。", "#deab22")
                elif mode == "measure":
                    self.display("设置已变化，已取消排队测速，请重新点击「各组测速」。", "#deab22")
                elif mode == "refresh":
                    self.display("设置已变化，已取消排队刷新，请重新点击刷新。", "#deab22")
            if not self.busy and self.diagnostic_waiting and self.override_cancel is None:
                self.start_diagnostics(after_repair=self.diagnostic_repairing)
            elif args and generation == self.generation and not self.busy:
                if args[0] == "offer":
                    self._offer_recovery_node(args[1], args[2])
                elif args[0] == "recheck" and self.data.get(args[1].group, {}).get("now") == args[1].target:
                    self.launch_multi(probe_all=False, allow_switch=False, only_slot=args[1].slot)
            return
        if generation != self.generation:
            if kind == "quality_result" and len(args) > 10 and args[5]:
                self._quality_backoff(args[9], args[6], args[2], args[7], generation=generation, guard=args[10])
            if kind in ("auto_bound", "auto_bind_failed"):
                self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            return
        if kind == "selection_stale":
            # A temporarily unreadable origin is not a confirmed change of
            # profile. Only retain clicks made *after* confirmation began.
            waiting_until = self.quality_next_due if self._quality_waiting_for_profile() else None
            self._reset_subscriptions(new_session=False)
            self._discard_profile_state("订阅状态暂未确认，请重新自查。")
            if waiting_until is not None:
                self._quality_manual_requested = True
                self.quality_next_due = max(waiting_until, getattr(self, "_quality_blocked_until", 0))
            self.display("订阅已变化或暂时无法核实，正在刷新。请核对当前节点后再选择。", "#deab22")
            return
        if kind == "worker_unavailable":
            self.next_node_sync = time.monotonic() + 3
            if args and args[0] == "auto_bind":
                self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            self.display(WORKER_UNAVAILABLE, "#deab22")
            return
        if kind == "startup_profile":
            startup, source = args
            if startup is not None and startup is self._startup_regions:
                identity = getattr(source, "identity", None)
                session = self._quality_session()
                if identity is not None and len(session) == 4 and session[3] is None:
                    upgrade = _ProfileUpgrade(generation, session, startup, identity)
                    pending = getattr(self, "_pending_quota", None)
                    matched = pending and pending.current(generation, session, startup)
                    if matched and pending.identity != identity:
                        self._profile_conflict()
                        return
                    self._pending_quota = None
                    self._profile_upgrade = None if matched else upgrade
                    self._subscription_identity = identity
                note = startup.record_profile(source, time.monotonic())
                if note:
                    self.record("启动选点", note)
            return
        if kind == "audit":
            self.record(*args)
            return
        if kind == "snapshot_limited":
            retry = controller_backoff(self.s, 'snapshot')
            self.next_node_sync = time.monotonic() + retry
            self.display(f"控制器限流，{retry} 秒后重新读取节点。", "#deab22")
            return
        if kind == "error":
            self.monitor_retry_at = time.monotonic() + 15
            self.connection_stale = True
            self._priority_scope = None
            if hasattr(self, "protection"):
                self.protection.render()
            self._reset_subscriptions()
            self.runtime_next_due = 0
            if hasattr(self, "watch"):
                self.watch.reset()
            self._invalidate_evidence("连接中断，请重新连接后自查。")
            self.route_results.clear()
            self.sync_focused_node()
            self.hero_node_var.set(self.current or "连接失败")
            self.hero_delay_var.set("—")
            self.summary.set(f"{self.s.group or '未选择策略组'} · 控制器未连通")
            self._set_rail_state("连接失败", "danger")
            self.render()
            if self.active_page == 2 and self._settings_key == "routes":
                self.refresh_route_settings()
            focus = getattr(self, "_home_measuring", "")
            self.display(controller_failure_caption(args[0], independent=self.independent,
                                                    service=HOME_NAMES.get(focus, "")),
                         "#db4444" if focus else "gray")
        elif kind == "progress":
            self._set_rail_state(args[0], "warn")
            self.display(args[0], "#db4444")
        elif kind == "retest_moved":
            slot, latest = args
            self.apply_node_snapshot(latest, quiet=True)
            self.display(f"{HOME_NAMES[slot]} 当前出口已变化，未沿用旧结果，请复测。", "#deab22")
        elif kind == "domestic_error":
            if len(args) > 1 and not self._valid_probe_session(args[1]):
                return
            self.domestic_health.clear()
            retry = args[0] if args else 60
            self.domestic_retry_until = self.domestic_next_due = time.monotonic() + retry
            self.update_route_cards()
            # A late secondary probe must not cover the connection failure.
            if not self.connection_stale and (self.data or not self._home_failed_runtime):
                self.display(f"国产模型测速未完成，{retry} 秒后重试。", "#deab22")
        elif kind == "domestic_result":
            if len(args) > 3 and not self._valid_probe_session(args[3]):
                return
            self.domestic_health = dict(args[0])
            if hasattr(self, "watch"):
                requested = args[1] if len(args) > 1 else getattr(self, "_home_measuring", "")
                manual = requested == "domestic"
                self.watch.domestic(self.s, self.domestic_health, manual=manual)
                if manual:
                    passed = sum(bool(v.get("ok")) for v in self.domestic_health.values())
                    count = len(self.domestic_health)
                    failed = [domestic_probe_host(d) for d, v in self.domestic_health.items() if not v.get("ok")]
                    summary = f"国产模型复测完成 · {passed}/{count} 可达"
                    if failed:
                        summary += " · 待检查 " + "、".join(failed[:3])
                    if self._direct_timeout_suggestion():
                        summary += " · 可在国产测速项延长超时"
                    elif len(args) > 2 and args[2] and passed == count and count:
                        summary += " · 已刷新结果"
                    self.display(summary + " · 未更改直连规则", "#219b67" if passed == count and count else "#deab22")
            self.domestic_retry_until = 0
            self.domestic_next_due = time.monotonic() + 300
            self.update_route_cards()
        elif kind == "node_snapshot":
            if op and op.launch_kind == "sync" and hasattr(self, "_switch_views"):
                self._switch_views.pending_read(args[0], read_at)
            if (getattr(self, "_waiting_first_bind", False) and not self.s.group
                    and route_group_options(args[0], "google", settings=self.s)):
                self.accept(("bind_result", self.generation, args[0]))
                return
            if self.apply_node_snapshot(args[0], quiet=True):
                self._set_rail_state("策略组已同步", "success")
                self.summary.set(f"{self.s.group or '未选择策略组'} · 当前出口已同步")
                self.display(f"{self.s.group or 'FlClash'} · {self.current or '策略组已刷新'}", "#219b67")
        elif kind == "multi_result":
            if len(args) > 9 and not self._valid_probe_session(args[9]):
                self.next_node_sync = 0
                return
            data, results = args[:2]
            snapshot_error = args[2] if len(args) > 2 else ""
            scheduled = args[3] if len(args) > 3 else True
            skipped = args[4] if len(args) > 4 else 0
            focus = args[6] if len(args) > 6 else getattr(self, "_home_measuring", "")
            startup = bool(len(args) > 8 and args[8])
            repeat = bool(len(args) > 10 and args[10])
            settling = (not self.independent and not repeat
                        and time.monotonic() < getattr(self, "_reload_until", 0))
            transient = ("loading", "changed", "incomplete") if settling else ("loading", "changed")
            waiting = tuple(g for g, item in results.items()
                            if getattr(item, "issue", "") in transient
                            and not (startup or item.pending or snapshot_error))
            retry_groups = () if repeat else waiting
            if waiting:
                results = {g: item for g, item in results.items() if g not in waiting}
                for g in waiting:
                    self.route_results.pop(g, None)
                    self.record(g, f"{g} 的节点信息发生变化或尚未就绪，本轮结果已丢弃。")
            self.apply_node_snapshot(data, results, manual=not scheduled, degraded=bool(snapshot_error),
                                     current_only=bool(focus) and not (len(args) > 7 and args[7]))
            if self.generation != generation:
                self.next_node_sync = 0
                return
            now = time.monotonic()
            if waiting and repeat:
                # Still changing: no repeat loop or fabricated outage. A normal
                # scheduled poll may resume soon, even on an hourly interval.
                for g in waiting:
                    self.route_next_due[g] = now + 15
                self.next_node_sync = now + 3
                if not results:
                    self.summary.set("节点列表仍在更新")
                    message = "节点仍未就绪。监控组将在 15 秒后复查，手动组可稍后复测。请在「订阅」核对载入数量。"
                    self.display(message, "#deab22")
                    self.record("节点同步", message)
                    return
            if retry_groups:
                self._probe_refresh = _ProbeRefresh(retry_groups, focus, scheduled, _probe_profile(self), now + 45)
                self.next_node_sync = 0
                for g in retry_groups:
                    # A real controller limit still wins. First get a new
                    # snapshot before a second attempt with no write access.
                    self.route_next_due[g] = self._probe_refresh.deadline
                if not results:
                    self.summary.set("节点列表正在更新")
                    self.display("订阅节点尚未就绪，刷新后将自动复测，不切换节点。", "#deab22")
                    return
            self.group_retry_until = {g: t for g, t in self.group_retry_until.items() if t > now}
            for group, result in results.items():
                if result.retry_after and getattr(result, "issue", "") != "incomplete":
                    self.group_retry_until[group] = max(self.group_retry_until.get(group, 0), now + result.retry_after)
                # A failed startup restore tested only the saved exit. Keep the
                # current exit's original due time, including any existing backoff.
                if (startup and scheduled and not snapshot_error and not result.error and not result.retry_after
                        and not result.switch and not result.pending and result.values
                        and all(value is None for value in result.values.values())
                        and current_sample(data, self.s, result) is None):
                    continue
                if scheduled or result.retry_after or repeat:
                    policy = group_policy(self.s, group)
                    delay = policy["interval"] if not result.error else max(15, policy["interval"])
                    if getattr(result, "issue", "") in ("incomplete", "loading", "changed"):
                        delay = min(delay, 15)
                        self.next_node_sync = min(self.next_node_sync, now + 2)
                    self.route_next_due[group] = now + max(delay, result.retry_after)
            if snapshot_error:
                self.next_node_sync = now + 1
            self.next_run = self.earliest_due()
            failures = [result for result in results.values() if result.error]
            samples = {g: current_sample(data, self.s, item) for g, item in results.items()}
            unreachable = [g for g, value in samples.items() if value is not None and value[1] is None]
            unknown = sum(not item.error and samples[g] is None for g, item in results.items())
            problems = len(failures) + len(unreachable)
            switches = [result.switch for result in results.values() if result.switch]
            state = "多组监控中"
            if startup:
                pending_start = len(self._startup_regions.remaining) if self._startup_regions else 0
                state = "逐组核对启动地区" if pending_start else "启动地区已核对"
            elif repeat:
                state = "自动复测完成"
            elif not scheduled:
                state = "手动测速完成"
            self._set_rail_state("同步降级" if snapshot_error else "部分异常" if problems else
                                 "部分待确认" if unknown or skipped else state,
                                 "warn" if snapshot_error or problems or unknown or skipped else "success")
            self._set_patrol_summary(len(results), len(switches), problems, unknown, skipped)
            color = "#db4444" if problems else ("#deab22" if snapshot_error or unknown or skipped else "#219b67")
            summary = (f"巡检完成 · {len(results)} 组 · {len(switches)} 次切换"
                       if scheduled else f"手动测速完成 · {len(results)} 组")
            if repeat:
                summary = f"节点已刷新 · 自动复测 {len(results)} 组，未切换节点"
            exit_warning = ""
            if unreachable and not focus:
                names = [HOME_NAMES[k] for k, g in self.s.route_bindings.items()
                         if k in HOME_NAMES and g in unreachable]
                label = "、".join(names) if names else f"{len(unreachable)} 组"
                exit_warning = f" · {label} 当前出口测速未通过"
            if startup:
                summary = "启动地区已核对，保留当前节点。" if results else "启动时策略组不可用，未换点。"
                if switches:
                    areas = "、".join(dict.fromkeys(region(item.new,self.data) for item in switches))
                    summary = f"启动核对 · {len(switches)} 组已回到所选地区（{areas}）"
                if failures:
                    summary = (summary + " · " if switches else "启动核对 · ") + failures[0].error
                if pending_start:
                    summary += f" · 另有 {pending_start} 组待核对"
                self.summary.set(summary + exit_warning)
                if not snapshot_error:
                    self.next_node_sync = min(self.next_node_sync, now + 2)
            summary += exit_warning
            if unknown and not startup and not focus:
                summary += f" · {unknown} 组当前出口待确认"
            if skipped:
                summary += f" · 已跳过 {skipped} 个等待重试的组"
            if not scheduled and len(args) > 5 and args[5]:
                summary += f" · 国产测速 {args[5]} 秒后重试"
            if not scheduled and focus:
                if failures or snapshot_error:
                    summary = f"{HOME_NAMES[focus]} 复测未成功 · 未切换节点"
                elif results:
                    item = results.get(self.s.route_bindings.get(focus))
                    if item and samples.get(item.group) is not None:
                        _, elapsed = samples[item.group]
                        result_text = "超时" if elapsed is None else f"{elapsed} ms"
                        summary = f"{HOME_NAMES[focus]} 复测 · {result_text} · 未切换节点"
                        shown = self.route_results.get(item.group)
                        if shown and len(getattr(shown.values, "own", shown.values)) > len(item.values):
                            summary += " · 其余节点保留上次测速"
                        if elapsed is None:
                            color = "#db4444"
                    else:
                        summary, color = "未取得当前节点的结果，请稍后重试。", "#deab22"
                else:
                    summary, color = "策略组暂不可测，请核对最新绑定和运行状态。", "#deab22"
            elif not scheduled and any(self.s.route_bindings.get(slot) in results for slot in RELIABILITY_ROUTES):
                summary += " · Claude/Muse 仅测当前节点"
            if op and op.launch_kind == "measure":
                incomplete = bool(snapshot_error or failures or not results)
                self._end_feedback(op, "待核对" if incomplete else "测速完成", error=incomplete)
            self.display(
                summary
                + (f" · {len(retry_groups)} 组刷新后自动复测" if retry_groups else "")
                + (f" · {len(failures)} 组异常，请查看日志" if failures else "")
                + (f" · {snapshot_error}" if snapshot_error else ""),
                color,
            )
            if (not snapshot_error and not startup and not focus and not repeat
                    and not self.s.paused and hasattr(self, 'rescue')):
                from network_rescue import failed_slot
                failure = failed_slot(self.s, results)
                if failure:
                    self.rescue.request(failure, automatic=True)
            if switches and self.s.notify:
                first = switches[0]
                self._notify_tray(
                    f"{first.old} → {first.new}",
                    "已回到所选地区" if startup else "FlClash 已完成独立策略组自动切换",
                )
        elif kind == "auto_bind_failed":
            self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            self.select_page(3)
            self.show_diagnostics(error_report(
                "未能自动连接。请确认 FlClash 已启动，或在设置中手动测试控制器。", "settings"))
        elif kind == "auto_bound":
            address, secret, source, data, diagnose, *revision = args
            self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            if revision and revision[0] != self.form_revision:
                self.display("连接期间已修改输入，已保留新内容。请重新连接。", "#deab22")
                return
            fields = {k: v.get().strip() for k, v in self.fields.items() if k not in ("api", "secret")}
            if self.save(api=address, secret=secret, **fields):
                self._end_feedback(op, "已连接")
                self._toast("connect", "控制器已连接", "success", op)
                self._loading_form = True
                try:
                    self._conceal_secret()
                    self.fields["api"].set(address)
                    self.fields["secret"].set(secret)
                finally:
                    self._loading_form = False
                if self.form_timer:
                    self.root.after_cancel(self.form_timer)
                    self.form_timer = None
                self.dirty = False
                self.bind_source = source
                self.accept(("bind_result", self.generation, data))
                if diagnose == "routes":
                    self.start_diagnostics(routing_only=True)
                elif diagnose:
                    self.start_diagnostics()
        elif kind == "bind_result":
            data = args[0]
            setup_dual = len(args) > 1 and args[1]
            targeted = bool(len(args) > 2 and args[2])
            # Only a verified full override has restarted FlClash. Take the
            # original choices before first-bind inference can add any areas.
            startup = (StartupRegions(self.s, time.monotonic(), require_profile=True)
                       if setup_dual and not targeted else None)
            if setup_dual:
                # Even if the address and subscription names are unchanged,
                # cached measurements and route evidence predate this reload.
                self._reset_connection()
                self._reload_until = time.monotonic() + 30
                # Observe startup reconciliation before remembering any provisional exit.
                self._selection_memory_ready = False
            self.apply_node_snapshot(data)
            selectors = route_group_options(data, "google", settings=self.s)
            self.group["values"] = selectors
            self._waiting_first_bind = not selectors and not self.s.group
            source = self.bind_source or "本地 FlClash"
            if not targeted and not self.ensure_route_policies(selectors):
                self.refresh_route_settings()
                return
            if setup_dual:
                self._startup_regions = startup
                self._selection_memory_ready = not self.independent and CONFIG.exists()
                self.next_node_sync = 0  # pair a fresh proxy list with its subscription identity
            self.initial_pools = first_pool_readings(self.s, data, "覆写后" if setup_dual else "连接后")
            self.refresh_route_settings()
            self.route_next_due = {
                group: 0 for group in self.managed_group_names(data)
            }
            self.next_run = 0
            if targeted:
                # A single domestic rule repair is not the initial setup.
                # Even an empty policy or no selected group must be preserved.
                self.sync_focused_node()
                self.render()
                self.refresh_runtime(manual=False)
                self.display("已补齐 MiniMax 国内接口，正在复查。其余分流设置与测速勾选保持不变。", "#219b67")
                return
            if not selectors:
                self.current = ""
                self.values.clear()
                self.render()
                self._set_rail_state("等待策略组", "warn")
                self.display(f"已从 {source} 连接控制器，正在等待策略组。若一直为空，请核对 FlClash 订阅。", "gray")
                return
            chosen = self.s.group
            dual_groups = tuple(
                self.s.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])
                for slot in ("google", "codex", "claude", "muse")
            )
            if setup_dual and chosen not in selectors:
                chosen = next((group for group in dual_groups if group in selectors), "")
            if chosen not in selectors:
                for preferred in ("Antigravity 出站", "Codex 出站", "Claude 出站", "Muse 出站"):
                    if preferred in selectors:
                        chosen = preferred
                        break
                else:
                    chosen = selectors[0]
            # A late connection result must never replace an edited interval.
            if not self.save_group_timing(quiet=True):
                self.group.set(self.s.group)
                return
            saved_regions = dict(self.s.group_regions)
            policy = group_policy(self.s, chosen)
            regions = (
                tuple(self.s.regions) if chosen == self.s.group
                else tuple(policy["regions"]) if chosen in self.s.group_policies
                else tuple(saved_regions.get(chosen, ()))
            )
            if not regions and chosen not in saved_regions and chosen not in self.s.group_policies:
                regions = initial_regions(data, chosen, policy["mode"], settings=self.s)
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
            self._selection_memory_ready = not self.independent and CONFIG.exists()
            self._set_rail_state("策略组已同步", "success")
            timing = self._timing_status(policy)
            self.summary.set(f"{chosen} · 已连接 · {timing}")
            if setup_dual or all(group in selectors for group in dual_groups):
                # The subscription editor shows the new provider counts and
                # any missing-source remedy. Don't take that page away on bind.
                if not self.independent and getattr(self, "active_page", None) not in (5, 6):
                    self.select_page(0)
                self.display(
                    (f"已核验六路分流 · 「{chosen}」" if setup_dual else
                     f"已从 {source} 绑定「{chosen}」") + f" · {timing}",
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
            branch = data.get(origin, {}).get("now", "")
            selected = nested_node(data, origin, self.s) or branch
            pin_failed = False
            requested = context[1] if len(context) > 1 else (switch.new if switch else None)
            manual_launch = (op.launch_kind == "manual" if op else
                             bool(getattr(data, "manual", False) or (requested and switch)))
            if op and manual_launch and confirmed:
                pending = self._switch_views.receipts.get(op.operation_id)
                if (not pending or pending[1:] != (origin, requested) or selected != requested
                        or runtime_node_identity(data.get(requested, {})) != pending[0].source_token):
                    self._switch_views.resolve(op, None, read_at=read_at, failed=True)
                    self._end_feedback(op, "待核对", error=True)
                    self.next_node_sync = 0
                    self.display("来源或目标已变化，请刷新后核对当前节点。", "#deab22")
                    return
            manual = confirmed and selected and requested == selected and manual_launch
            prior = self.route_results.get(origin)
            if manual and getattr(prior, "pending", None):
                # A confirmed user choice supersedes a previously unconfirmed automatic switch.
                self.route_results.pop(origin)
            self.apply_node_snapshot(data)
            if manual:
                policy = group_policy(self.s, origin)
                if policy["pinned_node"] and policy["pinned_node"] != selected:
                    policy["pinned_node"] = selected
                    pin_failed = not self.save(confirmed_pin=origin,
                                               group_policies={**self.s.group_policies, origin: policy})
                    if not pin_failed:
                        self._remember_node_choices(data)
                    if not switch and not pin_failed:
                        note = f"「{origin}」已使用并锁定 {selected}"
                    self.update_route_cards()
                    if self.active_page == 2:
                        self.refresh_route_settings()
            if op and manual_launch:
                resolved = self._switch_views.resolve(op, data, read_at=read_at, confirmed=confirmed,
                                           failed=not confirmed and not requested, saved=not pin_failed)
                ok = resolved is not None and resolved.phase == "confirmed"
                self._end_feedback(op, "已切换" if ok else "待核对",
                                   error=not ok)
            elif op and op.launch_kind == "refresh":
                self._end_feedback(op, "已刷新")
                if hasattr(self, "_switch_views"):
                    self._switch_views.pending_read(data, read_at)
            if not confirmed:
                retry = controller_backoff(self.s, 'snapshot')
                self.next_node_sync = time.monotonic() + (retry or 0.8)
                if retry:
                    note = f"控制器限流，切换尚未确认，{retry} 秒后重新读取。"
            delay = self.hero_delay_var.get()
            state = "待回读" if not confirmed else "已同步"
            self._set_rail_state(state, "success" if confirmed else "warn")
            if confirmed and self.s.paused:
                state = "已同步 · 自动切换已暂停"
            selection = self._focused_pool(group_policy(self.s, self.s.group))
            areas = "、".join(selection.regions) or "未选择"
            group = self.s.group or '未选择策略组'
            short_state = '自动切换暂停' if confirmed and self.s.paused else state
            self._route_summary_widths = (
                f"{group} · {MODE_LABELS[active_mode(self.s)]} · {state} · 候选：{areas}",
                f"{group} · {short_state} · 候选：{areas}",
                f"{group} · {short_state}",
            )
            self.summary.set(self._route_summary_widths[0])
            color = "#deab22" if not confirmed else latency_color(
                self.values, self.current, group_policy(self.s, self.s.group)["threshold"])
            if switch:
                suffix = f" · {delay}" if origin == self.s.group and delay not in ("", "—") else ""
                via = f"（经 {branch}）" if selected != branch else ""
                note = f"已切换「{origin}」到 {selected}{via}{suffix}"
            if pin_failed:
                note += "。锁定记录保存失败，请核对设置。"
                color = "#deab22"
            if note:
                self.display(note, color)
            else:
                status = f"{self.s.group or '未选择策略组'} · {self.current or '未知节点'} · {delay} | {MODE_LABELS[active_mode(self.s)]} · {state}"
                self.display(status, color, tray_suffix=f" | 候选：{areas}")
            if switch and self.s.notify:
                self._notify_tray(selected, f"FlClash 已切换「{origin}」")
        elif kind == "quality_changed":
            if (getattr(self, "active_worker_generation", None) != generation
                    or self.last_launch_kind != "quality"):
                return
            if len(args) > 1 and not self._valid_probe_session(args[1]):
                self.next_node_sync = 0
                return
            manual = (getattr(self, "_manual_quality_run", None) == (generation, self._quality_session())
                      or getattr(self, "_quality_manual_requested", False))
            if not self.independent and _probe_profile(self) is not None:
                # A bare /proxies read cannot distinguish a new member from
                # another profile. Let the normal sync verify the profile
                # before lending the next scan the user's manual scope.
                self._profile_confirming = True
                self.next_node_sync = 0
            else:
                self.apply_node_snapshot(args[0])
            self._quality_manual_requested = manual
            self._quality_retry = None
            self.quality_pending = True
            self.quality_next_due = time.monotonic() + 15
            self.display("订阅节点已变化，本批结果已丢弃，15 秒后重新评估。", "#deab22")
        elif kind == "quality_result":
            self._accept_quality_batch(*args)

    def _valid_probe_session(self, session):
        return session == self._quality_session()

    def _expire_controller_limit(self):
        bound = getattr(self, "_quality_limit_instance", None)
        if bound is None or time.monotonic() >= getattr(self, "_quality_blocked_until", 0):
            return
        from egress_probe import controller_instance
        session = self._quality_session()
        current = session[4:] if len(session) > 4 else controller_instance(self.s)
        if current != bound:
            self._quality_blocked_until = 0
            self._quality_limit_instance = self._quality_retry = None
            self._retire_quality_limits()
            self.quality_next_due = 0

    def _retire_quality_limits(self):
        # Keep unrelated limits (ordinary patrol, inventory, user-initiated).
        deadlines = getattr(self, "group_retry_until", {})
        for group, (until, prior) in getattr(self, "_quality_limits", {}).items():
            if deadlines.get(group) == until:
                if prior:
                    deadlines[group] = prior
                else:
                    deadlines.pop(group, None)
        self._quality_limits = {}

    def _quality_backoff(self, session, plan, completed, retry, *, generation=None, guard=None):
        if (not session or not isinstance(retry, (int, float)) or not math.isfinite(retry) or retry <= 0
                or session[:2] != (self.s.api, hash(self.s.secret))):
            return
        current = (generation in (None, self.generation) and self._valid_probe_session(session))
        if guard and (guard.instance != guard.runtime() or (not current and guard.instance is None)):
            return
        if not current and (not guard or not guard.instance):
            return
        until = time.monotonic() + min(900, retry)
        self._quality_blocked_until = max(getattr(self, '_quality_blocked_until', 0), until)
        self._quality_limit_instance = guard.instance if guard else None
        if not current or not 0 <= completed < len(plan):
            return
        if plan != self._quality_plan(self._quality_groups(background=getattr(self, "_quality_background", False))):
            return
        limits = self.__dict__.setdefault("_quality_limits", {})
        for _, group in plan[completed][1]:
            prior = self.group_retry_until.get(group, 0)
            if until > prior:
                old, base = limits.get(group, (None, prior))
                limits[group] = (until, base if old == prior else prior)
                self.group_retry_until[group] = until

    def _accept_quality_batch(self, signature, results, completed, total, url, error, plan, retry=0,
                              previous=(), session=None, guard=None):
        if guard and not guard(self.data):
            if self._valid_probe_session(session):
                self._quality_retry = None
                self.quality_pending = True
                self.next_node_sync = 0
                self.quality_next_due = time.monotonic() + 15
                self.display("来源已变化或暂未核实，已隔离本批结果。", "#deab22")
            return
        if error:
            retry = min(900, retry)
            self._quality_backoff(session, plan, completed, retry, guard=guard)
        if session and not self._valid_probe_session(session):
            return  # Never displace a newer session's retry plan.
        background = getattr(self, "_quality_background", False)
        if (signature != self.quality_signature or (plan and (plan != self._quality_plan(self._quality_groups(background=background))
                              or signature != subscription_signature(self.data, self.s.route_bindings)))):
            self.quality_next_due = time.monotonic() + 15
            self._quality_retry = None
            return
        finished = set(previous)
        if not error:
            self._quality_deferred_count = (getattr(self, "_quality_deferred_count", 0)
                                            + getattr(results, "deferred_count", 0))
        scan = getattr(self, "_quality_scan", None)
        if scan is None:
            scan = self._quality_scan = Scan()
        from quality import quality_url_hash
        accepted = {}
        for (route, node), result in results.items():
            if (result.status not in ("success", "timeout", "failed")
                    or (result.status == "success" and
                        (type(result.delay) is not int or not 0 < result.delay <= 600000))
                    or (plan and quality_url_hash(result.url) != url)):
                if not error:
                    self.quality_skip_count += 1
                    scan.add(route, node, "skipped")
                continue
            scan.add(route, node, result.status)
            accepted[route, node] = result
            self.quality_store.record(
                route, self.data.get(node, {}).get("provider-name", ""), node, result.url,
                result, signature, node_fingerprint(self.data.get(node, {})), source="full",
            )
            finished.add(node)
        if results:
            self.schedule_quality_save()
            self._quality_cache = None
        self._quality_retry = ((signature, plan, session), completed, tuple(sorted(finished)) if error else ())
        self._quality_retry_guard = guard
        if error == "本批暂无有效读数。":
            self._quality_empty_attempts = getattr(self, "_quality_empty_attempts", 0) + 1
        elif not error:
            self._quality_empty_attempts = 0
        self.quality_progress = {"completed": completed, "total": total, "current": url}
        # A paused shard already has verified results. A retry returns only the
        # missing names, and must not give earlier samples a new timestamp.
        if accepted and hasattr(self, "watch") and not getattr(self, "_watch_degraded", False):
            self.watch.assess(self.s, self.data, signature, accepted, batch=scan, partial=bool(error))
        if not error:
            current = {slot: nested_node(self.data, group, self.s) or self.data.get(group, {}).get('now')
                       for slot, group in self.s.route_bindings.items()}
            for batch in scan.finish_batch(current):
                self._health_event("quality", batch.state, batch)
        if error:
            self._health_event("quality", "paused")
            self.quality_pending = True
            now = time.monotonic()
            self.quality_next_due = max(now + max(120, retry), getattr(self,'_quality_blocked_until',0))
            saved = f"本批已保留 {len(finished)} 个节点的样本，" if finished else ""
            self.display(f"质量评估暂停，{saved}{math.ceil(max(120, retry))} 秒后续测。{error}", "#db4444")
        elif completed >= total:
            self._quality_retry = None
            if any(batch.tested for batch in scan.batches):
                self.quality_last_full_scan = datetime.now()
            pending_manual = getattr(self, "_quality_manual_requested", False)
            self.quality_pending = pending_manual
            interval = 3600 if self.root.state() in ("withdrawn", "iconic") else 1800
            self.quality_next_due = time.monotonic() + (1 if pending_manual else interval)
            skipped = self.quality_skip_count
            summary = scan.summary()
            if self._quality_deferred_count:
                summary += f" · 延后 {self._quality_deferred_count} 项"
            failed = [b for b in scan.batches if b.none_reachable]
            # Keep the original batch totals. Only a still-current failure
            # can identify the exit for a warning or an automatic review.
            missed = []
            for slot, node in scan.failed_current.items():
                if current.get(slot) != node:
                    continue
                if hasattr(self, 'watch'):
                    group = self.s.route_bindings[slot]
                    policy = group_policy(self.s, group)
                    trail = matching_trail(self.watch, signature, slot, self.data, group, policy)
                    point = trail.assessment if trail else None
                    if (getattr(self, '_watch_degraded', False) or not point or point.value is not None
                            or not point.fresh(policy, time.time(), time.monotonic())):
                        continue
                missed.append(slot)
            if missed:
                summary = "、".join(HOME_NAMES[k] for k in missed) + " 当前出口未连通 · " + summary
            if not any(batch.tested for batch in scan.batches) or any(
                    batch.skipped and not batch.success for batch in scan.batches):
                self.display(f"质量评估无法判定 · {summary} · 缺少有效读数，请稍后复测", "#deab22")
            elif failed or any(b.sparse for b in scan.batches):
                label = "本次可达" if failed else "仅少数节点可达"
                self.display(f"{label} · {summary} · Ctrl+F8 网络急救", "#db4444" if failed else "#deab22")
                if self.independent and hasattr(self, "rescue") and not self.s.paused:
                    enabled = {slot for slot, group in self.s.route_bindings.items()
                               if slot in ("google", "codex", "other") and group
                               and group_policy(self.s, group)["monitor_enabled"]}
                    enabled.difference_update(scan.failed_current.keys() - set(missed))
                    slot = scan.review_slot(enabled, current)
                    if slot:
                        self.rescue.request(slot, automatic=True)
            elif missed:
                self.display(f"{summary} · 可复测本组", "#db4444")
            elif skipped:
                self.display(f"质量评估 · {summary} · {skipped} 项缺少有效读数", "#deab22")
            elif any(b.success < b.total for b in scan.batches):
                self.display(f"部分节点未连通 · 本次可达 {summary} · 未切换节点", "#deab22")
            else:
                self.display(f"质量评估完成 · 可达 {summary} · 未切换节点", "#219b67")
        self.render()

    def _expire_references(self, now):
        results = getattr(self, 'route_results', None)
        if not results or self.connection_stale:
            return
        if any(now >= getattr(result.values, 'expires', float('inf')) for result in results.values()):
            self.route_results = reconcile_group_measurements(self.data, results, {}, settings=self.s)
            self.sync_focused_node()
            self.render()

    def tick(self):
        """Keep the pump alive even if one event fails or an upgrade is declined."""
        try:
            # A native restore can coalesce the root Map notification.
            if getattr(self, "_visual_hidden", False) and self.root.winfo_viewable():
                self._map_visuals(None)
            self._check_disk_policy(time.monotonic())
            for _ in range(64):
                try:
                    event = self.events.get_nowait()
                except queue.Empty:
                    break
                self._handle_event(event)
                if self.closing:
                    return
            if getattr(getattr(self, "file_source", None), "token", None):
                self.file_source.check(auto=True)
            if hasattr(self, "proxy_bar"):
                self.proxy_bar.refresh()
            if hasattr(self, 'rescue'):
                self.rescue.tick(time.monotonic())
            self._schedule_background()
            if hasattr(self, 'traffic') and not getattr(self, '_visual_hidden', False):
                self.traffic.poll(self)
            if hasattr(self, 'inventory'):
                now = time.monotonic()
                if self.inventory.probe.expire(now) and not self.connection_stale:
                    self.sync_focused_node()
                    self.render()
                self._expire_references(now)
        except Exception as exc:
            # Report the exception class only. Request URLs and profile content
            # must never be echoed into the UI or the exportable log.
            self.monitor_retry_at = time.monotonic() + 15
            message = f"本次操作未完成（{type(exc).__name__}），请运行一键自查。"
            self.record("监控器", message)
            self.display(message, "#db4444")
        finally:
            if not self.closing:
                self._tick_job = self.root.after(180, self.tick)

    def _handle_event(self, event):
        job = getattr(event, "job", None)
        if isinstance(job, _Action) and event[0] == "action":
            if event[1] not in ("show", "exit") and not self._action_current(job):
                return
        if isinstance(job, _Action) and event[0] in (
                "override_stage", "override_written", "override_progress", "override_done",
                "override_error", "client_ready", "resident_result"):
            if job is not getattr(self, "_override_action", None) or job.mode != self._ui_mode():
                return
            if event[0] not in ("override_progress", "override_written"):
                self._override_receipt(job, event)
                if event[0] in ("override_stage", "resident_result"):
                    return
        if event[0] == 'rescue_result':
            self.rescue.finish(*event[1:])
            return
        if event[0] == 'exit_geo':
            self.inventory.geo.finish(*event[1:])
            return
        if event[0] == 'inventory_probe':
            probe = self.inventory.probe
            complete = event[2] == 'finished' and probe.job is event[1]
            probe.finish(*event[1:])
            if complete and not self.closing and not self.connection_stale:
                self.sync_focused_node()
                self.render()
            return
        if event[0] == "file_source":
            self.file_source.done(*event[1:])
            return
        if event[0] == "proxy_changed":
            self.proxy_bar.done(*event[1:])
            return
        if event[0] == "app_traffic":
            self.app_routes.watch.accept(*event[1:])
        elif event[0] == "app_routes":
            self.app_routes.accept(*event[1:])
        elif event[0] == "diagnostics_done":
            _, generation, revision, report, *origin = event
            job = origin[1] if len(origin) > 1 else None
            if not self.diagnostic_busy or job is not getattr(self, "_diagnostic_job", None):
                return
            self._diagnostic_job = None
            request = getattr(self, "_repair_request", None)
            self._repair_request = None
            self.diagnostic_busy = False
            comparison = getattr(self, "_repair_comparison", None) if self.diagnostic_repairing else None
            self._repair_comparison = None
            self.diagnostic_repairing = False
            self._set_diagnostic_selection_enabled(True)
            self.runtime_next_due = 0
            self._set_quick(text="一键自查" if CONFIG.exists() else "一键连接", state="normal")
            previous = origin[0] if origin else None
            same_controller = previous is not None and (previous.api, previous.secret) == (self.s.api, self.s.secret)
            if getattr(self, "_active_service", ""):
                self._finish_service_check(self._active_service, report, previous,
                                           generation != self.generation or revision != self.runtime_revision)
                return
            if (report.stale or (previous is not None and not same_controller)
                    or generation != self.generation or revision != self.runtime_revision or
                    getattr(self, "_diagnostic_revision", self.evidence_revision) != self.evidence_revision):
                if same_controller:
                    report = self._record_diagnostic_limits(report, origin=previous)
                reason = ("检测期间配置、规则或节点发生变化，仅供回顾。请重新自查。" if same_controller else
                          "控制器已切换，已丢弃原连接的结果。请重新自查。")
                self.show_diagnostics(report.expired(reason, keep_details=same_controller))
                return
            if comparison:
                report = replace(report, review=comparison.result(report))
            if report.evidence:
                if self.leak_fingerprint and report.evidence != self.leak_fingerprint:
                    self._invalidate_evidence("自查已读取新的节点或规则。")
                self.leak_fingerprint = report.evidence
            self.show_diagnostics(report)
            if request:
                self._finish_repair_scan(request, self.diagnostic_report)
        elif event[0] == "override_written":
            self._last_override_evidence = event[1]
        elif event[0] == "override_progress":
            self._client_progress = event[1]
            self.display(event[1], "gray")
        elif event[0] in ("client_ready", "client_cancelled", "client_failed"):
            self._end_client_change()
            self._pending_minimax = self.pending_applied_domestic_domains = None
            self.pending_domestic_rules_verified = False
            if event[0] == "client_ready":
                self._client_ready(*event[1:])
                if hasattr(self, "app_routes"):
                    self.app_routes.reload(reset=True)
            else:
                if event[2]:
                    self._reset_connection()
                self.next_node_sync = self.runtime_next_due = 0
                self.display(event[1], "#deab22" if event[0] == "client_cancelled" else "#db4444")
                self.record("FlClash", event[1], normal=event[0] == "client_cancelled")
        elif event[0] == "egress_result":
            self._finish_egress(*event[1:])
        elif event[0] in ("override_done", "override_error"):
            mini_base = getattr(self, "_pending_minimax", None)
            self._pending_minimax = None
            self._end_client_change()
            # An unsuccessful check or cancellation can follow a successful
            # config write and a real client restart. Discard the old evidence.
            receipt = event[-1] if isinstance(event[-1], _OverrideState) else _OverrideState()
            if receipt.refresh:
                self._reset_connection()
                self._hydration = HydrationGuard()
                if receipt.restored:
                    self.save(domestic_rules_verified=False, applied_domestic_domains=())
            if event[0] == "override_error":
                self._repair_comparison = None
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
                if (len(event) == 4 and event[3] and self.pending_applied_domestic_domains == ()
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
                update_mini_form = False
                if mini_base is not None:
                    if (mini_base != self.s.domestic_domains
                            or self.pending_applied_domestic_domains != (*mini_base, MINIMAX_API)):
                        self.pending_applied_domestic_domains = None
                        self.pending_domestic_rules_verified = False
                        self.diagnostic_waiting = self.diagnostic_repairing = False
                        self._set_diagnostic_selection_enabled(True)
                        self._invalidate_evidence("直连清单已改变，请重新自查。")
                        self.display("分流已写入，但本地清单已变化，未覆盖新的设置。请重新自查。", "#deab22")
                        return
                    update_mini_form = parse_domain_text(self.domestic_domains_var.get()) == mini_base
                    changes["domestic_domains"] = self.pending_applied_domestic_domains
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
                if mini_base is not None:
                    if update_mini_form:
                        self._loading_domains = True
                        try:
                            self.domestic_domains_var.set(", ".join(self.s.domestic_domains))
                        finally:
                            self._loading_domains = False
                    self._refresh_domestic_probe_vars()
                    self.update_domain_status()
                self._loading_form = True
                try:
                    self.fields["api"].set(api)
                    self.fields["secret"].set(secret)
                    self._conceal_secret()
                finally:
                    self._loading_form = False
                self.accept(("bind_result", self.generation, data, True, mini_base is not None))
                if self.diagnostic_waiting and not self.busy:
                    self.start_diagnostics(after_repair=self.diagnostic_repairing)
                if receipt.subscriptions:
                    text = receipt.warning or "附加订阅已更新，FlClash 已重连。正在刷新节点并恢复巡检。"
                    self.record("附加订阅", text, normal=not receipt.warning)
                    self.display(text, "#deab22" if receipt.warning else "#219b67")
                    if hasattr(self, "app_routes"):
                        self.app_routes.reload()
                    return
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
                    f"其他流量：{bindings.get('other')}" + (f"\n\n{event[2]}" if event[2] else ""),
                    parent=self.root,
                )
            if hasattr(self, "app_routes"):
                self.app_routes.reload()
        elif event[0] == "subscriptions":
            self._accept_subscriptions(*event[1:])
        elif event[0] == "runtime_loaded":
            _, generation, revision, manual, data, proxy, rules, err, *quota = event
            job = quota[3] if len(quota) > 3 else None
            if job is not getattr(self, "_runtime_job", None):
                return
            self._runtime_job = None
            self.runtime_loading = False
            if hasattr(self, "protection") and self.protection.checking:
                self.protection.checking = False
                self.protection.render()
            if (generation != self.generation or revision != self.runtime_revision
                    or (job is not None and not self._valid_probe_session(job[1]))):
                self.runtime_next_due = 0
                return
            if len(quota) > 1 and quota[1] and quota[1] != self.quality_signature:
                self.runtime_next_due = 0
                return
            if err or not quota:
                self._reset_subscriptions(keep_confirmation=True)
            elif quota[0] is not None:
                # Legacy combined replies supersede any in-flight local read.
                self._subscription_request = None
                self._subscription_due = 0.
                self._home_subscription = quota[0]
            elif manual:
                self._subscription_due = 0.
            if hasattr(self, "app_routes"):
                self.app_routes.check_runtime(data, rules)
            if err:
                hint = (WORKER_UNAVAILABLE if err == WORKER_UNAVAILABLE else
                        controller_failure_caption(err, independent=self.independent))
                # The inline row has the same two lines as a successful
                # read. Keep long transport details in the redacted log.
                status = f"运行状态读取失败\n{hint}"
                if manual or not self._home_failed_runtime or self.runtime_status_var.get() != status:
                    self.record("运行状态", err)
                self._unconfirmed_runtime("运行状态读取失败，请重新自查。", status)
                if manual:
                    self.display(hint, "#db4444")
            else:
                previous_state = (self.runtime.get("mode"), self.active_other_target(), self.route_conflicts)
                self.live_rules = rules
                self.live_other_target = match_target(rules) if rules is not None else ""
                self.apply_runtime(data, proxy, strict=quota[2] if len(quota) > 2 else None)
                if self.protection.unconfirmed or manual:
                    self.protection.rechecked(self._strict_route, manual=manual)
                self._observe_evidence()
                self.update_live_route_conflicts()
                startup = getattr(self, "_startup_regions", None)
                if startup:
                    startup.rules_ready(time.monotonic(), self.route_evidence)
                    self.next_node_sync = min(self.next_node_sync, startup.next_read)
                if (previous_state != (self.runtime.get("mode"), self.active_other_target(), self.route_conflicts)
                        and self.busy and self.last_launch_kind == "multi"
                        and not (self.pending and self.pending[0] == "manual")):
                    self.invalidate()
                self.update_route_cards()
                if self.active_page == 2:
                    self.refresh_route_settings()
                if manual:
                    self.display("本机内核运行状态已刷新" if self.independent else "FlClash 运行状态已刷新", "#219b67")
                self._refresh_mode_desc()
        elif event[0] == "runtime_changed":
            _, generation, revision, data, message, err, *extra = event
            self.runtime_busy = False
            change = extra[1] if len(extra) > 1 else None
            if generation != self.generation or revision != self.runtime_revision:
                self.runtime_next_due = 0
                if change:
                    self.protection.clear()
                    self._unconfirmed_runtime("连接或设置已变化，请重新核对。", "操作结果待确认 · 正在重新读取")
                    self.refresh_runtime(manual=False)
                return
            if err:
                self.runtime_next_due = 0
                self._unconfirmed_runtime("运行配置回读失败，请重新核对。", "运行设置待核验 · 正在重新读取，请以刷新结果为准")
                self._health_event("runtime", extra[2] if len(extra) > 2 else "unknown")
                if change:
                    self.protection.failed(err, change)
                self.display(f"运行设置未确认，正在重新读取。{err}", "#db4444")
                self.refresh_runtime(manual=False)
            else:
                self.live_rules = None
                self.live_other_target = ""
                self.apply_runtime(data, read_windows_proxy_state(), strict=extra[0] if extra else None)
                self._health_event("runtime", "ok")
                if change:
                    self.protection.complete(change, self._strict_route)
                self._observe_evidence()
                self.update_live_route_conflicts()
                self.update_route_cards()
                self.runtime_next_due = 0
                self.refresh_runtime(manual=False)
                self.display(message, "#219b67")
        elif event[0] == "github_account":
            _, seq, state = event
            if seq == self._github_seq and self.s.use_github_cli and not self.closing:
                self._set_github_state(state)
        elif event[0] == "update_checked":
            if isinstance(event, _JobEvent) and event.job is not getattr(self, "_update_job", None):
                return
            self._update_job = None
            _, manual, info, err, *origin = event
            self.updating = False
            self.update_btn.configure(state="normal")
            if len(origin) > 1 and origin[1] is not None and origin[1] != self._github_seq:
                self.display("账号选项已变化，已忽略旧的检查结果。请重新检查更新。", "#deab22")
                return
            if origin and origin[0] != self.s.update_repo.strip():
                self.display("仓库设置已变化，已忽略之前的检查结果。请重新检查更新。", "#deab22")
                return
            account_note = ""
            if manual and self.s.use_github_cli:
                used_account = len(origin) > 1 and origin[1] is not None and self._github_state.code == "ok"
                if not used_account:
                    account_note = "\n本次使用免登录查询。可在「设置」刷新账号额度。"
            if err:
                if manual:
                    self.display(f"检查更新失败：{err}", "gray")
                    messagebox.showwarning("检查更新失败", err, parent=self.root)
            elif info is None:
                self._set_update_notice()
                if manual:
                    self.display(f"本次未发现更新 · 当前 v{APP_VERSION}", "#219b67")
                    messagebox.showinfo("检查更新", f"当前版本 v{APP_VERSION}，本次未发现更新。" + account_note,
                                        parent=self.root)
            else:
                self._set_update_notice(info.tag)
                if not manual:
                    return
                notes = info.notes
                if len(notes) > 400:
                    notes = notes[:400] + "…"
                self.root.deiconify()
                self.root.lift()
                problem = self._update_problem(info)
                if problem:
                    self.display(problem, "#deab22")
                    messagebox.showwarning(
                        "暂时无法一键更新",
                        problem + "\n\n如需手动核对，请在「设置 → 更新」中点「打开 GitHub 发布页」。",
                        parent=self.root,
                    )
                    return
                blocked = self._change_blocked()
                if blocked:
                    self.display(blocked, "#deab22")
                    messagebox.showinfo(f"{info.tag} 可用", blocked + " 完成后请重新检查更新。", parent=self.root)
                    return
                if not getattr(sys, "frozen", False):
                    question = "当前为源码模式，是否仅下载并校验新版本？"
                else:
                    channel = "安装版" if info.is_installer else "便携版"
                    question = f"是否下载并校验{channel}更新？完成后会重启监控器，保留已有配置。"
                ok = messagebox.askyesno(
                    "发现新版本",
                    f"检测到新版本 {info.tag}（当前 v{APP_VERSION}）" + account_note + "\n\n"
                    + (f"{notes}\n\n" if notes else "")
                    + f"{info.asset_name}\n已从 GitHub 获取对应的 SHA-256，下载后将核对文件。\n\n"
                    + question,
                    parent=self.root,
                )
                if ok:
                    if len(origin) > 1 and origin[1] is not None and origin[1] != self._github_seq:
                        self.display("账号选项已变化，请重新检查更新。", "#deab22")
                        return
                    if origin and origin[0] != self.s.update_repo.strip():
                        self.display("仓库已变化，请重新检查更新。", "#deab22")
                        return
                    self.start_upgrade(info)
        elif event[0] == "update_progress":
            if isinstance(event, _JobEvent) and event.job is not getattr(self, "_update_job", None):
                return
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
            if isinstance(event, _JobEvent) and event.job is not getattr(self, "_update_job", None):
                return
            self._update_job = None
            _, info, path_str, err, *origin = event
            self.updating = False
            self.downloading_update = False
            self.update_btn.configure(state="normal")
            self.update_bar.pack_forget()
            if origin and origin[0] != self.s.update_repo.strip():
                self.display("下载期间仓库已变化，未安装更新。请重新检查更新。", "#deab22")
                return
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
        elif event[1] == "rescue":
            self.open_rescue()
        elif event[1] == "rescue_tool":
            from standalone.proxy import launch_network_rescue
            from standalone.sources import Problem
            try:
                launch_network_rescue()
            except Problem as exc:
                self.root.deiconify()
                self.display(str(exc), "#db4444")
        elif event[1] == "diagnostics":
            self.quick_action()
        else:
            self.launch_multi(allow_switch=False)

    def _schedule_background(self):
        now = time.monotonic()
        self._poll_subscriptions(now)
        connected = (not self.config_read_failed and not self.egress_busy
                     and not self.diagnostic_repairing and not getattr(self, "_recovery_confirming", False)
                     and CONFIG.exists())
        startup = getattr(self, "_startup_regions", None)
        if startup and not startup.active(now) and not self.busy:
            self._startup_regions = startup = None
            self._pending_quota = self._profile_upgrade = None
        can_probe = connected and not controller_backoff(self.s, 'snapshot')
        # An unrelated startup region can wait indefinitely for an empty
        # provider. A verified, read-only retry has its own validity checks
        # and must still run or expire while that other group is pending.
        if (getattr(self, "_probe_refresh", None) and can_probe
                and now >= self.monitor_retry_at):
            self._resume_probe(now)
        if (startup and startup.pending and can_probe and not self.closing and not self.pending
                and not self.busy and not self.runtime_busy and not self.runtime_loading
                and not self.diagnostic_busy and not self.diagnostic_waiting and not self.updating
                and not self.connection_stale and not self._home_failed_runtime and not self.dirty
                and now >= self.monitor_retry_at and self.override_cancel is None
                and self.runtime.get("mode") == "rule" and self.live_rules is not None):
            groups = startup.take(self.s, now, self.route_evidence, self.group_retry_until)
            self.next_node_sync = min(self.next_node_sync, startup.next_read)
            if groups:
                self.launch_multi(probe_all=False, groups=groups, startup=True)
        if (can_probe and now >= getattr(self, "_next_limit_check", 0)
                and getattr(self, "_quality_limit_instance", None) is not None):
            self._next_limit_check = now + 2
            self._expire_controller_limit()
        if (can_probe and self.override_cancel is None and not self.busy and not getattr(self, "_probe_refresh", None)
                and not self.runtime_busy and not self.diagnostic_busy
                and now >= max(self.quality_next_due, self.monitor_retry_at, self._quality_blocked_until)):
            self.launch_quality_evaluation(automatic=True)
        if (connected and not self.runtime_busy and self.override_cancel is None
                and now >= self.runtime_next_due and not self.diagnostic_busy):
            self.refresh_runtime()
        if (can_probe and self.override_cancel is None and not self.busy and not self.runtime_busy
                and not self.diagnostic_busy and now >= self.monitor_retry_at):
            due = self.due_groups()
            domestic_due = (
                now >= max(self.domestic_next_due, self.domestic_retry_until) and bool(domestic_probe_targets(self.s))
            )
            if startup:
                reserved = startup.reserved
                due = tuple(group for group in due if group not in reserved)
            if getattr(self, "_profile_confirming", False):
                # A due group still belongs to the old profile. Poll the new
                # controller snapshot first, observing retries and backoff.
                if now >= self.next_node_sync:
                    self.launch("sync")
            elif (startup or getattr(self, "_probe_refresh", None)) and now >= self.next_node_sync:
                self.launch("sync")
            elif startup and (startup.waiting_first_sync(now) or (startup.pending and self.runtime_loading)):
                # Let FlClash restore its saved selection before a slow poll of all routes.
                pass
            elif due or domestic_due:
                self.launch_multi(probe_all=False, groups=due)
            elif now >= self.next_node_sync:
                self.launch("sync")
        second = int(now)
        if getattr(self, "_visual_hidden", False):
            self.next_run = self.earliest_due()
            return
        if second != self._last_clock_second:
            self._last_clock_second = second
            remaining = tuple(math.ceil(route_cooldown_remaining(self.s, slot)) for slot in RELIABILITY_ROUTES)
            if remaining != self._last_clock_state:
                self._last_clock_state = remaining
                self.update_route_cards()
            if getattr(self, "active_page", None) == 4:
                self._refresh_observation()
            elif getattr(self, "active_page", None) == 5:
                self._refresh_home()
            self.next_run = self.earliest_due()
            self._refresh_countdown(now)

    def _refresh_countdown(self, now):
        group = self.s.group
        slot = self.route_for_group(group)
        policy = group_policy(self.s, group)
        remaining = math.ceil(route_cooldown_remaining(self.s, slot))
        if self.config_read_failed:
            label = "配置待读取"
        elif self.override_cancel is not None:
            label = "正在重连 FlClash" if not self.override_cancel.is_set() else "正在结束操作"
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
        elif not policy["monitor_enabled"] or group not in self.s.known_bindings.values():
            label = f"{group} · 仅手动测速"
        elif remaining:
            label = f"{group} · 暂停探测 {remaining} 秒"
        elif slot in self.route_conflicts:
            label = f"{group} · 绑定待应用"
        elif self.group_retry_until.get(group, 0) > now:
            label = f"{group} · {math.ceil(self._next_group_due(group) - now)} 秒后重试"
        elif group not in self.data:
            label = f"{group} · 等待加载"
        else:
            due = self.route_next_due.get(group, 0)
            state = "仅测速"
            if policy["pinned_node"]:
                state = "节点锁定"
            elif policy["auto_switch_enabled"] and route_policy_support(self.data, slot, group)[1]:
                finding = self.route_evidence.get(slot)
                state = ("总开关已关闭" if self.s.paused else
                         ("同机备用" if policy.get("ssh_pair") else "自动切换")
                         if finding and finding.level == "ok" else "规则待核验")
            seconds = max(0, math.ceil(due - now))
            when = f"{seconds} 秒后巡检" if seconds else "即将巡检"
            label = f"{group}\n{when} · {state}"
        if self.countdown.get() != label:
            self.countdown.set(label)


def run_single(factory=None, event_name=None):
    # 同一登录会话共用一个自动复位事件。已有实例通过事件唤起设置窗口。
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.SetEvent.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateEventW(None, False, False, event_name or r"Local\FlClashMonitor.Show.3E438C16")
    already_running = ctypes.get_last_error() == 183
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    upgrade_request = root = None
    try:
        silent_restart = os.environ.pop("FLCLASHMONITOR_SILENT_RESTART", "") == "1"
        if already_running:
            if not silent_restart and not os.environ.get("FLCLASHMONITOR_UPGRADE"):
                kernel.SetEvent(handle)
            return
        if getattr(sys, "frozen", False):
            upgrade_request = kernel.CreateEventW(None, False, False, upgrade_event_name(sys.executable))
        enable_dpi()
        root = tk.Tk()
        root.monitor_app = (factory or App)(root)

        def receive_activation():
            if upgrade_request and kernel.WaitForSingleObject(upgrade_request, 0) == 0:
                root.monitor_app.request_installer_exit()
                if root.monitor_app.closing:
                    return
            if kernel.WaitForSingleObject(handle, 0) == 0:
                root.deiconify()
                root.lift()
                root.attributes("-topmost", True)
                root.after_idle(lambda: root.attributes("-topmost", False))
                root.focus_force()
            root.after(150, receive_activation)

        root.after(150, receive_activation)
        if getattr(root.monitor_app, "_portable_start", None):
            root.after_idle(lambda: root.after(5000, root.monitor_app._confirm_portable_start))
        root.mainloop()
        return root.monitor_app.restart_in_other_mode
    finally:
        try:
            # A replacement instance must not clear a still-running core's files.
            cleanup = root.__dict__.get('_monitor_cleanup') if root is not None else None
            if cleanup:
                cleanup()
        finally:
            if upgrade_request:
                kernel.CloseHandle(upgrade_request)
            kernel.CloseHandle(handle)


def offline_check():
    """Exercise the packaged runtime before any single-instance or user-state access."""
    stage = 10
    try:
        interp = tk.Tcl()  # no Tk windows, titlebar or desktop access
        if not interp.call("package", "present", "Tcl"):
            return stage
        stage = 11
        if render_app_icon(size=32).size != (32, 32):
            return stage
        stage = 12
        raw = {"group": "offline", "regions": ["日本"], "secret": "offline-fixture-key"}
        cfg = decode_config(json.dumps(raw).encode())
        policy = group_policy(cfg, cfg.group)
        if policy["auto_switch_enabled"] or len(cfg.known_bindings) != len(ROUTE_ORDER):
            return stage
        stage = 13
        script = override_script_text(cfg)
        if "function main(config)" not in script or any(
                name not in script for name in cfg.known_bindings.values() if name != "DIRECT"):
            return stage
        stage = 14
        nodes = {"offline": {"type": "Selector", "now": "日本A", "all": ["日本A", "美国B"]},
                 "日本A": {"type": "Vless"}, "美国B": {"type": "Vless"}}
        pool = candidate_pool(nodes, cfg.group, policy)
        if pool.state != "inside" or pool.nodes != ("日本A",):
            return stage
        stage = 15
        score = quality_score([{"status": "success", "delay": 40, "time": 1}] * 3, 1000, now=2)
        if score["score"] is None or not subscription_signature(nodes, cfg.known_bindings):
            return stage
        stage = 16
        payload = diagnostic_export_payload(error_report(cfg.secret), cfg)
        if cfg.secret in json.dumps(payload, ensure_ascii=False) or payload["app_version"] != APP_VERSION:
            return stage
        stage = 17
        if release_kind(f"FlClashMonitor-Portable-v{APP_VERSION}.exe", APP_VERSION) != "portable":
            return stage
        stage = 18
        from surface_art import BRAND_FILES, icon
        for slot in BRAND_FILES:
            mark = icon(slot, 20, "#151619")
            if mark.size != (20, 20) or mark.getchannel("A").getbbox() is None:
                return stage
        stage = 19
        from app_rules import Registry, spec_from_script
        fixture = Registry.new(1).change("Example.exe", "other", True)
        enabled = fixture.enable(script, "off")
        if (len(fixture.paths()) != 12 or spec_from_script(enabled)["key"] != fixture.key
                or "Example.exe" in enabled or spec_from_script(script) is not None):
            return stage
        stage = 20
        version = {"meta": True, "version": "v1.19.34"}
        tun = {"enable": False, "device": "Fixture", "stack": "Mips", "auto-route": False,
               "dns-mode": "", "dns-hijack": ["any:53"], "auto-detect-interface": True}
        before = strict_route_state({"tun": tun}, version)
        change = strict_change(before)
        expected = {"enable": True, "auto-route": True, "strict-route": True}
        if change.payload() != {"tun": expected} or strict_route_state({"tun": tun}).can_prepare:
            return stage
        after = strict_route_state({"tun": {**tun, **expected}}, version)
        undo = change.reverse(after)
        if not undo or not undo.confirmed(before) or not after.adjustable:
            return stage
        stage = 21
        from app_routes import AppState, expected_rules
        from app_traffic import describe, summarize
        state = AppState((1, "script", 1, 26), (), "", "", "strict", fixture, expected_rules(enabled, fixture))
        item = {"id": "offline", "rule": "RuleSet", "rulePayload": "FMApp-" + fixture.key + "-first-other",
                "chains": ["日本A", state.destination("other")],
                "metadata": {"process": "Example.exe", "network": "tcp", "type": "HTTP",
                             "inboundName": "DEFAULT-MIXED", "inboundPort": "7890"}}
        reading = summarize([item], state, "Example.exe", cfg.route_bindings, None, started=1, now=2)
        if reading.count("match") != 1 or "日本A" not in describe(reading, nodes, cfg.secret):
            return stage
        stage = 26
        # Validate WebP decoding in the actual PyInstaller runtime, without Tk
        # windows, a controller or an external map service.
        from orbit_art import _source as globe_texture, scene as globe_scene
        for plate, view in (("asia", "japan"), ("pacific", "pacific")):
            if globe_texture(plate) is None:
                return stage
            if globe_scene(360, 164, 14, True, "#141420", view, True).size != (360, 164):
                return stage
    except Exception:
        # A windowed build has no stdout. Return the failed stage without a popup.
        return stage
    return 0


def entry_point(argv):
    if "--offline-check" in argv:
        return offline_check() if argv == ["--offline-check"] else 2
    from routewatch import entry
    return entry(argv)


if __name__ == "__main__":
    # Keep a single copy of the App class and CONFIG globals in source runs.
    sys.modules["main"] = sys.modules[__name__]
    raise SystemExit(entry_point(sys.argv[1:]))

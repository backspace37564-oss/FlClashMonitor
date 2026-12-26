"""Read-only dashboard projection. A selected node is not proof of a working route."""

from functools import lru_cache
import math
from dataclasses import dataclass, field, replace

from leakguard import resolve_terminal
from monitor import (
    AUTO_GROUP_TYPES,
    RELIABILITY_ROUTES,
    ROUTE_ORDER,
    domestic_probe_targets,
    members,
    nested_node,
    region,
    group_policy,
    route_cooldown_remaining,
    route_policy_support,
    startup_region,
)
from observations import binding, route_path
from quality import probe_url_hash
from subscription_summary import Subscription, Subscriptions, format_bytes

NAMES = {"google": "Google", "codex": "Codex", "claude": "Claude", "muse": "Muse",
         "domestic": "国产模型", "other": "其他流量"}


@dataclass(frozen=True)
class Controls:
    mode: str
    automatic: bool
    locked: bool
    can_lock: bool
    startup: bool = False


@dataclass(frozen=True)
class Line:
    slot: str
    tone: str
    status: str
    reason: str
    group: str = ""
    node: str = ""
    metric: str = ""
    rule: str = "未核对"
    checkable: bool = False
    sample: str = "尚无本次测速"
    action: str = "manage"
    controls: Controls | None = None
    one_off: bool = False

    @property
    def name(self):
        return NAMES[self.slot]

    @property
    def title(self):
        prefix = "" if self.action == "connect" else self.name + " "
        return prefix + self.status


@dataclass(frozen=True)
class ProfileLine:
    name: str = field(repr=False)
    deadline: str
    remaining: str
    tone: str
    usage: str
    usage_tone: str
    local: bool

    @classmethod
    def describe(cls, profile, now):
        remaining, deadline, tone = profile.usage.remaining(now)
        used, _, usage_tone = profile.usage.usage()
        if not profile.usage.expires:
            deadline = ""
        if profile.usage.total and profile.usage.used is not None:
            used += " / " + format_bytes(profile.usage.total)
        elif profile.usage.used is not None:
            used = "已用 " + used
        return cls(profile.name, deadline, remaining, tone, used, usage_tone, profile.local)


@lru_cache(maxsize=2)
def _local_inventory(names):
    places = {region(name) for name in names}
    return len(names), len(places - {'其他'})


@dataclass(frozen=True)
class Overview:
    lines: tuple
    connected: bool
    paused: bool
    uptime: str
    automatic: int
    connection: str
    system: str
    expiry: tuple
    usage: tuple
    fraction: float | None
    quick: str
    measuring: str = ""
    temporary: bool = False
    mode: str = ""
    exit_note: str = ""
    no_default_entry: bool = False
    profiles: tuple[ProfileLine, ...] = ()
    truncated: bool = False
    startup_groups: int = 0
    independent: bool = False
    offer_import: bool = False
    local_inventory: tuple[int, int] = (0, 0)

    @property
    def switch_enabled(self):
        return bool(self.automatic or self.startup_groups)

    def line(self, slot):
        return self.lines[ROUTE_ORDER.index(slot)]

    @property
    def issues(self):
        return tuple(row for level in ("danger", "warn")
                     for row in self.lines if row.tone == level and row.action not in ("connect", "entry"))

    @property
    def ready(self):
        return sum(row.tone == "success" and not row.one_off for row in self.lines)


@dataclass
class Signals:
    """One snapshot of the UI thread. No I/O or implicit controller calls."""
    settings: object
    data: dict
    watch: object
    signature: str
    now: float
    started: float
    tick: float
    mode: str = ""
    findings: dict = field(default_factory=dict)
    errors: set = field(default_factory=set)
    waits: dict = field(default_factory=dict)
    pools: dict = field(default_factory=dict)
    other: str = ""
    problem: str = ""
    config: bool = True
    failed: bool = False
    checking: bool = False
    system_proxy: bool | None = None
    tun: bool | None = None
    subscription: Subscription | Subscriptions = field(default_factory=Subscription)
    temporary: bool = False
    measuring: str = ""
    exit_note: str = ""
    independent: bool = False

    @property
    def unavailable(self):
        if self.failed:
            return "配置读取失败"
        if self.problem:
            return self.problem
        if not self.config:
            if self.independent:
                return "等待本机连接"
            return "正在连接 FlClash" if self.checking else "连接 FlClash"
        if not self.data or not self.mode:
            return "正在读取线路" if self.checking else "等待连接"
        return ""

    def snapshot(self):
        lines = []
        count = set()
        startup_groups = set()
        for slot in ROUTE_ORDER:
            line = self.describe(slot)
            group = binding(self.settings, slot)
            if slot != "domestic":
                p = group_policy(self.settings, group)
                automatic = p["auto_switch_enabled"]
                active = p["monitor_enabled"]
                monitorable, selector = route_policy_support(self.data, slot, group)
                selector = selector and not nested_node(self.data, group, self.settings)
                if selector and active and automatic:
                    count.add(group)
                if selector and startup_region(self.settings, group):
                    startup_groups.add(group)
                if (monitorable and self.mode == "rule" and line.group == group and not self.unavailable
                        and getattr(self.findings.get(slot), "level", None) == "ok"):
                    mode = "auto" if selector and active and automatic else "monitor" if active else "manual"
                    pin = bool(p["pinned_node"])
                    can_lock = selector and bool(line.node) and resolve_terminal(group, self.data)[1] == "node"
                    line = replace(line, controls=Controls(mode, selector, pin, can_lock, group in startup_groups))
            lines.append(line)
        minutes = max(0, int((self.tick - self.started) // 60))
        up = f"{minutes // 60} 小时 {minutes % 60} 分" if minutes >= 60 else (
            f"{minutes} 分钟" if minutes else "不足 1 分钟")
        connected = not self.unavailable
        pending = self.problem == "状态待同步" or self.checking and not self.failed
        online = "本机已连接" if self.independent else "已连 FlClash"
        connection = online if connected else ("同步中" if pending else "未连接")
        no_default = connected and self.tun is False and self.system_proxy is False
        subscription = self.subscription if connected else Subscription()
        profiles, truncated = (), False
        if isinstance(subscription, Subscriptions):
            if subscription.current:
                profiles = tuple(ProfileLine.describe(item, self.now)
                                 for item in (subscription.current, *subscription.others))
                truncated = subscription.truncated
            subscription = subscription.active
        labels = {True: "开", False: "关", None: "未知"}
        system = f"TUN {labels.get(self.tun, '未知')}  ·  系统代理 {labels.get(self.system_proxy, '未知')}"
        quick = "重新读取" if self.failed else ("一键连接" if not self.config else "一键自查")
        offer_import = not (self.independent or connected or self.data or self.failed or pending)
        inventory = (0, 0)
        if connected and profiles and profiles[0].local and not self.independent:
            # One physical node can appear in every selector. Count it once.
            names = tuple(dict.fromkeys(n for group,item in self.data.items()
                                        if group != "GLOBAL" and item.get("all")
                                        for n in members(self.data, group)))
            if any(self.data[n].get('_exit') for n in names):
                inventory = len(names),len({region(n,self.data) for n in names}-{'其他','未识别'})
            else:
                inventory = _local_inventory(names)
        return Overview(tuple(lines), connected, self.settings.paused, up, len(count), connection,
                        system if connected else "等待读取", subscription.remaining(self.now),
                        subscription.usage(), subscription.fraction, quick, self.measuring,
                        self.temporary, self.mode if connected else "", self.exit_note if connected else "",
                        no_default, profiles, truncated, len(startup_groups),
                        independent=self.independent, offer_import=offer_import, local_inventory=inventory)

    def describe(self, slot):
        if self.unavailable:
            if self.problem == "状态待同步":
                return Line(slot, "muted", "正在核对线路", "线路正在更新，暂不沿用上次结果。", action="connect")
            message = ("请检查配置文件，再重新读取。" if self.failed else
                       "请在「连接与订阅」核对本机代理。" if self.independent else
                       "正在核对 FlClash 和策略组，请稍候。" if self.checking else
                       "请启动 FlClash，再检查连接。")
            return Line(slot, "danger" if self.failed or self.problem else "muted",
                        self.unavailable, message, action="connect")
        if self.mode != "rule":
            mode = {"global": "全局模式", "direct": "直连模式"}.get(self.mode, "模式待确认")
            client = "本机代理" if self.independent else "FlClash"
            return Line(slot, "warn", "未按规则分流", f"{client}处于{mode}，请在设置中核对运行模式。",
                        rule=mode, action="settings")

        s = self.settings
        group = binding(s, slot)
        policy = group_policy(s, group)
        domestic = slot == "domestic"
        finding = self.findings.get(slot)
        level = getattr(finding, "level", "")
        rule = {"ok": "分流规则匹配", "error": "规则不符", "warning": "规则待核"}.get(level, "规则待核")
        selected = self.other if slot == "other" and self.other else group
        path = route_path(self.data, selected)
        terminal, kind = resolve_terminal(selected, self.data)
        group_type = str(self.data.get(selected, {}).get("type", "")).lower()
        node = terminal if path and kind in ("direct", "node", "blocked") else ""
        if node == "DIRECT":
            node = "直连"
        metric, sample, checkable = "", "尚无本次测速", False

        def line(tone, status, reason, action="manage"):
            return Line(slot, tone, status, reason, selected, node, metric,
                        rule, checkable, sample, action)

        if selected != group:
            return line("warn", "待应用", "实际分流和设置不同，下方显示当前线路。", "group-settings")
        if level != "ok":
            text = "请先运行自查，核对实际规则与策略组绑定。"
            return line("danger" if level == "error" else "warn",
                        "规则冲突" if level == "error" else "规则待确认", text, "diagnose")
        if not domestic and group != "DIRECT" and group not in self.data:
            return line("danger", "策略组缺失", "请检查订阅和当前策略组绑定。", "group-settings")
        if kind == "blocked":
            return line("danger", "已拦截", "当前链路以拒绝规则结束，请查看线路。")
        if not domestic:
            leaf = nested_node(self.data, group, s)
            if slot != "other" and (group_type != "selector" or (len(path) != 2 and not leaf) or kind != "node"):
                return line("warn", "请选择节点", "请在独立选择组中指定可用的代理节点。")
            if not node or kind not in ("direct", "node"):
                return line("warn", "出口待确认", "未能解析到唯一出口，请查看线路详情。")
            if slot == "other" and (group_type in AUTO_GROUP_TYPES or (len(path) > 2 and not leaf)):
                return line("muted", "由 FlClash 选点", "自动组或多级选择的出口可能变化。")
        else:
            if group != "DIRECT":
                return line("warn", "直连待确认", "国产模型未绑定直连，请核对设置。", "group-settings")
            if not domestic_probe_targets(s):
                return line("muted", "未选测速项", "勾选测速目标不会影响直连规则。")

        wait = max(self.waits.get(slot, 0), route_cooldown_remaining(s, slot, self.now)
                   if slot in RELIABILITY_ROUTES else 0)
        if wait > 0:
            minutes, seconds = divmod(math.ceil(wait), 60)
            metric = f"{minutes}:{seconds:02d}"
            return line("warn", "探测暂停", "正在等待重试时间，期间不主动复测。", "observe")

        checkable = domestic or group in self.data and (
            group_type == "selector" or group == "DIRECT")
        if not domestic and policy["pinned_node"] and terminal != policy["pinned_node"]:
            return line("danger", "锁定节点已变化", "出口与锁定节点不同，请到线路页确认。")
        if slot in self.errors:
            return line("danger", "巡检未完成", "未获得有效测速，可查看记录或复测。", "observe")
        trail = self.watch.trails.get(slot)
        expected = ((frozenset(domestic_probe_targets(s)), s.domestic_timeout_ms) if domestic
                    else (group, group_type, probe_url_hash(policy["probe_url"])))
        point = None
        if (self.signature and self.signature == self.watch.signature and trail and trail.points
                and trail.scope == expected and trail.path == path):
            point = trail.points[-1]
        fresh = False
        if point:
            age = (self.tick - point.tick) if point.tick is not None else (self.now - point.at)
            fresh = 0 <= age <= (600 if domestic else min(600, max(120, 2 * policy["interval"])))
            if fresh:
                ago = "刚刚" if age < 60 else f"{int(age // 60)} 分钟前"
                sample = ("手动测速" if point.manual else "巡检") + " · " + ago
                if domestic:
                    metric = f"{point.value}/{trail.total} 可达"
                else:
                    metric = f"{point.value} ms" if point.value is not None else "无延迟数据"
            else:
                sample = "上次结果已失效"

        if self.pools.get(slot) in ("outside", "unavailable"):
            if self.pools[slot] == "unavailable":
                note = "已选地区没有可用节点，请更新订阅或调整选择。"
            elif policy["pinned_node"]:
                note = "当前节点已锁定，换点前请先解锁。"
            elif s.paused:
                note = "总开关已暂停，启动时也不换点。"
            elif policy["auto_switch_enabled"]:
                note = "实际出口不在已选地区，请核对节点是否可用。"
            else:
                note = "日常自动切换已关，可在「策略组」双击候选节点。"
            return line("warn", "不在候选内", note)
        if not fresh:
            if not domestic and not policy["monitor_enabled"]:
                return line("muted", "仅手动测速", "可单次测速，本组的定时测速设置不会改变。", "measure")
            return line("muted", "等待测速", "尚无有效结果，可点「复测本组」。", "measure")
        if domestic:
            if point.value != trail.total:
                return line("danger" if not point.value else "warn", "直连有异常",
                            "点「查看测速项」检查未通过的服务。")
            return line("success", "直连可达", "已勾选的服务均通过本次直连测试。", "observe")
        if point.value is None:
            return line("danger", "测速未通过", "请先复测本组，仍失败再检查线路。", "measure")
        if point.value > policy["threshold"]:
            return line("warn", "延迟偏高", f"本次延迟超过 {policy['threshold']} ms，建议查看近期趋势。", "observe")
        manual = not policy["monitor_enabled"]
        if self.system_proxy is False and self.tun is False and kind != "direct":
            tone = "success" if manual else "warn"
            return replace(line(tone, "单次测速通过" if manual else "测速有响应",
                                "实际访问未验证，请核对应用代理地址。", "entry"), one_off=manual)
        if manual:
            return replace(line("success", "单次测速通过", "定时测速仍关闭，实际访问未验证。", "observe"), one_off=True)
        return line("success", "测速有响应", "实际访问未验证，请在应用中试用。", "observe")

"""Evidence and explicit, reversible edits for FlClash's Windows TUN.

This is configuration evidence, never a Windows firewall or DNS leak test.
For audited source versions and the omitted-bool convention see REFERENCES.md.
"""

import json
from dataclasses import dataclass, field, replace
from hashlib import sha256

AUDITED_TUN_VERSIONS = ("v1.19.33", "v1.19.34")
STRICT_HELP = ("限制电脑从其他网卡查询域名（普通 DNS），降低查询绕过代理的风险。"
               "一般可保持关闭，开启可能影响虚拟机联网。")
RUNTIME_CAUTION = ("FlClash 会重建虚拟网卡，整机网络可能短暂中断。"
                   "只改本次运行，重载配置后可能恢复。")


@dataclass(frozen=True)
class TunOptions:
    enabled: bool
    automatic: bool
    dns_mode: str
    strict: bool

    @property
    def usable(self):
        return self.enabled and self.automatic and self.dns_mode in ("", "hijack")


@dataclass(frozen=True)
class StrictRoute:
    value: bool | None
    label: str
    detail: str
    inferred: bool = False
    guard: str = field(default="", repr=False)
    reason: str = "unread"
    options: TunOptions | None = field(default=None, repr=False)

    @property
    def adjustable(self):
        return bool(self.guard and self.options and self.options.usable and self.value is not None)

    @property
    def can_prepare(self):
        return bool(self.guard and self.options and not self.options.usable)


def compatible_shape(runtime):
    """Check the audited schema independently of the enabled state."""
    tun = runtime.get("tun") if isinstance(runtime, dict) else None
    return (isinstance(tun, dict)
            and type(tun.get("enable")) is bool and type(tun.get("auto-route")) is bool
            and type(tun.get("auto-detect-interface")) is bool
            and isinstance(tun.get("device"), str) and bool(tun["device"].strip())
            and isinstance(tun.get("stack"), str)
            and tun["stack"].lower() in ("mips", "mixed", "system", "gvisor")
            and isinstance(tun.get("dns-hijack"), list)
            and all(isinstance(k, str) for k in tun["dns-hijack"])
            and tun.get("dns-mode") in ("", "hijack", "native", "disabled")
            and ("strict-route" not in tun or type(tun["strict-route"]) is bool))


def _tun_guard(runtime, version):
    # Together with the typed options, seal both the edited and untouched
    # settings. This also detects an intervening controller/core change.
    rest = {k: v for k, v in runtime["tun"].items()
            if k not in ("enable", "auto-route", "dns-mode", "strict-route")}
    # The Windows listener expands the omitted GSO default to 65536
    # on activation and reports the saved zero again when stopped.
    if type(rest.get("gso-max-size")) is int and rest["gso-max-size"] in (0, 65536):
        rest.pop("gso-max-size")
    context = [runtime.get(key) for key in ("mode", "mixed-port", "port", "socks-port",
                                          "interface-name", "find-process-mode", "ipv6")]
    payload = json.dumps([version, context, rest], sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(payload.encode("utf-8")).hexdigest()


def strict_route_state(runtime, version=None, *, local=True):
    tun = runtime.get("tun") if isinstance(runtime, dict) else None
    if not isinstance(tun, dict) or type(tun.get("enable")) is not bool:
        return StrictRoute(None, "状态待确认", "未返回虚拟网卡状态，请重新读取。")
    raw = tun.get("strict-route")
    value = raw if type(raw) is bool else None
    if not tun["enable"] or tun.get("auto-route") is False:
        value = None
    label = {None: "状态待确认", True: "开", False: "关"}[value]
    if not local:
        note = "" if compatible_shape(runtime) else "未返回完整有效的网卡设置。"
        return StrictRoute(value, "远程只读", note + "只能在本机连接下修改整机网络。", reason="remote")
    if not compatible_shape(runtime):
        if not tun["enable"]:
            return StrictRoute(None, "TUN 已关", "虚拟网卡配置不完整，无法一并开启保护。", reason="tun_incomplete")
        if tun.get("auto-route") is False:
            return StrictRoute(None, "自动路由已关", "未返回完整的网卡设置，无法自动补齐。", reason="incomplete")
        if tun.get("auto-route") is not True:
            return StrictRoute(value, "自动路由待确认", "未返回有效的自动路由状态。", reason="incomplete")
        return StrictRoute(value, label, "未返回完整有效的网卡设置，暂时只能查看。", reason="incomplete")

    if not isinstance(version, dict) or not isinstance(version.get("version"), str) or not version["version"]:
        return StrictRoute(value, label, "未能读取内核版本，请重新检测。", reason="version_unread")
    core = version["version"]
    if version.get("meta") is not True or core not in AUDITED_TUN_VERSIONS:
        return StrictRoute(value, label, "当前内核的切换方式尚未验证，只能查看。", reason="version_unknown")
    try:
        guard = _tun_guard(runtime, core)
    except (TypeError, ValueError, RecursionError):
        return StrictRoute(None, "状态待确认", "运行配置无法解析，请重新检测。", reason="incomplete")

    # Omitted false is a convention of these verified cores only. A disabled
    # adapter may retain a true preference without providing any protection.
    options = TunOptions(tun["enable"], tun["auto-route"], tun["dns-mode"], raw is True)
    if not options.usable:
        missing = []
        if not options.enabled:
            missing.append("TUN")
        if not options.automatic:
            missing.append("自动路由")
        if options.dns_mode not in ("", "hijack"):
            missing.append("普通 DNS 拦截")
        return StrictRoute(None, "保护未生效", "需要开启" + "、".join(missing) + "。确认后可一并开启。",
                           inferred="strict-route" not in tun, guard=guard, reason="prerequisites", options=options)
    inferred = "strict-route" not in tun
    label = "关（推断）" if inferred else ("开" if options.strict else "关")
    if inferred:
        detail = "此版本会省略关闭值，据此推断未开启。"
    elif options.strict:
        detail = "运行配置已开启，未实测 DNS 路径。"
    else:
        detail = "运行配置未开启。"
    return StrictRoute(options.strict, label, detail, inferred, guard, "ready", options)


@dataclass(frozen=True)
class StrictChange:
    """One user-reviewed operation. Never persisted or automatically replayed."""

    before: StrictRoute
    target: TunOptions
    restoring: bool = False
    capture_only: bool = False

    def __post_init__(self):
        old = self.before.options
        goal = self.target
        if (not old or not self.before.guard or not isinstance(goal, TunOptions)
                or any(type(v) is not bool for v in (goal.enabled, goal.automatic, goal.strict))
                or goal.dns_mode not in ("", "hijack", "native", "disabled")
                or old == goal or type(self.restoring) is not bool or type(self.capture_only) is not bool):
            raise ValueError("严格路由状态无法核实，未修改。请刷新状态后再试。")
        start, end = (goal, old) if self.restoring else (old, goal)
        # A capture repair must never turn optional protection on, even
        # indirectly by activating a dormant true setting.
        if self.capture_only:
            if (start.enabled or start.strict
                    or end != replace(start, enabled=True, automatic=True)):
                raise ValueError("接管条件已变化，请先核对 TUN。")
        elif end != _next_options(start):
            raise ValueError("保护设置与确认范围不符，未修改。")

    def payload(self):
        old, goal = self.before.options, self.target
        # Enable is NOT a pointer in tunSchema. Its omission stops TUN.
        fields = {"enable": goal.enabled}
        if old.automatic != goal.automatic:
            fields["auto-route"] = goal.automatic
        if old.dns_mode != goal.dns_mode:
            fields["dns-mode"] = goal.dns_mode
        if old.strict != goal.strict:
            fields["strict-route"] = goal.strict
        return {"tun": fields}

    def confirmed(self, result):
        return (isinstance(result, StrictRoute) and result.guard == self.before.guard
                and result.options == self.target)

    def reverse(self, result):
        if self.restoring or not self.confirmed(result):
            return None
        return StrictChange(result, self.before.options, restoring=True, capture_only=self.capture_only)

    @property
    def title(self):
        if self.capture_only:
            return "撤销上次接管设置" if self.restoring else "开启 TUN 接管"
        if self.restoring:
            return "撤销上次保护设置"
        if self.before.can_prepare:
            return "一键开启保护"
        return ("开启" if self.target.strict else "关闭") + " TUN 严格路由"

    @property
    def changes(self):
        old, goal = self.before.options, self.target
        labels = {True: "开", False: "关"}
        dns = {"": "默认", "hijack": "拦截", "native": "仅网卡", "disabled": "禁用"}
        return tuple(f"{name} {names[a]} → {names[b]}" for name, a, b, names in (
            ("TUN 虚拟网卡", old.enabled, goal.enabled, labels),
            ("自动路由", old.automatic, goal.automatic, labels),
            ("DNS 模式", old.dns_mode, goal.dns_mode, dns),
            ("严格路由", old.strict, goal.strict, labels),
        ) if a != b)

    def confirmation(self):
        lines = list(self.changes)
        old, goal = self.before.options, self.target
        if self.before.inferred:
            lines.append("原严格路由的关闭值根据此版本的返回规则判断。")
        if old.enabled != goal.enabled or old.automatic != goal.automatic:
            lines.append("将改变整台电脑的流量接管范围，可能影响局域网或其他 VPN。")
        if old.dns_mode != goal.dns_mode:
            lines.append("将改变普通 DNS 的处理方式，可能影响内网域名解析。")
        if self.capture_only:
            lines.append("严格路由和系统代理保持原样。如果只用专用代理端口，可取消此次修改。")
        elif goal.usable and goal.strict:
            lines.append("限制 Windows 从其他网卡发送普通 DNS 查询，可能影响虚拟机联网。")
        else:
            lines.append("此后普通 DNS 查询可能经其他网卡发出。")
        return "\n".join(lines) + f"\n\n{RUNTIME_CAUTION}\n\n确认{self.title}？"


def _next_options(options):
    if options.usable:
        return replace(options, strict=not options.strict)
    mode = options.dns_mode if options.dns_mode in ("", "hijack") else "hijack"
    return TunOptions(True, True, mode, True)


def strict_change(status):
    if not isinstance(status, StrictRoute) or not (status.adjustable or status.can_prepare):
        raise ValueError("严格路由状态无法核实，未修改。请刷新状态后再试。")
    return StrictChange(status, _next_options(status.options))


def capture_change(status):
    """An explicit TUN-only choice, separate from optional DNS protection."""
    if (not isinstance(status, StrictRoute) or not status.can_prepare
            or status.options.enabled or status.options.strict):
        return None
    return StrictChange(status, replace(status.options, enabled=True, automatic=True), capture_only=True)

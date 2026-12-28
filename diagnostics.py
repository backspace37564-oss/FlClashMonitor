"""Read-only troubleshooting for the controller, routes and service endpoints."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from ipaddress import ip_address
import math
import os
from pathlib import Path
import re
from threading import Event
from urllib.parse import urlsplit

from requests import RequestException

from tun_policy import StrictRoute

from flclash_setup import ROUTES, legacy_upgrade_evidence, port_listening
from app_routes import VerifiedAppSet, application_status
from monitor import (
    APP_VERSION, AUTO_GROUP_TYPES, COOLDOWN_KIND_LABELS, CORE_MODE_LABELS, MODE_LABELS, RELIABILITY_ROUTES, ROUTE_ORDER, ROUTE_SPECS,
    DEFAULT_DOMESTIC_DOMAINS, DEFAULT_CODEX_DOMAINS, DEFAULT_CLAUDE_DOMAINS, DEFAULT_MUSE_DOMAINS,
    Controller, NAMES, ProbeScopeChanged, ProbeUnavailable, candidate_pool, core_mode, direct_member, domestic_probe_targets, group_policy, members, region,
    MINIMAX_API, MINIMAX_HOSTS, domestic_probe_host, domestic_probe_url, minimax_rule_missing,
    local_controller_port, nested_node, nested_stamp, read_strict_route, read_windows_proxy_state, route_domain_conflicts,
    retry_after_seconds, route_cooldown_remaining,
)
from leakguard import (audit_capture, audit_match, audit_mode, audit_reliability,
                       fingerprint_config, resolve_terminal, static_advisories)
from quality import layout_signature


SERVICE_SLOTS = ("google", "codex", "claude", "muse", "domestic")
LEVELS = {"error": "异常", "warning": "留意", "ok": "正常", "info": "信息"}
READ_ERRORS = (RequestException, OSError, ValueError, KeyError, TypeError)


@dataclass(frozen=True)
class Finding:
    title: str
    level: str
    detail: str
    action: str = ""
    code: str = ""
    retry_after: float = 0
    cooldown_kind: str = ""
    history: str = ""
    # Local presentation metadata. Keep navigation actions and exports independent.
    service_slot: str = field(default="", compare=False)
    observed_at: datetime | None = field(default=None, compare=False, repr=False)

    @property
    def full_detail(self):
        return self.detail + ("\n历史对照 · " + self.history + "。" if self.history else "")


@dataclass(frozen=True)
class DiagnosticReport:
    time: datetime
    findings: tuple
    evidence: str = ""
    private_names: tuple = field(default=(), compare=False, repr=False)
    legacy_upgrade: str = field(default="", repr=False)
    protection: StrictRoute | None = field(default=None, repr=False, compare=False)
    review: str = field(default="", compare=False)
    routing_only: bool = False
    independent: bool = False
    read_only: bool = field(default=False, compare=False)
    service_slot: str = ""
    subscription_profile: int | None = field(default=None, repr=False, compare=False)

    @property
    def stale(self):
        return self.read_only or any(item.code == "route.result_stale" for item in self.findings)

    def expired(self, reason="", *, keep_details=True):
        """Make a local readout only. Never carry authority or retry timers into history."""
        notice = Finding("上次自查（只读）", "warning", reason, code="route.result_stale")
        details = tuple(replace(item, action="", retry_after=0, cooldown_kind="")
                        for item in self.findings if item.code != notice.code) if keep_details else ()
        return DiagnosticReport(self.time, (notice, *details) if reason else details,
                                routing_only=self.routing_only, independent=self.independent,
                                read_only=True, review=self.review if keep_details else "", service_slot=self.service_slot)

    @property
    def headline(self):
        failures = sum(item.level == "error" for item in self.findings)
        warnings = sum(item.level == "warning" for item in self.findings)
        result = f"{failures} 项异常，{warnings} 项需留意" if failures or warnings else "已检查的项目未发现异常"
        if self.routing_only:
            return "只查分流（未测速） · " + result
        if self.service_slot in SERVICE_SLOTS:
            if not failures and not warnings:
                codes = {f.code for f in self.findings if f.service_slot == self.service_slot}
                if codes.intersection({"service.cooldown", "domestic.cooldown"}):
                    result = "冷却中，本次未测速"
                elif "domestic.unselected" in codes:
                    result = "未勾选测速项"
                elif codes.intersection({"probe.delay", "domestic.probe_ok"}):
                    result = "指定出口测速通过"
            return f"{ROUTE_SPECS[self.service_slot]['title']} 入口检查 · {result}"
        return result

    @property
    def action(self):
        if self.stale:
            return ""
        return next((item.action for item in self.important_findings
                     if item.action and item.level in ("warning", "error")), "")

    @property
    def ordered_findings(self):
        def order(item):
            # Keep errors first. Among warnings, offer direct navigation to
            # the affected pool before generic settings or passive advisories.
            if item.level == "warning":
                priority = {"subscriptions.empty": 0, "pool.outside": 0, "pool.unavailable": 0, "pool.empty": 0,
                            "probe.unverified": 1, "leak.tun_strict_route": 3}.get(item.code, 2)
                return 1, priority
            return {"error": 0, "ok": 2, "info": 3}.get(item.level, 3), 0

        return tuple(sorted(self.findings, key=order))

    @property
    def important_findings(self):
        if self.service_slot:
            return self.ordered_findings
        return tuple(item for item in self.ordered_findings if item.level in ("warning", "error")
                     or item.code in ("service.cooldown", "service.skipped", "route.result_stale",
                                      "route.shared_submenu"))

    def summary(self):
        if self.stale:
            return "上次自查已失效，请重新自查。"
        name = "节点监控 · 独立代理" if self.independent else "FlClash 节点监控"
        lines = [f"{name} v{APP_VERSION} · 自查", self.time.strftime("%Y-%m-%d %H:%M:%S"),
                 self.headline, ""]
        if self.review:
            lines.extend((self.review, ""))
        lines.extend(f"[{LEVELS[item.level]}] {item.title}  {item.detail}" for item in self.ordered_findings)
        return "\n".join(lines)


@dataclass(frozen=True)
class RepairPlan:
    kind: str
    summary: str
    detail: str


NETWORK_CODES = frozenset({
    "runtime.capture_disabled", "runtime.unknown", "leak.capture_unverified", "leak.tun_strict_route",
    "leak.dns_hijack_tcp", "leak.dns_hijack_udp",
})


def diagnostic_next_action(report):
    """Offer a read-only inspection for passive TUN warnings, never auto-enable."""
    if not report or report.stale:
        return ""
    important = report.important_findings
    chosen = next((item for item in important if item.action and item.level in ("warning", "error")), None)
    if chosen and chosen.code not in NETWORK_CODES:
        return chosen.action
    return "network" if any(item.code in NETWORK_CODES for item in important) else ""


@dataclass(frozen=True)
class RepairComparison:
    """Only stable facts shared by a route-only scan and a full recheck."""
    kind: str
    mode: str
    route_count: int
    routing_only: bool

    @classmethod
    def start(cls, plan, report):
        codes = {item.code for item in report.findings}
        mode = ("全局代理" if "runtime.mode_global" in codes else
                "全部直连" if "runtime.mode_direct" in codes else "待确认")
        return cls(plan.kind, mode, cls._routes(report), report.routing_only)

    @staticmethod
    def _routes(report):
        # Count only individually verified routes. Removed warnings and
        # informational or skipped checks do not prove a successful repair.
        return len({item.title for item in report.findings if item.code == "route.ok" and item.level == "ok"})

    def result(self, report):
        codes = {item.code for item in report.findings}
        if not report.evidence or report.stale:
            return "本次复查未能确认结果，请重新自查。"
        if self.kind == "rule_mode":
            if "runtime.capture_disabled" in codes:
                return f"模式复查 · {self.mode} → 规则分流。TUN 和系统代理仍关闭，请核对应用接入方式。"
            if any(item.code == "runtime.ok" and item.level == "ok" for item in report.findings):
                return f"模式复查 · {self.mode} → 规则分流。请以各线路检查结果为准。"
            return "模式复查 · 未确认切回规则分流，请检查运行模式。"
        total = len(ROUTE_ORDER)
        count = self._routes(report)
        label = "直连规则复查" if self.kind == "minimax" else "分流复查"
        summary = f"{label} · 已核实规则 {self.route_count} → {count} 项，共 {total} 项。"
        if self.kind == "minimax" and report.independent:
            # The route count can already be six for the shorter pre-repair list.
            if not any(item.code == "domestic.minimax_verified" and item.level == "ok"
                       for item in report.findings):
                return summary + "尚未核实 MiniMax 国内接口的直连规则。"
            summary += "MiniMax 国内接口由未覆盖变为明确直连。"
        if count != total or codes.intersection({"route.repair_unchanged", "domestic.minimax_missing",
                                                 "route.legacy_pair", "route.read_error", "route.conflict"}):
            return summary + "仍有项目待核对。"
        return summary + ("本次未测速。" if report.routing_only else "规则已核对，实际连通性请看测速结果。")


def diagnostic_repair_plan(report, *, independent=False):
    """Return only repairs whose scope and ownership are known from the report."""
    if not report or report.stale or report.service_slot or not report.evidence:
        return None
    # Information can block an unsafe action, but cannot offer a repair.
    # Apply this per finding: an unrelated warning must not promote an optional entry.
    issues = {item.code for item in report.findings if item.level in ("warning", "error")}
    if not issues:
        return None
    codes = {item.code for item in report.findings}
    independent = independent or report.independent
    if codes & {"route.conflict", "route.unsupported", "route.repair_unchanged", "route.read_error"}:
        return None
    if not independent and "route.incomplete" in codes:
        return None
    if independent and codes & {"route.legacy_pair", "route.unsafe_terminal", "runtime.unknown",
                                "runtime.alternate_controller", "runtime.controller_nonloopback"}:
        return None
    if "route.legacy_pair" in issues:
        if not report.legacy_upgrade or "route.unsafe_terminal" in codes:
            return None
        return RepairPlan(
            "override", "升级旧双出站并复查",
            "已确认旧版脚本先占用了 17890 和 17891。将为当前订阅恢复 Codex 国产直连分流，"
            "补齐 Claude 和 Muse 专用组，保留原脚本供还原。确认后会重启 FlClash，网络会短暂中断。"
            "核验成功后会按已选地区执行启动选点。",
        )
    if "route.uncertain" in codes:
        return None
    override = issues.intersection({"route.mismatch", "route.stale", "route.other_mismatch"})
    if independent and (override or "route.incomplete" in issues):
        if codes & {"runtime.mode_global", "runtime.mode_direct"}:
            return None
        return RepairPlan(
            "override", "重新应用独立分流并复查",
            "将按已保存的域名和组绑定在线更新本机独立内核。保留当前连接和选点，"
            "不修改 TUN、严格路由或系统代理。",
        )
    if override:
        return RepairPlan(
            "override", "应用六路分流并复查",
            "将核对当前规则和托管脚本，重新应用本程序已有的覆写，并记住四个专用组已确认的候选节点。"
            "确认后需要重启 FlClash，网络会短暂中断。核验成功后会按已选地区执行启动选点。",
        )
    if ("domestic.minimax_missing" in issues and not codes.intersection({
            "runtime.alternate_controller", "runtime.controller_nonloopback", "runtime.mode_global",
            "runtime.mode_direct", "route.unsafe_terminal"})):
        if independent:
            return RepairPlan(
                "minimax", "修复独立直连规则并复查",
                f"将 {MINIMAX_API} 加入国产直连清单，在线应用已保存的分流，核验后保存。"
                "保留测速勾选和选点，不修改 TUN、严格路由或系统代理。",
            )
        return RepairPlan(
            "minimax", "修复国产直连规则并复查",
            f"只在已保存的国产直连清单中加入 MiniMax 国内接口 {MINIMAX_API}，保留原有测速勾选和各组设置。"
            "此操作将重新应用本程序管理的六路分流，保留四个专用组已确认的候选节点。"
            "确认后会重启 FlClash，整机网络可能短暂中断。取消不会改变配置。",
        )
    if issues.intersection({"runtime.mode_global", "runtime.mode_direct"}):
        if independent:
            return RepairPlan("rule_mode", "切回独立规则模式并复查",
                              "仅将本机独立内核切回规则模式。保留选点，不修改 TUN、严格路由或系统代理。")
        return RepairPlan(
            "rule_mode", "切换规则模式并复查",
            "只将 FlClash 切回规则模式并重新自查。不会重启 FlClash、切换节点或修改 TUN。",
        )
    return None


def error_report(detail, action=""):
    return DiagnosticReport(datetime.now(), (Finding("一键自查", "error", detail, action),))


def _leak_findings(items):
    return [Finding(item.title, item.level, item.detail, item.action, item.code)
            for item in items]


def _mask_address(match):
    try:
        ip_address(match.group())
    except ValueError:
        return match.group()  # Includes timestamps such as 12:34:56.
    return "[IP]"


def _mask_secret(text, secret):
    if not secret:
        return text
    if len(secret) <= 5:
        # A short numeric password must not corrupt HTTP status codes or delays.
        def replacement(match):
            if secret.isdecimal():
                before = text[max(0, match.start() - 9):match.start()]
                after = text[match.end():match.end() + 6]
                if (before.endswith("HTTP ") or re.match(r"\s+(?:ms\b|秒|个|项)", after)
                        or re.match(r"/\d+", after) or re.search(r"\d+/$", before)):
                    return secret
            return "•••"
        return re.sub(r"(?<![A-Za-z0-9_.-])" + re.escape(secret) + r"(?![A-Za-z0-9_.-])",
                      replacement, text)
    return text.replace(secret, "•••")


def redact_text(value, secret=""):
    """Shared by diagnostic export, clipboard summaries and event logs."""
    text = str(value or "")
    text = re.sub(r"(?i)\b(?:set-)?cookie\s*:\s*[^\r\n]*", "Cookie: [凭据]", text)
    text = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s，。；、]+", "[URL]", text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+[^\s,;，；]+", "[凭据]", text)
    text = re.sub(
        r"""(?ix)(["']?(?:authorization|api[-_]?key|access[-_]?token|token|secret|password|cookie)["']?
             \s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;，；]+)""",
        r"\1[凭据]", text)
    text = re.sub(r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9]{12,}|github_pat_[\w-]{12,})", "[凭据]", text)
    text = re.sub(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", _mask_address, text)
    text = re.sub(r"(?i)(?<![a-f0-9:])(?:[a-f0-9]{0,4}:){2,8}[a-f0-9]{0,4}(?![a-f0-9:])",
                  _mask_address, text)
    text = re.sub(r"(?i)[\w.+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,}", "[邮箱]", text)
    return _mask_secret(text, secret)


def _diagnostic_aliases(settings, data=None, rules=None):
    public = {spec["default_group"] for spec in ROUTE_SPECS.values()}
    public.update(("GLOBAL", "DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"))
    names = {}

    def add(name, kind):
        if isinstance(name, str) and name and name not in public and name not in names:
            names[name] = f"[{kind}{len(names) + 1}]"

    for slot in ROUTE_ORDER:
        add(settings.route_bindings.get(slot), "组")
    if data is not None:
        target = match_target(rules or [])
        add(target, "组")
        # Quoted names are normally masked as one label. If the name itself
        # contains a delimiter, mask the entire token before parsing quotes.
        for rule in rules or ():
            proxy = rule.get("proxy") or ""
            if isinstance(proxy, str) and any(c in proxy for c in "「」\r\n"):
                add(proxy, "组")
        for group in (*settings.known_bindings.values(), "GLOBAL", target):
            if group in data:
                node, _ = resolve_terminal(group, data)
                add(node, "节点")
                add(data[group].get("now"), "节点")
    defaults = {*DEFAULT_DOMESTIC_DOMAINS, *DEFAULT_CODEX_DOMAINS,
                *DEFAULT_CLAUDE_DOMAINS, *DEFAULT_MUSE_DOMAINS}
    for domain in (*settings.domestic_domains, *settings.codex_domains, *settings.claude_domains,
                   *settings.muse_domains, *settings.applied_domestic_domains):
        if domain not in defaults:
            add(domain, "域名")
    return names


def _shared_report(report, settings):
    if report.stale:
        raise ValueError("自查结果已失效，请重新自查后分享。")
    names = {**_diagnostic_aliases(settings), **dict(report.private_names)}
    quoted = {spec["default_group"] for spec in ROUTE_SPECS.values()}
    quoted.update(("GLOBAL", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"))
    labels = sorted(names, key=len, reverse=True)

    def clean(value):
        text = str(value)
        # Replace full labels before hiding individual addresses and credentials.
        for name in labels:
            if name not in text:
                continue
            text = re.sub(r"(?<![a-zA-Z0-9_])" + re.escape(name) + r"(?![a-zA-Z0-9_])",
                          names[name], text)
        # A live rule can point to a group missing from the local settings.
        text = re.sub(r"「([^「」\r\n]+)」", lambda m: m[0] if m[1] in quoted or m[1] in names.values()
                      else "「[其他目标]」", text)
        return redact_text(text, settings.secret)

    def shared_detail(item):
        if item.code == "runtime.controller_nonloopback":
            return "external-controller 未限定为本机回环，请确认 Secret 与防火墙。"
        return clean(item.detail)

    findings = tuple(replace(item, title=clean(item.title), detail=shared_detail(item), history=clean(item.history))
                     for item in report.findings)
    return DiagnosticReport(report.time, findings, review=clean(report.review), routing_only=report.routing_only,
                            independent=report.independent, service_slot=report.service_slot)


def diagnostic_share_summary(report, settings):
    return _shared_report(report, settings).summary()


def diagnostic_export_payload(report, settings, *, app_version=APP_VERSION):
    """Allowlisted, redacted diagnostic export; never dumps full config."""
    aliases = _diagnostic_aliases(settings)
    report = _shared_report(report, settings)

    def binding(slot):
        group = settings.route_bindings.get(slot, "")
        return redact_text(aliases.get(group, group), settings.secret)

    findings = [{
        "title": item.title,
        "level": item.level,
        "detail": item.full_detail,
        "action": item.action,
        "code": item.code,
        "retry_after": item.retry_after,
        "cooldown_kind": item.cooldown_kind,
    } for item in report.ordered_findings]
    return {
        "format": "flclashmonitor-diagnostics",
        "schema": 1,
        "app_version": app_version,
        "generated_at": report.time.isoformat(timespec="seconds"),
        **({"review": report.review} if report.review else {}),
        "headline": report.headline,
        "route_bindings": {slot: binding(slot) for slot in ROUTE_ORDER},
        "domestic_domain_count": len(settings.domestic_domains),
        "findings": findings,
    }


def match_target(rules):
    return next((r.get("proxy", "") for r in rules if r.get("type", "").lower() == "match"
                 and not (r.get("extra") or {}).get("disabled")), "")


def _domain_match(rules, host):
    """Return the first matching target, uncertainty and exact domain ownership hint."""
    host = host.lower().rstrip(".")
    unknown_targets = set()
    for rule in rules:
        # An attested PROCESS-NAME exception is not an unconditional domain rule.
        if isinstance(rule, VerifiedAppSet) or (rule.get("extra") or {}).get("disabled"):
            continue
        kind = str(rule.get("type", "")).lower().replace("-", "")
        value = str(rule.get("payload", "")).lower().strip().rstrip(".")
        target = rule.get("proxy", "")
        if kind == "match":
            break
        if ((kind == "domain" and host == value)
                or (kind == "domainsuffix" and value and (host == value or host.endswith("." + value)))
                or (kind == "domainkeyword" and value and value in host)
                or (kind == "geosite" and value == "google" and
                    (host in ("googleapis.com", "google.com") or
                     host.endswith((".googleapis.com", ".google.com", ".google"))))):
            exact = kind in ("domain", "domainsuffix") and host == value
            return target, bool(unknown_targets - {target}), exact
        if kind in ("domain", "domainsuffix", "domainkeyword"):
            continue
        if kind in ("ipcidr", "ipcidr6") and value in ("127.0.0.0/8", "::1/128"):
            continue
        if kind == "geosite" and value == "google":
            continue
        unknown_targets.add(target)
    return "", bool(unknown_targets), False


def domain_evidence(rules, host):
    return _domain_match(rules, host)[:2]


def explicit_domain_target(rules, host):
    target, uncertain = domain_evidence(rules, host)
    return "" if uncertain else target


def _route_hosts(settings):
    return {
        "google": ("daily-cloudcode-pa.googleapis.com", "aicode.googleapis.com"),
        "codex": settings.codex_domains,
        "claude": settings.claude_domains,
        "muse": settings.muse_domains,
        "domestic": settings.domestic_domains,
    }


def _with_active_paths(api, settings, checks):
    """A connection may predate a change or use a dedicated port. Never promote it to proof."""
    targets = {slot: domains for slot, domains in _route_hosts(settings).items()
               if checks[slot].code in {"route.uncertain", "route.incomplete"}}
    if not targets or not local_controller_port(settings.api):
        return checks
    sample = getattr(api, "active_route_counts", None)
    if not callable(sample):
        return checks
    try:
        counts = sample(targets)
    except READ_ERRORS + (RecursionError, OverflowError):
        return checks
    if not isinstance(counts, dict):
        return checks
    result = dict(checks)
    labels = {"google": "Google 组", "codex": "Codex 组", "claude": "Claude 组",
              "muse": "Muse 组", "domestic": "直连", "other": "其他流量组"}
    for slot in targets:
        row = counts.get(slot) or {}
        paths = "、".join(f"{label} {row[key]} 条" for key, label in labels.items() if key in row)
        if paths:
            item = checks[slot]
            detail = item.detail.removesuffix("若使用规则集，请核对实际连接。").removesuffix("请核对实际连接。")
            result[slot] = replace(item, detail=detail + f"现有连接中，{paths}。可能包括旧连接或指定代理的请求。")
    return result


def minimax_gap_finding(settings, rules):
    """Only a selected service with an uncovered local endpoint needs attention."""
    if not minimax_rule_missing(settings) or not any(
            d in MINIMAX_HOSTS for d in domestic_probe_targets(settings)):
        return None
    if any(MINIMAX_API == d or MINIMAX_API.endswith("." + d) or d.endswith("." + MINIMAX_API)
           for domains in (settings.codex_domains, settings.claude_domains, settings.muse_domains) for d in domains):
        return Finding("MiniMax 国内接口", "warning",
                       f"{MINIMAX_API} 与其他分流设置重叠。请先在「设置 → 分流」核对域名。", "settings", "route.conflict")
    if not rules:
        return None
    target, uncertain = domain_evidence(rules, MINIMAX_API)
    if uncertain:
        return Finding("MiniMax 国内接口", "info",
                       f"{MINIMAX_API} 前有复杂规则，无法确认实际去向。已保留现有规则。")
    if target == "DIRECT" or not target and match_target(rules) == "DIRECT":
        return None
    return Finding("MiniMax 国内接口", "warning",
                   f"当前直连规则未覆盖 {MINIMAX_API}。使用这个国内接口时可点「修复直连」。"
                   "已勾选接口的测速结果单独显示。", "domestic", "domestic.minimax_missing")


def route_rule_findings(settings, rules):
    bindings = settings.route_bindings
    hosts = _route_hosts(settings)
    findings = {}
    conflicts = route_domain_conflicts(settings)
    for slot, domains in hosts.items():
        title = ROUTE_SPECS[slot]["title"] + "规则"
        target = bindings[slot]
        if slot in conflicts:
            findings[slot] = Finding(title, "error", conflicts[slot], "settings", "route.conflict")
            continue
        broader = ""
        if slot == "domestic":
            removed = set(settings.applied_domestic_domains) - set(domains)
            for old_domain in sorted(removed):
                if any(old_domain.endswith("." + kept) for kept in domains):
                    continue
                old_target, uncertain, exact = _domain_match(rules, old_domain)
                if uncertain or old_target != "DIRECT":
                    continue
                if exact:
                    findings[slot] = Finding(title, "warning", f"已移除的 {old_domain} 仍有同名 DIRECT 规则残留，请核对覆写。",
                                             "settings", "route.stale")
                    break
                broader = old_domain
            if slot in findings:
                continue
        if not domains:
            findings[slot] = Finding(title, "warning", "未配置匹配域名。", "settings", "route.unconfigured")
            continue
        # Check service names as well as the configured suffix. A more specific
        # earlier rule may affect only the API host and leave the suffix intact.
        endpoints = {"claude": ("api.anthropic.com",), "codex": ("api.openai.com",),
                     "muse": ("api.meta.ai",), "domestic": tuple(dict.fromkeys(MINIMAX_HOSTS.values()))}.get(slot, ())
        checked = (*domains, *(host for host in endpoints if host not in domains
                               and any(host.endswith("." + domain) for domain in domains)))
        evidence = [(host, *domain_evidence(rules, host)) for host in checked]
        masked = next((host for host, _, uncertain in evidence if uncertain), "")
        if masked:
            findings[slot] = Finding(
                title, "warning", f"{masked} 前有规则集或复杂规则，无法确认最终命中。请核对实际连接。",
                "settings", "route.uncertain")
            continue
        pairs = [(host, actual) for host, actual, _ in evidence]
        mismatched = [(host, actual) for host, actual in pairs if actual and actual != target]
        if mismatched:
            host, actual = mismatched[0]
            findings[slot] = Finding(title, "error", f"{host} 可读规则指向「{actual}」，设置为「{target}」。", "settings", "route.mismatch")
        elif all(actual for _, actual in pairs):
            if broader:
                findings[slot] = Finding(title, "info",
                                         f"当前域名均直连。已移除的 {broader} 仍命中更宽的规则，请核对订阅。",
                                         code="route.broader_direct")
            elif slot == "domestic" and not settings.domestic_rules_verified:
                findings[slot] = Finding(title, "info", "当前域名均设置为直连。缺少旧覆写记录，未核验已删除的历史域名。",
                                         code="route.history_unknown")
            else:
                findings[slot] = Finding(title, "ok", f"可读域名规则指向「{target}」。", code="route.ok")
        else:
            count = sum(bool(actual) for _, actual in pairs)
            findings[slot] = Finding(title, "warning", f"确认 {count}/{len(pairs)} 条域名规则。"
                                     "若使用规则集，请核对实际连接。", "settings", "route.incomplete")
    target = bindings["other"]
    live = match_target(rules)
    if live == target:
        findings["other"] = Finding("其他流量规则", "ok", f"运行中的 MATCH 指向「{live}」。", code="route.ok")
    elif live:
        findings["other"] = Finding("其他流量规则", "error", f"当前 MATCH 指向「{live}」，待应用「{target}」。", "settings", "route.other_mismatch")
    else:
        findings["other"] = Finding("其他流量规则", "warning", "运行规则中没有可确认的 MATCH。", "settings", "route.incomplete")
    return findings


def recent_antigravity_issue(path, now, max_age=timedelta(minutes=15)):
    event = _antigravity_event(path, now, max_age)
    return event.detail if event and event.level == "warning" else ""


def _antigravity_event(path, now, max_age=timedelta(minutes=15), *, after=None):
    """Return only an allowlisted outcome and time, never log lines or prompts."""
    try:
        with path.open("rb") as log:
            log.seek(max(0, path.stat().st_size - 96 * 1024))
            lines = log.read(96 * 1024).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        stamp = re.match(r"\s*[IWEF](\d{4}) (\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?", line)
        if not stamp or len(line) > 4096 or re.search(r'\b(prompt|messages|contents|user_input)\b["\s:=]', line, re.I):
            continue
        try:
            event = datetime.strptime(f"{now.year}{stamp[1]} {stamp[2]}", "%Y%m%d %H:%M:%S").replace(
                tzinfo=now.tzinfo, microsecond=int((stamp[3] or "").ljust(6, "0")))
            if event - now > timedelta(days=1):
                event = event.replace(year=event.year - 1)
        except ValueError:
            continue
        if not timedelta(0) <= now - event <= max_age:
            continue
        # An event tied with the switch cannot be attributed to the new exit.
        if after is not None and event.timestamp() <= after:
            continue
        denied = re.search(r"LOCATION_NOT_ELIGIBLE|location is not (?:eligible|supported)", line, re.I)
        if denied or re.search(r"detected[_ ]location", line, re.I):
            location = re.search(r"detected[_ ]location[\\\"\s:=]{1,12}([A-Z]{2})\b", line, re.I)
            detected = f"，Google 判定地区为 {location[1].upper()}" if location else ""
            if denied:
                code, note = "model.region", f"记录了地区拒绝{detected}"
            elif location:
                code, note = "model.location", f"记录了地区信息{detected}，未确认模型回复"
            else:
                continue
        elif re.search(r"\b(?:stream)?generatecontent\b", line, re.I):
            if re.search(r"\b(?:RESOURCE_EXHAUSTED|HTTP\s+429|status[=: ]+429)\b", line, re.I):
                code, note = "model.limited", "模型请求受限，请核对频率或额度"
            elif re.search(r"\b(?:PERMISSION_DENIED|UNAUTHENTICATED|HTTP\s+40[13])\b", line, re.I):
                code, note = "model.permission", "模型请求被拒绝，请核对权限"
            elif re.search(r"\b(?:connection refused|no such host|network is unreachable)\b", line, re.I):
                code, note = "model.unreachable", "模型请求未能连通，请核对应用入口"
            elif re.search(r'\bfinish_?reason["\s:=]+STOP\b', line, re.I):
                code, note = "model.finished", "日志记录了生成结束，未核验回复内容"
            else:
                continue
        else:
            continue
        warning = code not in ("model.finished", "model.location")
        return Finding("Antigravity 模型", "warning" if warning else "info",
                       f"{event:%H:%M:%S} {note}。请以新请求结果确认。",
                       "google" if warning else "", code, service_slot="google", observed_at=event)
    return None


def shared_submenu(settings, data, group, leaf):
    """Describe only confirmed shared submenus, not unrelated groups using the same node."""
    child = data[group]["now"]
    routes = [ROUTE_SPECS[slot]["title"] for slot, target in settings.known_bindings.items()
              if data.get(target, {}).get("now") == child and nested_node(data, target, settings) == leaf]
    if len(routes) < 2:
        return ""
    return f"{'、'.join(routes)} 共用子组「{child}」，当前节点「{leaf}」。组内换点会同时影响这些线路。"


class _NestedEvidence(str):
    """Keep the dashboard fingerprint comparable. Bind repairs to a second, private digest."""
    path_key: str


def _diagnostic_evidence(runtime, rules, settings, data):
    key = fingerprint_config(runtime, rules, settings.route_bindings, data)
    # The common fingerprint resolves the terminal, but two submenus can
    # currently select the same leaf. A repair must still match both levels.
    paths = tuple(nested_stamp(data, group, data[group]["now"], settings)
                  for group in settings.known_bindings.values() if nested_node(data, group, settings))
    if not paths:
        return key
    evidence = _NestedEvidence(key)
    evidence.path_key = layout_signature(paths)
    return evidence


def current_evidence(api, settings):
    """Use only the same read-only fields that grounded the report."""
    runtime = api.configs()
    proxies = api.proxies()
    rules = api.rules() if core_mode(runtime) == "rule" else None
    return _diagnostic_evidence(runtime, rules, settings, proxies)


def require_current_evidence(api, settings, expected):
    actual = current_evidence(api, settings) if expected else ""
    if not expected or actual != expected or getattr(actual, "path_key", "") != getattr(expected, "path_key", ""):
        raise ValueError("自查后运行模式、规则或节点已变化。请重新自查，未执行修复。")


POOL_LABELS = {
    "inside": "节点在候选范围内", "outside": "节点不在候选范围内", "empty": "未选地区",
    "unavailable": "所选地区暂无节点", "pending": "等待节点加载", "indirect": "当前非组内代理节点",
}


def first_pool_readings(settings, proxies, source):
    """A per-session, non-identifying observation, not a saved node choice."""
    observations = {}
    for slot in ROUTE_ORDER:
        group = settings.route_bindings.get(slot)
        if str(proxies.get(group, {}).get("type", "")).lower() != "selector":
            continue
        pool = candidate_pool(proxies, group, group_policy(settings, group))
        if pool.current and pool.members:
            observations[(slot, group)] = f"{source}首次读取时{POOL_LABELS[pool.state]}（候选 {len(pool.nodes)} 个）"
    return observations


def _pool_status(settings, data, slot, group, policy, rules_ok):
    pool = candidate_pool(data, group, policy)
    state = pool.state
    labels = [name for name in pool.regions if name in NAMES.values() or name == "其他"]
    selected = "、".join(labels) if labels and len(labels) == len(pool.regions) <= 3 else f"{len(pool.regions)} 个地区"
    detail = f"{MODE_LABELS[policy['mode']]} · 已选 {selected} · 候选 {len(pool.nodes)} 个 · {POOL_LABELS[state]}。"
    warning = state in ("outside", "unavailable") or (state == "empty" and policy["auto_switch_enabled"])
    if state == "empty" and not policy["auto_switch_enabled"] and not policy["pinned_node"]:
        detail = ("未选候选地区，本程序不会自动换点。可在「全部节点」手动选择。"
                  if pool.current in pool.members else detail)
    if state == "outside":
        where = region(pool.current,data)
        if where in NAMES.values():
            detail += f"当前节点地区为{where}。"
        if policy["pinned_node"]:
            detail += "节点已锁定。需要换点时，先解锁再双击候选节点。"
        elif settings.paused:
            detail += "总开关已暂停，启动选点和日常换点均已停止。"
        elif not rules_ok or route_cooldown_remaining(settings, slot):
            detail += "规则未核验或仍在冷却，暂不自动换点。"
        elif not policy["auto_switch_enabled"] or not policy["monitor_enabled"]:
            detail += "仅在启动时核对已选地区。日常自动切换已关，可在「策略组」双击候选节点。"
        else:
            detail += "巡检时只会改选符合条件的候选节点。"
    elif state == "unavailable":
        detail += "已保留地区选择，请刷新订阅或重新选择地区。"
    elif warning:
        detail += "请先在监控面板点选候选地区。"
    return warning, "pool." + state, detail, f"{POOL_LABELS[state]}（候选 {len(pool.nodes)} 个）"


def _inspect_runtime(api, settings, data, runtime, findings, windows_proxy, port_open, owner):
    """Full and routing-only checks include system capture, port and repair evidence."""
    independent = owner is not None
    mode = core_mode(runtime)
    tun_config = runtime.get("tun")
    tun = tun_config.get("enable") if isinstance(tun_config, dict) else None
    tun = tun if type(tun) is bool else None
    try:
        proxy_state = windows_proxy()
        system_proxy = proxy_state.get("enabled")
    except READ_ERRORS:
        proxy_state = {}
        system_proxy = None
    state = {True: "开", False: "关"}
    mixed_port = runtime.get("mixed-port")
    mode_label = CORE_MODE_LABELS.get(mode, "未知")
    detail = (f"{mode_label}模式 · TUN {state.get(tun, '未知')} · 系统代理 {state.get(system_proxy, '未知')}"
              + (f" · 混合端口 {mixed_port}" if type(mixed_port) is int and mixed_port else ""))
    capture_disabled = tun is False and system_proxy is False
    port_only = False
    if independent and mode == "rule" and capture_disabled:
        from standalone.capture_center import confirmed_port_only
        port_only = confirmed_port_only(owner, mixed_port, proxy_state, port_open)
    if mode != "rule":
        detail += "。六路规则需要规则模式。" if mode else "。尚未读到核心运行模式。"
    elif port_only:
        detail += "。已按选择仅开本机端口。只有指定此代理的应用才会使用这条线路。"
    elif capture_disabled:
        detail += "。应用需要使用专用代理端口，或启用 TUN 或系统代理。"
    runtime_ok = mode == "rule" and (not capture_disabled or port_only)
    # A verified rule mode can be repaired even if WinINet belongs to another
    # client. Do not let its capture result authorize or block a rule write.
    if independent and mode == "rule":
        if tun is None or system_proxy is None:
            findings.append(Finding("接管状态", "warning", "Windows 代理或 TUN 状态未读全，请重新检测。",
                                    "settings", "independent.capture_unknown"))
        elif system_proxy or proxy_state.get("pac"):
            capture = getattr(owner, "capture", None)
            try:
                managed = bool(capture and capture.backend.lease.owns(owner.port))
            except OSError:
                managed = False
            if not managed or proxy_state.get("pac"):
                findings.append(Finding("接管状态", "warning", "系统代理或 PAC 未确认归属本软件，已保留现有设置。",
                                        "settings", "independent.capture_external"))
            elif tun:
                detail += "。当前为双开，请核对应用分流。"
    runtime_code = ("runtime.port_only" if port_only else "runtime.ok" if runtime_ok else
                    "runtime.capture_disabled" if mode == "rule" else
                    f"runtime.mode_{mode}" if mode in ("global", "direct") else "runtime.unknown")
    findings.append(Finding("运行模式", "ok" if runtime_ok else "warning", detail,
                            "" if runtime_ok else "settings", runtime_code))
    if independent:
        from standalone import windows_tun
        external = windows_tun.other_tun()
        if external is not False:
            findings.append(Finding('另一套 TUN 正在运行' if external else '外部 TUN 状态待核对',
                                    'warning',windows_tun.CONFLICT if external else windows_tun.UNKNOWN,
                                    'settings','independent.tun_conflict'))
        if tun is False and not windows_tun.elevated():
            findings.append(Finding('独立 TUN 权限','info',
                '系统代理和测速可在普通权限下使用。需要 TUN 时，点设置中的开关申请本次管理员授权。',
                code='independent.tun_permission'))
    findings.extend(_leak_findings(audit_mode(runtime, data)))
    protection = read_strict_route(api, runtime)
    findings.extend(_leak_findings(audit_capture(runtime, protection)))
    if protection.adjustable and protection.value is True:
        findings.append(Finding("TUN 严格路由（可选）", "info",
                                "运行配置已开启，限制普通 DNS 查询从其他网卡发出。未实测 DNS 路径。",
                                code="leak.tun_strict_route"))
    alternates = [key for key in ("external-controller-tls", "external-controller-unix",
                                  "external-controller-pipe") if runtime.get(key)]
    if alternates:
        findings.append(Finding(
            "备用控制器", "warning",
            f"检测到 {'、'.join(alternates)}，请核对内核的控制器配置和本机访问权限。",
            "settings", "runtime.alternate_controller",
        ))
    controller_addr = str(runtime.get("external-controller") or "")
    if controller_addr:
        host = controller_addr.rsplit(":", 1)[0].strip("[]")
        if host not in {"127.0.0.1", "localhost", "::1"}:
            findings.append(Finding(
                "控制器绑定", "warning",
                f"external-controller 绑定 {host}，非本机回环；请确认 Secret 与防火墙。",
                "settings", "runtime.controller_nonloopback",
            ))

    bindings = settings.route_bindings
    conflicts = route_domain_conflicts(settings)
    rules = None
    route_checks = {}
    if mode != "rule" and conflicts:
        findings.append(Finding("分流域名", "error", next(iter(conflicts.values())), "settings", "route.conflict"))
    if mode == "rule":
        try:
            rules = api.rules()
            status = application_status(rules, runtime, None if independent else api)
            if status:
                findings.append(Finding("应用分流", *status, "apps", "apps.status"))
            # LocalController.rules() verifies the file sets and active slot bindings.
            # Its installed list, not a classic override receipt, is the removal baseline.
            checked = settings
            if independent:
                checked = replace(settings, domestic_rules_verified=True,
                                  applied_domestic_domains=owner.live.settings.domestic_domains)
            route_checks = route_rule_findings(checked, rules)
            findings.extend(_with_active_paths(api, settings, route_checks).values())
            if "domestic" not in conflicts:
                mini = minimax_gap_finding(settings, rules)
                if mini:
                    findings.append(mini)
                elif (independent and MINIMAX_API in settings.domestic_domains
                      and _domain_match(rules, MINIMAX_API) == ("DIRECT", False, True)):
                    findings.append(Finding("MiniMax 国内接口", "ok", f"{MINIMAX_API} 已匹配直连规则。",
                                            code="domestic.minimax_verified"))
            findings.extend(_leak_findings(audit_match(rules, data)))
        except READ_ERRORS:
            findings.append(Finding("分流规则", "warning", "规则读取失败，无法确认六路去向。", "settings", "route.read_error"))
    evidence = _diagnostic_evidence(runtime, rules, settings, data) if mode and (mode != "rule" or rules is not None) else ""
    active_match = match_target(rules) if rules and mode == "rule" and route_checks else ""
    findings.extend(_leak_findings(audit_reliability(settings, data, other_target=active_match)))
    findings.extend(_leak_findings(static_advisories()))

    upgrade = ""
    if urlsplit(settings.api).hostname in {"127.0.0.1", "localhost", "::1"}:
        ports = [port for _, _, port in ROUTES]
        listening = [str(port) for port in ports if port_open(port)]
        detail = f"{len(ports)} 个专用端口均可连接。" if len(listening) == len(ports) else (
            f"可连接：{'、'.join(listening) or '无'}。仅使用 TUN 分流时也可检查实际应用出口。")
        findings.append(Finding("专用代理端口", "ok" if len(listening) == len(ports) else "info", detail))

        # A port check cannot establish ownership. Only the complete old
        # template inside this subscription's intact wrapper can do that.
        if (not independent and mode == "rule" and evidence and not conflicts and listening == ["17890", "17891"]
                and all(bindings[slot] not in data for slot in ("claude", "muse"))
                and all(data.get(bindings[slot], {}).get("type", "").lower() == "selector"
                        for slot in ("google", "codex"))):
            upgrade = legacy_upgrade_evidence(settings)
            if upgrade:
                findings.insert(0, Finding(
                    "旧双出站覆写", "error",
                    "旧脚本先占用了 17890、17891，六路分流未加载。17891 固定走 Codex，"
                    "缺少国产直连子规则，Claude 和 Muse 专用组也未创建。",
                    "settings", "route.legacy_pair",
                ))

    return rules, route_checks, protection, upgrade, evidence


def _service_rules(api, settings, mode, slot, findings):
    """Inspect the selected route only. A node test never proves the application's path."""
    if mode != "rule":
        findings.append(Finding("服务分流", "info", "未确认规则模式，仅检查指定出口。", code="service.route_unknown"))
        return None
    try:
        rules = api.rules()
        route = route_rule_findings(settings, rules)[slot]
    except READ_ERRORS:
        findings.append(Finding("服务分流", "warning", "规则读取失败，未确认实际分流。", code="route.read_error"))
        return None
    findings.append(route)
    if slot == "codex":
        # A robots.txt delay cannot attest to the API route, much less a Codex session.
        hosts = ("chatgpt.com", "api.openai.com")
        targets = tuple(explicit_domain_target(rules, host) for host in hosts)
        aligned = all(target == settings.route_bindings[slot] for target in targets)
        note = ("两者的可读规则均指向 Codex 组。" if aligned else
                "未确认两者都指向 Codex 组，请核对新连接。")
        findings.append(Finding("ChatGPT 与 OpenAI API 分流", "info",
                                f"chatgpt.com 和 api.openai.com：{note}未向 API 发起请求。",
                                code="service.codex_rules" if aligned else "service.route_unknown"))
    return rules


def _subscription_finding(load):
    # Keep source names, local paths and profile identifiers out of shareable text.
    counts = load.short_hint()
    if any(row.count == 0 and not row.reason for row in load.sources):
        return Finding("附加来源", "warning", counts + "。可补载空来源，保留当前勾选和选点。",
                       "hydrate", "subscriptions.empty")
    if load.needs_check:
        step = ("请核对订阅和过滤条件。已载入的来源不会被覆盖。" if any(
            row.count_differs for row in load.sources) else "请到「连接与订阅」刷新并核对当前配置。")
        return Finding("附加来源", "warning", counts + "。" + step, "subscriptions", "subscriptions.check")
    return Finding("附加来源", "ok", counts + "。", code="subscriptions.loaded")


def run_diagnostics(settings, *, controller=Controller, windows_proxy=read_windows_proxy_state,
                    port_open=port_listening, log_path=None, now=None, initial_pools=None, routing_only=False,
                    domestic_retry_after=0, startup_status=None, service_slot="", model_log_after=None,
                    subscription_status=None):
    """An explicit service check uses only built-in targets or the selected DIRECT list."""
    if routing_only:
        service_slot = ""
    elif service_slot != "" and service_slot not in SERVICE_SLOTS:
        raise ValueError("请选择支持入口检查的服务。")
    now = now or datetime.now()
    api = controller(settings)
    independent = getattr(api, "independent_controller", False) is True
    owner = getattr(api, "owner", None) if independent else None
    try:
        # A detached LocalController would otherwise fall back to raw HTTP.
        if independent and (owner is None or not owner.owned() or owner.live.failed):
            raise ValueError("独立内核归属未确认")
        data = api.proxies()
        if not isinstance(data, dict):
            raise ValueError("invalid proxy snapshot")
    except READ_ERRORS as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if type(status) is not int:
            match = re.search(r"控制器返回\s*HTTP\s*(\d{3})(?!\d)", str(exc))
            status = int(match[1]) if match else 0
        if 500 <= status < 600:
            return DiagnosticReport(now, (Finding(
                "控制器连接", "error", f"读取代理列表时控制器返回 HTTP {status}。请稍后重新自查。",
                "recheck", "controller.unavailable"),), routing_only=routing_only,
                independent=independent, service_slot=service_slot)
        auth = status in (401, 403)
        detail = "控制器拒绝认证。请重新绑定 FlClash，或检查手动填写的 Secret。" if auth else (
            "无法读取代理列表。请确认 FlClash 已启动，再一键连接。")
        if independent:
            detail = "无法读取独立内核，请到「连接与订阅」核对本机连接。"
        return DiagnosticReport(now, (Finding("控制器连接", "error", detail, "bind"),),
                                routing_only=routing_only, independent=independent,
                                service_slot=service_slot)

    findings = [Finding("控制器连接", "ok", f"已读取 {len(data)} 个节点及策略组。")]
    subscription_profile = None
    if subscription_status and not independent and not service_slot:
        from classic_multisub import inspect_load
        load = inspect_load(settings, api, subscription_status)
        if load is not None:
            findings.append(_subscription_finding(load))
            subscription_profile = load.profile_id
    try:
        runtime = api.configs()
    except READ_ERRORS:
        runtime = {}
    mode = core_mode(runtime)
    bindings = settings.route_bindings
    if service_slot:
        rules = _service_rules(api, settings, mode, service_slot, findings)
        route_checks, protection, upgrade = {}, None, ""
        evidence = (_diagnostic_evidence(runtime, rules, settings, data)
                    if mode and (mode != "rule" or rules is not None) else "")
    else:
        rules, route_checks, protection, upgrade, evidence = _inspect_runtime(
            api, settings, data, runtime, findings, windows_proxy, port_open, owner)

    probe_tasks = []
    targets_seen = set()
    submenus_seen = set()
    slots = (service_slot,) if service_slot else ROUTE_ORDER
    for slot in slots:
        title = ROUTE_SPECS[slot]["title"]
        target = bindings[slot]
        item = data.get(target, {})
        kind = item.get("type", "").lower()
        status = (startup_status or {}).get((slot, target))
        progress = f"自查开始时正在核对启动地区，{status}。" if status else ""
        if slot == "domestic" and target != "DIRECT":
            findings.append(Finding(title, "error", "未绑定 DIRECT，已跳过直连测速。", "settings",
                                    "route.unsupported", service_slot=slot))
            continue
        if target == "DIRECT" and slot in ("domestic", "other"):
            endpoint = "DIRECT"
        elif upgrade and slot in ("claude", "muse"):
            findings.append(Finding(title, "info", f"旧版覆写中没有「{target}」，升级后需复查。"))
            continue
        elif kind not in ("selector", *(AUTO_GROUP_TYPES if slot == "other" else ())):
            findings.append(Finding(title, "error", f"「{target}」未加载或不支持这一流量用途。{progress}",
                                    "settings", "route.unsupported", service_slot=service_slot))
            continue
        elif target in targets_seen or (service_slot and list(settings.known_bindings.values()).count(target) > 1):
            findings.append(Finding(title, "error", f"「{target}」已分配给另一条流量，组内选点会同时影响它们。",
                                    "settings", "route.conflict", service_slot=service_slot))
            continue
        elif leaf := nested_node(data, target, settings):
            targets_seen.add(target)
            endpoint = leaf
            policy = group_policy(settings, target)
            child = item["now"]
            if child not in submenus_seen:
                submenus_seen.add(child)
                if notice := shared_submenu(settings, data, target, leaf):
                    findings.append(Finding("线路共用子组", "info", notice, code="route.shared_submenu"))
            detail = f"「{target}」 → 子组「{child}」 → 当前节点「{leaf}」。"
            detail += "定时测速" if policy["monitor_enabled"] else "仅手动测速"
            detail += "，本程序只读核对当前节点，不自动换点。"
            if mode != "rule":
                detail += "分流未确认，仅检测指定节点。"
            findings.append(Finding(title, "ok", detail, code="pool.nested"))
        else:
            targets_seen.add(target)
            endpoint, terminal_kind = resolve_terminal(target, data)
            # A partial submenu can have a plausible 'now' but no membership
            # list. Never use the general resolver as proof of that path.
            direct_other = slot == "other" and item.get("now") == "DIRECT"
            if kind == "selector" and not direct_other and (
                    terminal_kind != "node" or endpoint != item.get("now")
                    or not direct_member(data, target, endpoint)):
                findings.append(Finding(title, "error", f"「{target}」当前未选中组内独立代理节点，已跳过探测。请在「策略组」双击候选节点。",
                                        slot, "route.unsafe_terminal", service_slot=service_slot))
                continue
            if slot == "other" and terminal_kind != "node":
                endpoint = target
            policy = group_policy(settings, target)
            state = "定时测速" if policy["monitor_enabled"] else "仅手动测速"
            pinned = policy["pinned_node"]
            automatic = policy["auto_switch_enabled"]
            if kind != "selector":
                state += " · 由内核选点"
            elif automatic:
                state += " · 本组自动切换开启"
                if settings.paused:
                    state += " · 总开关已关闭"
            else:
                state += " · 本组自动切换关闭"
            if mode != "rule":
                state += " · 分流未确认，仅检测指定节点"
            if pinned:
                state += " · 已锁定" if pinned == endpoint else " · 锁定节点与当前出口不同"
            can_switch = kind == "selector" and members(data, target)
            warning = (pinned and pinned != endpoint) or (policy["auto_switch_enabled"] and not can_switch)
            pool_detail, code, history = "", "", ""
            if not service_slot and kind == "selector":
                issue, code, pool_detail, reading = _pool_status(
                    settings, data, slot, target, policy,
                    slot in route_checks and route_checks[slot].level == "ok",
                )
                initial = (initial_pools or {}).get((slot, target))
                if initial and not initial.endswith(reading):
                    history = initial
                warning = warning or issue
            findings.append(Finding(title, "warning" if warning else "ok",
                                    f"「{target}」 / {endpoint} · {state}。{pool_detail}{progress}",
                                    slot if warning else "", code, history=history))
        if routing_only:
            continue
        if slot == "google":
            if not service_slot:
                probe_tasks.append(("Google 通用连通", slot, endpoint, "https://www.gstatic.com/generate_204", "204"))
            probe_tasks.append(("Antigravity 服务入口", slot, endpoint, "https://daily-cloudcode-pa.googleapis.com/", "404"))
        elif slot == "claude":
            probe_tasks.extend((
                ("Claude 订阅入口", slot, endpoint, "https://claude.ai/", "200-499"),
                ("Anthropic API", slot, endpoint, "https://api.anthropic.com/", "200-499"),
            ))
        elif slot == "muse":
            probe_tasks.append(("Muse Model API", slot, endpoint, "https://api.meta.ai/v1/models", "200-499"))
        elif slot == "domestic":
            if slot in route_domain_conflicts(settings):
                findings.append(Finding("国产接口检查", "warning", "域名与其他策略组重叠，已暂停直连测速。",
                                        "settings", "domestic.conflict", service_slot=slot))
                continue
            selected = domestic_probe_targets(settings)
            if not selected and service_slot:
                findings.append(Finding("国产接口检查", "info", "未勾选国产测速项，直连规则保持不变。",
                                        "domestic", "domestic.unselected", service_slot=slot))
                continue
            if selected and domestic_retry_after > 0:
                findings.append(Finding("国产接口检查", "info",
                                        f"控制器已暂停本轮直连测速，{math.ceil(domestic_retry_after)} 秒后可重试。",
                                        "domestic", "domestic.cooldown", service_slot=slot))
                continue
            for domain in selected:
                # A selected domain is not a URL, proxy address or IP literal.
                if not re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z][a-zA-Z0-9-]*", domain):
                    findings.append(Finding("国产接口检查", "warning", "已跳过无效的测速域名。", "domestic",
                                            "domestic.invalid", service_slot=slot))
                    continue
                name = ("MiniMax · " if domain in MINIMAX_HOSTS else "") + domestic_probe_host(domain)
                probe_tasks.append((f"国产接口 {name}", slot, endpoint, domestic_probe_url(domain), "200-499"))
            findings.append(Finding(
                "国产接口检查", "info",
                f"已选择 {len(selected)}/{len(settings.domestic_domains)} 个域名；选择只影响测速，不改变 DIRECT 分流。",
            ))
        else:
            url = ROUTE_SPECS[slot]["probe_url"]
            label = "ChatGPT 网页入口" if slot == "codex" and service_slot else f"{title}连通"
            probe_tasks.append((label, slot, endpoint, url, "204" if slot == "other" else "200-499"))

    def probe_one(item):
        title, slot, endpoint, url, expected = item
        # The full ownership checks bracket the scan. Check the live instance
        # between requests without enumerating Windows listeners per domain.
        if independent and (api.owner is not owner or owner.live.failed):
            raise ProbeScopeChanged("独立内核归属已变化")
        if slot in RELIABILITY_ROUTES:
            remaining = route_cooldown_remaining(settings, slot, now=datetime.now().timestamp())
            if remaining > 0:
                remaining = max(1, math.ceil(remaining))
                kind = settings.route_cooldowns.get(slot + ":kind", "")
                reason = COOLDOWN_KIND_LABELS.get(kind, "冷却")
                return Finding(title, "info", f"{reason}，探测已暂停，剩余约 {remaining} 秒，不切节点。", slot,
                               "service.cooldown", retry_after=remaining, cooldown_kind=kind)
            probe = api.service_probe(endpoint, url, timeout_ms=4000, expected=expected)
            if probe.source == "controller":
                if probe.status == 200 and probe.delay > 0:
                    return Finding(title, "ok", f"指定节点测速 {probe.delay} ms。服务 HTTP 状态和账号权限未验证。",
                                   code="probe.delay")
                if probe.status in (401, 403):
                    return Finding(title, "warning", f"控制器拒绝测速请求（HTTP {probe.status}），请重新连接。",
                                   "bind", "controller.permission")
                if probe.status == 429:
                    retry = retry_after_seconds(probe.headers) or 60
                    return Finding(title, "warning", f"控制器限制测速频率，暂停 {retry} 秒。",
                                   slot, "controller.rate_limit", retry, "rate_limit")
                return Finding(title, "warning", f"控制器测速未取得有效延迟（HTTP {probe.status}）。"
                               "未获取模型服务的响应状态。可在首页选中该线路，点「复测本组」。",
                               slot, "probe.unverified")
            if probe.status == 429:
                body = probe.body if isinstance(probe.body, dict) else {}
                error = body.get("error") if isinstance(body.get("error"), dict) else {}
                details = error.get("details") or body.get("details")
                spend_cap = isinstance(details, dict) and details.get("error_code") == "enforced_spend_limit_reached"
                retry = retry_after_seconds(probe.headers) or (3600 if spend_cap else 600)
                kind = "spend_cap" if spend_cap else "rate_limit"
                detail = ("账户支出/使用上限，暂停探测并等待恢复；不切节点。" if spend_cap
                          else f"普通限流，冷却 {retry} 秒；不重复探测、不切节点。")
                return Finding(title, "warning", detail, slot, "service.spend_limit" if spend_cap else "service.rate_limit",
                               retry_after=retry, cooldown_kind=kind)
            if probe.status in (401, 403):
                return Finding(title, "warning",
                               f"HTTP {probe.status}，入口拒绝访问。请核对鉴权或访问限制，不切节点。",
                               slot, "service.permission")
            if probe.status >= 500:
                return Finding(title, "warning", f"HTTP {probe.status}：服务暂时异常，退避 60 秒。", slot,
                               "service.transient", retry_after=60, cooldown_kind="transient")
            if 200 <= probe.status < 500:
                return Finding(title, "ok", f"入口有响应，HTTP {probe.status}，{probe.delay} ms。模型回复未验证。",
                               code="service.reachable")
            if probe.status == 0:
                return Finding(title, "warning", "本次服务入口不可达，请核对线路后再试。", slot, "service.unreachable")
            return Finding(title, "warning", "未获得预期响应，请查看线路后重试。", slot, "probe.failed")
        timeout = settings.domestic_timeout_ms if slot == "domestic" else 4000
        delay = api.delay(endpoint, url=url, timeout_ms=timeout, expected=expected)
        if type(delay) is not int or delay <= 0 or (slot == "domestic" and delay > timeout):
            if slot == "domestic":
                return Finding(title, "warning", "直连测速未获得有效延迟。可在「国产测速项」修复并复测，"
                               "未验证模型回复和账号权限。", slot, "domestic.probe_failed")
            return Finding(title, "warning", "未获得预期响应。可查看对应线路，再试一次自查。", slot, "probe.failed")
        if slot == "domestic":
            label = "API 入口直连可达" if url.endswith(("/v1/models", "/v1/chat/completions")) else "直连测速通过"
            return Finding(title, "ok", f"{label}，{delay} ms。未验证账号和模型回复。", code="domestic.probe_ok")
        if slot in ("google", "codex") and expected != "204":
            return Finding(title, "ok", f"指定节点测速 {delay} ms。未验证服务 HTTP 状态、账号或模型回复。",
                           code="probe.delay")
        return Finding(title, "ok", f"目标可达，{delay} ms。", code="probe.delay")

    domestic_stopped = Event()

    def run_probe(item):
        try:
            return probe_one(item)
        except READ_ERRORS as exc:
            title, slot = item[:2]
            if isinstance(exc, ProbeScopeChanged):
                if slot == "domestic":
                    domestic_stopped.set()
                return Finding(title, "info", "测速期间线路已变化，已丢弃旧结果，请重新自查。",
                               slot, "probe.changed")
            if slot == "domestic" and isinstance(exc, ProbeUnavailable):
                domestic_stopped.set()
                retry = min(86400, max(1, math.ceil(exc.retry_after or 60)))
                return Finding(title, "warning",
                               f"控制器暂时无法测速，已暂停直连测试 {retry} 秒。请核对连接或稍后重试。",
                               slot, "domestic.paused", retry_after=retry)
            return Finding(title, "warning", "本项测速未完成，请检查控制器和节点后重试。",
                           slot, "probe.unavailable")

    def run_batch(batch):
        results = []
        blocked = False
        for task in batch:
            if blocked or (task[1] == "domestic" and domestic_stopped.is_set()):
                results.append(Finding(task[0], "info", "同一线路已暂停探测，本项已跳过。",
                                       code="service.skipped"))
                continue
            result = run_probe(task)
            # Generic Google connectivity is not an Antigravity endpoint test.
            if not (task[1] == "google" and task[4] == "204"):
                result = replace(result, service_slot=task[1])
            results.append(result)
            blocked = (result.code in ("controller.permission", "probe.changed") or
                       (result.retry_after > 0 and result.code != "service.cooldown"))
        return results

    if routing_only:
        findings.append(Finding("检查范围", "info", "本次只核对连接、分流规则和运行状态，未向各服务发起测速。"))
    elif probe_tasks:
        # Parallel across routes. A new backoff on the first service endpoint
        # must stop the next request for the same route in this very report.
        batches = {}
        for index, task in enumerate(probe_tasks):
            key = task[1] if task[1] in RELIABILITY_ROUTES else index
            if task[1] == "domestic":
                # Match the panel's four in-flight requests and honour a pause across all lanes.
                key = ("domestic", index % 4)
            batches.setdefault(key, []).append(task)
        with ThreadPoolExecutor(max_workers=min(8, len(batches))) as executor:
            for results in executor.map(run_batch, batches.values()):
                findings.extend(results)
    check_log = not routing_only and service_slot in ("", "google")
    if check_log and log_path is None and os.environ.get("APPDATA"):
        log_path = Path(os.environ["APPDATA"]) / "Antigravity" / "logs" / "language_server.log"
    if check_log:
        event = None
        if log_path and (model_log_after is None or model_log_after < now.timestamp()):
            event = _antigravity_event(log_path, now, after=model_log_after)
        findings.append(event or Finding("Antigravity 模型", "info",
                                         "只验证服务入口，模型回复请在 Antigravity 内发短消息确认。"))
    if not routing_only:
        findings.append(Finding("AI 服务检查范围", "info",
                                "测速只核对入口，无法证实账号权限或模型回复。多个模型共用同一中转域名时，"
                                "域名规则无法区分模型。请在首页选中服务并打开实时流量，核对新连接的去向。",
                                code="service.scope"))
    if evidence:
        try:
            if any(item.code == "probe.changed" for item in findings):
                raise ValueError("测速期间线路已变化")
            if independent and (api.owner is not owner or not owner.owned() or owner.live.failed):
                raise ValueError("独立内核归属已变化")
            require_current_evidence(api, settings, evidence)
        except READ_ERRORS:
            # Keep the readout for the originating controller. The completion
            # handler consumes real backoffs once before making the inert copy.
            findings.insert(0, Finding("自查结果待更新", "warning",
                                       "检查期间节点、规则或连接发生变化，仅供回顾。请重新自查。",
                                       "", "route.result_stale"))
            evidence = ""
    names = _diagnostic_aliases(settings, data, rules)
    if settings.secret:
        findings = [replace(item, title=_mask_secret(item.title, settings.secret),
                            detail=_mask_secret(item.detail, settings.secret)) for item in findings]
        names = {_mask_secret(name, settings.secret): alias for name, alias in names.items()}
    return DiagnosticReport(now, tuple(findings), evidence, tuple(names.items()), upgrade if evidence else "",
                            protection=protection if evidence else None, routing_only=routing_only,
                            independent=independent, service_slot=service_slot,
                            subscription_profile=subscription_profile)

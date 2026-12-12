"""Read-only troubleshooting for the controller, routes and service endpoints."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from requests import RequestException

from flclash_setup import ROUTES, port_listening
from monitor import (
    APP_VERSION, AUTO_GROUP_TYPES, CORE_MODE_LABELS, RELIABILITY_ROUTES, ROUTE_ORDER, ROUTE_SPECS,
    Controller, core_mode, domestic_probe_targets, group_policy, members, read_windows_proxy_state, route_domain_conflicts,
    retry_after_seconds, route_cooldown_remaining,
)
from leakguard import (audit_capture, audit_match, audit_mode, audit_reliability,
                       fingerprint_config, resolve_terminal, static_advisories)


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


@dataclass(frozen=True)
class DiagnosticReport:
    time: datetime
    findings: tuple
    evidence: str = ""

    @property
    def headline(self):
        failures = sum(item.level == "error" for item in self.findings)
        warnings = sum(item.level == "warning" for item in self.findings)
        return f"{failures} 项异常，{warnings} 项需留意" if failures or warnings else "已检查的项目未发现异常"

    @property
    def action(self):
        for level in ("error", "warning"):
            for item in self.findings:
                if item.action and item.level == level:
                    return item.action
        return ""

    @property
    def ordered_findings(self):
        return tuple(item for level in LEVELS for item in self.findings if item.level == level)

    def summary(self):
        lines = [f"FlClash 节点监控 v{APP_VERSION} · 自查", self.time.strftime("%Y-%m-%d %H:%M:%S"),
                 self.headline, ""]
        lines.extend(f"[{LEVELS[item.level]}] {item.title}  {item.detail}" for item in self.ordered_findings)
        return "\n".join(lines)


@dataclass(frozen=True)
class RepairPlan:
    kind: str
    summary: str
    detail: str


def diagnostic_repair_plan(report):
    """Return only repairs whose scope and ownership are known from the report."""
    if not report or not report.evidence:
        return None
    if any(item.code in {"route.conflict", "route.uncertain", "route.unsupported", "route.repair_unchanged",
                         "route.incomplete", "route.read_error", "route.result_stale"} for item in report.findings):
        return None
    override = any(item.code in {
        "route.mismatch", "route.stale", "route.other_mismatch",
    } for item in report.findings)
    if override:
        return RepairPlan(
            "override", "应用六路分流并复查",
            "将再次核对当前规则和托管脚本，仅重新应用本程序已有的覆写。"
            "确认后需要重启 FlClash，网络会短暂中断。",
        )
    wrong_mode = any(item.code in {"runtime.mode_global", "runtime.mode_direct"}
                     for item in report.findings)
    if wrong_mode:
        return RepairPlan(
            "rule_mode", "切换规则模式并复查",
            "只把 Mihomo 出站模式改为规则，不重启 FlClash，不切换节点或 TUN。",
        )
    return None


def error_report(detail, action=""):
    return DiagnosticReport(datetime.now(), (Finding("一键自查", "error", detail, action),))


def _leak_findings(items):
    return [Finding(item.title, item.level, item.detail, item.action, item.code)
            for item in items]


def redact_text(value, secret=""):
    """Shared by diagnostic export, clipboard summaries and event logs."""
    text = str(value or "")
    text = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s，。；、]+", "[URL]", text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+[^\s,;，；]+", "[凭据]", text)
    text = re.sub(
        r"""(?ix)(["']?(?:authorization|api[-_]?key|access[-_]?token|token|secret|password|cookie)["']?
             \s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;，；]+)""",
        r"\1[凭据]", text)
    text = re.sub(r"\b(?:sk-[a-zA-Z0-9_-]{12,}|gh[pousr]_[a-zA-Z0-9]{12,}|github_pat_[\w-]{12,})", "[凭据]", text)
    return text.replace(secret, "•••") if secret else text


def diagnostic_export_payload(report, settings, *, app_version=APP_VERSION):
    """Allowlisted, redacted diagnostic export; never dumps full config."""
    def clean(text):
        return redact_text(text, settings.secret)

    findings = [{
        "title": clean(item.title),
        "level": item.level,
        "detail": clean(item.detail),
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
        "headline": clean(report.headline),
        "route_bindings": {slot: clean(settings.route_bindings.get(slot, ""))
                           for slot in ROUTE_ORDER},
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
        if (rule.get("extra") or {}).get("disabled"):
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


def route_rule_findings(settings, rules):
    bindings = settings.route_bindings
    hosts = {
        "google": ("daily-cloudcode-pa.googleapis.com", "aicode.googleapis.com"),
        "codex": settings.codex_domains,
        "claude": settings.claude_domains,
        "muse": settings.muse_domains,
        "domestic": settings.domestic_domains,
    }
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
                     "muse": ("api.meta.ai",)}.get(slot, ())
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
                findings[slot] = Finding(title, "info", "当前域名均指向 DIRECT。缺少旧覆写记录，未核验已删除的历史域名。",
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
    """Return only known error fields from the tail of the desktop language server log."""
    try:
        with path.open("rb") as log:
            log.seek(max(0, path.stat().st_size - 96 * 1024))
            lines = log.read(96 * 1024).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        stamp = re.search(r"\b[IWEF](\d{4}) (\d\d:\d\d:\d\d)", line)
        if not stamp or not re.search(
                r"LOCATION_NOT_ELIGIBLE|location is not (?:eligible|supported)|detected[_ ]location", line, re.I):
            continue
        try:
            event = datetime.strptime(f"{now.year}{stamp[1]} {stamp[2]}", "%Y%m%d %H:%M:%S")
            if event - now > timedelta(days=1):
                event = event.replace(year=event.year - 1)
        except ValueError:
            continue
        if not timedelta(0) <= now - event <= max_age:
            continue
        location = re.search(r"detected[_ ]location[\\\"\s:=]{1,12}([A-Z]{2})\b", line, re.I)
        detected = f"，Google 判定地区为 {location[1].upper()}" if location else ""
        return f"{event:%H:%M:%S} 记录了地区拒绝{detected}。这是最近一次日志记录，请以新请求结果确认。"
    return ""


def current_evidence(api, settings):
    """Use only the same read-only fields that grounded the report."""
    runtime = api.configs()
    proxies = api.proxies()
    rules = api.rules() if core_mode(runtime) == "rule" else None
    return fingerprint_config(runtime, rules, settings.route_bindings, proxies)


def require_current_evidence(api, settings, expected):
    if not expected or current_evidence(api, settings) != expected:
        raise ValueError("自查后运行模式、规则或节点已变化。请重新自查，未执行修复。")


def run_diagnostics(settings, *, controller=Controller, windows_proxy=read_windows_proxy_state,
                    port_open=port_listening, log_path=None, now=None):
    now = now or datetime.now()
    api = controller(settings)
    try:
        data = api.proxies()
        if not isinstance(data, dict):
            raise ValueError("invalid proxy snapshot")
    except READ_ERRORS as exc:
        auth = re.fullmatch(r"控制器返回 HTTP (401|403)", str(exc))
        detail = "控制器拒绝认证。请重新绑定 FlClash，或检查手动填写的 Secret。" if auth else (
            "无法读取代理列表。请确认 FlClash 已启动，再一键连接。")
        return DiagnosticReport(now, (Finding("控制器连接", "error", detail, "bind"),))

    findings = [Finding("控制器连接", "ok", f"已读取 {len(data)} 个节点及策略组。")]
    try:
        runtime = api.configs()
    except READ_ERRORS:
        runtime = {}
    mode = core_mode(runtime)
    tun_config = runtime.get("tun")
    tun = tun_config.get("enable") if isinstance(tun_config, dict) else None
    tun = tun if type(tun) is bool else None
    try:
        system_proxy = windows_proxy().get("enabled")
    except READ_ERRORS:
        system_proxy = None
    state = {True: "开", False: "关"}
    mixed_port = runtime.get("mixed-port")
    mode_label = CORE_MODE_LABELS.get(mode, "未知")
    detail = (f"{mode_label}模式 · TUN {state.get(tun, '未知')} · 系统代理 {state.get(system_proxy, '未知')}"
              + (f" · 混合端口 {mixed_port}" if type(mixed_port) is int and mixed_port else ""))
    capture_disabled = tun is False and system_proxy is False
    if mode != "rule":
        detail += "。六路规则需要规则模式。" if mode else "。尚未读到核心运行模式。"
    elif capture_disabled:
        detail += "。应用需要使用专用代理端口，或启用 TUN 或系统代理。"
    runtime_ok = mode == "rule" and not capture_disabled
    runtime_code = ("runtime.ok" if runtime_ok else
                    "runtime.capture_disabled" if mode == "rule" else
                    f"runtime.mode_{mode}" if mode in ("global", "direct") else "runtime.unknown")
    findings.append(Finding("运行模式", "ok" if runtime_ok else "warning", detail,
                            "" if runtime_ok else "settings", runtime_code))
    findings.extend(_leak_findings(audit_mode(runtime, data)))
    findings.extend(_leak_findings(audit_capture(runtime)))
    alternates = [key for key in ("external-controller-tls", "external-controller-unix",
                                  "external-controller-pipe") if runtime.get(key)]
    if alternates:
        findings.append(Finding(
            "备用控制器", "warning",
            f"检测到 {'、'.join(alternates)}；可能绕过 Secret/本机边界，请在 FlClash 中核对。",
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
    if mode != "rule" and conflicts:
        findings.append(Finding("分流域名", "error", next(iter(conflicts.values())), "settings", "route.conflict"))
    if mode == "rule":
        try:
            rules = api.rules()
            findings.extend(route_rule_findings(settings, rules).values())
            findings.extend(_leak_findings(audit_match(rules, data)))
        except READ_ERRORS:
            findings.append(Finding("分流规则", "warning", "规则读取失败，无法确认六路去向。", "settings", "route.read_error"))
    evidence = fingerprint_config(runtime, rules, bindings, data) if mode and (mode != "rule" or rules is not None) else ""
    findings.extend(_leak_findings(audit_reliability(settings, data)))
    findings.extend(_leak_findings(static_advisories()))

    if urlsplit(settings.api).hostname in {"127.0.0.1", "localhost", "::1"}:
        ports = [port for _, _, port in ROUTES]
        listening = [str(port) for port in ports if port_open(port)]
        detail = f"{len(ports)} 个专用端口均可连接。" if len(listening) == len(ports) else (
            f"可连接：{'、'.join(listening) or '无'}。仅使用 TUN 分流时也可检查实际应用出口。")
        findings.append(Finding("专用代理端口", "ok" if len(listening) == len(ports) else "info", detail))

    probe_tasks = []
    targets_seen = set()
    for slot in ROUTE_ORDER:
        title = ROUTE_SPECS[slot]["title"]
        target = bindings[slot]
        item = data.get(target, {})
        kind = item.get("type", "").lower()
        if target == "DIRECT" and slot in ("domestic", "other"):
            endpoint = "DIRECT"
        elif kind not in ("selector", *(AUTO_GROUP_TYPES if slot == "other" else ())):
            findings.append(Finding(title, "error", f"「{target}」未加载或不支持这一流量用途。",
                                    "settings", "route.unsupported"))
            continue
        elif target in targets_seen:
            findings.append(Finding(title, "error", f"「{target}」已分配给另一条流量，组内选点会同时影响它们。",
                                    "settings", "route.conflict"))
            continue
        else:
            targets_seen.add(target)
            endpoint, terminal_kind = resolve_terminal(target, data)
            if slot != "other" and (terminal_kind != "node" or
                                    (slot in RELIABILITY_ROUTES and endpoint != item.get("now"))):
                findings.append(Finding(title, "error", f"「{target}」没有可确认的独立代理节点，已跳过外部探测。",
                                        slot, "route.unsafe_terminal"))
                continue
            if slot == "other" and terminal_kind != "node":
                endpoint = target
            policy = group_policy(settings, target)
            state = "监控" if policy["monitor_enabled"] else "监控关闭"
            pinned = policy["pinned_node"]
            automatic = policy["auto_switch_enabled"] and not settings.paused and not pinned
            state += " · " + ("自动切换" if automatic else "自动切换关闭")
            if mode != "rule":
                state += " · 分流未确认，仅检测指定节点"
            if pinned:
                state += " · 已锁定" if pinned == endpoint else " · 锁定节点与当前出口不同"
            can_switch = kind == "selector" and members(data, target)
            warning = (pinned and pinned != endpoint) or (policy["auto_switch_enabled"] and not can_switch)
            findings.append(Finding(title, "warning" if warning else "ok",
                                    f"「{target}」 / {endpoint} · {state}。", slot if warning else ""))
        if slot == "google":
            probe_tasks.extend((
                ("Google 通用连通", slot, endpoint, "https://www.gstatic.com/generate_204", "204"),
                ("Antigravity 服务入口", slot, endpoint, "https://daily-cloudcode-pa.googleapis.com/", "404"),
            ))
        elif slot == "claude":
            probe_tasks.extend((
                ("Claude 订阅入口", slot, endpoint, "https://claude.ai/", "200-499"),
                ("Anthropic API", slot, endpoint, "https://api.anthropic.com/", "200-499"),
            ))
        elif slot == "muse":
            probe_tasks.append(("Muse Model API", slot, endpoint, "https://api.meta.ai/v1/models", "200-499"))
        elif slot == "domestic":
            if slot in conflicts:
                findings.append(Finding("国产接口检查", "warning", "域名与其他策略组重叠，已暂停直连测速。", "settings"))
                continue
            selected = domestic_probe_targets(settings)
            probe_tasks.extend((f"国产接口 {domain}", slot, endpoint, f"https://{domain}/", "200-499")
                               for domain in selected)
            findings.append(Finding(
                "国产接口检查", "info",
                f"已选择 {len(selected)}/{len(settings.domestic_domains)} 个域名；选择只影响测速，不改变 DIRECT 分流。",
            ))
        else:
            url = ROUTE_SPECS[slot]["probe_url"]
            probe_tasks.append((f"{title}连通", slot, endpoint, url, "204" if slot == "other" else "200-499"))

    def probe_one(item):
        title, slot, endpoint, url, expected = item
        if slot in RELIABILITY_ROUTES:
            remaining = route_cooldown_remaining(settings, slot, now=datetime.now().timestamp())
            if remaining > 0:
                remaining = max(1, round(remaining))
                return Finding(title, "info", f"探测暂停中，剩余约 {remaining} 秒，不切节点。", slot,
                               "service.cooldown", cooldown_kind=settings.route_cooldowns.get(slot + ":kind", ""))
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
                return Finding(title, "warning", f"未获得有效延迟（控制器 HTTP {probe.status}）。"
                               "请检查节点或网络，模型服务状态未知。", slot, "probe.unverified")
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
                               f"HTTP {probe.status}：出口可达，凭据或权限问题；请检查鉴权/连接设置，不切节点。",
                               slot, "service.permission")
            if probe.status >= 500:
                return Finding(title, "warning", f"HTTP {probe.status}：服务暂时异常，退避 60 秒。", slot,
                               "service.transient", retry_after=60, cooldown_kind="transient")
            if 200 <= probe.status < 500:
                return Finding(title, "ok", f"目标可达，HTTP {probe.status}，{probe.delay} ms。")
            return Finding(title, "warning", "未获得预期响应，请查看线路后重试。")
        timeout = settings.domestic_timeout_ms if slot == "domestic" else 4000
        delay = api.delay(endpoint, url=url, timeout_ms=timeout, expected=expected)
        if delay is None:
            return Finding(title, "warning", "未获得预期响应。可查看对应线路，再试一次自查。",
                           slot if slot != "domestic" else "")
        return Finding(title, "ok", f"目标可达，{delay} ms。")

    def run_probe(item):
        try:
            return probe_one(item)
        except READ_ERRORS:
            title, slot = item[:2]
            return Finding(title, "warning", "本项测速未完成，请检查控制器和节点后重试。",
                           slot, "probe.unavailable")

    if probe_tasks:
        with ThreadPoolExecutor(max_workers=min(8, len(probe_tasks))) as executor:
            findings.extend(executor.map(run_probe, probe_tasks))
    if log_path is None and os.environ.get("APPDATA"):
        log_path = Path(os.environ["APPDATA"]) / "Antigravity" / "logs" / "language_server.log"
    issue = recent_antigravity_issue(log_path, now) if log_path else ""
    findings.append(Finding("Antigravity 模型", "warning" if issue else "info",
                            issue or "只验证服务入口，模型回复请在 Antigravity 内发短消息确认。",
                            "google" if issue else ""))
    if evidence:
        try:
            require_current_evidence(api, settings, evidence)
        except READ_ERRORS:
            findings = [item for item in findings if item.retry_after]
            findings.insert(0, Finding("自查结果待更新", "warning",
                                       "检查期间节点、规则或连接发生变化，结果已丢弃。请重新自查。",
                                       "", "route.result_stale"))
            evidence = ""
    if settings.secret:
        findings = [Finding(item.title.replace(settings.secret, "•••"), item.level,
                            item.detail.replace(settings.secret, "•••"), item.action, item.code,
                            item.retry_after, item.cooldown_kind) for item in findings]
    return DiagnosticReport(now, tuple(findings), evidence)

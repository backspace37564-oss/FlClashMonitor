"""Read-only evidence for the selected home service. Never retain raw connections."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from monitor import ROUTE_ORDER


_APPS = {"codex.exe": "codex", "claude.exe": "claude", "antigravity.exe": "google", "muse.exe": "muse"}
_PORTS = {"17890": "google", "17891": "codex", "17892": "claude", "17893": "muse"}
_GOOGLE = ("daily-cloudcode-pa.googleapis.com", "cloudcode-pa.googleapis.com",
           "aicode.googleapis.com", "generativelanguage.googleapis.com", "antigravity.google")


@dataclass(frozen=True)
class Connections:
    active: int = 0
    recent: int = 0
    undated: int = 0
    domain: int = 0
    process: int = 0
    matched: int = 0
    different: int = 0
    dedicated: int = 0
    download: int | None = 0
    upload: int | None = 0
    ambiguous: int = 0
    routes: tuple = ()
    rules: tuple = ()


def _recent(value, now):
    if not isinstance(value, str) or len(value) > 48:
        return None
    try:
        start = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not start.tzinfo:
            return None
        age = now - start.timestamp()
        return age <= 60 if age >= 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _path(chain, groups):
    if (not isinstance(chain, list) or not 1 <= len(chain) <= 32
            or any(not isinstance(n, str) or not n.strip() or len(n) > 512 for n in chain)):
        return ""
    if chain == ["DIRECT"]:
        return "DIRECT"
    if (len(chain) < 2 or chain[-1] not in groups or groups.intersection(chain[:-1])
            or chain[-1] == "DIRECT" or len(set(chain)) != len(chain)):
        return ""
    return chain[-1]


def aggregate(entries, settings, now):
    """Match a service host first, then an identifiable client or dedicated listener.

    A Codex client can call a domestic API. A shared relay cannot identify a
    model. Neither an ambiguous host nor a nested chain proves a rule match.
    """
    if not isinstance(entries, list) or len(entries) > 4096:
        return ()
    domains = {"google": _GOOGLE, "codex": settings.codex_domains, "claude": settings.claude_domains,
               "muse": settings.muse_domains, "domestic": settings.domestic_domains}
    owners = {}
    for slot, names in domains.items():
        for name in names:
            owners.setdefault(name.lower().rstrip("."), set()).add(slot)
    rows = {slot: Counter() for slot in ROUTE_ORDER}
    routes = {slot: Counter() for slot in ROUTE_ORDER}
    rules = {slot: Counter() for slot in ROUTE_ORDER}
    destinations = {}
    for slot, target in settings.known_bindings.items():
        destinations[target] = "共用组" if target in destinations else {
            "google": "Google", "codex": "Codex", "claude": "Claude",
            "muse": "Muse", "domestic": "直连", "other": "其他组",
        }[slot]
    destinations["DIRECT"] = "直连"
    groups = set(destinations)
    seen = set()
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("metadata"), dict):
            return ()
        cid = item.get("id")
        if isinstance(cid, str) and cid:
            if cid in seen:
                return ()
            seen.add(cid)
        meta = item["metadata"]
        host = meta.get("host")
        labels = host.lower().rstrip(".").split(".") if isinstance(host, str) and len(host) <= 254 else []
        matches = set()
        if labels and all(part and len(part) <= 63 and part.replace("-", "").isalnum() for part in labels):
            for i in range(len(labels)-1):
                matches.update(owners.get(".".join(labels[i:]), ()))
        if len(matches) > 1:
            for slot in matches:
                rows[slot]["ambiguous"] += 1
            continue
        name = meta.get("process")
        app = _APPS.get(name.lower()) if isinstance(name, str) else None
        port = _PORTS.get(str(meta.get("inboundPort")))
        if port and (meta.get("type") not in ("HTTP", "HTTPS")
                     or meta.get("inboundName") != ("antigravity" if port == "google" else port)):
            port = None
        slot = next(iter(matches), None) or app or port
        rule_type = item.get("rule")
        kind = rule_type.lower().replace("-", "") if isinstance(rule_type, str) else ""
        if not slot and kind == "match":
            slot = "other"
        if not slot:
            continue
        row = rows[slot]
        row["active"] += 1
        recent = _recent(item.get("start"), now)
        row["recent"] += recent is True
        row["undated"] += recent is None
        row["domain"] += bool(matches)
        row["process"] += app == slot
        row["dedicated"] += port == slot
        path = _path(item.get("chains"), groups)
        if path:
            row["matched" if path == settings.route_bindings.get(slot) else "different"] += 1
            routes[slot][destinations.get(path, "未知")] += 1
        if kind:
            rule = {"processname": "进程", "processpath": "进程", "match": "兜底",
                    "ruleset": "规则集", "geosite": "站点"}.get(kind)
            if kind in ("domain", "domainsuffix", "domainkeyword"):
                rule = "域名"
            rules[slot][rule or "其他"] += 1
        for key in ("download", "upload"):
            n = item.get(key)
            if type(n) is not int or not 0 <= n < 2**64:
                row[key] = None
            elif row[key] is not None:
                row[key] += n
    return tuple(Connections(**rows[key], routes=tuple(routes[key].most_common()),
                             rules=tuple(rules[key].most_common())) for key in ROUTE_ORDER)


@dataclass(frozen=True)
class Check:
    entry: str = "尚无入口检查"
    tone: str = "muted"
    model: str = "模型回复未证实"
    model_tone: str = "muted"


_ENTRY = {
    "service.spend_limit": ("服务额度已达上限", "warn"),
    "service.rate_limit": ("服务限流 · HTTP 429", "warn"),
    "service.permission": ("服务拒绝访问", "warn"),
    "service.unreachable": ("服务入口不可达", "danger"),
    "service.transient": ("服务端暂时异常", "warn"),
    "controller.rate_limit": ("控制器限流", "warn"),
    "controller.permission": ("控制器拒绝测速", "warn"),
    "route.unsupported": ("出口未就绪，未测速", "warn"),
    "route.unsafe_terminal": ("未确认当前节点，未测速", "warn"),
    "route.conflict": ("策略组重复，未测速", "warn"),
    "domestic.invalid": ("无效域名已跳过", "warn"),
    "domestic.conflict": ("域名冲突，未直连测速", "warn"),
    "domestic.unselected": ("未勾选直连测速项", "muted"),
    "probe.changed": ("线路已变化，请重测", "warn"),
    "domestic.paused": ("控制器暂停测速", "warn"),
    "domestic.cooldown": ("直连探测冷却中", "muted"),
    "probe.unverified": ("控制器未确认入口", "warn"),
    "probe.unavailable": ("测速未完成", "warn"),
    "probe.failed": ("入口探测未通过", "warn"),
    "domestic.probe_failed": ("直连探测未通过", "warn"),
    "service.cooldown": ("探测冷却中", "muted"),
    "service.reachable": ("服务入口有响应", "success"),
    "probe.delay": ("指定节点测速通过", "text"),
    "domestic.probe_ok": ("直连入口测速通过", "text"),
}
_MODEL = {
    "model.location": ("日志记录地区，回复未证实", "muted"),
    "model.region": ("模型请求被地区限制", "warn"),
    "model.limited": ("模型请求受限或额度不足", "warn"),
    "model.permission": ("模型请求被拒绝", "warn"),
    "model.unreachable": ("模型请求未能连通", "danger"),
    "model.finished": ("日志记录了生成结束", "text"),
}


@dataclass(frozen=True)
class _ServiceEvidence:
    time: datetime
    scope: tuple
    codes: frozenset
    events: tuple


def merge_service_reports(previous, report, now):
    """Merge accepted results for one controller. Keep the original reports out of the card cache.

    The caller clears the cache on rebind or settings changes. A routing-only
    check can invalidate a changed path but cannot renew any probe timestamp.
    """
    if not report or report.stale or not report.evidence:
        return {}
    scope = (report.independent, report.evidence, getattr(report.evidence, "path_key", ""))
    merged = {slot: row for slot, row in previous.items()
              if row.scope == scope and 0 <= now - row.time.timestamp() <= 900}
    if report.routing_only or not 0 <= now - report.time.timestamp() <= 900:
        return merged
    for slot in ROUTE_ORDER:
        if report.service_slot and report.service_slot != slot:
            continue
        if slot in merged and merged[slot].time.timestamp() > report.time.timestamp():
            continue
        items = [f for f in report.findings if f.service_slot == slot]
        if not items:
            merged.pop(slot, None)
            continue
        codes = frozenset(f.code for f in items if f.code in _ENTRY)
        events = tuple((f.observed_at, f.code) for f in items if f.code in _MODEL and f.observed_at)
        merged[slot] = _ServiceEvidence(report.time, scope, codes, events)
    return merged


def merged_checks(evidence, now):
    """Age each entry and each model log event independently on every repaint."""
    checks = {}
    for slot, row in evidence.items():
        if not 0 <= now - row.time.timestamp() <= 900:
            continue
        codes = row.codes
        chosen = next((code for code in _ENTRY if code in codes), "")
        entry, tone = _ENTRY.get(chosen, (Check.entry, "muted"))
        if chosen:
            mixed = tone in ("warn", "danger") and any(
                _ENTRY[code][1] in ("success", "text") for code in codes if code in _ENTRY)
            if chosen == "probe.delay":
                entry = {"google": "Antigravity 入口测速通过", "codex": "ChatGPT 网页测速通过",
                         "other": "通用测速通过"}.get(slot, entry)
            entry = f"{row.time:%H:%M} · " + ("部分入口 · " if mixed else "") + entry
        model, model_tone = "模型回复未证实", "muted"
        latest = max(((at, code) for at, code in row.events if 0 <= now - at.timestamp() <= 900),
                     key=lambda pair: pair[0].timestamp(), default=None)
        if latest:
            at, code = latest
            model, model_tone = _MODEL[code]
            model = f"{at:%H:%M} · {model}"
        checks[slot] = Check(entry, tone, model, model_tone)
    return checks


def report_checks(report, now):
    """Render a single report without retaining any previous card state."""
    return merged_checks(merge_service_reports({}, report, now), now)

"""Read-only leak-surface audit helpers.

These helpers never write configuration, never switch nodes, and never store
real egress IP addresses. They classify observable routing/capture signals and
leave unverifiable surfaces explicitly marked.
"""

from typing import NamedTuple

from tun_policy import strict_route_state

from monitor import AUTO_GROUP_TYPES, RELIABILITY_ROUTES, ROUTE_ORDER, core_mode, members
import hashlib
import json


class LeakItem(NamedTuple):
    code: str
    level: str
    title: str
    detail: str
    action: str = "settings"
    evidence_layer: str = "config"


def resolve_terminal(name, proxies, max_depth=8):
    """Resolve a selector chain to DIRECT/blocked/node/unknown without writing."""
    seen = set()
    current = str(name or "")
    if not current:
        return "", "unknown"
    for _ in range(max_depth):
        if current in seen:
            return current, "loop"
        seen.add(current)
        item = proxies.get(current) or {}
        kind = str(item.get("type", "")).replace("-", "").lower()
        upper = current.upper()
        if upper == "DIRECT" or kind == "direct":
            return "DIRECT", "direct"
        if upper in {"REJECT", "REJECT-DROP"} or kind in {"reject", "rejectdrop"}:
            return current, "blocked"
        if kind in ("pass", "compatible", "dns", "relay", "loadbalance", "rematch"):
            return current, "unknown"
        nxt = item.get("now")
        if not nxt:
            is_group = "all" in item or kind in ("selector", *AUTO_GROUP_TYPES)
            return current, "node" if kind and not is_group else "unknown"
        if nxt == current or nxt in seen:
            return current, "loop"
        current = str(nxt)
    return current, "depth_limit"


def _dns_capture(tun):
    raw = tun.get("dns-hijack")
    if isinstance(raw, str):
        raw = [raw]
    valid = isinstance(raw, (list, tuple)) and all(isinstance(x, str) for x in raw)
    listed = {x.strip().lower() for x in raw} if valid else set()
    wildcards = {"any:53", "0.0.0.0:53", "[::]:53"}
    udp = wildcards | {f"udp://{address}" for address in wildcards}
    tcp = {f"tcp://{address}" for address in wildcards}
    for protocol, entries in (("UDP", udp), ("TCP", tcp)):
        if not listed.isdisjoint(entries):
            continue
        code = f"leak.dns_hijack_{protocol.lower()}"
        title = f"DNS 接管 {protocol}"
        # The bundled sing_tun in FlClash 0.9.3–0.9.5 strips the scheme and
        # uses one destination matcher for both streams and packets. Keep
        # differing syntax visible for other cores without declaring a leak.
        if listed.intersection(udp | tcp):
            yield LeakItem(code, "info", title,
                           f"已配置 53 端口通配规则，未单列 {protocol} 53。"
                           "FlClash 0.9.3–0.9.5 自带核心共用地址匹配，单凭此项无法判定接管失败。",
                           action="")
        else:
            reason = ("dns-hijack 列表未包含通配规则" if valid else
                      "控制器未返回可识别的 dns-hijack 列表")
            yield LeakItem(code, "warning", title,
                           f"{reason}，无法确认全部 {protocol} 53 端口查询都由 TUN 接管。"
                           "可在 FlClash 核对 DNS 设置，此项仅检查配置。")


def audit_capture(runtime, strict=None):
    tun = runtime.get("tun") if isinstance(runtime.get("tun"), dict) else {}
    tun_enabled = tun.get("enable") is True
    items = []
    if type(tun.get("enable")) is not bool:
        items.append(LeakItem("leak.capture_unverified", "warning", "接管状态待确认",
                              "未读到 TUN 状态，无法判断系统流量是否经过代理。"))
    if tun_enabled:
        strict = strict or strict_route_state(runtime)
        # Optional protection is never a connectivity requirement or an
        # authorization for general recovery to enable it.
        if strict.value is not True or tun.get("auto-route") is False or tun.get("dns-mode") in ("native", "disabled"):
            unknown = strict.value is None and not strict.can_prepare and tun.get("auto-route") is not False
            detail = strict.detail
            if strict.value is False and not strict.inferred:
                detail = "严格路由已关闭。" + detail
            elif strict.value is True and not strict.adjustable:
                detail = "读到开启值。" + detail
            detail += "此项用于限制普通 DNS 查询从其他网卡发出。可在「设置 → 连接」核对，一般可保持关闭。"
            items.append(LeakItem("leak.tun_strict_route", "warning" if unknown else "info",
                                  "TUN 严格路由（可选）", detail, ""))
        items.extend(_dns_capture(tun))
    if runtime.get("ipv6") is True:
        items.append(LeakItem(
            "leak.ipv6_core", "warning", "核心 IPv6",
            "顶层 ipv6 已开启；若 TUN/路由未完整接管 IPv6，可能泄漏真实 IPv6。请核对，不自动关闭。",
        ))
    dns = runtime.get("dns") if isinstance(runtime.get("dns"), dict) else {}
    if dns.get("ipv6") is True:
        items.append(LeakItem(
            "leak.ipv6_dns", "warning", "DNS IPv6",
            "dns.ipv6 已开启；AAAA 查询路径需单独验证，不能等同于业务 IPv6 已接管。",
        ))
    process_mode = str(runtime.get("find-process-mode") or "").lower()
    if process_mode == "off":
        items.append(LeakItem(
            "leak.process_mode_off", "info", "进程匹配关闭",
            "find-process-mode 为 off；进程规则不会生效。若依赖进程规则保护路由，请核对。",
        ))
    return items


def audit_mode(runtime, proxies):
    mode = core_mode(runtime)
    if mode == "direct":
        return [LeakItem("leak.mode_direct", "error", "核心处于直连模式",
                         "默认出站会直连，六路分流未生效。切换到规则模式后请重新自查。")]
    if mode != "global":
        return []
    terminal, kind = resolve_terminal("GLOBAL", proxies)
    if kind == "direct":
        return [LeakItem("leak.global_direct", "error", "全局组当前直连",
                         "GLOBAL 终点是 DIRECT，六路分流未生效。")]
    if kind != "node":
        return [LeakItem("leak.global_unknown", "warning", "全局出口待确认",
                         "无法确认 GLOBAL 的代理终点。请检查核心模式和全局组。")]
    return [LeakItem("leak.global_proxy", "info", "全局组出口",
                     f"当前全局组落到 {terminal}。各独立组的探测仅代表指定节点的连通性。")]


def audit_match(rules, proxies):
    target = ""
    for rule in rules:
        if (rule.get("extra") or {}).get("disabled"):
            continue
        if str(rule.get("type", "")).lower() == "match":
            target = str(rule.get("proxy", ""))
            break
    if not target:
        return [LeakItem("leak.match_missing", "warning", "兜底规则",
                         "运行规则中没有可确认的 MATCH；未命中流量去向未验证。")]
    terminal, kind = resolve_terminal(target, proxies)
    if kind == "direct":
        return [LeakItem("leak.match_direct", "error", "兜底直连",
                         f"MATCH 最终落到 DIRECT；未命中的 AI 认证/辅助域名可能直连。目标：{target}。")]
    if kind == "blocked":
        return [LeakItem("leak.match_blocked", "warning", "兜底拒绝",
                         f"MATCH 最终落到 {terminal}；未命中流量会被拒绝，不是泄漏但可能不可用。")]
    if kind in {"unknown", "loop", "depth_limit"}:
        return [LeakItem("leak.match_unverified", "info", "兜底未验证",
                         f"MATCH 目标 {target} 的当前终端无法确认；不能判定安全。")]
    return []


def audit_reliability(settings, proxies, *, other_target=""):
    items = []
    terminals = {}
    for slot in ("google", "codex", *RELIABILITY_ROUTES):
        target = settings.route_bindings.get(slot, "")
        terminals[slot] = resolve_terminal(target, proxies)
    if other_target:
        terminals["other"] = resolve_terminal(other_target, proxies)
    titles = {"google": "Google", "codex": "Codex", "claude": "Claude", "other": "其他流量"}
    for slot in RELIABILITY_ROUTES:
        target = settings.route_bindings.get(slot, "")
        terminal, kind = terminals[slot]
        title = "Claude 出口" if slot == "claude" else "Muse 出口"
        if kind == "direct":
            items.append(LeakItem(
                f"leak.{slot}_direct", "error", title,
                f"{target} 当前终端为 DIRECT；{title}可能直连泄漏真实 IP。", slot,
            ))
        elif kind == "blocked":
            items.append(LeakItem(
                f"leak.{slot}_blocked", "warning", title,
                f"{target} 当前终端为 {terminal}；服务可能不可用，不是泄漏。", slot,
            ))
        elif kind in {"unknown", "loop", "depth_limit"}:
            items.append(LeakItem(
                f"leak.{slot}_unverified", "warning", title,
                f"{target} 当前终端无法确认；不能判定出口安全。", slot,
            ))
        else:
            item = proxies.get(target) or {}
            if str(item.get("type", "")).lower() != "selector":
                items.append(LeakItem(
                    f"leak.{slot}_not_selector", "warning", title,
                    f"{target} 不是独立 Selector；自动组可能改变出口地区。", slot,
                ))
            # Compare the core's terminal keys, not subscriber names or public IPs.
            # Report each affected service once, even when several routes coincide.
            shared = [key for key in titles if (key != "claude" or slot == "muse")
                      and terminals.get(key) == (terminal, "node")]
            if shared:
                others = "、".join(titles[key] for key in shared)
                items.append(LeakItem(
                    f"leak.{slot}_reused_{shared[0]}", "warning", title,
                    f"与 {others} 共用节点 {terminal}。如需分开，请在本组双击其他候选节点。实际出口 IP 未核对。",
                    slot,
                ))
            node = proxies.get(terminal) or {}
            if node.get("udp") is False:
                items.append(LeakItem(
                    f"leak.{slot}_udp_hint", "info", title,
                    f"当前节点 {terminal} 标记 udp:false；QUIC/WebRTC 可能失败或回退，不能据此确认泄漏。",
                    slot,
                ))
    return items


def static_advisories():
    """Surfaces this tool cannot判定; always shown as unverified guidance."""
    return [
        LeakItem("leak.adv_browser_doh", "info", "浏览器私有 DoH",
                 "浏览器 Secure DNS/私有 DoH 可能绕过系统 DNS；本工具无法判定，请在浏览器设置中核对。",
                 "settings", "external"),
        LeakItem("leak.adv_webrtc", "info", "WebRTC/STUN",
                 "未启用 TUN 完整接管时，WebRTC/STUN 可能暴露本地或真实 IP；本工具无法判定 ICE 候选。",
                 "settings", "external"),
        LeakItem("leak.adv_os_bypass", "info", "系统级绕过",
                 "操作系统防火墙、路由、其他代理或进程绕过不在本工具可判定范围；请自行核对。",
                 "settings", "external"),
        LeakItem("leak.adv_ipv6_os", "info", "TUN 外 IPv6",
                 "TUN 外的 IPv6 路由/接口状态无法由本工具确认；顶层 ipv6 告警不等同于已验证。",
                 "settings", "external"),
    ]


def fingerprint_config(runtime, rules, bindings=None, proxies=None):
    """Stale-result guard key; excludes Secret/subscription URL/node credentials."""
    tun = runtime.get("tun") if isinstance(runtime.get("tun"), dict) else {}
    dns = runtime.get("dns") if isinstance(runtime.get("dns"), dict) else {}
    bindings = bindings or {}
    proxies = proxies or {}
    def route_identity(group, slot=None):
        node, kind = resolve_terminal(group, proxies)
        group_item = proxies.get(group) or {}
        group_type = str(group_item.get("type") or "").lower().replace("-", "")
        if slot == "other" and group_type in AUTO_GROUP_TYPES:
            # An expected change between two proxy members must not invalidate
            # unrelated checks. A fallback to DIRECT/blocked/unknown still must.
            return group_type, kind, tuple(sorted(group_item.get("all") or ()))
        item = proxies.get(node) or {}
        # Endpoint metadata is hashed locally, never placed in the user report.
        # A changed membership invalidates candidate counts even when the selected
        # endpoint did not move. Ignore provider reordering and latency samples.
        candidates = tuple(sorted(members(proxies, group))) if group_type == "selector" else ()
        fields = ("type", "provider-name", "server", "port")
        if "rw-revision" in item or "rw-source-id" in item:
            fields += ("rw-revision", "rw-source-id")
        return node, kind, tuple(item.get(k) for k in fields), candidates

    payload = {
        "mode": core_mode(runtime),
        "ipv6": runtime.get("ipv6"),
        "find-process-mode": runtime.get("find-process-mode"),
        "tun": {key: tun.get(key) for key in ("enable", "auto-route", "strict-route", "dns-mode", "dns-hijack")},
        "dns": {key: dns.get(key) for key in ("enable", "enhanced-mode", "ipv6")},
        "routes": [(slot, bindings.get(slot), route_identity(bindings.get(slot), slot))
                   for slot in ROUTE_ORDER],
        "global": route_identity("GLOBAL") if core_mode(runtime) == "global" else None,
        "rules": [
            (str(rule.get("type", "")), str(rule.get("payload", "")), str(rule.get("proxy", "")),
             bool((rule.get("extra") or {}).get("disabled")))
            for rule in rules or []
        ] if rules is not None else None,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

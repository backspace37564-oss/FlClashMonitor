"""Read-only recovery decisions; the app owns confirmation and serializes writes."""
from dataclasses import dataclass, field

from monitor import (RELIABILITY_ROUTES, ROUTE_ORDER, candidate_pool, group_policy, route_cooldown_remaining,
                     route_policy_support)
from quality import node_fingerprint


@dataclass(frozen=True)
class RepairTarget:
    scope: str
    label: str


def target_for(page, *, settings_section, home, trend, group, direct_open, quality_open, read_failed):
    """An explicit context, never inferred from editable status or log strings."""
    if read_failed:
        return RepairTarget("backup", "恢复设置…") if page == 2 and settings_section == "backup" else (
            RepairTarget("config", "重读设置"))
    if page == 2:
        return RepairTarget(settings_section, {
            "connect": "修复连接", "routes": "修复分流", "appearance": "刷新显示",
            "backup": "恢复设置…", "update": "重试更新",
        }.get(settings_section, "一键修复"))
    if page in (1, 3):
        return RepairTarget("diagnostics", "一键修复")
    if page == 0 and direct_open:
        return RepairTarget("domestic", "修复直连")
    if page == 0 and quality_open:
        return RepairTarget("quality", "重评节点")
    slot = {0: group, 4: trend, 5: home}.get(page)
    if slot in ROUTE_ORDER:
        return RepairTarget(slot, "一键修复" if page == 5 else ("修复直连" if slot == "domestic" else "修复本组"))
    return RepairTarget("diagnostics", "一键修复")


@dataclass(frozen=True)
class NodeOffer:
    slot: str
    group: str
    current: str
    target: str
    delay: int
    old_id: dict = field(repr=False)
    new_id: dict = field(repr=False)


def can_offer(settings, data, slot):
    """No recovery scans for protected, paused, locked, shared or externally managed groups."""
    group = settings.route_bindings.get(slot)
    return bool(slot in ("google", "codex", "other") and group and not settings.paused
                and not route_cooldown_remaining(settings, slot)
                and not group_policy(settings, group)["pinned_node"]
                and list(settings.route_bindings.values()).count(group) == 1
                and route_policy_support(data, slot, group)[1])


def choose_offer(settings, data, slot, result):
    """Only use this round's measured candidates, never UI history or quality estimates."""
    if not result or result.error or result.retry_after or result.switch or not can_offer(settings, data, slot):
        return None
    group = settings.route_bindings[slot]
    policy = group_policy(settings, group)
    pool = candidate_pool(data, group, policy)
    if (result.group != group or result.current != pool.current
            or pool.current not in pool.members or pool.current not in result.values):
        return None

    def healthy(node):
        delay = result.values.get(node)
        return type(delay) is int and delay > 0 and (policy["mode"] != "阈值切换" or delay <= policy["threshold"])

    if pool.current in pool.nodes and healthy(pool.current):
        return None
    # Leave protected services' current exits alone, even when the subscription
    # happens to offer them to other selectors as well.
    reserved = {data.get(settings.route_bindings.get(key), {}).get("now") for key in RELIABILITY_ROUTES}
    usable = [node for node in pool.nodes if node != pool.current and node not in reserved and healthy(node)]
    if not usable:
        return None
    target = min(usable, key=result.values.get)
    return NodeOffer(slot, group, pool.current, target, result.values[target],
                     node_fingerprint(data[pool.current]), node_fingerprint(data[target]))


def offer_current(offer, settings, data):
    if not can_offer(settings, data, offer.slot) or settings.route_bindings[offer.slot] != offer.group:
        return False
    policy = group_policy(settings, offer.group)
    pool = candidate_pool(data, offer.group, policy)
    return (pool.current == offer.current and pool.current in pool.members and offer.target in pool.nodes
            and node_fingerprint(data[offer.current]) == offer.old_id
            and node_fingerprint(data[offer.target]) == offer.new_id
            and not any(data.get(settings.route_bindings.get(key), {}).get("now") == offer.target
                        for key in RELIABILITY_ROUTES))

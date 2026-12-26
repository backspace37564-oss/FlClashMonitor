"""Read-only route observations. No controller, scheduler, network or persistence."""

import time
from collections import deque
from dataclasses import dataclass, field
from itertools import pairwise
from statistics import median

from monitor import (
    AUTO_GROUP_TYPES,
    RELIABILITY_ROUTES,
    ROUTE_ORDER,
    ROUTE_SPECS,
    domestic_probe_targets,
    effective_group_chain,
    nested_node,
    group_policy,
)
from quality import (
    CLOCK_SKEW,
    HISTORY_WINDOW,
    STALE_AFTER,
    node_fingerprint,
    probe_url_hash,
    quality_score,
)

LIMIT = 20


@dataclass(frozen=True)
class Point:
    at: float
    value: int | None  # milliseconds, or number of reachable domestic endpoints
    manual: bool = False
    tick: float | None = None


@dataclass
class Trail:
    scope: tuple
    path: tuple
    points: deque = field(default_factory=lambda: deque(maxlen=LIMIT))
    changes: deque = field(default_factory=lambda: deque(maxlen=5))
    change_count: int = 0
    total: int = 0

    def move(self, path, stamp):
        if self.path != path:
            self.changes.append((stamp, self.path[-1], path[-1]))
            self.change_count += 1
            self.path = path
            self.points.clear()


def binding(settings, slot):
    return settings.route_bindings.get(slot, ROUTE_SPECS[slot]["default_group"])


def route_path(data, group):
    """Return the controller's selected path, never infer a public IP or rule hit."""
    path = tuple(effective_group_chain(data, group))
    if not path or (path[-1] != "DIRECT" and (
            path[-1] not in data or "all" in data[path[-1]])):
        return ()
    if any(child not in data.get(parent, {}).get("all", ())
           for parent, child in pairwise(path)):
        return ()
    return path


def path_identity(data, group):
    """The same displayed path can point to different provider nodes after a refresh."""
    path = route_path(data, group)
    if not path:
        return ()
    return path, str(data.get(group, {}).get("type", "")).lower(), node_fingerprint(data.get(path[-1], {}))


class RouteWatch:
    """UI-thread only. One current path and a bounded trail per independently bound route."""

    def __init__(self):
        self.trails = {}
        self.signature = None

    def reset(self):
        self.trails.clear()
        self.signature = None

    def settings_changed(self, before, after):
        if (before.api, before.secret) != (after.api, after.secret) or before.route_bindings != after.route_bindings:
            self.reset()
            return
        if (before.domestic_probe_domains != after.domestic_probe_domains
                or before.domestic_domains != after.domestic_domains
                or before.domestic_timeout_ms != after.domestic_timeout_ms):
            self.trails.pop("domestic", None)
        for slot in tuple(self.trails):
            if slot != "domestic":
                group = binding(after, slot)
                old, new = group_policy(before, group), group_policy(after, group)
                if any(old[key] != new[key] for key in ("probe_url", "monitor_enabled")):
                    self.trails.pop(slot, None)

    def observe(self, settings, data, signature, results=None, *, manual=False, now=None):
        """Only fresh results passed by the accepted event count. Cached snapshots never add points."""
        if not signature or not data:
            self.reset()
            return
        if self.signature != signature:
            self.reset()
            self.signature = signature
        stamp = time.time() if now is None else now
        tick = time.monotonic() if now is None else None
        for slot in ROUTE_ORDER:
            if slot == "domestic":
                continue
            group = binding(settings, slot)
            path = route_path(data, group)
            if not path:
                self.trails.pop(slot, None)
                continue
            policy = group_policy(settings, group)
            kind = str(data.get(group, {}).get("type", "")).lower()
            scope = group, kind, probe_url_hash(policy["probe_url"])
            trail = self.trails.get(slot)
            if not trail or trail.scope != scope:
                trail = self.trails[slot] = Trail(scope, path)
            else:
                trail.move(path, stamp)
            result = (results or {}).get(group)
            if (not result or result.error or result.retry_after or result.group != group
                    or (not manual and not policy["monitor_enabled"])):
                continue
            if group == "DIRECT":
                key = group
            else:
                if len(path) < 2 or result.current != path[1]:
                    continue
                if kind == "selector":
                    # Only a verified leaf probe can populate a submenu's trend.
                    if len(path) == 2:
                        key = path[1]
                    elif len(path) == 3 and nested_node(data, group, settings) == path[-1]:
                        key = path[-1]
                    else:
                        continue
                elif kind in AUTO_GROUP_TYPES and len(path) == 2:
                    key = group
                else:
                    continue
            if key in result.values:
                value = result.values[key]
                if value is None or (type(value) is int and value > 0):
                    trail.points.append(Point(stamp, value, manual, tick))

    def domestic(self, settings, health, *, now=None, manual=False):
        domains = frozenset(domestic_probe_targets(settings))
        if not domains or set(health) != domains:
            return
        if any(not isinstance(v, dict) or type(v.get("ok")) is not bool for v in health.values()):
            return
        scope = domains, settings.domestic_timeout_ms
        trail = self.trails.get("domestic")
        if trail is None or trail.scope != scope:
            self.trails["domestic"] = trail = Trail(scope, ("DIRECT",), total=len(domains))
        passed = sum(v["ok"] for v in health.values())
        trail.points.append(Point(time.time() if now is None else now, passed, manual,
                                  time.monotonic() if now is None else None))


@dataclass(frozen=True)
class Series:
    points: tuple = ()
    total: int = 0
    grade: str = ""
    score: int | None = None
    reason: str = ""
    stale: bool = False

    @property
    def values(self):
        return tuple(p.value for p in self.points)

    def summary(self):
        """Keep failed probes in the denominator, out of latency statistics."""
        if not self.points:
            return (("最近一轮", "—"), ("可达", "—"), ("中位延迟", "—"), ("典型波动", "—"))
        good = [v for v in self.values if v is not None]
        count = len(self.points)
        last = self.points[-1].value
        if self.total:
            return (("最新可达", f"{last}/{self.total}"), ("全部可达", f"{good.count(self.total)}/{count} 轮"),
                    ("最低可达", f"{min(good)}/{self.total}"), ("最近轮次", str(count)))
        center = median(good) if good else None
        mad = median(abs(v - center) for v in good) if len(good) >= 3 else None
        return (("最近一轮", f"{last} ms" if last is not None else "未响应"),
                ("可达轮次", f"{len(good)}/{count}"),
                ("中位延迟", f"{center:g} ms" if center is not None else "—"),
                ("典型波动", f"{mad:g} ms" if mad is not None else "—"))


def recent_series(trail, now):
    if trail is None:
        return Series()
    points = tuple(trail.points)
    stale = bool(points and not now - STALE_AFTER <= points[-1].at <= now + CLOCK_SKEW)
    return Series(points, trail.total, stale=stale)


def full_series(store, settings, data, signature, slot, node, now):
    """Use exactly the full evaluation's route, provider, URL, identity and time gates."""
    if slot == "domestic" or slot in RELIABILITY_ROUTES:
        return Series(reason="此路不参与全量评估，请查看本次测速。")
    group = binding(settings, slot)
    meta = data.get(node)
    if (not signature or not meta or "all" in meta or str(data.get(group, {}).get("type", "")).lower() != "selector"
            or node not in data[group].get("all", ()) or node in ("DIRECT", "REJECT")):
        return Series(reason="只展示当前订阅中可直接选择的代理节点。")
    policy = group_policy(settings, group)
    rows = store.samples(slot, meta.get("provider-name", ""), node, policy["probe_url"],
                         signature, node_fingerprint(meta), source="full")
    result = quality_score(rows, policy["threshold"], now)
    points = tuple(Point(row["time"], row["delay"] if row["status"] == "success" else None)
                   for row in sorted(rows, key=lambda row: row["time"])
                   if now - HISTORY_WINDOW <= row["time"] <= now + CLOCK_SKEW)
    score = result["score"]
    count = len(points)
    if result.get("stale"):
        reason = "旧记录已过期，暂不显示等级。"
    elif not count:
        reason = "这个节点还没有评估记录。可从「策略组」展开「节点质量」后评估。"
    elif count < 3:
        reason = f"还需 {3-count} 轮才可暂定评分，满 5 轮才给出正式等级。"
    elif count < 5:
        reason = f"暂定 {score} 分。还需 {5-count} 轮才可给出正式等级。"
    elif not result["recommend"]:
        reason = "可达率低于 80% 或中位延迟超过阈值的两倍，因此归为 D 级。"
    else:
        reason = "评级取决于可达率、中位延迟与波动，仅供比较，不参与自动切换。"
    return Series(points, grade=result["grade"] if count >= 5 and score is not None else "",
                  score=score, reason=reason, stale=result["stale"])

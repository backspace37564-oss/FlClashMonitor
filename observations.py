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
    candidate_pool,
    domestic_probe_targets,
    effective_group_chain,
    nested_candidate_pool,
    nested_node,
    group_policy,
    region,
    region_candidates,
)
from quality import (
    CLOCK_SKEW,
    HISTORY_WINDOW,
    STALE_AFTER,
    node_fingerprint,
    quality_url_hash,
    quality_score,
)

LIMIT = 20


@dataclass(frozen=True)
class Point:
    at: float
    value: int | None  # milliseconds, or number of reachable domestic endpoints
    manual: bool = False
    tick: float | None = None

    def age(self, now, tick):
        return tick - self.tick if self.tick is not None and tick is not None else now - self.at

    def remaining(self, policy, now, tick):
        age = self.age(now, tick)
        return min(600, max(120, 2 * policy['interval'])) - age if age >= 0 else -1

    def fresh(self, policy, now, tick):
        return self.remaining(policy, now, tick) >= 0

    def older_than(self, other):
        # Only compare like clocks. When a session acquires monotonic readings
        # after wall-only points, keep the order in which they were accepted.
        if self.tick is not None and other.tick is not None:
            return self.tick < other.tick
        return self.tick is None and other.tick is None and self.at < other.at


@dataclass
class Trail:
    scope: tuple
    path: tuple
    points: deque = field(default_factory=lambda: deque(maxlen=LIMIT))
    changes: deque = field(default_factory=lambda: deque(maxlen=5))
    change_count: int = 0
    total: int = 0
    # Last accepted batch on the current path. A full assessment may warn
    # about a failed exit, but must never add points to the live trend.
    assessment: Point | None = None
    alternatives: dict = field(default_factory=dict, repr=False)
    partial_batch: object = field(default=None, repr=False)
    partial: dict = field(default_factory=dict, repr=False)

    @property
    def latest(self):
        # An expired assessment must not uncover an even older poll.
        return self.assessment or (self.points[-1] if self.points else None)

    def clear_assessment(self):
        self.assessment = self.partial_batch = None
        self.partial.clear()
        self.alternatives.clear()

    def move(self, path, stamp):
        if self.path != path:
            self.changes.append((stamp, self.path[-1], path[-1]))
            self.change_count += 1
            self.path = path
            self.points.clear()
            self.clear_assessment()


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


def current_sample(data, settings, result):
    """Return (measured key, delay or explicit failure). Never guess from the first candidate."""
    if not result or result.error or result.retry_after or getattr(result, 'pending', None):
        return None
    group = result.group
    path = route_path(data, group)
    kind = str(data.get(group, {}).get("type", "")).lower()
    if group == "DIRECT":
        key = group
    elif len(path) < 2 or result.current != path[1]:
        return None
    elif kind == "selector" and (len(path) == 2 or (
            len(path) == 3 and nested_node(data, group, settings) == path[-1])):
        key = path[-1]
    elif kind in AUTO_GROUP_TYPES and len(path) == 2:
        key = group
    else:
        return None
    if key not in getattr(result.values, 'own', result.values) or key not in result.values:
        return None
    value = result.values[key]
    if value is None or (type(value) is int and value > 0):
        return key, value
    return None


def matching_trail(watch, signature, slot, data, group, policy):
    """Use the same target and selected leaf on the dashboard and group cards."""
    if not watch or not signature or watch.signature != signature:
        return None
    trail = watch.trails.get(slot)
    kind = str(data.get(group, {}).get('type', '')).lower()
    if (trail and trail.scope == (group, kind, quality_url_hash(policy['probe_url']))
            and trail.path == route_path(data, group)):
        return trail
    return None


def backup_hint(settings, data, group, trail, *, now=None, tick=None):
    """Read-only suggestion from this group's own batch, in the current region and selected pool."""
    if not trail or len(trail.path) < 2 or trail.path != route_path(data, group):
        return ""
    current = trail.path[-1]
    area = region(current, data)
    if area in ("其他", "未识别", "") or current == "DIRECT":
        return ""
    policy = group_policy(settings, group)
    if not policy["regions"]:
        # Explicitly empty candidate selections stay empty, even for suggestions.
        return "尚未选择候选地区"
    pool = (nested_candidate_pool(data, group, policy, settings) if len(trail.path) > 2
            else candidate_pool(data, group, policy))
    choices = [n for n in pool.nodes if n != current and region(n, data) == area]
    if not choices:
        return "已选范围内没有同地区备选"
    now = time.time() if now is None else now
    tested = {name: point.value for name, point in trail.alternatives.items()
              if point.fresh(policy, now, tick)}
    ok = region_candidates((n for n in choices if tested.get(n)), (area,), data, best_only=True)
    if ok:
        node = min(ok, key=tested.get)
        return f"同区备选 · {tested[node]} ms · {node}"
    untested = sum(n not in tested for n in choices)
    return f"同区另有 {untested} 个候选待测" if untested else "同区备选本轮均未连通"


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
            scope = group, kind, quality_url_hash(policy["probe_url"])
            trail = self.trails.get(slot)
            if not trail or trail.scope != scope:
                trail = self.trails[slot] = Trail(scope, path)
            else:
                trail.move(path, stamp)
            result = (results or {}).get(group)
            if (not result or result.error or result.retry_after or result.group != group
                    or (not manual and not policy["monitor_enabled"])):
                continue
            sample = current_sample(data, settings, result)
            if sample is None:
                continue
            key, value = sample
            point = Point(stamp, value, manual, tick)
            if trail.latest and point.older_than(trail.latest):
                continue
            trail.points.append(point)
            trail.clear_assessment()
            trail.alternatives = {
                n: Point(stamp, result.values[n], manual, tick) for n in getattr(result.values, "own", result.values)
                if value is None and n != key and n in result.values
                and (result.values[n] is None or type(result.values[n]) is int and result.values[n] > 0)
            }

    def assess(self, settings, data, signature, samples, *, now=None, batch=None, partial=False):
        """Merge verified parts of one scan without re-timing or re-recording earlier rows."""
        if not signature or signature != self.signature:
            return
        stamp = time.time() if now is None else now
        tick = time.monotonic() if now is None else None
        for slot in ("google", "codex", "other"):
            group = binding(settings, slot)
            policy = group_policy(settings, group)
            trail = matching_trail(self, signature, slot, data, group, policy)
            if not trail or len(trail.path) < 2:
                continue
            rows = {}
            for (route, name), result in samples.items():
                if route != slot or quality_url_hash(result.url) != trail.scope[2]:
                    continue
                if result.status in ('failed', 'timeout'):
                    rows[name] = Point(stamp, None, tick=tick)
                elif result.status == 'success' and type(result.delay) is int and 0 < result.delay <= 600000:
                    rows[name] = Point(stamp, result.delay, tick=tick)
            if not rows:
                continue
            if batch is not None and trail.partial_batch is batch:
                # Preserve each original timestamp. A poll or path change clears partial.
                rows = {**trail.partial, **rows}
            trail.partial_batch = batch if partial else None
            trail.partial = rows if partial else {}
            current = trail.path[-1]
            point = rows.get(current)
            previous = trail.latest
            if not point or (previous and point.older_than(previous)):
                continue
            if point.value is None:
                trail.assessment = point
                trail.alternatives = {name: p for name, p in rows.items() if name != current}
            elif trail.assessment or (previous and previous.value is None):
                # A recovery supersedes a warning, but cannot turn a poll green.
                trail.assessment = point
                trail.alternatives.clear()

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
            or (node not in data[group].get("all", ()) and node != nested_node(data, group, settings))
            or node in ("DIRECT", "REJECT")):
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
    elif not result.get("history_recommend", result["recommend"]):
        reason = "可达率低于 80% 或中位延迟超过阈值的两倍，因此归为 D 级。"
    else:
        reason = "评级取决于可达率、中位延迟与波动，仅供比较，不参与自动切换。"
    if result['recent_text']:
        reason = f"最近完整评估 · {result['recent_text']}，建议复测。" + reason
    return Series(points, grade=result["grade"] if count >= 5 and score is not None else "",
                  score=score, reason=reason, stale=result["stale"])

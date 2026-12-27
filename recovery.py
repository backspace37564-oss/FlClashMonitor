"""Read-only recovery decisions; the app owns confirmation and serializes writes."""
from dataclasses import dataclass, field

from monitor import (RELIABILITY_ROUTES, ROUTE_ORDER, candidate_pool, group_policy, nested_choices,
                     prefer_same_region, route_cooldown_remaining,
                     route_policy_support, StartupCheck, startup_pool_state, startup_region, startup_saved_node)
from standalone import pair_policy
from quality import node_fingerprint


@dataclass
class _StartGroup:
    """Sampling is local to one selector. A late or invalid read is not a confirmation."""

    goal: tuple
    state: str = "loading"
    next_read: float = float("inf")
    observed: float | None = None
    confirmations: int = 0
    misses: int = 0
    attempts: int = 0
    edited_at: float | None = None
    retry_current: str = ""
    provisional: str = ""
    last_inside: str = ""

    # These distances only schedule reads. No deadline retires a missing group.
    READY = ("outside", "preferred")
    RECHECKS = (1, 2, 4, 8, 4)
    RESTORE_CHECKS = (1, 2)
    BACKOFF = (2, 4, 8)

    def wait(self, now, state="loading"):
        # Other groups can cause extra reads. Never defer this group's own
        # recheck just because a sibling is being loaded or re-measured.
        self.observed = now if state in self.READY else None
        self.confirmations = 0
        if self.state != state:
            self.misses = 0
        elif self.misses and now < self.next_read:
            return
        self.state = state
        self.next_read = now + self.BACKOFF[self.misses] if self.misses < len(self.BACKOFF) else float("inf")
        self.misses += 1

    def sampled(self, now, state, intervals):
        if self.state != state:
            self.state = state
            self.confirmations = 0
        elif now < self.next_read:
            return False  # repeated UI refreshes do not accelerate settlement
        else:
            self.confirmations += 1
        self.observed = now
        if self.confirmations >= len(intervals):
            return True
        self.next_read = now + intervals[self.confirmations]
        return False


class StartupRegions:
    """UI-owned per-group startup lifecycle. Ordinary polling cannot create a goal.

    Only a fresh in-area confirmation, an explicit cancellation, a terminal
    failure or a committed selection may consume the group's authorization.
    """

    FRESH_FOR = 5
    ATTEMPT_SECONDS = 20
    MAX_ATTEMPTS = 3

    def __init__(self, settings, now, *, require_profile=False, on_connect=True):
        self._groups = {g: _StartGroup(goal, next_read=now) for g in settings.known_bindings.values()
                        if on_connect and (goal := startup_region(settings, g))}
        self._inflight = {}
        self.batch = None
        self.profile = None
        self.profile_wait = require_profile
        self._local_source = False
        self._deferred = set()

    def region_edit(self, settings, group, now):
        """One deliberate edit, one group. A newer edit cancels any unissued work."""
        self.cancel(group)
        goal = startup_region(settings, group)
        if goal:
            self._groups[group] = _StartGroup(goal, next_read=now+.65, edited_at=now)

    def record_profile(self, source, now):
        """The app and the tray use the same identity, independently of the visible page."""
        previous = self.profile
        if source is None and not self._local_source:
            self.profile_wait = False
            return ""
        self._local_source = True
        if source is None or source.identity is None:
            self.profile_wait = True
            for entry in self._groups.values():
                entry.wait(now, "profile")
            return ""
        self.profile_wait = False
        self.profile = source
        if previous is None:
            return ""
        if previous.identity != source.identity:
            self._deferred.update(self._groups)
            self._deferred.update(self._inflight)
            for group in tuple(self._groups) + tuple(self._inflight):
                self.cancel(group)
            return "已切换订阅，原订阅的启动选点已取消。"
        cancelled = 0
        for group, entry in {**self._groups, **self._inflight}.items():
            if previous.selected.get(group) != source.selected.get(group):
                # An explicit selection in the native client takes precedence.
                self._deferred.add(group)
                self.cancel(group)
                cancelled += 1
            elif previous.revision != source.revision:
                entry.wait(now)
        return f"FlClash 已更新 {cancelled} 组选点，保留最新选择。" if cancelled else ""

    @property
    def remaining(self):
        return {g: entry.goal for g, entry in self._groups.items()}

    @property
    def pending(self):
        return {g for g, entry in self._groups.items() if entry.state in entry.READY}

    @property
    def memory_blocked(self):
        """A late sibling must not prevent remembering a confirmed choice."""
        return self._deferred.union(self._groups, self._inflight)

    @property
    def reserved(self):
        # A daily sweep must not race the native client's restore or the startup write.
        waiting = {g for g, entry in self._groups.items()
                   if entry.state in ("loading", "profile", "restoring") or entry.edited_at is not None}
        return waiting.union(self.pending, self._inflight)

    @property
    def next_read(self):
        return min((entry.next_read for entry in self._groups.values()), default=float("inf"))

    def active(self, now):
        return bool(self._groups or self._inflight)

    def waiting_first_sync(self, now):
        return any(entry.state == "confirming" and not entry.confirmations and now < entry.next_read
                   for entry in self._groups.values())

    def cancel(self, group):
        self._groups.pop(group, None)
        if self._inflight.pop(group, None) is not None and self.batch:
            self.batch.finish(group)

    def keep_unchanged(self, settings):
        for group, entry in {**self._groups, **self._inflight}.items():
            if startup_region(settings, group) != entry.goal:
                self.cancel(group)

    def observe(self, settings, data, now, findings=None):
        self.keep_unchanged(settings)
        settled = {}
        for group, entry in tuple(self._groups.items()):
            slot = entry.goal[0]
            if entry.edited_at is not None and now < entry.edited_at + .65:
                continue
            if self.profile_wait:
                entry.wait(now, "profile")
                continue
            if not route_policy_support(data, slot, group)[1]:
                if data.get(group, {}).get("type"):
                    self.cancel(group)  # loaded automatic or direct route, no selector rights
                else:
                    entry.wait(now)
                continue
            policy = group_policy(settings, group)
            pool = candidate_pool(data, group, policy)
            saved = self.profile.selected.get(group) if self.profile else None
            origin = getattr(data, "origin", None)
            before = getattr(origin, "selected", None)
            if self.profile and origin and origin[1:3] != (self.profile.identity, self.profile.revision):
                entry.wait(now, "profile")
                continue
            if ((before is not None and before.get(group) != saved)
                    or (entry.retry_current and pool.current and pool.current != entry.retry_current)
                    or (entry.provisional and pool.current and pool.current not in (entry.provisional, saved))):
                # A newer native selection or an intervening manual switch wins.
                self._deferred.add(group)
                self.cancel(group)
                continue
            preferred = startup_saved_node(data, self.profile, group) if entry.edited_at is None else None
            state = startup_pool_state(data, group, pool, slot, preferred=preferred, mode=policy["mode"])
            if entry.edited_at is not None and state != 'outside':
                self.cancel(group)
                continue
            if state in entry.READY:
                # FlClash applies the group list before its saved selection. A
                # different, still-valid selection may be about to replace this
                # provisional exit. Let it settle before spending the single PUT.
                if state == "preferred":
                    entry.provisional = pool.current
                if (saved and saved != pool.current and saved in data[group].get("all", ())
                        and entry.state not in entry.READY
                        and not entry.sampled(now, "restoring", entry.RESTORE_CHECKS)):
                    continue
                entry.wait(now, state)
            elif state != "inside":
                entry.wait(now, "members")
            elif findings is not None and getattr(findings.get(slot), "level", None) != "ok":
                entry.wait(now, "rules")
            else:
                if entry.last_inside != pool.current:
                    entry.last_inside = pool.current
                    entry.state = "loading"
                if entry.sampled(now, "confirming", entry.RECHECKS):
                    # A stable, directly verified in-pool exit can replace an
                    # old out-of-area pick. Missing metadata is not disproof.
                    if (pool.state == "inside" and preferred in pool.members and preferred not in pool.nodes
                            and data[preferred].get("type") and findings is not None):
                        settled[group] = pool.current
                    self.cancel(group)
        return settled

    def rules_ready(self, now, findings):
        """A runtime response may arrive after the first proxy list. Read the group again."""
        for entry in self._groups.values():
            if entry.state == "rules" and getattr(findings.get(entry.goal[0]), "level", None) == "ok":
                entry.next_read = now

    def status(self):
        """Non-identifying messages for the self-check. Do not publish actual exit names."""
        labels = {
            "loading": "等待读取策略组", "members": "等待可核验的本组出口和地区候选",
            "profile": "等待核实当前订阅和选点记录", "rules": "等待核验分流规则",
            "restoring": "等待 FlClash 恢复订阅选点",
            "preferred": "当前出口已在候选地区，等待核对上次选点",
            "outside": "已发现地区不符，等待核验和测速", "confirming": "已在所选地区，正在复核",
        }
        result = {(e.goal[0], g): labels[e.state] for g, e in self._groups.items()}
        result.update({(e.goal[0], g): "正在测速和核实切换结果" for g, e in self._inflight.items()})
        return result

    def take(self, settings, now, findings, retry_until):
        """List ready groups. A refused launch must not lose a selector."""
        if self.batch or self.profile_wait or not self.pending:
            return ()
        self.keep_unchanged(settings)
        ready = []
        for group, entry in tuple(self._groups.items()):
            if entry.state not in entry.READY:
                continue
            if retry_until.get(group, 0) > now:
                self.cancel(group)
            elif getattr(findings.get(entry.goal[0]), "level", None) == "ok":
                if now - entry.observed > self.FRESH_FOR:
                    entry.wait(now)
                    entry.next_read = now
                else:
                    ready.append(group)
        return tuple(ready)

    def begin(self, data, groups, current_settings, now, *, read_profile=None, classic=False):
        # The dispatcher calls this only AFTER its busy / queue / override checks.
        if self.batch or not groups or self.profile_wait:
            return None
        self.keep_unchanged(current_settings())
        if not set(groups) <= self.pending:
            return None
        for group in groups:
            entry = self._groups[group]
            if now - entry.observed > self.FRESH_FOR:
                return None
            if entry.state == "preferred" and (
                    not classic or read_profile is None or not startup_saved_node(data, self.profile, group)
                    or data.get(group, {}).get("now") != entry.provisional):
                return None
        classic_groups = {g for g in groups if self._groups[g].edited_at is None} if classic else ()
        self.batch = StartupCheck(data, now + self.ATTEMPT_SECONDS, groups, current_settings,
                                  profile=self.profile, read_profile=read_profile,
                                  group_seconds=self.ATTEMPT_SECONDS, classic_groups=classic_groups)
        self._inflight = {g: self._groups.pop(g) for g in groups}
        return self.batch

    def interrupt(self, settings, now, *, preempted=True):
        """Return only unissued work. Neither a lost acknowledgement nor a 429 can re-arm a write."""
        if self.batch is None:
            return
        batch = self.batch
        unwritten = batch.interrupt()
        previous = self._inflight
        self._inflight = {}
        self.batch = None
        for group, (goal, failed_read) in unwritten.items():
            entry = previous.get(group)
            if not entry or not goal or startup_region(settings, group) != goal or entry.goal != goal:
                continue
            if failed_read and group in batch.classic_groups:
                entry.retry_current = batch.observed.get(group, {}).get("now", "")
            if failed_read and not preempted:
                entry.attempts += 1
            if entry.attempts < self.MAX_ATTEMPTS:
                entry.wait(now)
                if preempted:
                    entry.next_read = now
                self._groups[group] = entry


@dataclass(frozen=True)
class RepairTarget:
    scope: str
    label: str


def target_for(page, *, settings_section, home, trend, group, direct_open, quality_open, read_failed, apps_open=False):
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
    if page == 0 and apps_open:
        return RepairTarget("apps", "检查应用分流")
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
                and not nested_choices(data, group, settings)
                and not settings.group_policies.get(group, {}).get(pair_policy.FIELD)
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
    if policy["mode"] == "稳住 IP":
        usable = prefer_same_region(usable, pool.current, pool.regions, data)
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

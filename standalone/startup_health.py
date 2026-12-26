"""Use the original URL throughout one connection attempt. Never infer latency from missing rows."""
from threading import Lock

from monitor import _pool_areas, group_policy, region, region_candidates
from source_priority import ranked, resolve
from .policy_scope import GROUPS, selection_paused
from . import pair_policy
from .sources import Problem

# One parallel round of provider checks. Limit extra work for very large subscriptions.
PARALLEL = 6
_WIDTH = 3


class StartGate:
    """Cancel a pending start, never a published route or a different start."""
    def __init__(self):
        self._lock = Lock()
        self.cancelled = False
        self.sealed = False
        self.measurements = []

    def record(self, action, summary):
        """Keep only bounded numeric counters. Do not retain URLs or wire names."""
        from quality_feedback import Batch, START_CHECKS
        counts = getattr(summary, 'counts', None)
        if (not isinstance(counts, dict) or not counts or action not in START_CHECKS
                or any(type(n) is not int or n < 0 for n in counts.values())):
            return
        success, timed, failed = (counts.get(k, 0) for k in ('success', 'timeout', 'failed'))
        batch = Batch((), success, timed, failed, sum(counts.values()) - success - timed - failed)
        if 0 < batch.total <= 1000000 and len(self.measurements) < 16:
            self.measurements.append((action, batch))

    def cancel(self):
        with self._lock:
            if self.sealed:
                return False
            self.cancelled = True
            return True

    def check(self):
        if self.cancelled:
            raise Problem('已取消连接。原选点和系统代理保持不变。', code='cancelled')

    def seal(self):
        with self._lock:
            self.check()
            self.sealed = True


def measure(core, action, url, **kwargs):
    try:
        return core.delay_map(url, **kwargs)
    finally:
        gate = getattr(core, 'start_gate', None)
        if isinstance(gate, StartGate):
            gate.record(action, getattr(core, 'health_summary', None))


def _resume(core, saved, pins):
    """Skip the full race only if the complete set of prior choices is still preferred."""
    if len(core.nodes) <= PARALLEL:
        return ()
    preferences = {}
    for group, pin in zip(GROUPS, pins):
        name = pin or saved.get(group)
        if name not in core.nodes:
            return ()
        policy = group_policy(core.settings, group)
        if policy.get(pair_policy.FIELD):
            # Never let a dedicated pair force an unrelated full-catalog probe.
            # Backend.connect verifies its current leg and (if needed) its
            # standby against this group's own URL before any publication.
            continue
        areas = _pool_areas(policy)
        if not pin and areas:
            eligible = region_candidates(core.nodes, areas, core.exit_map, best_only=True)
            if name not in eligible:
                return ()
        preferences[name] = True
    return tuple(preferences)


def _supplement(core, missing, positive, attempted, pins):
    """One bounded pass for otherwise uncovered groups, within their original scope.

    Preserve source and measured region precedence, then vary locations within a tier.
    An explicit empty selection, a pin, a paused group or a bound pair is never expanded.
    """
    settings = core.settings
    owners = getattr(core, 'source_owners', {})
    groups = getattr(core, 'source_groups', None)
    available = [n for n in core.nodes if n in missing and n not in attempted]
    queues = []
    for group, pin in zip(GROUPS, pins):
        raw = settings.group_policies.get(group, {})
        if (pin or raw.get(pair_policy.FIELD) or selection_paused(settings, group, groups)):
            continue
        policy = group_policy(settings, group)
        areas = _pool_areas(policy)
        if (not areas and (group in settings.group_regions or 'regions' in raw)
                and not policy.get('awaiting_initial_regions')):
            continue
        if positive and (not areas or region_candidates(positive, areas, core.exit_map)):
            continue
        eligible = region_candidates(available, areas, core.exit_map) if areas else available
        if not eligible:
            continue
        # Leave priority-based groups in their explicit order. For equal candidates,
        # avoid filling the whole rescue batch with the first location in the file.
        order = resolve(policy, True, getattr(groups, 'owners', None)).order
        first, rest = {}, []
        for n in eligible:
            key = owners.get(n), region(n, core.exit_map)
            if key in first:
                rest.append(n)
            else:
                first[key] = n
        choices = ranked([*first.values(), *rest], order, owners)
        if areas:
            choices = region_candidates(choices, areas, core.exit_map)
        queues.append(iter(choices))
    selected = {}
    while queues and len(selected) < PARALLEL:
        running = []
        for candidates in queues:
            n = next((n for n in candidates if n not in selected), None)
            if n:
                selected[n] = True
                running.append(candidates)
                if len(selected) == PARALLEL:
                    break
        queues = running
    return tuple(selected)


def startup_delays(core, url, saved, pins, check, progress):
    """Prefer previous choices, then a full check. Never synthesize positive rows."""
    quick = _resume(core, saved, pins)
    early = {}
    if quick:
        progress(f'正在验证上次选点 · {len(quick)} 个节点')
        check()
        early = measure(core, 'resume_check', url, names=quick)
        check()
        if all(n in early for n in quick):
            paired = len(pair_policy.bindings(core.settings))
            return early, (f'已快速恢复 · 通用目标实测 {len(quick)} 个节点'
                           + (f' · 同机备用单独核验 {paired} 组' if paired else ''))
    progress(f'正在检测 {len(core.nodes)} 个节点')
    check()
    delays = measure(core, 'batch_check', url)
    check()
    missing = getattr(core, 'health_unreported', frozenset())
    if not missing:
        return delays, ''
    total_gap = len(missing) == len(core.nodes)
    if total_gap:
        # A small subscription is handled by the existing explicit full recheck.
        # Never intensify the probe if a parallel TUN could be controlling the path.
        from . import windows_tun
        if len(core.nodes) <= PARALLEL or windows_tun.other_tun() is not False:
            return delays, ''
        check()

    preferred = dict.fromkeys(pin or saved.get(group) for group, pin in zip(GROUPS, pins)
                              if not core.settings.group_policies.get(group, {}).get(pair_policy.FIELD))
    # An aggregate reply can include a replacement but omit the previous
    # session entirely. A missing row is not a second failure. Give each
    # missed fast-path choice one final check before allowing a replacement.
    pending = [n for n in preferred if n in missing and n in core.nodes
               and n not in delays and n not in early]
    retry_fast = bool((delays or early) and any(n in quick for n in pending) and _no_conflict())
    omitted = [n for n in pending if n not in quick or retry_fast]
    # Positive early probes remain valid only when the full pass gave no contrary
    # evidence. Never replace an explicit failure with a previous positive.
    recovered = {n:ms for n,ms in early.items() if n in missing}
    report = core.health_summary
    notes = []
    width = PARALLEL if retry_fast else _WIDTH
    for offset in range(0, len(omitted), width):
        check()
        names = tuple(omitted[offset:offset+width])
        progress(f'正在复测未返回结果的上次选点 · {len(names)} 个')
        result = measure(core, 'omitted_check', url, names=names)
        check()
        recovered.update((n, result[n]) for n in names if n in result)
    if omitted:
        notes.append(f'原目标逐个复测可用 {sum(n in recovered for n in omitted)}/{len(omitted)}')
    if early and any(n in recovered for n in early):
        notes.append('保留本次连接已实测的上次选点')

    if len(core.nodes) > PARALLEL and not all(pins):
        extra = _supplement(core, missing, {**delays, **recovered}, set(quick).union(omitted), pins)
        if extra and _no_conflict():
            check()
            progress(f'部分组没有可用结果 · 正在按原目标补测 {len(extra)} 个')
            result = measure(core, 'extra_check', url, names=extra)
            check()
            recovered.update((n, result[n]) for n in extra if n in result)
            notes.append(f'候选补测可用 {sum(n in result for n in extra)}/{len(extra)}')
    # Keep the full batch's protocol breakdown separate from its smaller follow-up.
    core.health_summary, core.health_unreported = report, missing
    return {**delays, **recovered}, ' · '.join(notes)


def _no_conflict():
    from . import windows_tun
    return windows_tun.other_tun() is False

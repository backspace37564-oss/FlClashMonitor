"""Explicit independent-mode SSH standby. A pair never expands to a third node."""

FIELD = 'ssh_pair'
REVIEW = '同机主备已变化。请核对两条线路，或在「主备来源」中解除同机备用。'


def recovery_note(groups):
    """Use confirmed group names only, never subscription data or endpoint details."""
    return ('、'.join(groups) + '已切到同机备用') if groups else ''


def issue(group, tag, detail=REVIEW):
    from .sources import Problem
    error = Problem(f'「{group}」{detail}', code='standby')
    error.target_group = group
    error.standby_tag = tag
    return error


def bindings(settings):
    return {group: p[FIELD] for group, p in getattr(settings, 'group_policies', {}).items()
            if p.get(FIELD)}


def verify_picks(settings, pairs, picks):
    """Even a confirmed selection outside an approved pair must not become a resume point."""
    for group, tag in bindings(settings).items():
        if not allowed(settings, group) or not partner(pairs, picks.get(group), tag):
            raise issue(group, tag)


def verify_catalog(settings, store, rows, ids, excluded, picks, *, replacement=None):
    """Validate an offline edit from the prospective physical layout before writing it."""
    if not bindings(settings):
        return
    from .poolset import outline, source_label
    from .session_pairs import discover
    layout, origins = outline(rows, ids, excluded)
    by_id = {r['id']: r for r in rows}
    data = []
    for key, names in layout.items():
        row = by_id[key]
        raw = replacement[1] if replacement and replacement[0]['id'] == key else store.read(row)[1]
        data.append((source_label(row), names, raw))
    target = dict(by_id[ids[0]], count=len(origins))
    pairs = discover(target, data, {n:token[0] for n,token in origins.items()}, rows)
    verify_picks(settings, pairs, picks)


def allowed(settings, group):
    return [k for k, name in settings.known_bindings.items() if name == group] in (
        ['google'], ['codex'], ['other'])


def verify_routes(previous, candidate):
    """Keep an explicitly bound group usable until its local pair is released."""
    retained = bindings(candidate)
    for group, tag in bindings(previous).items():
        if retained.get(group) == tag and allowed(previous, group) and not allowed(candidate, group):
            raise ValueError(f'「{group}」已启用同机备用，请先解除绑定再调整分流。')


def partner(pairs, current, tag=None):
    """Require reciprocal proof from the same loaded catalog."""
    if not isinstance(pairs, dict) or not isinstance(current, str):
        return None
    item = pairs.get(current)
    if not item or (tag is not None and item.tag != tag):
        return None
    reverse = pairs.get(item.other)
    if (not reverse or reverse.other != current or reverse.tag != item.tag
            or {reverse.side, item.side} != {'A', 'B'}):
        return None
    return item


def observed(data, current, tag):
    """Return only the reciprocal metadata attached by our independent controller."""
    if not tag or not isinstance(current, str):
        return ()
    row = data.get(current, {})
    marker = row.get('_rw_pair')
    if (type(marker) is not tuple or len(marker) != 2 or marker[0] != tag
            or type(marker[1]) is not str or marker[1] == current or not row.get('rw-revision')):
        return ()
    other = data.get(marker[1], {})
    if (other.get('_rw_pair') != (tag, current) or other.get('rw-revision') != row['rw-revision']):
        return ()
    return current, marker[1]


def scoped(pairs, current, settings, group, policy, candidates):
    """Do not relax an area restriction, explicit lock, or source order."""
    from source_priority import FIELD as ORDER
    tag = policy.get(FIELD)
    other = partner(pairs, current, tag)
    if (not tag or not other or not allowed(settings, group) or policy.get(ORDER)
            or current not in candidates or other.other not in candidates
            or policy.get('pinned_node') not in (None, '', current)):
        return ()
    return current, other.other


def select(core, pairs, current, settings, group, policy, nodes, areas_map, *,
           paused, check, bank=None, probe=True):
    """Validate startup and staged banks against the group's actual target.

    Only two confirmed failures of the selected session allow a standby probe.
    A controller error or a missing result cannot authorize a switch.
    """
    from monitor import _pool_areas, region_candidates
    from .sources import Problem
    from .startup_health import measure

    areas = _pool_areas(policy)
    eligible = region_candidates(nodes, areas, areas_map) if areas else ()
    choices = scoped(pairs, current, settings, group, policy, eligible)
    if not choices:
        raise issue(group, policy.get(FIELD))
    if not probe:
        return current

    def test(name):
        check()
        outcome = measure(core, 'pair_check', policy['probe_url'], names=(name,), bank=bank)
        check()
        if type(outcome.get(name)) is int and outcome[name] > 0:
            return True
        summary = getattr(core, 'health_summary', None)
        counts = getattr(summary, 'counts', {}) or {}
        if (name in getattr(core, 'health_unreported', ())
                or not any(counts.get(key) for key in ('failed', 'timeout'))):
            raise Problem(f'{group} 未获得明确的主备测速结果，已停止换点。请重试。')
        return False

    previous = core.health_summary, core.health_unreported
    try:
        if test(current) or test(current):
            return current
        if (paused or not policy['monitor_enabled'] or not policy['auto_switch_enabled']
                or policy['pinned_node']):
            raise issue(group, policy.get(FIELD), '当前会话复测失败，按现有设置保留原选点。请检查暂停、锁定和本组自动切换。')
        if test(choices[1]):
            return choices[1]
        raise issue(group, policy.get(FIELD), '同机两条会话都未测通，未切到其他服务器。可重试或在「主备来源」解除同机备用。')
    finally:
        core.health_summary, core.health_unreported = previous

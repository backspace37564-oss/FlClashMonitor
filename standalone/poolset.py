"""Build file-provider layouts. Original payloads stay opaque to the UI and Python."""
from collections import Counter
import hashlib
import json
from .sources import Problem


def source_label(item):
    return f"{item['name']} · {item['number']}"


def source_captions(items, groups=None):
    """User-facing text only. Do not use captions in node identities or saved plans."""
    if groups and groups.owners:
        visible = groups.items(items)
        labels = source_captions(visible)
        owners = {p['id']: labels[source_label(p)] for p in visible}
        return {source_label(p): owners[groups.owner(p['id'])] for p in items}
    counts = Counter(item['name'].strip().casefold() for item in items)
    labels = {}
    for item in items:
        key = item['name'].strip().casefold()
        labels[source_label(item)] = (item['name'] if counts[key] == 1 and key != '所有来源'
                                      else f"#{item['number']} {item['name']}")
    if len({v.strip().casefold() for v in labels.values()}) != len(labels):
        return {key:key for key in labels}
    return labels


def outline(items, ids, excluded, *, previous=False):
    index = {p['id']:p for p in items}
    if (not ids or any(type(key) is not int for key in ids) or len(index) != len(items)
            or len(ids) != len(set(ids)) or set(ids) - set(index)):
        raise Problem('请至少勾选一份有效订阅。')
    public, origins = {}, {}
    for position, key in enumerate(ids):
        item = index[key]
        if not item.get('names'):
            raise Problem('请先在「全部节点」刷新订阅的节点列表。')
        skip = set(excluded.get(str(key), ()))
        names = {}
        for name in item['names']:
            if name in skip:
                continue
            label = name if not position else f"{name} 〔{item['number']}〕"
            if label in origins:
                if not previous:
                    raise Problem('节点名称有冲突，请取消勾选重名项后重试。')
                # A damaged old combination can be reduced, never inherit an ambiguous pick.
                origins[label] = None
            else:
                origins[label] = (key, name)
            names[label] = name
        if not names and not previous:
            raise Problem('每份已启用的订阅至少选一个节点，或取消勾选整份订阅。')
        public[key] = names
    return public, origins


def refreshed_mix(sources, mix, replacement):
    """Keep a filtered source within its previous selection, on disk and live."""
    ident = replacement['id']
    old = next((p for p in sources.items if p['id'] == ident), None)
    if old is None or ident not in mix['ids']:
        raise Problem('组合来源已变化，请刷新后重新选择。')
    if (tuple(mix['ids']) != sources.selected or any(
            old[k] != replacement.get(k) for k in ('number', 'provider_key', 'profile_id', 'cache_root')
            if k in old)):
        raise Problem('更新不能更换组合的主订阅、顺序或本地来源。')
    key = str(ident)
    excluded = mix.get('excluded', {})
    blocked = set(excluded.get(key, ()))
    if not blocked:
        return mix  # Whole-source selection follows additions.
    if not old.get('names'):
        raise Problem('请先刷新原订阅的节点列表。')
    missing = dict(mix.get('missing_selected', {}))
    allowed = (set(old['names']) | set(missing.pop(key, ()))) - blocked
    current = set(replacement['names'])
    if not current.intersection(allowed):
        raise Problem('更新后正在使用的勾选范围内已无节点。每份订阅至少选一个节点，已保留原订阅。')
    if allowed - current:
        missing[key] = sorted(allowed - current)
    result = dict(mix, excluded={**excluded, key: sorted(blocked | (current - allowed))})
    if missing:
        result['missing_selected'] = missing
    else:
        result.pop('missing_selected', None)
    return result


def prepare(sources, mix, replacement=None):
    if replacement is not None:
        mix = refreshed_mix(sources, mix, replacement)
    items = [replacement if replacement and p['id']==replacement['id'] else p for p in sources.items]
    by_id = {p['id']:p for p in items}
    ids, excluded = mix['ids'], mix.get('excluded', {})
    layout, origins = outline(items, ids, excluded)
    if replacement is not None:
        _, before = outline(sources.items, sources.selected, sources.mix.get('excluded', {}), previous=True)
        _check_picks(sources.picks, before, origins)
    packets, stamps = [], []
    for key, names in layout.items():
        item = by_id[key]
        packets.append((source_label(item), names, sources.read(item)[1]))
        stamps.append((key, item['blob'], sorted(names)))
    fingerprint = hashlib.sha256(json.dumps(stamps, sort_keys=True).encode()).hexdigest()
    picks = {g:n for g,n in mix.get('picks', {}).items() if n in origins}
    target = dict(by_id[ids[0]], blob=fingerprint, count=len(origins), picks=picks)
    if replacement is not None:
        # The transient mix fingerprint cannot identify a staged member's area cache.
        target['_area_replacement'] = replacement
    return target, packets


def _check_picks(picks, before, after):
    if any(n not in after or before.get(n) != after[n] for n in picks.values()):
        raise Problem('更新会移除组合中正在使用的节点。已保留原订阅，请先切换节点再更新。')


def validate_transition(sources, items, ids, excluded, settings, *, refresh=False):
    """Pins bind (source id, raw node, public label), not a potentially reused label.

    Permit reading a previous empty bucket only to repair a bad old index. Always
    validate the destination strictly, before any encrypted blob or runtime write.
    """
    _, new = outline(items, ids, excluded)
    before = {}
    if sources.selected:
        _, before = outline(sources.items, sources.selected,
                            sources.mix.get('excluded', {}), previous=True)
    from .policy_scope import STAMP, fingerprint
    for policy in getattr(settings, 'group_policies', {}).values():
        name = policy.get('pinned_node')
        if not name:
            continue
        target = new.get(name)
        if STAMP in policy:
            # A mismatched catalog can be repaired by selecting the proven origin.
            if not target or policy[STAMP] != fingerprint(name, target):
                raise Problem('锁定节点来源不符，请恢复原订阅和勾选顺序，或先解除锁定。')
        elif not target or before.get(name) != target:
            raise Problem('所选范围会移除或替换锁定节点，请先解除对应组的锁定。')
    if refresh:
        _check_picks(sources.picks, before, new)
    return before, new


def remapped_picks(picks, before, after):
    """Carry only choices with the same physical source and original node."""
    labels = {token:name for name,token in after.items()}
    return {g:labels[before[n]] for g,n in picks.items() if before.get(n) in labels}


def returning_picks(sources, target, before, after, settings=None):
    """An offline switch cannot turn a paused pick into first-run selection."""
    picks = dict(target.get('picks', {}))
    if sources.picks:
        remapped = remapped_picks(sources.picks, before, after)
        if settings is not None:
            from .policy_scope import staged_groups
            from .preflight import verify_mix_resume
            # Dormant single-source history is not proof that a paused
            # pick survived, even when the two public labels are identical.
            verify_mix_resume(settings, sources.picks, remapped, groups=staged_groups(sources))
        picks.update(remapped)
    return picks


def propose(sources, ids, excluded, settings, *, primary=None):
    # Ordinary checkbox edits retain order. A primary switch must also switch the app rules root.
    current = sources.selected
    if primary is None:
        ordered = [i for i in current if i in ids] + [i for i in ids if i not in current]
    elif type(primary) is int and primary in ids:
        ordered = list(ids)
        ordered.insert(0, ordered.pop(ordered.index(primary)))
    else:
        raise Problem('主订阅不在所选范围内，请重新选择。')
    removed = {}
    for item in sources.items:
        if item['id'] not in ordered:
            continue
        key, names = str(item['id']), set(item.get('names', ()))
        # A temporarily absent node must not silently return on the next refresh.
        previous = set(sources.mix.get('excluded', {}).get(key, ()))
        visible = set(excluded.get(key, ())) & names
        dormant = previous - names
        # Checking all remaining nodes explicitly resets this subset. An edit
        # to another row must not lose exclusions for temporarily missing nodes.
        if primary is None and not visible and previous.intersection(names):
            dormant = set()
        skip = dormant | visible
        if skip:
            removed[key] = sorted(skip)
    before, origins = validate_transition(sources, sources.items, ordered, removed, settings)
    picks = remapped_picks(sources.picks, before, origins)
    result = dict(ids=ordered, excluded=removed, picks=picks)
    if primary is None:
        added = [i for i in sources.mix.get('resident_added', ()) if i in ordered[1:]]
        if added:
            result['resident_added'] = added
        # Editing another row does not make a temporary all-node primary permanent.
        if 'solo_scope' in sources.mix and ordered[0] == current[0] and str(ordered[0]) not in removed:
            result['solo_scope'] = sources.mix['solo_scope']
    # Keep waiting members only for sources whose selections were not edited.
    previous = sources.mix.get('excluded', {})
    missing = {k: v for k, v in sources.mix.get('missing_selected', {}).items()
               if k in removed and set(removed[k]) == set(previous.get(k, ()))}
    if missing:
        result['missing_selected'] = missing
    return result

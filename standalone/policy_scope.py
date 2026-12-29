"""Keep source identity when reloading preferences or changing the active pool."""
from dataclasses import replace
from enum import Enum
import hashlib
import json

from monitor import (DEFAULT_ROUTE_BINDINGS, _pool_areas, group_policy, region, route_cooldown_remaining,
                     valid_snapshot_name)
from source_priority import FIELD, FOLDS, RECONFIRM, migrate, resolve
from .poolset import outline, source_label
from .source_groups import presentation
from .sources import Problem

GROUPS = tuple(g for k, g in DEFAULT_ROUTE_BINDINGS.items() if k != 'domestic')
STAMP = 'pinned_origin'


def choices(slot):
    return (*GROUPS, 'DIRECT') if slot == 'other' else GROUPS


def compatible(settings):
    routes = settings.known_bindings
    bound = [routes.get(k) for k in DEFAULT_ROUTE_BINDINGS if k != 'domestic']
    return (routes.get('domestic') == 'DIRECT'
            and all(routes.get(k) in choices(k) for k in DEFAULT_ROUTE_BINDINGS if k != 'domestic')
            and len(bound) == len(set(bound)))


def fingerprints(sources):
    if not sources.selected or sources.recovery_required:
        return {}
    try:
        _, origins = outline(sources.items, sources.selected, sources.mix.get('excluded', {}))
    except Problem:
        # Pre-multi-source indexes have no names until the first verified load.
        return {}
    return {name: fingerprint(name, pair) for name, pair in origins.items()}


def fingerprint(label, origin):
    return hashlib.sha256(json.dumps([label, *origin], ensure_ascii=True,
                                     separators=(',', ':')).encode('ascii')).hexdigest()


def tag_changes(previous, policies, sources, *, export=False):
    """Only a new explicit local choice may change an existing fingerprint."""
    result, tags = {}, None
    for name, raw in policies.items():
        policy = result[name] = dict(migrate(raw, presentation(sources).owners) if raw.get(FIELD) else raw)
        pin = raw.get('pinned_node')
        if not pin:
            policy.pop(STAMP, None)
            continue
        old = previous.group_policies.get(name, {})
        changed = old.get('pinned_node') != pin
        if not changed and STAMP in old:
            # An export or partial settings form may omit the old proof. Never
            # replace it with a same-named node from today's selection.
            policy[STAMP] = old[STAMP]
        elif changed or export:
            policy.pop(STAMP, None)
            if tags is None:
                tags = fingerprints(sources)
            if pin in tags:
                policy[STAMP] = tags[pin]
            elif changed:
                raise ValueError('无法核对节点所属订阅，请刷新全部节点后再锁定。')
        else:
            policy.pop(STAMP, None)
    return result


def verify_pins(settings, sources):
    """Legacy live settings keep working. Restores require explicit source proof."""
    bound = [p for group, p in settings.group_policies.items()
             if group in GROUPS and p.get('pinned_node') and STAMP in p]
    if bound:
        tags = fingerprints(sources)
        if any(not p[STAMP] or p[STAMP] != tags.get(p['pinned_node']) for p in bound):
            raise Problem('锁定节点的来源已变化。请恢复原订阅，或在「策略组」解除锁定后再选点。')


def _explicit_regions(settings, group, policy):
    raw = settings.group_policies.get(group, {})
    return (group in settings.group_regions or 'regions' in raw) and not policy.get('awaiting_initial_regions')


def target_sources(store, target, raw):
    """Map only staged public members. A caption or node suffix is never a source id."""
    if not isinstance(raw, list):
        return {name: target['id'] for name in target.get('names', ())}
    by_label = {source_label(row): row['id'] for row in store.items}
    if len(by_label) != len(store.items):
        raise Problem('来源编号重复，请刷新后重新应用勾选。')
    result = {}
    for label, names, _packet in raw:
        if label not in by_label or result.keys() & names.keys():
            raise Problem('来源或节点标识已变化，请刷新后重新应用勾选。')
        result.update(dict.fromkeys(names, by_label.pop(label)))
    return result


def staged_groups(store, replacement=None):
    """Compute the same verified groups that the new catalog will display."""
    if replacement is None:
        return presentation(store)
    from .source_groups import SourceGroups, group_sources, wg_nodes
    item, raw = replacement
    rows = [item if row['id'] == item['id'] else row for row in store.items]
    if not any(row.get('provider_key') for row in rows):
        return SourceGroups()
    evidence = {item['blob']: wg_nodes(raw, item.get('names', ()))}
    cached = getattr(store, '_wg_evidence', {})
    for row in rows:
        blob = row['blob']
        if blob in evidence:
            continue
        if blob in cached:
            evidence[blob] = cached[blob]
        else:
            try:
                evidence[blob] = wg_nodes(store.read(row)[1], row.get('names', ()))
            except (OSError, Problem):
                return SourceGroups()
    return group_sources(rows, evidence)


def source_owners(store, source_ids, groups=None):
    """Rank folded copies together but keep their physical ids for selection fences."""
    groups = groups or presentation(store)
    return {name: groups.owner(key) for name, key in source_ids.items()}


class SelectionOperation(Enum):
    INITIAL = 'initial'
    RECONNECT = 'reconnect'
    PRIMARY = 'primary'
    RESTORE = 'restore'
    INCREMENTAL = 'incremental'
    MANUAL = 'manual'


def selection_operation(*, connected=False, switching=False, restoring=False, saved=False, manual=False):
    """Classify intent independently of labels, latency, and the new primary's ID."""
    if manual:
        return SelectionOperation.MANUAL
    if restoring:
        return SelectionOperation.RESTORE
    if switching:
        return SelectionOperation.PRIMARY
    if connected:
        return SelectionOperation.INCREMENTAL
    return SelectionOperation.RECONNECT if saved else SelectionOperation.INITIAL


def retain_only(settings, group, operation):
    """A paused group can be initialized or explicitly chosen, never silently rotated."""
    return (operation in (SelectionOperation.INCREMENTAL, SelectionOperation.RECONNECT)
            and settings.group_policies.get(group, {}).get('monitor_enabled') is False)


def selection_paused(settings, group, groups=None, *, changing_primary=False, manual_initial=False,
                     operation=SelectionOperation.INITIAL):
    if operation is SelectionOperation.MANUAL:
        # preselection_label independently enforces origin, pin and area.
        return False
    if retain_only(settings, group, operation):
        return True
    if groups is not None and resolve(settings.group_policies.get(group, {}), True, groups.owners).blocked:
        return True
    if settings.paused and not manual_initial:
        return True
    # A user may replace a departed primary. This never clears the service cooldown.
    return (manual_initial or not changing_primary) and any(
        route_cooldown_remaining(settings, slot)
        for slot, bound in settings.known_bindings.items() if bound == group)


def connection_policy(settings, group, saved, candidates, areas_map=None, *, groups=None,
                      changing_primary=False, manual_initial=False, operation=SelectionOperation.INITIAL):
    """A cleared pool allows retention, never automatic substitution."""
    policy = group_policy(settings, group)
    state = resolve(policy, True, getattr(groups, 'owners', None))
    if FIELD in policy:
        policy[FIELD] = list(state.order)
    if selection_paused(settings, group, groups, changing_primary=changing_primary,
                        manual_initial=manual_initial, operation=operation) and not policy['pinned_node']:
        areas = _pool_areas(policy)
        if state.blocked and (saved not in candidates or (areas and region(saved, areas_map) not in areas)):
            raise Problem(f'「{group}」' + RECONFIRM)
        if not saved and (not settings.paused or policy.get(FIELD)):
            raise Problem(f'「{group}」已暂停自动换点或正在冷却，没有可恢复的节点，请先预选节点。')
        if saved and (saved not in candidates or (areas and region(saved,areas_map) not in areas)):
            raise Problem(f'「{group}」已暂停自动换点，上次节点不可用或不在所选地区。请先预选节点或恢复自动换点。')
    if (not policy['pinned_node'] and not _pool_areas(policy)
            and group in settings.known_bindings.values()
            and _explicit_regions(settings, group, policy) and saved not in candidates):
        raise Problem(f'「{group}」候选地区已清空，无法保留原选点。请先在「策略组」选择地区。')
    return policy


def preselection_policy(settings, group):
    policy = group_policy(settings, group)
    explicit = _explicit_regions(settings, group, policy)
    return (tuple(sorted(settings.known_bindings.items())), group, policy['pinned_node'],
            policy.get(STAMP), _pool_areas(policy), explicit)


def preselection_label(settings, group, sources, source_id, name):
    if not compatible(settings) or group not in GROUPS or group not in settings.known_bindings.values():
        raise Problem('请选择已绑定的独立模式策略组，直连通道无法预选。')
    if type(source_id) is not int or not valid_snapshot_name(name):
        raise Problem('节点标识无效，请刷新列表后重选。')
    _, origins = outline(sources.items, sources.selected, sources.mix.get('excluded', {}))
    label = next((n for n, pair in origins.items() if pair == (source_id, name)), None)
    if label is None:
        raise Problem('该来源或节点未启用，请先应用勾选。')
    verify_pins(settings, sources)
    _, _, pin, proof, areas, explicit = preselection_policy(settings, group)
    if pin and pin != label:
        raise Problem(f'「{group}」已锁定其他节点，请先解除锁定。')
    if pin and not proof:
        raise Problem(f'「{group}」的旧锁定缺少来源记录，请先解除锁定。')
    from exit_regions import selection
    where = region(label,selection(sources,origins))
    if (areas or explicit) and where not in areas:
        raise Problem(f'「{group}」的候选地区不含「{where}」，请先调整地区。')
    return label


def plan_restore(current, incoming, sources):
    """Produce a reviewable adjustment. Do not write or re-authorize a lock."""
    warnings = []
    if not compatible(incoming):
        bindings = dict(DEFAULT_ROUTE_BINDINGS)
        if incoming.route_bindings.get('other') == 'DIRECT':
            bindings['other'] = 'DIRECT'
        incoming = replace(incoming, route_bindings=bindings)
        warnings.append('备份包含外部策略组，将改用独立版内置分流。')
    tags = fingerprints(sources)
    # Standby binding is local to the approved origin. A backup may neither
    # grant new switching authority nor silently release an existing pair.
    from .pair_policy import FIELD as PAIR, bindings as local_pairs, verify_routes
    existing = local_pairs(current)
    guarded = existing.keys() | local_pairs(incoming).keys()
    if guarded:
        policies = dict(incoming.group_policies)
        for name in guarded:
            policy = dict(current.group_policies.get(name, {}) if name in existing
                          else policies.get(name, {}))
            if name not in existing:
                policy.pop(PAIR, None)
                policy['auto_switch_enabled'] = False
            policies[name] = policy
        incoming = replace(incoming, group_policies=policies)
        verify_routes(current, incoming)
        warnings.append('同机备用只在本机授权。保留本机绑定，跳过备份中的新绑定并关闭对应组自动切换。')
    skipped = []
    revised = {}
    known = {row['id'] for row in sources.items}
    missing = []
    foreign = []
    split = []
    for group, raw in incoming.group_policies.items():
        policy = revised[group] = dict(raw)
        if any(isinstance(key, str) for key in policy.get(FIELD, ())):
            foreign.append(group)
            local = current.group_policies.get(group, {})
            policy[FIELD] = [key for key in local.get(FIELD, ()) if type(key) is int]
            policy[FOLDS] = local.get(FOLDS, [])
        if FIELD in policy:
            original_order = policy[FIELD]
            # Losing a parent is itself a split. Keep the old evidence so a
            # remaining child cannot silently inherit a different priority.
            parents = {parent for child, parent in policy.get(FOLDS, ()) if child in known}
            policy[FIELD] = [key for key in original_order if key in known or key in parents]
            if len(policy[FIELD]) != len(original_order):
                missing.append(group)
            if not policy[FIELD]:
                policy.pop(FOLDS, None)
            else:
                owners = presentation(sources).owners
                policy = revised[group] = migrate(policy, owners)
                if resolve(policy, True, owners).blocked:
                    split.append(group)
        pin = policy.get('pinned_node')
        if not pin:
            policy.pop(STAMP, None)
            continue
        proof = policy.get(STAMP)
        if group in GROUPS and proof and tags.get(pin) == proof:
            continue
        original = current.group_policies.get(group, {})
        prior = original.get('pinned_node', '')
        if prior and STAMP in original and (not original[STAMP] or original[STAMP] != tags.get(prior)):
            raise ValueError('当前锁定节点已不在原订阅中，请先在设置中解除锁定')
        # Absent evidence is never a reason to bind by display name. Preserve
        # the current pin if one exists and pause automation on the affected group.
        policy['pinned_node'] = prior
        policy.pop(STAMP, None)
        if prior and original.get(STAMP):
            policy[STAMP] = original[STAMP]
        policy['auto_switch_enabled'] = False
        skipped.append(group)
    if foreign:
        warnings.append('以下组的备份来自监控模式，保留本机独立模式的主备顺序。\n' + '、'.join(foreign))
    if split:
        warnings.append(RECONFIRM + '\n' + '、'.join(split))
    if missing:
        warnings.append('以下组的部分主备来源不在本机目录中，已跳过对应来源。\n' + '、'.join(missing))
    if skipped:
        warnings.append('以下组无法核对备份中锁定的节点来源，将保留本机锁定状态并关闭自动换点。请重新选点确认。\n' +
                        '、'.join(skipped))
    group = incoming.group if incoming.group in GROUPS else DEFAULT_ROUTE_BINDINGS['google']
    return replace(incoming, group=group, group_policies=revised), '\n'.join(warnings)

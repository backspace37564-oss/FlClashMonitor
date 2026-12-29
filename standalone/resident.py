"""Keep physical subscriptions across primary changes without changing source priority."""
from .poolset import outline, propose
from .sources import Problem


def validate(data, ids):
    """Only catalog IDs may grant membership. Names, folded owners and bools cannot."""
    residents = data.get('resident_ids', [])
    mix = data.get('mix', {})
    added = mix.get('resident_added', [])
    filters = data.get('resident_filters', {})
    ordinary = data.get('source_filters', {})
    selected = set(mix.get('ids', ()))

    def keys(values):
        return (isinstance(values, list) and all(type(i) is int for i in values)
                and len(set(values)) == len(values))

    if (not keys(residents) or not set(residents) <= ids or not keys(added)
            or not set(added) <= set(residents).intersection(mix.get('ids', [])[1:])
            or ('resident_single' in mix and (mix['resident_single'] is not True or not added))
            or not isinstance(filters, dict)
            or not filters.keys() <= {str(i) for i in residents if i not in selected}
            or not isinstance(ordinary, dict)
            or not ordinary.keys() <= {str(i) for i in ids - selected - set(residents)}):
        raise Problem('常驻订阅记录异常，已保留原目录。')
    if 'previous_mix' in data:
        old = data['previous_mix']
        if (mix or data['active'] is None or not isinstance(old, dict)
                or old.keys() - {'ids', 'resident_added', 'resident_single', 'picks', 'solo_scope'}
                or not old.get('ids') or not keys(old['ids']) or not set(old['ids']) <= ids
                or not keys(old.get('resident_added', []))
                or not set(old.get('resident_added', ())) <= set(residents).intersection(old['ids'][1:])
                or not isinstance(old.get('picks', {}), dict)
                or any(not isinstance(pair, list) or len(pair) != 2 or type(pair[0]) is not int
                       or pair[0] not in old['ids'] or not isinstance(pair[1], str)
                       for pair in old.get('picks', {}).values())
                or ('resident_single' in old and (old['resident_single'] is not True or not old.get('resident_added')))):
            raise Problem('之前的组合记录异常，已保留原目录。')
    scopes = [*filters.values(), *ordinary.values()]
    plan = mix or data.get('previous_mix', {})
    if 'solo_scope' in plan:
        primary = str(plan['ids'][0])
        if (primary in filters or primary in ordinary or mix.get('excluded', {}).get(primary)
                or mix.get('missing_selected', {}).get(primary)):
            raise Problem('临时单用的勾选范围异常，已保留原目录。')
        scopes.append(plan['solo_scope'])
    for scope in scopes:
        if (not isinstance(scope, dict) or scope.keys() - {'chosen', 'excluded', 'picks'}
                or any(not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names)
                       for names in (scope.get('chosen'), scope.get('excluded')))
                or set(scope['chosen']).intersection(scope['excluded'])
                or not isinstance(scope.get('picks', {}), dict)
                or any(not isinstance(g, str) or n not in scope['chosen']
                       for g,n in scope.get('picks', {}).items())):
            raise Problem('订阅的勾选范围异常，已保留原目录。')


def scope_for(store, source):
    """Older indexes have only resident_filters. Both maps use physical catalog IDs."""
    plan = store.mix or store.data.get('previous_mix', {})
    if 'solo_scope' in plan and source == plan['ids'][0]:
        return plan['solo_scope']
    key = str(source)
    return store.data.get('source_filters', {}).get(key) or store.data.get('resident_filters', {}).get(key)


def confirmed_plan(data, picks):
    """Carry only confirmed physical choices from a solo session into its return plan."""
    plan = data.get('previous_mix')
    source = data['active']
    if not plan or not picks or source not in plan['ids']:
        return plan
    row = next(p for p in data['items'] if p['id'] == source)
    allowed = set(row.get('names', ()))
    key = str(source)
    scope = data.get('source_filters', {}).get(key) or data.get('resident_filters', {}).get(key)
    if scope:
        allowed.intersection_update(scope['chosen'])
    # A previous plan with solo_scope actually used the whole primary. Its
    # narrower filter applies on a normal switch, not when restoring that plan.
    saved = dict(plan.get('picks', {}))
    saved.update({g: [source, n] for g, n in picks.items() if n in allowed})
    return dict(plan, picks=saved) if saved != plan.get('picks', {}) else plan


def _save_departing_picks(store, data, old, *, temporary=False):
    """Freeze physical choices before a solo row can reuse the same public labels."""
    if not store.mix or not store.picks or not (temporary or store.resident_ids or store.mix.get('excluded')):
        return {}
    remaining = data.get('mix', {}).get('ids', ())
    leaving = set(store.selected).difference(remaining)
    if not leaving:
        return {}
    _, origins = outline(old.values(), store.selected, store.mix.get('excluded', {}), previous=True)
    updates = {}
    for group, label in store.picks.items():
        origin = origins.get(label)
        if origin and origin[0] in leaving:
            source, name = origin
            updates.setdefault(source, {})[group] = name
    if updates:
        blobs = {p['id']: p['blob'] for p in store.items}
        data['items'] = [
            dict(p, picks={**p['picks'], **updates[p['id']]})
            if p['id'] != data['active'] and p['id'] in updates and p['blob'] == blobs[p['id']] else p
            for p in data['items']]
    return updates


def preserve(store, data, ids, residents, *, temporary=False, cleared=(), confirmed=None):
    """A mix owns its current checkboxes. Archive only sources outside the next mix."""
    if residents is None:
        residents = [i for i in store.resident_ids if i in ids]
    if residents:
        data['resident_ids'] = list(residents)
    validate(data, ids)
    old = {p['id']: p for p in store.items}
    # An offline selection can index legacy rows in this very commit. Only use
    # those names when the payload is the same as in the departing combination.
    for row in data['items']:
        original = old.get(row['id'])
        if original and not original.get('names') and row['blob'] == original['blob']:
            old[row['id']] = row
    departing = _save_departing_picks(store, data, old, temporary=temporary)
    active = set(data.get('mix', {}).get('ids', ()))
    # Only an explicit temporary switch records a return path. Never infer the
    # previous order or membership from the current list of resident flags.
    if not active and data['active'] is not None and tuple(residents) == store.resident_ids:
        previous = store.data.get('previous_mix')
        if temporary and store.mix:
            fields = ('ids', 'resident_added', 'resident_single', 'solo_scope')
            from copy import deepcopy
            previous = {k: deepcopy(store.mix[k]) for k in fields if k in store.mix}
            if departing:
                previous['picks'] = {g: [i, n] for i, picks in departing.items() for g, n in picks.items()}
        if (previous and set(previous['ids']) <= ids
                and (temporary or store.data['active'] == data['active'])):
            data['previous_mix'] = previous

    # A marked source still rejoins on the next switch, within its last safe subset.
    forgotten = set(cleared).difference(residents)
    previous = data.get('previous_mix', {})
    for i in old:
        if i not in ids or i in active or i in forgotten:
            continue
        if 'solo_scope' in previous and previous['ids'][0] == i:
            continue
        key = str(i)
        excluded = store.mix.get('excluded', {}).get(key)
        scope = scope_for(store, i)
        if excluded and i in store.selected:
            if not old[i].get('names'):
                raise Problem('请先在「全部节点」刷新订阅的节点列表。')
            waiting = store.mix.get('missing_selected', {}).get(key, ())
            chosen = (set(old[i]['names']) | set(waiting)) - set(excluded)
            scope = dict(chosen=sorted(chosen), excluded=sorted(set(excluded)))
            if i in departing:
                scope['picks'] = departing[i]
        if scope:
            field = 'resident_filters' if i in residents else 'source_filters'
            data.setdefault(field, {})[key] = scope

    if previous and confirmed:
        data['previous_mix'] = confirmed_plan(data, confirmed)
    validate(data, ids)


def plan_key(store):
    # Indexing old rows and saving live picks can advance the catalog revision.
    # Neither operation is allowed to change the inputs to a pending selection.
    def snapshot(mapping):
        return tuple(sorted((k, tuple(v)) for k, v in mapping.items()))

    dormant = {**store.data.get('resident_filters', {}), **store.data.get('source_filters', {})}
    previous = store.data.get('previous_mix', {})
    mix = store.mix
    solo = (mix or previous).get('solo_scope', {})
    return (tuple((p['id'], p['blob']) for p in store.items), store.selected, store.resident_ids,
            tuple(solo.get('chosen', ())), tuple(solo.get('excluded', ())),
            tuple(mix.get('resident_added', ())), mix.get('resident_single'), bool(mix),
            snapshot(mix.get('excluded', {})), snapshot(mix.get('missing_selected', {})),
            tuple(previous.get('ids', ())), tuple(previous.get('resident_added', ())), previous.get('resident_single'),
            tuple(sorted((k, tuple(v['chosen']), tuple(v['excluded'])) for k, v in dormant.items())))


def change(store, key, enabled):
    """A flag on a manually included source must never make it removable by us."""
    residents = list(store.resident_ids)
    ids = list(store.selected)
    added = list(store.mix.get('resident_added', ()))
    if enabled:
        residents.append(key)
        if ids and key not in ids:
            ids.append(key)
            added.append(key)
    else:
        residents.remove(key)
        if key in added:
            ids.remove(key)
            added.remove(key)
    return residents, ids, added


def primary_ids(store, key):
    return (key, *(i for i in store.resident_ids if i != key))


def can_use(store, item, keep_residents=True):
    """The same physical IDs may still need to leave temporary all-node mode."""
    if not item:
        return False
    if keep_residents and (store.resident_ids or scope_for(store, item['id'])):
        ids = primary_ids(store, item['id'])
        return ids != tuple(store.selected) or bool(scope_for(store, item['id']))
    return bool(item != store.active or store.mix)


def _restore_scope(row, scope):
    names, chosen = set(row.get('names', ())), set(scope['chosen'])
    if not names.intersection(chosen):
        raise Problem(f"订阅 #{row['number']} 原勾选的节点均已移除，请在「全部节点」重新勾选。")
    return sorted(set(scope['excluded']) | (names - chosen)), sorted(chosen - names)


def saved_picks(store, row, excluded):
    """Use a pre-override pick only when the more recent choice is out of scope."""
    scope = scope_for(store, row['id']) or {}
    names = set(row['names']) - set(excluded)
    return {g:n for history in (scope.get('picks', {}), row['picks'])
            for g,n in history.items() if n in names}


def previous_picks(store, mix):
    """Rebuild labels only for still checked physical nodes of the recorded plan."""
    previous = store.data['previous_mix'].get('picks', {})
    _, origins = outline(store.items, mix['ids'], mix['excluded'])
    labels = {origin: label for label, origin in origins.items()}
    return {g: labels[tuple(pair)] for g, pair in previous.items() if tuple(pair) in labels}


def fallback_mix(store, row):
    """A deletion may select another row, but never authorizes a temporary override."""
    key = str(row['id'])
    scope = scope_for(store, row['id'])
    if not scope:
        return {}
    excluded, missing = _restore_scope(row, scope)
    picks = saved_picks(store, row, excluded)
    mix = dict(ids=[row['id']], excluded={key: excluded}, picks=picks)
    if missing:
        mix['missing_selected'] = {key: missing}
    return mix


def selection(store, ids, added, settings, *, switching=False, previous=None):
    """Stage exactly this primary plus the requested members, without publishing."""
    excluded = dict(store.mix.get('excluded', {}))
    restored = {}
    # Editing resident membership does not end an all-node override. Keep
    # the original subset separate until an explicit normal primary switch.
    solo = (previous or {}).get('solo_scope') if switching else scope_for(store, ids[0])
    for row in store.items:
        key = str(row['id'])
        scope = scope_for(store, row['id'])
        if row['id'] not in ids or not scope or (solo and row['id'] == ids[0]):
            continue
        excluded[key], restored[key] = _restore_scope(row, scope)
    mix = propose(store, ids, excluded, settings, primary=ids[0])
    if solo:
        mix['solo_scope'] = solo
    for key, missing in restored.items():
        # Retain temporarily missing exclusions too, even if every present node is checked.
        mix['excluded'][key] = excluded[key]
        if missing:
            mix.setdefault('missing_selected', {})[key] = missing
    # A one-row checkbox plan is still an explicit plan. Only restore single mode
    # if that was the starting point or the operator chose a new primary.
    single = switching or not store.mix or store.mix.get('resident_single', False)
    if added:
        mix['resident_added'] = list(added)
        if single:
            mix['resident_single'] = True
    return mix, single and len(ids) == 1 and not mix['excluded']

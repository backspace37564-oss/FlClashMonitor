"""Find SSH standby sessions in a staged layout. Never alias routes or probes."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Literal

import yaml

from .poolset import source_label
from .source_groups import UniqueLoader, _validate
from .sources import LIMIT
from .subscription_update import _AUTH


@dataclass(frozen=True, slots=True)
class Partner:
    other: str
    tag: str
    side: Literal['A', 'B']


_MAX_NAMES = 80000  # Same ceiling as UniqueLoader's YAML node budget.
_DIGEST = re.compile('[0-9a-f]{64}')
_INVALID = (ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RecursionError, yaml.YAMLError)


class _SessionLoader(UniqueLoader):
    """Keep JSON exponents numeric and reject nonfinite values during comparison."""


_SessionLoader.add_implicit_resolver(
    'tag:yaml.org,2002:float', re.compile(r'^[+-]?(?:NaN|Infinity|\d+(?:\.\d+)?[eE][+-]?\d+)$'),
    list('NI+-0123456789'))


def _name(value):
    return (type(value) is str and 0 < len(value) <= 1024 and bool(value.strip())
            and not re.search(r'[\x00-\x1f\ud800-\udfff]', value))


def _scope(item):
    """Only two different file providers can share a scope across physical IDs."""
    provider, root, profile = (item.get(k) for k in ('provider_key', 'cache_root', 'profile_id'))
    if (item.get('web') is False and type(profile) is int and 0 <= profile < 2**63
            and all(type(k) is str and _DIGEST.fullmatch(k) for k in (provider, root))):
        return root, profile
    return item['id']


def _catalog(items):
    if type(items) not in (list, tuple) or not 0 < len(items) <= 4096:
        raise ValueError
    index, families = {}, defaultdict(list)
    providers, ambiguous, numbers, blobs = set(), set(), set(), set()
    total = 0
    for item in items:
        if type(item) is not dict:
            raise ValueError
        key, number = item['id'], item.get('number')
        if (type(key) is not int or not 0 < key < 2**63 or key in index
                or 'web' in item and type(item['web']) is not bool):
            raise ValueError
        if 'number' in item:
            if type(number) is not int or not 0 < number < 2**63 or number in numbers:
                raise ValueError
            numbers.add(number)
        if 'blob' in item:
            blob = item['blob']
            if not _name(blob) or blob in blobs:
                raise ValueError
            blobs.add(blob)
        scope = _scope(item)
        if scope != key:
            identity = scope, item['provider_key']
            if identity in providers:
                ambiguous.add(scope)
            providers.add(identity)
        names = item.get('names', ())
        if type(names) not in (tuple, list):
            raise ValueError
        total += len(names)
        if total > _MAX_NAMES:
            raise ValueError
        count = item.get('count', len(names))
        if (type(count) is not int or count != len(names)
                or not names or not all(map(_name, names)) or len(set(names)) != count):
            ambiguous.add(scope)
            index[key] = item, set()
            continue
        index[key] = item, set(names)
        # Even an excluded third spelling or an unchecked duplicate is ambiguous.
        for name in names:
            base = name[:-2] if name.endswith(('-A', '-B')) else name
            if base.strip():
                families[scope, base].append((key, name))
    pairs = []
    for (scope, _), members in families.items():
        if scope in ambiguous or len(members) != 2:
            continue
        a, b = members
        if a[1].endswith('-B'):
            a, b = b, a
        if a[1].endswith('-B') or not b[1].endswith('-B'):
            continue
        if a[0] != b[0] and any('display_parent' in index[k][0] for k in (a[0], b[0])):
            continue
        pairs.append((a, b))
    return index, pairs


def _check_source(snapshot, item, *, mixed=False):
    # The composite target replaces the primary's count, revision and picks.
    fields = ('name', 'number', 'web', 'profile_id', 'cache_root', 'provider_key', 'display_parent', 'names')
    if not mixed:
        fields += ('count', 'blob')
    for field in fields:
        if field in snapshot and (type(snapshot[field]) is not type(item[field]) or snapshot[field] != item[field]):
            raise ValueError


def _layout(target, raw, physical, index):
    """Join the public layout to the catalog by physical ID, checking each packet."""
    if (type(target) is not dict or type(target.get('id')) is not int
            or type(physical) is not dict or not 0 < len(physical) <= _MAX_NAMES
            or not all(_name(ui) and type(key) is int for ui, key in physical.items())):
        raise ValueError
    primary, originals = index[target['id']]
    count = target.get('count', len(physical))
    if type(count) is not int or count != len(physical):
        raise ValueError
    mixed = type(raw) is list
    _check_source(target, primary, mixed=mixed)
    if '_area_replacement' in target:
        staged = target['_area_replacement']
        if not mixed or type(staged) is not dict or type(staged.get('id')) is not int:
            raise ValueError
        _check_source(staged, index[staged['id']][0])
    if not mixed:
        if physical.keys() != originals or set(physical.values()) != {target['id']}:
            raise ValueError
        return {(target['id'], name): name for name in originals}, {target['id']: raw}

    if not 0 < len(raw) <= len(index):
        raise ValueError
    selected, packets, seen = {}, {}, set()
    for packet in raw:
        if type(packet) not in (tuple, list) or len(packet) != 3:
            raise ValueError
        label, mapping, data = packet
        if type(mapping) is not dict or not 0 < len(mapping) <= len(physical) - len(seen):
            raise ValueError
        key = physical[next(iter(mapping))]
        item, names = index[key]
        if (key in packets or (not packets and key != target['id']) or type(label) is not str
                or not _name(item['name']) or label != source_label(item)):
            raise ValueError
        packets[key] = data
        for ui, original in mapping.items():
            token = key, original
            if (type(ui) is not str or ui in seen or physical[ui] != key
                    or type(original) is not str or original not in names or token in selected):
                raise ValueError
            seen.add(ui)
            selected[token] = ui
    if seen != physical.keys():
        raise ValueError
    return selected, packets


def _rows(data, names, wanted):
    # ReviewLoader preserves the spelling of credential scalars by turning them
    # into strings. Here a boolean or integer must never stand in for a string.
    if type(data) is not bytes or not 0 < len(data) <= LIMIT:
        return {}
    if b'ssh' not in data and b'\\' not in data and b'\0' not in data:
        return {}
    document = yaml.load(data, Loader=_SessionLoader)
    rows = document.get('proxies') if type(document) is dict else None
    if type(rows) is not list or len(rows) != len(names):
        return {}
    found, seen = {}, set()
    for row in rows:
        if type(row) is not dict or type(row.get('name')) is not str:
            return {}
        name = row['name']
        if name not in names or name in seen:
            return {}
        seen.add(name)
        if name in wanted:
            found[name] = row
    return found


def _options(row):
    if type(row) is not dict or row.get('type') != 'ssh':
        return
    server, port = row.get('server'), row.get('port')
    if (not _name(server) or re.search(r'[\s/@?#\\]', server)
            or type(port) is not int or not 1 <= port <= 65535):
        return
    if (any(type(row[k]) is not str for k in _AUTH if k in row)
            or not row.get('username', '').strip()
            or not (row.get('password', '').strip() or row.get('private-key', '').strip())):
        return
    pins = row.get('host-key')
    if type(pins) is str:
        pins = [pins]
    if type(pins) is not list or not pins or not all(_name(pin) and pin.strip() != '*' for pin in pins):
        return
    options = {k: v for k, v in row.items() if k != 'name'}
    _validate(options)
    options['host-key'] = sorted({pin.strip() for pin in pins})
    return options


def _tag(a, b, left, right):
    x, y = _options(left), _options(right)
    if not x or not y:
        return
    # JSON distinguishes nested true / 1 / 1.0. Compare only in memory.
    if json.dumps(x, sort_keys=True, allow_nan=False) != json.dumps(y, sort_keys=True, allow_nan=False):
        return
    public = (a, b, x['server'], x['port'], x['host-key'])
    return hashlib.sha256(json.dumps(public, separators=(',', ':')).encode()).hexdigest()


def current(core):
    """Catalog-only edits may revoke a loaded proof, never create one."""
    from .probe_copies import layout_token
    pairs = getattr(core, 'session_pairs', None)
    store = getattr(core, 'source_store', None)
    if not pairs or store is None:
        return pairs or {}
    items = store.items
    loaded = getattr(core, 'session_pair_rows', None)
    if items is loaded:
        return pairs
    try:
        pools = core.pools
        layout = pools.layouts.get(pools.bank)
        index, candidates = _catalog(items)
        blobs = {p['id']: p.get('blob') for p in loaded or ()}
        allowed = set(candidates)
        result = {}
        for name, proof in pairs.items():
            if proof.side != 'A':
                continue
            a = layout_token(core.source_ids, layout, name)
            b = layout_token(core.source_ids, layout, proof.other)
            if (a, b) not in allowed:
                continue
            if loaded is not None and any(blobs.get(k) != index[k][0].get('blob') for k, _ in (a, b)):
                continue
            result[name], result[proof.other] = proof, pairs[proof.other]
        return result
    except _INVALID:
        return {}


def discover(target, raw, physical, items) -> dict[str, Partner]:
    """Return reciprocal partners for checked UI names. Bad evidence is optional."""
    try:
        index, candidates = _catalog(items)
        selected, packets = _layout(target, raw, physical, index)
    except _INVALID:
        return {}
    pairs = [(a, b) for a, b in candidates if a in selected and b in selected]
    wanted, rows = defaultdict(set), {}
    for pair in pairs:
        for key, name in pair:
            wanted[key].add(name)
    # Bound the total decode work even if many distinct providers are checked.
    sizes = (len(packets[k]) for k in wanted if type(packets[k]) is bytes)
    if sum(size for size in sizes if size <= LIMIT) > 4 * LIMIT:
        return {}
    for key, names in wanted.items():
        try:
            rows[key] = _rows(packets[key], index[key][1], names)
        except _INVALID:
            rows[key] = {}
    result = {}
    for a, b in pairs:
        try:
            tag = _tag(a, b, rows[a[0]].get(a[1]), rows[b[0]].get(b[1]))
        except _INVALID:
            continue
        if tag:
            left, right = selected[a], selected[b]
            result[left] = Partner(right, tag, 'A')
            result[right] = Partner(left, tag, 'B')
    return result

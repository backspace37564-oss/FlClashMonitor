"""Verified source relationships. Routing tokens remain (physical source ID, original name)."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
import base64
import hashlib
import json

import yaml


class UniqueLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        # Stop aliases in the composer, before merge keys or recursive objects
        # can expand. A file-size limit alone does not bound a YAML graph.
        if self.check_event(yaml.events.AliasEvent):
            raise ValueError('不支持 YAML 别名，请提供展开后的节点配置。')
        self._count = getattr(self, '_count', 0) + 1
        self._depth = getattr(self, '_depth', 0) + 1
        if self._count > 80000 or self._depth > 32:
            raise ValueError('YAML 节点过多或嵌套过深。')
        try:
            return super().compose_node(parent, index)
        finally:
            self._depth -= 1

    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        keys = [k.value for k, _ in node.value]
        if len(keys) != len(set(keys)):
            raise ValueError
        return super().construct_mapping(node, deep)


def check_aliases(raw):
    if b'&' not in raw or b'*' not in raw:
        return
    from .sources import Problem
    try:
        for i, token in enumerate(yaml.scan(raw, Loader=yaml.SafeLoader)):
            if isinstance(token, yaml.tokens.AliasToken) or i > 320000:
                raise Problem('节点配置含 YAML 别名或结构过大，请改用展开后的节点列表。')
    except (yaml.YAMLError, UnicodeError, RecursionError, ValueError):
        if b'proxies' in raw:
            raise Problem('无法安全检查 YAML 节点配置。') from None


def _wg_key(text):
    try:
        decoded = base64.b64decode(text, validate=True)
        return len(decoded) == 32 and any(decoded)
    except (ValueError,TypeError):
        return False


def _validate(value, depth=0):
    # Reject YAML aliases with cycles, unusual scalars, or ambiguous key types.
    if depth > 16:
        raise ValueError
    if isinstance(value, dict):
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError
            _validate(child, depth+1)
    elif isinstance(value, list):
        for child in value:
            _validate(child, depth+1)
    elif type(value) not in (int, str, bool, float, type(None)):
        raise ValueError


class _WGIndex(dict):
    """Keep the WG-only mapping used by update review, plus coverage of the inspected names."""
    def __init__(self, nodes, names, ssh=()):
        super().__init__(nodes)
        self.names = frozenset(names)
        self.ssh = frozenset(ssh)


def wg_nodes(raw, names):
    """Require a real endpoint and both keys. Compare *every* option except the caption."""
    if not raw or not names:
        return {}
    # Distinguish a negative index from a failed parse. Quoted YAML can escape
    # letters in the protocol, so it must still go through the bounded loader.
    if b'wireguard' not in raw.lower() and b'\\' not in raw and b'\0' not in raw:
        return _WGIndex({}, names)
    try:
        obj = yaml.load(raw, Loader=UniqueLoader)
        rows = obj.get('proxies') if isinstance(obj, dict) else None
        if not isinstance(rows, list) or len(rows) != len(names):
            return {}
        found, seen, ssh = {}, set(), set()
        for row in rows:
            if (not isinstance(row, dict) or type(row.get('name')) is not str
                    or not row['name'].strip() or row['name'] in seen
                    or type(row.get('type')) is not str or not row['type'].strip()):
                return {}
            name = row['name']
            seen.add(name)
            if row['type'] == 'ssh':
                ssh.add(name)
                continue
            if row['type'] != 'wireguard':
                if row['type'].strip().lower() == 'wireguard':
                    return {}
                continue
            found[name] = None  # A protocol label alone is never proof of identity.
            if (type(row.get('port')) is not int or not 0 < row['port'] <= 65535
                    or not all(_wg_key(row.get(k)) for k in ('private-key','public-key'))
                    or any(type(row.get(k)) is not str or not row[k].strip()
                           for k in ('server','private-key','public-key'))):
                continue
            data = {k:v for k,v in row.items() if k != 'name'}
            _validate(data)
            encoded = json.dumps(data, sort_keys=True, allow_nan=False, separators=(',',':')).encode()
            found[name] = hashlib.sha256(encoded).digest()
        return _WGIndex(found, seen, ssh) if seen == set(names) else {}
    except (ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError, yaml.YAMLError):
        return {}


@dataclass
class SourceGroups:
    owners: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    hosted: set = field(default_factory=set)
    copies: dict = field(default_factory=dict)
    manual: dict = field(default_factory=dict)
    signatures: dict = field(default_factory=dict, repr=False)
    # Mixed sources share measurements only. No consumer of owners, aliases,
    # copies, members() or hidden() should ever see these links.
    probe_keys: dict = field(default_factory=dict, repr=False)

    def owner(self, source_id):
        return self.owners.get(source_id, source_id)

    def selected_owners(self, selected):
        """Count each visible source once. Never use this for physical routing IDs."""
        return {self.owner(key) for key in selected}

    def items(self, items):
        return [p for p in items if p['id'] not in self.owners]

    def children(self, items, parent):
        return [p for p in items if self.owners.get(p['id']) == parent and not p['web']]

    def members(self, token):
        return self.copies.get(self.aliases.get(token, token), (token,))

    def with_manual(self, items):
        # Keep explicit visual folders separate from ownership used by the
        # priority panel. Do not alias, hide, or re-authorize any member.
        if not any('display_parent' in p for p in items):
            return self
        parents = {p['id'] for p in items if not p.get('provider_key') and not p.get('display_parent')}
        manual = {p['id']:p['display_parent'] for p in items
                  if not p.get('web') and p.get('display_parent') in parents and p['id'] not in self.owners}
        return replace(self, owners={**self.owners, **manual}, manual=manual) if manual else self

    def hidden(self, selected, excluded, preferred=()):
        """Show the selected physical copy, preferring a current pick or old lock."""
        hidden = set()
        for tokens in self.copies.values():
            active = [t for t in tokens if t[0] in selected and t[1] not in excluded.get(str(t[0]), ())]
            keep = next((t for t in preferred if t in active), None)
            if keep is None:
                keep = active[0] if active else tokens[0]
            hidden.update(t for t in tokens if t != keep)
        return hidden


def _indexed_names(item, nodes):
    indexed = item.get('names')
    if (not isinstance(indexed, (list, tuple)) or not indexed
            or any(type(n) is not str or not n.strip() for n in indexed)):
        return None
    names = set(indexed)
    count = item.get('count', len(indexed))
    if (len(names) != len(indexed) or type(count) is not int or count != len(names)
            or not isinstance(nodes, dict) or not names.issuperset(nodes)
            or any(v is not None and type(v) not in (str, bytes) for v in nodes.values())
            or isinstance(nodes, _WGIndex) and nodes.names != names):
        return None
    return names


def group_sources(items, evidence):
    """Fold whole WG providers only. A mixed provider can prove individual tunnels."""
    result = SourceGroups()
    targets = defaultdict(list)
    ids, blobs, pure, verified = set(), set(), set(), set()
    incomplete = unverified_profile = False
    for item in items:
        key, blob = item.get('id'), item.get('blob')
        profile_id = item.get('profile_id', 0)
        if (type(key) is not int or key in ids or not isinstance(blob, str) or not blob or blob in blobs
                or type(profile_id) is not int or not 0 <= profile_id < 2**63):
            return SourceGroups()
        ids.add(key)
        blobs.add(blob)
        nodes = evidence.get(blob, {})
        names = _indexed_names(item, nodes)
        profile = not item.get('provider_key') and (item.get('web') or 'profile_id' in item)
        if not names:
            # An unindexed profile could be a second match. Never pick the first
            # readable subscription just because it was indexed sooner.
            if profile:
                incomplete = True
            continue
        # Only the parser can attest that every remaining row was SSH. A bare
        # digest map from an older caller does not prove coverage of a mixed file.
        if (isinstance(nodes, _WGIndex) and type(item.get('web')) is bool
                and all(type(v) is bytes and len(v) == 32 for v in nodes.values())):
            if nodes.keys() == names - nodes.ssh:
                verified.add(key)
        elif profile:
            unverified_profile = True
            if (not isinstance(nodes, _WGIndex) and set(nodes) != names
                    or any(not signature for signature in nodes.values())):
                incomplete = True
        if not nodes:
            continue
        result.signatures.update(((key, name), signature)
                                 for name, signature in nodes.items() if signature)
        if len(nodes) == len(names):
            pure.add(key)
            result.hosted.update((key, name) for name, signature in nodes.items() if signature)
        if not profile:
            continue
        for name, signature in nodes.items():
            if signature:
                targets[signature].append((item, name))
    if incomplete:
        return result
    for local in items:
        provider = local.get('provider_key')
        if local.get('web') or not isinstance(provider, str) or not provider.strip():
            continue
        nodes = evidence.get(local['blob'], {})
        key = local['id']
        if key not in pure and key not in verified:
            continue
        counts = Counter(nodes.values())
        pairs = {}
        for name, signature in nodes.items():
            matches = targets.get(signature, ())
            if not signature or counts[signature] != 1 or len(matches) != 1:
                continue
            profile, original = matches[0]
            owner = profile['id'], original
            root = local.get('cache_root')
            # Legacy pure pairs can both predate root IDs. A one-sided root
            # would let an unbound copy lend evidence through a verified pair.
            if root != profile.get('cache_root'):
                continue
            if key not in pure or profile['id'] not in pure:
                # Either side may have acquired SSH siblings first. Require
                # complete WG + SSH indexes and positive cache provenance.
                if (unverified_profile or key not in verified or profile['id'] not in verified
                        or not isinstance(root, str) or not root.strip()):
                    continue
                token = key, name
                result.probe_keys[owner] = result.probe_keys[token] = owner
                result.hosted.update((token, owner))
                continue
            pairs[key, name] = owner
        if len(pairs) != len(nodes) or len({t[0] for t in pairs.values()}) != 1:
            continue
        result.owners[key] = next(iter(pairs.values()))[0]
        result.aliases.update(pairs)
        result.hosted.update(pairs.values())
        for token, owner in pairs.items():
            result.copies.setdefault(owner, [owner]).append(token)
    return result


def presentation(store):
    """Verified IDs only. Routing and priority consumers must use this view."""
    return getattr(store, 'source_groups', None) or SourceGroups()


def cached(store):
    """Return only the evidence already computed for these exact catalog rows."""
    entry = getattr(store, '_groups_cache', None)
    return entry[1] if entry and entry[0] is store.items else None


def display(store):
    return presentation(store).with_manual(store.items)


def source_count(rows):
    """Use visible owners for display only. File providers have no subscription date."""
    local = sum(bool(p.get('provider_key')) for p in rows)
    subscriptions = len(rows) - local
    return ' · '.join(filter(None, (
        f'{subscriptions} 份订阅' if subscriptions else '',
        f'{local} 个本地来源' if local else '',
    ))) or '0 个来源'

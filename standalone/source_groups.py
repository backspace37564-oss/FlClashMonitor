"""Verified source relationships. Routing tokens remain (physical source ID, original name)."""
from collections import defaultdict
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


def wg_nodes(raw, names):
    """Require a real endpoint and both keys. Compare *every* option except the caption."""
    if b'wireguard' not in raw.lower():
        return {}
    try:
        obj = yaml.load(raw, Loader=UniqueLoader)
        rows = obj.get('proxies') if isinstance(obj, dict) else None
        if not isinstance(rows, list) or len(rows) != len(names):
            return {}
        found, seen = {}, set()
        for row in rows:
            if not isinstance(row, dict) or type(row.get('name')) is not str or row['name'] in seen:
                return {}
            name = row['name']
            seen.add(name)
            if row.get('type') != 'wireguard':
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
        return found if seen == set(names) else {}
    except (ValueError, TypeError, OverflowError, RecursionError, yaml.YAMLError):
        return {}


@dataclass
class SourceGroups:
    owners: dict = field(default_factory=dict)
    aliases: dict = field(default_factory=dict)
    hosted: set = field(default_factory=set)
    copies: dict = field(default_factory=dict)
    manual: dict = field(default_factory=dict)
    signatures: dict = field(default_factory=dict, repr=False)

    def owner(self, source_id):
        return self.owners.get(source_id, source_id)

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


def group_sources(items, evidence):
    """Only fold complete local file providers into one unambiguous saved profile."""
    result = SourceGroups()
    targets = defaultdict(list)
    incomplete = False
    for item in items:
        nodes = evidence.get(item['blob'], {})
        names = set(item.get('names', ()))
        profile = not item.get('provider_key') and (item.get('web') or 'profile_id' in item)
        if profile and (not names or not names.issuperset(nodes)):
            # An unindexed profile could be a second match. Never pick the first
            # readable subscription just because it was indexed sooner.
            incomplete = True
        if not nodes or not names.issuperset(nodes):
            continue
        result.signatures.update(((item['id'], name), signature)
                                 for name, signature in nodes.items() if signature)
        if len(nodes) == len(names):
            result.hosted.update((item['id'],name) for name in nodes)
        if not profile:
            continue
        for name, signature in nodes.items():
            if signature:
                targets[signature].append((item, name))
    for local in items:
        if local.get('web') or not local.get('provider_key'):
            continue
        nodes = evidence.get(local['blob'], {})
        key = local['id']
        result.hosted.update((key, n) for n in nodes)
        if (incomplete or not nodes or not all(nodes.values()) or set(nodes) != set(local.get('names', ()))
                or len(set(nodes.values())) != len(nodes)):
            continue
        pairs = {}
        for name, signature in nodes.items():
            matches = targets[signature]
            if len(matches) != 1:
                break
            profile, original = matches[0]
            if (profile.get('cache_root') and local.get('cache_root')
                    and profile['cache_root'] != local['cache_root']):
                break
            pairs[key, name] = (profile['id'], original)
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


def display(store):
    return presentation(store).with_manual(store.items)

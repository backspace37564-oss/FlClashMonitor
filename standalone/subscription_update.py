"""One reviewed update. Neither a URL nor a cleartext payload is passed to Tk."""
from dataclasses import dataclass, replace
import hashlib
import json
import time

import yaml

from .source_groups import UniqueLoader, _validate
from .sources import LIMIT, Problem, seal


_AUTH = ('username', 'password', 'private-key', 'private-key-passphrase', 'passphrase')


def _is_ssh(row):
    kind = row.get('type') if isinstance(row, dict) else None
    return isinstance(kind, str) and kind.strip().lower() == 'ssh'


class _ReviewLoader(UniqueLoader):
    def construct_mapping(self, node, deep=False):
        row = super().construct_mapping(node, deep)
        # YAML 1.1 would otherwise collapse different passwords such as yes/on
        # or 0123/83. Keep the spelling of credential scalars, including in JSON.
        if _is_ssh(row):
            for key, value in node.value:
                if key.value in _AUTH and isinstance(value, yaml.ScalarNode) and row[key.value] is not None:
                    row[key.value] = value.value
        return row


def _ssh_nodes(raw, names):
    """Transient per-name data for a single comparison. Never use as grouping evidence."""
    if len(raw) > LIMIT:
        raise ValueError
    # Leave opaque link lists alone. Quoted YAML/JSON can escape ASCII letters
    # in either "proxies" or "ssh", or continue a quoted word on the next line.
    text = raw.lower().replace(b'\0', b'')
    if (b'proxies' not in text or (b'ssh' not in text and b'host-key' not in text)) and not any(
            escape in text for escape in (b'\\x', b'\\u00', b'\\\n', b'\\\r')):
        return {}
    obj = yaml.load(raw, Loader=_ReviewLoader)
    rows = obj.get('proxies') if isinstance(obj, dict) else None
    if not isinstance(rows, list):
        return {}
    found, seen = {}, set()
    for row in rows:
        if not _is_ssh(row):
            continue
        name = row.get('name')
        if type(name) is not str or name in found:
            raise ValueError
        data = {k: v for k, v in row.items() if k != 'name'}
        _validate(data)
        pins = data.get('host-key')
        if pins is None:
            pins = []
        if isinstance(pins, str):
            pins = [pins]
        if not isinstance(pins, list) or any(type(pin) is not str for pin in pins):
            raise ValueError
        # Only the accepted host keys are unordered. Other lists may encode priority.
        data['host-key'] = sorted({pin.strip() for pin in pins if pin.strip()})
        found[name] = data
    if found:
        for row in rows:
            if not isinstance(row, dict) or type(row.get('name')) is not str or row['name'] in seen:
                raise ValueError
            seen.add(row['name'])
        if names and seen != set(names):
            raise ValueError
    return found


def ssh_changes(original, raw, before, after):
    """Count changed sessions, including a same-name switch to or from SSH."""
    changed = keys = missing = switches = endpoints = auth = 0
    try:
        if original != raw:
            old, new = _ssh_nodes(original, before), _ssh_nodes(raw, after)
            if not before and old.keys() != new.keys():
                raise Problem('请先刷新原订阅的节点列表，再预检 SSH 变更。')
            for name in set(before or old) & set(after) & (old.keys() | new.keys()):
                left, right = old.get(name), new.get(name)
                if left is None or right is None:
                    switches += 1
                else:
                    # Compare every option, preserving scalar types and nested list order.
                    if json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
                            right, sort_keys=True, allow_nan=False):
                        continue
                    keys += left['host-key'] != right['host-key']
                    endpoints += any(left.get(k) != right.get(k) for k in ('server', 'port'))
                    auth += any(left.get(k) != right.get(k) for k in _AUTH)
                changed += 1
                missing += right is not None and not right['host-key']
    except (ValueError, TypeError, LookupError, AttributeError, OverflowError, RecursionError, yaml.YAMLError):
        raise Problem('无法安全核对 SSH 节点或主机密钥，请检查订阅配置和节点列表。') from None
    return dict(changed_ssh=changed, changed_host_keys=keys, missing_host_keys=missing,
                switched_ssh=switches, changed_ssh_endpoints=endpoints, changed_ssh_auth=auth)


@dataclass(frozen=True, repr=False)
class Review:
    source_id: int
    revision: bytes
    blob: str
    before: int
    after: int
    added: int
    removed: int
    changed_wg: int
    rollback: bool
    expires: float
    payload: bytes
    changed_ssh: int = 0
    changed_host_keys: int = 0
    missing_host_keys: int = 0
    switched_ssh: int = 0
    changed_ssh_endpoints: int = 0
    changed_ssh_auth: int = 0

    @property
    def requires_confirmation(self):
        return bool(self.rollback or self.removed or self.changed_wg or self.changed_ssh)

    def _counts(self):
        return [self.before, self.after, self.added, self.removed, self.changed_wg,
                self.changed_ssh, self.changed_host_keys, self.missing_host_keys,
                self.switched_ssh, self.changed_ssh_endpoints, self.changed_ssh_auth]

    def describe(self, item):
        action = '回退' if self.rollback else '更新'
        text = (f"#{item['number']}「{item['name']}」{action}后从 {self.before} 个节点变为 {self.after} 个。"
                f"\n新增 {self.added} 个，移除 {self.removed} 个。")
        if self.changed_wg:
            text += f'\n另有 {self.changed_wg} 个同名 WireGuard 节点的配置发生变化。'
        if self.changed_ssh:
            text += f'\n有 {self.changed_ssh} 个同名节点的 SSH 配置或协议发生变化。'
            if self.switched_ssh:
                text += f'\n警告！{self.switched_ssh} 个节点切换了协议，请重新核对主机身份。'
            if self.changed_ssh_endpoints or self.changed_ssh_auth:
                text += (f'\n服务器或端口变更 {self.changed_ssh_endpoints} 个，'
                         f'认证信息变更 {self.changed_ssh_auth} 个。')
            if self.changed_host_keys:
                text += f'\n警告！{self.changed_host_keys} 个节点的 SSH 主机密钥已变化，请独立核实主机身份。'
            if self.missing_host_keys:
                text += f'\n警告！{self.missing_host_keys} 个节点缺少固定主机密钥，无法按密钥核验主机身份。'
        return text + '\n\n将保留更新前的加密副本，可在「更多」中回退一次。继续吗？'

    def unpack(self, store, old, *, names=None, original=None):
        if (self.source_id != old['id'] or self.blob != old['blob'] or self.revision != store.revision
                or time.monotonic() >= self.expires or old not in store.items):
            raise Problem('预检已过期或订阅发生变化，请重新核对。')
        store._unchanged()
        try:
            meta, raw = seal(self.payload, decrypt=True).split(b'\0', 1)
            identity, blob, revision, rollback, header, expected, counts, expires, baseline = json.loads(meta)
        except (ValueError, TypeError, RecursionError):
            raise Problem('预检数据无效或版本过旧，请重新预检。') from None
        if (identity, blob, revision, rollback, expires) != (
                self.source_id, self.blob, self.revision.hex(), self.rollback, self.expires):
            raise Problem('预检与订阅不符，请重新核对。')
        if (counts != self._counts() or (names is not None and list(names) != expected)):
            raise Problem('预检后节点列表或变更数量已变化，请重新确认。')
        # The backend can finish a byte-identical update after unpacking. Legacy
        # catalogs lack a blob digest, so also check their baseline on that path.
        if original is None and not old.get('blob_sha256'):
            original = store.read(old)[1]
        if original is not None:
            if baseline != hashlib.sha256(original).hexdigest():
                raise Problem('预检后原订阅已变化，请重新核对。')
            changes = ssh_changes(original, raw, old.get('names'), expected)
            if any(getattr(self, key) != value for key, value in changes.items()):
                raise Problem('SSH 变更与预检不符，请重新确认。')
        return raw, header


def review(store, old, names, raw, header, before_wg, after_wg, rollback, *, original=None):
    if original is None:
        original = store.read(old)[1]
    before, after = set(old['names']), set(names)
    changed = sum(before_wg.get(n) != after_wg.get(n) for n in before & after)
    changes = ssh_changes(original, raw, before, after)
    result = Review(old['id'], store.revision, old['blob'], len(before), len(after),
                    len(after-before), len(before-after), changed, rollback,
                    time.monotonic()+300, b'', **changes)
    meta = json.dumps([result.source_id, result.blob, result.revision.hex(), rollback,
                       header, names, result._counts(), result.expires,
                       hashlib.sha256(original).hexdigest()]).encode()
    return replace(result, payload=seal(meta+b'\0'+raw))

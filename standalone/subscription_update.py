"""One reviewed update. Neither a URL nor a cleartext payload is passed to Tk."""
from dataclasses import dataclass
import json
import time

from .sources import Problem, seal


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

    def describe(self, item):
        action = '回退' if self.rollback else '更新'
        text = (f"#{item['number']}「{item['name']}」{action}后从 {self.before} 个节点变为 {self.after} 个。"
                f"\n新增 {self.added} 个，移除 {self.removed} 个。")
        if self.changed_wg:
            text += f'\n另有 {self.changed_wg} 个同名 WireGuard 节点的配置发生变化。'
        return text + '\n\n将保留更新前的加密副本，可在「更多」中回退一次。继续吗？'

    def unpack(self, store, old, *, names=None):
        if (self.source_id != old['id'] or self.blob != old['blob'] or self.revision != store.revision
                or time.monotonic() >= self.expires or old not in store.items):
            raise Problem('预检已过期或订阅发生变化，请重新核对。')
        store._unchanged()
        meta, raw = seal(self.payload, decrypt=True).split(b'\0', 1)
        identity, blob, revision, rollback, header, expected, counts = json.loads(meta)
        if (identity,blob,revision,rollback) != (self.source_id,self.blob,self.revision.hex(),self.rollback):
            raise Problem('预检与订阅不符，请重新核对。')
        if (counts != [self.before,self.after,self.added,self.removed,self.changed_wg]
                or (names is not None and list(names) != expected)):
            raise Problem('预检后节点列表或变更数量已变化，请重新确认。')
        return raw, header


def review(store, old, names, raw, header, before_wg, after_wg, rollback):
    before, after = set(old['names']), set(names)
    changed = sum(before_wg.get(n) != after_wg.get(n) for n in before & after)
    counts = [len(before),len(after),len(after-before),len(before-after),changed]
    meta = json.dumps([old['id'],old['blob'],store.revision.hex(),rollback,header,names,counts]).encode()
    return Review(old['id'], store.revision, old['blob'], *counts, rollback,
                  time.monotonic()+300, seal(meta+b'\0'+raw))

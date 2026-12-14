"""Classify a single local controller snapshot. Drop raw addresses, names and IDs here."""
import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from app_connections import client_kind, eligible, process_path
from app_rules import CHANNELS, PREFIX, AppRuleError, exe_name
from monitor import NON_NODE_TYPES

SLOTS = {**CHANNELS, "google": "Google", "codex": "Codex", "muse": "Muse"}
_LABEL = {
    "match": "按设置", "old": "切换前保留", "priority": "保留规则", "dedicated": "专用端口",
    "follow": "原规则", "other": "与设置不同", "unknown": "无法核实", "nested": "多组嵌套",
}
_PRIORITY = ("other", "old", "match", "priority", "follow", "dedicated", "nested", "unknown")
_DEDICATED = {17890: "antigravity", 17891: "codex", 17892: "claude", 17893: "muse"}


@dataclass(frozen=True)
class Flow:
    reason: str
    channel: str
    leaf: bytes
    count: int
    fresh: int


@dataclass(frozen=True)
class Reading:
    flows: tuple[Flow, ...]
    retained: tuple[int, ...] | None
    multiple_paths: bool
    incomplete: bool
    observed: float

    @property
    def total(self):
        return sum(row.count for row in self.flows)

    @property
    def fresh(self):
        return sum(row.fresh for row in self.flows)

    @property
    def fresh_mismatch(self):
        return sum(row.fresh for row in self.flows if row.reason == "other")

    def count(self, reason):
        return sum(row.count for row in self.flows if row.reason == reason)


def saved_rule(state, name):
    if state and state.installed and state.saved:
        return next((r for r in state.saved.rules if r.name.lower() == name.lower()), None)
    return None


def _node_key(name):
    return hashlib.sha256(name.encode("utf-8", "replace")).digest()


def _new(item, started, now):
    value = item.get("start")
    if not isinstance(value, str) or len(value) > 48:
        return False
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return bool(dt.tzinfo and started < dt.timestamp() <= now)
    except (ValueError, OverflowError, OSError):
        return False


class _PresentRules:
    """Use the subscription's actual targets. The saved selection alone is not evidence."""
    def __init__(self, state, name, bindings):
        self.rule = saved_rule(state, name)
        self.targets = {slot: state.destination(slot) if state.installed else bindings.get(slot)
                        for slot in CHANNELS if slot != "direct"}
        self.targets["direct"] = "DIRECT"
        self.groups = {value for value in self.targets.values() if value and value != "DIRECT"}
        self.rules = {}
        for kind, payload, dest in state.expected:
            # Match the first occurrence, as the core does for ordered rules.
            self.rules.setdefault((kind, payload), dest)
        self.selected = None
        if self.rule:
            self.selected = next((key for key, first, slot in state.saved.groups()
                                  if first == self.rule.first and slot == self.rule.channel), None)

    def classify(self, item, meta, old):
        chain = item.get("chains")
        if (not isinstance(chain, list) or not 1 <= len(chain) <= 32
                or any(not isinstance(n, str) or not n.strip() or len(n) > 512 for n in chain)
                or len(set(chain)) != len(chain)):
            return ("old" if old else "unknown"), "", b""
        outer = chain[-1]
        choices = [slot for slot, target in self.targets.items() if target == outer]
        key = item.get("rule")
        payload = item.get("rulePayload")
        kind = key.replace("-", "").lower() if isinstance(key, str) else ""
        if kind == "ipcidr6":
            kind = "ipcidr"
        if not isinstance(payload, str):
            payload = None
        selected = kind == "ruleset" and self.selected and payload == self.selected
        if selected and self.rule.channel in choices:
            slot = self.rule.channel
        elif outer == "DIRECT":
            slot = "direct"
        else:
            slot = choices[0] if len(choices) == 1 else ""
        if len(chain) == 1 and outer in self.groups:
            return ("old" if old else "unknown"), "", b""
        if self.groups.intersection(chain[:-1]) or outer == "DIRECT" and len(chain) != 1:
            return ("old" if old else "nested"), "", b""
        # A node name must be matched to the already visible node list at render time.
        # String content from the connection endpoint is never rendered or queued.
        leaf = b"direct" if chain[0] == "DIRECT" else (_node_key(chain[0]) if len(chain) > 1 else b"")
        if old:
            return "old", slot, leaf
        inbound = client_kind(meta)
        if inbound == "dedicated":
            known = (_DEDICATED[int(meta["inboundPort"])] == meta.get("inboundName")
                     and meta.get("type") in ("HTTP", "HTTPS"))
            return ("dedicated" if known else "unknown"), slot if known else "", leaf if known else b""
        if inbound != "default" or not slot or not kind or payload is None:
            return "unknown", "", b""
        expected = self.rules.get((kind, payload))
        if selected and expected == outer:
            return "match", slot, leaf
        if expected == outer and kind != "ruleset" and (outer == "DIRECT" or not self.rule or not self.rule.first):
            return "priority", slot, leaf
        if kind == "ruleset" and payload.startswith(PREFIX) and expected is None:
            return "unknown", slot, leaf
        if not self.rule and expected is None:
            return "follow", slot, leaf
        if self.rule and slot != self.rule.channel:
            return "other", slot, leaf
        # Same destination without the expected rule does not confirm the assignment.
        return "unknown", slot, leaf


def summarize(entries, state, name, bindings, previous, *, started, now):
    """An immutable, bounded aggregate. Never create or broaden a disconnection offer."""
    name = exe_name(name)
    if not isinstance(entries, list) or len(entries) > 4096:
        raise AppRuleError("连接列表不完整，未作判断。请稍后再试。")
    seen = set()
    paths = set()
    records = []
    incomplete = False
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("metadata"), dict):
            incomplete = True
            continue
        cid = item.get("id")
        if isinstance(cid, str) and cid:
            if cid in seen:
                raise AppRuleError("连接编号重复，无法核验。请重新读取。")
            seen.add(cid)
        meta = item["metadata"]
        process = meta.get("process")
        if not isinstance(process, str) or process.lower() != name.lower():
            continue
        path = process_path(meta, name)
        if path:
            paths.add(path)
        records.append((item, meta, path))
    old = {}
    retained = None
    if previous and previous.name.lower() == name.lower() and previous.valid(state):
        alive = eligible(entries, state, name, previous.first)
        old = {key[0]: i for i, key in enumerate(previous.identities) if key in alive}
        retained = tuple(old.values())
    policy = _PresentRules(state, name, bindings)
    total, fresh = Counter(), Counter()
    for item, meta, path in records:
        cid = item.get("id")
        is_old = isinstance(cid, str) and cid in old
        if (not isinstance(cid, str) or not cid or (meta.get("processPath") and not path)
                or meta.get("network") not in ("udp", "tcp")):
            group = "unknown", "", b""
        else:
            group = policy.classify(item, meta, is_old)
        total[group] += 1
        if not is_old and _new(item, started, now):
            fresh[group] += 1
    rows = [Flow(*key, count, fresh[key]) for key, count in total.items()]
    rows.sort(key=lambda r: (_PRIORITY.index(r.reason), -r.count, r.channel, r.leaf))
    return Reading(tuple(rows), retained, len(paths) > 1, incomplete, now)


def _visible_nodes(proxies, wanted, secret):
    """Resolve only known local display names. Do not render endpoint-like node labels."""
    result = {}
    if not wanted or not secret:
        return result
    for name, data in proxies.items():
        if not isinstance(name, str) or not 1 <= len(name) <= 56:
            continue
        key = _node_key(name)
        if key not in wanted:
            continue
        if (not isinstance(data, dict) or "all" in data or not isinstance(data.get("type"), str) or not data["type"]
                or data["type"].lower() in NON_NODE_TYPES or (secret and secret in name)
                or re.search(r"[:/\\@?&=]|\d+\.\d+\.\d+\.\d+|\.[a-zA-Z]{2,}\b|[a-zA-Z0-9_-]{26}", name)
                or any(unicodedata.category(ch).startswith("C") for ch in name)):
            continue
        result[key] = name
        if len(result) == len(wanted):
            break
    return result


def describe(reading, proxies, secret=None):
    """Short Chinese lines for the selected app only. Keep the worst cases visible."""
    if not reading.total:
        if reading.incomplete:
            return "部分记录不完整，无法确认此应用的连接。"
        return "暂未看到可归属的连接。请在应用里打开新页面或发起新请求。"
    rows = reading.flows
    wanted = {r.leaf for r in rows[:4] if r.leaf not in (b"", b"direct")}
    nodes = _visible_nodes(proxies, wanted, secret)
    lines = []
    for row in rows[:4]:
        target = SLOTS.get(row.channel, "")
        leaf = nodes.get(row.leaf)
        if row.leaf == b"direct" and row.channel != "direct":
            leaf = "实际直连"
        line = _LABEL[row.reason]
        if target:
            line += " · " + target
        if leaf:
            line += " → " + leaf
        lines.append(f"{line}  {row.count} 条")
    if len(rows) > 4:
        lines.append(f"另有 {sum(row.count for row in rows[4:])} 条，未逐项列出。")
    if reading.fresh_mismatch:
        lines.append(f"本轮有 {reading.fresh_mismatch} 条新连接与保存的通道不同，建议先检查分流。")
    elif reading.count("other"):
        lines.append("可能有旧连接。请在应用内新建连接再核对。")
    elif reading.count("nested") or reading.count("unknown") or reading.incomplete:
        lines.append("部分记录无法核实，请核对分流规则和实际入口。")
    elif reading.count("old"):
        lines.append("切换不影响已建立的会话。需要时可在应用内重连。")
    elif reading.count("priority") or reading.count("dedicated"):
        lines.append("保留规则和专用端口可以与应用通道不同。")
    if reading.multiple_paths:
        lines.append("发现不同目录的同名程序，以上为合计。")
    return "\n".join(lines)

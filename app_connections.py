"""Short-lived, exact per-process connection evidence. No global disconnect."""
import hashlib
import ntpath
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from app_rules import PREFIX, AppRuleError, exe_name

MAX_AGE = 120
MAX_CLOSE = 64


@dataclass(frozen=True)
class OldConnections:
    name: str
    identities: tuple
    captured: float
    controller: str
    committed: bytes
    first: bool
    scope: bytes

    def remaining(self):
        return self.captured + MAX_AGE - time.monotonic()

    def valid(self, state):
        return (0 <= time.monotonic() - self.captured < MAX_AGE and state.installed
                and self.controller == state.controller and self.scope == _scope(state)
                and bool(self.identities)
                and len(self.identities) <= MAX_CLOSE and self.committed == _stamp(state.saved))


def _scope(state):
    fields = (state.profile, state.stamp, state.script, state.expected, state.process_mode)
    return hashlib.sha256(repr(fields).encode("utf8", "replace")).digest()


def _stamp(registry):
    return hashlib.sha256(registry.pack()).digest()


def one_change(previous, target):
    before = {r.name.lower(): r for r in previous.rules}
    after = {r.name.lower(): r for r in target.rules}
    changed = [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
    if not changed:
        return None
    if len(changed) > 1:
        raise AppRuleError("一次只能修改一个应用。")
    key = changed[0]
    return (after.get(key) or before[key]).name, bool(key in after and after[key].first)


def client_kind(meta):
    """Limit ordinary connections to the core's default, identifiable listeners."""
    inbound, kind = meta.get("inboundName"), meta.get("type")
    port = meta.get("inboundPort")
    if not isinstance(port, (str, int)) or not str(port).isascii() or not str(port).isdecimal() or len(str(port)) > 5:
        return ""
    port = int(port)
    if port in (17890, 17891, 17892, 17893):
        return "dedicated"
    if kind == "Tun" and inbound in ("DEFAULT-TUN", "") and port <= 65535:
        return "default"
    if (kind in ("HTTP", "HTTPS", "Socks4", "Socks5") and 0 < port <= 65535
            and inbound in ("DEFAULT-MIXED", "DEFAULT-HTTP", "DEFAULT-SOCKS")):
        return "default"
    return ""


def process_path(meta, name):
    """No path is kept in the UI or returned to the app after sampling."""
    path = meta.get("processPath")
    if not isinstance(path, str) or not path or not ntpath.isabs(path) or "\x00" in path:
        return None
    if ntpath.basename(path).lower() != name.lower():
        return None
    return ntpath.normcase(ntpath.normpath(path))


def _identity(item, name, protected):
    meta = item.get("metadata")
    if not isinstance(meta, dict):
        return None
    process = meta.get("process")
    path = process_path(meta, name)
    if (not isinstance(process, str) or process.lower() != name.lower() or not path
            or client_kind(meta) != "default" or meta.get("network") not in ("tcp", "udp")):
        return None
    rule, payload = item.get("rule"), item.get("rulePayload")
    if not isinstance(rule, str) or not rule.strip() or not isinstance(payload, str):
        return None
    key = (rule.lower().replace("-", ""), payload)
    if (key in protected or key[0] in ("ipcidr", "ipcidr6") and payload in ("127.0.0.0/8", "::1/128")
            or key[0] == "ruleset" and payload.startswith(PREFIX) and key not in protected.available):
        return None
    cid, start = item.get("id"), item.get("start")
    if not isinstance(cid, str) or not isinstance(start, str):
        return None
    try:
        parsed = uuid.UUID(cid)
        if parsed.version != 4 or str(parsed) != cid or datetime.fromisoformat(start.replace("Z", "+00:00")).tzinfo is None:
            return None
    except ValueError:
        return None
    # Retain neither executable paths nor addresses. A reused ID is not enough.
    facts = (start, path, rule, payload, item.get("chains"),
             *(meta.get(k) for k in ("network", "type", "inboundName", "inboundPort", "sourcePort",
                                      "sourceIP", "destinationIP", "destinationPort", "host")))
    return cid, hashlib.sha256(repr(facts).encode("utf8", "replace")).digest()


class _Protected(set):
    def __init__(self, state, first):
        super().__init__((kind, payload) for kind, payload, dest in state.expected
                         if kind != "ruleset" and (dest == "DIRECT" or not first))
        self.available = {(kind, payload) for kind, payload, _ in state.expected if kind == "ruleset"}


def eligible(entries, state, name, first):
    """Intersect by exact identity. Never offer disconnection across different installations."""
    if not isinstance(entries, list):
        raise AppRuleError("无法核对连接，已停止断开操作。")
    protected = _Protected(state, first)
    unique = set()
    valid = set()
    paths = set()
    for item in entries:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if item["id"] in unique:
            raise AppRuleError("连接编号重复，已停止断开操作。")
        unique.add(item["id"])
        meta = item.get("metadata")
        if (isinstance(meta, dict) and isinstance(meta.get("process"), str)
                and meta["process"].lower() == name.lower()):
            path = process_path(meta, name)
            if path:
                paths.add(path)
        identity = _identity(item, name, protected)
        if identity:
            valid.add(identity)
    return valid if len(paths) <= 1 else set()


def matching(api, state, name, first):
    return eligible(api.connection_snapshot(), state, name, first)


def capture(api, state, target, change):
    """Best-effort, before the first write. Never make switching depend on tracking."""
    if not change or not hasattr(api, "connection_snapshot"):
        return None
    name, first = change
    then = time.monotonic()
    try:
        identities = matching(api, state, exe_name(name), first)
    except (ValueError, OSError, KeyError, TypeError, RecursionError, OverflowError):
        return None
    if not identities or len(identities) > MAX_CLOSE:
        return None
    return OldConnections(name, tuple(sorted(identities)), then, state.controller, _stamp(target), first, _scope(state))

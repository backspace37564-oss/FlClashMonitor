"""Read-only Classic inventory and confirmed, file-only subscription mounts."""

from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import dataclass, field, replace
import errno
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import quote

import requests
import yaml

import flclash_runtime
from app_rules import FileBatch, safe_file
from file_ops import file_revision, retry_if_busy, unlink_verified
from monitor import (Controller, ControllerHTTPError, NON_NODE_TYPES, ProbeUnavailable,
                     controller_backoff, local_controller_port, parse_yaml_controller, valid_snapshot_name)


LIMIT = 16 * 1024 * 1024
START = "/* MONITOR_MULTISUB */"
END = "/* MONITOR_MULTISUB_END */"
DIRECTORY = "monitor_providers"
_NON_NODES = {
    "select", "selector", "url-test", "urltest", "fallback", "load-balance", "loadbalance",
    "relay", "direct", "reject", "reject-drop", "rejectdrop", "pass", "compatible", "dns",
    "global", "script", "provider", "proxy-provider", "group",
}
_NON_FILE_NODES = _NON_NODES | NON_NODE_TYPES | {"smart"}
_CONFIG_KEYS = {
    "rules", "proxy-groups", "listeners", "tun", "external-controller", "secret", "script",
    "sub-rules", "proxy-providers", "rule-providers", "dns", "hosts", "proxies",
}
_RESERVED = {"__proto__", "constructor", "prototype", "DIRECT", "GLOBAL", "REJECT", "PASS",
             "REJECT-DROP", "COMPATIBLE", "default"}


@dataclass(frozen=True)
class MultiSubPlan:
    extra_profile_ids: tuple[int, ...]
    keep_private: bool = True
    flatten_private: bool = True
    action_title: str = "应用多订阅到 FlClash"
    confirm_note: str = field(default="", repr=False)
    revision: tuple = field(default=(), repr=False)
    resident: object = field(default=None, repr=False)


@dataclass(frozen=True)
class ClassicProfile:
    identity: int
    name: str
    node_count: int
    available: bool
    digest: bytes = field(repr=False)
    nodes_digest: str = field(default="", repr=False, compare=False)


@dataclass(frozen=True)
class ClassicMultiSubState:
    current_profile_id: int
    profiles: tuple[ClassicProfile, ...]
    extra_profile_ids: tuple[int, ...] = ()
    keep_private: bool = True
    flatten_private: bool = False
    private_providers: dict = field(default_factory=dict, repr=False)
    direct_rules: tuple[str, ...] = field(default=(), repr=False)
    managed: bool = False
    script_revision: bytes = field(default=b"", repr=False)
    resident: object = field(default=None, repr=False)

    @property
    def current(self):
        return next(p for p in self.profiles if p.identity == self.current_profile_id)

    @property
    def private_count(self):
        return len(self.private_providers)

    def selected_profiles(self, ids):
        options = {p.identity: p for p in self.profiles if p.identity != self.current_profile_id}
        if (not self.current.available or any(not _valid_id(i) or i not in options for i in ids)
                or len(set(ids)) != len(ids) or any(not options[i].node_count for i in ids)):
            raise ValueError("订阅不可用、重复或没有可挂载的节点，请刷新后重新选择。")
        return tuple(options[i] for i in ids)

    def make_plan(self, extra_profile_ids, keep_private=True, flatten_private=True, *, resident_ids=None):
        if type(keep_private) is not bool or type(flatten_private) is not bool:
            raise ValueError("请重新确认自建节点选项。")
        ids = tuple(extra_profile_ids)
        change = None
        if resident_ids is not None:
            from resident_sources import make_change
            change = make_change(self, ids, tuple(resident_ids))
            ids = change.extras(self.current_profile_id, ids)
        extras = self.selected_profiles(ids)
        main = self.current
        def describe(p):
            effect = ""
            if change and p.identity in change.pins:
                effect = "，取消常驻后本配置仍保留" if p.identity in change.local else "，取消常驻后本配置移除"
            elif change and p.identity in change.catalog.pins:
                effect = "，本次取消常驻后仍在本配置使用"
            return f"{p.name}（{p.node_count} 个节点{effect}）"

        names = "、".join(map(describe, extras))
        private = "未检测到旧版自建节点菜单。"
        if self.private_count:
            if not keep_private:
                private = f"从本配置排除 {self.private_count} 个自建来源及其直连规则，移除原有子菜单。保留原文件。"
            elif flatten_private:
                private = f"保留 {self.private_count} 个自建来源，节点直接加入策略组，移除原有子菜单。"
            else:
                private = f"保留 {self.private_count} 个自建来源及原菜单。"
        note = (f"主配置为 {main.name}（{main.node_count} 个节点）。\n"
                f"附加订阅为 {names or '无'}。只挂载本地缓存的节点，不导入附加订阅的规则和脚本。\n"
                f"{private}\n原覆写备份会保留，可随时点「还原原覆写」恢复。")
        if change:
            note += "\n\n" + change.note
        return MultiSubPlan(ids, keep_private, flatten_private, confirm_note=note,
                            revision=(main, extras, self.script_revision), resident=change)


def _valid_id(value):
    return type(value) is int and 0 <= value < 2**63


def _path(root, relative):
    """Check each Windows path component, including junctions and missing leaves."""
    root = Path(root).absolute()
    if (root.anchor.startswith("\\\\") or not isinstance(relative, str)
            or re.search(r'[\\:*?"<>|\x00-\x1f]', relative)
            or any(not p or p.endswith((" ", ".")) or Path(p).is_reserved()
                   for p in relative.split("/"))):
        raise ValueError("订阅文件路径不安全。")
    try:
        return safe_file(Path(root.anchor), (root / relative).relative_to(root.anchor))
    except ValueError:
        raise ValueError("订阅目录存在链接或路径异常，已停止操作。") from None


def _read(path):
    # The local importer checks regular files, hard links, size and the opened
    # file's identity, then compares the on-disk stamp again after reading.
    from standalone.sources import _plain_stat, _read_checked
    return _read_checked(path, _plain_stat(path), limit=LIMIT)


def read_script(root, script_id):
    if not _valid_id(script_id):
        raise ValueError("覆写脚本编号无效。")
    raw = _read(_path(root, f"scripts/{script_id}.js"))
    return raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def _config(raw):
    from standalone.source_groups import check_aliases
    from standalone.sources import Problem
    if not isinstance(raw, bytes) or len(raw) > LIMIT:
        raise ValueError("订阅文件格式异常或超过 16 MiB。")
    try:
        # Bound YAML expansion before even a discarded section is constructed.
        check_aliases(raw)
        data = yaml.safe_load(raw)
    except (yaml.YAMLError, Problem, ValueError, RecursionError, OverflowError):
        # PyYAML diagnostics can include an entire credential-bearing line.
        raise ValueError("无法安全解析订阅文件。") from None
    if not isinstance(data, dict):
        raise ValueError("订阅配置格式不正确。")
    return data


def _nodes(config):
    entries = config.get("proxies")
    for item in entries if isinstance(entries, list) else ():
        if not isinstance(item, dict):
            continue
        name, kind = item.get("name"), item.get("type")
        if (isinstance(name, str) and name.strip() and isinstance(kind, str)
                and kind.strip() and kind.strip().lower() not in _NON_NODES):
            yield item


def _unique(name, used, counters, label=""):
    if name in used:
        base = f"[{label}] {name}" if label else name
        name = base
        number = counters.get(base, 1)
        while name in used:
            number += 1
            name = f"{base} ({number})"
        counters[base] = number
    used.add(name)
    return name


def _imported_node(item, position):
    node = {k: v for k, v in item.items() if isinstance(k, str) and k not in _CONFIG_KEYS}
    name = node["name"].strip()
    if re.search(r"(?i)://|(?:password|token|secret|bearer)[=: ]|[\x00-\x1f]", name):
        name = f"节点 {position}"
    node["name"] = name
    node["type"] = node["type"].strip()
    return node


def _nodes_digest(nodes):
    # Hash only fields that cross the subscription boundary, before each
    # recipient allocates its own aliases. The original file digest still
    # protects the preview and the exact bytes read at commit.
    digest = hashlib.sha256()
    try:
        for index, node in enumerate(nodes, 1):
            line = json.dumps(_imported_node(node, index), sort_keys=True, allow_nan=False,
                              separators=(",", ":"))
            digest.update(line.encode("ascii"))
            digest.update(b"\n")
    except (TypeError, ValueError, RecursionError, OverflowError):
        # Binary YAML values and mixed keys have no lossless JSON representation.
        return ""
    return "nodes-v1:" + digest.hexdigest()


def _profile_nodes(raw_bytes, label, reserved_names):
    from subscription_summary import _display_name
    label = _display_name(label, 0, False)
    used, counters, proxies = set(reserved_names) | _RESERVED, {}, []
    for index, item in enumerate(_nodes(_config(raw_bytes)), 1):
        node = _imported_node(item, index)
        node["name"] = _unique(node["name"], used, counters, label)
        proxies.append(node)
    return proxies


def sanitize_profile_proxies(raw_bytes, *, label="", reserved_names=()):
    """Keep node settings (including authentication) exclusively in local YAML."""
    proxies = _profile_nodes(raw_bytes, label, reserved_names)
    try:
        raw = yaml.safe_dump({"proxies": proxies}, allow_unicode=True, sort_keys=False).encode("utf-8")
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError):
        raise ValueError("无法安全保存订阅节点。") from None
    if len(raw) > LIMIT:
        raise ValueError("清理后的节点文件超过 16 MiB。")
    return proxies, raw


def inject_multisub_marker(script, payload):
    if script.count(START) != 1 or script.count(END) != 1 or script.index(END) < script.index(START):
        raise ValueError("多订阅覆写模板标记不完整，请更新监控器。")
    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return script.partition(START)[0] + START + encoded.replace("*/", r"*\u002f") + END + script.partition(END)[2]


def extract_multisub_marker(source):
    # Only our outer template owns this marker, never a chained user script.
    header = source.partition("\nconst monitorPrevious = (() => {")[0]
    if START not in header and END not in header:
        return None
    if header.count(START) == header.count(END) == 1:
        try:
            value = json.loads(header.split(START)[1].split(END)[0])
            if value is None or isinstance(value, dict):
                return value
        except (ValueError, RecursionError):
            pass
    raise ValueError("多订阅覆写标记已损坏，请还原原覆写后重新选择。")


def _literal(source, key):
    """Accept a complete JSON literal assignment, never a JS expression."""
    matches = list(re.finditer(r"(?:^|[;{}])\s*const\s+" + key + r"\s*=\s*", source, re.M))
    if len(matches) == 1:
        start = matches[0].end()
        try:
            value, end = json.JSONDecoder().raw_decode(source, start)
            if re.match(r"[ \t]*(?:;|\r?\n|$)", source[end:]):
                return value
        except (ValueError, RecursionError):
            pass
        if key == "direct":
            # Some copies used single quotes or a trailing comma. Accept only
            # a flat list of literal strings; never interpret escapes or calls.
            token = r"""(?:'[^'\\\r\n]*'|"[^"\\\r\n]*")"""
            match = re.match(rf"\[\s*(?:{token}\s*,\s*)*(?:{token})?\s*\][ \t]*(?:;|\r?\n|$)",
                             source[start:])
            if match:
                return [s[1:-1] for s in re.findall(token, match[0])]
    return None


def _direct(rule):
    if not isinstance(rule, str) or not re.fullmatch(
            r"IP-CIDR,(?:[0-9]{1,3}\.){3}[0-9]{1,3}/(?:[12]?[0-9]|3[0-2]),DIRECT,no-resolve", rule):
        return False
    try:
        ipaddress.IPv4Network(rule.split(",")[1], strict=False)
        return True
    except ValueError:
        return False


def _valid_filter(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 128
            or re.search(r"[\x00-\x1f\r\n\"'`]", value)
            or re.search(r"([+*?]|{\d+,?\d*})\s*([+*?]|{\d+,?\d*})", value)
            or re.search(r"\([^)]*[+*?][^)]*\)[+*?]", value)):
        return False
    try:
        re.compile(value)
    except re.error:
        return False
    return True


def legacy_private(root, previous):
    """Recognize the nested local menu, not arbitrary scripts declaring 'own'."""
    from subscription_summary import _display_name
    if not re.search(r"\b(?:const\s+menu\s*=|function\s+menu\s*\()", previous):
        return {}, ()
    if not (re.search(r"""["']?hidden["']?\s*:\s*true\b""", previous)
            or all(name in previous for name in ("Antigravity 出站", "Codex 出站"))):
        return {}, ()
    own = _literal(previous, "own")
    if not isinstance(own, dict) or not own:
        return {}, ()
    providers, used, counters = {}, set(_RESERVED), {}
    for number, (name, item) in enumerate(own.items(), 1):
        path = item.get("path") if isinstance(item, dict) and item.get("type") == "file" else None
        if not isinstance(path, str) or not path.startswith("./"):
            return {}, ()
        if "exclude-filter" in item:
            return {}, ()
        _path(root, path[2:])
        key = _unique(_display_name(name, number, True), used, counters)
        entry = {"type": "file", "path": path}
        if "filter" in item:
            if not _valid_filter(item["filter"]):
                return {}, ()
            entry["filter"] = item["filter"]
        providers[key] = entry
    direct = _literal(previous, "direct")
    rules = tuple(dict.fromkeys(r for r in direct if _direct(r))) if isinstance(direct, list) else ()
    return providers, rules


def _ids(payload):
    ids = payload.get("profileIds", [])
    if (not isinstance(ids, list) or any(not _valid_id(i) for i in ids)
            or len(set(ids)) != len(ids)):
        raise ValueError("多订阅编号无效。")
    return tuple(ids)


def _snapshot_stem(pid, owner=None):
    if not _valid_id(pid) or (owner is not None and (not _valid_id(owner) or owner == pid)):
        raise ValueError("附加来源或所属主配置编号无效。")
    return f"sub_{pid}" if owner is None else f"sub_{pid}_on_{owner}"


def _provider_paths(payload):
    owner = payload.get("snapshotOwner")
    return {f"./{DIRECTORY}/{_snapshot_stem(pid, owner)}.yaml": pid for pid in _ids(payload)}


def validate_mounts(root, payload, *, profile=None):
    """Check saved paths again before reusing a marker on a later rules edit."""
    if "snapshotOwner" in payload and (not _valid_id(payload["snapshotOwner"])
                                       or profile is not None and payload["snapshotOwner"] != profile):
        raise ValueError("附加来源不属于当前主配置。")
    expected = set(_provider_paths(payload))
    for key in ("providers", "privateProviders"):
        entries = payload.get(key, {})
        if not isinstance(entries, dict):
            raise ValueError("节点提供器记录异常。")
        seen_paths = set()
        for entry in entries.values():
            path = entry.get("path") if isinstance(entry, dict) and entry.get("type") == "file" else None
            if (not isinstance(path, str) or not path.startswith("./")
                    or not set(entry.keys()) <= {"type", "path", "filter"}
                    or (key == "providers" and (path not in expected or path in seen_paths))
                    or ("filter" in entry and not _valid_filter(entry["filter"]))):
                raise ValueError("节点提供器的文件路径异常。")
            seen_paths.add(path)
            _path(root, path[2:])
        if key == "providers" and seen_paths != expected:
            raise ValueError("节点提供器与已选订阅清单不一致。")


def guard_store(root):
    for relative in ("database.sqlite", "database.sqlite-wal", "database.sqlite-shm",
                     "database.sqlite-journal", "scripts", "profiles", "shared_preferences.json"):
        _path(root, relative)


def cancel_resident_marker(root, plan, template, *, valid):
    """Unpin without regenerating the active rules or its providers."""
    from contextlib import closing
    import sqlite3
    import time
    import flclash_setup as setup
    import resident_sources as resident

    change = plan.resident
    if (not change or change.catalog.pending or change.catalog.local_pending
            or not set(change.pins) < set(change.catalog.pins) or not plan.revision):
        raise ValueError("请核对常驻与当前组合。")
    guard_store(root)
    prefs = _path(root, "shared_preferences.json")
    original = _read(prefs)
    _, config, _ = setup._decode_preferences(original)
    db_path = _path(root, "database.sqlite")
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = setup.open_profile(db, config)
        profile, _, sid, _ = current
        change.check_plan(plan, profile)
        state = change.verify(root, db, profile)
        removed = set(change.catalog.pins) - set(change.pins)
        if (not state.managed or state.current_profile_id != profile or sid is None
                or set(state.extra_profile_ids) != set(plan.extra_profile_ids)
                or not removed <= {profile, *change.local}
                or not set(change.catalog.local) <= set(change.local)
                or not set(change.local) - set(change.catalog.local) <= removed
                or (state.private_count and (state.keep_private, state.flatten_private)
                    != (plan.keep_private, plan.flatten_private))
                or (state.current, state.selected_profiles(plan.extra_profile_ids), state.script_revision)
                    != plan.revision or not valid()):
            raise ValueError("当前组合或来源已变化，请重新核对。")
        path = _path(root, f"scripts/{sid}.js")
        old = _read(path)
        text = old.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        _, previous = setup.inspect_profile(db, root, current, restore=False)
        payload = extract_multisub_marker(text)
        if (not payload or script_revision(text, previous) != state.script_revision
                or tuple(payload["profileIds"]) != state.extra_profile_ids
                or tuple(payload.get("residentIds", ())) != change.catalog.pins):
            raise ValueError("原覆写无法核对。")
        validate_mounts(root, payload, profile=profile)
        for key in ("localIds", "residentIds", "residentOnly", "residentDigests"):
            payload.pop(key, None)
        change.mark(payload, change.local, installed=change.keep_automatic(state, plan))
        updated = resident._replace_marker(text, payload)
        scripts, providers = resident.Batch(root), ProviderBatch(root)
        providers.shared = other_mounts(root, db, profile)
        try:
            scripts.watch(prefs, original)
            scripts.apply(db, change, template, providers, sid)
            if not valid():
                raise InterruptedError
            scripts.write(path, old, updated.encode("utf-8"))
            db.execute("UPDATE scripts SET last_update_time=? WHERE id=?", (int(time.time()), sid))
            resident.commit_checked(db, scripts, providers)
        except resident.CommitConflict:
            raise  # No rollback after a durable or indeterminate commit.
        except Exception as exc:
            rolled_back = scripts.undo()
            if not providers.undo() or not rolled_back:
                raise resident.CommitConflict(None) from exc
            raise
    scripts.finish()


def inspect_classic_sources(root, current_profile_id):
    """Use FlClash's local cache only. Never read subscription URL columns."""
    from subscription_summary import _profile_reader
    root = Path(root).absolute()
    guard_store(root)
    with _profile_reader(root) as db:  # mode=ro, query_only=ON, single snapshot
        from resident_sources import inspect_catalog
        state = read_state(root, db, current_profile_id)
        return replace(state, resident=inspect_catalog(root, db, state))


def script_revision(source, previous):
    return hashlib.sha256((source + "\0" + previous).encode()).digest()


def read_state(root, db, current_profile_id, *, selected=None):
    """Also used under change_override's existing BEGIN IMMEDIATE."""
    from flclash_setup import MARKER, active_script_id
    from subscription_summary import _display_name
    if not _valid_id(current_profile_id):
        raise ValueError("请先在 FlClash 选择主配置。")
    cols = {row[1] for row in db.execute("PRAGMA table_info(profiles)")}
    label = "substr(label,1,41)" if "label" in cols else "NULL"
    mode = "extend_type" if "extend_type" in cols else "'standard'"
    sid = "script_id" if "script_id" in cols else "NULL"
    order = '"order", id' if "order" in cols else "id"
    rows = db.execute(f"SELECT id, type, {label}, {mode}, {sid} FROM profiles "
                      f"WHERE type IN ('file','url') ORDER BY {order}")
    profiles, used, counters = [], set(), {}
    current = None
    for n, (pid, kind, label, mode, sid) in enumerate(rows, 1):
        if not _valid_id(pid):
            continue
        if pid == current_profile_id:
            current = mode, sid
        name = _unique(_display_name(label, n, kind == "file"), used, counters)
        # Under the write lock avoid reading other profiles the user left off.
        if selected is not None and pid != current_profile_id and pid not in selected:
            continue
        try:
            raw = _read(_path(root, f"profiles/{pid}.yaml"))
            nodes = list(_nodes(_config(raw)))
            profile = ClassicProfile(pid, name, len(nodes), True, hashlib.sha256(raw).digest(),
                                     _nodes_digest(nodes))
            del nodes
        except (OSError, ValueError):
            profile = ClassicProfile(pid, name, 0, False, b"")
        profiles.append(profile)
    if current is None:
        raise ValueError("当前主配置已变化，请刷新订阅。")
    schema = db.execute("PRAGMA user_version").fetchone()[0]

    def read_override(mode, sid):
        return read_script(root, sid) if active_script_id(mode, sid, schema) is not None else ""

    source = previous = read_override(*current)
    managed = source.startswith(MARKER)
    if managed:
        saved = json.loads(source.split("\n", 1)[0][len(MARKER):])
        if not isinstance(saved, list) or len(saved) != 3 or saved[0] != current_profile_id:
            raise ValueError("当前覆写的原始记录不匹配。")
        # This link survives flattening and also allows re-enabling excluded nodes.
        previous = read_override(*saved[1:])
    payload = extract_multisub_marker(source) or {}
    private, direct = legacy_private(root, previous)
    if managed and not private and "const monitorPrevious" in source:
        private, direct = legacy_private(root, source.partition("const monitorPrevious")[2])
    revision = script_revision(source, previous)
    return ClassicMultiSubState(current_profile_id, tuple(profiles), _ids(payload),
                                payload.get("keepPrivate", True), payload.get("flattenPrivate", False),
                                private, direct, managed, revision)


def _provider_file(root, pid, owner=None):
    return _path(root, f"{DIRECTORY}/{_snapshot_stem(pid, owner)}.yaml")


def _owned_yaml(pid, raw, owner=None):
    # The comment identifies our files without placing any metadata inside the
    # proxy document. A later manual edit invalidates the ownership check.
    return f"# FlClashMonitor {_snapshot_stem(pid, owner)} {hashlib.sha256(raw).hexdigest()}\n".encode() + raw


def _existing(root, pid, owner=None):
    path = _provider_file(root, pid, owner)
    try:
        old = _read(path)
    except FileNotFoundError:
        return None
    if old != _owned_yaml(pid, old.partition(b"\n")[2], owner):
        raise ValueError("同名节点文件不属于监控器或已被外部修改，未覆盖。")
    return old


def _main_node_names(main):
    from flclash_setup import ROUTES
    names = {p["name"] for p in _nodes(main)}
    groups = main.get("proxy-groups")
    if isinstance(groups, list):
        names.update(g["name"] for g in groups if isinstance(g, dict) and isinstance(g.get("name"), str))
    names.update(group for _, group, _ in ROUTES)
    return names


def local_snapshots_changed(root, main, profiles, payload, ordinary):
    """Check the current main's ordinary nodes and collisions with mounted pins.

    Reproduce the same name allocation as a confirmed mount. Changes to
    subscription rules, headers or YAML formatting alone are not node updates.
    """
    remaining = set(ordinary)
    if not payload.get("profileIds"):
        return False
    owner = payload.get("snapshotOwner")
    try:
        names = _main_node_names(_config(_confirmed_config(root, main)))
        for entry in payload.get("privateProviders", {}).values():
            private = _config(_read(_path(root, entry["path"][2:])))
            names.update(item["name"] for item in _nodes(private))
        for key in _ids(payload):
            profile = profiles.get(key)
            if key not in remaining:
                # An overlapping pin can precede an ordinary source. Its own
                # update or missing file belongs to the global indicator.
                try:
                    pinned = _existing(root, key, owner)
                    if pinned:
                        mounted = {item["name"] for item in _nodes(_config(pinned))}
                        if names.intersection(mounted):
                            return True  # This main now needs its own new aliases.
                        names.update(mounted)
                        continue
                except (OSError, ValueError):
                    pass
                if remaining and profile and profile.node_count:
                    names.update(item["name"] for item in _profile_nodes(
                        _confirmed_config(root, profile), profile.name, names))
                continue
            saved = _existing(root, key, owner)
            if saved is None or not profile or not profile.node_count:
                return True
            expected = _profile_nodes(_confirmed_config(root, profile), profile.name, names)
            if _config(saved) != {"proxies": expected}:
                return True
            names.update(item["name"] for item in expected)
            remaining.remove(key)
        return bool(remaining)
    except (OSError, ValueError):
        # A damaged or foreign copy must still pass all ownership checks at commit.
        return True


@dataclass(frozen=True)
class FileLoad:
    name: str = field(repr=False)
    profile_id: int | None
    count: int | None
    expected: int | None
    reason: str = ""

    @property
    def count_differs(self):
        return bool(self.count and self.profile_id is not None and self.expected is not None
                    and self.count != self.expected)

    def detail(self):
        if self.count is None:
            return "载入情况待核实"
        if self.profile_id is None:
            return f"已载入 {self.count} 个节点"
        if self.expected is None:
            return f"已载入 {self.count} 个节点 · 本地数量待核实"
        return f"已载入 {self.count} / {self.expected} 个节点"


@dataclass(frozen=True)
class HydrationStatus:
    profile_id: int
    endpoint: bytes = field(repr=False)
    sources: tuple[FileLoad, ...]
    reason: str = ""

    @property
    def needs_check(self):
        return bool(self.reason or any(
            s.reason or not s.count or (s.profile_id is not None and s.count != s.expected)
            for s in self.sources))

    @property
    def action_label(self):
        return "补载附加来源" if any(s.count == 0 for s in self.sources) else "重新核对"

    def action_hint(self):
        lines = []
        if any(s.count == 0 for s in self.sources):
            lines.append("只补载已挂载的空来源，保留勾选和出口。")
        if any(s.count_differs for s in self.sources):
            step = "刷新" if lines else "点「重新核对」"
            lines.append(f"非空来源不会补载。请在 FlClash 检查过滤条件和订阅内容，再{step}。")
        return "".join(lines)

    def short_hint(self):
        if not self.sources:
            return self.reason.replace("「补载附加来源」", f"「{self.action_label}」")
        extra = [s for s in self.sources if s.profile_id is not None]
        private = [s for s in self.sources if s.profile_id is None]
        parts = []
        for label, rows in (("附加订阅", extra), ("自建", private)):
            if not rows:
                continue
            if any(s.count is None for s in rows):
                parts.append(f"{label}待核实")
            else:
                count = str(sum(s.count for s in rows))
                if rows is extra and all(s.expected is not None for s in rows):
                    count += f" / {sum(s.expected for s in rows)}"
                parts.append(f"{label}已载入 {count} 个节点")
        empty = sum(s.count == 0 for s in self.sources)
        if empty:
            parts.append(f"{empty} 份为空")
        if any(s.count_differs for s in extra):
            parts.append("数量有差异")
        return " · ".join(parts)


def _endpoint_key(settings):
    return hashlib.sha256(repr((settings.api, settings.secret)).encode()).digest()


def hydration_status(app):
    """Only show a completed check for this connection and confirmed main profile."""
    status = getattr(getattr(app, "_hydration", None), "status", None)
    settings = getattr(app, "s", None)
    if (not status or not settings or getattr(app, "independent", False)
            or getattr(app, "_profile_confirming", False)
            or getattr(app, "connection_stale", False) or not getattr(app, "data", None)
            or getattr(app, "config_read_failed", False) or getattr(app, "_home_failed_runtime", False)
            or getattr(app, "override_cancel", None) is not None
            or not _local_endpoint(settings) or status.endpoint != _endpoint_key(settings)):
        return None
    current = getattr(getattr(app, "_home_subscription", None), "current", None)
    origin = getattr(app.data, "origin", None)
    known = {getattr(current, "identity", None), getattr(app, "_subscription_identity", None),
             origin[1] if origin else None}
    known.discard(None)
    if not known:
        # The worker has a local, authenticated profile. Allow a fresh check
        # before the UI's first subscription read, without showing old counts.
        return HydrationStatus(status.profile_id, status.endpoint, (), "主配置待核实，可先点「补载附加来源」。")
    if known == {status.profile_id}:
        return status


def hydration_hint(app):
    status = hydration_status(app)
    return status.short_hint() if status else ""


def retry_hydration(app):
    # Use the existing worker, generation token, switch lock and fresh profile checks.
    # Don't rescan the editor: that would discard an unapplied checkbox draft.
    if hydration_status(app) and not getattr(app, "closing", False):
        app.launch("refresh")


@dataclass(frozen=True)
class HydrationResult:
    hydrated: dict[str, int] = field(default_factory=dict)
    already_loaded: tuple[str, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    sources: tuple[FileLoad, ...] = ()
    blocked: frozenset[str] = field(default_factory=frozenset, repr=False)
    unconfirmed: frozenset[str] = field(default_factory=frozenset, repr=False)

    def summary(self):
        # Never copy provider names, configuration text or API errors to the log.
        parts = []
        if self.hydrated:
            parts.append(f"多订阅已载入 {sum(self.hydrated.values())} 个节点。")
        if self.failed or self.skipped:
            reason = next(iter((self.failed or self.skipped).values()))
            parts.append(f"多订阅有 {len(self.skipped) + len(self.failed)} 项未载入。{reason}")
        return "".join(parts)


def mount_warning(requested, result, snapshot=None):
    """Confirm by stable profile ID, then check visibility in the returned controller data."""
    wanted = set(requested)
    if not wanted:
        return ""
    sources = {s.profile_id: s for s in getattr(result, "sources", ()) if s.profile_id in wanted}
    ready = {pid for pid, s in sources.items() if s.count and s.count > 0
             and s.name not in result.failed and s.name not in result.skipped}
    if ready != wanted:
        return f"已确认 {len(ready)}/{len(wanted)} 份附加订阅。请到「订阅」查看未载入的来源。"
    if snapshot is not None:
        visible = {row.get("provider-name") for row in snapshot.values() if "all" not in row}
        missing = sum(s.name not in visible for s in sources.values())
        if missing:
            return f"{missing} 份附加订阅已载入，但还没有可见节点。请检查策略组和过滤条件。"
    mismatch = sum(s.count_differs for s in sources.values())
    if mismatch:
        return f"{mismatch} 份附加订阅的实际节点数与本地缓存不同，请在「订阅」核对。"
    return ""


class _HydrationError(ValueError):
    """Only fixed, non-sensitive messages may be surfaced to the user."""


class _UnsafeMount(_HydrationError):
    """Recheck only on manual refresh or configuration change."""


def _managed_label(name):
    """Accept stage_multisub's optional disambiguators around a safe display name."""
    from subscription_summary import _display_name
    base = re.sub(r"^\[(?:自建|订阅)\] ", "", name)
    base = re.sub(r" \([1-9][0-9]{0,6}\)$", "", base)
    return name not in _RESERVED and _display_name(base, 0, False) == base


def _active_mounts(root, profile_id, *, reader=None):
    import flclash_setup as setup
    from local_provider import stamp
    from subscription_summary import _profile_reader

    guard_store(root)
    _, prefs, _ = setup.read_preferences(root)
    with (_profile_reader(root) if reader is None else nullcontext(reader)) as db:
        state = setup.open_profile(db, prefs)
        profile, mode, sid, schema = state
        if not _valid_id(profile) or (profile_id is not None and (
                not _valid_id(profile_id) or profile_id != profile)):
            raise _HydrationError("当前订阅已变化，请刷新后重试。")
        if setup.active_script_id(mode, sid, schema) is None:
            return None
        if not _valid_id(sid):
            raise _HydrationError("当前覆写编号无效。")
        script = _path(root, f"scripts/{sid}.js")
        revision = stamp(script.lstat())
        baseline, _ = setup.previous_override(db, root, profile, sid, check_content=True)
        if baseline is None:
            return None
        source = read_script(root, sid)
    if not setup.managed_copy_unchanged(source) or revision != stamp(script.lstat()):
        raise _HydrationError("托管覆写的完整性无法确认。")
    payload = extract_multisub_marker(source)
    if not payload:
        return None
    try:
        validate_mounts(root, payload, profile=profile)
    except ValueError:
        raise _UnsafeMount("托管文件路径无法核实，请检查多订阅设置。") from None
    entries = dict(payload.get("providers", {}))
    private = payload.get("privateProviders", {})
    if payload.get("keepPrivate") is True and payload.get("flattenPrivate") is True:
        if entries.keys() & private.keys():
            raise _HydrationError("托管来源重名，无法确认归属。")
        entries.update(private)
    # Only names generated by stage_multisub may reach a URL or result.
    if profile in _ids(payload) or not all(map(_managed_label, entries)):
        raise _HydrationError("托管来源记录无效。")
    if not entries:
        return None
    ids = _provider_paths(payload)
    return state, revision, entries, ids


@contextmanager
def _freeze_source_readonly(source):
    """Hold a read-only handle denying concurrent writes/deletes during PUT on Windows."""
    if os.name != "nt":
        yield
        return
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    handle = k32.CreateFileW(
        str(source),
        0x80000000,  # GENERIC_READ
        0x00000001,  # FILE_SHARE_READ only (deny write & delete)
        None,
        3,           # OPEN_EXISTING
        0x00000080,  # FILE_ATTRIBUTE_NORMAL
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, 0, -1, invalid):
        raise _HydrationError("节点文件正在被写入或无法锁定只读访问。")
    try:
        yield
    finally:
        k32.CloseHandle(handle)


def _reload_file(root, api, name, entry, pid, cache, current, *, owner=None):
    """Expose the authorized file only for the lifetime of this provider's PUT."""
    from local_provider import plain_path, stamp

    source = _path(root, entry["path"][2:])
    if os.path.lexists(cache):
        # Crash self-healing: unlink only an orphaned hardlink to this exact authorized source
        # BEFORE _existing/_read enforces st_nlink == 1 (fixes F-01).
        if not current():
            raise _HydrationError("运行配置已变化，请刷新后重试。")
        try:
            s_st = source.lstat()
            c_st = cache.lstat()
        except OSError:
            raise _UnsafeMount("缓存路径已有外部文件，未覆盖。") from None
        if (plain_path(root, source) and plain_path(root, cache)
                and stat.S_ISREG(s_st.st_mode) and stat.S_ISREG(c_st.st_mode)
                and s_st.st_nlink == 2 and cache.samefile(source)
                and stamp(c_st) == stamp(s_st)):
            retry_if_busy(cache.unlink)
        else:
            raise _UnsafeMount("缓存路径已有外部文件，未覆盖。")

    try:
        before = stamp(source.lstat())
    except FileNotFoundError:
        raise _UnsafeMount("节点文件缺失，请检查来源或重新应用多订阅。") from None
    if pid is not None:
        authorized = _existing(root, pid, owner)
        if authorized is None:
            raise _UnsafeMount("附加订阅快照缺失，请重新应用多订阅。")
    else:
        authorized = _read(source)
        if source.is_relative_to(root / DIRECTORY) or not next(_nodes(_config(authorized)), None):
            raise _UnsafeMount("自建节点文件无效。")
    if not current():
        raise _HydrationError("运行配置已变化，请刷新后重试。")
    # A profile with only inline nodes may not yet have a provider cache.
    # Create only the validated components, after authenticating the source.
    directory = root / "profiles"
    for part in cache.parent.relative_to(directory).parts:
        if not plain_path(root, directory):
            raise _UnsafeMount("缓存目录存在链接。")
        directory /= part
        if not os.path.lexists(directory):
            directory.mkdir()
    if not plain_path(root, source) or stamp(source.lstat()) != before or not plain_path(root, directory):
        raise _UnsafeMount("文件或缓存路径已变化，未覆盖。")
    if os.path.lexists(cache):
        raise _UnsafeMount("缓存路径已有外部文件，未覆盖。")

    owned_stamp = None
    copied = False

    def cleanup():
        try:
            info = cache.lstat()
            # Never adopt a path merely because it appeared after os.link.
            # Compare against the original, or our own exclusive file handle.
            owned = (plain_path(root, cache) and stat.S_ISREG(info.st_mode)
                     and stamp(info)[:2] == owned_stamp[:2])
            if copied and owned and copy_complete:
                owned = (info.st_nlink == 1 and _read(cache) == authorized)
        except FileNotFoundError:
            return
        if not owned:
            raise _UnsafeMount("缓存入口已被替换，未删除外部文件。")
        cache.unlink()

    copy_complete = False
    try:
        try:
            os.link(source, cache)
            owned_stamp = before
        except OSError as exc:
            # FAT / removable media and cross-device caches may not implement
            # hard links. Permission errors and collisions never authorize a copy.
            if (exc.errno not in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)
                    and getattr(exc, "winerror", None) not in (1, 17, 50)):
                raise
            if not plain_path(root, directory) or os.path.lexists(cache) or not current():
                raise _UnsafeMount("缓存目录或运行配置已变化，未写入。")
            copied = True
        with _freeze_source_readonly(source):
            if not current() or not plain_path(root, source) or stamp(source.lstat()) != before:
                raise _UnsafeMount("节点文件身份已变化。")
            if copied:
                if _read(source) != authorized or not plain_path(root, directory):
                    raise _UnsafeMount("节点文件或缓存目录已变化。")
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(cache, flags, 0o600), "wb") as file:
                    owned_stamp = stamp(os.fstat(file.fileno()))
                    file.write(authorized)
                copy_complete = True
            with _freeze_source_readonly(cache) if copied else nullcontext():
                info = cache.lstat()
                if (not plain_path(root, cache) or stamp(info)[:2] != owned_stamp[:2]
                        or (copied and (info.st_nlink != 1 or _read(cache) != authorized or not current()))
                        or (not copied and (not cache.samefile(source) or stamp(info) != before or info.st_nlink != 2))):
                    raise _UnsafeMount("节点文件身份已变化。")
                api.request("PUT", "/providers/proxies/" + quote(name, safe=""), timeout=6)
                if not plain_path(root, source) or stamp(source.lstat()) != before:
                    raise _UnsafeMount("刷新期间节点文件已变化。")
    finally:
        # Outside _freeze_source_readonly so NTFS permits unlinking the hardlink.
        if owned_stamp is not None:
            for attempt in range(4):
                try:
                    cleanup()
                    break
                except OSError:
                    if attempt == 3:
                        raise _UnsafeMount("临时节点文件清理失败，请检查本地缓存。") from None
                    time.sleep(.15)


def _file_nodes(rows, name):
    row = rows.get(name) if isinstance(rows, dict) else None
    if isinstance(row, dict) and row.get("vehicleType") == "File" and isinstance(row.get("proxies"), list):
        return row["proxies"]
    return None


def _file_count(rows, name):
    """Only an explicit empty File is writable. Unknown or mixed data stays read-only."""
    nodes = _file_nodes(rows, name)
    if nodes is None:
        return None
    names = set()
    for node in nodes:
        if (not isinstance(node, dict) or "all" in node or not valid_snapshot_name(node.get("name"))
                or not valid_snapshot_name(node.get("type")) or node.get("provider-name") not in (None, "", name)
                or node["type"].strip().lower() in _NON_FILE_NODES
                or node["name"] in names):
            return None
        names.add(node["name"])
    return len(names)


def _snapshot_count(root, pid, owner=None):
    # A downloaded profile may have changed since the user confirmed the mount.
    if pid is not None:
        try:
            raw = _existing(root, pid, owner)
            if raw:
                return sum(1 for _ in _nodes(_config(raw)))
        except (OSError, ValueError):
            pass
    return None


def _never_loaded(rows, name, entry, pid):
    # A zero timestamp on an unfiltered subscription is evidence of a core
    # still starting up. A missing timestamp or a filtered private file isn't.
    row = rows.get(name) if isinstance(rows, dict) else None
    when = row.get("updatedAt") if isinstance(row, dict) else None
    return (pid is not None and not entry.get("filter") and isinstance(when, str)
            and re.fullmatch(r"0001-01-01T00:00:00(?:\.0+)?(?:Z|\+00:00)", when) is not None)


def _local_endpoint(settings):
    return bool(local_controller_port(settings.api) and isinstance(settings.secret, str) and settings.secret.strip())


def hydrate_managed_providers(settings, *, root=None, controller=Controller, profile_id=None,
                              valid=lambda: True, blocked=None, read_only=(), inspect_only=False):
    """Inspect active File sources. Diagnostics never stage files or request a reload."""
    import flclash_setup as setup
    from local_provider import stamp
    from subscription_summary import _profile_reader

    try:
        if not _local_endpoint(settings):
            raise _HydrationError("需要带密钥的本机控制器。")
        if not valid():
            raise _HydrationError("当前任务已取消。")
        root = Path(root or setup.find_client_root()).absolute()
        active = _active_mounts(root, profile_id)
        if not active:
            return HydrationResult()
        state, script_revision, entries, ids = active
        owner = state[0] if any(path.endswith(f"_on_{state[0]}.yaml") for path in ids) else None
        # A subscription update may have introduced a name collision. The JS
        # skips such a mount, so the rewritten File path alone proves nothing.
        main = _path(root, f"profiles/{state[0]}.yaml")
        main_revision = stamp(main.lstat())
        original = _config(_read(main)).get("proxy-providers") or {}
        if not isinstance(original, dict):
            raise _HydrationError("主配置的提供器记录无效。")
        revision = flclash_runtime.revision(root)
        raw = flclash_runtime.read(root, revision, profile=state[0], script=state[2])
        runtime = _config(raw)
        text = raw.decode("utf-8-sig")
        separate = parse_yaml_controller(text) == ("", "")
        if setup.runtime_controller(root, text, config=runtime, profile=state[0],
                                    revision=revision) != (settings.api, settings.secret):
            raise _HydrationError("运行配置与连接的控制器不匹配。")
        providers = runtime.get("proxy-providers")
        if not isinstance(providers, dict):
            raise _HydrationError("运行配置缺少提供器。")
        try:
            directory = _path(root, f"profiles/providers/{state[0]}/proxies")
        except ValueError:
            raise _UnsafeMount("缓存目录路径异常，未覆盖。") from None
        targets = {}
        for name, cfg in providers.items():
            if isinstance(cfg, dict) and isinstance(cfg.get("path"), str):
                # A private source may have several filtered File vehicles
                # sharing one rewritten path. Never share with a foreign source.
                targets.setdefault(root / cfg["path"], set()).add(entries.get(name, {}).get("path"))
        if controller_backoff(settings, "provider"):
            raise _HydrationError("控制器暂不可用，稍后自动重试。")
        api = controller(settings)
        if separate:
            expected_port = setup.separate_host_port(text, runtime, revision)
            live_port = api.configs().get("mixed-port")
            if type(live_port) is not int or live_port != expected_port:
                raise _HydrationError("FlClash 与当前连接的混合端口不一致，请重新连接。")
        rows = api.provider_rows(timeout=4)
    except ProbeUnavailable:
        return HydrationResult(failed={"*": "控制器暂不可用，稍后自动重试。"})
    except ControllerHTTPError as exc:
        if exc.status_code == 429:
            controller_backoff(settings, "provider", exc.retry_after or 60)
        reason = "控制器未授权，请检查连接设置。" if exc.status_code in (401, 403) else "读取附加来源失败。"
        return HydrationResult(failed={"*": reason})
    except requests.RequestException:
        return HydrationResult(failed={"*": "读取附加来源时连接中断，稍后自动重试。"})
    except _UnsafeMount as exc:
        return HydrationResult(failed={"*": str(exc)}, blocked=frozenset({"*"}))
    except _HydrationError as exc:
        return HydrationResult(failed={"*": str(exc)})
    except Exception:
        return HydrationResult(failed={"*": "无法核实当前订阅、托管覆写或运行配置。"})

    def current():
        if not valid():
            return False
        guard_store(root)
        _, prefs, patch = setup.read_preferences(root)
        if separate and ("http://" + str(patch.get("external-controller")) != settings.api
                         or patch.get("secret") != settings.secret
                         or type(patch.get("mixed-port")) is not int
                         or patch.get("mixed-port") != expected_port):
            return False
        with _profile_reader(root) as db:
            return (setup.open_profile(db, prefs) == state
                    and stamp(_path(root, f"profiles/{state[0]}.yaml").lstat()) == main_revision
                    and stamp(_path(root, f"scripts/{state[2]}.js").lstat()) == script_revision
                    and flclash_runtime.revision(root) == revision)

    pending = []
    blocked = {name: reason for name, reason in (blocked or {}).items() if name in entries}
    unconfirmed = set()
    hydrated, skipped, failed = {}, {}, {}
    paused = ""
    deadline = time.monotonic() + 15.0
    for name, entry in entries.items():
        if name in blocked:
            failed[name] = blocked[name]
            continue
        if name in original:
            blocked[name] = failed[name] = "来源与主配置重名，请重新应用多订阅。"
            continue
        count = _file_count(rows, name)
        if count is None:
            skipped[name] = "控制器未确认有效的本地文件来源。"
            continue
        cfg = providers.get(name)
        if (not isinstance(cfg, dict) or cfg.get("type") != "file" or cfg.get("url")
                or cfg.get("filter") != entry.get("filter") or not isinstance(cfg.get("path"), str)):
            blocked[name] = failed[name] = "运行配置与托管来源不匹配。"
            continue
        cache = root / cfg["path"]
        if (cache.parent != directory or not re.fullmatch(r"[0-9a-fA-F]{32}", cache.name)
                or targets[cache] != {entry["path"]}):
            blocked[name] = failed[name] = "缓存路径不安全或已有文件，未覆盖。"
            continue
        if count or inspect_only:
            continue
        pid = ids.get(entry["path"])
        if name in read_only and not (_never_loaded(rows, name, entry, pid) and _snapshot_count(root, pid, owner)):
            skipped[name] = "来源仍为空，请检查文件和过滤条件后点「补载附加来源」。"
            continue
        if paused:
            skipped[name] = paused
            continue
        if time.monotonic() > deadline:
            paused = "本轮刷新耗时达到上限，其余来源将在下次同步继续。"
            skipped[name] = paused
            continue
        try:
            _reload_file(root, api, name, entry, pid, cache, current, owner=owner)
            pending.append(name)
        except _UnsafeMount as exc:
            blocked[name] = failed[name] = str(exc)
        except _HydrationError as exc:
            failed[name] = str(exc)
        except ControllerHTTPError as exc:
            if exc.status_code == 429:
                controller_backoff(settings, "provider", exc.retry_after or 60)
                paused = "控制器限流，已暂停刷新。"
            elif exc.status_code in (401, 403):
                paused = "控制器未授权，已暂停刷新。"
            failed[name] = paused or "控制器未接受提供器刷新。"
        except requests.RequestException:
            paused = failed[name] = "控制器连接中断，已暂停刷新。"
        except (ValueError, FileExistsError):
            blocked[name] = failed[name] = "节点文件或路径校验失败，未覆盖。"
        except Exception:
            failed[name] = "节点文件校验或提供器刷新失败。"
    if pending and not paused:
        try:
            rows = api.provider_rows(timeout=4)
        except Exception:
            paused = "无法回读提供器，请稍后刷新。"
    loaded, sources = [], []
    for name, entry in entries.items():
        pid = ids.get(entry["path"])
        expected = _snapshot_count(root, pid, owner)
        count = _file_count(rows, name)
        if name in blocked and (count or name in original):
            count = None
        if name in pending:
            if paused:
                count = None
                failed[name] = paused
            elif count:
                hydrated[name] = count
            elif count == 0 and expected and _never_loaded(rows, name, entry, pid):
                failed[name] = "内核尚未载入本地快照，稍后自动重试。"
            else:
                unconfirmed.add(name)
                failed[name] = "刷新后未确认有效节点，请检查来源和过滤条件。"
        elif count and name not in failed and name not in skipped:
            loaded.append(name)
        elif not inspect_only and not count and name not in failed and name not in skipped:
            skipped[name] = "回读时来源发生变化，稍后重新核实。"
        sources.append(FileLoad(name, pid, count, expected,
                                failed.get(name) or skipped.get(name, "")))
    try:
        unchanged = current()
    except Exception:
        unchanged = False
    if not unchanged:
        return HydrationResult(failed={"*": "订阅或控制器配置已变化，请刷新后重试。"})
    return HydrationResult(hydrated, tuple(loaded), skipped, failed, tuple(sources),
                           frozenset(blocked), frozenset(unconfirmed))


def inspect_load(settings, api, previous):
    """Get fresh provider counts for the confirmed local profile, without writing."""
    if (not isinstance(previous, HydrationStatus) or not _local_endpoint(settings)
            or previous.endpoint != _endpoint_key(settings) or not _valid_id(previous.profile_id)):
        return None
    result = hydrate_managed_providers(settings, controller=lambda _: api,
                                       profile_id=previous.profile_id, inspect_only=True)
    if not result.sources:
        if not result.failed:
            return None
        return replace(previous, sources=(), reason="附加来源待核实")
    return replace(previous, sources=result.sources, reason="")


class HydrationGuard:
    """Called under the app's switch lock, after a successful local connection."""

    CHECK_INTERVAL = 60
    RETRY_DELAYS = (5, 30, 60, 120, 300)

    def __init__(self):
        self._reset()

    def _reset(self):
        self.key = None
        self.retry_at = None
        self.attempts = 0
        self.managed = False
        self.loaded = False
        self.status = None
        self._was_stale = False
        self._visible = set()
        self._blocked = {}
        self._unconfirmed = set()
        self._read_only = set()

    def check(self, settings, *, controller=Controller, root=None, profile_id=None,
              force=False, reconnected=False, valid=lambda: True, snapshot=None):
        import flclash_setup as setup
        from local_provider import stamp

        if not valid():
            return None
        if not _local_endpoint(settings):
            self._reset()
            return None
        try:
            root = Path(root or setup.find_client_root()).absolute()
        except setup.SetupError:
            self._reset()
            return None  # A local Mihomo controller need not belong to FlClash.
        endpoint = _endpoint_key(settings)
        try:
            _path(root, "shared_preferences.json")
            _, prefs, _ = setup.read_preferences(root)
            active = prefs["currentProfileId"]
            key = root, active, flclash_runtime.revision(root), endpoint
        except (setup.SetupError, OSError, KeyError, TypeError, ValueError):
            active, key = None, (root, None, endpoint)
        fresh_reconnect = bool(reconnected) and not self._was_stale
        if not reconnected:
            self._was_stale = False
        reset = force or fresh_reconnect or key != self.key or (profile_id is not None and profile_id != active)
        old = self.status
        if reset:
            blocked = self._blocked if key == self.key and not force else {}
            self._reset()
            self._blocked = blocked
        # Group filters can legitimately hide a whole provider. Check once on
        # disappearance, then rely on the File rows until it becomes visible again.
        if not reset and self.retry_at is None:
            return None
        visible = {row["provider-name"] for row in snapshot.values()
                   if isinstance(row, dict) and isinstance(row.get("provider-name"), str)
                   and "all" not in row} if isinstance(snapshot, dict) else set()
        if not reset and time.monotonic() < self.retry_at:
            if not isinstance(snapshot, dict) or not self.status:
                return None
            vanished = self._visible - visible
            self._visible = {s.name for s in self.status.sources if s.count and s.name in visible}
            if not vanished:
                return None
        result = hydrate_managed_providers(
            settings, root=root, controller=controller, valid=valid,
            profile_id=profile_id if profile_id is not None else active,
            blocked=self._blocked, read_only=self._read_only)
        if valid():
            self.key = key
            self._was_stale = bool(reconnected)
            self.loaded = bool(result.hydrated or result.already_loaded) and not (result.failed or result.skipped)
            self.managed = self.loaded or bool(result.skipped or result.failed)
            reason = next(iter((result.failed or result.skipped).values()), "")
            self.status = (HydrationStatus(active, endpoint, result.sources, reason)
                           if self.managed and _valid_id(active) and profile_id in (None, active) else None)
            self._blocked.update({name: result.failed[name] for name in result.blocked if name != "*"})
            # Two accepted PUTs with no materialized nodes usually mean a bad
            # filter. Continue reading; rearm on external recovery or refresh.
            live = set(result.already_loaded) | result.hydrated.keys()
            self._read_only.update(self._unconfirmed & result.unconfirmed)
            self._unconfirmed.update(result.unconfirmed)
            self._read_only.difference_update(live)
            self._unconfirmed.difference_update(live)
            self._visible = (visible & live) | result.hydrated.keys()
            retry = (result.failed.keys() | result.skipped.keys()) - result.blocked - self._read_only
            if retry:
                delay = self.RETRY_DELAYS[min(self.attempts, len(self.RETRY_DELAYS) - 1)]
                self.attempts += 1
                if live:
                    delay = min(delay, self.CHECK_INTERVAL)
                self.retry_at = time.monotonic() + max(delay, controller_backoff(settings, "provider"))
            elif live or self._read_only:
                self.attempts = 0
                self.retry_at = time.monotonic() + self.CHECK_INTERVAL
            else:
                self.retry_at = None
            if old == self.status and not reset and not result.hydrated:
                return None  # A repeated observation needs no duplicate audit entry.
        return result


class LargeFileBatch(FileBatch):
    """Use the same bounded, identity-checked reader for snapshots and sibling scripts."""

    limit = LIMIT

    def read_published(self, path):
        try:
            return _read(path)
        except FileNotFoundError:
            return None


class ProviderBatch(LargeFileBatch):
    """Track owner-scoped snapshots under the managed provider directory."""

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.shared = set()
        self.created_dir = False

    def write(self, path, old, new):
        if _path(self.root, f"{DIRECTORY}/{path.name}") != path:
            raise ValueError("节点文件路径已变化，未覆盖。")
        self.created_dir |= not path.parent.exists()
        super().write(path, old, new)

    def undo(self):
        complete = super().undo()
        if self.created_dir:
            _remove_empty_directory(self.root)
            self.created_dir = False
        return complete


def other_mounts(root, db, profile):
    """A provider may still be in use by another managed main profile."""
    from flclash_setup import LABEL, LEGACY_LABELS, MARKER, managed_copy_unchanged
    shared = set()
    for sid, label in db.execute(
            "SELECT DISTINCT p.script_id,s.label FROM profiles p LEFT JOIN scripts s ON s.id=p.script_id "
            "WHERE p.id<>? AND p.script_id IS NOT NULL",
            (profile,)):
        if not _valid_id(sid):
            continue
        try:
            source = read_script(root, sid)
            if source.startswith(MARKER):
                if not managed_copy_unchanged(source):
                    raise ValueError("无法确认旧覆写的挂载。")
                shared.update(_ids(extract_multisub_marker(source) or {}))
            elif label in (LABEL, *LEGACY_LABELS) or not source.strip():
                raise ValueError("托管覆写暂时无法核对。")
        except (OSError, ValueError):
            # A temporarily unreadable wrapper may still refer to any legacy
            # copy. Keep those files and use owner-specific paths for new writes.
            shared.update(pid for pid, in db.execute("SELECT id FROM profiles") if _valid_id(pid))
            directory = _path(root, DIRECTORY)
            try:
                for path in directory.iterdir():
                    match = re.fullmatch(r"sub_(0|[1-9][0-9]{0,18})\.yaml", path.name)
                    if match:
                        shared.add(int(match[1]))
            except FileNotFoundError:
                pass
            break
    return shared


def _remove_empty_directory(root):
    try:
        _path(root, DIRECTORY).rmdir()
    except (OSError, ValueError):
        pass


def cleanup_managed_providers(root, *, keep=()):
    """Post-commit only. Preserve foreign files, edits, links and shared mounts."""
    try:
        files = list(_path(root, DIRECTORY).glob("sub_*.yaml"))
    except (OSError, ValueError):
        return
    for path in files:
        match = re.fullmatch(r"sub_(0|[1-9][0-9]{0,18})\.yaml", path.name)
        if not match:
            continue
        pid = int(match[1])
        try:
            if pid not in keep:
                revision = file_revision(path)
                expected = _existing(root, pid)
                if expected is not None:
                    retry_if_busy(lambda: unlink_verified(path, revision, expected))
        except (OSError, ValueError):
            continue
    _remove_empty_directory(root)


def _confirmed_config(root, profile):
    raw = _read(_path(root, f"profiles/{profile.identity}.yaml"))
    if hashlib.sha256(raw).digest() != profile.digest:
        raise ValueError("订阅内容已变化，请刷新后重新确认。")
    return raw


def stage_multisub(root, state, plan, file_batch, *, scoped=False, prior_mounts=None):
    """Stage fresh sources and, for sibling profiles, carry forward confirmed local mounts."""
    ids = tuple(plan.extra_profile_ids)
    owner = state.current_profile_id if scoped else None
    extras = state.selected_profiles(ids)
    if type(plan.keep_private) is not bool or type(plan.flatten_private) is not bool:
        raise ValueError("请重新确认自建节点选项。")
    if plan.revision and (state.current, extras, state.script_revision) != plan.revision:
        raise ValueError("主配置、订阅或覆写已变化，请刷新后重新确认。")
    main = _config(_confirmed_config(root, state.current))
    existing = main.get("proxy-providers")
    provider_names = set(_RESERVED)
    if isinstance(existing, dict):
        provider_names.update(existing)
    names = _main_node_names(main)
    private, direct, providers, counters = {}, [], {}, {}
    if plan.keep_private and plan.flatten_private:
        for label, item in state.private_providers.items():
            path = _path(root, item["path"][2:])
            try:
                raw_private = _read(path)
                private_nodes = list(_nodes(_config(raw_private)))
            except (OSError, ValueError) as exc:
                raise ValueError("自建本地节点文件缺失或无法解析，请核对文件或取消勾选保留自建节点。") from exc
            if not private_nodes:
                raise ValueError("自建本地节点文件不含有效节点，请核对文件或取消勾选保留自建节点。")
            names.update(p["name"] for p in private_nodes)
            private[_unique(label, provider_names, counters, "自建")] = item
        direct = list(state.direct_rules)
    fresh = {p.identity: p for p in extras}
    saved = {}
    if prior_mounts is not None:
        # The batch verified this exact wrapper. A loose file with the right
        # name is not proof that the recipient previously mounted it.
        if not scoped or not state.managed or _ids(prior_mounts) != state.extra_profile_ids:
            raise ValueError("原有挂载已变化，请刷新后重新确认。")
        validate_mounts(root, prior_mounts, profile=owner)
        paths = _provider_paths(prior_mounts)
        local = (_ids({"profileIds": prior_mounts.get("localIds", [])})
                 if prior_mounts.get("residentIds") else state.extra_profile_ids)
        ids = tuple(dict.fromkeys((*local, *ids)))
        previous_owner = prior_mounts.get("snapshotOwner")
        for label, entry in prior_mounts["providers"].items():
            pid = paths[entry["path"]]
            if pid not in local or pid in fresh:
                continue
            snapshot = _existing(root, pid, previous_owner)
            if snapshot is None:
                raise ValueError(f"「{state.current.name}」的普通订阅快照缺失，无法同步常驻节点。"
                                 "请先切换到该主配置并更新当前组合。")
            raw = snapshot.partition(b"\n")[2]
            document = _config(raw)
            nodes = list(_nodes(document))
            reserved = {p["name"] for p in nodes}
            if (not nodes or set(document) != {"proxies"} or len(nodes) != len(document["proxies"])
                    or len(reserved) != len(nodes) or any(_CONFIG_KEYS.intersection(p) for p in nodes)):
                raise ValueError("原有附加节点快照异常，请先核对对应主配置。")
            if label in provider_names or names.intersection(reserved):
                raise ValueError("原有附加节点与主配置重名，请先在对应主配置中核对。")
            # Reserve all retained names before generating any new pin aliases.
            provider_names.add(label)
            names.update(reserved)
            if previous_owner == owner:
                saved[pid] = label, entry, snapshot, snapshot
            else:
                # Migrate the original bytes, changing only the ownership line.
                saved[pid] = label, entry, _existing(root, pid, owner), _owned_yaml(pid, raw, owner)
        if set(local) - fresh.keys() != saved.keys():
            raise ValueError("原有附加节点与挂载记录不符，请先核对对应主配置。")
    updates = []
    for pid in ids:
        if pid in saved:
            label, entry, old, new = saved[pid]
        else:
            profile = fresh[pid]
            label = _unique(profile.name, provider_names, counters, "订阅")
            nodes, raw = sanitize_profile_proxies(_confirmed_config(root, profile),
                                                  label=profile.name, reserved_names=names)
            names.update(p["name"] for p in nodes)
            entry = {"type": "file"}
            old, new = _existing(root, pid, owner), _owned_yaml(pid, raw, owner)
        if len(new) > LIMIT:
            raise ValueError("节点文件超过 16 MiB。")
        if owner is None and pid in getattr(file_batch, "shared", ()) and old != new:
            raise ValueError("另一份主配置已挂载同名节点文件，未覆盖。请先还原该配置。")
        path = _provider_file(root, pid, owner)
        if old != new:
            updates.append((path, old, new))
        elif isinstance(file_batch, ProviderBatch):
            file_batch.watch(path, old)
        providers[label] = dict(entry, path=f"./{DIRECTORY}/{path.name}")
    for path, old, new in updates:
        file_batch.write(path, old, new)
    return {"profileIds": list(ids), "providers": providers,
            **({"snapshotOwner": owner} if scoped else {}),
            "privateProviders": private, "directRules": direct, "keepPrivate": plan.keep_private,
            "flattenPrivate": plan.flatten_private}

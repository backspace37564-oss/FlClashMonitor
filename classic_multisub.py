"""Read-only Classic inventory and confirmed, file-only subscription mounts."""

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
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

from app_rules import FileBatch, safe_file
from file_ops import atomic_write, retry_if_busy
from monitor import (Controller, ControllerHTTPError, controller_backoff, local_controller_port,
                     parse_yaml_controller, valid_snapshot_name)


LIMIT = 16 * 1024 * 1024
START = "/* MONITOR_MULTISUB */"
END = "/* MONITOR_MULTISUB_END */"
DIRECTORY = "monitor_providers"
_NON_NODES = {
    "select", "selector", "url-test", "urltest", "fallback", "load-balance", "loadbalance",
    "relay", "direct", "reject", "reject-drop", "rejectdrop", "pass", "compatible", "dns",
    "global", "script", "provider", "proxy-provider", "group",
}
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


@dataclass(frozen=True)
class ClassicProfile:
    identity: int
    name: str
    node_count: int
    available: bool
    digest: bytes = field(repr=False)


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

    def make_plan(self, extra_profile_ids, keep_private=True, flatten_private=True):
        if type(keep_private) is not bool or type(flatten_private) is not bool:
            raise ValueError("请重新确认自建节点选项。")
        ids = tuple(extra_profile_ids)
        extras = self.selected_profiles(ids)
        main = self.current
        names = "、".join(f"{p.name}（{p.node_count} 个节点）" for p in extras)
        private = "未检测到旧版自建节点菜单。"
        if self.private_count:
            if not keep_private:
                private = f"排除 {self.private_count} 个自建本地节点及其直连规则，移除两层菜单。"
            elif flatten_private:
                private = f"保留 {self.private_count} 个自建本地节点，扁平直挂到出站组，取消两层菜单。"
            else:
                private = f"保留 {self.private_count} 个自建本地节点及原菜单。"
        note = (f"主配置为 {main.name}（{main.node_count} 个节点）。\n"
                f"附加订阅为 {names or '无'}。只挂载本地缓存的节点，不导入附加订阅的规则和脚本。\n"
                f"{private}\n原覆写备份会保留，可随时点「还原原覆写」恢复。")
        return MultiSubPlan(ids, keep_private, flatten_private, confirm_note=note,
                            revision=(main, extras, self.script_revision))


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


def sanitize_profile_proxies(raw_bytes, *, label="", reserved_names=()):
    """Keep node settings (including authentication) exclusively in local YAML."""
    from subscription_summary import _display_name
    label = _display_name(label, 0, False)
    used, counters, proxies = set(reserved_names) | _RESERVED, {}, []
    for item in _nodes(_config(raw_bytes)):
        node = {k: v for k, v in item.items() if isinstance(k, str) and k not in _CONFIG_KEYS}
        name = node["name"].strip()
        if re.search(r"(?i)://|(?:password|token|secret|bearer)[=: ]|[\x00-\x1f]", name):
            name = f"节点 {len(proxies) + 1}"
        node["name"] = _unique(name, used, counters, label)
        node["type"] = node["type"].strip()
        proxies.append(node)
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


def validate_mounts(root, payload):
    """Check saved paths again before reusing a marker on a later rules edit."""
    expected = {f"./{DIRECTORY}/sub_{pid}.yaml" for pid in _ids(payload)}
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


def inspect_classic_sources(root, current_profile_id):
    """Use FlClash's local cache only. Never read subscription URL columns."""
    from subscription_summary import _profile_reader
    root = Path(root).absolute()
    guard_store(root)
    with _profile_reader(root) as db:  # mode=ro, query_only=ON, single snapshot
        return read_state(root, db, current_profile_id)


def read_state(root, db, current_profile_id, *, selected=None):
    """Also used under change_override's existing BEGIN IMMEDIATE."""
    from flclash_setup import MARKER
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
            count = sum(1 for _ in _nodes(_config(raw)))
            profile = ClassicProfile(pid, name, count, True, hashlib.sha256(raw).digest())
        except (OSError, ValueError):
            profile = ClassicProfile(pid, name, 0, False, b"")
        profiles.append(profile)
    if current is None:
        raise ValueError("当前主配置已变化，请刷新订阅。")
    schema = db.execute("PRAGMA user_version").fetchone()[0]

    def read_override(mode, sid):
        return read_script(root, sid) if sid is not None and (mode == "script" or schema == 26) else ""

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
    revision = hashlib.sha256((source + "\0" + previous).encode()).digest()
    return ClassicMultiSubState(current_profile_id, tuple(profiles), _ids(payload),
                                payload.get("keepPrivate", True), payload.get("flattenPrivate", False),
                                private, direct, managed, revision)


def _provider_file(root, pid):
    if not _valid_id(pid):
        raise ValueError("订阅编号无效。")
    return _path(root, f"{DIRECTORY}/sub_{pid}.yaml")


def _owned_yaml(pid, raw):
    # The comment identifies our files without placing any metadata inside the
    # proxy document. A later manual edit invalidates the ownership check.
    return f"# FlClashMonitor sub_{pid} {hashlib.sha256(raw).hexdigest()}\n".encode() + raw


def _existing(root, pid):
    path = _provider_file(root, pid)
    try:
        old = _read(path)
    except FileNotFoundError:
        return None
    if old != _owned_yaml(pid, old.partition(b"\n")[2]):
        raise ValueError("同名节点文件不属于监控器或已被外部修改，未覆盖。")
    return old


@dataclass(frozen=True)
class HydrationResult:
    hydrated: dict[str, int] = field(default_factory=dict)
    already_loaded: tuple[str, ...] = ()
    skipped: dict[str, str] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)

    def summary(self):
        # Never copy provider names, configuration text or API errors to the log.
        parts = []
        if self.hydrated:
            parts.append(f"多订阅已载入 {sum(self.hydrated.values())} 个节点。")
        if self.failed or self.skipped:
            reason = next(iter((self.failed or self.skipped).values()))
            parts.append(f"多订阅有 {len(self.skipped) + len(self.failed)} 项未载入。{reason}")
        return "".join(parts)


class _HydrationError(ValueError):
    """Only fixed, non-sensitive messages may be surfaced to the user."""


def _managed_label(name):
    """Accept stage_multisub's optional disambiguators around a safe display name."""
    from subscription_summary import _display_name
    base = re.sub(r"^\[(?:自建|订阅)\] ", "", name)
    base = re.sub(r" \([1-9][0-9]{0,6}\)$", "", base)
    return name not in _RESERVED and _display_name(base, 0, False) == base


def _active_mounts(root, profile_id):
    import flclash_setup as setup
    from local_provider import stamp
    from subscription_summary import _profile_reader

    guard_store(root)
    _, prefs, _ = setup.read_preferences(root)
    with _profile_reader(root) as db:
        state = setup.open_profile(db, prefs)
        profile, mode, sid, schema = state
        if not _valid_id(profile) or (profile_id is not None and (
                not _valid_id(profile_id) or profile_id != profile)):
            raise _HydrationError("当前订阅已变化，请刷新后重试。")
        if sid is None or (mode != "script" and schema != 26):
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
    validate_mounts(root, payload)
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
    ids = {f"./{DIRECTORY}/sub_{pid}.yaml": pid for pid in _ids(payload)}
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


def _reload_file(root, api, name, entry, pid, cache, current):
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
            raise _HydrationError("缓存路径已有外部文件，未覆盖。") from None
        if (plain_path(root, source) and plain_path(root, cache)
                and stat.S_ISREG(s_st.st_mode) and stat.S_ISREG(c_st.st_mode)
                and s_st.st_nlink == 2 and cache.samefile(source)
                and stamp(c_st) == stamp(s_st)):
            retry_if_busy(cache.unlink)
        else:
            raise _HydrationError("缓存路径已有外部文件，未覆盖。")

    before = stamp(source.lstat())
    if pid is not None:
        if _existing(root, pid) is None:
            raise _HydrationError("附加订阅快照缺失，请重新应用多订阅。")
    elif source.is_relative_to(root / DIRECTORY) or not next(_nodes(_config(_read(source))), None):
        raise _HydrationError("自建节点文件无效。")
    if not current():
        raise _HydrationError("运行配置已变化，请刷新后重试。")
    # A profile with only inline nodes may not yet have a provider cache.
    # Create only the validated components, after authenticating the source.
    directory = root / "profiles"
    for part in cache.parent.relative_to(directory).parts:
        if not plain_path(root, directory):
            raise _HydrationError("缓存目录存在链接。")
        directory /= part
        if not os.path.lexists(directory):
            directory.mkdir()
    if not plain_path(root, source) or stamp(source.lstat()) != before or not plain_path(root, directory):
        raise _HydrationError("文件或缓存路径已变化，未覆盖。")
    if os.path.lexists(cache):
        raise _HydrationError("缓存路径已有外部文件，未覆盖。")

    created = None
    linked = False

    def cleanup():
        try:
            expected = created[:2] if created else before[:2]
            owned = plain_path(root, cache) and stamp(cache.lstat())[:2] == expected
        except FileNotFoundError:
            return
        if not owned:
            raise _HydrationError("缓存入口已被替换，未删除外部文件。")
        cache.unlink()

    try:
        # os.link is create-only before freezing writes so every Windows FS driver succeeds.
        os.link(source, cache)
        linked = True
        with _freeze_source_readonly(source):
            if plain_path(root, cache):
                created = stamp(cache.lstat())
            if (not current() or not plain_path(root, source) or not plain_path(root, cache)
                    or not cache.samefile(source) or created != before
                    or cache.lstat().st_nlink != 2):
                raise _HydrationError("节点文件身份已变化。")
            api.request("PUT", "/providers/proxies/" + quote(name, safe=""), timeout=6)
            if not plain_path(root, source) or stamp(source.lstat()) != before:
                raise _HydrationError("刷新期间节点文件已变化。")
    finally:
        # Outside _freeze_source_readonly so NTFS permits unlinking the hardlink.
        if linked:
            for attempt in range(4):
                try:
                    cleanup()
                    break
                except OSError:
                    if attempt == 3:
                        raise _HydrationError("临时硬链接清理失败，请检查本地缓存。") from None
                    time.sleep(.15)


def _file_nodes(rows, name):
    row = rows.get(name) if isinstance(rows, dict) else None
    if isinstance(row, dict) and row.get("vehicleType") == "File" and isinstance(row.get("proxies"), list):
        return row["proxies"]
    return None


def _local_endpoint(settings):
    return bool(local_controller_port(settings.api) and isinstance(settings.secret, str) and settings.secret.strip())


def hydrate_managed_providers(settings, *, root=None, controller=Controller, profile_id=None, valid=lambda: True):
    """Reload empty File vehicles belonging to the active, intact Classic override."""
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
        # A subscription update may have introduced a name collision. The JS
        # skips such a mount, so the rewritten File path alone proves nothing.
        main = _path(root, f"profiles/{state[0]}.yaml")
        main_revision = stamp(main.lstat())
        original = _config(_read(main)).get("proxy-providers") or {}
        if not isinstance(original, dict):
            raise _HydrationError("主配置的提供器记录无效。")
        path = _path(root, "config.yaml")
        revision = stamp(path.lstat())
        raw = _read(path)
        if parse_yaml_controller(raw.decode("utf-8-sig")) != (settings.api, settings.secret):
            raise _HydrationError("运行配置与连接的控制器不匹配。")
        providers = _config(raw).get("proxy-providers")
        if not isinstance(providers, dict):
            raise _HydrationError("运行配置缺少提供器。")
        directory = _path(root, f"profiles/providers/{state[0]}/proxies")
        targets = {}
        for name, cfg in providers.items():
            if isinstance(cfg, dict) and isinstance(cfg.get("path"), str):
                # A private source may have several filtered File vehicles
                # sharing one rewritten path. Never share with a foreign source.
                targets.setdefault(root / cfg["path"], set()).add(entries.get(name, {}).get("path"))
        if controller_backoff(settings, "provider"):
            raise _HydrationError("控制器暂不可用，已暂停刷新提供器。")
        api = controller(settings)
        rows = api.provider_rows(timeout=4)
    except _HydrationError as exc:
        return HydrationResult(failed={"*": str(exc)})
    except Exception:
        return HydrationResult(failed={"*": "无法核实当前订阅、托管覆写或运行配置。"})

    def current():
        if not valid():
            return False
        guard_store(root)
        _, prefs, _ = setup.read_preferences(root)
        with _profile_reader(root) as db:
            return (setup.open_profile(db, prefs) == state
                    and stamp(_path(root, f"profiles/{state[0]}.yaml").lstat()) == main_revision
                    and stamp(_path(root, f"scripts/{state[2]}.js").lstat()) == script_revision
                    and stamp(_path(root, "config.yaml").lstat()) == revision)

    loaded, pending = [], []
    hydrated, skipped, failed = {}, {}, {}
    paused = ""
    deadline = time.monotonic() + 15.0
    for name, entry in entries.items():
        if name in original:
            failed[name] = "来源与主配置重名，请重新应用多订阅。"
            continue
        nodes = _file_nodes(rows, name)
        if nodes is None:
            skipped[name] = "控制器未确认本地文件来源。"
            continue
        if nodes:
            loaded.append(name)
            continue
        if paused:
            skipped[name] = paused
            continue
        if time.monotonic() > deadline:
            paused = "本轮刷新耗时达到上限，其余来源将在下次同步继续。"
            skipped[name] = paused
            continue
        cfg = providers.get(name)
        if (not isinstance(cfg, dict) or cfg.get("type") != "file" or cfg.get("url")
                or cfg.get("filter") != entry.get("filter") or not isinstance(cfg.get("path"), str)):
            failed[name] = "运行配置与托管来源不匹配。"
            continue
        cache = root / cfg["path"]
        try:
            if (cache.parent != directory or not re.fullmatch(r"[0-9a-fA-F]{32}", cache.name)
                    or targets[cache] != {entry["path"]}):
                raise _HydrationError("缓存路径不安全或已有文件，未覆盖。")
            _reload_file(root, api, name, entry, ids.get(entry["path"]), cache, current)
            pending.append(name)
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
        except Exception:
            failed[name] = "节点文件校验或提供器刷新失败。"
    if pending and not paused:
        try:
            rows = api.provider_rows(timeout=4)
        except Exception:
            paused = "无法回读提供器，请稍后刷新。"
    try:
        unchanged = current()
    except Exception:
        unchanged = False
    if not unchanged:
        return HydrationResult(failed={"*": "订阅或控制器配置已变化，请刷新后重试。"})
    for name in pending:
        if paused:
            failed[name] = paused
            continue
        nodes = _file_nodes(rows, name)
        if nodes and all(isinstance(n, dict) and valid_snapshot_name(n.get("name"))
                         and n.get("type") != "Compatible" and n.get("provider-name") in (None, "", name)
                         for n in nodes):
            hydrated[name] = len(nodes)
        else:
            failed[name] = "刷新后未确认有效节点，请检查来源和过滤条件。"
    return HydrationResult(hydrated, tuple(loaded), skipped, failed)


class HydrationGuard:
    """Called under the app's switch lock, after a successful local connection."""

    MAX_RETRIES = 1

    def __init__(self):
        self.key = None
        self.retry_at = None
        self.attempts = 0
        self.managed = False
        self.loaded = False
        self._was_stale = False

    def check(self, settings, *, controller=Controller, root=None, profile_id=None,
              force=False, reconnected=False, valid=lambda: True):
        import flclash_setup as setup
        from local_provider import stamp

        if not _local_endpoint(settings) or not valid():
            return None
        try:
            root = Path(root or setup.find_client_root()).absolute()
        except setup.SetupError:
            return None  # A local Mihomo controller need not belong to FlClash.
        endpoint = hashlib.sha256(repr((settings.api, settings.secret)).encode()).digest()
        try:
            _path(root, "shared_preferences.json")
            _, prefs, _ = setup.read_preferences(root)
            active = prefs["currentProfileId"]
            key = root, active, stamp(_path(root, "config.yaml").lstat()), endpoint
        except (setup.SetupError, OSError, KeyError, TypeError, ValueError):
            active, key = None, (root, None, endpoint)
        fresh_reconnect = bool(reconnected) and not self._was_stale
        if not reconnected:
            self._was_stale = False
        reset = force or fresh_reconnect or key != self.key
        if not reset:
            if self.loaded:
                return None
            if self.retry_at is None or self.attempts > self.MAX_RETRIES or time.monotonic() < self.retry_at:
                return None
        result = hydrate_managed_providers(
            settings, root=root, controller=controller, valid=valid,
            profile_id=profile_id if profile_id is not None else active)
        if valid():
            self.key = key
            self._was_stale = bool(reconnected)
            self.attempts = 1 if reset else self.attempts + 1
            self.loaded = bool(result.hydrated or result.already_loaded) and not (result.failed or result.skipped)
            self.managed = self.loaded or bool(result.skipped or result.failed)
            # One delayed retry per episode allows a just-started core to publish
            # its File vehicles without ever looping indefinitely on broken files.
            if (result.failed or result.skipped) and self.attempts <= self.MAX_RETRIES:
                self.retry_at = time.monotonic() + max(5, controller_backoff(settings, "provider"))
            else:
                self.retry_at = None
        return result


class ProviderBatch(FileBatch):
    """FileBatch's creation rollback uses app_rules.contents (256 KiB max)."""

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
        complete = True
        items = list(reversed(self.done))
        self.done.clear()
        for path, old, new, _ in items:
            try:
                target = _path(self.root, f"{DIRECTORY}/{path.name}")
                if old is None:
                    if _read(target) != new:
                        raise OSError
                    retry_if_busy(target.unlink)
                else:
                    atomic_write(target, old, expected=new)
            except (OSError, ValueError):
                complete = False
        if self.created_dir:
            _remove_empty_directory(self.root)
            self.created_dir = False
        return complete


def other_mounts(root, db, profile):
    """A provider may still be in use by another managed main profile."""
    from flclash_setup import MARKER
    shared = set()
    for (sid,) in db.execute(
            "SELECT DISTINCT p.script_id FROM profiles p WHERE p.id<>? AND p.script_id IS NOT NULL",
            (profile,)):
        if not _valid_id(sid):
            continue
        try:
            source = read_script(root, sid)
            if source.startswith(MARKER):
                shared.update(_ids(extract_multisub_marker(source) or {}))
        except (OSError, ValueError):
            continue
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
            if pid not in keep and _existing(root, pid) is not None:
                retry_if_busy(path.unlink)
        except (OSError, ValueError):
            continue
    _remove_empty_directory(root)


def _confirmed_config(root, profile):
    raw = _read(_path(root, f"profiles/{profile.identity}.yaml"))
    if hashlib.sha256(raw).digest() != profile.digest:
        raise ValueError("订阅内容已变化，请刷新后重新确认。")
    return raw


def stage_multisub(root, state, plan, file_batch):
    """Validate all inputs first, then publish file-only provider snapshots."""
    ids = tuple(plan.extra_profile_ids)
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
    names = {p["name"] for p in _nodes(main)}
    groups = main.get("proxy-groups")
    if isinstance(groups, list):
        names.update(g["name"] for g in groups if isinstance(g, dict) and isinstance(g.get("name"), str))
    from flclash_setup import ROUTES
    names.update(group for _, group, _ in ROUTES)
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
    updates = []
    for profile in extras:
        pid = profile.identity
        label = _unique(profile.name, provider_names, counters, "订阅")
        nodes, raw = sanitize_profile_proxies(_confirmed_config(root, profile),
                                              label=profile.name, reserved_names=names)
        names.update(p["name"] for p in nodes)
        old, new = _existing(root, pid), _owned_yaml(pid, raw)
        if len(new) > LIMIT:
            raise ValueError("节点文件超过 16 MiB。")
        if pid in getattr(file_batch, "shared", ()) and old != new:
            raise ValueError("另一份主配置已挂载同名节点文件，未覆盖。请先还原该配置。")
        updates.append((_provider_file(root, pid), old, new))
        providers[label] = {"type": "file", "path": f"./{DIRECTORY}/sub_{pid}.yaml"}
    for path, old, new in updates:
        file_batch.write(path, old, new)
    return {"profileIds": list(ids), "providers": providers,
            "privateProviders": private, "directRules": direct, "keepPrivate": plan.keep_private,
            "flattenPrivate": plan.flatten_private}

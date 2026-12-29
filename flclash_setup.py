"""Install a reversible profile override using FlClash's local data format."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NamedTuple
import csv
import hashlib
import ctypes
from ctypes import wintypes
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import threading
import time

import requests
import yaml

import classic_multisub
import flclash_runtime
import flclash_tray
import windows_listeners
import resident_sources
from windows_listeners import client_owners as _listener_owners
from app_rules import FileBatch
from file_ops import atomic_write, retry_if_busy
from monitor import (
    PROTECTED_DEFAULT_GROUPS, ROUTE_SPECS, Controller, Settings, candidate_pool, group_policy,
    local_controller_port, members, parse_yaml_controller, route_cooldown_remaining, route_domain_conflicts,
    route_group_options, nested_node, _nested_choices,
)


SCRIPT_NAME = "FlClash双出站覆写脚本.js"
LABEL = "FlClash 节点监控 · 六路分流"
LEGACY_LABELS = ("FlClash 节点监控 · 双出站", "FlClash 节点监控 · 三路分流", "FlClash 节点监控 · 五路分流")
MARKER = "// FlClashMonitor profile override "
CONTENT_HASH = "// FlClashMonitor sha256 "
SELECTION_HASH = "// FlClashMonitor selection backup "
ROUTES = (
    ("antigravity", "Antigravity 出站", 17890),
    ("codex", "Codex 出站", 17891),
    ("claude", "Claude 出站", 17892),
    ("muse", "Muse 出站", 17893),
)
LISTENER_SLOT = {
    "antigravity": "google",
    "codex": "codex",
    "claude": "claude",
    "muse": "muse",
}
CONTROLLER = "127.0.0.1:9090"
SCHEMA_VERSIONS = (23, 26, 27)


def active_script_id(mode, script_id, schema):
    """FlClash 0.9.4+ runs the linked script even with the old 'standard' flag.

    The v27 migration adds profiles.trust_inbounds. It neither changes the
    script linkage nor grants the monitor permission to change that flag.
    """
    return script_id if mode == "script" or schema in (26, 27) else None


class SelectionRestore(Enum):
    NO_BACKUP = "no_backup"
    RESTORED = "restored"
    UNVERIFIED = "unverified"

    def __bool__(self):
        # Compatibility for older callers. New code distinguishes all three outcomes.
        return self is not SelectionRestore.UNVERIFIED


class SetupError(ValueError):
    pass


class ClientChanged(SetupError):
    """A different profile or process must not receive a pending Start command."""


class ClientExited(SetupError):
    """The original GUI is gone. The owner must restore it even if setup cannot continue."""


@contextmanager
def offline_lock(root, *, cancel=None, wait=0):
    import msvcrt

    # FlClash uses an exclusive LockFileEx range starting at byte zero.
    with (root / "FlClash.lock").open("a+b") as lock:
        lock.seek(0)
        deadline = time.monotonic() + wait
        while True:
            if cancel is not None and cancel.is_set():
                raise InterruptedError
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise BlockingIOError("FlClash 仍占用配置锁，本次未改写。") from exc
                time.sleep(.12)
        try:
            with flclash_tray.profile_switch():
                yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


# Set only by the independent executable inside its single-instance lock.
local_backend = None


def find_root():
    if local_backend is not None:
        return local_backend.engine_root
    return find_client_root()


def find_client_root():
    """Actual FlClash location, also for an explicit, read-only snapshot import."""
    root = flclash_runtime.client_root()
    if root and (root / "database.sqlite").is_file() and (root / "shared_preferences.json").is_file():
        return root
    raise SetupError("未找到 FlClash 本地数据。请先启动 FlClash 并选择订阅，或使用手动复制入口。")


def find_executable():
    import winreg

    paths = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\flclash\shell\open\command") as key:
            command = winreg.QueryValueEx(key, "")[0]
        match = re.match(r'^\s*"([^"]+)"', os.path.expandvars(command))
        if match:
            paths.append(Path(match[1]))
    except OSError:
        pass
    paths.extend(Path(os.environ[key]) / "FlClash" / "FlClash.exe"
                 for key in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(key))
    if os.environ.get("LOCALAPPDATA"):
        paths.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "FlClash" / "FlClash.exe")
    valid = [p.resolve() for p in paths if p.is_absolute() and p.name.lower() == "flclash.exe"
             and not str(p).startswith("\\\\") and p.is_file() and p.resolve().name.lower() == "flclash.exe"]
    if len(set(valid)) > 1:
        # A stale URL protocol registration may point to an older installation.
        running = {_process_path(pid) for pid in _tasklist_pids().get("flclash.exe", ())}
        if len(running) == 1 and running.issubset(valid):
            return running.pop()
    return next(iter(valid), None)


def read_preferences(root):
    return _decode_preferences(retry_if_busy((root / "shared_preferences.json").read_bytes))


def _decode_preferences(raw):
    prefs = json.loads(raw.decode("utf-8-sig"))
    config = json.loads(prefs["flutter.config"])
    patch = config["patchClashConfig"]
    if not isinstance(patch, dict):
        raise SetupError("FlClash 的控制器设置格式与当前支持的版本不一致，请使用手动复制入口。")
    address = patch.get("external-controller", "") or CONTROLLER
    port = local_controller_port("http://" + str(address))
    if not port or not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]+", str(address)):
        raise SetupError("自动配置仅支持本机控制器，请核对 FlClash 的监听地址。")
    if port in {route[2] for route in ROUTES}:
        raise SetupError("控制器与专用监听端口冲突，请先调整控制器端口。")
    if not isinstance(patch.get("secret", ""), str):
        raise SetupError("控制器凭据格式异常，已停止自动配置。")
    return prefs, config, patch


def runtime_controller(root, raw, *, config=None, profile=None, revision=None):
    """Resolve FlClash's controller without treating a conflicting YAML as blank.

    New FlClash builds pass HostSettings to the core separately. A running
    config.yaml can therefore have *both* controller fields explicitly empty.
    Only use the same store's enabled loopback endpoint for that exact shape.
    A missing, partially written or non-local endpoint must not pick up a
    credential from another source.
    """
    accepted = isinstance(revision, flclash_runtime.Accepted)
    explicit = parse_yaml_controller(raw)
    if explicit != ("", ""):
        if accepted:
            return "", ""
        return explicit
    try:
        if config is None:
            config = classic_multisub._config(raw.encode("utf-8"))
        return host_controller(root, separate_host_port(raw, config, revision), profile, revision)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return explicit


def separate_host_port(raw, config, revision=None):
    """Return only the non-secret mixed port for the split HostSettings format."""
    if any(config.get("external-controller-" + kind) for kind in ("tls", "unix", "pipe")):
        return None
    keys = re.findall(r"""^["']?(external-controller|secret|mixed-port)["']?\s*:""", raw, re.MULTILINE)
    if isinstance(revision, flclash_runtime.Accepted):
        # Concord removes host-owned keys entirely from the verified profile.
        if ("external-controller" in config or "secret" in config
                or keys.count("mixed-port") > 1):
            return None
        if revision.mixed_port is not None:
            return revision.mixed_port or None
    elif (config.get("external-controller") != "" or config.get("secret") != ""
          or sorted(keys) != ["external-controller", "mixed-port", "secret"]):
        return None
    port = config.get("mixed-port")
    return port if type(port) is int and 0 < port <= 65535 else None


def host_controller(root, port, profile, revision=None):
    """Check separately stored HostSettings again when using cached metadata."""
    if type(port) is not int or not 0 < port <= 65535:
        return "", ""
    classic_multisub.guard_store(root)
    _, prefs, patch = read_preferences(root)
    active = prefs.get("currentProfileId")
    secret = patch.get("secret")
    # read_preferences permits only a local TCP controller and rejects the
    # four dedicated listeners. Do not force legacy custom ports to 9090.
    address = patch.get("external-controller")
    if isinstance(revision, flclash_runtime.Accepted):
        if ((revision.profile is not None and active != revision.profile)
                or not revision.address or address != revision.address):
            return "", ""
    if (not classic_multisub._valid_id(active) or (profile is not None and profile != active)
            or not address
            or not isinstance(secret, str) or not secret.strip()
            or type(patch.get("mixed-port")) is not int or patch["mixed-port"] != port):
        return "", ""
    return "http://" + address, secret


def applied_host(root):
    api, secret, ports = discovery_endpoints(root)
    return api, secret, ports[0]


def discovery_endpoints(root, *, legacy=False):
    """Single source for automatic controller and update-proxy discovery."""
    revision = flclash_runtime.revision(root)
    accepted = isinstance(revision, flclash_runtime.Accepted)
    if not accepted and not legacy:
        raise SetupError("正在等待 FlClash 确认本次运行配置。")
    content = flclash_runtime.read(root, revision, profile=revision.profile if accepted else None, discovery=True)
    raw = content.decode("utf-8-sig")
    api, secret = parse_yaml_controller(raw)
    if accepted and (api or secret):
        raise SetupError("运行记录与主机的控制器设置不一致。")
    if not accepted and api:
        # Older clients kept their controller in YAML, independent of HostSettings.
        if not local_controller_port(api):
            raise SetupError("请核对 FlClash 本地控制器。")
        fields = dict(re.findall(r"^(mixed-port|port)\s*:\s*(\d{1,5})[ \t]*(?:#.*)?\r?$", raw, re.M))
        ports = tuple(int(fields[k]) for k in ("mixed-port", "port") if k in fields and 0 < int(fields[k]) <= 65535)
    else:
        config = classic_multisub._config(content)
        port = separate_host_port(raw, config, revision)
        api, secret = host_controller(root, port, None, revision)
        ports = (port,)
    if not api or flclash_runtime.revision(root) != revision:
        raise SetupError("请核对 FlClash 的本地控制器与混合端口。")
    return api, secret, ports


def write_atomic(path, value, **options):
    atomic_write(path, value if isinstance(value, bytes) else value.encode("utf-8"), **options)


def encode_preferences(prefs, config):
    prefs["flutter.config"] = json.dumps(config, ensure_ascii=False)
    return json.dumps(prefs, ensure_ascii=False)


def open_profile(db, config):
    # Check the migration version before modifying FlClash's own database.
    schema = db.execute("PRAGMA user_version").fetchone()[0]
    if schema not in SCHEMA_VERSIONS:
        raise SetupError(f"尚未适配 FlClash 数据格式（数据库版本 {schema}）。请先用手动复制入口，原配置未修改。")
    profile = config.get("currentProfileId")
    if type(profile) is not int:
        raise SetupError("请先在 FlClash 选中要使用的订阅。")
    row = db.execute("SELECT type, extend_type, script_id FROM profiles WHERE id=?", (profile,)).fetchone()
    if not row or row[0] not in ("file", "url") or row[1] not in ("standard", "script"):
        raise SetupError("请先选中已加载的 URL 或文件订阅。")
    return profile, row[1], row[2], schema


def _check_restore_target(preview, state, restore, current, previous):
    """Bind the destructive action to the exact managed and original overrides shown."""
    recipients = getattr(preview.resident, "recipients", ())
    first = recipients[0] if recipients else None
    if (not restore or not preview.managed or preview.current_profile_id != state[0]
            or (first and (first.profile, first.mode, first.sid, first.schema) != state)
            or preview.script_revision != classic_multisub.script_revision(current, previous)):
        raise SetupError("主订阅或覆写已变化，未执行还原。请刷新后核对要还原的主订阅。")


def check_current_profile(root, *, restore=False, managed_only=False, restore_preview=None):
    """Catch recoverable setup errors while FlClash is still running."""
    _, config, _ = read_preferences(root)
    db_path = root / "database.sqlite"
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        state = open_profile(db, config)
        baseline, previous = inspect_profile(db, root, state, restore=restore, managed_only=managed_only)
        if restore_preview is not None:
            current = classic_multisub.read_script(root, state[2]) if baseline is not None else ""
            _check_restore_target(restore_preview, state, restore, current, previous)
        if not restore and legacy_route_template(previous):
            _check_legacy_input((root / "profiles" / f"{state[0]}.yaml").read_bytes())
        if baseline is not None and not restore:
            profile, _, script_id, _ = state
            source = (root / "scripts" / f"{script_id}.js").read_text(encoding="utf-8-sig")
            records, _ = _previous_selections(root, profile, script_id, source)
            if records and _read_selections(db, profile) is None:
                raise SetupError("订阅选点格式无法识别，已停止应用。仍可还原订阅覆写。")
        return state


@dataclass(frozen=True)
class SelectionSnapshot:
    profile: tuple
    stamp: tuple
    choices: dict
    previous: dict


def _profile_stamp(root, profile):
    stat = (root / "profiles" / f"{profile}.yaml").stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate keys")
    return result


def _read_selections(db, profile):
    """Supported FlClash builds use a JSON string map. Do not coerce other formats."""
    if not any(row[1] == "selected_map" for row in db.execute("PRAGMA table_info(profiles)")):
        return None
    row = db.execute("SELECT selected_map FROM profiles WHERE id=?", (profile,)).fetchone()
    if not row or not isinstance(row[0], str):
        return None
    try:
        data = json.loads(row[0], object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or any(not isinstance(value, str) for value in data.values()):
        return None
    return data


def _selection_groups(settings):
    bindings = settings.known_bindings
    for slot in LISTENER_SLOT.values():
        group = bindings.get(slot)
        if (group and group not in ("DIRECT", "GLOBAL", *PROTECTED_DEFAULT_GROUPS)
                and list(bindings.values()).count(group) == 1):
            yield slot, group


def require_other_group(settings, live):
    if settings.known_bindings["other"] not in route_group_options(live, "other"):
        raise SetupError("当前订阅未找到可用的「其他流量」策略组。请刷新节点，在「设置 → 分流」重新选择已有组或 DIRECT。")


def capture_selections(root, settings, expected_profile, *, controller=Controller, seed_groups=None):
    """Capture only the existing dedicated exits. Never choose or probe a new one.

    The running monitor persists confirmed changes separately. Its override
    worker may seed missing selections, never replace a conflicting native pick.
    """
    policies = {group: group_policy(settings, group) for _, group in _selection_groups(settings)}
    if not any(policy["regions"] for policy in policies.values()):
        return None, ""
    _, config, patch = read_preferences(root)
    if (not patch.get("external-controller") or not patch.get("secret")
            or patch["secret"] != settings.secret or
            local_controller_port("http://" + patch["external-controller"]) != local_controller_port(settings.api)):
        return None, "未确认本订阅控制器，未同步启动选点。"
    with closing(sqlite3.connect((root / "database.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        if open_profile(db, config) != expected_profile:
            raise SetupError("订阅已变化，本次未写入。请重新确认后再应用。")
        stamp = _profile_stamp(root, expected_profile[0])
        before = _read_selections(db, expected_profile[0])
    if before is None:
        return None, "无法识别订阅选点记录，已保持原样。"
    try:
        live = controller(settings).proxies()
    except (OSError, ValueError, KeyError, TypeError, requests.RequestException):
        return None, "未读到覆写前的实际出口，未同步启动选点。"
    require_other_group(settings, live)
    choices = {g: node for g, node in current_selection_choices(settings, live).items()
               if g in policies and policies[g]["regions"]
               and (seed_groups is None or (g in seed_groups and before.get(g) in (None, node)))}
    if not choices:
        return None, "当前节点未能确认为候选节点，未改写启动选点。"
    return SelectionSnapshot(expected_profile, stamp, choices,
                             {group: before.get(group) for group in choices}), ""


def current_selection_choices(settings, live, *, manual=None):
    """A pause blocks passive memory writes, not a verified manual choice."""
    if settings.paused and not manual:
        return {}
    choices = {}
    bindings = settings.known_bindings
    conflicts = route_domain_conflicts(settings)
    for slot, group in bindings.items():
        if (slot == "domestic" or not group or group in ("DIRECT", "GLOBAL", "REJECT")
                or list(bindings.values()).count(group) != 1 or slot in conflicts
                or route_cooldown_remaining(settings, slot)):
            continue
        item = live.get(group)
        if not isinstance(item, dict) or str(item.get("type", "")).lower() != "selector":
            continue
        node = item.get("now")
        if settings.paused and manual.get(group) != node:
            continue
        node_info = live.get(node) if isinstance(node, str) else None
        if (not isinstance(node_info, dict) or not isinstance(node_info.get("type"), str) or not node_info["type"]
                or not isinstance(item.get("all"), (list, tuple))):
            continue
        policy = group_policy(settings, group)
        if policy.get("awaiting_initial_regions") or policy["pinned_node"] not in ("", node):
            continue
        pool = candidate_pool(live, group, policy)
        if (manual and manual.get(group) == node and not policy["pinned_node"]
                and (nested_node(live, group, settings)
                     or (not pool.regions and not policy["auto_switch_enabled"] and node in pool.members))):
            # Remember only an explicit verified parent pick, never the child's
            # own A/B state, and never infer a new pool from a passive snapshot.
            choices[group] = node
            continue
        # Legacy bindings without a region policy can still remember a direct
        # selection. An explicitly emptied pool never inherits an exit.
        if pool.state != "inside" and (pool.regions or group in settings.group_policies
                                       or group in settings.group_regions or node not in pool.members):
            continue
        choices[group] = node
    return choices


def _selection_profile(settings, config, patch):
    address = patch.get('external-controller') or CONTROLLER
    profile = config.get('currentProfileId')
    if (type(profile) is not int or not local_controller_port(settings.api)
            or settings.api.rstrip('/').lower() != 'http://' + address.lower()
            or patch.get('secret', '') != settings.secret):
        raise SetupError('未确认本地控制器和订阅，未保存选点。')
    return profile


class _SelectionOrigin(NamedTuple):
    root: Path
    profile: int
    revision: tuple
    api: str
    secret_digest: bytes
    selected: dict

    def __repr__(self):
        return "<selection origin>"


def _selection_identity(settings, root):
    _, config, patch = read_preferences(root)
    profile = _selection_profile(settings, config, patch)
    return (root, profile, _profile_stamp(root, profile), settings.api,
            hashlib.sha256(settings.secret.encode('utf-8')).digest())


def selection_origin(settings, root=None):
    """Capture before the controller read and verify again inside the write transaction."""
    try:
        root = root or find_root()
        identity = _selection_identity(settings, root)
        uri = (root / "database.sqlite").absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.08)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
            before = _read_selections(db, identity[1])
        if before is None:
            return None
        return _SelectionOrigin(*identity, {g: before.get(g) for g in settings.known_bindings.values()})
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, sqlite3.Error):
        return None


def remember_current_selections(root, settings, live, *, expected=None, groups=None, confirmed=(), manual=None):
    """Persist verified concrete picks into FlClash's native selected_map.

    FlClash disables core-side selection persistence; selected_map is its normal
    restart source. Best effort: a busy database never interrupts monitoring.
    """
    explicit = {g: n for g, n in (manual or {}).items() if expected is not None and g in confirmed}
    choices = current_selection_choices(settings, live, manual=explicit)
    if groups is not None:
        choices = {g: n for g, n in choices.items() if g in groups}
    if not choices:
        return False
    try:
        db_path = root / "database.sqlite"
        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=rw", uri=True,
                                     timeout=0.08, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                if expected is not None:
                    if _selection_identity(settings, root) != expected[:5]:
                        db.rollback()
                        return False
                    config = {"currentProfileId": expected[1]}
                else:
                    _, config, patch = read_preferences(root)
                    _selection_profile(settings, config, patch)
                profile = open_profile(db, config)[0]
                before = _read_selections(db, profile)
                if before is None:
                    db.rollback()
                    return False
                after = dict(before)
                # The profile file stamp does not change on native manual picks.
                # Compare each selector against its own pre-GET value while the
                # database is locked. A passive GET may only fill a missing pick.
                baseline = getattr(expected, "selected", {})
                for group, node in choices.items():
                    if expected is not None and (group not in baseline or before.get(group) != baseline[group]):
                        continue
                    if group not in before or (group in confirmed and group in baseline):
                        after[group] = node
                complete = all(after.get(g) == n for g, n in choices.items())
                if after == before:
                    db.rollback()
                    return complete
                if expected is not None and _selection_identity(settings, root) != expected[:5]:
                    db.rollback()
                    return False
                db.execute("UPDATE profiles SET selected_map=? WHERE id=?",
                           (json.dumps(after, ensure_ascii=True, separators=(",", ":")), profile))
                db.commit()
                return complete
            except BaseException:
                db.rollback()
                raise
    except (OSError, sqlite3.Error, SetupError, ValueError, TypeError, KeyError, OverflowError):
        return False


def selection_feedback(settings, snapshot, live):
    """Report only what was observed after reload, without exposing node names."""
    confirmed, outside, unavailable, changed, unknown = [], [], [], [], []
    for slot, group in _selection_groups(settings):
        name = ROUTE_SPECS[slot]["title"]
        pool = candidate_pool(live, group, group_policy(settings, group))
        target = snapshot.choices.get(group) if snapshot else None
        if pool.state == "outside":
            outside.append(name)
        elif pool.state in ("unavailable", "indirect", "pending"):
            unavailable.append(name)
        elif target and pool.current == target:
            confirmed.append(name)
        elif target:
            changed.append(name)
        elif pool.state == "inside":
            unknown.append(name)
    messages = []
    if confirmed:
        messages.append("已确认保留原节点 · " + "、".join(confirmed))
    if changed:
        messages.append("原节点未恢复，请核对 · " + "、".join(changed))
    if unknown:
        messages.append("未记录原节点，当前节点在候选范围内 · " + "、".join(unknown))
    if outside:
        messages.append("当前节点不在候选范围内 · " + "、".join(outside) + "。可在对应组双击候选节点。")
    if unavailable:
        messages.append("候选地区或节点待核对 · " + "、".join(unavailable))
    return "\n".join(messages)


def inspect_profile(db, root, state, *, restore, managed_only=False):
    """The same checks run before shutdown and again inside the write transaction."""
    profile, mode, script_id, schema = state
    effective = active_script_id(mode, script_id, schema)
    baseline, previous = previous_override(db, root, profile, effective, check_content=not restore)
    if managed_only and baseline is None:
        raise SetupError("当前订阅没有可确认的托管覆写，本次未修改。请核对订阅，首次配置请手动选择「应用六路分流」。")
    if restore and baseline is None:
        raise SetupError("当前订阅没有本程序创建的覆写。")
    if baseline is not None:
        original = active_script_id(*baseline, schema)
        nested, previous = previous_override(db, root, profile, original)
        if nested is not None:
            raise SetupError("原始覆写包含重复托管记录，已停止修改。")
        if not restore and db.execute("SELECT 1 FROM profiles WHERE script_id=? AND id<>?",
                                      (script_id, profile)).fetchone():
            raise SetupError("此覆写被多个订阅共用，已停止修改，避免影响其他订阅。")
    raw_profile = root / "profiles" / f"{profile}.yaml"
    if not restore and (not raw_profile.is_file() or not raw_profile.stat().st_size):
        raise SetupError("当前订阅还没有配置内容，请先在 FlClash 更新订阅。")
    return baseline, previous


def previous_override(db, root, profile, script_id, *, check_content=False):
    if script_id is None:
        return None, ""
    row = db.execute("SELECT label FROM scripts WHERE id=?", (script_id,)).fetchone()
    if not row:
        raise SetupError("原订阅关联的覆写脚本记录缺失，请检查 FlClash 覆写设置。")
    source = classic_multisub.read_script(root, script_id)
    header = source.split("\n", 1)[0]
    if row[0] in (LABEL, *LEGACY_LABELS) and header.startswith(MARKER):
        saved = json.loads(header[len(MARKER):])
        if (not isinstance(saved, list) or len(saved) != 3 or saved[0] != profile or
                saved[1] not in ("standard", "script") or
                (saved[2] is not None and type(saved[2]) is not int)):
            raise SetupError("现有分流覆写属于另一个订阅或还原记录已损坏，请先在 FlClash 检查覆写设置。")
        if saved[2] == script_id:
            raise SetupError("覆写还原记录指向自身，已停止修改。")
        if check_content:
            check_managed_copy(source)
        return tuple(saved[1:]), ""
    if header.startswith(MARKER) or row[0] in (LABEL, *LEGACY_LABELS):
        raise SetupError("现有覆写的归属或还原记录不完整，已停止修改。")
    return None, source


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _selection_backup(root, profile, script_id, digest):
    return root / f"flclashmonitor-selection-{profile}-{script_id}-{digest}.json"


def _previous_selections(root, profile, script_id, source):
    # Read only a local, content-addressed backup referenced by our intact script.
    if not source or not managed_copy_unchanged(source):
        return {}, None
    parts = source.split("\n", 3)
    line = parts[2] if len(parts) > 2 else ""
    if not line.startswith(SELECTION_HASH):
        return {}, None
    digest = line[len(SELECTION_HASH):]
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise SetupError("启动选点备份标记无效，已停止修改。")
    path = _selection_backup(root, profile, script_id, digest)
    try:
        if path.is_symlink():
            raise ValueError
        text = path.read_text(encoding="utf-8")
        records = json.loads(text, object_pairs_hook=_unique_keys)
        if (_digest(text) != digest or not isinstance(records, dict) or any(
                not isinstance(pair, list) or len(pair) != 2 or
                (pair[0] is not None and not isinstance(pair[0], str)) or
                not isinstance(pair[1], str) or not re.fullmatch("[0-9a-f]{64}", pair[1])
                for pair in records.values())):
            raise ValueError
    except (OSError, ValueError, RecursionError) as exc:
        raise SetupError("启动选点备份缺失或损坏，未覆盖订阅选点。可先还原订阅覆写。") from exc
    return records, path


def _selection_targets(source):
    """Only allow exact bindings from our four dedicated selector slots."""
    # Ignore comments in the independently authored script appended by
    # merged_script. Our binding constants precede the first main function.
    source = source.partition("\nfunction main(config) {")[0]
    targets = set()
    for slot in LISTENER_SLOT.values():
        key = f"MONITOR_{slot.upper()}_TARGET"
        matches = re.findall(rf"/\* {key} \*/(.*?)/\* {key}_END \*/", source)
        if len(matches) != 1:
            continue
        try:
            group = json.loads(matches[0])
        except ValueError:
            continue
        if isinstance(group, str) and group and group not in ("DIRECT", "GLOBAL", *PROTECTED_DEFAULT_GROUPS):
            targets.add(group)
    return targets


def _sync_selections(db, root, state, previous, script, snapshot):
    """Compare before writing or undoing. Caller owns the offline transaction."""
    profile, _, script_id, _ = state
    records, old_path = _previous_selections(root, profile, script_id, previous)
    if not records and not snapshot:
        return {}, old_path
    before = _read_selections(db, profile)
    if before is None:
        raise SetupError("订阅选点格式已变化，未改动启动选点。")
    if snapshot and (state != snapshot.profile or snapshot.stamp != _profile_stamp(root, profile)
                     or any(before.get(group) not in (value, snapshot.choices.get(group))
                            for group, value in snapshot.previous.items())):
        raise SetupError("保存期间订阅或已选节点发生变化，未写入。请核对后重试。")
    targets = _selection_targets(script)
    original_targets = _selection_targets(previous or "")
    after, kept = dict(before), {}
    for group, (original, assigned) in records.items():
        if group not in original_targets or group not in before or _digest(before[group]) != assigned:
            continue  # Later user changes always win.
        if group in targets:
            kept[group] = [original, assigned]
        elif original is None:
            after.pop(group)
        else:
            after[group] = original
    if snapshot:
        for group, node in snapshot.choices.items():
            if group not in targets or group not in snapshot.previous or node == before.get(group):
                continue
            original = kept[group][0] if group in kept else before.get(group)
            if original == node:
                kept.pop(group, None)
            else:
                kept[group] = [original, _digest(node)]
            after[group] = node
    if before != after:
        db.execute("UPDATE profiles SET selected_map=? WHERE id=?",
                   (json.dumps(after, ensure_ascii=True, separators=(",", ":")), profile))
    return kept, old_path


def _remove_written_script(path, expected):
    def remove():
        try:
            if path.is_symlink() or path.read_bytes() != expected:
                raise OSError("脚本已更改，已保留文件")
            path.unlink(missing_ok=True)
        except FileNotFoundError:
            return

    retry_if_busy(remove)


def _discard_backup(path):
    if path is not None:
        try:
            retry_if_busy(lambda: path.unlink(missing_ok=True))
        except OSError:
            pass  # A leftover backup must not roll back a committed profile.


# Only complete, unmodified routing templates may be superseded. The original
# script ID still belongs to the profile backup and is restored verbatim.
# These are SHA-256 hashes of LF-normalized script text, not subscription data.
_OLD_ROUTING_TEMPLATES = frozenset({
    "ca40e907db35da61d4046fd41a06f8cc77d67c37064e654b46fe7b8aab6fd132",  # original two-port script
    "8d67f740add6bcaf83b07599621a3d4991896b0a40ed6e911dba320e57640bbe",  # d6f21d8
    "8117ae8b6338f7f53c22d9322a7343a2af9a610b9f898d6296383dab2024609d",  # add5fe6
    "f3c5d6ad5f2a0b145e13592aac246ce20c9705a88ce1f2e99f270b89d5ee90c4",  # 72161b6
    "d442a5097b99874ce6605dd9c26f2f8e41571f964ffdc35b1948072e63619cad",  # 2def61f
    "fd32be418b01522d766adce311e502dab6c95f12c786a2a8bf0723a33f99fe8c",  # 43071c2
    "246580c314f6e04f5f1b63db83a8779655a35011e5bc955fea140850d9072065",  # 454e3ed
    "518bd97d22655e9d510332d738276ca6cd8e644ac97223fa3900bb9b8a422bdd",  # df0dd02
})


def legacy_route_template(source):
    normalized = source.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    return bool(normalized) and _digest(normalized) in _OLD_ROUTING_TEMPLATES


def _legacy_pair(listeners):
    """A diagnostic symptom, never a reason to claim an arbitrary listener."""
    if not isinstance(listeners, list) or len(listeners) != 2:
        return False
    for name, proxy, port in ROUTES[:2]:
        expected = {"name": name, "type": "http", "listen": "127.0.0.1", "port": port, "proxy": proxy}
        if not any(isinstance(item, dict) and item.get("allow-lan", False) is False
                   and {k: v for k, v in item.items() if k != "allow-lan"} == expected for item in listeners):
            return False
    return True


def _check_legacy_input(raw):
    """Do not claim or modify a subscription's own ports or routing tables."""
    try:
        profile = yaml.safe_load(raw)
    except (yaml.YAMLError, RecursionError) as exc:
        raise SetupError("无法核对原订阅的监听器，已停止升级旧覆写。") from exc
    if not isinstance(profile, dict) or not (profile.get("proxies") or profile.get("proxy-providers")):
        raise SetupError("原订阅中没有可用节点或节点提供器，已停止升级旧覆写。")
    listeners = profile.get("listeners")
    sub_rules = profile.get("sub-rules")
    if listeners is not None and not isinstance(listeners, list):
        raise SetupError("原订阅的监听器格式不受支持，已停止升级旧覆写。")
    if sub_rules is not None and (not isinstance(sub_rules, dict)
                                  or {"codex-routing", "monitor-domestic-routing"}.intersection(sub_rules)):
        raise SetupError("原订阅存在同名或无法核对的子规则，未覆盖。请先检查订阅。")
    reserved = {port for _, _, port in ROUTES}
    names = {name for name, _, _ in ROUTES}
    try:
        conflict = any(int(profile.get(k) or 0) in reserved for k in
                       ("port", "mixed-port", "socks-port", "redir-port", "tproxy-port"))
        conflict |= any(not isinstance(item, dict) or int(item.get("port") or 0) in reserved
                        or item.get("name") in names for item in listeners or [])
    except (TypeError, ValueError, OverflowError):
        conflict = True
    if conflict:
        raise SetupError("原订阅的监听器与 17890–17893 或专用入口同名冲突，未覆盖。请先检查订阅。")


def _upgrade_stamp(root, state, previous, managed):
    if not (legacy_route_template(previous) and managed and managed_copy_unchanged(managed)):
        return ""
    wrapper = "const monitorPrevious = (() => {\n" + previous + "\nreturn main;\n})();\n"
    if wrapper not in managed:
        return ""
    source = root / "profiles" / f"{state[0]}.yaml"
    if source.is_symlink():
        return ""
    raw = source.read_bytes()
    _check_legacy_input(raw)
    profile_digest = hashlib.sha256(raw).hexdigest()
    return _digest(json.dumps(state) + profile_digest + _digest(managed))


def pending_legacy_upgrade(root, settings):
    """Bind the old pair to this controller, subscription and intact managed copy."""
    if not local_controller_port(settings.api):
        return ""
    revision = flclash_runtime.revision(root)
    raw = flclash_runtime.read(root, revision).decode("utf-8-sig")
    api, secret = runtime_controller(root, raw, revision=revision)
    if (local_controller_port(api) != local_controller_port(settings.api) or not secret
            or secret != settings.secret):
        return ""
    runtime = yaml.safe_load(raw)
    if not isinstance(runtime, dict) or not _legacy_pair(runtime.get("listeners")):
        return ""
    routes = runtime.get("sub-rules")
    if routes is not None and (not isinstance(routes, dict) or "codex-routing" in routes):
        return ""
    _, config, patch = read_preferences(root)
    if (patch.get("secret") != secret
            or local_controller_port("http://" + str(patch.get("external-controller"))) != local_controller_port(api)):
        return ""
    with closing(sqlite3.connect((root / "database.sqlite").as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        state = open_profile(db, config)
        baseline, previous = inspect_profile(db, root, state, restore=False, managed_only=True)
        if not baseline or not legacy_route_template(previous):
            return ""
        managed = (root / "scripts" / f"{state[2]}.js").read_text(encoding="utf-8-sig")
        return _upgrade_stamp(root, state, previous, managed)


def legacy_upgrade_evidence(settings):
    """Unknown ownership or unreadable local data must not enable a repair."""
    if local_backend is not None:
        return ""
    if not local_controller_port(settings.api):
        return ""
    try:
        return pending_legacy_upgrade(find_root(), settings)
    except (OSError, TypeError, KeyError, ValueError, SetupError, sqlite3.Error, yaml.YAMLError, RecursionError):
        return ""


def merged_script(profile, mode, script_id, previous, script, *, selection_hash=""):
    header = MARKER + json.dumps([profile, mode, script_id]) + "\n"
    # Running an old standalone template first creates two fixed listeners.
    # The new template rightly rejects these as unowned. Skip only a known
    # predecessor, preserving all unknown/custom code and all collision guards.
    if previous and legacy_route_template(previous) and "MONITOR_MUSE_TARGET" in script and "codex-routing" in script:
        previous = ""
    body = script if not previous else (
        "const monitorAddRoutes = (() => {\n" + script + "\nreturn main;\n})();\n"
        "const monitorPrevious = (() => {\n" + previous + "\nreturn main;\n})();\n"
        "function main(config) {\n"
        "  const input = JSON.parse(JSON.stringify(config));\n"
        "  const result = monitorPrevious(input);\n"
        "  const apply = (output) => monitorAddRoutes(output == null ? input : output);\n"
        '  return result && typeof result.then === "function" ? result.then(apply) : apply(result);\n'
        "}\n"
    )
    if selection_hash:
        body = SELECTION_HASH + selection_hash + "\n" + body
    checksum = hashlib.sha256((header + body).encode("utf-8")).hexdigest()
    return header + CONTENT_HASH + checksum + "\n" + body


def managed_copy_unchanged(source):
    header, _, payload = source.partition("\n")
    checksum, _, body = payload.partition("\n")
    expected = hashlib.sha256((header + "\n" + body).encode("utf-8")).hexdigest()
    return header.startswith(MARKER) and checksum == CONTENT_HASH + expected


def check_managed_copy(source):
    # Old installations have a marker but no hash. Keep their migration path.
    if source.partition("\n")[2].startswith(CONTENT_HASH) and not managed_copy_unchanged(source):
        raise SetupError("监控器生成的脚本已在外部修改。请先备份改动并还原订阅，避免覆盖手动修改。")


def inject_legacy_managed_rules(script, source):
    """Migrate only explicitly marked rules from our previous managed script."""
    if not source:
        return script, True

    malformed = False

    def marker(name, default):
        nonlocal malformed
        end_name = name.replace("_START", "") + "_END"
        match = re.search(rf"/\* {re.escape(name)} \*/(.*?)/\* {re.escape(end_name)} \*/",
                          source, flags=re.S)
        if not match:
            malformed |= name in source or end_name in source
            return default
        if source.count(f"/* {name} */") != 1 or source.count(f"/* {end_name} */") != 1:
            malformed = True
            return default
        try:
            return json.loads(match.group(1))
        except (TypeError, ValueError):
            malformed = True
            return default

    if "MONITOR_DOMESTIC_START" not in source:
        return script, False
    domestic = marker("MONITOR_DOMESTIC_START", [])
    codex = marker("MONITOR_CODEX_START", [])
    claude = marker("MONITOR_CLAUDE_START", [])
    muse = marker("MONITOR_MUSE_START", [])
    google = marker("MONITOR_GOOGLE_TARGET", "Antigravity 出站")
    codex_target = marker("MONITOR_CODEX_TARGET", "Codex 出站")
    claude_target = marker("MONITOR_CLAUDE_TARGET", "Claude 出站")
    muse_target = marker("MONITOR_MUSE_TARGET", "Muse 出站")
    if any(not isinstance(group, list) or not all(isinstance(v, str) for v in group)
           for group in (domestic, codex, claude, muse)):
        return script, False
    if malformed or any(not isinstance(group, str) or not group or "," in group for group in
                        (google, codex_target, claude_target, muse_target)):
        return script, False
    rules = [
        *(f"DOMAIN-SUFFIX,{domain},DIRECT" for domain in domestic),
        f"GEOSITE,google,{google}",
        f"DOMAIN-KEYWORD,google,{google}",
        *(f"DOMAIN-SUFFIX,{domain},{codex_target}" for domain in codex),
        *(f"DOMAIN-SUFFIX,{domain},{claude_target}" for domain in claude),
        *(f"DOMAIN-SUFFIX,{domain},{muse_target}" for domain in muse),
        f"PROCESS-NAME,cc-switch.exe,{codex_target}",
        f"PROCESS-NAME,codex.exe,{codex_target}",
    ]
    encoded = json.dumps(rules, ensure_ascii=False)
    updated, count = re.subn(
        r"/\* MONITOR_LEGACY_RULES_START \*/.*?/\* MONITOR_LEGACY_RULES_END \*/",
        lambda _: "/* MONITOR_LEGACY_RULES_START */" + encoded + "/* MONITOR_LEGACY_RULES_END */",
        script,
        flags=re.S,
    )
    return (updated, True) if count == 1 else (script, False)


def port_listening(port, *, allow_ipv6=False, verify=None):
    for address in (("127.0.0.1", "::1") if allow_ipv6 else ("127.0.0.1",)):
        try:
            with socket.create_connection((address, port), timeout=0.35):
                if verify:
                    verify()  # Re-read ownership while the socket is still open.
                return True
        except OSError:
            continue
    return False


def _process_path(pid):
    """Return a process image path using the current Windows permissions."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    )
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return Path(buffer.value).resolve()
    finally:
        kernel32.CloseHandle(handle)


def _tasklist_pids():
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        output = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"], text=True, encoding="mbcs",
            errors="replace", creationflags=flags, timeout=5,
        )
    except subprocess.TimeoutExpired:
        raise SetupError("读取 Windows 进程列表超时，请稍后重试。") from None
    result = {}
    for row in csv.reader(output.splitlines()):
        if len(row) < 2:
            if row and row[0].lower() in ("flclash.exe", "flclashcore.exe", "flclash-core.exe"):
                raise SetupError("无法确认 FlClash 进程编号，请稍后重试。")
            continue
        try:
            result.setdefault(row[0].lower(), set()).add(int(row[1]))
        except ValueError:
            if row[0].lower() in ("flclash.exe", "flclashcore.exe", "flclash-core.exe"):
                raise SetupError("无法确认 FlClash 进程编号，请稍后重试。") from None
            continue
    return result


@contextmanager
def _observe_process(pid):
    """Acquire the right to observe exit *before* asking the app to quit.

    Keep the original kernel object, even if the PID later becomes reusable.
    Never request PROCESS_TERMINATE.
    """
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x100000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: PID no longer exists
            yield lambda: False
            return
        raise SetupError("Windows 未允许核对 FlClash 是否退出。请确认两款程序使用相同权限。")

    def alive():
        status = kernel32.WaitForSingleObject(handle, 0)
        if status not in (0, 0x102):
            raise SetupError("无法确认 FlClash 是否退出，未继续修改。")
        return status == 0x102

    try:
        yield alive
    finally:
        kernel32.CloseHandle(handle)


def matching_flclash_pids(executable, pids_by_name=None, path_reader=_process_path):
    """Find only FlClash.exe processes whose image path matches the configured install."""
    target = Path(executable).resolve()
    rows = _tasklist_pids() if pids_by_name is None else pids_by_name
    matches = []
    for pid in rows.get("flclash.exe", set()):
        image = path_reader(pid)
        if image and Path(image).resolve() == target:
            matches.append(pid)
    if len(matches) > 1:
        raise SetupError("检测到多个使用同一路径的 FlClash 进程，已停止自动重启以避免误操作。")
    return tuple(matches)


def _only_client(executable):
    rows = _tasklist_pids()
    pids = matching_flclash_pids(executable, rows, _process_path)
    if len(rows.get("flclash.exe", ())) != len(pids):
        raise SetupError("运行中的 FlClash 与安装路径不符或无法核对权限。未关闭任何其他程序。")
    return next(iter(pids), None)


def _client_listeners():
    """The core may run as SYSTEM. Observe its old ports; never terminate a service."""
    try:
        patch = read_preferences(find_client_root())[2]
        control = local_controller_port("http://" + (patch.get("external-controller") or CONTROLLER))
        ports = {p for p in (control, patch.get("mixed-port"), patch.get("port"), patch.get("socks-port"))
                 if type(p) is int and 0 < p <= 65535}
        owners = _listener_owners(ports, distinguish_failure=True)
        if owners is None:
            raise SetupError("无法核对 FlClash 的本机端口，未请求退出。请稍后重试。")
        pid = owners.get(control)
        if pid:
            rows = _tasklist_pids()
            if any(pid in rows.get(k, ()) for k in ("flclashcore.exe", "flclash-core.exe")):
                return {p: owner for p, owner in owners.items() if owner == pid}
        if owners:
            raise SetupError("无法确认旧核心的端口归属，未请求退出。请稍后重试。")
    except SetupError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise SetupError("暂时无法核对 FlClash 的本机端口，未请求退出。请稍后重试。") from exc
    return {}


def _wait_ports_released(owned, progress):
    if not owned:
        return
    end = time.monotonic() + 8
    notified = False
    while True:
        owners = _listener_owners(set(owned), distinguish_failure=True)
        if owners is not None and not owners:
            return
        if progress and not notified:
            progress("FlClash 已退出，正在等待旧核心释放本机端口…")
            notified = True
        if time.monotonic() >= end:
            raise ClientExited("旧的代理端口仍被占用或无法核实，本次未写入配置。")
        time.sleep(.2)


def stop_flclash(executable, cancel=None, progress=None):
    """Ask one verified client to quit, then observe process exit even on late cancellation."""
    pid = _only_client(executable)
    if pid is None:
        return False
    owned = _client_listeners()
    if cancel is not None and cancel.is_set():
        raise InterruptedError
    with _observe_process(pid) as alive:
        if alive():
            _request_exit(pid, executable, cancel, progress, alive)
    _wait_ports_released(owned, progress)
    return True


def _request_exit(pid, executable, cancel, progress, alive):
    if progress:
        progress("正在请求 FlClash 正常退出，保留托盘和启动设置…")

    def valid():
        return (cancel is None or not cancel.is_set()) and alive()

    try:
        state = flclash_tray.request(pid, executable, "exit", _process_path, valid=valid)
        if state == "unavailable" and valid():
            # Older builds may handle WM_CLOSE directly. Never force termination.
            fallback = flclash_tray.request(pid, executable, "close", _process_path, valid=valid)
            state = "close_sent" if fallback == "sent" else fallback
    except OSError:
        state = "unavailable"
    since = time.monotonic()
    prompted = False
    while alive():
        elapsed = time.monotonic() - since
        # All three outcomes can leave an exit in flight. Keep the original
        # process handle until it signals or the bounded observation expires.
        if cancel is not None and cancel.is_set() and state not in ("sent", "uncertain", "close_sent"):
            raise InterruptedError
        if not prompted and (state != "sent" or elapsed >= 5):
            if progress:
                detail = "两款程序的权限可能不同。" if state == "denied" else ""
                progress(detail + "仍在等待 FlClash 退出。可点其托盘菜单的「退出」，本次操作会自动继续。")
            prompted = True
        if elapsed >= 30:
            raise SetupError("FlClash 尚未退出或退出结果未知，本次未改写配置。请核对两款程序权限，或在 FlClash 托盘退出后重试。")
        time.sleep(0.2)


def start_flclash(executable):
    executable = Path(executable).resolve()
    if executable.name.casefold() != "flclash.exe" or not executable.is_file():
        raise SetupError("找不到 FlClash 可执行文件，请手动启动 FlClash。")
    pid = _only_client(executable)
    if pid is None:
        try:
            pid = subprocess.Popen([str(executable)], cwd=executable.parent, close_fds=True).pid
        except OSError:
            raise SetupError("Windows 未能启动 FlClash。请检查安装位置和权限，再点「重启并重连」。") from None
    return ClientStart(executable, pid, time.monotonic())


# The public wait functions also accept callbacks that can call ClientStart
# indirectly. Share their deadline and post-commit observation in this context.
_active_wait = ContextVar("flclash_active_wait", default=None)


class _WaitExpired(SetupError):
    pass


@dataclass
class _WaitWindow:
    cancel: threading.Event
    deadline: float
    single_read: bool = False
    pending: object = None

    def allowed(self):
        return not self.cancel.is_set() and time.monotonic() < self.deadline

    def check(self):
        if self.cancel.is_set():
            raise InterruptedError
        if not self.single_read and time.monotonic() >= self.deadline:
            raise _WaitExpired("未能在时限内确认 FlClash 重连，请稍后重试。")


@contextmanager
def _wait_window(cancel, timeout):
    # A zero timeout is the existing read-once API. It never authorizes a start.
    window = _WaitWindow(cancel, time.monotonic() + timeout, timeout == 0)
    token = _active_wait.set(window)
    try:
        yield window
    except BaseException:
        if window.pending is not None:
            _observe_after_abort(window.pending)
        raise
    finally:
        _active_wait.reset(token)


def _observe_after_abort(client):
    # A late tray read is diagnostic only. Never replace the original failure.
    try:
        client.observe_start()
    except BaseException:
        pass


def _check_wait():
    window = _active_wait.get()
    if window is not None:
        window.check()


@dataclass
class ClientStart:
    executable: Path
    pid: int
    opened: float
    requested: bool = False
    attempts: int = 0
    next_check: float = 0.
    listening: bool = False
    running: bool = False
    status_checks: int = 0
    observe_until: float = 0.
    tun_only: bool = False

    def _read_status(self):
        if _process_path(self.pid) != self.executable:
            raise ClientChanged("FlClash 进程已变化，停止核对原启动请求。")
        self.status_checks += 1
        self.next_check = time.monotonic() + 1.
        try:
            state = flclash_tray.request(
                self.pid, self.executable, "status", _process_path,
                valid=lambda: _process_path(self.pid) == self.executable)
        except OSError:
            return
        if _process_path(self.pid) != self.executable:
            raise ClientChanged("FlClash 进程已变化，无法确认原启动请求。")
        self.running = state == "running"
        if self.running and self.tun_only:
            self.listening = True

    def observe_start(self):
        """Finish bounded read-only observation, even on cancel or expiry."""
        if not self.requested or self.running or self.listening:
            return
        deadline = min(self.observe_until, time.monotonic() + 1.5)
        for _ in range(4):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self.status_checks >= 8:
                return
            time.sleep(min(.3, max(0., self.next_check - time.monotonic()), remaining))
            if time.monotonic() >= deadline:
                return
            self._read_status()
            if self.running:
                return

    def recover(self, root, profile, progress):
        if not self.listening:
            try:
                wait_reconnect(root, profile, self, threading.Event(), progress, timeout=22)
            except ClientChanged:
                raise
            except SetupError:
                if not self.listening:
                    raise

    def _check_instance(self, cancel):
        if cancel.is_set():
            raise InterruptedError
        if _process_path(self.pid) != self.executable:
            raise ClientChanged("FlClash 进程已变化，未向其他实例发送启动请求。")

    def _request_start(self, cancel, progress, *, root=None, profile=None, endpoint=None):
        now = time.monotonic()
        if self.requested or self.listening or self.attempts >= 3 or now < max(self.opened + 2, self.next_check):
            return
        self._check_instance(cancel)
        window = _active_wait.get()

        def allowed():
            return not cancel.is_set() and (window is None or window.allowed())

        def identity():
            try:
                return (root is None or (current_profile_id(root) == profile and
                        (endpoint is None or discovery_endpoints(root, legacy=True)[:2] == endpoint)))
            except (OSError, ValueError, TypeError, KeyError):
                return False

        guard = flclash_tray.StartGuard(identity, allowed)
        if not allowed():
            return
        self.attempts += 1
        self.next_check = now + min(6, 1 + self.attempts)
        progress("FlClash 已打开，正在检查是否需要启动代理…")
        if not guard():
            if cancel.is_set():
                raise InterruptedError
            if not identity():
                raise ClientChanged("FlClash 主订阅或控制器已变化，未请求启动。")
            return
        try:
            state = flclash_tray.request(self.pid, self.executable, "start", _process_path,
                                        valid=guard)
        except OSError:
            state = "uncertain"  # A lost reply cannot authorize another toggle.
        self.requested = state in ("sent", "running", "uncertain")
        self.running = state == "running"
        if self.requested and not self.running:
            self.observe_until = time.monotonic() + 8.
            if window is not None:
                window.pending = self
        # Record the command first. A failed post-read must never replay it.
        if not identity():
            raise ClientChanged("FlClash 主订阅或控制器变化，无法核实启动结果。")
        if cancel.is_set():
            if window is None:
                _observe_after_abort(self)
            raise InterruptedError
        _check_wait()
        if state == "denied":
            raise ClientChanged("无法向本机 FlClash 请求启动，请确认两款程序使用相同权限。")

    def wake(self, root, profile, cancel, progress, *, endpoint=None):
        """Cold clients may only publish the external controller *after* Start."""
        if self.listening or self.requested or time.monotonic() < max(self.opened + 2, self.next_check):
            return
        try:
            selected = current_profile_id(root)
        except (OSError, ValueError, TypeError, KeyError):
            return  # preferences are still being installed
        if selected != profile:
            raise ClientChanged("FlClash 已切换主订阅，未启动其他配置。")
        if endpoint is None:
            try:
                endpoint = discovery_endpoints(root, legacy=True)[:2]
            except (OSError, ValueError, TypeError, KeyError):
                # Cold starts may precede the first published controller.
                pass
        self._request_start(cancel, progress, root=root, profile=profile, endpoint=endpoint)

    def confirm(self, root, controller, profile, cancel, progress):
        # A new client can restore another subscription or a different API.
        # Confirm both before trying to resume it or loading any provider.
        if current_profile_id(root) != profile:
            raise ClientChanged("FlClash 启动后选中的主订阅已变化，已停止操作。")
        api, secret, _ = discovery_endpoints(root, legacy=True)
        if not local_controller_port(api) or (api, secret) != (controller.s.api, controller.s.secret):
            raise ClientChanged("FlClash 的本机控制器已变化，请重新连接后核对。")
        self.ensure_running(controller, cancel, progress, root=root, profile=profile)
        if current_profile_id(root) != profile:
            raise ClientChanged("代理启动期间主订阅发生变化，请重新连接后核对。")

    def ensure_running(self, controller, cancel, progress, *, root=None, profile=None):
        """A controller GET can succeed while FlClash's Start button is still off."""
        if cancel.is_set() and _active_wait.get() is None:
            _observe_after_abort(self)
        self._check_instance(cancel)
        _check_wait()
        config = controller.configs()
        _check_wait()
        ports = [config.get(k) for k in ("mixed-port", "port", "socks-port")]
        ports = [p for p in ports if type(p) is int and 0 < p < 65536]
        open_ports = {p for p in ports if port_listening(p, allow_ipv6=True)}
        if open_ports:
            control = local_controller_port(controller.s.api)
            owners = _listener_owners({control, *open_ports}, distinguish_failure=True)
            if not owners or not owners.get(control):
                raise SetupError("正在核对 FlClash 控制器和代理端口的所属进程。")
            if not any(owners.get(p) == owners[control] for p in open_ports):
                raise SetupError("代理端口与 FlClash 控制器不属于同一进程，请检查端口占用。")
            self.listening = True
            return
        if time.monotonic() - self.opened < 2:
            raise SetupError("FlClash 已打开，正在等待代理端口…")
        self.tun_only = (not ports and isinstance(config.get("tun"), dict)
                         and config["tun"].get("enable") is True)
        self._request_start(cancel, progress, root=root, profile=profile,
                            endpoint=(controller.s.api, controller.s.secret))
        if self.tun_only:
            # The native action is a toggle. Retry only the read-only menu query.
            if (self.requested and not self.running and self.status_checks < 8
                    and time.monotonic() >= self.next_check):
                self._read_status()
                _check_wait()
            if self.running:
                self.listening = True
                return
            if self.status_checks >= 8:
                raise SetupError("未确认 TUN 已运行，请在 FlClash 核对启动状态。")
            if self.requested:
                raise SetupError("正在确认 FlClash 的 TUN 运行状态…")
        if self.requested:
            raise SetupError("正在等待 FlClash 启动代理端口…")
        raise SetupError("尚未确认 FlClash 代理已启动。可在 FlClash 点「启动」，监控器会自动重连。")


def current_profile_id(root):
    profile = read_preferences(root)[1].get("currentProfileId")
    if not classic_multisub._valid_id(profile):
        raise SetupError("未确认当前主订阅。请先在 FlClash 选择一份订阅。")
    return profile


def wait_reconnect(root, profile, client, cancel, progress, *, timeout=40, on_connected=None):
    """Verify a normal launch, including a restore where our custom listeners are gone."""
    with _wait_window(cancel, timeout) as window:
        if client is not None and client.requested:
            window.pending = client
        return _reconnect(root, profile, client, cancel, progress, window, on_connected)


def _reconnect(root, profile, client, cancel, progress, window, on_connected):
    deadline = window.deadline
    prior = None
    endpoint = None
    while not cancel.is_set():
        window.check()
        try:
            api, secret, ports = discovery_endpoints(root, legacy=True)
            endpoint = api, secret
            window.check()
            settings = Settings(api=api, secret=secret)
            controller = Controller(settings)
            if client:
                client.confirm(root, controller, profile, cancel, progress)
            if current_profile_id(root) != profile:
                raise ClientChanged("重连期间已切换主订阅，请核对当前配置。")
            window.check()
            if on_connected and window.allowed():
                on_connected(api, secret)
            window.check()
            data = controller.proxies()
            window.check()
            if not data or not any(row.get("all") for row in data.values()):
                raise SetupError("正在等待 FlClash 载入策略组和节点。")
            if (discovery_endpoints(root, legacy=True) != (api, secret, ports)
                    or current_profile_id(root) != profile):
                raise SetupError("启动配置仍在更新，正在重新读取。")
            window.check()
            return api, secret, data
        except (InterruptedError, ClientChanged, _WaitExpired):
            raise
        except SetupError as exc:
            reason = str(exc)
        except (OSError, ValueError, TypeError, KeyError, requests.RequestException):
            reason = "正在等待 FlClash 的本地控制器。"
        window.check()
        if client and window.allowed():
            client.wake(root, profile, cancel, progress, endpoint=endpoint)
        window.check()
        if reason != prior:
            progress(reason)
            prior = reason
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SetupError("未能确认 FlClash 重连。" + reason + " 可在设置里点「重启并重连」。")
        cancel.wait(min(remaining, 1))
    raise InterruptedError


def _file_matches(path, expected):
    if path.is_symlink():
        return False
    try:
        return retry_if_busy(path.read_bytes) == expected
    except FileNotFoundError:
        return expected is None


class _OverrideWrites:
    """Track only our own replacements, including errors after a successful rename."""

    def __init__(self):
        self.written = []

    def publish(self, path, before, text, label):
        after = text.encode("utf-8")
        if path.is_symlink():
            raise SetupError(f"{label}的保存路径已变化，请刷新后重试。")
        entry = (path, before, after, label)
        try:
            write_atomic(path, text, expected=before)
        except FileExistsError:
            # A conflicting create is not ours, even if the contents match.
            raise
        except Exception:
            try:
                published = _file_matches(path, after)
            except OSError:
                # If unreadable now, undo will check ownership again before writing.
                published = True
            if published:
                self.written.append(entry)
            raise
        self.written.append(entry)

    def check(self):
        for path, _, after, label in self.written:
            if not _file_matches(path, after):
                raise SetupError(f"保存期间{label}已变化，请刷新后重试。")

    def undo(self):
        incomplete = []
        for path, before, after, label in reversed(self.written):
            try:
                if _file_matches(path, before):
                    continue
                if before is None:
                    _remove_written_script(path, after)
                elif not path.is_symlink():
                    write_atomic(path, before, expected=after)
                else:
                    raise OSError("path changed")
            except Exception:
                # An error cleaning up a staging file can follow a successful undo.
                try:
                    if _file_matches(path, before):
                        continue
                except OSError:
                    pass
                incomplete.append(label)
        return incomplete


@flclash_tray.profile_switch()
def change_override(root, script, *, restore=False, expected_profile=None, managed_only=False,
                    selections=None, expected_legacy="", apps=None, multisub=None, restore_preview=None):
    """Only an explicit, confirmed resident plan may touch other profiles."""
    from app_routes import bootstrap, detach_recognition
    import resident_sources
    resident = getattr(multisub, "resident", None)
    original_template = script
    if restore and apps is not None:
        raise SetupError("不能同时恢复原规则并启用应用分流。")
    if restore and multisub is not None:
        raise SetupError("不能同时还原原覆写并挂载订阅。")
    if restore_preview is not None and not restore:
        raise SetupError("还原预览只能用于还原当前订阅的覆写。")
    if multisub is not None or restore_preview is not None:
        classic_multisub.guard_store(root)
    prefs_path = root / "shared_preferences.json"
    old_prefs = retry_if_busy(prefs_path.read_bytes)
    prefs, config, patch = _decode_preferences(old_prefs)
    writes = _OverrideWrites()
    db_path = root / "database.sqlite"
    managed_file = None
    old_managed_text = old_managed_bytes = None
    created_file = False
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        state = open_profile(db, config)
        if expected_profile is not None and expected_profile != state:
            raise SetupError("订阅或覆写关联已变化，本次未写入。请核对后重新操作。")
        profile, mode, script_id, _ = state
        baseline, previous = inspect_profile(db, root, state, restore=restore, managed_only=managed_only)
        if restore:
            managed = root / "scripts" / f"{script_id}.js"
            current_bytes = retry_if_busy(managed.read_bytes)
            current = current_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            if restore_preview is not None:
                _check_restore_target(restore_preview, state, restore, current, previous)
            # A lost optional selection backup must never prevent detaching
            # our override. Leave unverifiable selections and files untouched.
            old_backup = None
            selection_result = SelectionRestore.UNVERIFIED
            if managed_copy_unchanged(current):
                try:
                    _, old_backup = _sync_selections(db, root, state, current, "", None)
                except SetupError:
                    pass  # Detach the override without touching ambiguous selections.
                else:
                    selection_result = (SelectionRestore.RESTORED if old_backup
                                        else SelectionRestore.NO_BACKUP)
            elif not any(line.startswith((SELECTION_HASH, CONTENT_HASH))
                         for line in current.split("\n", 3)[1:3]):
                # Older generated scripts predate both hashes and selection backups.
                selection_result = SelectionRestore.NO_BACKUP
            db.execute("UPDATE profiles SET extend_type=?, script_id=? WHERE id=?", (*baseline, profile))
            removed = db.execute("DELETE FROM scripts WHERE id=? AND NOT EXISTS "
                                 "(SELECT 1 FROM profiles WHERE script_id=?)", (script_id, script_id))
            try:
                if detach_recognition(root, db, profile, patch, current):
                    writes.publish(prefs_path, old_prefs, encode_preferences(prefs, config), "FlClash 偏好设置")
                elif not _file_matches(prefs_path, old_prefs):
                    raise SetupError("FlClash 偏好设置已变化，请刷新当前订阅后重试。")
                if not _file_matches(managed, current_bytes):
                    raise SetupError("还原期间覆写脚本已变化，请刷新后重试。")
                writes.check()
                db.commit()
            except Exception as exc:
                if writes.undo():
                    raise SetupError("还原失败，未能完整还原FlClash 偏好设置。已保留当前文件，请核对后重试。") from exc
                raise
            _discard_backup(old_backup)
            resident_sources.cleanup(root, profile)
            try:
                if classic_multisub.extract_multisub_marker(current) is not None:
                    shared = classic_multisub.other_mounts(root, db, profile)
                    classic_multisub.cleanup_managed_providers(root, keep=shared)
            except (OSError, ValueError, sqlite3.Error):
                # A damaged reference on another profile must not undo a restore.
                pass
            if removed.rowcount == 1:
                try:
                    if managed_copy_unchanged(current):
                        _remove_written_script(managed, current_bytes)
                except (OSError, UnicodeError):
                    # The DB is committed. Preserve an ambiguous leftover rather
                    # than trying to roll back the restored user association.
                    pass
            return selection_result

        controller_port = local_controller_port("http://" + (patch.get("external-controller") or CONTROLLER))
        for port in [*(route[2] for route in ROUTES), controller_port]:
            if port_listening(port):
                raise SetupError(f"本机端口 {port} 已被占用。请确认 FlClash 已退出并释放端口，然后重试。")

        scripts = root / "scripts"
        scripts.mkdir(exist_ok=True)
        if baseline is None:
            new_id = time.time_ns() // 1000
            while (scripts / f"{new_id}.js").exists() or db.execute(
                    "SELECT 1 FROM scripts WHERE id=?", (new_id,)).fetchone():
                new_id += 1
            managed_file = scripts / f"{new_id}.js"
            created_file = True
        else:
            new_id = script_id
            managed_file = scripts / f"{script_id}.js"
            if not managed_file.is_file():
                raise SetupError("当前订阅的分流覆写文件缺失，请先使用手动复制入口恢复。")
            old_managed_bytes = retry_if_busy(managed_file.read_bytes)
            old_managed_text = old_managed_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            check_managed_copy(old_managed_text)

        if legacy_route_template(previous) and not expected_legacy:
            _check_legacy_input((root / "profiles" / f"{profile}.yaml").read_bytes())
        if expected_legacy and _upgrade_stamp(root, state, previous, old_managed_text) != expected_legacy:
            raise SetupError("旧版覆写或订阅已变化，未写入。请重新自查。")

        history_verified = baseline is None
        if old_managed_text is not None:
            history = old_managed_text
            if legacy_route_template(previous) and managed_copy_unchanged(history):
                # A stock predecessor can itself contain an older set of markers.
                # Only the outer managed template describes the last selected routes.
                history = history.partition("\nconst monitorPrevious = (() => {\n")[0]
            script, history_verified = inject_legacy_managed_rules(script, history)

        records, old_backup = _sync_selections(db, root, state, old_managed_text, script, selections)
        # Keep the original node names out of the JS. Stage an immutable backup
        # before replacing the script and keep the old one until commit.
        selection_hash, backup_path = "", None
        if records:
            backup = json.dumps(records, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            selection_hash = _digest(backup)
            backup_path = _selection_backup(root, profile, new_id, selection_hash)
        original_mode, original_id = baseline if baseline is not None else (mode, script_id)
        selection_writes = _OverrideWrites()
        app_files = FileBatch()
        provider_files = classic_multisub.ProviderBatch(root)
        recipients = resident_sources.Batch(root)
        try:
            payload = classic_multisub.extract_multisub_marker(old_managed_text or "")
            if multisub is not None:
                if resident:
                    resident.check_plan(multisub, profile)
                sources = (resident.verify(root, db, profile) if resident else
                           classic_multisub.read_state(root, db, profile, selected=multisub.extra_profile_ids))
                provider_files.shared = classic_multisub.other_mounts(root, db, profile)
                # Even identical snapshots can diverge on refresh or need different
                # node aliases. Split only the main being applied and keep its path.
                scoped = bool(resident or (payload and payload.get("snapshotOwner") == profile)
                              or provider_files.shared.intersection(multisub.extra_profile_ids))
                payload = classic_multisub.stage_multisub(root, sources, multisub, provider_files, scoped=scoped)
                recipients.keep[profile] = multisub.extra_profile_ids if scoped else ()
                if resident:
                    resident.mark(payload, resident.local, installed=resident.keep_automatic(sources, multisub))
                    recipients.apply(db, resident, original_template, provider_files, new_id)
            elif payload:
                # An explicit edit to this profile takes precedence over automatic
                # detachment when another profile later clears its pins.
                payload.pop("residentOnly", None)
            if payload is not None:
                # Domain and app edits keep the confirmed snapshots. Do not
                # silently import a newer copy of an extra subscription here.
                classic_multisub.validate_mounts(root, payload, profile=profile)
                script = classic_multisub.inject_multisub_marker(script, payload)
                if ((payload.get("flattenPrivate") or not payload.get("keepPrivate", True))
                        and classic_multisub.legacy_private(root, previous)[0]):
                    previous = ""  # The original association stays in the header.
            script, recognition_changed = bootstrap(
                root, db, state, patch, old_managed_text, script, apps, app_files)
            merged = merged_script(profile, original_mode, original_id, previous, script,
                                   selection_hash=selection_hash)
            if backup_path is not None and backup_path != old_backup:
                # A crash before commit may have staged these identical bytes.
                # Never replace or clean up an unrelated pre-existing file.
                if backup_path.is_symlink() or (backup_path.exists() and (
                        not backup_path.is_file() or retry_if_busy(backup_path.read_bytes) != backup.encode("utf-8"))):
                    raise SetupError("启动选点备份文件内容不符，未覆盖已有文件。")
                if not backup_path.exists():
                    selection_writes.publish(backup_path, None, backup, "启动选点备份")
            writes.publish(managed_file, old_managed_bytes, merged, "覆写脚本")
            if created_file:
                db.execute('INSERT INTO scripts (id,label,last_update_time) VALUES (?,?,?)',
                           (new_id, LABEL, int(time.time())))
                db.execute("UPDATE profiles SET extend_type='script', script_id=? WHERE id=?", (new_id, profile))
            else:
                db.execute("UPDATE scripts SET label=?, last_update_time=? WHERE id=?",
                           (LABEL, int(time.time()), new_id))
            if recognition_changed or not patch.get("external-controller") or not patch.get("secret"):
                if not patch.get("external-controller"):
                    patch["external-controller"] = CONTROLLER
                if not patch.get("secret"):
                    patch["secret"] = secrets.token_hex(16)
                writes.publish(prefs_path, old_prefs, encode_preferences(prefs, config), "FlClash 偏好设置")
            elif not _file_matches(prefs_path, old_prefs):
                raise SetupError("FlClash 偏好设置已变化，请刷新当前订阅后重试。")
            selection_writes.check()
            writes.check()
            resident_sources.commit_checked(
                db, selection_writes, writes, recipients, provider_files, app_files
            )
        except resident_sources.CommitConflict as exc:
            raise SetupError(str(exc)) from exc
        except Exception as exc:
            # Each file is replaced atomically. Only undo completed writes.
            # A locked preference file must not prevent a separate script rollback.
            incomplete = []
            if not recipients.undo():
                incomplete.append("常驻订阅覆写")
            if not provider_files.undo():
                incomplete.append("多订阅节点文件")
            if not app_files.undo():
                incomplete.append("应用分流文件")
            incomplete.extend(writes.undo())
            if not incomplete:
                incomplete.extend(selection_writes.undo())
            if incomplete:
                # A staged backup may still be referenced by the surviving script.
                raise SetupError("分流写入失败，未能完整还原" + "、".join(incomplete)
                                 + "。请保留现有备份，检查文件权限和当前订阅后再操作。") from exc
            raise
        if old_backup != backup_path:
            _discard_backup(old_backup)
        recipients.finish()
        if multisub is not None and payload is not None:
            try:
                classic_multisub.cleanup_managed_providers(
                    root, keep=provider_files.shared.union(payload.get("profileIds", ())))
            except (OSError, ValueError):
                pass
        return history_verified


def listener_matches(listeners, name, port, group):
    """Reject duplicate names, port collisions and contradictory routing directives."""
    if not isinstance(listeners, list):
        return False
    possible = [item for item in listeners if isinstance(item, dict)
                and (item.get("name") == name or str(item.get("port")) == str(port))]
    if len(possible) != 1:
        return False
    item = possible[0]
    if ((item.get("name"), item.get("port"), item.get("type"), item.get("listen"))
            != (name, port, "http", "127.0.0.1") or item.get("allow-lan", False) is not False):
        return False
    if name == "codex":
        return not item.get("proxy") and item.get("rule") == "codex-routing"
    return item.get("proxy") == group and not item.get("rule")


def _dedicated_owner(api, expected=None):
    control = local_controller_port(api)
    ports = {port for _, _, port in ROUTES}
    if not control or control in ports:
        raise SetupError("本地控制器端口与专用端口冲突。")
    ports.add(control)
    owners = windows_listeners.route_owners(
        ports, ipv6_control=control if "://[::1]:" in api else None)
    if owners is None:
        raise SetupError("暂时无法查询控制器和专用端口归属，正在等待重试。")
    missing = sorted(ports.difference(owners))
    if missing:
        raise SetupError(f"FlClash 的 {missing[0]} 尚未监听，正在等待启动。")
    pid = owners[control]
    if (type(pid) is not int or pid <= 0 or (expected is not None and pid != expected)
            or any(owners[port] != pid for port in ports)):
        raise SetupError("控制器与专用端口未由同一进程独占本机回环地址，请检查端口占用。")
    return pid


def _route_selectable(data, group, slot, bindings):
    row = data.get(group, {})
    if str(row.get("type", "")).lower() != "selector":
        return False
    if members(data, group):
        return True
    # Match the monitor's one-level manual submenu contract. The active
    # branch needs a unique, non-reserved real leaf. Protected routes stay direct.
    if slot not in ("google", "codex", "other"):
        return False
    branches = _nested_choices(data, group, bindings)
    if not branches or row.get("now") not in branches or set(branches) != set(row["all"]):
        return False
    from monitor import _nested_leaf
    reserved = {*bindings.values(), *branches, "DIRECT", "REJECT", "GLOBAL"}
    seen = set()
    for child in branches:
        for name in data[child]["all"]:
            if not _nested_leaf(data, name, reserved) or name in seen:
                return False
            seen.add(name)
    return True


def verify_live(root, bindings=None, *, settings=None, on_connected=None):
    """Read the local controller and verify all four published listener mappings."""
    bindings = bindings or {}
    if not flclash_runtime.exists(root):
        raise SetupError("正在等待 FlClash 加载当前订阅。")
    try:
        revision = flclash_runtime.revision(root)
        raw = flclash_runtime.read(root, revision).decode("utf-8-sig")
    except (OSError, ValueError):
        raise SetupError("正在等待 FlClash 确认当前订阅的运行配置。") from None
    api, secret = runtime_controller(root, raw, revision=revision)
    if not local_controller_port(api):
        raise SetupError("正在等待 FlClash 的本地控制器启动。")
    try:
        config = yaml.safe_load(raw)
    except yaml.YAMLError:
        raise SetupError("无法读取 FlClash 的运行配置。") from None
    if not isinstance(config, dict):
        raise SetupError("FlClash 尚未生成运行配置。")
    listeners = config.get("listeners") or []
    if settings is not None or "sub-rules" in config:
        routes = config.get("sub-rules")
        codex_rules = routes.get("codex-routing") if isinstance(routes, dict) else None
        codex = bindings.get("codex", "Codex 出站")
        if not isinstance(codex_rules, list) or not codex_rules:
            if _legacy_pair(listeners):
                raise SetupError("仍在使用旧双出站，17891 固定走 Codex，没有国产直连子规则。"
                                 "请运行「一键自查」；如为自定义脚本，请检查 17890、17891 是否被占用。")
            raise SetupError("未加载 Codex 的 codex-routing 子规则。请检查当前订阅覆写及 17891 端口冲突。")
        if codex_rules[-1] != f"MATCH,{codex}":
            raise SetupError("Codex 子规则的兜底组与当前设置不符，请核对 Codex 国际组绑定。")
        if settings is not None:
            expected = [
                *(f"DOMAIN-SUFFIX,{domain},DIRECT" for domain in settings.domestic_domains),
                *(f"DOMAIN-SUFFIX,{domain},{codex}" for domain in settings.codex_domains),
                f"GEOSITE,google,{bindings.get('google', 'Antigravity 出站')}",
                f"MATCH,{codex}",
            ]
            if codex_rules != expected:
                raise SetupError("Codex 专用端口的国产直连或国际分流顺序与设置不符。")
    route_bindings = {LISTENER_SLOT[name]: default for name, default, _ in ROUTES}
    route_bindings.update(getattr(settings, "known_bindings", {}) or {})
    route_bindings.update(bindings)
    for name, default, port in ROUTES:
        slot = LISTENER_SLOT[name]
        group = route_bindings[slot]
        if not isinstance(group, str) or not group.strip():
            raise SetupError(f"{slot} 路由绑定为空，无法核验监听器。")
        if not listener_matches(listeners, name, port, group):
            raise SetupError(f"FlClash 未加载 {group} 的监听器。请检查订阅覆写和端口冲突。")
    _check_wait()
    owner = None

    def verify_owner():
        nonlocal owner
        _check_wait()
        owner = _dedicated_owner(api, owner)

    # Anchor ownership to an open controller socket before controller I/O.
    if not port_listening(local_controller_port(api), allow_ipv6="://[::1]:" in api, verify=verify_owner):
        raise SetupError("无法连接本地控制器，正在等待启动。")

    controller = Controller(Settings(api=api, secret=secret))
    if isinstance(revision, flclash_runtime.Accepted):
        mixed = controller.configs().get("mixed-port")
        if type(mixed) is not int or mixed != separate_host_port(raw, config, revision):
            raise SetupError("当前混合端口与 FlClash 的运行记录不符，请等待重新加载。")
    _check_wait()
    data = controller.proxies()
    if owner is not None:
        verify_owner()
    # First establish that the restarted core is online. A selector may have
    # no members at all until its rewritten File providers have been loaded.
    if on_connected and on_connected(api, secret):
        if owner is not None:
            verify_owner()
        data = controller.proxies()
    for name, _, port in ROUTES:
        slot = LISTENER_SLOT[name]
        group = route_bindings[slot]
        if not _route_selectable(data, group, slot, route_bindings):
            raise SetupError(f"{group} 尚无可切换节点，请确认订阅或节点提供器已加载。")
        _check_wait()
        if not port_listening(port, verify=verify_owner):
            raise SetupError(f"FlClash 已加载覆写，但 {port} 尚未监听。"
                             "若 FlClash 处于停止状态，请打开 FlClash 并点击「启动」。")
    if owner is not None:
        verify_owner()
    if isinstance(revision, flclash_runtime.Accepted) and revision != flclash_runtime.revision(root):
        raise SetupError("核验期间运行配置发生变化，请重新检查。")
    return api, secret, data


def wait_verify(root, cancel, progress, bindings=None, *, settings=None, on_connected=None, wake=None):
    with _wait_window(cancel, 40) as window:
        return _verify_until(root, cancel, progress, bindings, settings, on_connected, wake, window)


def _verify_until(root, cancel, progress, bindings, settings, on_connected, wake, window):
    deadline = window.deadline
    last_reason = ""
    while not cancel.is_set():
        window.check()
        try:
            result = verify_live(root, bindings, settings=settings, on_connected=on_connected)
            window.check()
            return result
        except (InterruptedError, ClientChanged, _WaitExpired):
            raise
        except SetupError as exc:
            reason = str(exc)
        except (OSError, requests.RequestException, ValueError, KeyError, TypeError):
            reason = "暂时无法连接 FlClash 的本地控制器。"
        if cancel.is_set():
            raise InterruptedError
        if wake and window.allowed():
            wake()
        if cancel.is_set():
            raise InterruptedError
        if reason != last_reason:
            progress(reason)
            last_reason = reason
        if time.monotonic() >= deadline:
            hint = "" if "一键自查" in reason else " 请先运行「一键自查」核对当前分流。"
            raise SetupError(reason + hint + " 需要回退时，可点击「恢复原规则」。")
        cancel.wait(min(1, max(0., deadline - time.monotonic())))
    raise InterruptedError

"""Guarded bootstrap and hot updates for FlClash's profile-bound application rules."""
import hashlib
import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass, replace
from file_ops import file_revision
from datetime import datetime

import requests

import flclash_setup as fl
from app_connections import OldConnections, capture, matching, one_change
from app_rules import (
    PREFIX,
    AppRuleError,
    FileBatch,
    Registry,
    changes,
    load_registry,
    manifest,
    safe_file,
    spec_from_script,
)
from monitor import core_mode, local_controller_port

_CHANGES = threading.Lock()
STALE = "订阅、控制器或应用规则已变化，请刷新后再操作。"
REPAIR = "规则文件和已保存的应用不一致，请点「重新同步」。"
MISSING = "运行中缺少应用规则或顺序不符。请核对订阅后重新启用。"
OFF = "进程识别已关闭。请在 FlClash 启用按需识别，或点「重新启用」。"
UNAVAILABLE = "无法核对本机分流，请检查 FlClash 和控制器连接后刷新。"


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _value(header, key, end="END"):
    found = re.findall(rf"/\* MONITOR_{key} \*/(.*?)/\* MONITOR_{end} \*/", header, re.DOTALL)
    if len(found) != 1:
        raise AppRuleError("覆写脚本的通道标记不完整，请重新核对六路分流。")
    return json.loads(found[0])


def expected_rules(source, app):
    """Reconstruct the two provider blocks and their protected boundaries."""
    header = source.partition("\nfunction main(config) {")[0]
    targets = {slot: _value(header, slot + "_TARGET", slot + "_TARGET_END")
               for slot in ("GOOGLE", "CODEX", "CLAUDE", "MUSE", "OTHER")}
    targets["DIRECT"] = "DIRECT"
    result = [("ipcidr", "127.0.0.0/8", "DIRECT"), ("ipcidr", "::1/128", "DIRECT"),
              ("domain", "localhost", "DIRECT")]

    def domains(slot, target):
        values = _value(header, slot + "_START", slot + "_END")
        result.extend(("domainsuffix", host, targets[target]) for host in dict.fromkeys(values))

    def block(first):
        result.extend(("ruleset", name, targets[slot.upper()])
                      for name, priority, slot in app.groups() if priority == first)

    domains("DOMESTIC", "DIRECT")
    block(True)
    for slot in ("CODEX", "CLAUDE", "MUSE"):
        domains(slot, slot)
    result.extend([("geosite", "google", targets["GOOGLE"]), ("processname", "codex.exe", targets["CODEX"])])
    block(False)
    return tuple(result)


@dataclass(frozen=True)
class AppState:
    profile: tuple
    stamp: tuple
    controller: str
    script: str
    process_mode: str
    saved: Registry | None
    expected: tuple

    @property
    def installed(self):
        return bool(self.expected)

    def destination(self, slot):
        return next((dest for kind, key, dest in self.expected
                     if kind == "ruleset" and key.endswith("-rest-" + slot)), None)

    def edit(self, name, channel, first=False):
        return (self.saved or Registry.new(self.profile[0])).change(name, channel, first)


def _signature(api, secret):
    port = local_controller_port(api)
    if not port:
        raise AppRuleError("按应用分流仅支持本机的 FlClash 控制器。")
    return _sha(f"{port}\0{secret}")


def _state(root, db, profile, patch):
    number, mode, sid, schema = profile
    source = ""
    if fl.active_script_id(mode, sid, schema) is not None:
        baseline, _ = fl.previous_override(db, root, number, sid, check_content=True)
        if baseline is not None:
            source = (root / "scripts" / f"{sid}.js").read_text(encoding="utf-8-sig")
            if not fl.managed_copy_unchanged(source) and spec_from_script(source):
                raise AppRuleError("当前覆写脚本的校验失败，应用规则未修改。")
    spec = spec_from_script(source)
    saved = load_registry(root, number, spec)
    sig = _signature("http://" + (patch.get("external-controller") or fl.CONTROLLER), patch.get("secret", ""))
    return AppState(profile, fl._profile_stamp(root, number), sig, _sha(source),
                    patch.get("find-process-mode", "off"), saved, expected_rules(source, saved) if spec else ())


def read_state(root):
    if fl.local_backend is not None:
        return fl.local_backend.state(root)
    _, config, patch = fl.read_preferences(root)
    uri = (root / "database.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        return _state(root, db, fl.open_profile(db, config), patch)


@dataclass(frozen=True)
class Install:
    before: AppState
    after: Registry

    def validate(self, current):
        if (current != self.before or self.after.profile != current.profile[0]
                or current.saved and current.saved.key != self.after.key):
            raise AppRuleError(STALE)

    def preflight(self, root):
        self.validate(read_state(root))
        changes(root, self.after, self.before.saved, repair=True)


def _other_installs(root, db, profile):
    rows = db.execute("SELECT DISTINCT script_id FROM profiles WHERE id<>? AND script_id IS NOT NULL", (profile,))
    for (sid,) in rows:
        source = (root / "scripts" / f"{sid}.js").read_text(encoding="utf-8-sig")
        if fl.managed_copy_unchanged(source):
            data = spec_from_script(source)
            if data:
                yield data
        elif PREFIX in source or spec_from_script(source):
            # A user-edited copy could still rely on process recognition. Never
            # trust its restoration marker, and leave the global option alone.
            yield {"restore": ""}


def detach_recognition(root, db, profile, patch, source):
    """Restore an opt-in global preference only when no other profile uses it."""
    if patch.get("find-process-mode") != "strict" or not fl.managed_copy_unchanged(source):
        return False
    try:
        spec = spec_from_script(source)
        if not spec or not spec["restore"] or any(_other_installs(root, db, profile)):
            return False
    except (OSError, ValueError, sqlite3.Error):
        return False
    if spec["restore"] == "missing":
        del patch["find-process-mode"]
    else:
        patch["find-process-mode"] = "off"
    return True


def bootstrap(root, db, profile, patch, source, script, request, batch):
    """Called only under the existing offline profile lock and DB transaction."""
    spec = spec_from_script(source or "")
    if not request and not spec:
        return script, False
    current = _state(root, db, profile, patch)
    if request:
        request.validate(current)
    app = request.after if request else current.saved
    prior = spec["restore"] if spec else ""
    change_mode = bool(request and current.process_mode == "off")
    if change_mode:
        prior = "off" if "find-process-mode" in patch else "missing"
    elif request and current.process_mode not in ("strict", "always"):
        raise AppRuleError("当前 FlClash 的进程识别模式无法确认，未自动修改。")
    elif request and not spec and current.process_mode == "strict":
        prior = next((s["restore"] for s in _other_installs(root, db, profile[0]) if s["restore"]), "")
    script = app.enable(script, prior)
    for _, path, old, new, _ in changes(root, app, current.saved, repair=True):
        batch.write(path, old, new)
    batch.commit(root, app, current.saved)
    if change_mode:
        patch["find-process-mode"] = "strict"
    return script, change_mode


def _kind(row):
    kind = row.get("type", "").lower().replace("-", "")
    return "ipcidr" if kind == "ipcidr6" else kind


def _check_order(state, rows):
    if not state.installed or len(rows) < len(state.expected):
        raise AppRuleError(MISSING)
    for expected, row in zip(state.expected, rows):
        if ((row.get("extra") or {}).get("disabled")
                or (_kind(row), row.get("payload"), row.get("proxy")) != expected):
            raise AppRuleError(MISSING)
    tail = rows[len(state.expected):]
    if any(is_app_set(row) for row in tail):
        raise AppRuleError(MISSING)
    other = next((r.get("proxy") for r in tail
                  if _kind(r) == "match" and not (r.get("extra") or {}).get("disabled")), None)
    if not other or other != state.destination("other"):
        raise AppRuleError("其他流量的默认策略组已变化，请重新核对六路分流。")


def _check_source(state, api):
    if _signature(api.s.api, api.s.secret) != state.controller or not api.s.secret:
        raise AppRuleError("当前控制器与订阅不一致，请先连接本机 FlClash。")


def _check_api(state, api):
    if not state.installed:
        raise AppRuleError(MISSING)
    _check_source(state, api)


def _ready(api):
    cfg = api.configs()
    if core_mode(cfg) != "rule":
        raise AppRuleError("当前不是规则模式。请在首页切回规则模式后刷新。")
    if cfg.get("find-process-mode") not in ("strict", "always"):
        raise AppRuleError(OFF)
    return core_mode(cfg), cfg.get("find-process-mode")


def _check_providers(root, api, registry, *, verify=True):
    providers = api.rule_providers()
    paths = registry.paths()
    for name, _, count in registry.files():
        item = providers.get(name)
        if (not isinstance(item, dict) or item.get("name") != name
                or item.get("vehicleType") != "File" or item.get("behavior") != "Classical"
                or item.get("format") != "TextRule" or item.get("type") != "Rule"):
            raise AppRuleError(MISSING)
        if not verify:
            continue
        # The core exposes metadata, not the collected rules. A correct count
        # alone is insufficient when a file was replaced with one of equal size.
        try:
            when = datetime.fromisoformat(str(item.get("updatedAt", "")).replace("Z", "+00:00"))
            mtime = safe_file(root, paths[name]).stat().st_mtime
            fresh = when.tzinfo is not None and when.timestamp() + 0.001 >= mtime
        except (ValueError, OverflowError, OSError) as exc:
            raise AppRuleError(REPAIR) from exc
        if type(item.get("ruleCount")) is not int or item["ruleCount"] != count or not fresh:
            raise AppRuleError(REPAIR)


def inspect_live(root, api, state, *, repair=False):
    _check_api(state, api)
    runtime = _ready(api)
    _check_order(state, api.raw_rules())
    if not repair and changes(root, state.saved, state.saved, repair=True):
        raise AppRuleError(REPAIR)
    _check_providers(root, api, state.saved, verify=not repair)
    if read_state(root) != state:
        raise AppRuleError(STALE)
    return runtime


def read_app_connections(root, api, state, cancelled):
    """One user-requested local snapshot, bracketed by profile and routing checks."""
    _check_source(state, api)
    if cancelled() or _CHANGES.locked() or read_state(root) != state:
        raise AppRuleError(STALE)
    if not state.installed:
        _ready(api)
    if cancelled():
        raise AppRuleError(STALE)
    entries = api.connection_snapshot()
    if cancelled() or _CHANGES.locked():
        raise AppRuleError(STALE)
    if not isinstance(entries, list):
        raise AppRuleError("连接列表过大或不完整，未作判断。请稍后再试。")
    if state.installed:
        inspect_live(root, api, state)
    else:
        _ready(api)
        if read_state(root) != state:
            raise AppRuleError(STALE)
    if cancelled() or _CHANGES.locked():
        raise AppRuleError(STALE)
    return entries


def is_app_set(row):
    return _kind(row) == "ruleset" and row.get("payload", "").startswith(PREFIX)


class VerifiedAppSet(dict):
    """Trusted in-memory type only. A controller cannot attest itself with JSON."""


def annotated_rules(api, rows):
    """Domain checks may exclude only the proven per-process exceptions."""
    if not any(is_app_set(r) for r in rows) or not local_controller_port(api.s.api) or not api.s.secret:
        return rows
    try:
        root = fl.find_root()
        state = read_state(root)
        _check_api(state, api)
        _check_order(state, rows)
        if changes(root, state.saved, state.saved, repair=True):
            return rows
        _check_providers(root, api, state.saved)
        counts = {name: count for name, _, count in state.saved.files()}
        result = []
        for item in rows:
            if is_app_set(item):
                item = VerifiedAppSet(item)
                item.app_count = counts[item["payload"]]
            result.append(item)
        return result
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error, requests.RequestException):
        return rows


def application_status(rows, runtime, api=None):
    owned = [r for r in rows if is_app_set(r)]
    if not owned:
        # Only the explicit self-check needs to detect a missing entire block.
        # Never inspect an unrelated remote controller's local filesystem.
        address = getattr(getattr(api, "s", None), "api", "")
        if isinstance(address, str) and local_controller_port(address):
            try:
                root = fl.find_root()
                if any(root.glob("flclashmonitor-apps-*.json")):
                    state = read_state(root)
                    if state.installed:
                        _check_api(state, api)
                        return "warning", MISSING
            except AppRuleError as exc:
                return "warning", str(exc)
            except (OSError, ValueError, sqlite3.Error, TypeError, KeyError):
                pass
        return None
    if any(not isinstance(r, VerifiedAppSet) for r in owned):
        return "warning", "未核实本订阅的应用规则，请到「其他流量 → 应用分流」刷新核对。"
    if runtime.get("find-process-mode") not in ("strict", "always"):
        return "warning", OFF
    total = sum(r.app_count for r in owned)
    first = sum(r.app_count for r in owned if "-first-" in r["payload"])
    return "info", (f"已核对 {total} 个应用，其中 {first} 个应用优先。域名检查按默认分流判断，"
                    "未验证每个进程的实际连接。")


@dataclass(frozen=True)
class LiveResult:
    state: AppState
    previous: OldConnections | None


class AppliedPendingReview(AppRuleError):
    """The manifest committed. Do not refresh providers or undo files on this path."""
    committed = True
    reason = "external_change"

    def __init__(self):
        super().__init__("应用分流已应用，外部状态已变化或无法核实，请刷新后核对。")


def expected_after_commit(state, target):
    """Backends declare deterministic normalization before any side effects."""
    expected = replace(state, saved=target)
    declare = getattr(fl.local_backend, 'expected_app_state', None)
    if declare is None:
        return expected
    declared = declare(expected)
    if (not isinstance(declared, AppState) or declared.profile != state.profile
            or declared.controller != state.controller or declared.saved != target):
        raise AppRuleError(STALE)
    return declared



def apply_live(root, api, state, target, *, repair=False):
    """Update only changed files. Preserve previous routing on recoverable failure."""
    if not _CHANGES.acquire(blocking=False):
        raise AppRuleError("正在切换应用通道，请稍候。")
    batch = FileBatch()
    committed = False
    try:
        if state != read_state(root) or not state.installed or (repair and target != state.saved):
            raise AppRuleError(STALE)
        expected = expected_after_commit(state, target)
        runtime = inspect_live(root, api, state, repair=repair)
        updates = changes(root, target, state.saved, repair=repair)
        change = one_change(state.saved, target)
        previous = capture(api, state, target, change) if not repair else None
        for name, path, old, new, _ in updates:
            if state != read_state(root):
                raise AppRuleError(STALE)
            safe_file(root, path.relative_to(root))
            batch.write(path, old, new, name)
            api.refresh_rule_provider(name)
        if repair:
            touched = {row[0] for row in updates}
            for name, _, _ in target.files():
                if name not in touched:
                    if read_state(root) != state:
                        raise AppRuleError(STALE)
                    api.refresh_rule_provider(name)
        _ready(api)
        _check_order(state, api.raw_rules())
        _check_providers(root, api, target)
        if read_state(root) != state or changes(root, target, target):
            raise AppRuleError(STALE)
        batch.commit(root, target, state.saved)
        committed = True
        updated = read_state(root)
        if updated != expected:
            raise AppRuleError(STALE)
        if inspect_live(root, api, updated) != runtime:
            raise AppRuleError(STALE)
        batch.check()
        return LiveResult(updated, previous)
    except Exception as exc:
        # A rename can succeed before staging cleanup or the last FileBatch
        # check fails. Only the pre-publication side of that boundary may undo.
        if not committed and batch.done and batch.done[-1].path == manifest(root, target.profile):
            intent = batch.done[-1]
            try:
                committed = file_revision(intent.path) != intent.publication.before
            except OSError:
                committed = True
        if committed:
            raise AppliedPendingReview() from exc
        if not batch.done:
            if isinstance(exc, AppRuleError):
                raise
            raise AppRuleError(UNAVAILABLE) from exc

        def refresh_original(name):
            if read_state(root) != state:
                raise AppRuleError(STALE)
            api.refresh_rule_provider(name)

        restored = batch.undo(refresh_original)
        if restored:
            try:
                inspect_live(root, api, state)
            except (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error):
                restored = False
        if restored:
            raise AppRuleError("切换未完成，已恢复并核对原规则。请刷新后再试。") from exc
        raise AppRuleError("切换中断，无法确认运行状态。请刷新检查后重新同步。") from exc
    finally:
        _CHANGES.release()


def disconnect_previous(root, api, state, previous):
    """After a separate confirmation, intersect pre-switch IDs with current ownership."""
    if not isinstance(previous, OldConnections) or not previous.valid(state):
        raise AppRuleError("这次切换的旧连接记录已过期，未断开连接。")
    if not _CHANGES.acquire(blocking=False):
        raise AppRuleError("应用分流正在更新，未断开连接。")
    sent = 0
    try:
        inspect_live(root, api, state)
        expires = time.monotonic() + 10
        authorized = set(previous.identities)
        remaining = authorized & matching(api, state, previous.name, previous.first)
        for identity in previous.identities:
            # An expired stream needs no extra full-table read. The last read
            # after each DELETE doubles as a fresh identity check for the next.
            if identity not in remaining:
                continue
            if state != read_state(root):
                raise AppRuleError(STALE)
            if not previous.valid(state) or time.monotonic() > expires:
                break
            api.close_application_connection(identity[0])
            sent += 1
            remaining = remaining & matching(api, state, previous.name, previous.first)
        if read_state(root) != state:
            raise AppRuleError(STALE)
        if remaining:
            return f"已请求断开 {sent} 条，仍有 {len(remaining)} 条旧连接。需要时请在应用内重连。"
        if not sent:
            return "已没有可确认的旧连接，未发送断开请求。"
        return f"已请求断开 {sent} 条旧连接，复查未发现仍匹配的旧连接。是否重连由应用决定。"
    except (ValueError, OSError, TypeError, KeyError, sqlite3.Error, RecursionError) as exc:
        raise AppRuleError(f"已确认 {sent} 条断开请求。连接状态无法继续核对，已停止操作。") from exc
    finally:
        _CHANGES.release()

"""Per-profile Windows application assignments and FlClash's local rule files.

The small manifest is the last committed state. The rule files are derived,
never imported as user input and never allowed to specify an output path.
"""
import ctypes
import hashlib
import json
import os
import re
import secrets
import stat
import unicodedata
from ctypes import wintypes
from dataclasses import dataclass, replace
from pathlib import Path

from file_ops import Publication, atomic_write, checked_bytes, file_revision, retry_if_busy, unlink_verified

CHANNELS = {
    "google": "Google / 反重力", "codex": "Codex 国际", "claude": "Claude",
    "muse": "Muse / Meta", "other": "其他流量", "direct": "直连",
}
PREFIX = "FMApp-"
START = "/* MONITOR_APPS */"
END = "/* MONITOR_APPS_END */"
SPEC = START + "null" + END
MAX_APPS = 256
MAX_FILE = 256 * 1024
PROTECTED = {
    "flclash.exe", "flclashcore.exe", "flclash-core.exe", "flclashservice.exe",
    "clash.exe", "clash-meta.exe", "mihomo.exe", "flclashmonitor.exe",
    "svchost.exe", "lsass.exe", "wininit.exe", "winlogon.exe", "csrss.exe",
    "smss.exe", "services.exe", "system.exe", "dwm.exe", "conhost.exe",
}


class AppRuleError(ValueError):
    """A safe user-facing reason, with no local path, secret or process list."""


def exe_name(value):
    if not isinstance(value, str):
        raise AppRuleError("请选择正在运行的应用，或输入完整进程名，如 chrome.exe。")
    name = value.strip(" ")
    if (not 5 <= len(name) <= 255 or not name.lower().endswith(".exe")
            or len(name.encode("utf-16-le", "replace")) > 510 or not name[:-4].strip(". ")
            or name.startswith(("#", ".")) or any(c in '<>:"/\\|?*,' or unicodedata.category(c).startswith("C")
                                                  for c in name)):
        raise AppRuleError("请输入单个 .exe 文件名，不带路径、逗号或通配符。")
    if name.lower() in PROTECTED or name.lower().startswith(("flclashmonitor-", "mihomo-windows-")):
        raise AppRuleError("不能为代理内核、监控器或系统关键进程设置通道。")
    return name


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
        ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
        ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
        ("exe", wintypes.WCHAR * 260),
    ]


def _process_names():
    """Take one read-only Unicode process snapshot, without parsing tasklist output."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    snapshot = kernel.CreateToolhelp32Snapshot
    snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    snapshot.restype = wintypes.HANDLE
    first, following = kernel.Process32FirstW, kernel.Process32NextW
    for fn in (first, following):
        fn.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
        fn.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        row = _ProcessEntry()
        row.size = ctypes.sizeof(row)
        present = first(handle, ctypes.byref(row))
        while present:
            yield row.exe
            present = following(handle, ctypes.byref(row))
    finally:
        kernel.CloseHandle(handle)


def running_apps():
    """Names only. Invoked on demand on a worker, never persisted as a list."""
    if os.name != "nt":
        return ()
    names = {}
    for raw in _process_names():
        try:
            name = exe_name(raw)
        except AppRuleError:
            continue
        names.setdefault(name.lower(), name)
    return tuple(names[k] for k in sorted(names))


@dataclass(frozen=True)
class AppRule:
    name: str
    channel: str
    first: bool = False

    def __post_init__(self):
        object.__setattr__(self, "name", exe_name(self.name))
        if not isinstance(self.channel, str) or self.channel not in CHANNELS or type(self.first) is not bool:
            raise AppRuleError("请选择有效的通道和优先级。")
        if self.name.lower() == "codex.exe" and not self.first and self.channel != "codex":
            raise AppRuleError("codex.exe 已有专用进程规则。想改走其他通道，请选「应用优先」。")


def _profile(number):
    if type(number) is not int or not 0 < number < 2**63:
        raise AppRuleError("当前订阅标识无效。")
    return number


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(item):
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Registry:
    profile: int
    key: str
    rules: tuple = ()

    def __post_init__(self):
        _profile(self.profile)
        if not isinstance(self.key, str) or not re.fullmatch("[0-9a-f]{24}", self.key):
            raise AppRuleError("应用分流标识异常，请检查此订阅的本地记录。")
        if (not isinstance(self.rules, tuple) or any(not isinstance(r, AppRule) for r in self.rules)
                or len({r.name.lower() for r in self.rules}) != len(self.rules)):
            raise AppRuleError("同一进程只能指定一个通道，请检查已保存的应用。")
        if len(self.rules) > MAX_APPS:
            raise AppRuleError(f"每份订阅最多设置 {MAX_APPS} 个应用。")

    @classmethod
    def new(cls, profile):
        return cls(profile, secrets.token_hex(12))

    def change(self, name, channel, first=False):
        name = exe_name(name)
        name = next((r.name for r in self.rules if r.name.lower() == name.lower()), name)
        keep = [item for item in self.rules if item.name != name]
        if channel is not None:
            keep.append(AppRule(name, channel, first))
        return replace(self, rules=tuple(sorted(keep, key=lambda item: item.name.lower())))

    def pack(self):
        data = {"version": 1, "profile": self.profile, "key": self.key,
                "rules": [[r.name, r.channel, r.first] for r in self.rules]}
        data["sha256"] = _digest(_json(data).encode())
        return (_json(data) + "\n").encode()

    def groups(self):
        for first in (True, False):
            for channel in CHANNELS:
                name = f"{PREFIX}{self.key}-{'first' if first else 'rest'}-{channel}"
                yield name, first, channel

    def paths(self):
        # FlClash lib/common/task.dart confineProviders() and string.dart toMd5().
        result = {}
        for name, _, _ in self.groups():
            filename = hashlib.md5(f"rule-providers/{name}".encode(), usedforsecurity=False).hexdigest()
            result[name] = f"profiles/providers/{self.profile}/rules/{filename}"
        return result

    def files(self):
        for name, first, channel in self.groups():
            names = [r.name for r in self.rules if (r.first, r.channel) == (first, channel)]
            yield name, file_content(name, names), len(names)

    def enable(self, script, restore_mode):
        if script.count(SPEC) != 1 or restore_mode not in ("", "off", "missing"):
            raise AppRuleError("应用分流模板不完整，请更新监控器。")
        data = {"key": self.key, "restore": restore_mode, "paths": self.paths()}
        return script.replace(SPEC, START + _json(data) + END)


def spec_from_script(script):
    header = script.partition("\nfunction main(config) {")[0]
    if START not in header or SPEC in header:
        return None
    try:
        data = json.loads(header.split(START, 1)[1].split(END, 1)[0])
        if (not isinstance(data, dict) or not isinstance(data["key"], str)
                or not re.fullmatch("[0-9a-f]{24}", data["key"])
                or data["restore"] not in ("", "missing", "off") or not isinstance(data["paths"], dict)):
            raise ValueError
        return data
    except (ValueError, KeyError, RecursionError) as exc:
        raise AppRuleError("应用分流脚本的标记已损坏，未覆盖原文件。") from exc


def file_content(name, names):
    body = "".join(f"PROCESS-NAME,{exe}\n" for exe in names).encode()
    return f"# FlClashMonitor v1 {name} {_digest(body)}\n".encode() + body


def _owned(name, raw):
    header, sep, body = raw.partition(b"\n")
    return sep and header == f"# FlClashMonitor v1 {name} {_digest(body)}".encode()


def safe_file(root, relative):
    """Reject redirected paths even for a not-yet-created final file."""
    path = root
    for part in Path(relative).parts:
        if part in ("..", ".") or any(c in part for c in ":\\/"):
            raise AppRuleError("应用分流文件路径不安全。")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise AppRuleError("应用分流目录存在链接，已停止操作。")
    return path


def contents(path):
    try:
        if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > MAX_FILE:
            raise AppRuleError("应用分流文件格式或大小异常，未覆盖。")
        return retry_if_busy(lambda: checked_bytes(path, MAX_FILE))
    except FileNotFoundError:
        return None


def manifest(root, profile):
    return safe_file(root, f"flclashmonitor-apps-{_profile(profile)}.json")


def load_registry(root, profile, spec=None):
    raw = contents(manifest(root, profile))
    if raw is None and spec is None:
        return None
    try:
        data = json.loads(raw or b"")
        app = Registry(data["profile"], data["key"], tuple(AppRule(*r) for r in data["rules"]))
        if (app.profile != profile or raw != app.pack()
                or spec and (app.key != spec["key"] or app.paths() != spec["paths"])):
            raise ValueError
        return app
    except (TypeError, KeyError, ValueError, RecursionError) as exc:
        raise AppRuleError("此订阅的应用分流记录缺失或已被改动，未覆盖。请先恢复记录。") from exc


def changes(root, app, previous, *, repair=False):
    """Validate the complete snapshot before the first write. Add before removing."""
    if previous and (app.profile, app.key) != (previous.profile, previous.key):
        raise AppRuleError("订阅或应用分流标识发生变化，请刷新。")
    before = {k: data for k, data, _ in previous.files()} if previous else {}
    paths = app.paths()
    updates = []
    for name, data, count in app.files():
        path = safe_file(root, paths[name])
        raw = contents(path)
        if raw is not None and not _owned(name, raw):
            raise AppRuleError("同名规则文件不属于监控器或被外部编辑，未覆盖。")
        if not repair and raw != before.get(name):
            raise AppRuleError("本地规则和保存记录不一致，请先点「重新同步」。")
        if raw != data:
            updates.append((name, path, raw, data, count))
    updates.sort(key=lambda change: change[4] <= (change[2] or b"").count(b"\n") - 1)
    return updates


@dataclass(repr=False)
class _Intent:
    path: Path
    old: bytes | None
    new: bytes
    provider: str
    publication: Publication
    old_digest: bytes | None
    new_digest: bytes


@dataclass(frozen=True)
class RollbackResult:
    restored: tuple
    unchanged: tuple
    conflicts: tuple
    unverified: tuple
    refresh_failed: tuple

    @property
    def complete(self):
        return not (self.conflicts or self.unverified or self.refresh_failed)


class FileBatch:
    """Record intent before any rename. A failed write permanently blocks commit."""

    limit = MAX_FILE

    def __init__(self):
        self.done = []
        self._watched = {}
        self.failed = False
        self.rollback = None

    def read_published(self, path):
        return contents(path)

    def _publish(self, path, data, **options):
        atomic_write(path, data, **options)

    def _matches(self, path, revision, data):
        return (file_revision(path) == revision and self.read_published(path) == data
                and file_revision(path) == revision)

    def watch(self, path, data):
        revision = file_revision(path)
        if not self._matches(path, revision, data):
            raise OSError("文件已被外部修改，请核对后重试。")
        self._watched[path] = revision, data
        return revision

    def write(self, path, old, new, provider=""):
        if self.failed or self.rollback is not None:
            raise OSError("本次文件写入已终止，请重新核对。")
        try:
            if len(new) > self.limit or (old is not None and len(old) > self.limit):
                raise ValueError("文件超过允许的大小，未写入。")
            if old == new:
                self.watch(path, old)
                return
            revision = file_revision(path)
            if old is None and revision is not None:
                raise FileExistsError("目标文件已存在，未覆盖。")
            if old is not None and (revision is None or revision[2] != len(old)):
                raise OSError("文件已变化，未覆盖。")
            publication = Publication(revision)
            intent = _Intent(path, old, new, provider, publication,
                             hashlib.sha256(old).digest() if old is not None else None,
                             hashlib.sha256(new).digest())
            self.done.append(intent)
            self._publish(path, new, expected=old, publication=publication)
            self._check_intent(intent)
        except Exception:
            self.failed = True
            raise

    def _check_intent(self, item):
        staged = item.publication.staged
        if staged is None or not self._matches(item.path, staged, item.new):
            raise OSError("保存期间文件已变化或无法核实，请核对后重试。")

    def check(self):
        if self.failed or self.rollback is not None:
            raise OSError("本次文件写入未完整确认，不能提交。")
        try:
            for item in self.done:
                self._check_intent(item)
            for path, (revision, data) in self._watched.items():
                if not self._matches(path, revision, data):
                    raise OSError("保存期间文件已变化，请核对后重试。")
        except Exception:
            self.failed = True
            raise

    def commit(self, root, app, previous):
        self.check()
        self.write(manifest(root, app.profile), previous.pack() if previous else None, app.pack())
        self.check()

    def _restore(self, item):
        path, old, new = item.path, item.old, item.new
        before, staged = item.publication.before, item.publication.staged
        if self._matches(path, before, old):
            return "unchanged"
        if staged is None or not self._matches(path, staged, new):
            return "conflicts"
        if old is None:
            retry_if_busy(lambda: unlink_verified(path, staged, new))
            restored = None
        else:
            undo = Publication(staged)
            try:
                self._publish(path, old, expected=new, publication=undo)
            except OSError:
                # The undo itself may have succeeded before staging cleanup failed.
                if undo.staged is None or not self._matches(path, undo.staged, old):
                    raise
            restored = undo.staged
        return "restored" if self._matches(path, restored, old) else "conflicts"

    def undo(self, refresh=None):
        if self.rollback is not None:
            return self.rollback.complete
        results = {name: [] for name in ("restored", "unchanged", "conflicts", "unverified", "refresh_failed")}
        for item in reversed(self.done):
            try:
                status = self._restore(item)
            except Exception:
                # Distinguish a competing replacement during retry from an unreadable file.
                try:
                    status = ("unverified" if self._matches(item.path, item.publication.staged, item.new)
                              else "conflicts")
                except Exception:
                    status = "unverified"
            results[status].append(item.path)
            if status == "restored" and item.provider and refresh:
                try:
                    refresh(item.provider)
                except Exception:
                    results["refresh_failed"].append(item.path)
        self.rollback = RollbackResult(**{key: tuple(value) for key, value in results.items()})
        return self.rollback.complete

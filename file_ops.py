"""Small, bounded file operations for Windows settings, history and staged updates."""

from dataclasses import dataclass
import os
import stat
from pathlib import Path
import tempfile
import time


# Windows can report ACCESS_DENIED for a transient share conflict on replace.
# The normal path never sleeps. Keep even repeated failures bounded on the UI thread.
_LOCK_DELAYS = (0.004, 0.012, 0.032, 0.064)
_ANY = object()


def retry_if_busy(operation):
    """Only retry idempotent operations and unsuccessful atomic renames."""
    for delay in _LOCK_DELAYS:
        try:
            return operation()
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
        time.sleep(delay)
    return operation()


@dataclass
class Publication:
    """The staged file's identity is known even if rename succeeds and cleanup fails."""
    before: tuple | None
    staged: tuple | None = None


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def file_revision(path):
    """Refuse redirects anywhere in the path and aliased/non-regular leaves."""
    path = Path(path).absolute()
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return None
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise OSError("文件路径存在链接，已停止操作。")
        if part == path:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("文件类型或链接数异常，已停止操作。")
            return _identity(info)
        if not stat.S_ISDIR(info.st_mode):
            raise OSError("保存目录已变化，已停止操作。")


def _read_handle(stream, revision, limit):
    info = os.fstat(stream.fileno())
    if _identity(info) != revision or info.st_nlink != 1 or info.st_size > limit:
        raise OSError("文件身份或大小已变化，请重新核对。")
    data = stream.read(limit + 1)
    if len(data) != info.st_size or _identity(os.fstat(stream.fileno())) != revision:
        raise OSError("读取期间文件已变化，请重新核对。")
    return data


def checked_bytes(path, limit):
    revision = file_revision(path)
    if revision is None:
        return None
    with path.open("rb") as stream:
        data = _read_handle(stream, revision, limit)
    if file_revision(path) != revision:
        raise OSError("读取期间文件已变化，请重新核对。")
    return data


def _unlink_windows(path, revision, expected):
    # Deny concurrent writes and renames until the checked handle is closed.
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    create.restype = wintypes.HANDLE
    dispose = kernel.SetFileInformationByHandle
    dispose.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    dispose.restype = wintypes.BOOL
    # GENERIC_READ | DELETE, FILE_SHARE_READ, OPEN_EXISTING, OPEN_REPARSE_POINT.
    handle = create(str(path), 0x80010000, 1, None, 3, 0x00200000, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    try:
        stream = open(fd, "rb")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with stream:
        if (_read_handle(stream, revision, len(expected)) != expected
                or file_revision(path) != revision):
            raise OSError("文件已被外部修改，未删除。")
        delete = wintypes.BOOL(1)
        if not dispose(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):  # FileDispositionInfo
            raise ctypes.WinError(ctypes.get_last_error())


def unlink_verified(path, revision, expected):
    """One attempt only. The caller retries this whole operation on sharing conflicts."""
    if revision is None or file_revision(path) != revision:
        raise OSError("文件身份已变化，未删除。")
    if os.name == "nt":
        _unlink_windows(path, revision, expected)
    elif checked_bytes(path, len(expected)) == expected and file_revision(path) == revision:
        path.unlink()
    else:
        raise OSError("文件已被外部修改，未删除。")


def _stamp(path):
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return _identity(stat)


def replace_staged(source, target, *, expected=_ANY, publication=None):
    """Publish the same staged bytes on each attempt. Never unlink the target first.

    An explicit bytes value guards the live configuration while its backup is
    being written. None requests create-only behavior, including at first use.
    """
    source, target = Path(source), Path(target)
    original = _stamp(target)
    if expected is None and original is not None:
        raise FileExistsError("目标文件已存在，未覆盖")

    def publish():
        if publication is not None:
            if (file_revision(source) != publication.staged
                    or file_revision(target) != publication.before):
                raise OSError("保存期间文件身份已变化，已保留外部修改。")
        if expected is None:
            if os.name == "nt":
                source.rename(target)  # Windows rename refuses an existing destination.
            else:
                os.link(source, target)  # Caller cleans up the staging name.
            return
        if publication is not None:
            if (file_revision(source) != publication.staged
                    or checked_bytes(target, len(expected)) != expected
                    or file_revision(target) != publication.before):
                raise OSError("保存期间文件已变化，已保留外部修改，请核对后重试")
        elif _stamp(target) != original or (expected is not _ANY and (
                original is None or original[2] != len(expected) or target.read_bytes() != expected)):
            raise OSError("保存期间文件已变化，已保留外部修改，请核对后重试")
        if os.name == "nt" and publication is not None:
            # Reopen immediately before replacement, also on sharing retries.
            # A same-size external edit may have the original timestamp.
            with target.open("rb") as current:
                if (_read_handle(current, publication.before, len(expected)) != expected
                        or file_revision(target) != publication.before):
                    raise OSError("替换前文件已被外部修改，未覆盖。")
        os.replace(source, target)

    retry_if_busy(publish)


def atomic_write(path, data, *, expected=_ANY, durable=True, publication=None):
    """Write a same-directory temporary file, flush once and publish atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if publication is not None and expected is _ANY:
        if file_revision(path) != publication.before:
            raise OSError("目标文件身份已变化，未覆盖。")
        expected = None if publication.before is None else checked_bytes(path, publication.before[2])
        if publication.before is not None and expected is None:
            raise OSError("目标文件已移除，未重新创建。")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    staged_id = staged_revision = None

    def discard_staging():
        if staged_id is None:
            return
        current = _stamp(tmp)
        if current is None:
            return
        if current[:2] != staged_id:
            raise OSError("暂存路径已变化，未删除。")
        if os.name != "nt" and expected is None and _stamp(path) == current:
            # A successful create-only link temporarily shares the inode.
            tmp.unlink()
        elif staged_revision is not None:
            unlink_verified(tmp, staged_revision, data)
        else:
            # Opening or writing failed. Verify even an empty staging file.
            unlink_verified(tmp, current, data[:current[2]])

    try:
        staged_id = _identity(os.fstat(fd))[:2]
        out = os.fdopen(fd, "wb")
        fd = None
        with out:
            out.write(data)
            if durable:
                out.flush()
                os.fsync(out.fileno())
        if publication is None:
            replace_staged(tmp, path, expected=expected)
        else:
            publication.staged = staged_revision = file_revision(tmp)
            if (staged_revision is None or staged_revision[:2] != staged_id
                    or staged_revision[2] != len(data) or checked_bytes(tmp, len(data)) != data):
                raise OSError("暂存文件已变化，未覆盖。")
            replace_staged(tmp, path, expected=expected, publication=publication)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass
        try:
            retry_if_busy(discard_staging)
        except Exception:
            pass  # Never mask the original write or publication failure.
        raise
    else:
        retry_if_busy(discard_staging)

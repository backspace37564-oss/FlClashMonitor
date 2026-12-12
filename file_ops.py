"""Small, bounded file operations for Windows settings, history and staged updates."""

import os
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


def _stamp(path):
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def replace_staged(source, target, *, expected=_ANY):
    """Publish the same staged bytes on each attempt. Never unlink the target first.

    An explicit bytes value guards the live configuration while its backup is
    being written. None requests create-only behavior, including at first use.
    """
    source, target = Path(source), Path(target)
    original = _stamp(target)
    if expected is None and original is not None:
        raise FileExistsError("目标文件已存在，未覆盖")

    def publish():
        if expected is None:
            if os.name == "nt":
                source.rename(target)  # Windows rename refuses an existing destination.
            else:
                os.link(source, target)  # Caller cleans up the staging name.
            return
        if _stamp(target) != original or (expected is not _ANY and (
                original is None or original[2] != len(expected) or target.read_bytes() != expected)):
            raise OSError("保存期间文件已变化，已保留外部修改，请核对后重试")
        os.replace(source, target)

    retry_if_busy(publish)


def atomic_write(path, data, *, expected=_ANY, durable=True):
    """Write a same-directory temporary file, flush once and publish atomically."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            if durable:
                out.flush()
                os.fsync(out.fileno())
        replace_staged(tmp, path, expected=expected)
    finally:
        retry_if_busy(lambda: tmp.unlink(missing_ok=True))

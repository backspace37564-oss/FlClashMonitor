"""The Windows edition starts in classic mode until the user explicitly switches."""
from pathlib import Path
import os
import subprocess
import sys

from file_ops import atomic_write, retry_if_busy


def data_dir():
    return Path(os.environ["LOCALAPPDATA"]) / "RouteWatch"


def independent_selected():
    path = data_dir() / "monitor-mode"
    try:
        return retry_if_busy(path.read_bytes) == b"independent\n"
    except FileNotFoundError:
        return False


def select_independent(enabled):
    # This must never touch either monitor's configuration or proxy lease.
    atomic_write(data_dir() / "monitor-mode", b"independent\n" if enabled else b"classic\n")


repair_digest = ''


def relaunch():
    # Only after the previous instance event has been released and the backend closed.
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args.append(str(Path(__file__).resolve().parent.parent / "routewatch.py"))
    subprocess.Popen([*args, "--mode-changed"],
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1",
                              ROUTEWATCH_CACHE_REPAIR=repair_digest),
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

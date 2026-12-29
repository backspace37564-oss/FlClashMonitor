"""Narrow Windows adapter for FlClash's own native tray menu.

The client can map WM_CLOSE to "hide". Its Exit action also drains the
proxy/DNS queues and stops the core. Never synthesize global input or send
an unverified command number. See REFERENCES.md for the supported menu.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import threading
import time
import uuid


# Show, Start, Stop, Exit, in FlClash's native menu order. A command is
# actionable only if the anchors and the action are in the same language.
_LABELS = (
    ("显示", "启动", "暂停", "退出"),
    ("顯示", "啟動", "暫停", "退出"),
    ("Show", "Start", "Stop", "Exit"),
    ("Mostrar", "Iniciar", "Detener", "Salir"),
    ("Afficher", "Démarrer", "Arrêter", "Quitter"),
    ("表示", "開始", "停止", "終了"),
    ("표시", "시작", "중지", "종료"),
    ("Показать", "Старт", "Стоп", "Выход"),
)


def menu_action(labels, action):
    """Return a verified zero-based position, or -1 if already running."""
    if action not in ("exit", "start") or not 4 <= len(labels) <= 96:
        return None
    text = tuple(label.partition("\t")[0].strip() for label in labels)
    for show, start, stop, leave in _LABELS:
        if (text[0] == show and text[1] in (start, stop) and text[-1] == leave
                and text.count(leave) == 1 and text.count(start) + text.count(stop) == 1):
            if action == "exit":
                return len(text) - 1
            return 1 if text[1] == start else -1
    return None


class _MenuBar(c.Structure):
    _fields_ = [("cbSize", w.DWORD), ("rcBar", w.RECT), ("hMenu", w.HMENU),
                ("hwndMenu", w.HWND), ("flags", w.DWORD)]


class _ThreadInfo(c.Structure):
    _fields_ = [("cbSize", w.DWORD), ("flags", w.DWORD), ("active", w.HWND),
                ("focus", w.HWND), ("capture", w.HWND), ("menu_owner", w.HWND),
                ("move", w.HWND), ("caret", w.HWND), ("rcCaret", w.RECT)]


class _Value(c.Union):
    _fields_ = [("value", w.LONG), ("wide", c.c_int64), ("record", c.c_void_p * 2)]


class _Child(c.Structure):
    # VARIANT passed by value (VT_I4). Keep the native union's alignment.
    _anonymous_ = ("data",)
    _fields_ = [("vt", w.WORD), ("reserved", w.WORD * 3), ("data", _Value)]


def _function(lib, name, returns, *types):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = returns, types
    return fn


def _invoke_accessible(popup, position, verify):
    """Invoke one standard pop-up item through Microsoft Active Accessibility."""
    com, acc = c.WinDLL("ole32"), c.WinDLL("oleacc")
    init = _function(com, "CoInitializeEx", w.LONG, c.c_void_p, w.DWORD)
    done = _function(com, "CoUninitialize", None)
    accessible = _function(acc, "AccessibleObjectFromWindow", w.LONG,
                           w.HWND, w.DWORD, c.c_void_p, c.POINTER(c.c_void_p))
    iid = c.create_string_buffer(uuid.UUID("618736e0-3c3d-11cf-810c-00aa00389b71").bytes_le)
    obj = c.c_void_p()
    initialized = init(None, 2)
    if initialized < 0 and initialized != -2147417850:  # RPC_E_CHANGED_MODE
        return False
    try:
        if accessible(popup, 0xFFFFFFFC, iid, c.byref(obj)) != 0 or not obj.value:
            return False
        table = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p))).contents
        release = c.WINFUNCTYPE(w.ULONG, c.c_void_p)(table[2])
        try:
            child = _Child(vt=3, value=position + 1)
            # IUnknown + IDispatch + IAccessible through accDoDefaultAction.
            invoke = c.WINFUNCTYPE(w.LONG, c.c_void_p, _Child)(table[25])
            return bool(verify() and invoke(obj, child) == 0)
        finally:
            release(obj)
    finally:
        if initialized >= 0:
            done()


# Profile writers reserve a generation without holding the admission lock
# across disk I/O. A committed Start owns a lease through the native call,
# including a late COM return after the caller has timed out.
_profile_gate = threading.Lock()
_profile_writer = threading.RLock()
_profile_generation = _writers = _starts = 0


@contextmanager
def profile_switch():
    global _profile_generation, _writers
    with _profile_writer:
        with _profile_gate:
            if _starts:
                raise BlockingIOError("代理启动请求正在提交，请稍后再切换主订阅。")
            _profile_generation += 1
            _writers += 1
        try:
            yield
        finally:
            with _profile_gate:
                _writers -= 1
                _profile_generation += 1


class StartGuard:
    """Separate slow evidence reads from the final in-memory admission."""
    def __init__(self, identity, allowed):
        self.identity, self.allowed = identity, allowed
        with _profile_gate:
            self.generation = _profile_generation

    def __call__(self):
        if not self.allowed() or not self.identity() or not self.allowed():
            return False
        with _profile_gate:
            return self._current()

    def _current(self):
        return not _writers and not _starts and self.generation == _profile_generation

    def reserve(self):
        global _starts
        if not self.allowed():
            return False
        with _profile_gate:
            if not self._current():
                return False
            _starts += 1
            return True

    @staticmethod
    def release():
        global _starts
        with _profile_gate:
            _starts -= 1


def _invoke(popup, position, verify, *, start_guard=None):
    """Return None if a command was committed but its completion is uncertain."""
    done = threading.Event()
    deadline = time.monotonic() + 2.
    gate = threading.Lock()
    sent = committed = abandoned = False

    def commit():
        nonlocal committed
        if time.monotonic() >= deadline or not verify():
            return False
        # Re-read after menu validation, outside both short critical sections.
        if start_guard is not None and not start_guard():
            return False
        with gate:
            if abandoned or committed or time.monotonic() >= deadline:
                return False
            if start_guard is not None and not start_guard.reserve():
                return False
            committed = True
            return True

    def call():
        nonlocal sent
        try:
            sent = _invoke_accessible(popup, position, commit)
        except (OSError, ValueError, c.ArgumentError):
            pass
        finally:
            if committed and start_guard is not None:
                start_guard.release()
            done.set()

    try:
        threading.Thread(target=call, daemon=True).start()
    except (OSError, RuntimeError):
        return False
    done.wait(2.)
    with gate:
        abandoned = True
        if sent:
            return True
        return None if committed else False


class _Windows:
    def __init__(self):
        u = c.WinDLL("user32", use_last_error=True)
        self.callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        self.enum = _function(u, "EnumWindows", w.BOOL, self.callback, w.LPARAM)
        self.owner = _function(u, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
        self.kind = _function(u, "GetClassNameW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.title = _function(u, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
        self.visible = _function(u, "IsWindowVisible", w.BOOL, w.HWND)
        self.post = _function(u, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
        self.info = _function(u, "GetGUIThreadInfo", w.BOOL, w.DWORD, c.POINTER(_ThreadInfo))
        self.menu = _function(u, "GetMenuBarInfo", w.BOOL, w.HWND, w.LONG, w.LONG, c.POINTER(_MenuBar))
        self.count = _function(u, "GetMenuItemCount", c.c_int, w.HMENU)
        self.text = _function(u, "GetMenuStringW", c.c_int, w.HMENU, w.UINT, w.LPWSTR, c.c_int, w.UINT)
        self.state = _function(u, "GetMenuState", w.UINT, w.HMENU, w.UINT, w.UINT)

    def windows(self, pid, kind, thread=None):
        found = []
        buf, owner = c.create_unicode_buffer(256), w.DWORD()

        @self.callback
        def each(hwnd, _):
            tid = self.owner(hwnd, c.byref(owner))
            if (tid and owner.value == pid and (not thread or tid == thread)
                    and self.kind(hwnd, buf, len(buf)) and buf.value == kind):
                matches = (self.visible(hwnd) if kind == "#32768"
                           else self.title(hwnd, buf, len(buf)) and buf.value == "FlClash")
                if matches:
                    found.append((hwnd, tid))
            return True

        if not self.enum(each, 0):
            raise OSError("无法确认 FlClash 窗口。")
        return found

    def popup(self, pid, window, thread):
        info = _ThreadInfo(cbSize=c.sizeof(_ThreadInfo))
        if not self.info(thread, c.byref(info)) or info.menu_owner != window:
            return None
        menus = self.windows(pid, "#32768", thread)
        return menus[0][0] if len(menus) == 1 else None

    def read(self, hwnd, action):
        bar = _MenuBar(cbSize=c.sizeof(_MenuBar))
        if not self.menu(hwnd, -4, 0, c.byref(bar)) or not bar.hMenu:
            return None
        count = self.count(bar.hMenu)
        if not 4 <= count <= 96:
            return None
        labels, buf = [], c.create_unicode_buffer(256)
        for i in range(count):
            labels.append(buf.value if self.text(bar.hMenu, i, buf, len(buf), 0x400) else "")
        index = menu_action(labels, action)
        # Disabled, greyed, a submenu or separator: no safe default action.
        if index is None or self.state(bar.hMenu, max(1, index), 0x400) & 0x813:
            return None
        return bar.hMenu, index, tuple(labels)


def request(pid, executable, action, image, *, valid=lambda: True):
    """Read status or request one action. The caller verifies the actual outcome."""
    if action not in ("exit", "start", "status", "close"):
        raise ValueError("无效的 FlClash 操作")
    target = Path(executable).resolve()
    if target.name.casefold() != "flclash.exe":
        return "denied"
    api = _Windows()
    windows = api.windows(pid, "FLUTTER_RUNNER_WIN32_WINDOW")
    if len(windows) != 1:
        return "unavailable"
    window, thread = windows[0]

    def same_window():
        return (valid() and image(pid) == target
                and api.windows(pid, "FLUTTER_RUNNER_WIN32_WINDOW") == windows)

    if not same_window():
        return "denied"
    if api.windows(pid, "#32768"):
        return "busy"
    if action == "close":
        if not same_window():
            return "denied"
        return "sent" if api.post(window, 0x10, 0, 0) else "denied"
    # FlClash 0.9.3 TrayPlugin: notify this instance's icon, never the shell.
    if not api.post(window, 0x401, 1, 0x205):
        return "denied"
    deadline = time.monotonic() + 1.8
    popup, invoked = None, False
    try:
        while time.monotonic() < deadline and valid():
            popup = api.popup(pid, window, thread)
            if popup:
                command = api.read(popup, "start" if action == "status" else action)
                if not command:
                    return "unavailable"
                if command[1] == -1:
                    return "running"
                if action == "status":
                    return "stopped"

                def verify():
                    return (same_window() and api.popup(pid, window, thread) == popup
                            and api.read(popup, action) == command)

                if action == "start" and isinstance(valid, StartGuard):
                    invoked = _invoke(popup, command[1], verify, start_guard=valid)
                else:
                    invoked = _invoke(popup, command[1], verify)
                if invoked is None:
                    # An in-flight COM call may return after the timeout. It
                    # must never be followed by another Start/Stop toggle.
                    return "uncertain"
                return "sent" if invoked else "unavailable"
            time.sleep(.04)
        return "unavailable"
    finally:
        # Only dismiss a menu that is still ours. No Escape, mouse or focus commands.
        if not popup:
            # Flutter builds the menu asynchronously. A cancellation can win
            # the race with TrackPopupMenu. Do not leave that late popup open.
            for _ in range(9):
                popup = api.popup(pid, window, thread)
                if popup or image(pid) != target:
                    break
                time.sleep(.05)
        if invoked is False and popup and api.popup(pid, window, thread) == popup and image(pid) == target:
            api.post(window, 0x1F, 0, 0)  # WM_CANCELMODE

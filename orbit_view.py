"""Non-blocking optional homepage surface. Tk remains the owner of application state."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import subprocess
import threading
from time import monotonic
import tkinter as tk

from orbit_protocol import DashboardSession, action_signature
from page_deck import focus_neighbor


def _return_keyboard(api, root, holder, destination):
    """Return input from an embedded child only while our own window has focus."""
    focus = api.GetFocus()
    if not focus or not (focus == holder or api.IsChild(holder, focus)):
        return False
    top = api.GetAncestor(root, 2)  # GA_ROOT
    if not top or api.GetForegroundWindow() != top:
        return False
    # Tk tracks a logical widget independently of the native focused HWND.
    # Restore both. Hiding a WebView does not release its keyboard focus.
    destination.focus_set()
    if api.GetForegroundWindow() == top and api.GetFocus() == focus:
        api.SetFocus(root)
    return True


def _keyboard_api():
    api = ctypes.WinDLL('user32')
    hwnd = ctypes.c_void_p
    for name, args in (('GetFocus', ()), ('GetForegroundWindow', ()), ('SetFocus', (hwnd,)),
                       ('GetAncestor', (hwnd, ctypes.c_uint)), ('IsChild', (hwnd, hwnd))):
        method = getattr(api, name)
        method.argtypes = args
        method.restype = ctypes.c_int if name == 'IsChild' else hwnd
    return api


def install_dashboard(app):
    """Never start a browser on classic/low resource mode or on an unsupported install."""
    exe = Path(__file__).resolve().parent / "orbit-host" / "OrbitView.exe"
    if os.name == "nt" and exe.is_file():
        app.home.accelerator = EmbeddedHome(app, exe)


def _encode(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=True, allow_nan=False, separators=(',', ':'))


class Channel:
    """Separate reader/writer threads. No pipe I/O, waits or JSON encoding on Tk."""

    def __init__(self, exe, parent, dark):
        self.args = [str(exe), str(parent), str(os.getpid()), 'dark' if dark else 'light']
        self.folder = exe.parent
        self.input, self.output = Queue(96), Queue(64)
        self.stopped = threading.Event()
        self.failed = threading.Event()
        self.reason = ""
        threading.Thread(target=self._run, name="OrbitView", daemon=True).start()

    def _error(self, reason):
        if not self.stopped.is_set():
            self.reason = reason
            self.failed.set()

    def send(self, value):
        if not self.stopped.is_set():
            try:
                self.output.put_nowait(value)
            except Full:
                self._error("busy")

    def close(self):
        self.stopped.set()
        try:
            self.output.put_nowait('@close')
        except Full:
            pass  # Writer checks stopped even when there is a backlog.

    def _write(self, pipe):
        try:
            with pipe:
                while True:
                    value = self.output.get()
                    if self.stopped.is_set():
                        pipe.write(b'@close\n')
                        pipe.flush()
                        return
                    pipe.write(_encode(value).encode('ascii') + b'\n')
                    pipe.flush()
        except (ValueError, TypeError, OSError):
            self._error("write")

    def _run(self):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(
            ('WEBVIEW2_', 'PYTHON', 'FLCLASHMONITOR_', '_PYI_'))}
        try:
            with subprocess.Popen(self.args, executable=self.args[0], cwd=self.folder, env=env,
                                  creationflags=subprocess.CREATE_NO_WINDOW,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as child:
                threading.Thread(target=self._write, args=(child.stdin,),
                                 name='OrbitViewSend', daemon=True).start()
                while not self.stopped.is_set():
                    raw = child.stdout.readline(8193)
                    if not raw or len(raw) > 8192:
                        self._error("closed")
                        break
                    if raw.startswith(b"@error"):
                        self._error("runtime")
                        break
                    if raw in (b"@previous\n", b"@next\n", b"@previous\r\n", b"@next\r\n"):
                        value = raw.strip().decode('ascii')
                    else:
                        value = json.loads(raw)
                        if type(value) is not dict:
                            continue
                    self.input.put_nowait(value)
                self.close()
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    child.terminate()
        except (OSError, TypeError, ValueError, Full, RecursionError):
            self._error("channel")


class EmbeddedHome:
    """An initially covered native child. Reveal only after the document has painted."""

    RETURN_GRACE_MS = 2400
    FALLBACK_NOTICE = "已临时使用轻量首页。可在「设置 → 外观」中点击「重试星轨」。"
    RETRY_NOTICE = "正在重新加载星轨，期间可继续使用轻量首页。"

    def __init__(self, app, exe):
        self._keyboard = _keyboard_api() if os.name == 'nt' else None
        self.app, self.home, self.exe = app, app.home, exe
        self.surface = self.home.surface
        self.session = DashboardSession(app)
        self.channel = self.host = self.job = self.last = None
        self.ready = self.shown = self.active = self.sized = self.blocked = False
        self.check_at = self.ping_at = self.deadline = 0.
        self._await_paint_until = 0.
        self._manual_retry = False
        self.failure = ""
        self.retries, self.retry_at = 0, 0.
        self.cached = self._park_job = None
        self._release_job = None
        self._focus_options = None
        for name in ("<Map>", "<Unmap>", "<Configure>", "<Destroy>"):
            self.home.bind(name, self._event, add='+')

    def _event(self, event):
        if event.widget is not self.home:
            return
        if event.type == tk.EventType.Destroy:
            self.blocked = True
            self._stop(destroy=True)
        elif event.type == tk.EventType.Unmap:
            self.leave()
        elif not self.blocked and self._release_job is None:
            self.sized = True
            self._queue(0)

    def preference_changed(self):
        if self.app.views.values.get('dashboard') != 'orbit':
            if self._manual_retry:
                self._replace_notice(self.RETRY_NOTICE, "已切换首页样式。", "gray")
                self._manual_retry = False
            # Close input and composition now. Switching styles twice while
            # WebView2 is still exiting can otherwise delay startup for seconds.
            # Keep no reusable pixels and never extend the disposable view's
            # deadline for unrelated preference changes.
            if (self.ready and self.channel and not self.channel.failed.is_set()
                    and not self.failure and not self.app._visual_hidden and not self.app.closing):
                if self._release_job is None:
                    self.cached = None
                    self._hide()
                    self._native()
                    self._release_job = self.home.after(self.RETURN_GRACE_MS, self._release)
            else:
                self._stop()
            self.blocked = False
            self.failure, self.retries, self.retry_at = "", 0, 0.
            return
        self._cancel_release()
        if not self.blocked and self.app.active_page == 5 and self.home.winfo_viewable():
            self.check_at = 0.
            self._queue(0)

    def retry(self):
        """A deliberate retry, never a loop triggered by unrelated preferences."""
        if not self.blocked or self.app.closing or self.app.views.values.get('dashboard') != 'orbit':
            return False
        self.blocked = False
        self.failure, self.retries, self.retry_at = "", 0, 0.
        self._manual_retry = True
        self._replace_notice(self.FALLBACK_NOTICE, self.RETRY_NOTICE, 'gray')
        self.preference_changed()
        return True

    def _replace_notice(self, old, new, color):
        # The footer also carries live connection and repair warnings.
        # A delayed renderer reply may only replace its own earlier notice.
        status = getattr(self.app, "status", None)
        if not self.app.closing and status is not None and status.get() == old:
            self.app.display(new, color)

    def _cancel_release(self):
        if self._release_job is not None:
            self.home.after_cancel(self._release_job)
            self._release_job = None

    def _release(self):
        self._release_job = None
        if self.app.views.values.get('dashboard') != 'orbit':
            self._stop()

    def _identity(self):
        if not self.surface.model:
            return None
        return (action_signature(self.surface), self.surface.slot, self.surface._palette['name'],
                self.app.views.values.get('accent', 'iris'), self.surface.route_first)

    def enter(self):
        """An explicit navigation can precede Map, or reuse a still-mapped page."""
        if self.blocked or self.app.closing or self._release_job is not None:
            return
        if (self.cached and self.channel and not self.channel.failed.is_set()
                and self._eligible() and self.cached == self._identity()):
            # Reuse only the pixels. The new session revision still
            # invalidates any queued click from a previous visit.
            if self._park_job is None and not self.active:
                # The document is still loaded but the compositor was
                # parked. Wake it under the outgoing page's cover before
                # mapping the host, avoiding a full second Tk dashboard.
                self.channel.send('@show')
            self.host.place(x=0, y=0, relwidth=1, relheight=1)
            self._reveal()
        else:
            self.cached = None
        # Map also requests a tick. Schedule one for an already mapped page,
        # without forcing another synchronous geometry pass.
        if self.job is None:
            self.job = self.home.after_idle(self._tick)

    def leave(self):
        if self._release_job is not None and (self.app._visual_hidden or self.app.closing):
            self._stop()
            return
        # Unmap and explicit navigation can both report the same departure.
        # A real minimize or shutdown must end even a pending grace period.
        if (self.app._visual_hidden or self.app.closing or self.app.active_page == 5
                or (not self.active and self._park_job is None)):
            self.cached = None
        self._hide()
        if self.shown:
            self._native()

    def _cancel_park(self):
        if self._park_job is not None:
            self.home.after_cancel(self._park_job)
            self._park_job = None

    def _park(self):
        self._park_job = None
        if not self.active and not self.shown and self.channel:
            # IsVisible=False suspends composition without navigating the
            # document. Keep its identity for the next eligibility check.
            self.channel.send('@hide')

    def _queue(self, ms):
        if self.job is None and not self.blocked:
            self.job = self.home.after(ms, self._tick)

    def _hide(self):
        self._await_paint_until = 0.
        if self.job is not None:
            self.home.after_cancel(self.job)
            self.job = None
        displayed = self.active or self.shown or self._park_job is not None
        if self.active:
            self.active = False
            self.session.invalidate()
            self.last = None
            if self.channel:
                self.channel.send({'type': 'reset'})
        if self.cached:
            # Keep only the last frame during a short round trip through
            # two other tabs. No hidden polling, picker, or active inputs.
            if self._park_job is None:
                self._park_job = self.home.after(self.RETURN_GRACE_MS, self._park)
        elif displayed:
            self._cancel_park()
            if self.channel:
                self.channel.send('@hide')

    def _handoff(self, destination):
        root = self.app.root
        if self._keyboard and self.host and not root.grab_current() and root.winfo_viewable():
            return _return_keyboard(self._keyboard, root.winfo_id(), self.host.winfo_id(), destination)
        return False

    def _native(self):
        if self.host:
            current = self.app.active_page
            target = self.app.nav_items[current] if current in range(len(self.app.nav_items)) else self.app.nav_items[5]
            if not self._handoff(target) and str(self.host.tk.call("focus", "-displayof", self.host)) == str(self.host):
                target.focus_set()
            self.host.place_forget()
            self.host.configure(takefocus=False)
        if self._focus_options:
            for widget, setting in self._focus_options:
                widget.configure(takefocus=setting)
            self._focus_options = None
        self.shown = False
        if getattr(self.surface, '_web_visible', False):
            self.surface._web_visible = False
            self.surface._reading_layout = None
            if self.home.winfo_viewable() and self.app.active_page == 5:
                self.surface._schedule_paint()

    def _stop(self, destroy=False):
        self._cancel_release()
        self.cached = None
        self._hide()
        if self.channel:
            self.channel.close()
            self.channel = None
        if not destroy:
            self._native()
            if self.host:
                self.host.destroy()
        self.host = None
        self.ready = False
        # Sequences and opaque picker references belong to a single document.
        # A newly spawned view starts numbering input at 1 again.
        if not destroy:
            self.session = DashboardSession(self.app)

    def _eligible(self):
        s = self.surface
        if not s.model or not s.orbit or self.app.views.values.get('dashboard') != 'orbit':
            return False
        if self.app.independent and not s._effective_launch():
            return False
        return (self.app.independent == s.model.independent and
                not (self.home.picker and self.home.picker.winfo_ismapped()))

    def _start(self, now):
        # Cancel only once the page actually became viewable. A second
        # click may have redirected a pending enter before its idle tick.
        self._cancel_park()
        if not self.host:
            self.host = tk.Frame(self.home, bd=0, highlightthickness=0, takefocus=False,
                                 bg=self.surface._palette["bg"])
            self.host.bind("<FocusIn>", self._focus)
        if not self.shown:
            self.host.lower()
            self.host.place(x=0, y=0, relwidth=1, relheight=1)
        if not self.channel:
            dark = self.surface._palette['name'] == 'dark'
            self.channel = Channel(self.exe, self.host.winfo_id(), dark)
        self.active = self.sized = True
        self.deadline, self.check_at, self.ping_at = now+12, 0., now+3
        if not self.ready:
            self.channel.send('@show')

    def _focus(self, _event):
        if self.shown and self.active and self.channel:
            self.channel.send('@focus')

    def _reveal(self):
        if not self.shown:
            self._focus_options = [(w, w.cget("takefocus")) for w in
                                   (self.surface, self.home.scrollbar, self.home.canvas)]
            for widget, _ in self._focus_options:
                widget.configure(takefocus=False)
            self.surface._stop_switch()
            self.surface._stop_arc()
            self.surface._stop_slide()
            self.surface._stop_reveal()
            self.surface._web_visible = self.shown = True
            self.host.configure(takefocus=True)
            self.host.lift()
            if self.host.tk.call("focus", "-displayof", self.host) == str(self.surface):
                self.host.focus_set()

    def _accept(self, event, now):
        if isinstance(event, str):
            if self.shown and self.last and not self.app.root.grab_current():
                widget = focus_neighbor(self.host, event == '@previous')
                if not widget or widget is self.host or str(widget).startswith(str(self.home)+"."):
                    widget = self.app.nav_items[5]
                if not self._handoff(widget):
                    widget.focus_set()
            return
        kind = event.get('type')
        if kind == 'ready':
            self.ready = True
            self.check_at = 0.
        elif kind == 'painted':
            if self.last and event.get('revision') == self.session.revision:
                self._await_paint_until = 0.
                # Record exactly what was sent. A controller update can have
                # changed the live model since this document last painted.
                self.cached = (self.session.signature, self.last['slot'], self.last['theme'],
                               self.last['accent'], self.last['routesFirst'])
                self._reveal()
                if self._manual_retry:
                    self._manual_retry = False
                    self._replace_notice(self.RETRY_NOTICE, "星轨首页已恢复。", "#219b67")
        elif kind == 'alive':
            if self.shown:
                self.deadline = now+12
        elif kind == 'failed':
            self.failure = 'render'
        elif self.shown and self.last and not self.app.root.grab_current():
            self.session.handle(event)
            self.check_at = 0.

    def _exchange(self, now):
        pipe = self.channel
        if pipe.failed.is_set() or now > self.deadline:
            self.failure = pipe.reason or 'timeout'
            return
        if self.sized:
            self.sized = False
            pipe.send('@size')
        for _ in range(12):
            try:
                event = pipe.input.get_nowait()
            except Empty:
                break
            self._accept(event, now)
            if not self.active or self.app.active_page != 5 or self.app.closing:
                return
        if not self.ready:
            return
        if self.ping_at <= now:
            self.ping_at = now+3
            pipe.send({'type': 'ping'})
        if self.check_at <= now:
            self.check_at = now+.12
            payload = self.session.state()
            if self.last != payload:
                if not self.last or self.last['theme'] != payload['theme']:
                    self.host.configure(bg=self.surface._palette["bg"])
                    pipe.send('@dark' if payload['theme'] == 'dark' else '@light')
                opening = self.last is None
                self.last = payload
                pipe.send(payload)
                if opening:
                    # A short, bounded receive burst avoids adding a full
                    # 15 ms polling interval after the browser's second RAF.
                    self._await_paint_until = now + .080
                    pipe.send('@show')
            while self.session.responses:
                pipe.send(self.session.responses.popleft())

    def _recover(self):
        reason = self.failure
        self._stop()
        if not self.retries and reason not in ('runtime', 'closed'):
            self.retries = 1
            self.failure = ""
            self.retry_at = monotonic()+3
            self._queue(3000)
            return
        self.blocked = True
        if self.home.winfo_viewable() and not self.app.closing:
            if self._manual_retry:
                self._replace_notice(self.RETRY_NOTICE, self.FALLBACK_NOTICE, "#deab22")
            else:
                self.app.display(self.FALLBACK_NOTICE, "#deab22")
        self._manual_retry = False

    def _tick(self):
        self.job = None
        if self.blocked or self._release_job is not None:
            return
        try:
            if self.app.closing or self.app.active_page != 5:
                self.leave()
                return
            if not self.home.winfo_viewable():
                # During a return Tk may need multiple idle passes before
                # the child's Map event. This is not a second departure:
                # keep the frame in place and let Map resume the session.
                if self.active:
                    self.leave()
                return
            if not self._eligible():
                if self.channel:
                    self._stop()
                if self.app.views.values.get('dashboard') == 'orbit':
                    self._queue(160)
                return
            now = monotonic()
            if now < self.retry_at:
                self._queue(max(1, round((self.retry_at-now)*1000)))
                return
            if not self.active:
                self._start(now)
            self._exchange(now)
            if self.failure:
                self._recover()
            elif self.active:
                self._queue(4 if now < self._await_paint_until else 15 if self.ready else 30)
        except Exception as exc:
            # An optional renderer must not take down monitoring or strand a blank window.
            self.failure = type(exc).__name__
            try:
                self._recover()
            except tk.TclError:
                self.blocked = True

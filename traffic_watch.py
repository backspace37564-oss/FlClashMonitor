"""An opt-in, read-only sampling window for the expanded application editor."""
import sqlite3
import threading
import time
from dataclasses import dataclass

import flclash_setup
from app_routes import MISSING, OFF, REPAIR, STALE, read_app_connections
from app_rules import AppRuleError, exe_name
from app_traffic import SLOTS, describe, saved_rule, summarize
from monitor import Controller as _ClassicController, controller_backoff


def traffic_wait(settings, error=None):
    seconds = (getattr(error, 'retry_after', 0) or 60) if getattr(error, 'status_code', None) == 429 else 0
    return controller_backoff(settings, 'traffic', seconds)


def Controller(settings):
    """Compatibility entry for synchronous callers without a pane."""
    backend = flclash_setup.local_backend
    return _ClassicController(settings) if backend is None else backend.app_controller(settings)


@dataclass(frozen=True, repr=False)
class ControllerSource:
    backend: object = None
    core: object = None
    root: object = None
    revision: object = None

    @classmethod
    def capture(cls, app):
        if not app.independent:
            return cls()
        backend = app.backend
        core = backend.core
        return cls(backend, core, backend.engine_root, getattr(getattr(core, 'pools', None), 'revision', None))

    def check(self):
        if self.backend is not None and (
                self.core is None or self.backend.core is not self.core or self.backend.engine_root != self.root
                or getattr(getattr(self.core, 'pools', None), 'revision', None) != self.revision):
            raise AppRuleError(STALE)

    def controller(self, settings):
        if self.backend is None:
            return _ClassicController(settings)
        self.check()
        api = self.backend.app_controller(settings)
        self.check()
        return api

    def route(self, settings, find_root):
        # read_state() also dispatches on local_backend. Never mix two roots.
        if flclash_setup.local_backend is not self.backend:
            raise AppRuleError(STALE)
        api = self.controller(settings)
        return (find_root() if self.backend is None else self.root), api


SECONDS = 30
INTERVAL = 2
_LIMIT = (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, OverflowError, sqlite3.Error)


def _read_error(exc):
    code = getattr(exc, "status_code", None)
    if code in (401, 403):
        return "本机控制器拒绝访问，请在设置中修复连接。"
    if code == 429:
        return "控制器请求过多，已停止核验。请稍后再试。"
    if isinstance(exc, AppRuleError):
        if str(exc) == OFF:
            return "进程识别已关闭，无法区分应用。可先检查应用分流设置。"
        if str(exc) in (MISSING, STALE, REPAIR):
            return "规则或订阅需要重新核对，请点上方「刷新」。"
        if str(exc).startswith(("连接列表", "连接编号")):
            return "连接列表不完整或编号重复，本次未作判断。请稍后再试。"
    return "暂时无法核验，请检查本机连接和规则模式，再点「刷新」。"


def sample_loop(events, token, lock, settings, state, name, offer, started, until, source=None):
    """Never touch Tk here. A canceled run and a new one cannot read concurrently."""
    def done():
        return token.is_set() or time.monotonic() >= until

    try:
        if done():
            return
        if not lock.acquire(timeout=1):
            if not done():
                events.put(("app_traffic", token, None, "上次读取尚未结束，请稍后重新核验。"))
            return
        try:
            if done():
                return
            if source is None:
                root, controller = flclash_setup.find_root(), Controller(settings)
            elif source.backend is None:
                root, controller = source.route(settings, flclash_setup.find_root)
            while not done():
                wait = traffic_wait(settings)
                if wait:
                    events.put(("app_traffic", token, None, f"控制器限流，请在 {wait} 秒后重新核验。"))
                    return
                if source is not None and source.backend is not None:
                    root, controller = source.route(settings, flclash_setup.find_root)
                if done():
                    return
                entries = read_app_connections(root, controller, state, done)
                if done():
                    return
                now = time.time()
                # A change of the Windows clock invalidates the new-connection marker.
                elapsed = SECONDS - (until - time.monotonic())
                lower_bound = started if abs(now - started - elapsed) < 1 else now
                reading = summarize(entries, state, name, settings.route_bindings, offer,
                                    started=lower_bound, now=now)
                del entries
                if done():
                    return
                events.put(("app_traffic", token, reading, ""))
                if token.wait(min(INTERVAL, max(0, until - time.monotonic()))):
                    return
        finally:
            lock.release()
    except _LIMIT as exc:
        wait = traffic_wait(settings, exc) if getattr(exc, 'status_code', None) == 429 else 0
        if not done():
            message = f"控制器限流，请在 {wait} 秒后重新核验。" if wait else _read_error(exc)
            events.put(("app_traffic", token, None, message))
    except Exception:  # noqa: BLE001 - end sampling without forwarding private controller errors
        if not done():
            events.put(("app_traffic", token, None, "未能读取本次连接，请刷新应用分流后再试。"))


class ConnectionWatch:
    def __init__(self, pane):
        self.pane = pane
        self.app = pane.app
        self.box = pane._frame(pane.panel)
        row = pane._frame(self.box)
        row.pack(fill="x")
        self.button = pane._button(row, "核验 30 秒", self.toggle)
        self.button.pack(side="right", padx=(6, 0))
        self.discard = pane._button(row, "撤销修改", pane.discard_draft)
        self.caption = pane._label(row, "", strong=True)
        self.caption.pack(side="left", fill="x", expand=True)
        self.result = pane._label(self.box, "")
        self.review = pane._button(self.box, "只查分流", self._check_routes)
        self.app._wrap_text(self.caption)
        self.app._wrap_text(self.result)
        self.timer = self.token = self.context = self.last_seen = self.sample = None
        self.name = ""
        self.survivors = ()
        self.until = 0
        self.lock = threading.Lock()

    def _context(self):
        pane, app = self.pane, self.app
        if (not pane.expanded or pane.loading or pane.writing or pane.issue or not pane.state
                or app.active_page != 0 or app.runtime_busy or app.config_read_failed
                or app.connection_stale or app.closing or app.updating or app.override_cancel is not None):
            return None
        try:
            name = exe_name(pane.name_var.get()).lower()
        except AppRuleError:
            return None
        source = ControllerSource.capture(app)
        if source != pane.source or (app.independent and not app._live()):
            return None
        return (name, pane.ticket, pane.state, app.runtime_revision, app.s.api, app.s.secret,
                tuple(app.s.route_bindings.items()), getattr(app, '_probe_epoch', 0), source)

    def sync(self):
        pane = self.pane
        try:
            name = exe_name(pane.name_var.get()).lower()
        except AppRuleError:
            name = ""
        if name != self.name or pane.issue or pane.loading or pane.writing or not pane.expanded:
            self.clear()
        if not name or not pane.state or pane.issue or pane.writing or pane.loading or not pane.expanded:
            self.box.pack_forget()
            return
        self.name = name
        rule = saved_rule(pane.state, name)
        if rule:
            text = "已保存 · " + SLOTS[rule.channel] + (" · 应用优先" if rule.first else " · 保留 AI")
        else:
            text = "当前跟随原规则"
        if pane.edited and pane.draft_differs(rule):
            text += "（修改未应用）"
            if not self.discard.winfo_manager():
                self.discard.pack(side="right", before=self.caption, padx=(4, 0))
        else:
            self.discard.pack_forget()
        self.caption.configure(text=text)
        if not self.box.winfo_manager():
            self.box.pack(after=pane.detail, fill="x", pady=(1, 4))

    def _output(self, text):
        if self.result.cget("text") != text:
            self.result.configure(text=text)
        if text and not self.result.winfo_manager():
            self.result.pack(fill="x", pady=(2, 0))
        elif not text:
            self.result.pack_forget()

    def _check_routes(self):
        self.stop()
        self.app.check_routing()

    def _suggest_check(self, show):
        if show:
            self.review.pack(anchor="w", pady=(4, 0))
        else:
            self.review.pack_forget()

    def cancel_pending(self):
        if self.token is not None:
            self.token.set()
            self.token = None
        if self.timer is not None:
            self.app.root.after_cancel(self.timer)
            self.timer = None
        self.context = None
        self.sample = self.last_seen = None

    def clear(self):
        self.cancel_pending()
        self._output("")
        self._suggest_check(False)
        self.button.set_text("核验 30 秒")

    def toggle(self):
        if self.token is not None:
            self.stop()
            return
        self.clear()
        self.pane._match_typed()
        self.sync()
        context = self._context()
        if context is None:
            self._output("请先选一个应用，确认本机已连接并等待当前任务完成。")
            return
        wait = traffic_wait(self.app.s)
        if wait:
            self._output(f"控制器限流，请在 {wait} 秒后重新核验。")
            return
        self.context = context
        self.pane.focus()
        previous = self.pane.previous
        self.survivors = tuple(range(len(previous.identities))) if previous else ()
        self.token = threading.Event()
        self.until = time.monotonic() + SECONDS
        self._output("请在该应用发起新请求。只读取本机活动连接，不保存网址。")
        self.app._controls_focus = self.box
        self.app._queue_controls_size()
        self._tick()
        if self.token is None:
            return
        args = (self.app.events, self.token, self.lock, self.app.s, self.pane.state,
                self.name, self.pane.previous, time.time(), self.until, self.pane.source)
        try:
            threading.Thread(target=sample_loop, args=args, daemon=True).start()
        except RuntimeError:
            self.clear()
            self._output("无法启动核验，请稍后再试。")

    def _tick(self):
        self.timer = None
        if self.token is None:
            return
        if self.context != self._context():
            self.clear()
            return
        left = self.until - time.monotonic()
        if left <= 0:
            self.stop()
            return
        self.button.set_text(f"停止 · {min(SECONDS, int(left) + 1)} 秒")
        self.timer = self.app.root.after(1000, self._tick)

    def _report(self, ended=False):
        latest = self.sample
        if not latest:
            return "已停止核验，未取得有效记录。"
        sample = latest if latest.total or latest.incomplete else self.last_seen
        if not sample:
            status = "已结束 · " if ended else ""
            return status + describe(latest, {}) + "\n按需识别时，部分专用规则可能不返回应用名。"
        stamp = time.strftime("%H:%M:%S", time.localtime(sample.observed))
        phase = "已结束" if ended else "核验中"
        seen = "上次可见" if sample is not latest else "采样"
        text = (f"{phase} · {stamp} {seen} {sample.total} 条 · 其中本轮新建 {sample.fresh} 条\n"
                + describe(sample, self.app.data, self.app.s.secret))
        if sample is not latest:
            text += "\n此刻未看到该应用的可识别连接。"
        elif not sample.fresh and not ended:
            text += "\n请在应用里新建连接，已有会话可能沿用原通道。"
        return text

    def stop(self):
        if self.token is not None:
            text = self._report(ended=True) if self.context == self._context() else ""
            offer_check = bool(self.review.winfo_manager())
            self.clear()
            self._output(text)
            if text:
                self.button.set_text("重新核验")
                self._suggest_check(offer_check)

    def accept(self, token, reading, error):
        if token is not self.token or token is None or token.is_set():
            return
        if self.context != self._context():
            self.clear()
            return
        if time.monotonic() >= self.until:
            self.stop()
            return
        if error:
            self.clear()
            self.button.set_text("重新核验")
            self._output(error)
            return
        if reading.retained is not None and self.pane.previous:
            mask = tuple(i in reading.retained for i in self.survivors)
            self.pane.restrict_previous(mask)
            self.survivors = tuple(i for i in self.survivors if i in reading.retained)
        self.sample = reading
        if reading.total:
            self.last_seen = reading
        self._output(self._report())
        current = reading if reading.total or reading.incomplete else self.last_seen
        self._suggest_check(current and current.fresh_mismatch)

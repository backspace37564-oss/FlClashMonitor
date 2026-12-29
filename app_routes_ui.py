"""Inline application routing editor for the Other traffic card."""
import sqlite3
import threading
import tkinter as tk
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from app_connections import MAX_AGE, OldConnections
from app_routes import (
    _signature,
    MISSING,
    OFF,
    REPAIR,
    UNAVAILABLE,
    Install,
    VerifiedAppSet,
    apply_live,
    disconnect_previous,
    inspect_live,
    read_state,
)
from app_rules import CHANNELS, AppRuleError, exe_name, running_apps
from app_traffic import saved_rule
from flclash_setup import SetupError, find_root
from monitor import ControllerHTTPError, controller_backoff
from traffic_watch import ConnectionWatch, Controller, ControllerSource
from ui_kit import FONT_BOLD, FONT_SM, PillButton
from overview_state import ActionState

READ_ERRORS = (OSError, sqlite3.Error, KeyError, ValueError, TypeError, RuntimeError, OverflowError)
DEFAULT = "跟随原规则"
NORMAL = "保留 AI 分流"
FIRST = "应用优先"
LABELS = {**CHANNELS, "other": "其他流量组", None: DEFAULT}
OPTIONS = {label: key for key, label in LABELS.items()}


def _rule_value(state, name):
    rule = saved_rule(state, name)
    return (rule.channel, bool(rule.first)) if rule else (None, False)


@dataclass(frozen=True, repr=False)
class _RuleEdit:
    """Only edited fields belong to the draft. Other apps always follow disk."""
    name: str
    baseline: tuple
    changes: tuple

    def replay(self, current):
        result = list(current)
        for index, value in self.changes:
            if current[index] != self.baseline[index] and current[index] != value:
                return None
            result[index] = value
        if result[0] is None:
            result[1] = False
        return tuple(result)


def _read(settings, source):
    try:
        root, api = source.route(settings, find_root)
        state = read_state(root)
        if not state.installed and state.controller != _signature(settings.api, settings.secret):
            return None, "当前控制器与本机 FlClash 不一致。请先核对连接，再启用应用分流。"
    except (AppRuleError, SetupError) as exc:
        return None, str(exc)
    except READ_ERRORS:
        return None, UNAVAILABLE
    if state.installed:
        wait = controller_backoff(settings, 'app-inspect')
        if wait:
            return state, f"控制器限流，请在 {wait} 秒后刷新应用分流。"
        try:
            inspect_live(root, api, state)
        except ControllerHTTPError as exc:
            if exc.status_code != 429:
                return state, UNAVAILABLE
            wait = controller_backoff(settings, 'app-inspect', exc.retry_after or 60)
            return state, f"控制器限流，请在 {wait} 秒后刷新应用分流。"
        except AppRuleError as exc:
            return state, str(exc)
        except READ_ERRORS:
            return state, UNAVAILABLE
    return state, ""


class AppRoutesPane:
    def __init__(self, app, parent, header):
        self.app = app
        self.source = ControllerSource.capture(app)
        self.state = None
        self.issue = ""
        self.names = ()
        self.expanded = self.loading = self.writing = False
        self.ticket = 0
        self.edited = False
        self._drafts = {}
        self._conflicts = {}
        self._scope = None
        self._submission = None
        self.previous = self.expiry = None
        self.toggle = self._button(header, "应用分流 ▸", self.open)
        self.toggle.pack(side="right", padx=(4, 6))
        self.panel = self._frame(parent)
        head = self._row()
        self._label(head, "其他流量 · 应用分流", strong=True).pack(side="left")
        self.refresh = self._button(head, "刷新", self.reload)
        self.refresh.pack(side="right")
        self.fold = self._button(head, "收起", self.close)
        self.fold.pack(side="right", padx=(0, 6))
        self.summary = self._label(self.panel, "", strong=True)
        self.summary.pack(fill="x", pady=(1, 4))
        app._wrap_text(self.summary)
        self.disconnect = self._button(self.panel, "断开旧连接…", self.confirm_disconnect)
        self.exe_row = exe_row = self._row()
        self._label(exe_row, "应用").pack(side="left", padx=(0, 8))
        self.file = self._button(exe_row, "选文件…", self.browse)
        self.file.pack(side="right", padx=(7, 0))
        self.name = self._combo(exe_row, (), "normal")
        self.name.pack(side="left", fill="x", expand=True)
        self.name.bind("<<ComboboxSelected>>", self.pick)
        self.name.bind("<KeyRelease>", self.filter_names)
        self.name.bind("<Return>", self.pick)
        self.last_name = ""
        self.options = self._row()
        self._label(self.options, "通道").grid(row=0, column=0, padx=(0, 8))
        self.channel = self._combo(self.options, tuple(OPTIONS))
        self.channel.grid(row=0, column=1, sticky="ew")
        self.channel.set("选择通道")
        self.priority = self._combo(self.options, (NORMAL, FIRST))
        self.priority.set(NORMAL)
        self.priority.grid(row=0, column=2, sticky="ew", padx=(6, 0))
        self.channel.bind("<<ComboboxSelected>>", self.edited_choice)
        self.priority.bind("<<ComboboxSelected>>", self.edited_choice)
        self.action = self._button(self.options, "立即应用", self.submit, primary=True)
        self.action.grid(row=0, column=3, sticky="e", padx=(8, 0))
        self.options.columnconfigure(1, weight=6)
        self.options.columnconfigure(2, weight=5)
        self.options.bind("<Configure>", self._fit)
        self.compact = None
        self.detail = self._label(self.panel, "")
        self.detail.pack(fill="x", pady=(2, 4))
        app._wrap_text(self.detail)
        self.watch = ConnectionWatch(self)
        self.name_var = tk.StringVar(master=self.name)
        self.name.configure(textvariable=self.name_var)
        self.app._watch_value(self.name_var, self._name_changed)
        self.box = self._frame(self.panel)
        self.row_by_app = {}
        self.table = ttk.Treeview(self.box, columns=("exe", "channel", "priority"), show="headings",
                                  style="Card.Treeview", height=1, selectmode="browse")
        for col, title, width in (("exe", "已保存的应用", 185), ("channel", "通道", 130),
                                  ("priority", "优先级", 114)):
            self.table.heading(col, text=title, anchor="w")
            self.table.column(col, anchor="w", width=width, minwidth=54)
        self.bar = ttk.Scrollbar(self.box, orient="vertical", command=self.table.yview,
                                 style="Card.Vertical.TScrollbar")
        self.table.configure(yscrollcommand=self.bar.set)
        self.table.pack(side="left", fill="x", expand=True)
        self.table.bind("<<TreeviewSelect>>", self._choose)
        self.describe()

    def _frame(self, parent):
        frame = tk.Frame(parent, bd=0)
        self.app._card_frames.append(frame)
        return frame

    def _row(self):
        row = self._frame(self.panel)
        row.pack(fill="x", pady=2)
        return row

    def _label(self, parent, text, strong=False):
        label = tk.Label(parent, text=text, font=FONT_BOLD if strong else FONT_SM,
                         anchor="w", justify="left", bd=0, wraplength=540)
        (self.app._text_labels if strong else self.app._muted_labels).append(label)
        return label

    def _button(self, parent, text, command, *, primary=False):
        btn = PillButton(parent, text=text, command=command,
                         variant="primary" if primary else "tonal", padx=10, pady=4)
        self.app._themed_widgets.append(btn)
        return btn

    def _combo(self, parent, values, state="readonly"):
        combo = ttk.Combobox(parent, values=values, state=state, width=6, height=12, font=FONT_SM)
        self.app.monitor_controls.protect_combobox(combo)
        return combo

    def _fit(self, event):
        compact = 2 if event.width < 358 * self.app.scale else int(event.width < 470 * self.app.scale)
        if self.compact == compact:
            return
        self.compact = compact
        if compact == 2:
            self.channel.grid_configure(columnspan=3)
            self.priority.grid_configure(row=1, column=0, columnspan=2, padx=0, pady=(5, 0))
            self.action.grid_configure(row=1, column=2, columnspan=2, padx=(6, 0), pady=(5, 0))
        else:
            self.channel.grid_configure(columnspan=1)
            self.priority.grid_configure(row=0, column=2, columnspan=1, padx=(6, 0), pady=0)
            if compact:
                self.action.grid_configure(row=1, column=1, columnspan=2, padx=0, pady=(5, 0))
            else:
                self.action.grid_configure(row=0, column=3, columnspan=1, padx=(8, 0), pady=0)

    def open(self, *, show=False):
        if self.expanded and not show:
            self.close()
            return
        self.app.select_page(0)
        if not self.expanded:
            self.expanded = True
            self.toggle.set_text("应用分流 ▾")
            self.panel.pack(fill="x", pady=(8, 2))
            self.reload()
        self.focus()
        self.app._controls_focus = self.panel
        self.app._queue_controls_size()

    def focus(self):
        if self.expanded:
            self.app._recovery_focus = "apps"
            self.app._sync_recovery_button()

    def close(self):
        if not self.expanded:
            return
        self.expanded = False
        if self.app._recovery_focus == "apps":
            self.app._recovery_focus = ""
            self.app._sync_recovery_button()
        self.watch.clear()
        self.forget_connections()
        self.panel.pack_forget()
        self.toggle.set_text("应用分流 ▸")
        self.app._controls_focus = self.app.route_grid
        self.app._queue_controls_size()
        if not self.writing:
            self.ticket += 1
            self.loading = False
            self.names = ()
            self.name.configure(values=())

    def _lock(self, busy):
        if busy:
            self.watch.clear()
            self.watch.box.pack_forget()
        for button in (self.action, self.refresh, self.disconnect):
            button.configure(state="disabled" if busy else "normal")
        frozen = busy or bool(self.issue) or not self.state
        self.file.configure(state="disabled" if frozen else "normal")
        self.name.configure(state="disabled" if frozen else "normal")
        self.channel.configure(state="disabled" if frozen else "readonly")
        self.priority.configure(state="disabled" if frozen else "readonly")
        if not busy:
            self.describe()

    def _run(self, task, ticket, settings):
        """Every thread exit must unlock the editor without exposing raw exceptions."""
        def failed():
            reason = "操作结果未确认，请点「刷新」重新核对。"
            self.app.events.put(("app_routes", ticket, settings, None, reason, (), ""))

        def worker():
            try:
                task()
            except Exception:  # noqa: BLE001 - terminal thread boundary, unlock even on plugin errors
                failed()

        try:
            threading.Thread(target=worker, daemon=True).start()
        except RuntimeError:
            failed()

    def _remember_edit(self):
        if not self.state or not self.edited or self.issue or not self._scope:
            return
        name = self.last_name or self.name_var.get().strip().lower()
        if not name or self.channel.get() not in OPTIONS:
            return
        base = _rule_value(self.state, name)
        wanted = (OPTIONS[self.channel.get()], self.priority.get() == FIRST and self.channel.get() != DEFAULT)
        changes = tuple((i, value) for i, value in enumerate(wanted) if value != base[i])
        if changes:
            self._drafts[self._scope] = _RuleEdit(name, base, changes)
        else:
            self._drafts.pop(self._scope, None)
            self.edited = False

    @property
    def has_draft(self):
        return bool(self.edited or self._drafts or self._conflicts)

    def _replay_edit(self, state, issue, message):
        if not state:
            return message
        scope = (self.app.independent, state.controller, state.profile[0])
        changed = self._scope is not None and self._scope != scope
        if changed:
            self._clear()
            message = "订阅或控制器已变化，已读取当前订阅的应用记录。"
        self._scope = scope
        draft = self._drafts.get(scope)
        if issue or not draft:
            return message
        current = _rule_value(state, draft.name)
        wanted = draft.replay(current)
        if wanted is None:
            self._conflicts[scope] = self._drafts.pop(scope)
            self.edited = False
            return "已保存的通道发生变化，已重新载入。原草稿已隔离，请核对后再修改。"
        if self.last_name != draft.name or changed:
            self.last_name = draft.name
            self.name.set(draft.name)
        if current == wanted:
            self._drafts.pop(scope)
            self.edited = False
        else:
            self.edited = True
            self.channel.set(LABELS[wanted[0]])
            self.priority.set(FIRST if wanted[1] else NORMAL)
            if message:
                message += " 未应用的选择已保留。"
        return message

    def reload(self, *, reset=False):
        if not self.expanded or self.writing:
            return
        self.ticket += 1
        ticket, settings = self.ticket, self.app.s
        self._remember_edit()
        self.loading = True
        source = ControllerSource.capture(self.app)
        reset = reset or source != self.source
        self.source = source
        if reset:
            self.forget_connections()
            self.state = None
            self._rows()
        self._read_epoch = getattr(self.app, '_probe_epoch', 0)
        self._lock(True)
        self.summary.configure(text="正在核对订阅和应用规则…")

        def read():
            state, issue = _read(settings, source)
            try:
                names = running_apps()
            except (OSError, ValueError, AttributeError, RuntimeError):
                names = ()
            self.app.events.put(("app_routes", ticket, settings, state, issue, names, ""))

        self._run(read, ticket, settings)

    def check_runtime(self, runtime, rules):
        if (not self.expanded or self.loading or self.writing or self.issue
                or not self.state or not self.state.installed):
            return
        saved = self.state.saved
        live = {r["payload"]: r.app_count for r in rules or () if isinstance(r, VerifiedAppSet)}
        expected = {name: count for name, _, count in saved.files()}
        if not runtime or rules is None:
            self.issue = "运行状态读取不完整，请点「刷新」重新核对。"
        elif (runtime.get("mode") != "rule" or runtime.get("find-process-mode") not in ("strict", "always")
              or live != expected):
            self.issue = "运行模式、订阅或规则发生变化，请点「刷新」核对后再操作。"
        else:
            return
        self.watch.clear()
        self.forget_connections()
        self.summary.configure(text=self.issue)
        self._lock(False)

    def accept(self, ticket, settings, state, issue, names, message, previous=None):
        if ticket != self.ticket:
            return
        owner = self.app
        if (not self.writing and getattr(self, 'loading', False)
                and self._read_epoch != getattr(owner, '_probe_epoch', 0)):
            self.loading = False
            self.reload()
            return
        if self.writing:
            owner.runtime_busy = self.writing = False
            owner.runtime_next_due = 0
            owner._invalidate_evidence("应用分流或连接状态已更新，请重新自查。")
        if hasattr(self, '_scope'):
            self._remember_edit()
        self.loading = True  # prevent StringVar traces while rebinding a source
        if ((settings.api, settings.secret) != (owner.s.api, owner.s.secret)
                or self.source != ControllerSource.capture(owner)):
            self.state = None
            self.forget_connections()
            self.loading = False
            if getattr(self, '_submission', None):
                self.action.clear_feedback(self._submission[0])
                self._submission = None
            self._rows()
            self._lock(False)
            self.reload(reset=True)
            return
        if not state and not issue:
            issue = UNAVAILABLE
        if not hasattr(self, '_scope'):
            self._drafts, self._conflicts = {}, {}
            self._scope = ((owner.independent, self.state.controller, self.state.profile[0])
                           if self.state else None)
            self._remember_edit()
        old_scope = self._scope
        message = self._replay_edit(state, issue, message)
        if not state or self._scope != old_scope:
            previous = None
        self.loading = False
        submitted = getattr(self, '_submission', None)
        if submitted and submitted[0] == ticket:
            self._submission = None
            if (state and state.installed and not issue and self._scope == old_scope
                    and state.saved == submitted[1]):
                self.action.flash_confirm(ticket, "已核对")
            else:
                self.action.flash_error(ticket, "未确认" if issue or not state else "未应用")
        if not previous and not message and not issue and self.state == state:
            previous = self.previous
        self.names = names if self.expanded else ()
        self.state, self.issue = state, issue
        self._rows()
        if state and not issue and not self.edited and self.expanded:
            self.pick()
        self._lock(False)
        if message:
            text = message
        elif issue:
            text = issue
        elif state.installed:
            text = f"当前订阅已核对 {len(state.saved.rules)} 个应用。可从下拉列表选择，或输入 .exe 名称。"
        else:
            text = ("本订阅尚未启用。可选择运行中的应用或输入 .exe 名称，启用时需确认重启一次 FlClash。")
        self.summary.configure(text=text)
        self.forget_connections()
        if (self.expanded and previous and state and not issue and previous.valid(state)
                and self.name_var.get().strip().lower() == previous.name.lower()):
            self.previous = previous
            self._offer_label()
            self.disconnect.pack(before=self.exe_row, anchor="w", pady=(2, 4))
            left = previous.remaining() if isinstance(previous, OldConnections) else MAX_AGE
            self.expiry = self.app.root.after(max(1, int(left * 1000)), self.forget_connections)

    def _offer_label(self):
        self.disconnect.set_text(f"断开旧连接 · 最多 {len(self.previous.identities)} 条…")

    def restrict_previous(self, mask):
        """A read may shrink the current offer, never create or enlarge it."""
        offer = self.previous
        if not offer or len(mask) != len(offer.identities) or not any(mask) or not offer.valid(self.state):
            self.forget_connections()
        elif not all(mask):
            kept = tuple(key for key, retain in zip(offer.identities, mask) if retain)
            self.previous = replace(offer, identities=kept)
            self._offer_label()

    def _rows(self):
        self.table.delete(*self.table.get_children())
        rows = self.state.saved.rules if self.state and self.state.saved else ()
        self.row_by_app.clear()
        for app in rows:
            row = self.table.insert("", "end", values=(app.name, LABELS[app.channel], FIRST if app.first else NORMAL))
            self.row_by_app[app.name.lower()] = row
        if rows:
            self.table.configure(height=min(4, len(rows)))
            self.box.pack(fill="x", pady=(2, 4))
        else:
            self.box.pack_forget()
        if rows:
            self.bar.pack(side="right", fill="y")
        else:
            self.bar.pack_forget()
        self.name.configure(values=self.names)
        self._mark_saved(self.name_var.get().strip().lower())

    def _mark_saved(self, name):
        row = self.row_by_app.get(name)
        selected = self.table.selection()
        if row and selected != (row,):
            self.table.selection_set(row)
            self.table.focus(row)
            self.table.see(row)
        elif not row and selected:
            self.table.selection_remove(*selected)

    def _clear(self):
        self.edited = False
        self.last_name = ""
        self.name.set("")
        self.channel.set("选择通道")
        self.priority.set(NORMAL)

    def _choose(self, _event=None):
        selected = self.table.selection()
        if selected and not self.loading and not self.writing and not self.issue:
            name = self.table.set(selected[0], "exe")
            # A highlight caused by typing or refreshing also posts TreeviewSelect.
            if name.lower() != self.name_var.get().strip().lower():
                self.name.set(name)
                self.pick()

    def _name_changed(self, *_):
        if not self.expanded or self.loading or self.writing:
            return
        query = self.name_var.get().strip().lower()
        self._mark_saved(query)
        if self.previous and query != self.previous.name.lower():
            self.forget_connections()
        if query != self.last_name:
            self.focus()
            self.watch.clear()
            self.watch.box.pack_forget()
            try:
                exe_name(query)
            except AppRuleError:
                self.describe()
            else:
                self.pick()
        else:
            # Backspacing a typo can restore the last valid name without a new selection.
            self.describe()

    def pick(self, _event=None):
        name = self.name_var.get().strip().lower()
        if self.last_name and self.last_name != name:
            if self.edited and name:
                self.summary.configure(text="已换应用，上一个应用的未提交选择不会带到这里。")
            self._drafts.pop(self._scope, None)
            self.edited = False
        self.last_name = name
        current = saved_rule(self.state, name)
        if self.previous and self.last_name != self.previous.name.lower():
            self.forget_connections()
        if not self.edited:
            self.channel.set(LABELS[current.channel] if current else "选择通道")
            self.priority.set(FIRST if current and current.first else NORMAL)
        self.name.configure(values=self.names)
        self.describe()

    def _match_typed(self, _event=None):
        if self.name_var.get().strip().lower() != self.last_name:
            self.pick()

    def filter_names(self, event):
        if event.keysym in ("Return", "Escape", "Up", "Down", "Tab"):
            return
        query = self.name_var.get().strip().lower()
        if self.previous and query != self.previous.name.lower():
            self.forget_connections()
        self.name.configure(values=[n for n in self.names if query in n.lower()])

    def browse(self):
        path = filedialog.askopenfilename(parent=self.app.root, title="选择应用，只使用文件名",
                                          filetypes=[("应用程序", "*.exe")])
        if path:
            self.name.set(Path(path).name)
            self.pick()

    def edited_choice(self, _event=None):
        self.focus()
        self.edited = True
        self._conflicts.pop(self._scope, None)
        self._remember_edit()
        self.describe()

    def discard_draft(self):
        if not self.expanded or self.loading or self.writing or self.issue or not self.state:
            return
        self._drafts.pop(self._scope, None)
        self._conflicts.pop(self._scope, None)
        self.edited = False
        self.pick()
        self.summary.configure(text="已撤销未应用的修改。已保存的规则和现有连接保持不变。")

    def draft_differs(self, rule):
        return (self.channel.get() in OPTIONS
                and ((rule.channel if rule else None) != OPTIONS[self.channel.get()]
                     or bool(rule and rule.first) != (self.priority.get() == FIRST and self.channel.get() != DEFAULT)))

    def describe(self, _event=None):
        follow = self.channel.get() == DEFAULT
        if self.issue == REPAIR:
            action = "重新同步"
            hint = "按当前订阅上次保存的记录刷新应用规则，不重启 FlClash。"
        elif self.issue in (OFF, MISSING):
            action = "重新启用…"
            hint = "将重新加载本订阅已保存的应用。需另行确认重启 FlClash。"
        else:
            action = ("启用并应用…" if self.state and not self.state.installed
                      else "移除指定通道" if follow else "立即应用")
            if follow:
                hint = "移除该进程的指定通道，让新连接重新按六路分流和原订阅规则匹配。"
            else:
                hint = ("优先使用指定通道，覆盖普通入口的 AI 规则。" if self.priority.get() == FIRST
                        else "先匹配 AI 专用规则，其余请求走指定通道。")
                hint += "国产直连、回环及专用端口不变。"
                slot = OPTIONS.get(self.channel.get())
                if self.state and self.state.installed and slot and slot != "direct":
                    dest = self.state.destination(slot)
                    if dest:
                        hint = f"所选通道对应「{dest}」。" + hint
        ready = self.issue in (REPAIR, OFF, MISSING)
        if not self.issue:
            try:
                exe_name(self.name_var.get())
            except AppRuleError as exc:
                hint = str(exc) if self.name_var.get().strip() else "选应用后可核验实际通道，或指定新连接走哪条线路。"
            else:
                if self.channel.get() not in OPTIONS:
                    hint = "选择通道后可应用。只想查看现有连接，点下方「核验 30 秒」。"
                else:
                    ready = self.draft_differs(saved_rule(self.state, self.name_var.get().strip()))
                    if not ready and self.state:
                        action = "跟随原规则" if follow else "已保存"
            hint += " 同名进程共用，仅影响新连接。"
        state = self._availability()
        if state.enabled and not ready:
            state = replace(state, enabled=False, reason=hint, reason_code="unchanged_or_incomplete")
        self.action_state = state
        self.detail.configure(text=state.reason or hint)
        locked = self.loading or self.writing or not self.state
        self.action.configure(text=action, state="normal" if state.enabled else "disabled")
        self.priority.configure(state="disabled" if follow or locked or self.issue else "readonly")
        self.watch.sync()

    def _availability(self):
        app = self.app
        target = ("route", self.last_name)
        def blocked(code, reason, recovery=""):
            return ActionState(target, False, reason, code, code if code == "busy" else "",
                               self.ticket, recovery)
        if self.loading or self.writing:
            return blocked("busy", "正在核对应用分流，请稍候。")
        if not self.state:
            return blocked("unreadable", self.issue or UNAVAILABLE, "refresh")
        if self.source != ControllerSource.capture(app) or (app.independent and not app._live()):
            return blocked("source", "当前连接已变化，请刷新应用分流后再操作。", "refresh")
        if (app.override_cancel is not None or app.updating or app.runtime_busy or app.closing
                or app.diagnostic_busy or app.diagnostic_repairing or app.egress_busy or app._binding_in_progress()
                or app.config_read_failed or (app.busy and app.last_launch_kind == "manual")):
            return blocked("busy", "当前任务尚未完成或配置待读取，完成后再试。")
        if app._repair_draft():
            return blocked("settings", "请先保存或撤销设置页的修改，再应用分流。", "settings")
        if self.issue and self.issue not in (REPAIR, OFF, MISSING):
            return blocked("unverified", self.issue, "refresh")
        return ActionState(target, revision=self.ticket)

    def _available(self):
        state = self._availability()
        if not state.enabled:
            self.summary.configure(text=state.reason)
        return state.enabled

    def submit(self):
        app, state = self.app, self.state
        if not self._available() or not self.expanded:
            return
        if not self.issue:
            self._match_typed()
        repair = self.issue == REPAIR
        if self.issue:
            if self.issue not in (REPAIR, OFF, MISSING):
                self.summary.configure(text=self.issue)
                return
            target = state.saved
        else:
            try:
                if self.channel.get() not in OPTIONS:
                    raise AppRuleError("请选择应用要走的通道。")
                target = state.edit(self.name_var.get(), OPTIONS[self.channel.get()], self.priority.get() == FIRST)
                if not state.saved and not target.rules:
                    raise AppRuleError("该应用正在跟随原规则。")
                if target == state.saved and state.installed:
                    raise AppRuleError("该应用已使用当前选择，无需重复应用。")
            except AppRuleError as exc:
                self.summary.configure(text=str(exc))
                return
        self._remember_edit()
        self.watch.clear()
        if not state.installed or self.issue in (OFF, MISSING):
            app.configure_override(apps=Install(state, target))
            return
        self.forget_connections()
        self.writing = app.runtime_busy = True
        app.runtime_revision += 1
        self._lock(True)
        self.ticket += 1
        ticket, settings, names = self.ticket, app.s, self.names
        source = self.source
        self._submission = (ticket, target)
        self.action.set_busy(ticket, "正在核对")
        label = "已重新同步上次保存的规则" if repair else (
            f"{self.name_var.get().strip()} 已恢复跟随原规则" if self.channel.get() == DEFAULT
            else f"{self.name_var.get().strip()} 已切到「{self.channel.get()}」")
        self.summary.configure(text="正在刷新规则并核对通道…")

        def write():
            previous = None
            try:
                with app.switch_lock:
                    root, api = source.route(settings, find_root)
                    result = apply_live(root, api, state, target, repair=repair)
                updated, previous = result.state, result.previous
                issue, message = "", label + "。规则已核对。可点「核验 30 秒」查看新连接。"
            except READ_ERRORS as exc:
                message = str(exc) if isinstance(exc, AppRuleError) else UNAVAILABLE
                updated, issue = _read(settings, source)
            app.events.put(("app_routes", ticket, settings, updated, issue, names, message, previous))

        self._run(write, ticket, settings)

    def forget_connections(self):
        if self.expiry is not None:
            self.app.root.after_cancel(self.expiry)
        self.expiry = self.previous = None
        self.disconnect.pack_forget()

    def confirm_disconnect(self):
        app, state, offer = self.app, self.state, self.previous
        if not offer or not self._available():
            return
        settings, ticket = app.s, self.ticket
        if not offer.valid(state) or self.name_var.get().strip().lower() != offer.name.lower():
            self.forget_connections()
            return
        self.watch.stop()
        if not messagebox.askyesno(
            "仅断开该应用的旧连接",
            f"最多断开 {offer.name} 在切换前建立的 {len(offer.identities)} 条连接，包含同名进程。"
            "将逐条核对，新连接和其他应用保持不变。\n\n"
            "下载、会议或会话可能中断，应用未必自动重连。确认断开？",
            parent=app.root, default="no",
        ):
            return
        if (self.previous is not offer or ticket != self.ticket or self.state != state or app.s != settings
                or not offer.valid(state) or not self.expanded or not self._available()
                or self.name_var.get().strip().lower() != offer.name.lower()):
            self.summary.configure(text="确认期间状态已变化，未断开连接。")
            self.forget_connections()
            return
        self.forget_connections()
        self.writing = app.runtime_busy = True
        self._lock(True)
        self.ticket += 1
        ticket, names = self.ticket, self.names
        source = self.source
        self.summary.configure(text="正在核对并断开切换前的连接…")

        def disconnect():
            try:
                with app.switch_lock:
                    root, api = source.route(settings, find_root)
                    message = disconnect_previous(root, api, state, offer)
                app.events.put(("app_routes", ticket, settings, state, "", names, message))
            except READ_ERRORS as exc:
                message = str(exc) if isinstance(exc, AppRuleError) else "无法继续核对连接，已停止操作。"
                current, issue = _read(settings, source)
                app.events.put(("app_routes", ticket, settings, current, issue, names, message))

        self._run(disconnect, ticket, settings)

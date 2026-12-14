"""In-place next steps, change receipts and guarded undo for network protection."""

import tkinter as tk
from dataclasses import dataclass

from tun_policy import AUDITED_TUN_VERSIONS, STRICT_HELP, strict_change
from ui_kit import FONT_SM, PillButton


@dataclass(frozen=True)
class NextStep:
    action: str
    button: str
    detail: str


def protection_step(status, *, config_failed=False, disconnected=False, busy=False):
    if busy:
        return NextStep("busy", "正在核对…", "操作结束后会重新读取运行状态。")
    if config_failed:
        return NextStep("config", "重读设置", "监控设置读取失败，先恢复连接信息。")
    if disconnected:
        return NextStep("connect", "修复连接", "与 FlClash 的连接已中断，旧状态已失效。")
    if status.adjustable:
        return NextStep("toggle", "", f"{status.label} · {status.detail}只对本次运行生效。")
    if status.can_prepare:
        return NextStep("prepare", "一键开启保护", status.detail)
    if status.reason == "remote":
        return NextStep("connection", "查看连接", f"{status.label} · {status.detail}")
    if status.reason == "version_unknown":
        versions = "、".join(AUDITED_TUN_VERSIONS)
        return NextStep("refresh", "重新检测", f"{status.label} · {status.detail}已验证 {versions}，可在 FlClash 核对 TUN。")
    if status.reason == "tun_incomplete":
        return NextStep("refresh", "重新检测", status.detail + "请核对上方 TUN 开关后复查。")
    if status.reason == "incomplete":
        return NextStep("refresh", "重新检测", f"{status.label} · {status.detail}请在 FlClash 核对 TUN 设置后复查。")
    return NextStep("refresh", "重新检测", f"{status.label} · {status.detail}")


def protection_error(exc):
    """Keep arbitrary controller messages, URLs and credentials out of the receipt."""
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return f"控制器拒绝访问（HTTP {status}）。请核对本机连接凭据和操作权限。"
    if status in (404, 405, 501):
        return f"当前接口不提供这项操作（HTTP {status}）。请在 FlClash 核对 TUN 设置。"
    if status == 429:
        return "控制器请求过多，请稍后重新检测。"
    if isinstance(status, int):
        return f"控制器返回 HTTP {status}，请核对服务状态和 TUN 权限。"
    if isinstance(exc, ValueError) and str(exc).startswith((
        "未能确认 TUN", "未能确认保护设置", "确认期间运行配置", "操作已取消", "设置已变化",
    )):
        return str(exc)
    return "未能核实操作结果，请检查控制器和虚拟网卡。不会自动重复修改。"


class ProtectionPanel:
    """Only the current, verified session can issue a reverse operation."""

    def __init__(self, app, parent):
        self.app = app
        self.clear()
        app.strict_tun = tk.BooleanVar(value=False)
        app.strict_tun_sw = app._add_switch_row(
            parent, "TUN 严格路由（可选）", app.strict_tun, app.set_strict_tun)
        self.row = app.strict_tun_sw.master
        self.action = PillButton(self.row, text="重新检测", command=self.act, variant="tonal", padx=10, pady=4)
        app._themed_widgets.append(self.action)
        self.explainer = self._label(parent, text=STRICT_HELP)
        app.strict_tun_hint = tk.StringVar()
        self.hint = self._label(parent, textvariable=app.strict_tun_hint)
        self.feedback = tk.Frame(parent, bd=0)
        app._card_frames.append(self.feedback)
        self.undo_button = PillButton(self.feedback, text="撤销", command=self.restore,
                                      variant="tonal", padx=10, pady=4)
        app._themed_widgets.append(self.undo_button)
        self.note = tk.Label(self.feedback, font=FONT_SM, anchor="w", justify="left", wraplength=300)
        self.note.pack(side="left", fill="x", expand=True)
        app._wrap_text(self.note)
        app._text_labels.append(self.note)

    def _label(self, parent, **fields):
        label = tk.Label(parent, font=FONT_SM, anchor="w", justify="left", wraplength=320, **fields)
        label.pack(fill="x", pady=(2, 0))
        self.app._wrap_text(label)
        self.app._muted_labels.append(label)
        return label

    def step(self):
        app = self.app
        return protection_step(app._strict_route, config_failed=app.config_read_failed,
                               disconnected=app.connection_stale or not app.s.api,
                               busy=app.runtime_busy or self.checking)

    def clear(self):
        self.receipt_status = self.undo = self.unconfirmed = None
        self.receipt = ""
        self.checking = False

    def render(self):
        app = self.app
        state, step = app._strict_route, self.step()
        if self.receipt_status and (state != self.receipt_status or app.connection_stale or app.config_read_failed):
            self.clear()
        app.strict_tun.set(state.value is True)
        app.strict_tun_hint.set(step.detail)
        sw = app.strict_tun_sw
        sw.set_enabled(step.action == "toggle")
        if step.action == "toggle":
            self.action.pack_forget()
            if not sw.winfo_manager():
                sw.pack(side="right", padx=(6, 0), before=self.row.pack_slaves()[0])
        else:
            sw.pack_forget()
            self.action.configure(text=step.button, state="disabled" if step.action == "busy" else "normal")
            if not self.action.winfo_manager():
                self.action.pack(side="right", padx=(6, 0), before=self.row.pack_slaves()[0])
        if self.receipt and step.action != "busy":
            self.note.configure(text=self.receipt)
            if self.undo:
                self.undo_button.pack(side="right", padx=(6, 0), before=self.note)
            else:
                self.undo_button.pack_forget()
            self.feedback.pack(fill="x", pady=(6, 0))
        else:
            self.feedback.pack_forget()

    def complete(self, change, status):
        self.clear()
        if not change.confirmed(status):
            self.failed("状态已变化，无法确认保护设置。请重新检测。")
            return
        self.undo = change.reverse(status)
        self.receipt_status = status
        self.receipt = ("已撤销并核对" if change.restoring else "已核对") + " · " + "，".join(change.changes)
        self.render()

    def failed(self, detail, change=None):
        self.clear()
        self.unconfirmed = change
        self.receipt = detail
        self.render()

    def rechecked(self, status, *, manual):
        """An ambiguous write may later be observable. Never infer who changed it."""
        if self.unconfirmed and status.guard:
            change = self.unconfirmed
            self.unconfirmed = None
            self.receipt_status = status
            if change.confirmed(status):
                self.receipt = "复查时当前设置与请求一致。无法确认变更来源，未重复写入。"
            else:
                self.receipt += " 复查时设置与请求不一致。"
        elif manual and not self.undo and status.guard:
            self.clear()
        self.render()

    def act(self):
        app = self.app
        action = self.step().action
        if action == "prepare":
            app._request_runtime_change("protection", strict_change(app._strict_route))
        elif action == "config":
            app.retry_config_read()
        elif action == "connect":
            app.recover("connect")
        elif action == "connection":
            app._show_connection_form(True)
        elif action == "refresh":
            if app.runtime_loading:
                app.display("正在读取运行状态，请稍候。", "gray")
                return
            app.refresh_runtime(manual=True)
            self.checking = app.runtime_loading is True
            self.render()

    def restore(self):
        change = self.undo
        app = self.app
        if (change and change.before == app._strict_route and not app.connection_stale
                and not app._home_failed_runtime and not app.config_read_failed):
            app._request_runtime_change("protection", change)
        else:
            self.failed("运行状态已变化，旧记录无法撤销。请重新检测。")

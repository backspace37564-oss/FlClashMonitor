"""Interpret FlClash TUN configuration without probing or changing the host.

This is configuration evidence, never a Windows firewall or DNS leak test.
For source versions and the omitted-bool convention see REFERENCES.md.
"""

from dataclasses import dataclass, field
from hashlib import sha256
import json


@dataclass(frozen=True)
class StrictRoute:
    value: bool | None
    label: str
    detail: str
    inferred: bool = False
    guard: str = field(default="", repr=False)

    @property
    def adjustable(self):
        return bool(self.guard) and self.value is not None


def compatible_shape(runtime):
    """The fields required even at zero values in the audited GET /configs schema."""
    tun = runtime.get("tun") if isinstance(runtime, dict) else None
    return (isinstance(tun, dict)
            and tun.get("enable") is True and tun.get("auto-route") is True
            and type(tun.get("auto-detect-interface")) is bool
            and isinstance(tun.get("device"), str) and bool(tun["device"])
            and isinstance(tun.get("stack"), str) and bool(tun["stack"])
            and isinstance(tun.get("dns-hijack"), list)
            and all(isinstance(k, str) for k in tun["dns-hijack"])
            and tun.get("dns-mode") in ("", "hijack", "native", "disabled")
            and ("strict-route" not in tun or type(tun["strict-route"]) is bool))


def strict_route_state(runtime, version=None):
    tun = runtime.get("tun") if isinstance(runtime, dict) else None
    if not isinstance(tun, dict) or type(tun.get("enable")) is not bool:
        return StrictRoute(None, "状态待确认", "请刷新 FlClash 运行状态。")
    if not tun["enable"]:
        return StrictRoute(None, "TUN 已关", "严格路由需要先开启 TUN 和自动路由。")
    if tun.get("auto-route") is False:
        return StrictRoute(None, "自动路由已关", "自动路由关闭时，严格路由不生效。")
    raw = tun.get("strict-route")
    value = raw if type(raw) is bool else None
    # A missing key is meaningful only in the known binary and response shape.
    # null, numbers, strings and a truncated response are not boolean false.
    verified = (isinstance(version, dict) and version.get("meta") is True
                and version.get("version") == "v1.19.33" and compatible_shape(runtime))
    inferred = verified and "strict-route" not in tun
    if inferred:
        value = False
    if value is None:
        return StrictRoute(None, "状态待确认",
                           "控制器未返回可核实的 strict-route 状态。无法确认是否开启，暂不允许修改。")
    if tun.get("auto-route") is not True:
        return StrictRoute(value, "自动路由待确认", "控制器未返回自动路由状态，无法确认严格路由是否生效。")
    if tun.get("dns-mode") in ("native", "disabled"):
        return StrictRoute(value, "未启用 DNS 拦截", "当前 DNS 模式未启用端口 53 拦截，严格路由开关不能单独启用这项保护。")
    if not verified:
        return StrictRoute(value, "开" if value else "关", "当前核心的切换能力未核实，仅显示读取到的设置。")
    # Do not retain addresses in UI state. Reject changes to the adapter,
    # mode or settings made while a confirmation dialog is open.
    try:
        payload = json.dumps([runtime.get("mode"), tun], sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return StrictRoute(None, "状态待确认", "运行配置不完整或无法解析，暂不允许修改。")
    guard = sha256(payload.encode("utf-8")).hexdigest()
    label = "关（推断）" if inferred else ("开" if value else "关")
    if inferred:
        detail = "当前核心会省略关闭值，据此推断未开启。"
    elif value:
        detail = "运行配置已开启，未实测 DNS 路径。"
    else:
        detail = "运行配置未开启。"
    return StrictRoute(value, label, detail, inferred, guard)

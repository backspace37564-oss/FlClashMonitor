"""User-triggered, read-only egress consistency probe.

Never stores or exports full IP addresses. Only short HMAC-like fingerprints
are returned for in-memory comparison. Requests go through the monitor-owned
loopback listeners; there is no direct fallback.
"""

import ctypes
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import struct
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
import yaml

from diagnostics import route_rule_findings
from flclash_setup import find_root, listener_matches
from leakguard import fingerprint_config, resolve_terminal
from monitor import (APP_VERSION, Controller, core_mode, local_controller_port, members, parse_yaml_controller,
                     retry_after_seconds, route_cooldown_remaining)


# One address family and one endpoint per baseline. Never compare IPv4 with IPv6.
PROBE_ENDPOINT = "https://api.ipify.org?format=json"
EGRESS_PORTS = {"claude": 17892, "muse": 17893}
MAX_RESPONSE_BYTES = 4096
_PROCESS_SALT = secrets.token_bytes(16)


def _loopback_owners(ports, *, distinguish_failure=False):
    """Ask Windows for local LISTEN rows only. No traffic or client connections."""
    unavailable = None if distinguish_failure else {}
    if os.name != "nt":
        return unavailable
    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
                      ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    query.restype = ctypes.c_uint32
    size, buf = ctypes.c_uint32(0), None
    for _ in range(3):
        # TCP_TABLE_OWNER_PID_LISTENER = 3. ERROR_INSUFFICIENT_BUFFER = 122.
        rc = query(buf, ctypes.byref(size), False, socket.AF_INET, 3, 0)
        if rc == 0 and buf is not None:
            break
        if rc != 122 or not 4 <= size.value <= 16 * 1024 * 1024:
            return unavailable
        buf = ctypes.create_string_buffer(size.value)
    else:
        return unavailable
    rows = struct.Struct("<I4sIIII")
    count, = struct.unpack_from("<I", buf)
    if 4 + rows.size * count > len(buf):
        return unavailable
    found = {}
    for index in range(count):
        _, addr, port, _, _, pid = rows.unpack_from(buf, 4 + index * rows.size)
        port = socket.ntohs(port & 0xffff)
        if port in ports:
            # Ambiguous, wildcard or external bindings are not a verified local listener.
            found[port] = pid if addr == socket.inet_aton("127.0.0.1") and port not in found else None
    return found


def _listener_rows(text):
    """Legacy profiles can contain unrelated tags the YAML loader doesn't understand."""
    import io
    block = []
    with io.StringIO(text) as stream:
        for line in stream:
            if not block:
                if not re.match(r"""^["']?listeners["']?\s*:""", line):
                    continue
            elif line.strip() and not line.startswith((" ", "\t", "-", "#")):
                break
            block.append(line)
            if len(block) > 5000:
                return []
    data = yaml.safe_load("".join(block))
    return data.get("listeners", []) if isinstance(data, dict) else []


@dataclass
class _ListenerCheck:
    """Retain only the listener rows and non-secret identity for one pair of probes."""
    identity: tuple = ()
    mixed: int | None = None
    rows: list | None = None

    def current(self, settings):
        import flclash_runtime
        import flclash_setup
        if not self.identity:
            return True  # The independent backend supplies its own live listeners.
        root, version, profile = self.identity
        if find_root() != root or flclash_runtime.revision(root) != version:
            return False
        if self.mixed is None:
            return flclash_setup.read_preferences(root)[1].get("currentProfileId") == profile
        return flclash_setup.host_controller(root, self.mixed, profile, version) == (settings.api, settings.secret)


def _read_listeners(settings=None, check=None):
    import flclash_runtime
    import flclash_setup
    if flclash_setup.local_backend is not None:
        return flclash_setup.local_backend.listeners()
    if check is not None and check.rows is not None:
        # current() still checks the header and HostSettings around the controller reads.
        return check.rows
    root = find_root()
    version = flclash_runtime.revision(root)
    if check is None:
        return _listener_rows(flclash_runtime.read(root, version).decode("utf-8-sig"))
    accepted = isinstance(version, flclash_runtime.Accepted)
    profile = version.profile if accepted else flclash_setup.read_preferences(root)[1].get("currentProfileId")
    raw = flclash_runtime.read(root, version, profile=profile)
    text = raw.decode("utf-8-sig")
    api, secret = parse_yaml_controller(text)
    if api or secret:
        if (accepted or not local_controller_port(api) or local_controller_port(api) != local_controller_port(settings.api)
                or secret != settings.secret):
            return []
        rows = _listener_rows(text)
    else:
        import classic_multisub
        config = classic_multisub._config(raw)
        check.mixed = flclash_setup.separate_host_port(text, config, version)
        if not check.mixed:
            return []
        rows = config.get("listeners", [])
    check.identity = root, version, profile
    check.rows = rows
    return rows


def verified_routes(settings, api, *, check=None):
    """Verify live terminal, configured listener and local process before an external request."""
    endpoint = urlsplit(settings.api)
    if endpoint.hostname not in ("127.0.0.1", "localhost"):
        return {}, "请连接本机 IPv4 控制器"
    control_port = endpoint.port or (443 if endpoint.scheme == "https" else 80)
    owners = _loopback_owners({control_port, *EGRESS_PORTS.values()})
    if control_port in EGRESS_PORTS.values() or not owners.get(control_port):
        return {}, "无法确认本机控制器的监听进程"
    check = check or _ListenerCheck()
    listeners = _read_listeners(settings, check)
    if not listeners:
        return {}, "未能核对当前运行配置的专用端口，请先自查"
    if not check.current(settings):
        return {}, "订阅或端口已变化，请重新连接后检查"
    runtime = api.configs()
    if check.mixed is not None and "mixed-port" in runtime and runtime["mixed-port"] != check.mixed:
        return {}, "混合端口已变化，请重新连接后检查"
    if core_mode(runtime) != "rule":
        return {}, "请先确认核心处于规则模式"
    proxies = api.proxies()
    rules = api.rules()
    findings = route_rule_findings(settings, rules)
    if not check.current(settings):
        return {}, "订阅或端口已变化，请重新连接后检查"
    approved = {}
    for slot, port in EGRESS_PORTS.items():
        group = settings.route_bindings.get(slot, "")
        node, kind = resolve_terminal(group, proxies)
        item = proxies.get(group, {})
        if (findings[slot].level == "ok" and owners.get(port) == owners[control_port] and
                listener_matches(listeners, slot, port, group) and
                item.get("type", "").lower() == "selector" and kind == "node" and
                node == item.get("now") and node in members(proxies, group)
                and route_cooldown_remaining(settings, slot) == 0):
            approved[slot] = port
    if not approved:
        return {}, "专用端口、域名规则、独立节点或冷却状态未通过核对，请先自查"
    key = fingerprint_config(runtime, rules, settings.route_bindings, proxies)
    return approved, (owners[control_port], key, check.identity)


def run_verified_check(settings, *, cancelled=lambda: False):
    """No network fallback. Discard observations if the path changed in flight."""
    retry = 0
    try:
        api = Controller(settings)
        check = _ListenerCheck()
        routes, before = verified_routes(settings, api, check=check)
        if not routes:
            return {}, retry, before
        results = {}
        for slot, port in routes.items():
            if cancelled():
                return {}, retry, "运行状态已变化，请重试"
            value, wait = probe_egress(port, return_meta=True)
            retry = max(retry, wait)
            current, after = verified_routes(settings, api, check=check)
            if cancelled() or before != after or routes != current:
                return {}, retry, "检查期间路由变化，已丢弃结果"
            results[slot] = value
            if retry:
                break
        return results, retry, ""
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        return {}, retry, "未能确认本机端口和路由，请先运行一键自查"


def probe_egress(port, *, timeout=8, session_factory=requests.Session, return_meta=False):
    empty = (None, 0) if return_meta else None
    if type(port) is not int or port not in EGRESS_PORTS.values():
        return empty
    proxy = f"http://127.0.0.1:{port}"
    session = session_factory()
    session.trust_env = False
    resp = None
    try:
        resp = session.get(
            PROBE_ENDPOINT, proxies={"http": proxy, "https": proxy}, timeout=timeout,
            allow_redirects=False, stream=True,
            headers={"User-Agent": f"FlClashMonitor/{APP_VERSION}"},
        )
        if resp.status_code == 429:
            retry = retry_after_seconds(getattr(resp, "headers", {}) or {}) or 60
            return (None, retry) if return_meta else None
        if resp.status_code != 200:
            return empty
        buf = bytearray()
        for chunk in resp.iter_content(chunk_size=1024):
            if len(buf) + len(chunk) > MAX_RESPONSE_BYTES:
                return empty
            buf.extend(chunk)
        data = json.loads(buf)
        if not isinstance(data, dict) or not isinstance(data.get("ip"), str):
            return empty
        ip = ipaddress.IPv4Address(data["ip"])
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            return empty
        fingerprint = hmac.new(_PROCESS_SALT, ip.packed, hashlib.sha256).hexdigest()[:16]
        return (fingerprint, 0) if return_meta else fingerprint
    except (requests.RequestException, ValueError, KeyError, TypeError, RecursionError):
        return empty
    finally:
        if resp is not None:
            resp.close()
        session.close()


def compare_egress(results, previous):
    """Return (status, detail) without exposing full IPs."""
    names = {"claude": "Claude", "muse": "Muse"}
    checked = {s: results[s] for s in names if results.get(s)}
    if not checked:
        return "skipped", "没有可比较的出口，请核对本机专用端口和独立节点。"
    missing = [names[s] for s in names if s not in checked]
    suffix = f"；{'、'.join(missing)} 待验" if missing else ""
    changed = [names[s] for s, value in checked.items() if previous.get(s) and previous[s] != value]
    if changed:
        return "changed", f"{'、'.join(changed)} 的出口与上次不同{suffix}。"
    if len(checked) == 2 and len(set(checked.values())) == 1:
        return "same", "Claude 与 Muse 当前共用同一 IPv4 出口。请核对是否符合预期。"
    if missing:
        observed = next(iter(checked))
        action = "与上次一致" if previous.get(observed) else "已记录本次基准"
        return "partial", f"{names[observed]} {action}{suffix}。"
    if any(not previous.get(s) for s in checked):
        return "baseline", "已记录两路 IPv4 基准，当前出口不同。下次检查可比较变化。"
    return "ok", "两路 IPv4 出口分别与上次一致。此项未验证 DNS、IPv6 或应用真实请求。"

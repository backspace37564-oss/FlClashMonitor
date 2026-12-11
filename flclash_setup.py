"""Install a reversible profile override using FlClash's local data format."""

from contextlib import closing, contextmanager
from pathlib import Path
import csv
import ctypes
from ctypes import wintypes
import json
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import time

import requests
import yaml

from monitor import Controller, Settings, members, parse_yaml_controller


SCRIPT_NAME = "FlClash双出站覆写脚本.js"
LABEL = "FlClash 节点监控 · 六路分流"
LEGACY_LABELS = ("FlClash 节点监控 · 双出站", "FlClash 节点监控 · 三路分流", "FlClash 节点监控 · 五路分流")
MARKER = "// FlClashMonitor profile override "
ROUTES = (
    ("antigravity", "Antigravity 出站", 17890),
    ("codex", "Codex 出站", 17891),
    ("claude", "Claude 出站", 17892),
    ("muse", "Muse 出站", 17893),
)
CONTROLLER = "127.0.0.1:9090"
SCHEMA_VERSIONS = (23, 26)


class SetupError(ValueError):
    pass


@contextmanager
def offline_lock(root):
    import msvcrt

    # FlClash uses an exclusive LockFileEx range starting at byte zero.
    with (root / "FlClash.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError("FlClash 正在运行") from exc
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def find_root():
    roots = [Path(os.environ[key]) / "com.follow" / "clash"
             for key in ("APPDATA", "LOCALAPPDATA") if os.environ.get(key)]
    for root in roots:
        if (root / "database.sqlite").is_file() and (root / "shared_preferences.json").is_file():
            return root
    raise SetupError("未找到 FlClash 本地数据。请先启动 FlClash 并选择订阅，或使用手动复制入口。")


def find_executable():
    import winreg

    paths = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\flclash\shell\open\command") as key:
            command = winreg.QueryValueEx(key, "")[0]
        match = re.match(r'^"([^"]+)"', command)
        if match:
            paths.append(Path(match[1]))
    except OSError:
        pass
    paths.extend(Path(os.environ[key]) / "FlClash" / "FlClash.exe"
                 for key in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(key))
    return next((path for path in paths if path.name.lower() == "flclash.exe" and path.is_file()), None)


def read_preferences(root):
    prefs = json.loads((root / "shared_preferences.json").read_text(encoding="utf-8-sig"))
    config = json.loads(prefs["flutter.config"])
    patch = config["patchClashConfig"]
    if not isinstance(patch, dict) or patch.get("external-controller", "") not in ("", CONTROLLER):
        raise SetupError("FlClash 的控制器设置格式与当前支持的版本不一致，请使用手动复制入口。")
    return prefs, config, patch


def write_atomic(path, value):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
            out.write(value)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def encode_preferences(prefs, config):
    prefs["flutter.config"] = json.dumps(config, ensure_ascii=False)
    return json.dumps(prefs, ensure_ascii=False)


def open_profile(db, config):
    # Check the migration version before modifying FlClash's own database.
    schema = db.execute("PRAGMA user_version").fetchone()[0]
    if schema not in SCHEMA_VERSIONS:
        raise SetupError("自动应用支持 FlClash 0.9.3–0.9.5。当前数据格式请使用手动复制入口。")
    profile = config.get("currentProfileId")
    if type(profile) is not int:
        raise SetupError("请先在 FlClash 选中要使用的订阅。")
    row = db.execute("SELECT type, extend_type, script_id FROM profiles WHERE id=?", (profile,)).fetchone()
    if not row or row[0] not in ("file", "url") or row[1] not in ("standard", "script"):
        raise SetupError("请先选中已加载的 URL 或文件订阅。")
    return profile, row[1], row[2], schema


def check_current_profile(root):
    _, config, _ = read_preferences(root)
    db_path = root / "database.sqlite"
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        open_profile(db, config)


def previous_override(db, root, profile, script_id):
    if script_id is None:
        return None, ""
    row = db.execute("SELECT label FROM scripts WHERE id=?", (script_id,)).fetchone()
    if not row:
        return None, ""
    source = (root / "scripts" / f"{script_id}.js").read_text(encoding="utf-8-sig")
    header = source.split("\n", 1)[0]
    if row[0] in (LABEL, *LEGACY_LABELS) and header.startswith(MARKER):
        saved = json.loads(header[len(MARKER):])
        if (not isinstance(saved, list) or len(saved) != 3 or saved[0] != profile or
                saved[1] not in ("standard", "script") or
                (saved[2] is not None and type(saved[2]) is not int)):
            raise SetupError("现有分流覆写属于另一个订阅或还原记录已损坏，请先在 FlClash 检查覆写设置。")
        return tuple(saved[1:]), ""
    return None, source


def merged_script(profile, mode, script_id, previous, script):
    header = MARKER + json.dumps([profile, mode, script_id]) + "\n"
    if not previous:
        return header + script
    return (
        header + "const monitorAddRoutes = (() => {\n" + script + "\nreturn main;\n})();\n"
        "const monitorPrevious = (() => {\n" + previous + "\nreturn main;\n})();\n"
        "function main(config) {\n"
        "  const result = monitorPrevious(JSON.parse(JSON.stringify(config)));\n"
        "  const apply = (output) => monitorAddRoutes(output == null ? config : output);\n"
        '  return result && typeof result.then === "function" ? result.then(apply) : apply(result);\n'
        "}\n"
    )


def inject_legacy_managed_rules(script, source):
    """Migrate only explicitly marked rules from our previous managed script."""
    if not source:
        return script, True

    def marker(name, default):
        end_name = name.replace("_START", "") + "_END"
        match = re.search(rf"/\* {re.escape(name)} \*/(.*?)/\* {re.escape(end_name)} \*/",
                          source, flags=re.S)
        if not match:
            return default
        try:
            return json.loads(match.group(1))
        except (TypeError, ValueError):
            return default

    if "MONITOR_DOMESTIC_START" not in source:
        return script, False
    domestic = marker("MONITOR_DOMESTIC_START", [])
    codex = marker("MONITOR_CODEX_START", [])
    google = marker("MONITOR_GOOGLE_TARGET", "Antigravity 出站")
    codex_target = marker("MONITOR_CODEX_TARGET", "Codex 出站")
    domestic = [domain for domain in domestic if isinstance(domain, str)]
    codex = [domain for domain in codex if isinstance(domain, str)]
    rules = [
        *(f"DOMAIN-SUFFIX,{domain},DIRECT" for domain in domestic),
        f"GEOSITE,google,{google}",
        f"DOMAIN-KEYWORD,google,{google}",
        *(f"DOMAIN-SUFFIX,{domain},{codex_target}" for domain in codex),
        f"PROCESS-NAME,cc-switch.exe,{codex_target}",
        f"PROCESS-NAME,codex.exe,{codex_target}",
    ]
    encoded = json.dumps(rules, ensure_ascii=False)
    updated = re.sub(
        r"/\* MONITOR_LEGACY_RULES_START \*/.*?/\* MONITOR_LEGACY_RULES_END \*/",
        lambda _: "/* MONITOR_LEGACY_RULES_START */" + encoded + "/* MONITOR_LEGACY_RULES_END */",
        script,
        flags=re.S,
    )
    return updated, True


def port_listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.35):
            return True
    except OSError:
        return False


def _process_path(pid):
    """Return a process image path using the current Windows permissions."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    )
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return None
        return Path(buffer.value).resolve()
    finally:
        kernel32.CloseHandle(handle)


def _tasklist_pids():
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    output = subprocess.check_output(
        ["tasklist", "/FO", "CSV", "/NH"], text=True, encoding="mbcs",
        errors="replace", creationflags=flags,
    )
    result = {}
    for row in csv.reader(output.splitlines()):
        if len(row) < 2:
            continue
        try:
            result.setdefault(row[0].lower(), set()).add(int(row[1]))
        except ValueError:
            continue
    return result


def _process_alive(pid):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(0x100000, False, pid)
    if not handle:
        return False
    try:
        return kernel32.WaitForSingleObject(handle, 0) == 0x102
    finally:
        kernel32.CloseHandle(handle)


def matching_flclash_pids(executable, pids_by_name=None, path_reader=_process_path):
    """Find only FlClash.exe processes whose image path matches the configured install."""
    target = Path(executable).resolve()
    rows = _tasklist_pids() if pids_by_name is None else pids_by_name
    matches = []
    for pid in rows.get("flclash.exe", set()):
        image = path_reader(pid)
        if image and Path(image).resolve() == target:
            matches.append(pid)
    if len(matches) > 1:
        raise SetupError("检测到多个使用同一路径的 FlClash 进程，已停止自动重启以避免误操作。")
    return tuple(matches)


def stop_flclash(executable, cancel=None, progress=None):
    """Close the verified FlClash process tree, escalating only if it stays running."""
    pids = matching_flclash_pids(executable)
    if not pids:
        return False
    pid = pids[0]
    if progress:
        progress("正在自动关闭 FlClash…")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.run(["taskkill", "/PID", str(pid), "/T"], capture_output=True,
                   text=True, encoding="mbcs", errors="replace", creationflags=flags)
    deadline = time.monotonic() + 6
    while _process_alive(pid) and time.monotonic() < deadline:
        if cancel is not None and cancel.wait(0.2):
            raise InterruptedError
        if cancel is None:
            time.sleep(0.2)
    if _process_alive(pid):
        if progress:
            progress("FlClash 未正常退出，正在安全结束已确认的实例…")
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                       text=True, encoding="mbcs", errors="replace", creationflags=flags)
        deadline = time.monotonic() + 5
        while _process_alive(pid) and time.monotonic() < deadline:
            if cancel is not None and cancel.wait(0.2):
                raise InterruptedError
            if cancel is None:
                time.sleep(0.2)
    if _process_alive(pid):
        raise SetupError("无法结束 FlClash 实例，请确认程序权限后再试。")
    return True


def start_flclash(executable):
    executable = Path(executable)
    if not executable.is_file():
        raise SetupError("找不到 FlClash 可执行文件，请手动启动 FlClash。")
    subprocess.Popen([str(executable)], cwd=executable.parent, close_fds=True)


def change_override(root, script, *, restore=False):
    """Update only the current profile. Caller must hold FlClash's lock."""
    prefs, config, patch = read_preferences(root)
    prefs_path = root / "shared_preferences.json"
    db_path = root / "database.sqlite"
    managed_file = None
    old_managed_text = None
    created_file = False
    old_prefs = None
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        profile, mode, script_id, schema = open_profile(db, config)
        effective_script_id = script_id if mode == "script" or schema == 26 else None
        baseline, previous = previous_override(db, root, profile, effective_script_id)
        if restore:
            if baseline is None:
                raise SetupError("当前订阅没有本程序创建的覆写。")
            db.execute("UPDATE profiles SET extend_type=?, script_id=? WHERE id=?", (*baseline, profile))
            db.execute("DELETE FROM scripts WHERE id=? AND NOT EXISTS "
                       "(SELECT 1 FROM profiles WHERE script_id=?)", (script_id, script_id))
            return

        raw_profile = root / "profiles" / f"{profile}.yaml"
        if not raw_profile.is_file() or not raw_profile.stat().st_size:
            raise SetupError("当前订阅还没有配置内容，请先在 FlClash 更新订阅。")
        for port in [*(route[2] for route in ROUTES), 9090]:
            if port_listening(port):
                raise SetupError(f"本机端口 {port} 已被占用。请确认 FlClash 已退出并释放端口，然后重试。")

        scripts = root / "scripts"
        scripts.mkdir(exist_ok=True)
        if baseline is None:
            new_id = time.time_ns() // 1000
            while (scripts / f"{new_id}.js").exists() or db.execute(
                    "SELECT 1 FROM scripts WHERE id=?", (new_id,)).fetchone():
                new_id += 1
            managed_file = scripts / f"{new_id}.js"
            created_file = True
        else:
            new_id = script_id
            managed_file = scripts / f"{script_id}.js"
            if not managed_file.is_file():
                raise SetupError("当前订阅的分流覆写文件缺失，请先使用手动复制入口恢复。")
            old_managed_text = managed_file.read_text(encoding="utf-8-sig")

        history_verified = baseline is None
        if old_managed_text is not None:
            script, history_verified = inject_legacy_managed_rules(script, old_managed_text)

        # Reapplying updates the managed script while preserving the original baseline.
        merged = (
            merged_script(profile, mode, script_id, previous, script)
            if baseline is None
            else merged_script(profile, baseline[0], baseline[1], "", script)
        )
        write_atomic(managed_file, merged)
        try:
            if created_file:
                db.execute('INSERT INTO scripts (id,label,last_update_time) VALUES (?,?,?)',
                           (new_id, LABEL, int(time.time())))
                db.execute("UPDATE profiles SET extend_type='script', script_id=? WHERE id=?", (new_id, profile))
            else:
                db.execute("UPDATE scripts SET label=?, last_update_time=? WHERE id=?",
                           (LABEL, int(time.time()), new_id))
            if not patch.get("external-controller") or not patch.get("secret"):
                old_prefs = prefs_path.read_text(encoding="utf-8-sig")
                patch["external-controller"] = CONTROLLER
                patch["secret"] = secrets.token_hex(16)
                write_atomic(prefs_path, encode_preferences(prefs, config))
            db.commit()
        except Exception:
            if old_prefs is not None:
                write_atomic(prefs_path, old_prefs)
            if created_file:
                managed_file.unlink(missing_ok=True)
            elif old_managed_text is not None:
                write_atomic(managed_file, old_managed_text)
            raise
        return history_verified


def verify_live(root, bindings=None):
    """Read the local controller and verify both published listener mappings."""
    bindings = bindings or {}
    cfg_path = root / "config.yaml"
    if not cfg_path.is_file():
        raise SetupError("正在等待 FlClash 加载当前订阅。")
    raw = cfg_path.read_text(encoding="utf-8-sig")
    api, secret = parse_yaml_controller(raw)
    if api != "http://" + CONTROLLER:
        raise SetupError("正在等待 FlClash 的本地控制器启动。")
    try:
        config = yaml.safe_load(raw)
    except yaml.YAMLError:
        raise SetupError("无法读取 FlClash 的运行配置。") from None
    if not isinstance(config, dict):
        raise SetupError("FlClash 尚未生成运行配置。")
    listeners = config.get("listeners") or []
    data = Controller(Settings(api=api, secret=secret)).proxies()
    for name, group, port in ROUTES:
        binding_key = "google" if name == "antigravity" else "codex"
        group = bindings.get(binding_key, group)
        def listener_ok(item):
            if (item.get("name"), item.get("port"), item.get("type"), item.get("listen")) != (
                    name, port, "http", "127.0.0.1"):
                return False
            if name == "codex":
                return not item.get("proxy") and item.get("rule") == "codex-routing"
            return item.get("proxy") == group

        if not any(listener_ok(item) for item in listeners if isinstance(item, dict)):
            raise SetupError(f"FlClash 未加载 {group} 的监听器。请检查订阅覆写和端口冲突。")
        if data.get(group, {}).get("type", "").lower() != "selector" or not members(data, group):
            raise SetupError(f"{group} 尚无可切换节点，请确认订阅或节点提供器已加载。")
        if not port_listening(port):
            raise SetupError(f"FlClash 已加载覆写，但 {port} 尚未监听。"
                             "若 FlClash 处于停止状态，请打开 FlClash 并点击「启动」。")
    return api, secret, data


def wait_verify(root, cancel, progress, bindings=None):
    deadline = time.monotonic() + 40
    last_reason = ""
    while not cancel.is_set():
        try:
            return verify_live(root, bindings)
        except SetupError as exc:
            reason = str(exc)
        except (OSError, requests.RequestException, ValueError, KeyError, TypeError):
            reason = "暂时无法连接 FlClash 的本地控制器。"
        if reason != last_reason:
            progress(reason)
            last_reason = reason
        if time.monotonic() >= deadline:
            raise SetupError(reason + " 可再次核验，或点击「还原当前订阅覆写」。")
        cancel.wait(1)
    raise InterruptedError

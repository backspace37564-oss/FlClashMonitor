from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields, replace
from functools import lru_cache
import json
import os
from pathlib import Path
from typing import NamedTuple
import threading
import re
import time
import unicodedata
from statistics import pstdev
from urllib.parse import quote, urlsplit

import requests
from quality import ProbeResult


APP_VERSION = "2.5.0"
DEFAULT_UPDATE_REPO = "backspace37564-oss/FlClashMonitor"
CORE_MODES = ("rule", "global", "direct")
CORE_MODE_LABELS = {"rule": "规则", "global": "全局", "direct": "直连"}
ROUTE_ORDER = ("google", "codex", "claude", "muse", "domestic", "other")
RELIABILITY_ROUTES = ("claude", "muse")
PROTECTED_DEFAULT_GROUPS = ("🚀 节点选择", "♻️ 自动选择")
ROUTE_SPECS = {
    "google": {
        "title": "Google / Antigravity",
        "default_group": "Antigravity 出站",
        "probe_url": "https://www.gstatic.com/generate_204",
    },
    "codex": {
        "title": "Codex 国际",
        "default_group": "Codex 出站",
        "probe_url": "https://chatgpt.com/robots.txt",
    },
    "claude": {
        "title": "Claude / Anthropic",
        "default_group": "Claude 出站",
        "probe_url": "https://claude.ai/",
    },
    "muse": {
        "title": "Muse / Meta",
        "default_group": "Muse 出站",
        "probe_url": "https://api.meta.ai/v1/models",
    },
    "domestic": {
        "title": "国产模型直连",
        "default_group": "DIRECT",
        "probe_url": "https://api.deepseek.com/",
    },
    "other": {
        "title": "其他流量",
        "default_group": "🚀 节点选择",
        "probe_url": "https://www.gstatic.com/generate_204",
    },
}
DEFAULT_ROUTE_BINDINGS = {
    slot: details["default_group"] for slot, details in ROUTE_SPECS.items()
}
AUTO_GROUP_TYPES = ("urltest", "fallback", "loadbalance")
DEFAULT_DOMESTIC_DOMAINS = (
    "deepseek.com",
    "kimi.com",
    "moonshot.cn",
    "bigmodel.cn",
    "zhipuai.cn",
    "chatglm.cn",
    "dashscope.aliyuncs.com",
    "modelscope.cn",
    "qianfan.baidubce.com",
    "aip.baidubce.com",
    "doubao.com",
    "ark.cn-beijing.volces.com",
    "hunyuan.tencentcloudapi.com",
    "minimax.chat",
    "minimaxi.com",
    "stepfun.com",
    "xf-yun.com",
    "siliconflow.cn",
    "baichuan-ai.com",
    "lingyiwanwu.com",
    "sensenova.cn",
    "modelbest.cn",
    "infini-ai.com",
)
DOMESTIC_DEFAULTS_VERSION = 2
LEGACY_DEFAULT_DOMESTIC_DOMAINS = ("deepseek.com", "kimi.com", "moonshot.cn", "bigmodel.cn")
DOMESTIC_HEALTH_DOMAINS = (
    "deepseek.com", "kimi.com", "moonshot.cn", "bigmodel.cn", "zhipuai.cn", "chatglm.cn",
    "dashscope.aliyuncs.com", "doubao.com", "ark.cn-beijing.volces.com",
    "minimax.chat", "minimaxi.com", "stepfun.com", "xf-yun.com",
)
DOMESTIC_PROVIDERS = (
    ("deepseek", "DeepSeek", ("deepseek.com",)),
    ("kimi", "Kimi / Moonshot", ("kimi.com", "moonshot.cn")),
    ("zhipu", "智谱 / ChatGLM", ("bigmodel.cn", "zhipuai.cn", "chatglm.cn")),
    ("qwen", "通义 / 百炼", ("dashscope.aliyuncs.com",)),
    ("modelscope", "ModelScope", ("modelscope.cn",)),
    ("baidu", "百度千帆", ("qianfan.baidubce.com", "aip.baidubce.com")),
    ("doubao", "豆包 / 火山方舟", ("doubao.com", "ark.cn-beijing.volces.com")),
    ("hunyuan", "腾讯混元", ("hunyuan.tencentcloudapi.com",)),
    ("minimax", "MiniMax", ("minimax.chat", "minimaxi.com")),
    ("stepfun", "阶跃星辰", ("stepfun.com",)),
    ("spark", "讯飞星火", ("xf-yun.com",)),
    ("siliconflow", "SiliconFlow", ("siliconflow.cn",)),
    ("baichuan", "百川", ("baichuan-ai.com",)),
    ("lingyi", "零一万物", ("lingyiwanwu.com",)),
    ("sensenova", "商汤", ("sensenova.cn",)),
    ("modelbest", "面壁", ("modelbest.cn",)),
    ("infini", "无问芯穹", ("infini-ai.com",)),
)
DEFAULT_CODEX_DOMAINS = (
    "chatgpt.com",
    "openai.com",
    "oaistatic.com",
    "oaiusercontent.com",
)
DEFAULT_CLAUDE_DOMAINS = (
    "anthropic.com",
    "claude.ai",
    "claude.com",
    "claudeusercontent.com",
)
DEFAULT_MUSE_DOMAINS = (
    "api.meta.ai",
    "dev.meta.ai",
    "muse.ai",
)


@dataclass(frozen=True)
class Settings:
    api: str = "http://127.0.0.1:9090"
    secret: str = ""
    group: str = ""
    regions: tuple = ()
    interval: int = 60
    threshold: int = 1500
    url: str = "http://www.gstatic.com/generate_204"
    notify: bool = True
    paused: bool = False
    group_modes: dict = field(default_factory=dict)
    group_regions: dict = field(default_factory=dict)
    speed_delta: int = 80
    update_repo: str = DEFAULT_UPDATE_REPO
    auto_check_update: bool = True
    theme: str = "dark"
    theme_mode: str = "system"
    view_mode: str = "cards"
    hide_timeout: bool = False
    reduce_motion: bool = False
    route_bindings: dict = field(default_factory=lambda: dict(DEFAULT_ROUTE_BINDINGS))
    group_policies: dict = field(default_factory=dict)
    domestic_domains: tuple = DEFAULT_DOMESTIC_DOMAINS
    domestic_probe_domains: tuple = DOMESTIC_HEALTH_DOMAINS
    probe_panel_expanded: bool = False
    probe_panel_schema: int = 1
    quality_panel_expanded: bool = False
    applied_domestic_domains: tuple = ()
    domestic_rules_verified: bool = False
    domestic_domain_exclusions: tuple = ()
    domestic_defaults_version: int = DOMESTIC_DEFAULTS_VERSION
    codex_domains: tuple = DEFAULT_CODEX_DOMAINS
    claude_domains: tuple = DEFAULT_CLAUDE_DOMAINS
    muse_domains: tuple = DEFAULT_MUSE_DOMAINS
    route_cooldowns: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)


def validated(s):
    for url in (s.api, s.url):
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("请输入完整的 HTTP 或 HTTPS 地址")
        _ = parsed.port  # 校验显式端口
    for value, low, high, label in [(s.interval, 1, 86400, "巡检间隔（秒）"),
                                     (s.threshold, 1, 120000, "超时阈值（毫秒）"),
                                     (s.speed_delta, 0, 5000, "防抖差值（毫秒）")]:
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{label}应为 {low}–{high} 的整数")
    repo = (s.update_repo or "").strip()
    if repo and not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo):
        raise ValueError("GitHub 仓库格式应为 用户名/仓库名")
    if s.theme not in ("dark", "light"):
        raise ValueError("界面主题仅支持 dark 或 light")
    if s.theme_mode not in ("system", "dark", "light"):
        raise ValueError("主题模式仅支持 system、dark 或 light")
    if s.view_mode not in ("cards", "table"):
        raise ValueError("节点视图仅支持 cards 或 table")
    if type(s.hide_timeout) is not bool:
        raise ValueError("隐藏超时开关需为布尔值")
    if type(s.reduce_motion) is not bool:
        raise ValueError("减少动态效果开关需为布尔值")
    if type(s.domestic_rules_verified) is not bool:
        raise ValueError("国产规则核验状态需为布尔值")
    if type(s.probe_panel_expanded) is not bool:
        raise ValueError("国产测速面板展开状态需为布尔值")
    if type(s.quality_panel_expanded) is not bool:
        raise ValueError("质量详情展开状态需为布尔值")
    if not isinstance(s.route_bindings, dict):
        raise ValueError("路由绑定配置需为 JSON 对象")
    for slot in ROUTE_ORDER:
        target = s.route_bindings.get(slot, "")
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f"路由 {slot} 必须绑定一个策略组或 DIRECT")
    if type(s.domestic_defaults_version) is not int:
        raise ValueError("国产域名清单版本需为整数")
    for domains, label in ((s.domestic_domains, "国产域名"),
                           (s.domestic_probe_domains, "国产测速域名"),
                           (s.domestic_domain_exclusions, "国产域名排除项"),
                           (s.codex_domains, "Codex 域名"),
                           (s.claude_domains, "Claude 域名")):
        if not isinstance(domains, tuple):
            raise ValueError(f"{label}配置需为列表")
        for domain in domains:
            if not isinstance(domain, str) or not re.fullmatch(
                    r"(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+", domain.strip()):
                raise ValueError(f"{label}中含无效域名：{domain}")
    if not isinstance(s.group_policies, dict):
        raise ValueError("策略组托管配置需为 JSON 对象")
    if not isinstance(s.extra, dict):
        raise ValueError("扩展配置需为 JSON 对象")
    if not isinstance(s.route_cooldowns, dict):
        raise ValueError("路由冷却配置需为 JSON 对象")
    return s


def load_settings(raw):
    if not isinstance(raw, dict):
        raise ValueError("配置需为 JSON 对象")
    known = {f.name: raw[f.name] for f in fields(Settings) if f.name in raw}
    known["extra"] = {key: value for key, value in raw.items() if key not in {f.name for f in fields(Settings)}}
    known["regions"] = tuple(known.get("regions", ()))
    if type(known.get("probe_panel_expanded", False)) is not bool:
        known["probe_panel_expanded"] = False
    if (type(known.get("probe_panel_schema", 0)) is not int
            or known.get("probe_panel_schema", 0) < 1):
        known["probe_panel_expanded"] = False
    known["probe_panel_schema"] = 1
    def domain_list(key, default=()):
        value = known.get(key, default)
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{key} 配置需为列表")
        return tuple(dict.fromkeys(
            str(domain).strip().lower() for domain in value if str(domain).strip()
        ))

    known["domestic_domains"] = domain_list("domestic_domains", DEFAULT_DOMESTIC_DOMAINS)
    known["domestic_probe_domains"] = domain_list("domestic_probe_domains", DOMESTIC_HEALTH_DOMAINS)
    known["applied_domestic_domains"] = domain_list("applied_domestic_domains")
    known["domestic_domain_exclusions"] = domain_list("domestic_domain_exclusions")
    known["codex_domains"] = tuple(known.get("codex_domains", DEFAULT_CODEX_DOMAINS))
    known["codex_domains"] = domain_list("codex_domains", DEFAULT_CODEX_DOMAINS)
    known["claude_domains"] = domain_list("claude_domains", DEFAULT_CLAUDE_DOMAINS)
    known["muse_domains"] = domain_list("muse_domains", DEFAULT_MUSE_DOMAINS)
    version = known.get("domestic_defaults_version", 0)
    if type(version) is not int:
        version = 0
    if version < DOMESTIC_DEFAULTS_VERSION:
        excluded = set(known["domestic_domain_exclusions"])
        known["domestic_domains"] = tuple(dict.fromkeys(
            (*known["domestic_domains"],
             *(domain for domain in DEFAULT_DOMESTIC_DOMAINS
               if domain not in LEGACY_DEFAULT_DOMESTIC_DOMAINS and domain not in excluded))
        ))
        known["domestic_domain_exclusions"] = tuple(
            domain for domain in DEFAULT_DOMESTIC_DOMAINS if domain not in known["domestic_domains"]
        )
    known["domestic_defaults_version"] = DOMESTIC_DEFAULTS_VERSION
    bindings = dict(DEFAULT_ROUTE_BINDINGS)
    bindings.update(known.get("route_bindings") or {})
    for slot, target in tuple(bindings.items()):
        if target == "GLOBAL":
            bindings[slot] = DEFAULT_ROUTE_BINDINGS.get(slot, target)
    known["route_bindings"] = bindings
    policies = known.get("group_policies")
    if not isinstance(policies, dict):
        policies = {}
    else:
        policies = {
            str(group): normalize_group_policy(policy, {**known, "group": group})
            for group, policy in policies.items()
            if isinstance(group, str) and group and isinstance(policy, dict)
        }
    legacy_group = str(known.get("group", "")).strip()
    if legacy_group and legacy_group not in policies:
        policies[legacy_group] = normalize_group_policy({}, {**known, "group": legacy_group})
    known["group_policies"] = policies
    return validated(Settings(**known))


def normalize_group_policy(raw, inherited=None):
    """Normalize one independently managed group without sharing nested state."""
    inherited = inherited or {}
    raw = raw if isinstance(raw, dict) else {}
    group = str(raw.get("group") or inherited.get("group") or "").strip()
    old_modes = inherited.get("group_modes") or {}
    old_regions = inherited.get("group_regions") or {}
    regions = raw.get("regions", old_regions.get(group, inherited.get("regions", ())))
    if not isinstance(regions, (list, tuple)):
        regions = ()
    bindings = inherited.get("route_bindings") or DEFAULT_ROUTE_BINDINGS
    reliability = group in (bindings.get("claude"), bindings.get("muse"))
    default_mode = "稳住 IP" if reliability else MODES[0]
    mode = str(raw.get("mode") or (old_modes.get(group) if isinstance(old_modes, dict) else "") or default_mode)
    if mode not in MODES:
        mode = MODES[0]
    interval = raw.get("interval", 300 if reliability else inherited.get("interval", 60))
    threshold = raw.get("threshold", inherited.get("threshold", 1500))
    speed_delta = raw.get("speed_delta", inherited.get("speed_delta", 80))
    try:
        interval = min(86400, max(1, int(interval)))
        threshold = min(120000, max(1, int(threshold)))
        speed_delta = min(5000, max(0, int(speed_delta)))
    except (TypeError, ValueError):
        interval, threshold, speed_delta = 300 if reliability else 60, 1500, 80
    protected = group in PROTECTED_DEFAULT_GROUPS or group == bindings.get("other")
    monitor_enabled = bool(raw.get("monitor_enabled", group != bindings.get("muse") and not protected))
    auto_default = not protected and not reliability
    route_slot = next((slot for slot in RELIABILITY_ROUTES if bindings.get(slot) == group), "")
    return {
        "monitor_enabled": monitor_enabled,
        "auto_switch_enabled": monitor_enabled and bool(raw.get("auto_switch_enabled", auto_default)),
        "pinned_node": str(raw.get("pinned_node") or ""),
        "mode": mode,
        "regions": list(dict.fromkeys(str(region_name) for region_name in regions if region_name)),
        "interval": interval,
        "threshold": threshold,
        "speed_delta": speed_delta,
        "probe_url": str(raw.get("probe_url") or (ROUTE_SPECS.get(route_slot, {}).get("probe_url")
                         if route_slot else inherited.get("url") or "http://www.gstatic.com/generate_204")),
    }


def group_policy(settings, group):
    raw = settings.group_policies.get(group, {})
    return normalize_group_policy(raw, {
        **settings.__dict__,
        "group": group,
    })


def settings_for_group(settings, group):
    policy = group_policy(settings, group)
    return replace(
        settings,
        group=group,
        regions=tuple(policy["regions"]),
        interval=policy["interval"],
        threshold=policy["threshold"],
        speed_delta=policy["speed_delta"],
        url=policy["probe_url"],
        paused=settings.paused or not policy["auto_switch_enabled"] or bool(policy["pinned_node"]),
        group_modes={**settings.group_modes, group: policy["mode"]},
    )


def detect_system_theme():
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            value = int(winreg.QueryValueEx(key, "AppsUseLightTheme")[0])
        return "light" if value else "dark"
    except (OSError, ValueError, TypeError):
        return "dark"


def resolved_theme(settings):
    return detect_system_theme() if settings.theme_mode == "system" else settings.theme_mode


def normalize_controller_url(raw):
    if raw is None:
        return ""
    text = str(raw).strip().strip("\"'")
    if not text or text.lower() in ("false", "null", "none"):
        return ""
    if text.startswith(":"):
        text = "127.0.0.1" + text
    if "://" not in text:
        text = "http://" + text
    parsed = urlsplit(text)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    host = "127.0.0.1" if parsed.hostname in ("0.0.0.0", "::") else parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{netloc}{path}"


def _parse_yaml_scalar(raw):
    text = raw.strip()
    if not text:
        return ""
    if text[0] == '"':
        end = 1
        escaped = False
        while end < len(text):
            ch = text[end]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                snippet = text[:end + 1]
                try:
                    return str(json.loads(snippet))
                except ValueError:
                    return snippet[1:-1]
            end += 1
        return text[1:]
    if text[0] == "'":
        end = 1
        while end < len(text):
            if text[end] == "'":
                if end + 1 < len(text) and text[end + 1] == "'":
                    end += 2
                    continue
                return text[1:end].replace("''", "'")
            end += 1
        return text[1:]
    value = re.split(r"\s+#", text, maxsplit=1)[0].strip()
    return "" if value.lower() in ("null", "~") else value


def parse_yaml_controller(text):
    api = ""
    secret = ""
    for line in text.splitlines():
        if not line or line[0].isspace() or line.lstrip().startswith("#"):
            continue
        match = re.match(r"^(external-controller|secret)\s*:\s*(.*)$", line)
        if not match:
            continue
        key, raw_value = match.group(1), match.group(2)
        value = _parse_yaml_scalar(raw_value)
        if key == "external-controller":
            api = normalize_controller_url(value)
        else:
            secret = value
    return api, secret


def _extract_json_controller(data):
    if not isinstance(data, dict):
        return "", ""
    if "external-controller" in data or "secret" in data:
        api = normalize_controller_url(data.get("external-controller", ""))
        raw_secret = data.get("secret")
        secret = "" if raw_secret is None else str(raw_secret)
        return api, secret
    flutter_cfg = data.get("flutter.config")
    if isinstance(flutter_cfg, str):
        try:
            flutter_cfg = json.loads(flutter_cfg)
        except ValueError:
            flutter_cfg = None
    if isinstance(flutter_cfg, dict):
        patch = flutter_cfg.get("patchClashConfig")
        if isinstance(patch, dict):
            return _extract_json_controller(patch)
    return "", ""


def default_controller_candidates():
    appdata = os.environ.get("APPDATA", "")
    localappdata = os.environ.get("LOCALAPPDATA", "")
    items = []
    if appdata:
        base = Path(appdata)
        items.extend([
            ("FlClash 运行配置", base / "com.follow" / "clash" / "config.yaml"),
            ("FlClash 应用偏好", base / "com.follow" / "clash" / "shared_preferences.json"),
            ("FlClash JSON 配置", base / "com.follow" / "clash" / "config.json"),
            ("Clash Verge 配置", base / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"),
            ("Mihomo Party 配置", base / "mihomo-party" / "work" / "config.yaml"),
        ])
    if localappdata:
        base = Path(localappdata)
        items.append(("FlClash 本地配置", base / "com.follow" / "clash" / "config.json"))
    return items


def discover_controller(candidates=None):
    items = default_controller_candidates() if candidates is None else candidates
    found_label = ""
    for label, path in items:
        path = Path(path)
        if not path.is_file():
            continue
        if not found_label:
            found_label = label
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            if path.suffix.lower() == ".json":
                api, secret = _extract_json_controller(json.loads(text))
            else:
                api, secret = parse_yaml_controller(text)
        except (OSError, ValueError, TypeError):
            continue
        if api:
            return api, secret, label
    if found_label:
        raise ValueError(f"已检测到 {found_label}，但尚未开启外部控制器；请先在 FlClash 设置中开启外部控制器")
    raise FileNotFoundError("未在本机检测到 FlClash 配置文件，请先启动一次 FlClash，或手动填写控制器地址")


class SwitchInfo(NamedTuple):
    old: str
    new: str
    old_delay: int | None
    new_delay: int | None
    reason: str


class CheckResult(NamedTuple):
    current: str
    values: dict
    switch: SwitchInfo | None


class SwitchVerificationError(ValueError):
    def __init__(self, message, current, values):
        super().__init__(message)
        self.current = current
        self.values = values


class GroupCheckResult(NamedTuple):
    group: str
    current: str
    values: dict
    switch: SwitchInfo | None
    error: str


class UpdateInfo(NamedTuple):
    version: str
    tag: str
    notes: str
    asset_name: str
    download_url: str
    html_url: str
    is_installer: bool


def parse_version(tag):
    text = str(tag or "").strip().lstrip("vV")
    nums = [int(part) for part in re.findall(r"\d+", text)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest, current=APP_VERSION):
    a, b = parse_version(latest), parse_version(current)
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)) > b + (0,) * (size - len(b))


def local_proxy_urls(candidates=None):
    items = default_controller_candidates() if candidates is None else candidates
    ports = []
    for _, path in items:
        path = Path(path)
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            if path.suffix.lower() == ".json":
                data = json.loads(text)
                if isinstance(data, dict):
                    for key in ("mixed-port", "port"):
                        port = data.get(key)
                        if type(port) is int and 1 <= port <= 65535:
                            ports.append(port)
            else:
                for key in ("mixed-port", "port"):
                    match = re.search(rf"^{key}\s*:\s*(\d+)", text, re.M)
                    if match and 1 <= int(match.group(1)) <= 65535:
                        ports.append(int(match.group(1)))
        except (OSError, ValueError, TypeError):
            continue
    return tuple(f"http://127.0.0.1:{port}" for port in dict.fromkeys([*ports, 7890, 17890, 17891]))


def read_windows_proxy_state():
    """Return the Windows per-user system proxy state without changing it."""
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0]) != 0
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0])
            except FileNotFoundError:
                server = ""
        return {"enabled": enabled, "server": server}
    except (OSError, ValueError, TypeError):
        return {"enabled": None, "server": ""}


def _github_get(url, *, headers=None, timeout=10, stream=False):
    req_headers = {"User-Agent": f"FlClashMonitor/{APP_VERSION}", **(headers or {})}
    last_err = None
    plans = [(True, None), *((False, proxy) for proxy in local_proxy_urls()), (False, None)]
    for use_environment, proxy in plans:
        proxies = {"http": proxy, "https": proxy} if proxy else None
        with requests.Session() as session:
            session.trust_env = use_environment
            try:
                return session.get(url, headers=req_headers, proxies=proxies,
                                   timeout=timeout, stream=stream)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_err = exc
    raise last_err


def _check_github_web_fallback(repo, current_version, timeout):
    resp = _github_get(f"https://github.com/{repo}/releases/latest", timeout=timeout)
    if resp.status_code == 404:
        return None
    if not 200 <= resp.status_code < 300:
        raise ValueError(f"GitHub 返回 HTTP {resp.status_code}")
    m = re.search(r"/releases/tag/([^/?#]+)", resp.url)
    if not m:
        return None
    tag = m.group(1).strip()
    if not is_newer_version(tag, current_version):
        return None
    asset_name = download_url = ""
    is_installer = False
    try:
        assets_resp = _github_get(f"https://github.com/{repo}/releases/expanded_assets/{tag}", timeout=timeout)
        if 200 <= assets_resp.status_code < 300:
            links = re.findall(r'href="(/[^"]+/releases/download/[^"]+\.exe)"', assets_resp.text, re.I)
            prefix = f"/{repo}/releases/download/{tag}/".lower()
            links = [link for link in links if link.lower().startswith(prefix)]
            chosen_link = next((l for l in links if "setup" in l.lower()), links[0] if links else "")
            if chosen_link:
                download_url = "https://github.com" + chosen_link
                asset_name = chosen_link.rsplit("/", 1)[-1]
                is_installer = "setup" in asset_name.lower()
    except requests.RequestException:
        pass
    return UpdateInfo(
        version=tag.lstrip("vV"),
        tag=tag,
        notes="",
        asset_name=asset_name,
        download_url=download_url,
        html_url=resp.url,
        is_installer=is_installer,
    )


def check_github_update(repo=DEFAULT_UPDATE_REPO, current_version=APP_VERSION, timeout=10):
    repo = (repo or "").strip()
    if not repo:
        raise ValueError("未配置 GitHub 仓库地址")
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        resp = _github_get(url, headers={"Accept": "application/vnd.github+json"}, timeout=timeout)
    except (requests.ConnectionError, requests.Timeout):
        try:
            return _check_github_web_fallback(repo, current_version, timeout)
        except (requests.ConnectionError, requests.Timeout):
            raise ValueError(
                "系统代理、本机 FlClash 代理和直连均无法访问 GitHub。"
                "请确认 FlClash 已联网，或使用新版安装包离线覆盖升级。"
            ) from None
    if resp.status_code == 404:
        return None
    if resp.status_code in (403, 429) or resp.status_code >= 500:
        return _check_github_web_fallback(repo, current_version, timeout)
    if not 200 <= resp.status_code < 300:
        raise ValueError(f"GitHub 返回 HTTP {resp.status_code}")
    data = resp.json()
    tag = str(data.get("tag_name") or "").strip()
    if not tag or not is_newer_version(tag, current_version):
        return None
    assets = data.get("assets") or []
    chosen = None
    is_installer = False
    for asset in assets:
        name = str(asset.get("name") or "")
        if name.lower().endswith(".exe") and "setup" in name.lower():
            chosen, is_installer = asset, True
            break
    if chosen is None:
        for asset in assets:
            name = str(asset.get("name") or "")
            if name.lower().endswith(".exe"):
                chosen, is_installer = asset, False
                break
    return UpdateInfo(
        version=tag.lstrip("vV"),
        tag=tag,
        notes=str(data.get("body") or "").strip(),
        asset_name=str(chosen.get("name") or "") if chosen else "",
        download_url=str(chosen.get("browser_download_url") or "") if chosen else "",
        html_url=str(data.get("html_url") or f"https://github.com/{repo}/releases"),
        is_installer=is_installer,
    )


def download_update(url, dest, progress=None, cancel=None, timeout=20):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    try:
        resp = _github_get(url, timeout=timeout, stream=True)
    except (requests.ConnectionError, requests.Timeout):
        raise ValueError("无法连接 GitHub 下载服务器，可使用新版安装包离线覆盖升级。") from None
    try:
        if not 200 <= resp.status_code < 300:
            raise ValueError(f"下载失败：HTTP {resp.status_code}")
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with part.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if cancel and cancel.is_set():
                    raise InterruptedError("已取消下载")
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        os.replace(part, dest)
        return dest
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        resp.close()


# 匹配英文代码时允许紧邻数字、中文及分隔符。
ALIASES = {
    "HK": "香港|Hong ?Kong|HKG", "JP": "日本|东京|大阪|Japan|Tokyo|Osaka|NRT|KIX",
    "US": "美国|洛杉矶|圣何塞|USA|America|United States|Los ?Angeles|San ?Jose|LAX|SJC|纽约|西雅图|硅谷|达拉斯|芝加哥|弗吉尼亚|New ?York|Seattle|Silicon ?Valley|Dallas|Chicago|Virginia|NYC|SEA|DFW|ORD",
    "SG": "新加坡|狮城|Singapore|SIN", "TW": "台湾|台灣|Taiwan|Taipei|TPE",
    "KR": "韩国|韓國|首尔|Korea|Seoul|ICN", "GB": "英国|英國|UK|Britain|London|LHR",
    "DE": "德国|德國|Germany|Frankfurt|FRA", "IN": "印度|India|Mumbai|BOM",
    "CA": "加拿大|Canada|Toronto|YYZ", "AU": "澳大利亚|澳洲|Australia|Sydney",
    "FR": "法国|France|Paris", "NL": "荷兰|Netherlands|Amsterdam",
    "RU": "俄罗斯|Russia|Moscow", "MO": "澳门|澳門|Macau", "MY": "马来西亚|Malaysia",
    "VN": "越南|Vietnam|Hanoi|Saigon|SGN", "TH": "泰国|曼谷|Thailand|Bangkok|BKK",
    "ID": "印尼|印度尼西亚|雅加达|Indonesia|Jakarta|CGK", "PH": "菲律宾|马尼拉|Philippines|Manila|MNL",
    "TR": "土耳其|伊斯坦布尔|Turkey|Türkiye|Istanbul|IST", "AR": "阿根廷|Argentina|Buenos ?Aires|EZE",
    "CH": "瑞士|苏黎世|Switzerland|Zurich|ZRH", "SE": "瑞典|斯德哥尔摩|Sweden|Stockholm|ARN",
    "IT": "意大利|米兰|Italy|Milan|MXP", "ES": "西班牙|马德里|Spain|Madrid|MAD",
    "BR": "巴西|圣保罗|Brazil|Sao ?Paulo|GRU", "PL": "波兰|华沙|Poland|Warsaw|WAW",
    "IE": "爱尔兰|都柏林|Ireland|Dublin|DUB", "MX": "墨西哥|Mexico|MEX",
    "AE": "阿联酋|迪拜|UAE|Dubai|DXB",
}
NAMES = {code: words.split("|")[0] for code, words in ALIASES.items()}


def flag_code(match):
    return "".join(chr(ord(char) - 0x1F1E6 + 65) for char in match)


@lru_cache(maxsize=8192)
def region(name):
    name = unicodedata.normalize("NFKC", name)
    flag = re.search("[🇦-🇿]{2}", name)
    if flag:
        code = flag_code(flag.group())
        return NAMES.get(code, code)
    if "印度尼西亚" in name:
        return NAMES["ID"]
    for code, words in ALIASES.items():
        for word in [code, *words.split("|")]:
            pattern = rf"(?<![a-z]){word}(?![a-z])" if word.isascii() else word
            if re.search(pattern, name, re.I):
                return NAMES[code]
    return "其他"


class ServiceProbe(NamedTuple):
    status: int
    delay: int
    headers: dict
    body: dict


class Controller:
    def __init__(self, settings):
        self.s = settings
        self.local = threading.local()

    def request(self, method, path, **kwargs):
        headers = {"Authorization": f"Bearer {self.s.secret}"} if self.s.secret else {}
        session = getattr(self.local, "session", None)
        if session is None:
            session = self.local.session = requests.Session()
            session.trust_env = False
        allow_error = kwargs.pop("allow_error", False)
        response = session.request(method, self.s.api.rstrip("/") + path,
                                   headers=headers, allow_redirects=False, **kwargs)
        if not allow_error and not 200 <= response.status_code < 300:
            raise ValueError(f"控制器返回 HTTP {response.status_code}")
        return response

    def proxies(self):
        return self.request("GET", "/proxies", timeout=5).json()["proxies"]

    def configs(self):
        data = self.request("GET", "/configs", timeout=5).json()
        if not isinstance(data, dict):
            raise ValueError("控制器返回的运行配置格式无效")
        return data

    def rules(self):
        rules = self.request("GET", "/rules", timeout=3).json()["rules"]
        if not isinstance(rules, list):
            raise ValueError("控制器返回的分流规则格式无效")
        return rules

    def fallback_target(self):
        """Read the first terminal MATCH rule used by the running profile."""
        try:
            rules = self.rules()
            return next((rule.get("proxy", "") for rule in rules
                         if rule.get("type", "").lower() == "match"), "")
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError):
            return ""

    def patch_configs(self, payload):
        if not isinstance(payload, dict) or not payload:
            raise ValueError("运行配置更新不能为空")
        self.request("PATCH", "/configs", json=payload, timeout=8)
        return self.configs()

    def set_mode(self, mode):
        if mode not in CORE_MODES:
            raise ValueError("FlClash 出站模式仅支持 rule、global 或 direct")
        data = self.patch_configs({"mode": mode})
        if data.get("mode") != mode:
            raise ValueError("FlClash 出站模式回读与目标不符")
        return data

    def set_tun(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("TUN 状态需为布尔值")
        data = self.patch_configs({"tun": {"enable": enabled}})
        actual = (data.get("tun") or {}).get("enable")
        if actual is not enabled:
            raise ValueError("TUN 状态回读与目标不符")
        return data

    def delay(self, name, *, url=None, timeout_ms=None, expected=None):
        result = self.delay_result(name, url=url, timeout_ms=timeout_ms, expected=expected)
        return result.delay if result.status == "success" else None

    def delay_result(self, name, *, url=None, timeout_ms=None, expected=None):
        timeout = max(3000, self.s.threshold) if timeout_ms is None else timeout_ms
        params = {"timeout": timeout, "url": url or self.s.url}
        if expected:
            params["expected"] = expected
        try:
            response = self.request("GET", "/proxies/" + quote(name, safe="") + "/delay",
                                    params=params,
                                    timeout=(3, timeout / 1000 + 1))
            value = response.json()["delay"]
            if type(value) is int and value > 0:
                return ProbeResult("success", value, "node", params["url"])
            return ProbeResult("failed", None, "node", params["url"])
        except requests.Timeout:
            return ProbeResult("timeout", None, "node", params["url"])
        except requests.RequestException:
            return ProbeResult("skipped", None, "node", params["url"])
        except (ValueError, KeyError, TypeError):
            return ProbeResult("failed", None, "node", params["url"])

    def group_delay(self, group, *, url=None, timeout_ms=15000, expected=None):
        params = {"timeout": timeout_ms, "url": url or self.s.url}
        if expected:
            params["expected"] = expected
        response = self.request(
            "GET", "/group/" + quote(group, safe="") + "/delay",
            params=params, timeout=(3, timeout_ms / 1000 + 1),
        )
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("invalid group delay response")
        return value

    def switch(self, name):
        self.request("PUT", "/proxies/" + quote(self.s.group, safe=""),
                     json={"name": name}, timeout=5)

    def service_probe(self, endpoint, url, timeout_ms=4000, expected="200-499"):
        started = time.monotonic()
        response = self.request(
            "GET", "/proxies/" + quote(endpoint, safe="") + "/delay",
            params={"url": url, "timeout": timeout_ms, "expected": expected},
            timeout=(3, timeout_ms / 1000 + 1), allow_error=True,
        )
        elapsed = max(1, round((time.monotonic() - started) * 1000))
        try:
            body = response.json()
        except ValueError:
            body = {}
        return ServiceProbe(response.status_code, elapsed, dict(response.headers), body)


class ProbeCoordinator:
    """Share identical in-flight and recent delay probes across managed groups."""

    def __init__(self, ttl=15):
        self.ttl = max(0, int(ttl))
        self.lock = threading.Lock()
        self.cache = {}
        self.inflight = {}

    def delay(self, api, name):
        key = (api.s.api, api.s.secret, api.s.url, api.s.threshold, name)
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(key)
            if cached and now - cached[0] <= self.ttl:
                return cached[1]
            pending = self.inflight.get(key)
            if pending is not None:
                owner = False
            else:
                pending = self.inflight[key] = {"event": threading.Event()}
                owner = True
        if not owner:
            event = pending["event"]
            event.wait()
            return pending["value"]
        try:
            value = api.delay(name)
            with self.lock:
                if value is not None:
                    self.cache[key] = (time.monotonic(), value)
            return value
        finally:
            with self.lock:
                pending["value"] = locals().get("value")
                self.inflight.pop(key, None)
            pending["event"].set()


def members(proxies, group):
    return [n for n in proxies.get(group, {}).get("all", [])
            if n in proxies and "all" not in proxies[n]
            and proxies[n].get("type", "").lower() not in
            {"direct", "reject", "rejectdrop", "pass", "compatible", "dns"}]


def effective_group_chain(proxies, group, max_depth=5):
    chain = []
    name = group
    while name and name not in chain and len(chain) < max_depth:
        chain.append(name)
        item = proxies.get(name) or {}
        if "all" not in item:
            break
        name = item.get("now") or ""
    return chain


MODES = ("阈值切换", "稳住 IP", "速度优先")


def active_mode(settings):
    return settings.group_modes.get(settings.group, MODES[0])


def candidate_regions(settings, current):
    if active_mode(settings) == "稳住 IP":
        if settings.regions:
            return (settings.regions[0],)
        country = region(current)
        return (country,) if country != "其他" else ()
    return settings.regions


def check(api, proxies, valid, progress, probe_all: bool = True, delay=None, *, allow_switch=True):
    s = api.s
    current = proxies[s.group]["now"]
    mode = active_mode(s)
    regions = candidate_regions(s, current)
    pool = [n for n in members(proxies, s.group) if region(n) in regions]
    probe_delay = delay or api.delay
    values = {current: probe_delay(current)}

    def healthy(n):
        value = values.get(n)
        return value is not None and (mode != "阈值切换" or value <= s.threshold)

    if healthy(current) and current in pool and not probe_all and mode != "速度优先":
        return CheckResult(current, values, None)

    if not healthy(current) and valid():
        progress("当前节点复测中")
        values[current] = probe_delay(current)

    def probe(node):
        return probe_delay(node) if valid() else None

    others = [n for n in pool if n != current]
    with ThreadPoolExecutor(max_workers=10) as executor:
        values.update(zip(others, executor.map(probe, others)))
    choices = sorted((n for n in pool if healthy(n)), key=lambda n: (values[n], n != current))
    if not choices or choices[0] == current or s.paused or not allow_switch or not valid():
        return CheckResult(current, values, None)
    target = choices[0]
    if not healthy(current):
        reason = "当前节点连续两次超时或超过阈值" if mode == "阈值切换" else "当前节点连续两次测速失败"
    elif mode == "速度优先":
        improvement = values[current] - values[target]
        if improvement <= 0 or improvement < s.speed_delta:
            return CheckResult(current, values, None)
        reason = f"延迟降低 {improvement} ms（差值阈值 {s.speed_delta} ms）"
    elif mode in ("阈值切换", "稳住 IP") and current not in pool:
        reason = "当前节点不在候选地区内"
    else:
        return CheckResult(current, values, None)

    live = api.proxies()
    live_group = live.get(s.group, {})
    actual = live_group.get("now", "")
    if (live_group.get("type", "").lower() != "selector" or actual != current
            or target not in members(live, s.group) or not valid()):
        return CheckResult(actual, values, None)
    progress("正在切换")
    if not valid():
        return CheckResult(current, values, None)
    api.switch(target)
    try:
        actual = api.proxies()[s.group]["now"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise SwitchVerificationError("切换请求已提交，等待控制器回读", current, values) from None
    if actual != target:
        raise SwitchVerificationError("切换后策略组回读与目标不符", actual, values)
    info = SwitchInfo(current, target, values[current], values[target], f"{mode} · {reason}")
    return CheckResult(target, values, info)


def check_groups(settings, groups, proxies, valid, progress, probe_all=True,
                 coordinator=None, max_workers=4, *, allow_switch=True):
    """Probe and switch independently managed groups without sharing failures."""
    coordinator = coordinator or ProbeCoordinator()
    unique = tuple(dict.fromkeys(group for group in groups if group in proxies))

    def work(group):
        try:
            api = Controller(settings_for_group(settings, group))
            item = proxies[group]
            if item.get("type", "").lower() != "selector":
                current = item.get("now") or ""
                values = {group: coordinator.delay(api, group)} if valid() else {}
                return GroupCheckResult(group, current, values, None, "")
            result = check(
                api, proxies, valid,
                lambda message, g=group: progress(f"{g} · {message}"),
                probe_all=probe_all,
                delay=lambda node, api=api: coordinator.delay(api, node),
                allow_switch=allow_switch,
            )
            return GroupCheckResult(group, result.current, result.values, result.switch, "")
        except SwitchVerificationError as exc:
            return GroupCheckResult(group, exc.current, exc.values, None, str(exc))
        except Exception as exc:
            return GroupCheckResult(group, "", {}, None, str(exc))

    if not unique:
        return {}
    with ThreadPoolExecutor(max_workers=min(max(1, max_workers), len(unique))) as executor:
        results = list(executor.map(work, unique))
    return {result.group: result for result in results}


def merge_group_currents(proxies, results):
    """Overlay confirmed group selections on a possibly stale proxies snapshot."""
    merged = dict(proxies)
    for group, result in results.items():
        if result.error or not result.current or group not in merged:
            continue
        item = dict(merged[group])
        item["now"] = result.current
        merged[group] = item
    return merged


def reconcile_group_snapshot(proxies, results, reread):
    """Prefer a post-switch snapshot; fall back to confirmed selections if it fails."""
    try:
        latest = reread()
    except Exception:
        return merge_group_currents(proxies, results), "策略组快照回读失败，卡片暂用切换结果"
    if not isinstance(latest, dict):
        return merge_group_currents(proxies, results), "策略组快照格式无效，卡片暂用切换结果"
    return latest, ""


def confirm_manual_selection(api, group, target, previous, retry_wait=time.sleep):
    """Read back the selection after one write. Never repeat the write."""
    latest = previous
    for attempt in range(3):
        if attempt:
            retry_wait(0.15)
        try:
            latest = api.proxies()
        except (requests.RequestException, OSError, ValueError, KeyError, TypeError):
            continue
        if latest.get(group, {}).get("now") == target:
            return latest, True
    return latest, False


def reconcile_group_measurements(proxies, previous, updates):
    """Associate measurements with their strategy group and use live selection for display."""
    resolved = {}
    for group, result in {**previous, **updates}.items():
        if group not in proxies:
            continue
        item = proxies[group]
        current = item.get("now", "") or (group if group == "DIRECT" else "")
        if item.get("type", "").lower() in AUTO_GROUP_TYPES and result.current != current:
            continue
        available = set(item.get("all", ())) | {current, group}
        values = {name: delay for name, delay in result.values.items() if name in available}
        resolved[group] = result._replace(current=current, values=values)
    return resolved


def probe_domains(api, domains, timeout_ms=4000):
    """Test provider roots using the controller's actual DIRECT outbound."""
    unique = tuple(dict.fromkeys(str(domain).strip() for domain in domains if str(domain).strip()))
    if not unique:
        return {}

    def probe(domain):
        delay = api.delay("DIRECT", url=f"https://{domain}/", timeout_ms=timeout_ms, expected="200-499")
        return domain, delay is not None, f"{delay} ms" if delay is not None else "未获得预期响应"

    with ThreadPoolExecutor(max_workers=min(4, len(unique))) as executor:
        return {domain: {"ok": ok, "detail": detail} for domain, ok, detail in executor.map(probe, unique)}


def quality_grade(score):
    if score >= 85:
        return "A", "优秀"
    if score >= 70:
        return "B", "良好"
    if score >= 55:
        return "C", "一般"
    return "D", "较差"


def quality_score(samples, threshold):
    """Score recent probe rounds without treating a single RTT as node quality."""
    values = list(samples)
    count = len(values)
    if count < 3:
        return {"score": None, "grade": "—", "label": "样本不足", "count": count}
    successful = [value for value in values if type(value) is int and value > 0]
    success_ratio = len(successful) / count
    if successful:
        mean = sum(successful) / len(successful)
        latency_ratio = max(0.0, min(1.0, 1 - mean / (max(1, threshold) * 2)))
        stability_ratio = 0.5 if len(successful) < 5 else (
            max(0.0, min(1.0, 1 - pstdev(successful) / mean)) if mean > 0 else 0.0
        )
    else:
        latency_ratio = stability_ratio = 0.0
    score = round(55 * success_ratio + 30 * latency_ratio + 15 * stability_ratio)
    grade, label = quality_grade(score)
    return {"score": score, "grade": grade, "label": label, "count": count}

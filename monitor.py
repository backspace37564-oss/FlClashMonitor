from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
from typing import NamedTuple
import threading
import re
import time
import unicodedata
from urllib.parse import quote, urljoin, urlsplit

import requests
import source_priority
from standalone import pair_policy, probe_copies
from file_ops import replace_staged
from github_cli import query_account
from quality import ProbeResult, grade_for_score, node_fingerprint, quality_score as robust_quality_score
from tun_policy import StrictChange, StrictRoute, compatible_shape, strict_change, strict_route_state
from update_guard import (MAX_UPDATE_BYTES, normalize_digest, release_kind, release_page_assets, releases_page,
                          validate_download_url, validate_release_asset, verify_file_digest)


APP_VERSION = "5.1.1"
DEFAULT_UPDATE_REPO = "backspace37564-oss/FlClashMonitor"
CORE_MODES = ("rule", "global", "direct")
CORE_MODE_LABELS = {"rule": "规则", "global": "全局", "direct": "直连"}
ROUTE_ORDER = ("google", "codex", "claude", "muse", "domestic", "other")
RELIABILITY_ROUTES = ("claude", "muse")
COOLDOWN_KINDS = ("rate_limit", "spend_cap", "transient")
COOLDOWN_KIND_LABELS = {
    "rate_limit": "限流",
    "spend_cap": "支出上限",
    "transient": "服务异常",
}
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
UNSAFE_SNAPSHOT_TEXT = re.compile(r"[\x00-\x1f\ud800-\udfff]")
NON_NODE_TYPES = frozenset({
    "direct", "reject", "rejectdrop", "reject-drop", "pass", "passrule", "pass-rule", "compatible",
    "dns", "rematch", "selector", "relay", *AUTO_GROUP_TYPES,
})
# Older subscriptions may still use either of the other China endpoints.
# Never redirect international .io traffic.
MINIMAX_API = "api.minimax.cn"
MINIMAX_HOSTS = {
    "minimax.chat": "api.minimax.chat", "minimaxi.com": "api.minimaxi.com",
    "minimax.cn": MINIMAX_API, MINIMAX_API: MINIMAX_API,
    "api.minimax.chat": "api.minimax.chat", "api.minimaxi.com": "api.minimaxi.com",
}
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
    MINIMAX_API,
    "stepfun.com",
    "xf-yun.com",
    "siliconflow.cn",
    "baichuan-ai.com",
    "lingyiwanwu.com",
    "sensenova.cn",
    "modelbest.cn",
    "infini-ai.com",
)
# Keep the v2 migration closed. Existing users explicitly opt in to the
# new API rule. Bumping this marker would refill manually pruned lists.
DOMESTIC_DEFAULTS_VERSION = 2
LEGACY_DEFAULT_DOMESTIC_DOMAINS = ("deepseek.com", "kimi.com", "moonshot.cn", "bigmodel.cn")
DOMESTIC_HEALTH_DOMAINS = (
    "deepseek.com", "kimi.com", "moonshot.cn", "bigmodel.cn", "zhipuai.cn", "chatglm.cn",
    "dashscope.aliyuncs.com", "doubao.com", "ark.cn-beijing.volces.com",
    "minimax.chat", "minimaxi.com", MINIMAX_API, "stepfun.com", "xf-yun.com",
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
    ("minimax", "MiniMax", tuple(MINIMAX_HOSTS)),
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
    use_github_cli: bool = False
    theme: str = "dark"
    theme_mode: str = "system"
    view_mode: str = "cards"
    hide_timeout: bool = False
    reduce_motion: bool = False
    route_bindings: dict = field(default_factory=lambda: dict(DEFAULT_ROUTE_BINDINGS))
    group_policies: dict = field(default_factory=dict)
    domestic_domains: tuple = DEFAULT_DOMESTIC_DOMAINS
    domestic_probe_domains: tuple = DOMESTIC_HEALTH_DOMAINS
    domestic_timeout_ms: int = 4000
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

    @property
    def known_bindings(self):
        # Preserve extension slots on disk, but never use their opaque values
        # as live group names, including after a downgrade.
        return {slot: self.route_bindings[slot] for slot in ROUTE_ORDER if slot in self.route_bindings}


def route_domain_conflicts(settings):
    """A suffix in two independently routed groups cannot satisfy both policies."""
    owners = {}
    conflicts = {}
    for slot, domains in (
        ("google", ("google.com", "googleapis.com", "googleusercontent.com", "gstatic.com")),
        ("codex", settings.codex_domains), ("claude", settings.claude_domains),
        ("muse", settings.muse_domains), ("domestic", settings.domestic_domains),
    ):
        for domain in domains:
            owners.setdefault(domain.lower().rstrip("."), set()).add(slot)
    for host, slots in owners.items():
        suffix = host
        while "." in suffix:
            involved = slots | owners.get(suffix, set())
            if len(involved) > 1:
                names = "、".join(ROUTE_SPECS[k]["title"] for k in ROUTE_ORDER if k in involved)
                detail = f"{host} 同时匹配{names}，请删除重复或相互包含的域名。"
                for key in involved:
                    conflicts.setdefault(key, detail)
            suffix = suffix.partition(".")[2]
    return conflicts


def validate_route_domains(settings):
    conflicts = route_domain_conflicts(settings)
    if conflicts:
        raise ValueError(next(iter(conflicts.values())))
    return settings


SPARK_API = "spark-api-open.xf-yun.com"


def domestic_probe_host(domain):
    if domain == "xf-yun.com":
        return SPARK_API
    return MINIMAX_HOSTS.get(domain, domain)


def domestic_probe_url(domain):
    host = domestic_probe_host(domain)
    if host == SPARK_API:
        # A health-check HEAD has no prompt, API key or billable generation.
        return f"https://{host}/v1/chat/completions"
    path = "/v1/models" if domain in MINIMAX_HOSTS else "/"
    return f"https://{host}{path}"


def minimax_rule_missing(settings):
    domains = set(settings.domestic_domains)
    return (bool(domains.intersection(MINIMAX_HOSTS))
            and not any(MINIMAX_API == d or MINIMAX_API.endswith("." + d) for d in domains)
            and not {MINIMAX_API, "minimax.cn"}.intersection(settings.domestic_domain_exclusions))


def with_minimax_rule(settings):
    """Candidate settings only. Preserve every selection and unrelated rule."""
    if not minimax_rule_missing(settings):
        raise ValueError("未发现可补齐的 MiniMax 国内接口，已保留当前域名选择。")
    candidate = replace(settings, domestic_domains=(*settings.domestic_domains, MINIMAX_API))
    return validate_route_domains(candidate)


def domestic_probe_targets(settings):
    if "domestic" in route_domain_conflicts(settings):
        return ()
    enabled = set(settings.domestic_domains)
    return tuple(d for d in settings.domestic_probe_domains if d in enabled)


def _valid_regions(values):
    return isinstance(values, (list, tuple)) and all(
        isinstance(name, str) and name.strip() and not any(c in name for c in "\0\r\n")
        for name in values)


def _validate_policy_fields(group, policy):
    if (not isinstance(group, str) or not group.strip()
            or any(c in group for c in "\0\r\n") or not isinstance(policy, dict)):
        raise ValueError("策略组托管项需为具名 JSON 对象")
    for key in ("monitor_enabled", "auto_switch_enabled", "awaiting_initial_regions"):
        if key in policy and type(policy[key]) is not bool:
            raise ValueError("定时测速和本组自动切换开关需为布尔值")
    for key, low, high, label in (("interval", 1, 86400, "巡检间隔"),
                                  ("threshold", 1, 120000, "超时阈值"),
                                  ("speed_delta", 0, 5000, "最小延迟降幅")):
        if key not in policy:
            continue
        value = policy[key]
        if isinstance(value, str) and value.strip().isdecimal():
            value = int(value.strip())
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"「{group}」的{label}应为 {low}–{high} 的整数")
    regions = policy.get("regions", ())
    if not _valid_regions(regions) or not _valid_regions(policy.get("previous_multi_regions", ())):
        raise ValueError(f"「{group}」的候选地区需为非空文本组成的列表")
    if not isinstance(policy.get("pinned_node", ""), str):
        raise ValueError(f"「{group}」的锁定节点需为文本")
    if pair_policy.FIELD in policy:
        ref = policy[pair_policy.FIELD]
        if type(ref) is not str or not re.fullmatch("[a-f0-9]{64}", ref):
            raise ValueError(f"「{group}」的同机备用标记无效，请重新核对主备。")
    if not isinstance(policy.get("probe_url", ""), str):
        raise ValueError("策略组测速地址格式错误")
    if source_priority.FIELD in policy:
        source_priority.validate_order(policy[source_priority.FIELD])
    if source_priority.FOLDS in policy:
        source_priority.validate_folds(policy[source_priority.FOLDS])


def validated(s):
    for name in ("group", "secret"):
        if not isinstance(getattr(s, name), str):
            raise ValueError("策略组和控制器凭据需为字符串")
    if s.group and (not s.group.strip() or any(c in s.group for c in "\0\r\n")):
        raise ValueError("策略组名称不能为空白或包含控制字符")
    for name in ("notify", "paused", "auto_check_update", "use_github_cli"):
        if type(getattr(s, name)) is not bool:
            raise ValueError(f"{name} 需为布尔值")
    if type(s.domestic_timeout_ms) is not int or s.domestic_timeout_ms not in (4000, 8000, 15000, 30000):
        raise ValueError("国产接口超时可选 4、8、15 或 30 秒")
    if not isinstance(s.group_modes, dict) or not isinstance(s.group_regions, dict):
        raise ValueError("策略组模式和地区配置需为 JSON 对象")
    if (not isinstance(s.regions, tuple) or not _valid_regions(s.regions)
            or not all(_valid_regions(v) for v in s.group_regions.values())):
        raise ValueError("候选地区需为文本列表")
    for url in (s.api, s.url):
        if not isinstance(url, str):
            raise ValueError("控制器地址和测速 URL 需为字符串")
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            raise ValueError("请输入完整的 HTTP 或 HTTPS 地址")
        if parsed.port == 0:
            raise ValueError("控制器和测速地址端口必须为 1–65535")
    for value, low, high, label in [(s.interval, 1, 86400, "巡检间隔（秒）"),
                                     (s.threshold, 1, 120000, "超时阈值（毫秒）"),
                                     (s.speed_delta, 0, 5000, "最小延迟降幅（毫秒）")]:
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{label}应为 {low}–{high} 的整数")
    if not isinstance(s.update_repo, str):
        raise ValueError("GitHub 仓库需为字符串")
    repo = s.update_repo.strip()
    if repo:
        releases_page(repo)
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
    used = set()
    for slot in ROUTE_ORDER:
        target = s.route_bindings.get(slot, "")
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f"路由 {slot} 必须绑定一个策略组或 DIRECT")
        if target != target.strip() or any(c in target for c in ",\r\n\0"):
            raise ValueError(f"{ROUTE_SPECS[slot]['title']} 的组名包含分流规则不支持的字符")
        if slot == "domestic" and target != "DIRECT":
            raise ValueError("国产模型必须绑定 DIRECT")
        if target == "DIRECT" and slot in ("domestic", "other"):
            continue
        if target.upper() in {"GLOBAL", "DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE"}:
            raise ValueError(f"{ROUTE_SPECS[slot]['title']} 需要独立策略组")
        if target in used:
            raise ValueError(f"「{target}」已绑定其他路由，请使用独立策略组")
        used.add(target)
    if type(s.domestic_defaults_version) is not int:
        raise ValueError("国产域名清单版本需为整数")
    for domains, label in ((s.domestic_domains, "国产域名"),
                           (s.domestic_probe_domains, "国产测速域名"),
                           (s.applied_domestic_domains, "上次应用的国产域名"),
                           (s.domestic_domain_exclusions, "国产域名排除项"),
                           (s.codex_domains, "Codex 域名"),
                           (s.claude_domains, "Claude 域名"),
                           (s.muse_domains, "Muse 域名")):
        if not isinstance(domains, tuple):
            raise ValueError(f"{label}配置需为列表")
        for domain in domains:
            if not isinstance(domain, str) or not re.fullmatch(
                    r"(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+", domain.strip()):
                raise ValueError(f"{label}中含无效域名：{domain}")
    if not isinstance(s.group_policies, dict):
        raise ValueError("策略组托管配置需为 JSON 对象")
    for group, policy in s.group_policies.items():
        _validate_policy_fields(group, policy)
        if "probe_url" in policy:
            url = policy["probe_url"]
            parsed = urlsplit(url)
            if (parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None):
                raise ValueError("请使用不含账号与密码的 HTTP 或 HTTPS 策略组测速地址")
            if parsed.port == 0:
                raise ValueError("策略组测速地址端口必须为 1–65535")
    if not isinstance(s.extra, dict):
        raise ValueError("扩展配置需为 JSON 对象")
    if not isinstance(s.route_cooldowns, dict):
        raise ValueError("路由冷却配置需为 JSON 对象")
    for key, value in s.route_cooldowns.items():
        if not isinstance(key, str):
            raise ValueError("路由冷却键需为字符串")
        if key.endswith(":kind"):
            route = key[:-5]
            if route not in s.route_cooldowns:
                raise ValueError("路由冷却原因缺少对应冷却时间")
            if not isinstance(value, str) or value not in COOLDOWN_KINDS:
                raise ValueError("路由冷却原因需为已知枚举")
        else:
            if (isinstance(value, bool) or type(value) not in (int, float)
                    or not math.isfinite(value) or value < 0):
                raise ValueError("路由冷却时间需为有限非负数")
    return s


def normalize_cooldowns(raw, now=None):
    """Keep only finite future cooldowns and their known reason labels."""
    if not isinstance(raw, dict):
        return {}
    now = time.time() if now is None else now
    kept = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key.endswith(":kind"):
            continue
        if (isinstance(value, bool) or type(value) not in (int, float)
                or not math.isfinite(value) or value < 0):
            continue
        if value > now:
            kept[key] = value
    for key, value in raw.items():
        if (isinstance(key, str) and key.endswith(":kind") and key[:-5] in kept
                and isinstance(value, str) and value in COOLDOWN_KINDS):
            kept[key] = value
    return kept


def load_settings(raw):
    if not isinstance(raw, dict):
        raise ValueError("配置需为 JSON 对象")
    names = {f.name for f in fields(Settings)}
    known = {name: raw[name] for name in names if name in raw}
    unknown = {key: value for key, value in raw.items() if key not in names}
    legacy_extra = raw.get("extra", {})
    if not isinstance(legacy_extra, dict):
        raise ValueError("扩展配置需为 JSON 对象")
    known["extra"] = {**legacy_extra, **unknown}
    # Only recover presentation preferences. Never activate an embedded API,
    # update repository, or automatic switching policy from extension data.
    for key in ("theme", "theme_mode", "view_mode", "reduce_motion", "hide_timeout"):
        if key not in known and key in legacy_extra:
            known[key] = legacy_extra[key]
    for key in ("route_bindings", "group_policies", "group_modes", "group_regions"):
        if key in known and not isinstance(known[key], dict):
            raise ValueError(f"{key} 需为 JSON 对象")
    if (not _valid_regions(known.get("regions", ()))
            or not all(_valid_regions(v) for v in known.get("group_regions", {}).values())):
        raise ValueError("候选地区需为非空文本组成的列表")
    known["regions"] = tuple(known.get("regions", ()))
    if type(known.get("probe_panel_expanded", False)) is not bool:
        known["probe_panel_expanded"] = False
    if (type(known.get("probe_panel_schema", 0)) is not int
            or known.get("probe_panel_schema", 0) < 1):
        known["probe_panel_expanded"] = False
    if type(known.get("probe_panel_schema")) is not int or known["probe_panel_schema"] < 1:
        known["probe_panel_schema"] = 1
    def domain_list(key, default=()):
        value = known.get(key, default)
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{key} 配置需为列表")
        if not all(isinstance(domain, str) for domain in value):
            raise ValueError(f"{key} 需为域名文本列表")
        return tuple(dict.fromkeys(
            domain.strip().lower() for domain in value if domain.strip()
        ))

    known["domestic_domains"] = domain_list("domestic_domains", DEFAULT_DOMESTIC_DOMAINS)
    known["domestic_probe_domains"] = domain_list("domestic_probe_domains", DOMESTIC_HEALTH_DOMAINS)
    known["applied_domestic_domains"] = domain_list("applied_domestic_domains")
    known["domestic_domain_exclusions"] = domain_list("domestic_domain_exclusions")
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
    known["domestic_defaults_version"] = max(version, DOMESTIC_DEFAULTS_VERSION)
    bindings = dict(DEFAULT_ROUTE_BINDINGS)
    bindings.update(known.get("route_bindings") or {})
    for slot, target in tuple(bindings.items()):
        if target == "GLOBAL" and slot in DEFAULT_ROUTE_BINDINGS:
            bindings[slot] = DEFAULT_ROUTE_BINDINGS.get(slot, target)
    known["route_bindings"] = bindings
    policies = {}
    for group, policy in known.get("group_policies", {}).items():
        _validate_policy_fields(group, policy)
        # A legacy file without an explicit switch flag cannot grant a new write.
        policy = {"auto_switch_enabled": False, **policy}
        policies[group] = normalize_group_policy(policy, {
            **known, "group": group,
            "regions": known["regions"] if group == known.get("group") else (),
        })
    # Selector identity is exact. Never migrate " A " into a different "A" policy.
    legacy_group = known.get("group", "")
    if not isinstance(legacy_group, str):
        raise ValueError("策略组名称需为字符串")
    if legacy_group and legacy_group not in policies:
        policies[legacy_group] = normalize_group_policy({}, {**known, "group": legacy_group})
    if legacy_group in policies:
        policy = policies[legacy_group]
        known["regions"] = tuple(policy["regions"])
        known["group_modes"] = {**known.get("group_modes", {}), legacy_group: policy["mode"]}
        known["group_regions"] = {**known.get("group_regions", {}), legacy_group: list(policy["regions"])}
    known["group_policies"] = policies
    known["route_cooldowns"] = normalize_cooldowns(known.get("route_cooldowns", {}))
    return validated(Settings(**known))


def normalize_group_policy(raw, inherited=None):
    """Normalize one independently managed group without sharing nested state."""
    inherited = inherited or {}
    raw = raw if isinstance(raw, dict) else {}
    group = str(inherited.get("group") or raw.get("group") or "")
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
    except (TypeError, ValueError, OverflowError):
        interval, threshold, speed_delta = 300 if reliability else 60, 1500, 80
    protected = group in PROTECTED_DEFAULT_GROUPS or group == bindings.get("other")
    monitor_enabled = bool(raw.get("monitor_enabled", group != bindings.get("muse") and not protected))
    # An empty, merely browsed selector is not an instruction to automate it.
    # Old in-memory callers can supply an unbound selection mode without flags.
    # Persisted policies always carry an explicit flag after load_settings.
    auto_default = ("mode" in raw and "monitor_enabled" not in raw and not protected
                    and not reliability and group not in bindings.values())
    route_slot = next((slot for slot in RELIABILITY_ROUTES if bindings.get(slot) == group), "")
    return {
        **raw,
        **({source_priority.FIELD: list(raw[source_priority.FIELD])} if source_priority.FIELD in raw else {}),
        **({source_priority.FOLDS: [list(pair) for pair in raw[source_priority.FOLDS]]}
           if source_priority.FOLDS in raw else {}),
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


def route_policy_support(proxies, slot, group):
    """Use the same monitoring and manual-selection capabilities on every page."""
    kind = str(proxies.get(group, {}).get("type", "")).lower()
    selector = kind == "selector" and group != "GLOBAL"
    monitor = selector or (slot == "other" and (kind in AUTO_GROUP_TYPES or kind == "direct"))
    return monitor, selector


def route_group_options(proxies, slot, *, settings=None, include_hidden=False):
    """Show bound routes first, then other groups and finally manual submenus."""
    selectable = ("selector", *AUTO_GROUP_TYPES) if slot == "other" else ("selector",)
    bindings = settings.known_bindings if settings is not None else DEFAULT_ROUTE_BINDINGS
    bound = dict.fromkeys(bindings[key] for key in ROUTE_ORDER if key in bindings and key != "domestic")
    children = set()
    if settings is not None:
        for parent in bound:
            children.update(nested_choices(proxies, parent, settings))
    visible = [
        name for name, item in proxies.items()
        if name not in ("GLOBAL", "DIRECT") and str(item.get("type", "")).lower() in selectable
        and (include_hidden or item.get("hidden") is not True or name in bindings.values())
    ]
    options = [name for name in bound if name in visible]
    # Keep the controller's order within each section.
    options.extend(name for name in visible if name not in bound and name not in children)
    options.extend(name for name in visible if name in children and name not in bound)
    if slot == "other":
        options.append("DIRECT")
    return tuple(options)


def group_policy(settings, group):
    raw = settings.group_policies.get(group, {})
    return normalize_group_policy(raw, {
        **settings.__dict__,
        "group": group,
        "regions": settings.regions if group == settings.group else (),
    })


def core_mode(runtime):
    return str(runtime.get("mode") or "").strip().lower()


def route_cooldown_remaining(settings, slot, now=None):
    value = settings.route_cooldowns.get(slot, 0)
    if (isinstance(value, bool) or type(value) not in (int, float)
            or not math.isfinite(value)):
        return 0.0
    now = time.time() if now is None else now
    return max(0.0, value - now)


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
        paused=settings.paused or bool(policy["pinned_node"]) or not policy["auto_switch_enabled"],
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
    from flclash_runtime import client_root
    appdata = os.environ.get("APPDATA", "")
    items = []
    clash = client_root()
    if clash:
        concord = os.path.lexists(clash / "accepted.json")
        if not concord:
            items.append(("FlClash 运行配置", clash / "config.yaml"))
        items.append(("FlClash 应用偏好", clash / "shared_preferences.json"))
        if not concord:
            items.append(("FlClash JSON 配置", clash / "config.json"))
    if appdata:
        base = Path(appdata)
        items.extend([
            ("Clash Verge 配置", base / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"),
            ("Mihomo Party 配置", base / "mihomo-party" / "work" / "config.yaml"),
        ])
    return items


def local_controller_port(api):
    """Only local endpoints may receive automatically discovered credentials."""
    try:
        parsed = urlsplit(api)
        if (parsed.scheme in ("http", "https") and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
                and parsed.username is None and parsed.password is None
                and parsed.path in ("", "/") and not parsed.query and not parsed.fragment):
            return parsed.port or 0
    except (TypeError, ValueError):
        pass
    return 0


def read_strict_route(controller, runtime):
    # Do not ask arbitrary remote peers for additional metadata. The normal
    # refresh and self-check can still show explicit values on unknown cores.
    api = getattr(getattr(controller, "s", None), "api", None)
    version = None
    local = bool(isinstance(api, str) and local_controller_port(api))
    if local and compatible_shape(runtime):
        try:
            version = controller.request("GET", "/version", timeout=1.5).json()
        except (OSError, ValueError, AttributeError, TypeError, requests.RequestException):
            pass
    return strict_route_state(runtime, version, local=local)


def discover_controller(candidates=None):
    found_label = ""
    for label, path, host in _discovery_files(candidates):
        if not found_label:
            found_label = label
        try:
            if host:
                from flclash_setup import discovery_endpoints
                api, secret, _ = discovery_endpoints(path.parent, legacy=host == "legacy")
                return api, secret, label
            text = path.read_text(encoding="utf-8-sig", errors="replace")
            if path.suffix.lower() == ".json":
                api, secret = _extract_json_controller(json.loads(text))
            else:
                api, secret = parse_yaml_controller(text)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
        if local_controller_port(api):
            return api, secret, label
    if found_label:
        raise ValueError(f"已检测到 {found_label}，但没有可用的本机控制器。请在 FlClash 核对监听地址和端口")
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


@dataclass(frozen=True)
class PendingSelection:
    """A submitted selection is not a successful switch until the same member is observed."""
    switch: SwitchInfo
    identity: dict = field(repr=False)

    def confirmed(self, proxies, group):
        return _selection_confirmed(proxies, group, self.switch.new, self.identity)


class SwitchVerificationError(ValueError):
    def __init__(self, message, current, values, pending=None):
        super().__init__(message)
        self.current = current
        self.values = values
        self.pending = pending


class GroupCheckResult(NamedTuple):
    group: str
    current: str
    values: dict
    switch: SwitchInfo | None
    error: str
    retry_after: int = 0
    pending: PendingSelection | None = None
    # Do not infer a retry from localized messages. A changed snapshot is
    # neither a negative node sample nor an authorization to switch.
    issue: str = ""


class UpdateInfo(NamedTuple):
    version: str
    tag: str
    notes: str
    asset_name: str
    download_url: str
    html_url: str
    is_installer: bool
    digest: str = ""
    size: int = 0


def parse_version(tag):
    text = str(tag or "").strip().lstrip("vV")
    nums = [int(part) for part in re.findall(r"\d+", text)]
    return tuple(nums) if nums else (0,)


def is_newer_version(latest, current=APP_VERSION):
    a, b = parse_version(latest), parse_version(current)
    size = max(len(a), len(b))
    return a + (0,) * (size - len(a)) > b + (0,) * (size - len(b))


def _discovery_files(candidates):
    """Treat a split FlClash store as one candidate, including when its two ports disagree."""
    seen = set()
    for label, path in default_controller_candidates() if candidates is None else candidates:
        path = Path(path)
        if not path.is_file():
            continue
        root, host = path.parent, None
        if path.name.lower() in ("shared_preferences.json", "config.yaml", "config.json", "accepted.json"):
            if root in seen:
                continue
            if os.path.lexists(root / "accepted.json"):
                host = "accepted"
            elif (root / "config.yaml").is_file() and (root / "shared_preferences.json").is_file():
                host = "legacy"
            if host:
                # Never retry with the preferences alone after a failed runtime check.
                seen.add(root)
        yield label, path, host


def local_proxy_urls(candidates=None):
    ports = []
    for _, path, host in _discovery_files(candidates):
        try:
            if host:
                from flclash_setup import discovery_endpoints
                _, _, confirmed = discovery_endpoints(path.parent, legacy=host == "legacy")
                ports.extend(confirmed)
                continue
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
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            continue
    return tuple(f"http://127.0.0.1:{port}" for port in dict.fromkeys(ports)
                 if port not in {17890, 17891, 17892, 17893})


def read_windows_proxy_state():
    """Return the Windows per-user system proxy state without changing it."""
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            def get(name, default):
                try:
                    return winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    return default
            enabled = int(get("ProxyEnable", 0)) != 0
            server = str(get("ProxyServer", ""))
            pac = bool(str(get("AutoConfigURL", "")).strip())
            auto = bool(get("AutoDetect", 0))
        return {"enabled": enabled, "server": server, "pac": pac, "auto": auto}
    except (OSError, ValueError, TypeError):
        return {"enabled": None, "server": ""}


def _github_proxies(url):
    # Never retry a chosen proxy via an AI-only port or a direct connection.
    selected = requests.utils.select_proxy(url, requests.utils.get_environ_proxies(url))
    return (selected,) if selected else tuple(local_proxy_urls()) or (None,)


def github_account(repo=None, timeout=10):
    url = "https://api.github.com/" + (f"repos/{repo}/releases/latest" if repo is not None else "rate_limit")
    return query_account(repo, proxy=_github_proxies(url)[0], timeout=timeout)


def _github_get(url, *, headers=None, timeout=10, stream=False, allow_redirects=True):
    req_headers = {"User-Agent": f"FlClashMonitor/{APP_VERSION}", **(headers or {})}
    last_err = None
    for proxy in _github_proxies(url):
        proxies = {"http": proxy, "https": proxy} if proxy else None
        with requests.Session() as session:
            session.trust_env = False
            try:
                return session.get(url, headers=req_headers, proxies=proxies,
                                   timeout=timeout, stream=stream,
                                   allow_redirects=allow_redirects)
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_err = exc
    raise last_err


_GITHUB_API_RETRY_AT = 0.0


def _remember_github_limit(response):
    """The public REST limit is shared by the current egress. Never switch routes."""
    global _GITHUB_API_RETRY_AT
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return
    headers = {str(k).lower(): v for k, v in headers.items()}
    exhausted = str(headers.get("x-ratelimit-remaining")) == "0"
    delay = retry_after_seconds(headers) if response.status_code in (403, 429) else 0
    if exhausted:
        try:
            delay = max(delay, int(headers["x-ratelimit-reset"]) - time.time() + 1)
        except (KeyError, ValueError, TypeError, OverflowError):
            pass
    if delay or exhausted or response.status_code == 429:
        _GITHUB_API_RETRY_AT = time.monotonic() + min(86400, delay or 60)


def _latest_web_tag(repo, timeout, *, refresh=False):
    # Read the single GitHub redirect, not the release notes or arbitrary links.
    url = f"{releases_page(repo)}/latest"
    # The startup redirect may still be cached when the user checks after a release.
    # Refresh its cache key at most once a minute without retrying the REST API.
    if refresh:
        url += f"?check={int(time.time() // 60)}"
    resp = _github_get(url, timeout=timeout, allow_redirects=False)
    if resp.status_code in (301, 302, 303, 307, 308):
        location = resp.headers.get("Location") or ""
        if not location.startswith(("/", "https://github.com/")):
            raise ValueError("GitHub 发布页跳转地址无效。")
        target = urljoin(url, location)
    elif resp.status_code == 200:
        target = resp.url
    else:
        raise ValueError(f"GitHub 发布页返回 HTTP {resp.status_code}，请核对仓库或稍后再试。")
    match = re.fullmatch(re.escape(f"{releases_page(repo)}/tag/") + r"([vV]?[0-9]+(?:\.[0-9]+){1,3})",
                         target, flags=re.I | re.ASCII)
    if not match:
        raise ValueError("未能核对 GitHub 发布页的仓库和正式版本号，请稍后重试。")
    return match[1]


def _web_release_assets(repo, tag, timeout):
    url = f"{releases_page(repo)}/expanded_assets/{tag}"
    resp = _github_get(url, timeout=timeout, allow_redirects=False)
    if resp.status_code != 200:
        raise ValueError(f"GitHub 发布文件列表返回 HTTP {resp.status_code}，请稍后重试。")
    return [
        {"name": name, "digest": digest,
         "browser_download_url": f"{releases_page(repo)}/download/{tag}/{name}"}
        for name, digest in release_page_assets(repo, tag, resp.text).items()
    ]


def _select_release_asset(repo, tag, assets, prefer_installer):
    candidates = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        try:
            validate_release_asset(repo, tag, name, asset.get("browser_download_url"))
            kind = release_kind(name, tag)
        except ValueError:
            continue
        if kind not in candidates or (asset.get("digest") and not candidates[kind].get("digest")):
            candidates[kind] = asset
    if prefer_installer is None:
        return candidates.get("installer") or candidates.get("portable")
    return candidates.get("installer" if prefer_installer else "portable")


def _release_info(repo, tag, assets, prefer_installer, notes="", *, supplement_timeout=None):
    asset = _select_release_asset(repo, tag, assets, prefer_installer) or {}
    name = str(asset.get("name") or "")
    digest = str(asset.get("digest") or "")
    if name and not digest and supplement_timeout is not None:
        # An older API response may omit the digest. Pin both the tag and the file.
        for other in _web_release_assets(repo, tag, supplement_timeout):
            if other["name"] == name:
                digest = other["digest"]
                break
    if digest:
        normalize_digest(digest)
    size = asset.get("size") or 0
    if type(size) is not int or not 0 <= size <= MAX_UPDATE_BYTES:
        raise ValueError("更新文件大小超出允许范围。")
    return UpdateInfo(
        version=tag.lstrip("vV"),
        tag=tag,
        notes=notes,
        asset_name=name,
        download_url=str(asset.get("browser_download_url") or ""),
        html_url=releases_page(repo),
        is_installer=bool(name and release_kind(name, tag) == "installer"),
        digest=digest,
        size=size,
    )


def _check_github_web_fallback(repo, current_version, timeout, *, prefer_installer=None, notice_only=False):
    tag = _latest_web_tag(repo, timeout, refresh=not notice_only)
    if not is_newer_version(tag, current_version):
        return None
    if notice_only:
        # Startup only updates the badge. Recheck the exact file on explicit confirmation.
        return UpdateInfo(tag.lstrip("vV"), tag, "", "", "", releases_page(repo), False)
    assets = _web_release_assets(repo, tag, timeout)
    return _release_info(repo, tag, assets, prefer_installer)


def _github_latest_metadata(repo, timeout):
    """Return None only when the caller should use the public release page."""
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        resp = _github_get(url, headers={"Accept": "application/vnd.github+json"},
                           timeout=timeout, allow_redirects=False)
    except (requests.ConnectionError, requests.Timeout):
        return None
    _remember_github_limit(resp)
    if resp.status_code in (403, 429) or resp.status_code >= 500:
        return None
    if resp.status_code != 200:
        raise ValueError(f"GitHub 返回 HTTP {resp.status_code}，请核对发布仓库。")
    data = resp.json()
    if not isinstance(data, dict) or not isinstance(data.get("assets", []), list):
        raise ValueError("GitHub 返回的版本信息格式错误。")
    return data


def check_github_update(repo=DEFAULT_UPDATE_REPO, current_version=APP_VERSION, timeout=10, *,
                        prefer_installer=None, notice_only=False, use_github_cli=False, account_callback=None):
    repo = (repo or "").strip()
    if not repo:
        raise ValueError("未配置 GitHub 仓库地址")
    releases_page(repo)
    try:
        data = None
        if not notice_only and use_github_cli:
            state, data = github_account(repo, timeout)
            if account_callback:
                account_callback(state)
        if data is None and not notice_only and time.monotonic() >= _GITHUB_API_RETRY_AT:
            data = _github_latest_metadata(repo, timeout)
        if data is None:
            return _check_github_web_fallback(repo, current_version, timeout, prefer_installer=prefer_installer,
                                              notice_only=notice_only)
        tag = str(data.get("tag_name") or "").strip()
        if not re.fullmatch(r"[vV]?[0-9]+(?:\.[0-9]+){1,3}", tag):
            raise ValueError("GitHub 未返回有效的正式版本号。")
        if not is_newer_version(tag, current_version):
            return None
        return _release_info(repo, tag, data.get("assets") or (), prefer_installer,
                             str(data.get("body") or "").strip(), supplement_timeout=timeout)
    except requests.RequestException:
        raise ValueError("当前网络路径无法获取 GitHub 更新信息，请检查连接后重试。") from None


def download_update(url, dest, progress=None, cancel=None, timeout=20, expected_digest="",
                    expected_size=0):
    if not expected_digest:
        raise ValueError("缺少 SHA256 校验值，已停止下载。")
    normalize_digest(expected_digest)
    if type(expected_size) is not int or not 0 <= expected_size <= MAX_UPDATE_BYTES:
        raise ValueError("更新文件大小超出允许范围。")
    current_url = validate_download_url(url)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    resp = None
    for _ in range(6):
        try:
            resp = _github_get(current_url, timeout=timeout, stream=True, allow_redirects=False)
        except (requests.ConnectionError, requests.Timeout):
            raise ValueError("无法连接 GitHub 下载服务器，可使用新版安装包离线覆盖升级。") from None
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("Location") or ""
            resp.close()
            resp = None
            current_url = validate_download_url(urljoin(current_url, location))
            continue
        break
    else:
        raise ValueError("更新重定向次数过多，已停止下载。")
    try:
        if not 200 <= resp.status_code < 300:
            raise ValueError(f"下载失败：HTTP {resp.status_code}")
        total = int(resp.headers.get("Content-Length") or 0)
        if total < 0 or total > MAX_UPDATE_BYTES:
            raise ValueError("更新文件大小超出允许范围。")
        if expected_size and total and expected_size != total:
            raise ValueError("下载长度与发布资产不一致，已停止下载。")
        done = 0
        with part.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if cancel and cancel.is_set():
                    raise InterruptedError("已取消下载")
                if not chunk:
                    continue
                done += len(chunk)
                if done > (expected_size or MAX_UPDATE_BYTES):
                    raise ValueError("更新文件大小超出允许范围，已停止下载。")
                fh.write(chunk)
                if progress:
                    progress(done, total)
        if not done or (total and done != total):
            raise ValueError("下载未完成，已停止安装。")
        verify_file_digest(part, expected_digest)
        if expected_size and done != expected_size:
            raise ValueError("更新文件大小与发布资产不一致，已停止安装。")
        replace_staged(part, dest)
        return dest
    except Exception:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if resp is not None:
            resp.close()


# 匹配英文代码时允许紧邻数字、中文及分隔符。
ALIASES = {
    "HK": "香港|Hong ?Kong|HKG", "JP": "日本|东京|東京|大阪|横滨|札幌|名古屋|福冈|Japan|Tokyo|Osaka|NRT|KIX",
    "US": r"美国|美國|洛杉矶|洛杉磯|圣何塞|USA|U\.S\.A\.?|U\.S\.|America|United ?States|Los ?Angeles|San ?Jose|LAX|SJC|纽约|西雅图|硅谷|达拉斯|芝加哥|弗吉尼亚|New ?York|Seattle|Silicon ?Valley|Dallas|Chicago|Virginia|俄勒冈|俄勒岡|俄勒崗|Oregon|波特兰|Portland|PDX|NYC|SEA|DFW|ORD",
    "SG": "新加坡|狮城|Singapore|SIN", "TW": "台湾|台灣|台北|臺北|高雄|Taiwan|Taipei|TPE",
    "KR": "韩国|韓國|首尔|首爾|Korea|Seoul|ICN", "GB": r"英国|英國|伦敦|倫敦|UK|U\.K\.|United ?Kingdom|Britain|London|LHR",
    "DE": "德国|德國|法兰克福|法蘭克福|慕尼黑|柏林|Germany|Frankfurt|FRA", "IN": "印度|India|Mumbai|BOM",
    "CA": "加拿大|多伦多|溫哥華|温哥华|Canada|Toronto|Vancouver|YYZ|YVR", "AU": "澳大利亚|澳洲|悉尼|墨尔本|Australia|Sydney|Melbourne",
    "FR": "法国|法國|巴黎|France|Paris", "NL": "荷兰|荷蘭|阿姆斯特丹|Netherlands|Amsterdam",
    "RU": "俄罗斯|莫斯科|Russia|Moscow", "MO": "澳门|澳門|Macau", "MY": "马来西亚|吉隆坡|Malaysia|Kuala ?Lumpur",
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


def measured_area(name, data):
    value = (data.get(name) or {}).get('_exit') if data else None
    # A failed scan is cached too. Only a fresh, positive result can overrule
    # the name. A JSON list supplied by a controller is never a local reading.
    if isinstance(value, tuple) and len(value) == 2:
        area, expires = value
        if (isinstance(area, str) and area not in ('', '未识别', '其他')
                and type(expires) in (int, float) and time.time() < expires < math.inf):
            return area
    return None


def _guessed_region(name, data):
    # Only the local snapshot reader produces this tuple. An arbitrary bracket
    # in a name or a JSON field from a controller is not an alias binding.
    original = (data.get(name) or {}).get('_region_name') if data else None
    if isinstance(original, tuple) and len(original) == 1:
        return name_region(original[0])
    return name_region(name)


def region(name, data=None):
    return measured_area(name,data) or _guessed_region(name, data)


def region_candidates(names, areas, data, *, preferred=None, best_only=False):
    """Rank eligible exits, keeping source order within each evidence level.

    Before probing, keep both levels. Pass only reachable names with best_only
    after probing so an unreachable measured exit cannot block a fallback.
    """
    allowed = set(areas)
    if not allowed:
        return ()
    measured, inferred = [], []
    for name in names:
        area = measured_area(name, data)
        if (area or _guessed_region(name, data)) in allowed:
            tier = measured if area else inferred
            if name == preferred:
                tier.insert(0, name)
            else:
                tier.append(name)
    if best_only:
        return tuple(measured or inferred)
    return tuple(measured + inferred)


def prefer_same_region(names, current, areas, data):
    """Narrow a healthy shortlist only when the old exit's selected region has a backup."""
    area = region(current, data)
    if area in areas:
        return [name for name in names if region(name, data) == area] or names
    return names


_REGION_QUERIES = {area: area for area in (*NAMES.values(), '中国大陆', '其他')}
_REGION_QUERIES.update({code.casefold(): area for code, area in NAMES.items()})
_REGION_QUERIES.update({'未识别': '其他', '美國': '美国', 'usa': '美国', 'u.s.': '美国',
                        'u.s.a.': '美国', 'united states': '美国', 'america': '美国',
                        '英國': '英国', 'uk': '英国', 'u.k.': '英国', 'united kingdom': '英国'})


@lru_cache(maxsize=256)
def region_query(query):
    """Normalize a whole region filter without interpreting a full node name."""
    query = query.strip().casefold()
    key = query.removeprefix('≈').strip()
    area = _REGION_QUERIES.get(key)
    if not area and re.fullmatch('[🇦-🇿]{2}', key):
        area = name_region(key).casefold()
    return '≈' + (area or key) if query.startswith('≈') else area


def match_node(name, query, data, source=''):
    """A country-only search must not bring back a node disproved by its exit."""
    wanted = region_query(query)
    if wanted and wanted.startswith('≈'):
        return region_label(name, data).casefold().startswith(wanted)
    area = region(name, data)
    if wanted:
        return area.casefold() == wanted
    return query.strip().casefold() in (name+' '+area+' '+source).casefold()


def region_details(name, data):
    """Use the same reading for list membership and its displayed label."""
    measured = measured_area(name, data)
    if measured:
        return measured, measured
    guessed = _guessed_region(name, data)
    return guessed, '未识别' if guessed == '其他' else '≈' + guessed


def region_label(name, data):
    return region_details(name, data)[1]


@lru_cache(maxsize=8192)
def name_region(name):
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
    source: str = "service"


def retry_after_seconds(headers):
    values = {str(k).lower(): v for k, v in (headers or {}).items()}
    for name in ("retry-after-ms", "retry-after"):
        if name not in values:
            continue
        value = values[name]
        try:
            try:
                seconds = float(value) / (1000 if name.endswith("-ms") else 1)
            except ValueError:
                if name.endswith("-ms"):
                    continue
                dt = parsedate_to_datetime(value)
                seconds = (dt - datetime.now(dt.tzinfo)).total_seconds()
            if math.isfinite(seconds):
                return min(86400, max(1, math.ceil(seconds)))
        except (TypeError, ValueError, OverflowError):
            continue
    return 0


class ProbeUnavailable(ValueError):
    """An inconclusive controller request must never trigger node failover."""
    issue = ""

    def __init__(self, message, retry_after=0, *, issue=None):
        super().__init__(message)
        self.retry_after = retry_after
        if issue is not None:
            self.issue = issue
        self.partial_results = {}


class ProbeScopeChanged(ProbeUnavailable):
    """The original source went away. No rate limit has been observed."""
    issue = "changed"


def runtime_node_identity(item):
    """In-process fencing only. A restarted provider can reuse a display name."""
    fingerprint = node_fingerprint(item)
    if item.get('id') is not None:
        fingerprint['id'] = item['id']
    if source_priority.LOCAL_ID in item:
        fingerprint[source_priority.LOCAL_ID] = item[source_priority.LOCAL_ID]
    return fingerprint


class ControllerHTTPError(ValueError):
    """Expose a status code without reflecting any response or authentication data."""

    def __init__(self, status_code, retry_after=0):
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(f"控制器返回 HTTP {status_code}")


def valid_snapshot_name(value):
    return isinstance(value, str) and bool(value.strip()) and not UNSAFE_SNAPSHOT_TEXT.search(value)


class _ProviderNode(dict):
    """A group member found only in /providers/proxies, never an inline proxy."""


def _provider_members(providers, missing):
    # A provider may contain nodes excluded by group filters. Never create new
    # membership, or guess which endpoint to probe for an ambiguous name.
    if not isinstance(providers, dict):
        return {}
    found = {}
    seen = set()
    for source, provider in providers.items():
        if (not isinstance(provider, dict) or provider.get("vehicleType") == "Compatible"
                or not isinstance(provider.get("proxies"), list)):
            continue
        for row in provider["proxies"]:
            if not isinstance(row, dict):
                continue
            name, kind = row.get("name"), row.get("type")
            if not valid_snapshot_name(name) or name not in missing:
                continue
            if name in seen:
                found.pop(name, None)
                continue
            seen.add(name)
            if (not valid_snapshot_name(source) or source in (".", "..") or name in (".", "..")
                    or "all" in row or not valid_snapshot_name(kind)
                    or row.get("provider-name") not in (None, "", source)
                    or kind.lower().replace("-", "") in NON_NODE_TYPES | {"smart"}):
                continue
            found[name] = _ProviderNode(row, **{"provider-name": source})
    return found


def bind_probe_snapshot(api, data):
    """Parallel checks create new controllers. Reuse this read, scoped to this batch."""
    if hasattr(api, "_probe_snapshot"):
        api._probe_snapshot = data


# Cooldowns survive short-lived controller objects, provider rows never do.
_provider_wait = {}
_provider_lock = threading.Lock()


def _provider_scope(settings):
    return settings.api.rstrip('/'), hashlib.sha256(settings.secret.encode('utf-8')).digest()


def _provider_backoff(settings, seconds=0):
    return controller_backoff(settings, 'provider', seconds)


def controller_backoff(settings, scope, seconds=0):
    key = (scope, *_provider_scope(settings))
    now = time.monotonic()
    with _provider_lock:
        for expired in [k for k,v in _provider_wait.items() if v <= now]:
            _provider_wait.pop(expired, None)
        if seconds:
            if len(_provider_wait) >= 64 and key not in _provider_wait:
                _provider_wait.pop(min(_provider_wait, key=_provider_wait.get))
            _provider_wait[key] = max(_provider_wait.get(key,0), now + seconds)
        return max(0, math.ceil(_provider_wait.get(key,0) - now))


class Controller:
    def __init__(self, settings):
        self.s = settings
        self.local = threading.local()
        self._probe_snapshot = {}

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
            retry = retry_after_seconds(getattr(response, 'headers', {})) if response.status_code == 429 else 0
            raise ControllerHTTPError(response.status_code, retry)
        return response

    def raw_proxies(self):
        try:
            payload = self.request("GET", "/proxies", timeout=5).json()
        except ControllerHTTPError as exc:
            if exc.status_code != 429:
                raise
            raise ProbeUnavailable('控制器暂时限流，已暂停读取节点。', exc.retry_after or 60) from exc
        data = payload.get("proxies") if isinstance(payload, dict) else None

        if not isinstance(data, dict) or any(
            not valid_snapshot_name(name) or not isinstance(item, dict) or not valid_snapshot_name(item.get("type"))
            or item.get("provider-name") not in (None, "") and not valid_snapshot_name(item["provider-name"])
            or "now" in item and item["now"] != "" and not valid_snapshot_name(item["now"])
            or "all" in item and (not isinstance(item["all"], list)
                                  or any(not valid_snapshot_name(node) for node in item["all"]))
            for name, item in data.items()
        ):
            raise ValueError("控制器返回的策略组格式无效")
        return data

    def provider_rows(self, timeout=3):
        wait = _provider_backoff(self.s)
        if wait:
            raise ProbeUnavailable('提供器正在等待重试。', wait)
        response = self.request("GET", "/providers/proxies", timeout=timeout, allow_error=True)
        if response.status_code in (404, 405, 429):
            seconds = retry_after_seconds(response.headers) if response.status_code == 429 else 30
            raise ProbeUnavailable('提供器暂不可用。', _provider_backoff(self.s, seconds or 30))
        if response.status_code != 200:
            raise ControllerHTTPError(response.status_code)
        usage = response.json()
        if not isinstance(usage, dict) or not isinstance(usage.get('providers'), dict):
            raise ValueError('提供器信息不完整。')
        return usage['providers']

    def _monitor_snapshot(self):
        wait = controller_backoff(self.s, 'snapshot')
        if wait:
            raise ProbeUnavailable(f'控制器限流，{wait} 秒后重新读取节点。', wait)
        try:
            return self.raw_proxies()
        except ProbeUnavailable as exc:
            if exc.retry_after:
                controller_backoff(self.s, 'snapshot', exc.retry_after)
            raise

    def proxies(self):
        data = self._monitor_snapshot()
        missing = {n for group in data.values() for n in group.get("all", ()) if n not in data}
        if missing:
            try:
                data.update(_provider_members(self.provider_rows(), missing))
            except (requests.RequestException, ValueError, TypeError):
                # Keep inline nodes available. Do not reuse stale provider rows.
                pass
        book = getattr(self,'area_book',None)
        if book:
            book.apply(self.s,data)
        bind_probe_snapshot(self, data)
        return data

    def _delay_path(self, name):
        item = self._probe_snapshot.get(name)
        if isinstance(item, _ProviderNode):
            source = quote(item["provider-name"], safe="")
            return "/providers/proxies/" + source + "/" + quote(name, safe="") + "/healthcheck"
        return "/proxies/" + quote(name, safe="") + "/delay"

    def configs(self):
        data = self.request("GET", "/configs", timeout=5).json()
        if not isinstance(data, dict):
            raise ValueError("控制器返回的运行配置格式无效")
        if "mode" in data:
            data["mode"] = core_mode(data)
        return data

    def rules(self):
        from app_routes import annotated_rules
        return annotated_rules(self, self.raw_rules())

    def rule_providers(self):
        data = self.request("GET", "/providers/rules", timeout=3).json()
        if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
            raise ValueError("无法读取应用规则集")
        return data["providers"]

    def refresh_rule_provider(self, name):
        if not local_controller_port(self.s.api) or not re.fullmatch(
                r"FMApp-[0-9a-f]{24}-(first|rest)-(google|codex|claude|muse|other|direct)", name):
            raise ValueError("只能刷新本机的应用规则集")
        response = self.request("PUT", "/providers/rules/" + name, timeout=4)
        if response.status_code != 204:
            raise ValueError("控制器未确认应用规则刷新")

    def raw_rules(self):
        payload = self.request("GET", "/rules", timeout=3).json()
        rules = payload.get("rules") if isinstance(payload, dict) else None
        if not isinstance(rules, list) or any(
            not isinstance(rule, dict) or not isinstance(rule.get("type"), str)
            or not isinstance(rule.get("payload", ""), str) or not isinstance(rule.get("proxy", ""), str)
            or not isinstance(rule.get("extra") or {}, dict) for rule in rules
        ):
            raise ValueError("控制器返回的分流规则格式无效")
        return rules

    def _connection_data(self):
        """Bounded local data for transient matching. Never save the response."""
        if not local_controller_port(self.s.api):
            return None
        started = time.monotonic()
        body = bytearray()
        with self.request("GET", "/connections", timeout=1.5, stream=True) as response:
            for chunk in response.iter_content(65536):
                if len(body) + len(chunk) > 2 * 1024 * 1024 or time.monotonic() - started > 2:
                    return None
                body.extend(chunk)
        payload = json.loads(body)
        # An idle Mihomo serializes its nil Go slice as JSON null. Keep a
        # truncated or non-controller reply distinct from a verified empty list.
        if (isinstance(payload, dict) and "connections" in payload and payload["connections"] is None
                and all(type(payload.get(k)) is int and payload[k] >= 0
                        for k in ("uploadTotal", "downloadTotal", "memory"))):
            payload["connections"] = []
        items = payload.get("connections") if isinstance(payload, dict) else None
        return payload if isinstance(items, list) and len(items) <= 4096 else None

    def connection_snapshot(self):
        data = self._connection_data()
        return data["connections"] if data is not None else None

    def connection_totals(self):
        """The home panel only receives three numbers. Never export connection details."""
        data = self._connection_data()
        if data is None:
            return None
        amounts = data.get("downloadTotal"), data.get("uploadTotal")
        if not all(type(n) is int and 0 <= n < 2**64 for n in amounts):
            return None
        return *amounts, len(data["connections"])

    def close_application_connection(self, connection_id):
        # Empty or malformed IDs must never reach the controller's bulk endpoint.
        if (not local_controller_port(self.s.api) or not self.s.secret
                or not isinstance(connection_id, str)
                or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
                                    connection_id)):
            raise ValueError("无法安全确认连接编号")
        response = self.request("DELETE", "/connections/" + connection_id, timeout=2)
        if response.status_code != 204:
            raise ValueError("未收到单条连接断开确认")

    def active_route_counts(self, targets):
        """Read one bounded local snapshot. Return only counts by public route slot."""
        if not targets or not local_controller_port(self.s.api):
            return {}
        items = self.connection_snapshot()
        if items is None:
            return {}
        bindings = self.s.route_bindings
        counts = {}
        for entry in items:
            if not isinstance(entry, dict):
                continue
            metadata, chain = entry.get("metadata"), entry.get("chains")
            host = metadata.get("host") if isinstance(metadata, dict) else None
            if (not isinstance(host, str) or not host or len(host) > 254 or not isinstance(chain, list)
                    or not chain or not all(isinstance(name, str) for name in chain)):
                continue
            host = host.lower().rstrip(".")
            matches = [key for key, suffixes in targets.items()
                       if any(host == d or host.endswith("." + d) for d in suffixes)]
            # A nested path or overlapping suffixes do not prove one specific route.
            paths = {slot for slot, name in bindings.items() if name in chain and name != "DIRECT"}
            if "DIRECT" in chain:
                paths.add("domestic")
            if len(matches) != 1 or len(paths) != 1:
                continue
            row = counts.setdefault(matches[0], {})
            path = paths.pop()
            row[path] = row.get(path, 0) + 1
        return counts

    def fallback_target(self):
        """Read the first terminal MATCH rule used by the running profile."""
        try:
            rules = self.rules()
            return next((rule.get("proxy", "") for rule in rules
                         if rule.get("type", "").lower() == "match"
                         and not (rule.get("extra") or {}).get("disabled")), "")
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
        if core_mode(data) != mode:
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

    def set_strict_route(self, enabled, expected, *, cancelled):
        """One explicitly confirmed, runtime-only edit. Never start a stopped TUN."""
        if (type(enabled) is not bool or not isinstance(expected, StrictRoute) or not expected.adjustable
                or expected.value is enabled or not local_controller_port(self.s.api)):
            raise ValueError("严格路由状态无法核实，未修改。请刷新状态后再试。")
        return self.apply_protection(strict_change(expected), cancelled=cancelled)

    def apply_protection(self, change, *, cancelled):
        """Re-read before the sole PATCH. Never retry or compensate an ambiguous write."""
        if not isinstance(change, StrictChange) or not local_controller_port(self.s.api):
            raise ValueError("仅允许对已核实的本机连接修改保护设置。")
        if cancelled():
            raise ValueError("操作已取消。")
        before = self.configs()
        if read_strict_route(self, before) != change.before or cancelled():
            raise ValueError("确认期间运行配置发生变化或操作已取消，未修改。请刷新后重试。")
        after = self.patch_configs(change.payload())
        status = read_strict_route(self, after)
        if not change.confirmed(status):
            if change.target.enabled and (not isinstance(after.get("tun"), dict)
                                          or after["tun"].get("enable") is not True):
                raise ValueError("未能确认 TUN 开启。请核对 FlClash 服务权限和虚拟网卡状态。")
            raise ValueError("未能确认保护设置与预期一致。请复查，不会自动重复修改。")
        return after, status

    def delay(self, name, *, url=None, timeout_ms=None, expected=None):
        result = self.delay_result(name, url=url, timeout_ms=timeout_ms, expected=expected)
        if result.status == "skipped":
            raise ProbeUnavailable("控制器测速未完成，本轮不切换节点", 15, issue="incomplete")
        return result.delay if result.status == "success" else None

    def delay_result(self, name, *, url=None, timeout_ms=None, expected=None):
        timeout = max(3000, self.s.threshold) if timeout_ms is None else timeout_ms
        params = {"timeout": timeout, "url": url or self.s.url}
        if expected:
            params["expected"] = expected
        try:
            response = self.request("GET", self._delay_path(name), params=params,
                                    timeout=(3, timeout / 1000 + 1), allow_error=True)
            if response.status_code in (503, 504):
                return ProbeResult("timeout" if response.status_code == 504 else "failed",
                                   None, "node", params["url"])
            if response.status_code == 404 and isinstance(self._probe_snapshot.get(name), _ProviderNode):
                raise ProbeScopeChanged("附加节点尚未在控制器就绪，已停止本轮测速。")
            if response.status_code in (401, 403, 429):
                retry = (retry_after_seconds(response.headers) or 60) if response.status_code == 429 else 60
                raise ProbeUnavailable(f"控制器测速返回 HTTP {response.status_code}，暂停测速，不切换节点", retry,
                                       issue="limited" if response.status_code == 429 else "auth")
            if response.status_code != 200:
                return ProbeResult("skipped", None, "node", params["url"])
            value = response.json()["delay"]
            if type(value) is int and value > 0:
                return ProbeResult("success", value, "node", params["url"])
            status = "failed" if type(value) is int and value == 0 else "skipped"
            return ProbeResult(status, None, "node", params["url"])
        except ProbeUnavailable:
            raise
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return ProbeResult("skipped", None, "node", params["url"])

    def group_delay(self, group, *, url=None, timeout_ms=15000, expected=None):
        params = {"timeout": timeout_ms, "url": url or self.s.url}
        if expected:
            params["expected"] = expected
        response = self.request(
            "GET", "/group/" + quote(group, safe="") + "/delay",
            params=params, timeout=(3, timeout_ms / 1000 + 1), allow_error=True,
        )
        if response.status_code in (401, 403, 429):
            raise ProbeUnavailable(f"控制器返回 HTTP {response.status_code}，已停止本轮批量测速。",
                                   retry_after_seconds(response.headers) or 60)
        if response.status_code != 200:
            raise ValueError("控制器未返回有效的整组延迟")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("invalid group delay response")
        return value

    def switch(self, name):
        self.request("PUT", "/proxies/" + quote(self.s.group, safe=""),
                     json={"name": name}, timeout=5)

    def service_probe(self, endpoint, url, timeout_ms=4000, expected="200-499"):
        # The controller returns {"delay": ...}, never the upstream HTTP response.
        response = self.request(
            "GET", self._delay_path(endpoint),
            params={"url": url, "timeout": timeout_ms, "expected": expected},
            timeout=(3, timeout_ms / 1000 + 1), allow_error=True,
        )
        try:
            body = response.json()
        except ValueError:
            body = {}
        delay = body.get("delay") if isinstance(body, dict) else None
        delay = delay if type(delay) is int and delay > 0 else 0
        return ServiceProbe(response.status_code, delay, dict(response.headers), {}, "controller")


class ProbeCoordinator:
    """Share identical in-flight and recent delay probes across managed groups."""

    def __init__(self, ttl=15):
        self.ttl = max(0, int(ttl))
        self.lock = threading.Lock()
        self.cache = {}
        self.inflight = {}

    def delay(self, api, name, *, fresh=False, identity=None, timeout_ms=None):
        key = (api.s.api, api.s.secret, api.s.url, api.s.threshold, name, identity, timeout_ms)
        now = time.monotonic()
        with self.lock:
            cached = self.cache.get(key)
            if not fresh and cached and now - cached[0] <= self.ttl:
                return cached[1]
            self.cache.pop(key, None)
            pending = self.inflight.get(key)
            if pending is not None:
                owner = False
            else:
                pending = self.inflight[key] = {"event": threading.Event()}
                owner = True
        if not owner:
            event = pending["event"]
            event.wait()
            if "error" in pending:
                raise pending["error"]
            # Share a simultaneous timeout, but never cache it for a later
            # independent attempt. check() owns the explicit confirmation probe.
            return pending["value"]
        try:
            value = api.delay(name, timeout_ms=timeout_ms) if timeout_ms is not None else api.delay(name)
            with self.lock:
                if value is not None:
                    self.cache[key] = (time.monotonic(), value)
            return value
        except Exception as exc:
            pending["error"] = exc
            raise
        finally:
            with self.lock:
                pending["value"] = locals().get("value")
                self.inflight.pop(key, None)
            pending["event"].set()


def _proxy_node(proxies, name):
    item = proxies.get(name)
    return (item is not None and "all" not in item
            and item.get("type", "").lower() not in NON_NODE_TYPES)


def direct_member(proxies, group, name):
    return _proxy_node(proxies, name) and name in proxies.get(group, {}).get("all", ())


def members(proxies, group):
    # Multiple providers may repeat a name. Each node has one row, probe and vote.
    return [n for n in dict.fromkeys(proxies.get(group, {}).get("all", ()))
            if _proxy_node(proxies, n)]


def _nested_leaf(data, node, reserved):
    """Only unambiguous proxies may be selected or measured through a submenu."""
    if not valid_snapshot_name(node) or node in reserved:
        return False
    target = data.get(node, {})
    kind = str(target.get("type") or "").lower().replace("-", "")
    return bool(kind and kind not in NON_NODE_TYPES and kind != "smart"
                and "all" not in target and not target.get("now"))


def nested_choices(data, group, settings):
    """Validate one level of manual submenus. A parent can select only a child label."""
    return _nested_choices(data, group, settings.known_bindings)


def _nested_choices(data, group, bindings):
    slots = [key for key, target in bindings.items() if target == group]
    if len(slots) != 1 or slots[0] not in ("google", "codex", "other") or group == "GLOBAL":
        return {}
    root = data.get(group, {})
    names = root.get("all")
    if (str(root.get("type", "")).lower() != "selector" or not isinstance(names, (tuple, list))
            or not names or any(not valid_snapshot_name(n) for n in names)
            or len(set(names)) != len(names) or root.get("now") not in names):
        return {}
    bound = set(bindings.values()) | {"GLOBAL", "DIRECT", "REJECT"}
    reserved = bound.union(names)
    valid = {}
    for child in names:
        row = data.get(child, {})
        options = row.get("all")
        if (child in bound or str(row.get("type", "")).lower() != "selector"
                or not isinstance(options, (list, tuple))):
            return {}
        node = row.get("now")
        if (not _nested_leaf(data, node, reserved) or options.count(node) != 1
                or any(not valid_snapshot_name(option) for option in options)):
            continue
        valid[child] = node
    return valid


def nested_members(data, branches, *, current="", reserved=()):
    """Preserve first occurrence order, preferring the active path for shared leaves."""
    owners = {}
    for child in branches:
        counts = Counter(data[child]["all"])
        for node, count in counts.items():
            if count == 1 and _nested_leaf(data, node, reserved) and (node not in owners or child == current):
                owners[node] = child
    return owners


def nested_leaf_owners(data, group, settings):
    """Map real leaves to validated child selectors, never to the parent itself."""
    branches = nested_choices(data, group, settings)
    if not branches:
        return {}
    reserved = set(settings.known_bindings.values()) | {"GLOBAL", "DIRECT", "REJECT"}
    return nested_members(data, branches, current=data[group]["now"], reserved=reserved)


def nested_node(data, group, settings):
    """Actual leaf of the currently selected manual submenu."""
    current = data.get(group, {}).get("now")
    if not isinstance(current, str) or "all" not in data.get(current, {}):
        return ""
    return nested_choices(data, group, settings).get(current, "")


def nested_stamp(data, group, child, settings):
    leaf = nested_choices(data, group, settings).get(child)
    if not leaf:
        return ()
    return (group, tuple(data[group]["all"]), child, tuple(data[child]["all"]),
            leaf, runtime_node_identity(data[leaf]))


def submenu_dependents(data, settings, child):
    """Return every other live route whose active path goes through this child."""
    affected = []
    for slot, other in settings.known_bindings.items():
        if not other or other == settings.group:
            continue
        if any(step[0] == child for step in _display_route(data, other)):
            affected.append((slot, other))
    return tuple(affected)


def _protected_submenus(data, settings, *, automatic=True):
    protected = {}
    for slot, other in settings.known_bindings.items():
        if not other or other == settings.group:
            continue
        policy = group_policy(settings, other)
        if policy["pinned_node"]:
            reason = "另一路已锁定此子组的节点，未更改选点。"
        elif route_cooldown_remaining(settings, slot):
            reason = "共用此子组的另一路正在冷却，未更改选点。"
        elif automatic and (not policy["monitor_enabled"] or not policy["auto_switch_enabled"]):
            reason = f"共用此子组的「{other}」已暂停监控或自动换点，未更改选点。"
        else:
            continue
        route = _display_route(data, other)
        # Generic controllers retain only the explicit direct lock/cooldown
        # of a configured peer. They never inherit managed pause dependencies.
        for name, *_ in (route if automatic else route[1:2]):
            if "all" in data.get(name, {}):
                protected[name] = reason
    return protected


def switch_nested_leaf(api, live, child, node, *, valid=None, write_valid=None, controller=None,
                       automatic=False, managed=True, confirmed_routes=None):
    """Select a validated child leaf under the caller's write lock. Return (snapshot, confirmed)."""
    settings = api.s
    group = settings.group
    if nested_leaf_owners(live, group, settings).get(node) != child:
        raise ProbeUnavailable("子组或候选节点已变化，请重新选择。")
    parent = live[group]["now"]
    active = nested_stamp(live, group, parent, settings)
    stamp = (group, tuple(live[group]["all"]), child, tuple(live[child]["all"]),
             node, runtime_node_identity(live[node]))

    def authorized():
        if valid is not None and not valid():
            return False
        if write_valid is not None and not write_valid():
            raise ProbeUnavailable("设置已变化或暂不可读，已停止切换。")
        return valid is None or valid()

    if live[child]["now"] != node:
        if managed or automatic:
            reason = _protected_submenus(live, settings, automatic=automatic and managed).get(child)
            if reason:
                raise ProbeUnavailable(reason)
            if confirmed_routes is not None and submenu_dependents(live, settings, child) != confirmed_routes:
                raise ProbeUnavailable("共用子组的路线已变化，请重新确认。")
        if not authorized():
            return live, False
        child_api = (controller or Controller)(replace(settings, group=child))
        try:
            child_api.switch(node)
        except Exception:
            # A lost PUT response is uncertain. Only a fresh GET can authorize
            # continuing to the parent, and the same write is never repeated.
            pass
        # A rejected child write must never activate its previous, unrelated exit.
        live, ok = confirm_manual_selection(api, child, node, live, valid=valid)
        if (not ok or live.get(group, {}).get("now") != parent
                or nested_stamp(live, group, child, settings) != stamp
                or (parent != child and nested_stamp(live, group, parent, settings) != active)):
            return live, False
        if parent == child:
            return live, True
    if parent != child:
        if not authorized():
            return live, False
        try:
            api.switch(child)
        except Exception:
            pass  # The parent may already have committed the request.
    return confirm_manual_selection(api, group, child, live, valid=valid, submenu=stamp)


def measurement_members(data, group, settings):
    """Check only the current path in a menu, never hidden standby connections."""
    active = nested_node(data, group, settings)
    if active:
        return [active]
    nodes = members(data, group)
    if tag := settings.group_policies.get(group, {}).get(pair_policy.FIELD):
        current = data.get(group, {}).get('now')
        allowed = pair_policy.observed(data, current, tag)
        return [n for n in nodes if n in allowed]
    return nodes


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


# Settings use stable identifiers even if the display wording changes.
MODES = ("阈值切换", "稳住 IP", "速度优先")
MODE_LABELS = {"阈值切换": "超限切换", "稳住 IP": "稳定优先", "速度优先": "速度优先"}


def initial_regions(proxies, group, mode, *, settings=None):
    """Infer defaults only for a new binding. Saved choices include an explicit clear."""
    if settings is not None:
        policy = group_policy(settings, group)
        if policy["regions"] or (not policy.get("awaiting_initial_regions") and
                                 (group in settings.group_regions or
                                  "regions" in settings.group_policies.get(group, {}))):
            return tuple(policy["regions"])
    nodes = members(proxies, group)
    current = proxies.get(group, {}).get("now", "")
    if not nodes and settings is not None:
        nodes = nested_leaf_owners(proxies, group, settings)
        current = nested_node(proxies, group, settings)
    if mode == "稳住 IP":
        area = region(current, proxies) if current in nodes else "其他"
        return (area,) if area != "其他" else ()
    return tuple(sorted({region(node, proxies) for node in nodes}))


def active_mode(settings):
    return group_policy(settings, settings.group)["mode"]


class CandidatePool(NamedTuple):
    """One selector snapshot shared by the list, failover, override and diagnostics."""
    current: str
    members: tuple
    regions: tuple
    nodes: tuple

    @property
    def state(self):
        if not self.current:
            return "pending"
        if not self.regions:
            return "empty"
        if not self.nodes:
            return "unavailable"
        if self.current not in self.members:
            return "indirect"
        return "inside" if self.current in self.nodes else "outside"


def _pool_areas(policy):
    return tuple(policy["regions"])


def nested_candidate_pool(data, group, policy, settings, *, owners=None):
    """Build the selected-region pool without making any leaf a direct parent member."""
    available = tuple(nested_leaf_owners(data, group, settings) if owners is None else owners)
    areas = _pool_areas(policy)
    candidates = tuple(node for node in available if region(node, data) in areas)
    return CandidatePool(nested_node(data, group, settings), available, areas, candidates)


class StartupCheck:
    """One batch of selected groups. A manual action can reclaim only unissued writes."""

    def __init__(self, observed, deadline, groups, current_settings, *, profile=None, read_profile=None,
                 group_seconds=None, classic_groups=()):
        self.classic_groups = frozenset(classic_groups)
        self.observed = observed
        self._profile = profile
        self._read_profile = read_profile
        self.deadline = deadline
        self._group_seconds = group_seconds
        self._deadlines = {}
        self._failed_reads = set()
        self._current_settings = current_settings
        settings = current_settings()
        self._controller = (settings.api, settings.secret)
        self._pending = {group: startup_region(settings, group) for group in groups}
        self._source_orders = {g: source_priority.stamp(group_policy(settings, g))
                               for g in self._pending}
        self._lock = threading.Lock()
        self._interrupted = threading.Event()

    @staticmethod
    def can_retry_read(exc):
        return isinstance(exc, OSError) and not isinstance(exc, requests.HTTPError)

    def start_group(self, group):
        # A selector waiting for a free worker is not running its own probes yet.
        with self._lock:
            if group in self._pending and self._group_seconds is not None:
                self._deadlines.setdefault(group, time.monotonic() + self._group_seconds)

    def remaining_time(self, group):
        with self._lock:
            deadline = self._deadlines.get(group, self.deadline)
        return deadline - time.monotonic()

    def failed_read(self, group=None):
        with self._lock:
            if group is None:
                self._failed_reads.update(self._pending)
            else:
                self._failed_reads.add(group)

    def wait_for_retry(self, group):
        # Only a completely unsuccessful, read-only sweep may retry. Leave
        # enough time for a batch and wake immediately on a manual selection.
        return self.remaining_time(group) > 5 and not self._interrupted.wait(1.5)

    def interrupt(self):
        self._interrupted.set()
        with self._lock:
            pending = {g: (goal, g in self._failed_reads) for g, goal in self._pending.items()}
            self._pending.clear()
        return pending

    def finish(self, group):
        with self._lock:
            return self._pending.pop(group, None)

    def check_policy(self, group, *, commit=False):
        self.check_time(group)
        if self._profile is not None or self._read_profile is not None:
            live = self._read_profile() if self._read_profile is not None else None
            if self._profile is None and live is None:
                pass  # a standalone controller, confirmed both times
            elif live is None or live.identity is None:
                raise OSError("订阅暂时无法核实，等待下一次同步。")
            elif self._profile is None or not self._profile.matches(live, group):
                raise ProbeUnavailable("订阅或 FlClash 选点已变化，未使用旧的启动选点。")
            self.check_time(group)
        settings = self._current_settings()
        current = startup_region(settings, group)
        policy = group_policy(settings, group)
        with self._lock:
            goal = self._pending.pop(group, None) if commit else self._pending.get(group)
        if (not goal or current != goal or (settings.api, settings.secret) != self._controller
                or source_priority.stamp(policy) != self._source_orders[group]
                or (nested_node(self.observed, group, settings) and not policy["auto_switch_enabled"])):
            raise ProbeUnavailable("本组设置或冷却状态已变化，启动选点已取消。")

    def check_time(self, group):
        if self.remaining_time(group) <= 0:
            raise ProbeUnavailable("已超过启动核对时间，保留当前出口。")

    def preferred(self, group):
        if group in self.classic_groups and self._read_profile is not None:
            saved = startup_saved_node(self.observed, self._profile, group)
            settings = self._current_settings()
            if saved and nested_node(self.observed, group, settings):
                # FlClash remembers the parent's child name. Restore that
                # branch only through its existing, unambiguous selection.
                leaf = self.observed.get(saved, {}).get("now")
                owners = nested_leaf_owners(self.observed, group, settings)
                return leaf if owners.get(leaf) == saved else None
            return saved
        return None

    def action(self, proxies, group, selection, slot):
        mode = group_policy(self._current_settings(), group)["mode"]
        return startup_pool_state(proxies, group, selection, slot, preferred=self.preferred(group), mode=mode)

    def verify(self, proxies, group, candidates):
        self.check_policy(group)
        old = self.observed.get(group, {})
        new = proxies.get(group, {})
        path = effective_group_chain(self.observed, group)
        if (old.get("type") != new.get("type") or old.get("all") != new.get("all")
                or path != effective_group_chain(proxies, group)
                or any(runtime_node_identity(self.observed.get(n, {})) != runtime_node_identity(proxies.get(n, {}))
                       for n in (*path[1:], *candidates))):
            raise ProbeUnavailable("启动核对期间当前节点或订阅发生变化，已停止换点。")
        if len(path) == 3 and str(self.observed[path[1]].get("type", "")).lower() == "selector":
            settings = self._current_settings()
            owners = nested_leaf_owners(self.observed, group, settings)
            fresh = nested_leaf_owners(proxies, group, settings)
            if any(not owners.get(n) or owners[n] != fresh.get(n) for n in candidates):
                raise ProbeUnavailable("启动核对期间候选节点所属子组已变化，已停止换点。")
            preferred = self.preferred(group)
            if preferred in candidates:
                child = owners[preferred]
                if nested_stamp(self.observed, group, child, settings) != nested_stamp(proxies, group, child, settings):
                    raise ProbeUnavailable("上次选择的子组选点已变化，已停止恢复。")


def startup_saved_node(observed, profile, group):
    """A native preference is usable only with its matching controller snapshot."""
    origin = getattr(observed, "origin", None)
    if (origin and profile is not None and profile.identity is not None
            and origin[1:3] == (profile.identity, profile.revision)
            and getattr(origin, "selected", profile.selected).get(group) == profile.selected.get(group)):
        return profile.selected.get(group)
    return None


def startup_region(settings, group):
    """The persisted, unambiguous region choice for one independently bound group."""
    if not group or group in ("DIRECT", "GLOBAL", "REJECT") or settings.paused:
        return None
    slots = [slot for slot, name in settings.known_bindings.items() if name == group]
    if len(slots) != 1 or slots[0] == "domestic" or route_cooldown_remaining(settings, slots[0]):
        return None
    policy = group_policy(settings, group)
    areas = _pool_areas(policy)
    if (not areas or policy["pinned_node"] or policy.get("awaiting_initial_regions")
            or slots[0] in route_domain_conflicts(settings)):
        return None
    return slots[0], areas


def _indirect_exit(proxies, group):
    """Resolve the live route without granting write access to any descendant."""
    chain = effective_group_chain(proxies, group)
    if (len(chain) > 2 and _proxy_node(proxies, chain[-1])
            and all(proxies.get(a, {}).get("now") == b and b in proxies[a].get("all", ())
                    for a, b in zip(chain, chain[1:]))):
        return chain[-1]
    return ""


def startup_pool_state(proxies, group, selection, slot, *, preferred=None, mode=None):
    """Read-only readiness hint. The worker checks all bindings and permissions again."""
    if not route_policy_support(proxies, slot, group)[1]:
        return "pending"
    # The startup observer passes a direct-members pool and only knows this slot.
    # It can schedule a fresh check for a two-level selector, never authorize one.
    if not selection.members and selection.state == "unavailable":
        branches = _nested_choices(proxies, group, {slot: group})
        leaf = branches.get(selection.current)
        if leaf:
            owners = nested_members(proxies, branches, current=selection.current)
            saved_leaf = branches.get(preferred)
            preferred = saved_leaf if owners.get(saved_leaf) == preferred else None
            selection = CandidatePool(leaf, tuple(owners), selection.regions,
                                      region_candidates(owners, selection.regions, proxies))
    if (mode != "稳住 IP" and selection.state == "inside" and preferred and preferred != selection.current
            and preferred in selection.nodes and proxies[preferred].get("type")
            and proxies[selection.current].get("type")
            and preferred in region_candidates((selection.current, preferred), selection.regions,
                                               proxies, best_only=True)):
        return "preferred"
    if slot != "other" or selection.state != "indirect":
        return selection.state
    leaf = _indirect_exit(proxies, group)
    if leaf:
        return "inside" if region(leaf, proxies) in selection.regions else "outside"
    return "indirect"


def pool_state(proxies, group, policy):
    """For a status badge, a matching direct exit proves membership on its own."""
    current = proxies.get(group, {}).get("now")
    if current and region(current,proxies) in _pool_areas(policy) and direct_member(proxies, group, current):
        return "inside"
    return candidate_pool(proxies, group, policy).state


def candidate_pool(proxies, group, policy):
    # Only first-time binding may infer a region. An explicitly cleared pool
    # must not inherit whichever proxy the client selected while restarting.
    areas = _pool_areas(policy)
    available = tuple(members(proxies, group))
    current = proxies.get(group, {}).get("now") or ""
    candidates = region_candidates(available, areas, proxies)
    if tag := policy.get(pair_policy.FIELD):
        observed = pair_policy.observed(proxies, current, tag)
        if observed:
            candidates = tuple(n for n in candidates if n in observed)
    return CandidatePool(current, available, areas, candidates)


class _RoutineProbe:
    """Keep an inconclusive controller response out of the negative evidence."""
    def __init__(self, api):
        self.api = api
        self.s = api.s

    def delay(self, node):
        probe = getattr(self.api, "delay_result", None)
        if probe is None:
            # Legacy delay-only controllers use None for a completed negative
            # and raise ProbeUnavailable for an incomplete measurement.
            result = self.api.delay(node)
            if result is None or (type(result) is int and result > 0):
                return result
        else:
            result = probe(node)
        if isinstance(result, ProbeResult) and result.url == self.s.url:
            if result.status in ("failed", "timeout") and result.delay is None:
                return None
            if result.status == "success" and type(result.delay) is int and result.delay > 0:
                return result.delay
        raise ProbeUnavailable("控制器测速未完成，本轮不切换节点", 15, issue="incomplete")


def check(api, proxies, valid, progress, probe_all: bool = True, delay=None, *, allow_switch=True,
          remeasure=None, before_switch=None, write_lock=None, current_only=False, probe_workers=10,
          startup: StartupCheck | None = None, write_valid=None, switching=None):
    s = api.s
    ownership = getattr(proxies, "ownership", None)
    managed = (ownership in ("confirmed", "startup", "unknown")
               and getattr(api, "independent_controller", False) is not True)
    if managed and (ownership == "unknown" or source_priority.depends_on_unavailable(
            getattr(proxies, "priority_scope", None), proxies, s.group)):
        allow_switch = False
    policy = group_policy(s, s.group)
    selection = candidate_pool(proxies, s.group, policy)
    current, pool = selection.current, selection.nodes
    mode = policy["mode"]
    reliability = s.group in (s.route_bindings.get("claude"), s.route_bindings.get("muse"))
    daily = switching is not None and not startup and not probe_all and not current_only
    if daily and not policy.get(pair_policy.FIELD):
        allow_switch = (allow_switch and policy["auto_switch_enabled"] and not policy["pinned_node"]
                        and not any(route_cooldown_remaining(s, slot) for slot, bound in s.known_bindings.items()
                                    if bound == s.group))
    if not valid():
        return CheckResult(current, {}, None)
    if not current or current not in proxies:
        raise ProbeUnavailable("当前节点尚未加载，正在重新读取策略组。", issue="loading")
    nested = nested_node(proxies, s.group, s)
    if nested:
        # Old saved regions alone do not authorize probes of standby paths.
        if (not policy["auto_switch_enabled"] or s.paused or policy["pinned_node"]
                or policy.get("awaiting_initial_regions") or policy.get(pair_policy.FIELD)
                or current_only or not allow_switch or getattr(api, "independent_controller", False) is True
                or any(route_cooldown_remaining(s, slot) for slot, bound in s.known_bindings.items()
                       if bound == s.group)):
            values = {} if startup else {nested: (delay or api.delay)(nested)}
            return CheckResult(current, values, None)
        owners = nested_leaf_owners(proxies, s.group, s)
        selection = nested_candidate_pool(proxies, s.group, policy, s, owners=owners)
        current, pool = selection.current, selection.nodes
    if str(proxies[current].get("type", "")).lower() == "selector":
        raise ProbeUnavailable("当前选择属于子组，线路结构尚未核对。保留选点，请刷新策略组。")
    dedicated = any(s.route_bindings.get(key) == s.group for key in ("google", "codex", *RELIABILITY_ROUTES))
    if dedicated and current not in selection.members:
        raise ProbeUnavailable("当前出口不是独立代理节点，已跳过探测。请先选择组内节点。")
    # A Fallback remains the parent's selected member and probe target.
    # Its terminal determines the region, never the name of the automatic group.
    indirect = ""
    if (s.route_bindings.get("other") == s.group and selection.state == "indirect"
            and str(proxies[current].get("type", "")).lower() in AUTO_GROUP_TYPES):
        indirect = _indirect_exit(proxies, s.group)
        if not indirect and allow_switch and not current_only and not s.paused:
            return CheckResult(current, {} if startup else {current: (delay or api.delay)(current)}, None)
    # Capture the subscription before even the first delay probe. The same
    # provider and node names can reappear immediately after a profile reload.
    independent = getattr(api, "independent_controller", False) is True
    fixed_pair = policy.get(pair_policy.FIELD)
    if fixed_pair:
        # The independent connection transaction validates these separately.
        # Never let a restored setting authorize a classic startup write.
        if startup:
            return CheckResult(current, {}, None)
        pair = pair_policy.scoped(getattr(getattr(api, "owner", None), "session_pairs", None),
                                  current, s, s.group, policy, pool) if independent else ()
        if not pair:
            if current_only or s.paused or not allow_switch:
                return CheckResult(current, {current: (delay or api.delay)(current)}, None)
            raise ProbeUnavailable(pair_policy.REVIEW)
        pool = pair
        mode = "同机备用"
        allow_switch = (allow_switch and policy["monitor_enabled"] and policy["auto_switch_enabled"]
                        and not policy["pinned_node"])
    inside = current in pool or bool(indirect and region(indirect, proxies) in selection.regions)
    origin = getattr(proxies, "origin", None)
    groups = getattr(getattr(api, "owner", None), "source_groups", None) if independent else None
    priority = source_priority.resolve(policy, independent, getattr(groups, "owners", None))
    if priority.order and not startup and not policy["auto_switch_enabled"]:
        allow_switch = False
    order = priority.order if allow_switch and not s.paused and not policy["pinned_node"] else ()
    classic_order = bool(order and not independent and not current_only)
    scope = source_priority.classic_scope(s) if classic_order else None
    routine = None
    if daily and not fixed_pair and allow_switch and not s.paused:
        routine = switching.group(s, proxies, independent, valid)
    probe_delay = delay or (_RoutineProbe(api).delay if routine else api.delay)
    goal = startup_region(s, s.group) if startup else None
    restore_saved = False
    if startup:
        if not allow_switch or current_only or not goal or before_switch is None:
            return CheckResult(current, {}, None)
        action = startup.action(proxies, s.group, selection, goal[0])
        if action not in ("outside", "preferred"):
            return CheckResult(current, {}, None)
        restore_saved = action == "preferred"
        # Verify the routing owner before probing. Do not send a startup
        # probe through an out-of-region service exit.
        startup.verify(proxies, s.group, pool)
        before_switch(api)
        if not valid():
            return CheckResult(current, {}, None)
        values = {}
    else:
        values = {current: probe_delay(current)}
    # A dashboard retest is one sample. Do not expand the pool or attempt a switch.
    if current_only:
        return CheckResult(current, values, None)

    def healthy(n):
        value = values.get(n)
        if type(value) is not int or value <= 0:
            return False
        # Startup accepts a reachable exit above the daily group threshold.
        return bool(startup) or mode != "阈值切换" or value <= policy["threshold"]

    if fixed_pair and healthy(current):
        return CheckResult(current, values, None)
    if healthy(current) and inside and not probe_all and mode != "速度优先":
        return CheckResult(current, values, None)

    if not startup and not healthy(current) and valid():
        progress("当前节点复测中")
        if not valid():
            return CheckResult(current, values, None)
        first = values[current]
        values[current] = (remeasure or probe_delay)(current)
        if routine and first is None and values[current] is None and valid():
            routine.failed((current,))
        if fixed_pair and (healthy(current) or not allow_switch or s.paused):
            return CheckResult(current, values, None)
        if healthy(current) and inside and not probe_all and mode != "速度优先":
            return CheckResult(current, values, None)

    if reliability and (s.paused or not allow_switch):
        return CheckResult(current, values, None)

    if priority.blocked and allow_switch and not s.paused and not policy["pinned_node"]:
        raise ProbeUnavailable(source_priority.RECONFIRM)
    if classic_order and (scope is None or (origin and local_controller_port(s.api) and origin[1] != scope)):
        raise ProbeUnavailable("暂时无法核实主备来源所属订阅，保留当前节点。")

    def candidate_sources(data, nodes):
        if indirect and inside and healthy(current):
            nodes = (*nodes, indirect)
        return source_priority.snapshot_sources(data, nodes, order, scope, independent=independent)

    sources = candidate_sources(proxies, pool)
    if order and pool and not sources:
        raise ProbeUnavailable("无法核实候选节点的来源，保留当前节点。")
    # A healthy backup must not switch back just because a primary recovered.
    # Speed mode can still optimize within the currently working source.
    current_exit = indirect or current
    keep_source = (not startup and healthy(current) and current_exit in sources
                   and bool(set(order).intersection(sources.values())))

    stop = threading.Event()

    def probe(node, retry=False):
        if stop.is_set() or not valid():
            return None
        try:
            if startup:
                startup.check_time(s.group)
            return (remeasure if retry and remeasure else probe_delay)(node)
        except ProbeUnavailable:
            stop.set()
            raise

    preferred = startup.preferred(s.group) if startup else None

    def shortlist(names, *, best_source=False):
        if keep_source:
            names = [n for n in names if sources.get(n) == sources[current_exit]]
        if indirect and inside and healthy(current):
            names = [n for n in names if n != indirect]
        # Same region outranks measured evidence, which in turn outranks source.
        if mode == "稳住 IP" and inside and not startup:
            names = prefer_same_region(names, current_exit, selection.regions, proxies)
        names = region_candidates(names, selection.regions, proxies, preferred=preferred, best_only=True)
        return source_priority.ranked(names, order, sources, saved=preferred, best_only=best_source)

    # An already eligible exit authorizes only the saved node, never a race
    # between other candidates or a fallback to a third node.
    others = [preferred] if restore_saved else [n for n in pool if n != current]
    if nested and others:
        # Exclude inadmissible writes before batching, deferral and ranking.
        # Selecting a child already on the requested leaf needs no child write.
        protected = _protected_submenus(proxies, s, automatic=managed)
        if protected:
            available = [n for n in others if owners[n] not in protected or proxies[owners[n]]["now"] == n]
            if not available:
                reason = protected[owners[others[0]]]
                if startup:
                    raise ProbeUnavailable(reason)
                if not healthy(current):
                    progress(reason)
                return CheckResult(current, values, None)
            others = available
    others = source_priority.ranked(others, order, sources)
    others = region_candidates(others, selection.regions, proxies, preferred=preferred)
    # Limit sharing to eligible candidates, after ranking and region filtering.
    # A failed current exit already had its explicit confirmation. Its exact
    # copies must not get extra attempts or turn into a spurious failover.
    keys = probe_copies.runtime_keys(api, proxies)
    if current in values and current in keys:
        values.update((n,values[current]) for n in others if keys.get(n) == keys[current])
        others = [n for n in others if n not in values]
    requests_by_name = probe_copies.batches(others, keys, (preferred, policy.get("pinned_node")))
    others = list(requests_by_name)
    if others and valid():
        workers = min(len(others), max(1, probe_workers))
        # Startup needs one reachable exit, not a benchmark of the whole subscription.
        batch_size = workers if startup else len(others)
        deferred = []
        if routine:
            deferred = [n for n, peers in requests_by_name.items() if all(routine.deferred(p) for p in peers)]
            if deferred:
                waiting = set(deferred)
                others = [n for n in others if n not in waiting]
        with ThreadPoolExecutor(max_workers=workers) as executor:
            def measure_batch(batch, retry=False):
                for name, value in zip(batch, executor.map(lambda n:probe(n,retry), batch), strict=True):
                    if routine and not valid():
                        return
                    values.update(dict.fromkeys(requests_by_name[name], value))
                    if routine and value is None:
                        routine.failed(requests_by_name[name])

            for offset in range(0, len(others), batch_size):
                batch = others[offset:offset + batch_size]
                measure_batch(batch)
                if not valid() or (startup and any(healthy(n) for n in batch)):
                    break
            if deferred and valid() and (not healthy(current) or not inside):
                # A lower tier may win only after trying the deferred exits ahead
                # of it. One healthy peer in the best tier is sufficient.
                possible = [n for n in pool if healthy(n)]
                possible.extend(p for n in deferred for p in requests_by_name[n])
                if not any(healthy(n) for n in shortlist(possible, best_source=True)):
                    progress("正在复测近期失败的备用节点")
                    measure_batch(deferred)
            if startup and not restore_saved and valid() and not any(healthy(n) for n in others):
                # Providers can be listed before they accept traffic. Authentication,
                # rate limits and rule failures raise earlier and never reach this retry.
                if startup.wait_for_retry(s.group) and valid():
                    startup.check_policy(s.group)
                    before_switch(api)
                    startup.verify(api.proxies(), s.group, pool)
                    progress("启动时首轮未测通，正在复测所选地区")
                    batch = others[:workers]
                    measure_batch(batch, retry=True)
    if mode == "稳住 IP" and inside and not startup and healthy(current):
        return CheckResult(current, values, None)

    def ranked_choices():
        return shortlist(sorted((n for n in pool if healthy(n)), key=lambda n: (values[n], n != current)))

    choices = ranked_choices()
    confirmed_speed = ()
    if (routine and mode == "速度优先" and inside and healthy(current) and choices
            and choices[0] != current and valid()
            and values[current] - values[choices[0]] >= max(1, s.speed_delta)):
        winner = choices[0]
        aliases = {n: peers for peers in requests_by_name.values() if len(peers) > 1 for n in peers} if keys else {}

        def needs_confirmation(node):
            return any(routine.needs_confirmation(n) for n in aliases.get(node, (node,)))

        if needs_confirmation(winner):
            peers = aliases.get(winner, (winner,))
            # One extra request at most. Re-rank using the slower reading and
            # never replace a healthy exit with an unconfirmed second recovery.
            progress("候选节点近期测速失败，正在复核提速幅度")
            if not valid() or api.s.paused or group_policy(api.s, s.group) != policy:
                return CheckResult(current, values, None)
            second = probe(peers[0], retry=True)
            if not valid():
                return CheckResult(current, values, None)
            if second is None:
                routine.failed(peers)
            conservative = max(values[winner], second) if type(second) is int and second > 0 else None
            values.update(dict.fromkeys(peers, conservative))
            confirmed_speed = peers
            choices = []
            for name in ranked_choices():
                if name == current or name in peers or not needs_confirmation(name):
                    choices = [name]
                    break
    if startup and not restore_saved and not choices and valid():
        raise ProbeUnavailable("启动时所选地区的节点均未测通，保留当前出口。请检查订阅或稍后复测。")
    if routine and not choices and pool and valid() and all(n in routine.negatives for n in pool):
        progress("本轮所选地区的节点均未测通，保留当前出口")
    if not choices or choices[0] == current or s.paused or policy["pinned_node"] or not allow_switch or not valid():
        return CheckResult(current, values, None)
    target = choices[0]
    if startup:
        reason = ("启动时恢复上次选点" if restore_saved else "启动时回到所选地区") + f" · {region(target,proxies)}"
        if mode == "阈值切换" and values[target] > policy["threshold"]:
            reason += "（延迟超过日常切换阈值）"
    elif not inside:
        # Hysteresis compares two allowed nodes. A fast fallback after a
        # subscription reload is never an alternative to the selected pool.
        reason = "当前节点不在候选地区内"
    elif not healthy(current):
        reason = "当前节点连续两次超时或超过阈值" if mode == "阈值切换" else "当前节点连续两次测速失败"
    elif mode == "速度优先":
        improvement = values[current] - values[target]
        if improvement <= 0 or improvement < s.speed_delta:
            return CheckResult(current, values, None)
        reason = f"延迟降低 {improvement} ms（差值阈值 {s.speed_delta} ms）"
        if target in confirmed_speed:
            reason += " · 近期失败节点已复测"
    else:
        return CheckResult(current, values, None)

    with write_lock or nullcontext():
        if not valid():
            return CheckResult(current, values, None)
        if before_switch is not None:
            before_switch(api)
        if not valid():
            return CheckResult(current, values, None)
        live = api.proxies()
        live_group = live.get(s.group, {})
        actual = live_group.get("now", "")
        live_policy = group_policy(api.s, s.group)
        if nested:
            child = owners[target]
            active = proxies[s.group]["now"]
            live_owners = nested_leaf_owners(live, s.group, api.s)
            live_pool = nested_candidate_pool(live, s.group, live_policy, api.s, owners=live_owners)
            if (actual != active or live_owners.get(target) != child
                    or any(nested_stamp(proxies, s.group, name, s) != nested_stamp(live, s.group, name, api.s)
                           for name in {active, child})):
                raise ProbeScopeChanged("子组或选点已变化，未使用本轮旧结果。")
            actual = live_pool.current
        else:
            live_pool = candidate_pool(live, s.group, live_policy)
            if indirect and (_indirect_exit(live, s.group) != indirect
                             or _display_route(live, current) != _display_route(proxies, current)
                             or (region(indirect, live) in live_pool.regions) != inside):
                raise ProbeScopeChanged("自动组出口已变化，未使用本轮旧结果。")
        if fixed_pair and pair_policy.scoped(
                getattr(getattr(api, "owner", None), "session_pairs", None),
                actual, api.s, s.group, live_policy, live_pool.nodes) != pair:
            raise ProbeUnavailable(pair_policy.REVIEW)
        if (nested or order or fixed_pair) and any(
                route_cooldown_remaining(api.s, slot) for slot, bound in api.s.known_bindings.items()
                if bound == s.group):
            return CheckResult(actual, values, None)
        if order and candidate_sources(live, live_pool.nodes) != sources:
            raise ProbeScopeChanged("候选来源已变化，未使用本轮旧结果。")
        if order and independent:
            latest_groups = getattr(getattr(api, "owner", None), "source_groups", None)
            if source_priority.resolve(live_policy, True, getattr(latest_groups, "owners", None)) != priority:
                raise ProbeScopeChanged("来源归属已变化，未使用本轮旧结果。")
        if startup:
            startup.verify(live, s.group, pool)
            if (startup_region(api.s, s.group) != goal
                    or startup.action(live, s.group, live_pool, goal[0]) != action):
                raise ProbeUnavailable("启动核对期间策略组或候选范围发生变化，未换点。")
        if (live_group.get("type", "").lower() != "selector" or actual != current
                or api.s.group != s.group or api.s.paused or live_policy != policy
                or target not in live_pool.nodes or (dedicated and current not in live_pool.members)
                or not valid()):
            return CheckResult(actual, values, None)
        if any(runtime_node_identity(live.get(n, {})) != runtime_node_identity(proxies.get(n, {}))
               for n in (current, target)):
            raise ProbeScopeChanged("订阅节点发生变化，本轮结果已丢弃，未切换节点。")
        progress("正在切换")
        if not valid():
            return CheckResult(current, values, None)

        def verify_source():
            observed = getattr(proxies, "priority_scope", None)
            if managed and ownership == "unknown":
                raise ProbeScopeChanged("订阅归属待确认，保留当前节点。")
            if classic_order or (not independent and getattr(observed, "revision", ())):
                latest = source_priority.classic_scope(api.s)
                if ((classic_order and not source_priority.same_source(scope, latest))
                        or (getattr(observed, "revision", ()) and
                            not source_priority.same_source(observed, latest, authorize=ownership == "confirmed"))):
                    raise ProbeScopeChanged("核对期间来源已变化，保留当前节点。")
                if ownership == "confirmed" and source_priority.source_ownership(
                        api.s, origin, latest, managed=True) != "confirmed":
                    raise ProbeScopeChanged("订阅来源暂未核实，未切换节点。")
            if not independent and hasattr(origin, "selected"):
                from flclash_setup import selection_origin
                fresh = selection_origin(api.s)
                if (not fresh or fresh[:5] != origin[:5]
                        or fresh.selected.get(s.group) != origin.selected.get(s.group)):
                    raise ProbeScopeChanged("订阅或选点已变化，未使用本轮旧结果。")

        verify_source()
        if startup:
            # Commit only after every profile check, still within the startup deadline.
            startup.check_policy(s.group, commit=True)
        if not valid():
            return CheckResult(current, values, None)
        if nested:
            first_write = True

            def nested_write_valid():
                nonlocal first_write
                if not first_write:
                    # The child acknowledgement may arrive after a profile or rule change.
                    if before_switch is not None:
                        before_switch(api)
                    verify_source()
                first_write = False
                if startup:
                    startup.check_time(s.group)
                return (not api.s.paused and api.s.group == s.group and group_policy(api.s, s.group) == policy
                        and not any(route_cooldown_remaining(api.s, slot)
                                    for slot, bound in api.s.known_bindings.items() if bound == s.group)
                        and (write_valid is None or write_valid()))

            latest, confirmed = switch_nested_leaf(api, live, child, target, valid=valid,
                                                    write_valid=nested_write_valid, automatic=True, managed=managed)
            reason += f"（经 {child}）"
        else:
            if write_valid is not None and (not write_valid() or not valid()):
                raise ProbeUnavailable("设置已变化或暂不可读，本轮未换点。")
            try:
                api.switch(target)
            except (OSError, requests.RequestException, ControllerHTTPError):
                # A transport error may be observed after the controller applied a PUT.
                # Never resend it. Only the readback below may confirm success.
                if not valid():
                    raise
            latest, confirmed = confirm_manual_selection(api, s.group, target, live, valid=valid)
        if confirmed and ownership == "confirmed" and valid():
            verify_source()
    if not valid():
        return CheckResult(latest.get(s.group, {}).get("now", ""), values, None)
    info = SwitchInfo(current, target, values.get(current), values[target], f"{mode} · {reason}")
    if not confirmed:
        actual = latest.get(s.group, {}).get("now", "")
        pending = None if nested else PendingSelection(info, runtime_node_identity(live[target]))
        raise SwitchVerificationError("切换请求已提交，暂未确认目标节点", actual or current, values, pending)
    return CheckResult(target, values, info)


def check_groups(settings, groups, proxies, valid, progress, probe_all=True,
                 coordinator=None, max_workers=4, *, allow_switch=True, before_switch=None, write_lock=None,
                 current_only=False, startup: StartupCheck | None = None, write_valid=None, switching=None):
    """Probe and switch independently managed groups without sharing failures."""
    coordinator = coordinator or ProbeCoordinator()
    copy_round = probe_copies.ProbeRound()
    unique = tuple(dict.fromkeys(group for group in groups if group in proxies))
    if not unique:
        return {}
    # Give concurrent routes their own share, even if the first pool is very large.
    workers = min(max(1, max_workers), len(unique), 4)
    probe_workers = min(10, 16 // workers)
    if write_lock is None:
        write_lock = threading.Lock()

    def measure(api, node, *, fresh=False, copy=None, retry=False):
        item = proxies.get(node, {})
        identity = json.dumps(_display_identity(proxies, node), sort_keys=True, ensure_ascii=False, default=str)
        if isinstance(api, _RoutineProbe):
            # Each endpoint has one first probe and one distinctly later retry
            # per tick. Late groups share phase one, never another group's retry.
            endpoint = (copy, item.get("rw-revision")) if copy is not None else (node, identity)
            key = ("daily", endpoint, api.s.url, api.s.threshold, retry)
            if retry:
                return copy_round.run(key, lambda: api.delay(node))
            return copy_round.run(key, lambda: coordinator.delay(api, node, fresh=True, identity=identity))
        # A user may allow minutes for routine checks. Startup cannot block on one such probe.
        if copy is not None:
            timeout = 5000 if startup and api.s.threshold > 5000 else None
            key = (copy, item.get("rw-revision"), api.s.url, api.s.threshold, timeout, retry)
            return copy_round.run(key, lambda:coordinator.delay(
                api, node, fresh=True, identity=identity, timeout_ms=timeout))
        if startup and api.s.threshold > 5000:
            return coordinator.delay(api, node, fresh=True, identity=identity, timeout_ms=5000)
        return coordinator.delay(api, node, fresh=fresh, identity=identity)

    def work(group):
        release = startup
        try:
            item = proxies[group]
            leaf = nested_node(proxies, group, settings)
            if startup:
                goal = startup_region(settings, group)
                policy = group_policy(settings, group)
                if (not goal or item.get("type", "").lower() != "selector"
                        or (leaf and not policy["auto_switch_enabled"])):
                    return GroupCheckResult(group, item.get("now", ""), {}, None, "")
                pool = (nested_candidate_pool(proxies, group, policy, settings) if leaf else
                        candidate_pool(proxies, group, policy))
                if startup.action(proxies, group, pool, goal[0]) in ("inside", "pending", "unavailable"):
                    # The provider can reload between UI dispatch and this GET.
                    # Re-observe on the next sync without spending a failed-read retry.
                    release = None
                    return GroupCheckResult(group, item.get("now", ""), {}, None, "")
                if group in startup.classic_groups and pool.current not in proxies:
                    old = startup.observed.get(group, {})
                    if (pool.current == old.get("now") and pool.current in old.get("all", ())
                            and old.get("all") == item.get("all") and old.get("type") == item.get("type")
                            and direct_member(startup.observed, group, pool.current)
                            and not controller_backoff(settings, "provider")
                            and all(runtime_node_identity(startup.observed.get(n, {})) ==
                                    runtime_node_identity(proxies.get(n, {}))
                                    for n in item["all"] if n != pool.current)):
                        # A provider-only current node can disappear from a partial GET.
                        # Use the bounded pre-write read retry, never the old node data.
                        startup.failed_read(group)
                        release = None
                        return GroupCheckResult(group, pool.current, {}, None,
                                                "当前出口详情暂未加载，本轮未换点。")
                startup.start_group(group)
            scoped = settings_for_group(settings, group)
            if startup:
                # Startup is authorized separately from daily automation.
                scoped = replace(scoped, paused=settings.paused)
            api = Controller(scoped)
            bind_probe_snapshot(api, proxies)
            if item.get("type", "").lower() != "selector":
                current = item.get("now") or ""
                # An automatic group's underlying terminal can change between ticks.
                values = {group: measure(api, group, fresh=True)} if valid() else {}
                return GroupCheckResult(group, current, values, None, "")
            # A decision must not compare a newly measured exit to a previous
            # round's cached candidate. In-flight probes are still coalesced.
            decision = allow_switch and not api.s.paused
            probe_api = api
            if (switching is not None and decision and not startup and not current_only and not probe_all
                    and not group_policy(api.s, group).get(pair_policy.FIELD)):
                probe_api = _RoutineProbe(api)
            copies = probe_copies.runtime_keys(api, proxies)
            result = check(
                api, proxies, valid,
                lambda message, g=group: progress(f"{g} · {message}"),
                probe_all=probe_all,
                delay=lambda node: measure(
                    probe_api, node, copy=copies.get(node), fresh=current_only or decision or
                    (node == (leaf or item.get("now")) and api.s.interval <= coordinator.ttl)),
                remeasure=lambda node: measure(probe_api, node, fresh=True, copy=copies.get(node), retry=True),
                allow_switch=allow_switch, before_switch=before_switch, write_lock=write_lock,
                current_only=current_only, probe_workers=probe_workers, startup=startup, write_valid=write_valid,
                switching=switching,
            )
            # GroupCheckResult mirrors /proxies["now"] (the branch), whereas the
            # switch history and delay keys refer to the actual leaf endpoints.
            current = result.current
            if leaf:
                current = (nested_leaf_owners(proxies, group, settings)[result.switch.new]
                           if result.switch else item["now"])
            return GroupCheckResult(group, current, result.values, result.switch, "")
        except SwitchVerificationError as exc:
            return GroupCheckResult(group, exc.current, exc.values, None, str(exc), pending=exc.pending)
        except ProbeUnavailable as exc:
            return GroupCheckResult(group, proxies[group].get("now", ""), {}, None,
                                    str(exc), exc.retry_after, issue=exc.issue)
        except Exception as exc:
            if startup and startup.can_retry_read(exc):
                # A transport error after commit cannot re-open the group. Before
                # commit, the batch owner can resume it after a fresh observation.
                startup.failed_read(group)
                release = None
            error = str(exc).replace(settings.secret, "•••") if settings.secret else str(exc)
            return GroupCheckResult(group, "", {}, None, error)
        finally:
            if release:
                release.finish(group)

    with ThreadPoolExecutor(max_workers=workers) as executor:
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


def _selection_confirmed(proxies, group, target, identity):
    item = proxies.get(group, {})
    return (item.get("type", "").lower() == "selector" and item.get("now") == target
            and target in members(proxies, group) and runtime_node_identity(proxies[target]) == identity)


def confirm_manual_selection(api, group, target, previous, retry_wait=time.sleep, *, valid=None, submenu=()):
    """Read back the same selector member after one write. Never repeat the write."""
    latest = previous
    identity = runtime_node_identity(previous.get(target, {}))
    for attempt in range(3):
        if valid is not None and not valid():
            break
        if attempt:
            retry_wait(0.15)
            if valid is not None and not valid():
                break
        try:
            snapshot = api.proxies()
        except ProbeUnavailable:
            break  # Do not repeat reads inside a provider or controller cooldown.
        except (requests.RequestException, OSError, ValueError, KeyError, TypeError):
            continue
        if not isinstance(snapshot, dict):
            continue
        latest = snapshot
        if submenu:
            if (latest.get(group, {}).get("now") == target
                    and nested_stamp(latest, group, target, api.s) == submenu):
                return latest, True
        elif _selection_confirmed(latest, group, target, identity):
            return latest, True
    return latest, False


def _valid_active_path(rows, group):
    seen = set()
    name = group
    while isinstance(name, str) and name and name not in seen:
        seen.add(name)
        row = rows.get(name)
        if not isinstance(row, dict):
            return False
        if not _display_group(row):
            return True
        members, name = row.get("all"), row.get("now")
        if not isinstance(members, (list, tuple)) or members.count(name) != 1:
            return False
    return False


def checked_group_results(before, after, results, *, snapshot_error=False):
    """Keep other routes usable if a subscription changes during one probe."""
    checked = {}
    for group, result in results.items():
        initial, latest = before.get(group, {}), after.get(group, {})
        branch = initial.get("now")
        child, fresh = before.get(branch, {}), after.get(branch, {})
        # Direct siblings have identities independent of the active submenu.
        lost_branch = (not result.switch and not result.pending and "all" in child
                       and (snapshot_error or latest.get("now") != branch
                            or any(fresh.get(k) != child.get(k) for k in ("type", "id", "now", "all"))
                            or _display_route(before, group) != _display_route(after, group)))
        retained = None
        if lost_branch:
            retained = {name for name in result.values
                        if direct_member(before, group, name) and direct_member(after, group, name)
                        and runtime_node_identity(before[name]) == runtime_node_identity(after[name])}
        changed = (initial.get("type") != latest.get("type")
                   or initial.get("all") != latest.get("all")
                   or (not retained and not result.switch and not result.pending
                       and str(initial.get("type", "")).lower() == "selector"
                       and initial.get("now") != latest.get("now"))
                   or (not lost_branch and any(
                       runtime_node_identity(before.get(node, {})) != runtime_node_identity(after.get(node, {}))
                       for node in result.values)))
        nested_switch = (result.switch and result.current != result.switch.new
                         and "all" in before.get(result.current, {}))
        if nested_switch:
            selected = after.get(result.current, {})
            expected = before.get(result.current, {})
            changed |= (bool(snapshot_error) or latest.get("now") != result.current
                        or result.current not in latest.get("all", ())
                        or selected.get("now") != result.switch.new
                        or not _nested_leaf(after, result.switch.new, ())
                        or str(selected.get("type")).lower() != "selector"
                        or selected.get("all", ()).count(result.switch.new) != 1
                        or any(selected.get(key) != expected.get(key) for key in ("type", "all")))
        elif lost_branch:
            if retained:
                result = result._replace(current=latest.get("now", ""))
            elif result.values:
                changed = True
        superseded = result.switch and not nested_switch and latest.get("now") != result.switch.new
        if changed or superseded:
            result = result._replace(current=latest.get("now", ""), values={}, switch=None, pending=None,
                                     issue=result.issue if result.issue in ("limited", "auth") else "changed",
                                     error=result.error or "测速期间分组或节点发生变化，已丢弃本轮旧结果。")
        elif result.pending and result.pending.confirmed(after, group):
            # The final snapshot of the same operation can be the first positive acknowledgement.
            result = result._replace(current=latest["now"], switch=result.pending.switch, pending=None, error="")

        # An automatic route can rotate below an unchanged selector.
        # Only filter when this group's own selection did not change and no switch
        # was acknowledged; keep confirmed switches and _DisplaySamples metadata intact.
        if (
            result.values
            and result.switch is None
            and (retained or before.get(group, {}).get("now") == after.get(group, {}).get("now")
                 or str(initial.get("type", "")).lower() in AUTO_GROUP_TYPES)
        ):
            before_identity = _display_keyer(before, group, {})
            after_identity = _display_keyer(after, group, {})
            automatic = str(initial.get("type", "")).lower() in AUTO_GROUP_TYPES
            active_valid = (not automatic or
                            (_valid_active_path(before, group) and _valid_active_path(after, group)
                             and initial.get("now") == latest.get("now")))
            stable = {
                name: delay
                for name, delay in result.values.items()
                    if before_identity(name) == after_identity(name)
                and (retained is None or name in retained)
                    and (active_valid or (name != group and direct_member(after, group, name)))
            }
            if len(stable) != len(result.values):
                if isinstance(result.values, _DisplaySamples):
                    kept_own = {n: delay for n, delay in stable.items() if n in result.values.own}
                    kept_borrowed = {n: delay for n, delay in stable.items() if n not in kept_own}
                    kept_deadlines = {n: d for n, d in result.values.deadlines.items() if n in kept_own}
                    stable = _DisplaySamples(
                        after_identity, kept_own, kept_borrowed,
                        kept_deadlines, result.values.expires, result.values.scope,
                    )
                result = result._replace(values=stable)

        checked[group] = result
    return checked


def _display_group(item):
    """Recognize routing groups without changing pool or policy semantics."""
    if not isinstance(item, dict):
        return False
    kind = str(item.get("type", "")).lower()
    return (
        "all" in item
        or kind in AUTO_GROUP_TYPES
        or kind in ("selector", "select")
    )


def _display_route(proxies, name):
    """Return the complete active route for ephemeral display identity."""
    route = []
    seen = set()
    target = name

    while isinstance(target, str) and target:
        if target in seen:
            route.append((target, "<cycle>", None, None, None))
            break

        seen.add(target)
        item = proxies.get(target)

        if not isinstance(item, dict):
            route.append((target, "<missing>", None, None, None))
            break

        kind = str(item.get("type", "")).lower()
        selected = item.get("now") if _display_group(item) else None

        if not isinstance(selected, str) or not selected:
            selected = None

        route.append((
            target,
            kind,
            item.get("id"),
            runtime_node_identity(item),
            selected,
        ))

        target = selected

    return tuple(route)


def _display_identity(proxies, name):
    # Live IDs and selected routes are ephemeral display identities.
    # Never persist them in node quality history.
    item = proxies.get(name)

    if not isinstance(item, dict):
        return (name, json.dumps(("<missing>",), sort_keys=True))

    if _display_group(item):
        return (name, json.dumps(_display_route(proxies, name), sort_keys=True))

    # Preserve the 12-24 identity contract for ordinary leaf nodes.
    return (name, json.dumps(runtime_node_identity(item), sort_keys=True))


def _display_keyer(proxies, group, cache):
    """Bind active nested samples to their owning route.

    Ordinary direct siblings keep their independent node identities.
    This affects display retention only, never the measurement pool.
    """
    def base(name):
        if name not in cache:
            cache[name] = _display_identity(proxies, name)
        return cache[name]

    item = proxies.get(group)
    if not isinstance(item, dict):
        return base

    branch = item.get("now")
    kind = str(item.get("type", "")).lower()

    if kind not in AUTO_GROUP_TYPES and not (
        isinstance(branch, str) and _display_group(proxies.get(branch))
    ):
        return base

    route = _display_route(proxies, group)
    stamp = json.dumps(route, sort_keys=True)
    cache[group] = (group, stamp)
    active = frozenset(part[0] for part in route)
    direct_members = frozenset(item.get("all", ()))

    def identity(name):
        # Bind active routing groups and nested-only submenu leaves to the owning route,
        # while keeping direct leaf siblings of the group independent of sibling auto rotations.
        if name in active and (_display_group(proxies.get(name)) or name not in direct_members):
            return (name, stamp)
        return base(name)

    return identity


REFERENCE_LIFETIME = 600  # seconds, for cross-service display only


class _DisplaySamples(dict):
    """Borrowed values never become the receiving group's own measurements."""
    def __init__(self, identity, own, borrowed, deadlines, expires, scope=None):
        self.scope = scope
        self.deadlines = deadlines
        self.expires = expires
        super().__init__(borrowed)
        self.update(own)
        self.own = {n: identity(n) for n in own}

    def measured(self, identity):
        return {n: self[n] for n, key in self.own.items()
                if n in self and key == identity(n)}


def reconcile_group_measurements(proxies, previous, updates, *, current_only=False, settings=None):
    """Associate measurements with their strategy group and share display samples by node identity.

    Shared samples are for display only. Switching decisions are made inside
    check_groups() from each group's own fresh probe.
    """
    identities = {}

    protected = {settings.route_bindings.get(k) for k in RELIABILITY_ROUTES} if settings else set()
    bound = set(settings.known_bindings.values()) if settings is not None else set()

    def measured(values, scope, identity):
        if isinstance(values, _DisplaySamples):
            return values.measured(identity) if values.scope == scope else {}
        return values

    # First establish authoritative samples, then distribute them. An empty
    # retest or a removed group must retire its old samples in the same frame.
    shared, eligible = {}, {}
    now = time.monotonic()
    combined={**previous,**updates}
    if settings is not None:
        for group in dict.fromkeys(settings.known_bindings.values()):
            item=proxies.get(group)
            if (group not in combined and isinstance(item,dict) and group not in ("DIRECT","GLOBAL","REJECT")
                    and ("all" in item or str(item.get("type","")).lower() in AUTO_GROUP_TYPES)):
                combined[group]=GroupCheckResult(group,proxies.get(group,{}).get("now","") or "",{},None,"")
    resolved = {}
    for group, result in combined.items():
        if group not in proxies:
            continue
        item = proxies[group]
        current = item.get("now", "") or (group if group == "DIRECT" else "")
        group_type = str(item.get("type", "")).lower()
        automatic = group_type in AUTO_GROUP_TYPES
        identity = _display_keyer(proxies, group, identities)
        if automatic and result.current != current:
            if group not in bound or group in ("DIRECT", "GLOBAL", "REJECT"):
                continue
            # This result belongs to a different automatic exit.
            # Retire obsolete measurements and switch notifications.
            # A pending operation must survive until explicitly confirmed.
            pending = result.pending
            error = result.error
            prior_result = previous.get(group)
            if (
                pending is None
                and result.switch is None
                and group in updates
                and prior_result is not None
                and prior_result.pending is not None
            ):
                pending = prior_result.pending
                error = error or prior_result.error
            if pending is None and group not in updates:
                error = ""
            result = result._replace(
                current=current,
                values={},
                switch=None,
                pending=pending,
                error=error,
            )
        available = set(item.get("all", ())) | {group}
        if automatic:
            available = {current, group} if _valid_active_path(proxies, group) else set()
        elif current in item.get("all", ()):
            available.add(current)
        policy = group_policy(settings, group) if settings else {}
        if settings and not automatic and (leaf := nested_node(proxies, group, settings)):
            available = (set(nested_leaf_owners(proxies, group, settings))
                         if policy.get("auto_switch_enabled") else {leaf})
        if group not in updates and result.pending and result.pending.confirmed(proxies, group):
            # A later sync proves the actual exit. Clear just this stale warning;
            # don't replay an old switch notification or overwrite another error.
            result = result._replace(error="", pending=None)
        elif (group not in updates and not result.pending and not result.retry_after and result.error
              and result.current != current and result.issue not in ("limited", "auth")):
            # A selector can be changed in FlClash, without touching our settings.
            result = result._replace(error="", issue="", retry_after=0, switch=None, values={})
        # A hint is valid for the same service target and measurement policy only.
        # Protected services never donate or consume references.
        scope = None
        if settings:
            # Ephemeral only. Compare directly instead of rehashing URLs on each idle sync.
            scope = (policy["probe_url"].partition("#")[0], policy["threshold"], group in protected)
        samples = measured(result.values, scope, identity)
        updated = set(samples) if group in updates else set()
        prior = previous.get(group)
        # A dashboard retest touches one exit. Preserve its siblings for display
        # only, never for switching, scoring or a different subscription/exit.
        if (current_only and group in updates and prior and current
                and item.get("type", "").lower() == "selector"
                and prior.current == current == result.current and set(samples) == {current}
                and not (prior.error or result.error or result.switch)):
            samples = {**measured(prior.values, scope, identity), **samples}
        if group in protected:
            available = {current, group}
        own = {name: delay for name, delay in samples.items() if name in available}
        # Snapshot refreshes and partial retests must not renew old references.
        past = getattr(prior.values, "deadlines", {}) if prior else {}
        deadlines = {n: now + REFERENCE_LIFETIME if n in updated else past.get(n, now + REFERENCE_LIFETIME)
                     for n in own}
        reference_nodes = (current,) if automatic and current else (() if automatic else available)
        eligible[group] = (result, current, own, deadlines, scope, reference_nodes, identity)
        if (
            group in protected
            or result.error
            or (automatic and result.pending is not None)
            or group in ("GLOBAL", "DIRECT", "REJECT")
        ):
            continue
        for name, delay in own.items():
            if deadlines[name] <= now or not _proxy_node(proxies, name):
                continue
            key = (scope, name)
            # A newer timeout withdraws an older positive reference. Never
            # distribute a timeout to peers, even on the same target.
            value = delay if type(delay) is int and delay > 0 else None
            if key not in shared or deadlines[name] > shared[key][2] or (
                    deadlines[name] == shared[key][2] and value is None):
                shared[key] = (group, value, deadlines[name])

    for group, (result, current, own, deadlines, scope, available, identity) in eligible.items():
        borrowed, expires = {}, float("inf")
        # The current poll can refresh one node without measuring its siblings.
        # Populate their hints in this same frame, exactly as an idle sync would.
        # An explicit timeout is present in own and always wins over a peer.
        automatic = str(proxies[group].get("type", "")).lower() in AUTO_GROUP_TYPES
        if (
            group not in ("GLOBAL", "DIRECT", "REJECT")
            and group not in protected
            and not result.error
            and not (automatic and result.pending is not None)
        ):
            for name in available:
                sample = shared.get((scope, name))
                key = group if automatic else name
                if sample and sample[1] is not None and sample[0] != group and key not in own:
                    borrowed[key] = sample[1]
                    expires = min(expires, sample[2])
        values = _DisplaySamples(identity, own, borrowed, deadlines, expires, scope)
        resolved[group] = result._replace(current=current, values=values)
    return resolved


def probe_domains(api, domains, timeout_ms=4000, *, valid=None, extend=()):
    """Probe the selected endpoints on DIRECT, independently from the live routing audit."""
    unique = tuple(dict.fromkeys(str(domain).strip() for domain in domains if str(domain).strip()))
    if not unique:
        return {}

    stop = threading.Event()
    extended = frozenset(extend)

    def probe(domain):
        if stop.is_set() or (valid and not valid()):
            return None
        try:
            limit = timeout_ms
            if domain in extended:
                limit = 15000 if timeout_ms < 15000 else 30000
            delay = api.delay("DIRECT", url=domestic_probe_url(domain), timeout_ms=limit, expected="200-499")
        except ProbeUnavailable as exc:
            stop.set()
            return exc
        except (requests.RequestException, OSError, ValueError, TypeError):
            return domain, False, "控制器暂时无法测速"
        valid_delay = type(delay) is int and 0 < delay <= limit
        if valid_delay and limit > timeout_ms and timeout_ms < delay <= limit:
            # Do not record a 10s response as passing a saved 4s limit.
            suggested = next(t for t in (8000, 15000, 30000) if t >= delay)
            return domain, False, f"{delay} ms，超过已保存的超时", suggested
        return domain, valid_delay, f"{delay} ms" if valid_delay else "未获得有效延迟"

    with ThreadPoolExecutor(max_workers=min(4, len(unique))) as executor:
        replies = list(executor.map(probe, unique))
    if valid and not valid():
        return {}
    errors = [item for item in replies if isinstance(item, ProbeUnavailable)]
    if errors:
        raise max(errors, key=lambda item: item.retry_after)
    health = {}
    for name, ok, detail, *suggested in filter(None, replies):
        health[name] = {"ok": ok, "detail": detail}
        if suggested:
            health[name]["suggested_timeout_ms"] = suggested[0]
    return health


def quality_grade(score):
    """Deprecated compatibility wrapper; use quality.grade_for_score."""
    return grade_for_score(score)


def quality_score(samples, threshold):
    """Deprecated adapter to the robust quality.py score.

    Kept for one release so older imports do not break. The scoring basis is
    now median/MAD with confidence gates, not the former mean/pstdev formula.
    """
    converted = []
    for value in samples:
        ok = type(value) is int and value > 0
        converted.append({
            "status": "success" if ok else "failed",
            "delay": value if ok else None,
            "time": 0,
        })
    result = robust_quality_score(converted, threshold)
    return {key: result[key] for key in ("score", "grade", "label", "count")}

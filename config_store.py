"""Validated, atomic settings storage. No controller or UI side effects."""

from dataclasses import asdict, fields, replace
from datetime import datetime
import json
from pathlib import Path

from file_ops import atomic_write, retry_if_busy
from monitor import MODES, Settings, load_settings, normalize_cooldowns, validated, validate_route_domains


def write_user_export(path, config, data):
    """Keep support files and manual backups away from the monitor's live data."""
    target = Path(path).resolve()
    protected = (config, config.with_suffix(".backup.json"), config.with_name("quality_history.json"))
    for item in protected:
        if target == item.resolve() or (target.exists() and item.exists() and target.samefile(item)):
            raise ValueError("这是监控器正在使用的文件，请选择其他文件")
    if target.parent == config.parent.resolve() and target.name.lower().startswith("config.pre-restore-"):
        raise ValueError("这是配置恢复前的存档，请选择其他文件")
    atomic_write(target, data)


def export_settings(path, config, settings):
    write_user_export(path, config, _encode(settings))


def _encode(settings):
    values = asdict(validated(settings))
    extra = values.pop("extra")
    # Never let an extension field override a known value, even after migration.
    payload = {**extra, **values}
    collisions = {key: value for key, value in extra.items() if key in values or key == "extra"}
    if collisions:
        payload["extra"] = collisions
    return json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("配置中有重复的字段名，请检查文件")
        result[key] = value
    return result


def _merge_backup(current, raw):
    """Fill fields missing from older exports without moving credentials or regions."""
    base = asdict(current)
    merged = {**base, **raw}
    if "api" not in raw:
        merged["secret"] = current.secret
    elif raw["api"] != current.api and "secret" not in raw:
        merged["secret"] = ""
    if raw.get("group", current.group) != current.group and "regions" not in raw:
        merged["regions"] = ()
    if "domestic_domains" in raw and "domestic_defaults_version" not in raw:
        merged.pop("domestic_defaults_version", None)
    if "probe_panel_expanded" in raw and "probe_panel_schema" not in raw:
        merged.pop("probe_panel_schema", None)
    for key in ("route_bindings", "group_modes", "group_regions", "group_policies"):
        if not isinstance(merged[key], dict):
            raise ValueError(f"{key} 需为 JSON 对象")
        if key in raw:
            merged[key] = {**base[key], **raw[key]}
    # Older backups can contain both a focused policy and maps for other
    # selectors. Per-group fields take precedence over the focused defaults.
    legacy = {}
    focused = merged["group"]
    if isinstance(focused, str) and focused.strip():
        legacy[focused] = {key: raw[key] for key in ("regions", "interval", "threshold", "speed_delta")
                           if key in raw}
        if "regions" in raw and focused not in raw.get("group_regions", {}):
            merged["group_regions"][focused] = raw["regions"]
    for group, regions in raw.get("group_regions", {}).items():
        legacy.setdefault(group, {})["regions"] = regions
    for group, mode in raw.get("group_modes", {}).items():
        if mode in MODES:
            legacy.setdefault(group, {})["mode"] = mode

    # A backup must not borrow automatic write permission from a different
    # controller, or from a modern policy when importing its legacy equivalent.
    policies = merged["group_policies"]
    incoming = raw.get("group_policies", {})
    if isinstance(focused, str) and legacy.get(focused):
        policies.setdefault(focused, {})
    for group in policies:
        policy = incoming.get(group, {})
        if not isinstance(policy, dict):
            raise ValueError("策略组托管项需为具名 JSON 对象")
        if group in incoming or legacy.get(group) or merged["api"] != current.api:
            policies[group] = {**base["group_policies"].get(group, {}), **legacy.get(group, {}),
                               "auto_switch_enabled": False, **policy}
            if "pinned_node" in policy and "pinned_origin" not in policy:
                # A pin from an old backup has not proved its source identity.
                policies[group].pop("pinned_origin", None)
            if "awaiting_initial_regions" not in policy and (
                    "regions" in policy or "regions" in legacy.get(group, {}) or merged["api"] != current.api):
                policies[group].pop("awaiting_initial_regions", None)
            # Old backups never carried a separate, restorable multi-area choice.
            if ("previous_multi_regions" not in policy and
                    ({"mode", "regions"} & (policy.keys() | legacy.get(group, {}).keys())
                     or merged["api"] != current.api)):
                policies[group].pop("previous_multi_regions", None)
    return merged


def decode_config(data, *, for_restore=False, current=None):
    try:
        raw = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_object)
        if for_restore and (not isinstance(raw, dict) or
                            not any(f.name in raw for f in fields(Settings) if f.name != "extra")):
            raise ValueError("文件中没有可识别的监控设置")
        # Reject non-finite numbers and isolated surrogate code points even in
        # unknown fields. An unreadable previous file must never be overwritten.
        json.dumps(raw, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if for_restore and current is not None:
            raw = _merge_backup(current, raw)
        return load_settings(raw)
    except (RecursionError, OverflowError, TypeError, AttributeError) as exc:
        raise ValueError("配置结构无效，请检查备份文件") from exc


def write_config_json(path, settings):
    encoded = _encode(settings)
    previous = None
    if path.exists():
        try:
            previous = retry_if_busy(path.read_bytes)
            decode_config(previous)
        except OSError as exc:
            raise OSError("现有配置暂时无法读取，未覆盖文件。请检查文件占用或读取权限。") from exc
        except ValueError as exc:
            raise ValueError("现有配置损坏，已停止覆盖并保留原文件。可在设置中恢复 config.backup.json。") from exc
        if encoded == previous:
            return
        atomic_write(path.with_suffix(".backup.json"), previous)
    atomic_write(path, encoded, expected=previous)


def restore_candidate(current, data):
    candidate = decode_config(data, for_restore=True, current=current)
    # Restoring an old file cannot end a newer service cooldown.
    cooldowns = dict(candidate.route_cooldowns)
    active = normalize_cooldowns(current.route_cooldowns)
    for slot, expiry in active.items():
        if not slot.endswith(":kind") and expiry >= cooldowns.get(slot, 0):
            cooldowns[slot] = expiry
            kind = slot + ":kind"
            cooldowns.pop(kind, None)
            if kind in active:
                cooldowns[kind] = active[kind]
    exclusions = tuple(dict.fromkeys((*candidate.domestic_domain_exclusions,
                                      *current.domestic_domain_exclusions)))
    domains = tuple(domain for domain in candidate.domestic_domains if domain not in exclusions)
    # History of deployed rules belongs to the running installation, never to a backup.
    return validate_route_domains(validated(replace(
        candidate, domestic_domains=domains, domestic_domain_exclusions=exclusions,
        # A backup cannot opt this machine into using a local GitHub account.
        use_github_cli=current.use_github_cli and candidate.update_repo == current.update_repo,
        domestic_probe_domains=tuple(d for d in candidate.domestic_probe_domains if d in domains),
        applied_domestic_domains=current.applied_domestic_domains,
        domestic_rules_verified=False,
        route_cooldowns=cooldowns, extra={**candidate.extra, **current.extra},
    )))


def install_backup(path, current, candidate):
    """Only for a confirmed restore. Preserve even unreadable bytes and the last good backup."""
    encoded = _encode(candidate)
    decode_config(encoded, for_restore=True)
    previous = retry_if_busy(path.read_bytes) if path.exists() else None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    archive = path.with_name(f"config.pre-restore-{stamp}.json")
    if archive.exists():
        raise ValueError("备份文件已存在，请重试")
    atomic_write(archive, previous if previous is not None else _encode(current), expected=None)
    atomic_write(path, encoded, expected=previous)
    return archive

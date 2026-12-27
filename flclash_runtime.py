"""Read the profile FlClash actually applied, across the YAML/Concord transition.

Concord saves a small mutable header and an immutable, potentially multi-part
body. Its profile omits the host's controller. Never parse a module as YAML,
follow a recipe path, or fall back to a leftover config.yaml on a bad header.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Accepted:
    generation: str
    digest: str
    stat: tuple
    offset: int
    length: int
    profile: int | None
    script: int | None
    address: str
    mixed_port: int | None = None


def _check(condition):
    if not condition:
        raise ValueError("FlClash 的运行记录不完整或已变化，请等待当前订阅加载。")


def _unique(pairs):
    value = dict(pairs)
    _check(len(value) == len(pairs))
    return value


def _identity(root, directory, path, suffix):
    """Compare against a local canonical name. Never open a path from the header."""
    _check(isinstance(path, str))
    match = re.fullmatch(r"(0|[1-9][0-9]{0,18})" + re.escape(suffix), Path(path).name)
    _check(match and int(match[1]) < 2**63 and Path(path) == root / directory / Path(path).name)
    return int(match[1])


def _span(sections, size):
    _check(isinstance(sections, list))
    profile = None
    end = 0
    for section in sections:
        _check(isinstance(section, dict))
        start, length = section.get("offset"), section.get("len")
        # A resource that changed during the apply can leave an unused gap.
        # Concord still hashes those bytes and accepts ordered, disjoint spans.
        _check(type(start) is int and type(length) is int and start >= end
               and 0 <= length <= size - start)
        end = start + length
        if section.get("kind") == "profile":
            _check(profile is None and length and not section.get("missing"))
            profile = start, length
        else:
            _check(section.get("kind") in ("module", "resource"))
    _check(profile)
    return profile


def exists(root):
    return os.path.lexists(root / "accepted.json") or os.path.lexists(root / "config.yaml")


def client_root():
    """Choose one store for discovery and imports. Do not mix leftover files from another root."""
    roots = [Path(os.environ[k]) / "com.follow" / "clash"
             for k in ("APPDATA", "LOCALAPPDATA") if os.environ.get(k)]

    def rank(root):
        prefs = (root / "shared_preferences.json").is_file()
        complete = prefs and (root / "database.sqlite").is_file()
        applied = os.path.lexists(root / "accepted.json")
        legacy = (root / "config.yaml").is_file() or (root / "config.json").is_file()
        return complete, applied and prefs, prefs, legacy

    # Keep Roaming first for equal evidence; selected_map updates alone change DB timestamps.
    return max(dict.fromkeys(roots), key=rank, default=None)


def revision(root):
    """Non-secret identity. Selection-only header rewrites do not invalidate a profile."""
    import classic_multisub as multi
    from local_provider import stamp
    root = Path(root)
    if not os.path.lexists(root / "accepted.json"):
        info = multi._path(root, "config.yaml").lstat()
        _check(info.st_nlink == 1 and info.st_size <= multi.LIMIT)
        return stamp(info)
    try:
        meta = json.loads(multi._read(multi._path(root, "accepted.json")).decode("utf-8-sig"),
                          object_pairs_hook=_unique)
        _check(type(meta["version"]) is int and meta["version"] == 1 and meta["outcome"] == "accepted")
        body = meta["body"]
        generation, digest, size = body["generation"], body["sha256"], body["len"]
        _check(re.fullmatch("[0-9a-f]{32}", generation) and re.fullmatch("[0-9a-f]{64}", digest)
               and type(size) is int and size > 0)
        offset, length = _span(body["sections"], size)
        _check(length <= multi.LIMIT)
        profile = script = None
        recipe = meta.get("recipe")
        if recipe is not None:
            profile = _identity(root, "profiles", recipe["source"]["path"], ".yaml")
            script = recipe.get("script")
            if script is not None:
                script = _identity(root, "scripts", script, ".js")
            _check(Path(recipe["providers"]) == root / "profiles" / "providers" / str(profile))
        # A hot config.patch updates the header, not the immutable profile.
        mixed = meta["settings"].get("general", {}).get("mixedPort")
        _check(mixed is None or (type(mixed) is int and 0 <= mixed <= 65535))
        controller = meta["settings"].get("controller") or {}
        address = controller.get("address") or ""
        _check(isinstance(address, str))
        if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}", address):
            address = ""  # readable for local import, no controller credentials
        path = multi._path(root, f"accepted/{generation}.body")
        info = path.lstat()
        _check(info.st_nlink == 1 and info.st_size == size)
        return Accepted(generation, digest, stamp(info), offset, length, profile, script, address, mixed)
    except (TypeError, KeyError, AttributeError, RecursionError, ValueError, OverflowError):
        raise ValueError("FlClash 尚未确认当前运行配置，请等待订阅加载后重试。") from None


def read(root, version, *, profile=None, script=None, discovery=False):
    """Verify the entire body by streaming, retaining only the bounded profile."""
    import classic_multisub as multi
    from local_provider import stamp
    from standalone.sources import _plain_stat
    if not isinstance(version, Accepted):
        # A first Concord apply can publish its header while the old YAML is still present.
        _check(revision(root) == version)
        raw = multi._read(multi._path(root, "config.yaml"))
        _check(revision(root) == version)
        return raw
    check_active = profile is None
    if check_active:
        from flclash_setup import read_preferences
        profile = read_preferences(root)[1].get("currentProfileId")
    # A native apply without a recipe can confirm a local service, but not
    # ownership of a File path, a source preference or an application's route.
    _check(multi._valid_id(profile) and (profile == version.profile or (discovery and version.profile is None))
           and (script is None or (multi._valid_id(script) and script == version.script)))
    path = multi._path(root, f"accepted/{version.generation}.body")
    info = _plain_stat(path)
    _check(stamp(info) == version.stat)
    digest = hashlib.sha256()
    start, end = version.offset, version.offset + version.length
    pos = 0
    data = bytearray()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        _check(not opened.st_ino or stamp(opened) == version.stat)
        while pos < info.st_size:
            block = stream.read(min(1024 * 1024, info.st_size - pos))
            _check(block)
            digest.update(block)
            if pos < end and pos + len(block) > start:
                data.extend(block[max(0, start - pos):end - pos])
            pos += len(block)
        _check(not stream.read(1))
    _check(digest.hexdigest() == version.digest and len(data) == version.length
           and revision(root) == version)
    if check_active:
        _check(read_preferences(root)[1].get("currentProfileId") == profile)
    return bytes(data)

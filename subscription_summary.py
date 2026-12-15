"""Local, per-profile expiry and usage, keyed by the exact FlClash profile."""

import json
import math
import re
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime

from flclash_setup import CONTROLLER, _profile_stamp, _read_selections, find_root, read_preferences
from monitor import local_controller_port


@dataclass(frozen=True)
class Subscription:
    used: int | None = None
    total: int | None = None
    expires: int | None = None

    @property
    def fraction(self):
        if self.total and self.used is not None:
            return min(1., self.used / self.total)
        return None

    def remaining(self, now):
        if not self.expires:
            return "未提供", "订阅没有到期时间", "muted"
        end = datetime.fromtimestamp(self.expires).strftime("%Y-%m-%d %H:%M")
        seconds = self.expires - now
        if seconds <= 0:
            return "已到期", end, "danger"
        if seconds < 86400:
            return "不足 1 天", end, "warn"
        days = math.floor(seconds / 86400)
        return f"{days} 天", end, ("warn" if days < 4 else "text")

    def usage(self):
        if self.used is None:
            return "未提供", "订阅没有用量数据", "muted"
        if self.total is None:
            return format_bytes(self.used), "总额度未知", "text"
        level = "danger" if self.used >= self.total else ("warn" if self.fraction >= .9 else "text")
        return format_bytes(self.used), f"共 {format_bytes(self.total)}", level


def format_bytes(amount):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if amount < 1024 or unit == "EiB":
            return f"{amount:.2f}".rstrip("0").rstrip(".") + " " + unit
        amount /= 1024


def parse_subscription(raw):
    """FlClash stores a JSON object, in bytes and epoch seconds. Ignore unknown fields."""
    if not isinstance(raw, str) or len(raw) > 8192:
        return Subscription()
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return Subscription()
    if not isinstance(data, dict):
        return Subscription()

    def counter(value, maximum=2**63 - 1):
        return value if type(value) is int and 0 <= value <= maximum else None

    upload, download = (counter(data.get(k)) for k in ("upload", "download"))
    used = upload + download if upload is not None and download is not None else None
    total = counter(data.get("total")) or None
    # FlClash also serializes an empty SubscriptionInfo as four zeroes.
    if not total and not used:
        used = None
    expires = counter(data.get("expire"), 32_503_680_000) or None  # 3000-01-01
    return Subscription(used, total, expires)


# Keep the query and the amount of text retained by the dashboard bounded.
PROFILE_LIMIT = 128


@dataclass(frozen=True)
class Profile:
    """Local identity and display text. Neither belongs in logs, telemetry or exports."""
    identity: int = field(repr=False)
    name: str = field(repr=False)
    usage: Subscription
    local: bool = False


@dataclass(frozen=True)
class Subscriptions:
    current: Profile | None = None
    others: tuple[Profile, ...] = ()
    truncated: bool = False

    @property
    def active(self):
        return self.current.usage if self.current else Subscription()


def _display_name(label, number, local):
    # FlClash permits a user to paste an entire link or account into its label.
    # Prefer an ordinal to showing fragments of a URL, address, token or bidi text.
    fallback = ("本地配置" if local else "订阅") + (f" {number}" if number else "")
    if not isinstance(label, str):
        return fallback
    label = unicodedata.normalize("NFKC", label).strip(" ")
    if (not re.fullmatch(r"[\w ()·\-]{1,40}", label)
            or re.search(r"[a-zA-Z0-9_-]{20,}|\d{8,}|(?i:token|secret|bearer|password|https?|订阅链接|密钥)", label)
            or not any(ch.isalnum() for ch in label)):
        return fallback
    return " ".join(label.split())


def _read_profiles(db, active, *, all_profiles):
    # No dependency on the optional label, order or type columns in old databases.
    # Interpolate only our own fixed column expressions, never schema text.
    columns = {row[1] for row in db.execute("PRAGMA table_info(profiles)")}
    if not {"id", "subscription_info"} <= columns:
        return Subscriptions()
    label = "substr(label,1,41)" if "label" in columns else "NULL"
    kind = 'substr("type",1,12)' if "type" in columns else "NULL"
    ordering = '"order",id' if "order" in columns else "id"
    fields = (f"SELECT id, {kind}, {label}, CASE WHEN typeof(subscription_info)='text' "
              "AND length(subscription_info)<=8192 THEN subscription_info END FROM profiles")
    rows = []
    if all_profiles:
        rows = db.execute(f"{fields} ORDER BY {ordering} LIMIT ?", (PROFILE_LIMIT + 1,)).fetchall()
    truncated = len(rows) > PROFILE_LIMIT
    rows = rows[:PROFILE_LIMIT]
    numbered = list(enumerate(rows, 1))
    if not any(row[0] == active for row in rows):
        # Even a profile beyond the display cap owns its own date. Both queries
        # share the same read transaction, including during a concurrent update.
        row = db.execute(fields + " WHERE id=? LIMIT 1", (active,)).fetchone()
        if not row:
            return Subscriptions()
        numbered.append((0, row))
    profiles = []
    for number, (identity, kind_name, raw, info) in numbered:
        if type(identity) is not int:
            continue
        local = isinstance(kind_name, str) and kind_name.lower() in ("file", "local")
        if local and identity != active:
            continue
        name = _display_name(raw, number, local)
        profiles.append((number, Profile(identity, name, Subscription() if local else parse_subscription(info), local)))
    # Use the order in FlClash for differentiation. Never use labels as keys or
    # renumber two identically named subscriptions when the active one changes.
    counts = Counter(profile.name.casefold() for _, profile in profiles)
    current, others = None, []
    for number, profile in profiles:
        if counts[profile.name.casefold()] > 1:
            profile = replace(profile, name=f"{number or '当前'} · {profile.name}")
        if profile.identity == active:
            current = profile
        else:
            others.append(profile)
    return Subscriptions(current, tuple(others), truncated) if current else Subscriptions()


def _profile_id(settings, root, port):
    _, config, patch = read_preferences(root)
    address = patch.get("external-controller") or CONTROLLER
    if (local_controller_port("http://" + address) != port
            or patch.get("secret", "") != settings.secret):
        return None
    value = config.get("currentProfileId")
    return value if type(value) is int and -(2**63) <= value < 2**63 else None


@contextmanager
def _profile_reader(root):
    uri = (root / "database.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=.08)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        if hasattr(db, "setlimit"):
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
        db.execute("BEGIN")
        yield db


@dataclass(frozen=True, repr=False)
class StartupProfile:
    """Local evidence only. A known but unreadable profile must never authorize a switch."""

    identity: int | None = None
    revision: tuple = ()
    selected: dict = field(default_factory=dict)

    def matches(self, other, group):
        return (self.identity is not None and other is not None and self.identity == other.identity
                and self.revision == other.revision and self.selected.get(group) == other.selected.get(group))


def read_startup_profile(settings, root=None):
    """Read only the active profile and its monitored selections, even in the tray.

    None means no local FlClash data source. Once a source is present a lock,
    ambiguous identity or concurrent profile change blocks this observation.
    """
    import flclash_setup
    if flclash_setup.local_backend is not None:
        return flclash_setup.local_backend.profile(settings)
    port = local_controller_port(settings.api)
    if not port:
        return None
    if root is None:
        try:
            root = find_root()
        except (OSError, ValueError):
            return None
    try:
        root = root.resolve()
        profile = _profile_id(settings, root, port)
        if profile is None:
            return StartupProfile()
        stamp = _profile_stamp(root, profile)
        with _profile_reader(root) as db:
            if db.execute("SELECT count(*) FROM profiles WHERE id=?", (profile,)).fetchone()[0] != 1:
                return StartupProfile()
            selections = _read_selections(db, profile)
            if selections is None:
                return StartupProfile()
        if _profile_id(settings, root, port) == profile and stamp == _profile_stamp(root, profile):
            return StartupProfile(profile, stamp, {
                g: selections[g] for slot, g in settings.known_bindings.items()
                if slot != "domestic" and g in selections
            })
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError,
            RecursionError, sqlite3.Error):
        pass
    return StartupProfile()


def read_subscriptions(settings, root=None, *, all_profiles=True):
    """One controller-matched, read-only local snapshot. Never fetch subscription URLs."""
    port = local_controller_port(settings.api)
    if not port:
        return Subscriptions()
    import flclash_setup
    if flclash_setup.local_backend is not None:
        return flclash_setup.local_backend.sources.summary()
    try:
        root = (root or find_root()).resolve()

        profile = _profile_id(settings, root, port)
        if profile is None:
            return Subscriptions()
        with _profile_reader(root) as db:
            result = _read_profiles(db, profile, all_profiles=all_profiles)
        if _profile_id(settings, root, port) == profile:
            return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError,
            RecursionError, sqlite3.Error):
        pass
    return Subscriptions()


def read_subscription(settings, root=None):
    """Single-profile callers do not need to load other subscriptions."""
    return read_subscriptions(settings, root, all_profiles=False).active

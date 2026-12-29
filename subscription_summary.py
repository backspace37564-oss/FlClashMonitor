"""Local dates and reported usage, keyed by the exact FlClash profile."""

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


DATE_LABEL = "订阅日期"
NO_DATE = "未提供日期"
_MAX_COUNTER = 2**63 - 1
_MAX_DATE = 32_503_680_000  # FlClash display limit, 3000-01-01 UTC


def _counter(value, maximum=_MAX_COUNTER):
    return value if type(value) is int and 0 <= value <= maximum else None


@dataclass(frozen=True)
class Subscription:
    used: int | None = None
    total: int | None = None
    expires: int | None = None

    def __post_init__(self):
        # The standalone catalog also constructs Subscription directly, without
        # going through the FlClash JSON parser. Keep both displays in bounds.
        total = _counter(self.total) or None
        used = _counter(self.used, 2 * _MAX_COUNTER)
        object.__setattr__(self, "total", total)
        # An empty SubscriptionInfo may contain only zeroes.
        object.__setattr__(self, "used", used if total or used else None)
        object.__setattr__(self, "expires", _counter(self.expires, _MAX_DATE) or None)

    @classmethod
    def from_item(cls, item):
        info = item.get("usage")
        if not isinstance(info, dict):
            return cls()
        return cls(info.get("used"), info.get("total"), info.get("expires"))

    @property
    def fraction(self):
        if self.total and self.used is not None:
            return min(1., self.used / self.total)
        return None

    @property
    def date_text(self):
        # Both sources store only 'expire'. It can mark a quota reset or an
        # expiry. Neither a provider name nor a calendar boundary disambiguates it.
        if not self.expires:
            return ""
        try:
            return datetime.fromtimestamp(self.expires).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return ""

    def remaining(self, now):
        end = self.date_text
        if not end:
            return "未提供", "", "muted"
        seconds = self.expires - now
        if seconds <= 0:
            return "时间已过", end, "muted"
        if seconds < 86400:
            return "不足 1 天", end, "text"
        days = math.floor(seconds / 86400)
        return f"{days} 天", end, "text"

    def usage(self):
        if self.used is None:
            detail = f"共 {format_bytes(self.total)}" if self.total else "订阅没有用量数据"
            return "未提供", detail, "muted"
        if self.total is None:
            return format_bytes(self.used), "总额度未知", "text"
        level = "danger" if self.used >= self.total else ("warn" if self.fraction >= .9 else "text")
        detail = f"共 {format_bytes(self.total)}"
        if self.used > self.total:
            detail += " · 超额"
        return format_bytes(self.used), detail, level

    def compact(self, *, web):
        """One shared line for the home card and both subscription strips."""
        stamp = self.date_text
        date = f"{DATE_LABEL} {stamp[:10]}" if stamp else ""
        if self.used is None:
            if self.total:
                return f"用量未知 · 共 {format_bytes(self.total)}", None, date
            return "暂无流量信息" if web else "本地文件", None, date
        amount = format_bytes(self.used)
        if self.total is None:
            return f"已用 {amount}", None, date
        total = format_bytes(self.total)
        if self.used > self.total and amount == total:
            # A small overage may round to the very same displayed quantity.
            return f"超额 {format_bytes(self.used - self.total)}", self.fraction, date
        number, unit = amount.split()
        if total.endswith(" " + unit):
            amount = number
        suffix = " · 超额" if self.used > self.total else ""
        return f"已用 {amount}/{total}{suffix}", self.fraction, date

    def hint(self):
        parts = []
        stamp = self.date_text
        if stamp:
            parts.append(f"{stamp}（本地时间）可能指流量重置或有效期截止。")
        if self.used is not None:
            parts.append("用量来自上次上报，可能滞后。")
        return "".join(parts)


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

    upload, download = (_counter(data.get(k)) for k in ("upload", "download"))
    used = upload + download if upload is not None and download is not None else None
    return Subscription(used, data.get("total"), data.get("expire"))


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
    # Process-local invalidation hint only. A refreshed YAML may keep its
    # caption, usage counter and node names. Commit checks the full digest.
    catalog_stamp: int = field(default=0, repr=False)
    # Display-only, in FlClash order. A saved local profile does not imply
    # a verified mount or that any of its nodes are running.
    listed: tuple[Profile, ...] = field(default=(), repr=False)

    @property
    def active(self):
        return self.current.usage if self.current else Subscription()


def profile_label(profile, *, full=False):
    """A compact, stable display tag derived from the persisted FlClash profile ID."""
    identity, name = profile.identity, profile.name
    tag = str(identity) if full or abs(identity) < 100000 else str(identity)[-4:]
    prefix = f"#{tag} "
    return name if name.startswith(prefix) else prefix + name


def catalog_others(summary):
    """Profiles available for preview, never evidence of which nodes are active."""
    return getattr(summary, 'listed', ()) or getattr(summary, 'others', ())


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


def _read_profiles(db, active, *, all_profiles, root=None):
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
    mounted = set()
    if (all_profiles and root is not None and {"script_id", "extend_type"} <= columns
            and any(pid != active and isinstance(kind, str) and kind.lower() in ("file", "local")
                    for pid, kind, _, _ in rows)):
        # Include only local files owned by this profile's verified mount.
        # An unavailable script must not hide the ordinary subscription summary.
        from classic_multisub import _active_mounts
        try:
            mounts = _active_mounts(root, active, reader=db)
            if mounts:
                mounted.update(mounts[3].values())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error):
            pass
    profiles = []
    for number, (identity, kind_name, raw, info) in numbered:
        if type(identity) is not int:
            continue
        local = isinstance(kind_name, str) and kind_name.lower() in ("file", "local")
        name = _display_name(raw, identity, local)
        profiles.append((number, Profile(identity, name, Subscription() if local else parse_subscription(info), local)))
    # A profile may move, disappear from a filtered result or become primary.
    # The directory ordinal is never a persistent identity.
    counts = Counter(profile.name.casefold() for _, profile in profiles)
    short_labels = Counter(profile_label(profile).casefold() for _, profile in profiles)
    current, others, listed = None, [], []
    for number, profile in profiles:
        if counts[profile.name.casefold()] > 1:
            use_full = short_labels[profile_label(profile).casefold()] > 1
            profile = replace(profile, name=profile_label(profile, full=use_full))
        if profile.identity == active:
            current = profile
        else:
            listed.append(profile)
            # Keep the stricter scope for consumers of the verified summary.
            if not profile.local or profile.identity in mounted:
                others.append(profile)
    revision = 0
    if current and all_profiles and root is not None:
        stamps = []
        for _, (pid, kind_name, _, _) in numbered:
            if type(pid) is not int:
                continue
            try:
                stat = (root / "profiles" / f"{pid}.yaml").lstat()
                stamps.append((pid, kind_name, stat.st_ino, stat.st_size, stat.st_mtime_ns))
            except OSError:
                stamps.append((pid, kind_name, None))
        revision = hash(tuple(stamps))
    return (Subscriptions(current, tuple(others), truncated, revision,
                          tuple(listed) if listed != others else ())
            if current else Subscriptions())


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
            result = _read_profiles(db, profile, all_profiles=all_profiles, root=root)
        if _profile_id(settings, root, port) == profile:
            return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError,
            RecursionError, sqlite3.Error):
        pass
    return Subscriptions()


def read_subscription(settings, root=None):
    """Single-profile callers do not need to load other subscriptions."""
    return read_subscriptions(settings, root, all_profiles=False).active

"""Only read the two optional counters published by the active FlClash profile."""

import json
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from flclash_setup import CONTROLLER, find_root, read_preferences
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


def read_subscription(settings, root=None):
    """Called in the runtime worker only. No URLs, provider names or secrets in the result."""
    port = local_controller_port(settings.api)
    if not port:
        return Subscription()
    try:
        root = (root or find_root()).resolve()

        def profile_id():
            _, config, patch = read_preferences(root)
            address = patch.get("external-controller") or CONTROLLER
            if (local_controller_port("http://" + address) != port
                    or patch.get("secret", "") != settings.secret):
                return None
            value = config.get("currentProfileId")
            return value if type(value) is int else None

        profile = profile_id()
        if profile is None:
            return Subscription()
        uri = (root / "database.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.08)) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA trusted_schema = OFF")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 1_048_576)
            row = db.execute(
                "SELECT subscription_info FROM profiles WHERE id=? AND "
                "typeof(subscription_info)='text' AND length(subscription_info)<=8192 LIMIT 1",
                (profile,),
            ).fetchone()
        if row and profile_id() == profile:
            return parse_subscription(row[0])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError,
            RecursionError, sqlite3.Error):
        pass
    return Subscription()

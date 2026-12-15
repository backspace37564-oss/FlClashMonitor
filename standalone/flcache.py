"""An explicit, read-only import from the user's FlClash. No controller or network calls."""
from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
from pathlib import Path
import sqlite3

import flclash_setup
from subscription_summary import _display_name, _profile_reader, parse_subscription, PROFILE_LIMIT
from .sources import LIMIT, Problem, valid_link


@dataclass(frozen=True, repr=False)
class Snapshot:
    identity: int
    label: str
    online: bool
    modified_ns: int
    signature: bytes
    usage: dict
    matched: bool

    @property
    def modified(self):
        return self.modified_ns // 1_000_000_000

    def caption(self):
        try:
            date = datetime.fromtimestamp(self.modified).strftime("%m-%d %H:%M")
        except (ValueError, OSError, OverflowError):
            date = "未知日期"
        kind = "可在线更新" if self.online else "仅本地"
        return "  ·  ".join((self.label, date, kind))


def _profiles(root, typed_link, selected=None):
    with _profile_reader(root) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(profiles)")}
        if "id" not in cols:
            raise Problem("无法识别 FlClash 订阅目录。请改用「选择文件」。")
        # Read only the fields needed for this selection. Never send the URL to Tk.
        fields = ["id"]
        for name, limit in (("label", 41), ("url", 8193), ("subscription_info", 8192)):
            fields.append(f'substr("{name}",1,{limit})' if name in cols else "NULL")
        order = '"order", id' if 'order' in cols else "id"
        rows = db.execute("SELECT " + ", ".join(fields) + f" FROM profiles ORDER BY {order} LIMIT ?",
                          (PROFILE_LIMIT,)).fetchall()
        for number, (identity, label, url, info) in enumerate(rows, 1):
            if type(identity) is not int or (selected and identity != selected.identity):
                continue
            path = root/"profiles"/f"{identity}.yaml"
            try:
                if not path.is_file() or path.is_symlink() or path.resolve().parent != root.resolve()/"profiles":
                    continue
                metadata = path.stat()
            except (OSError, RuntimeError):
                continue
            if not 8 <= metadata.st_size <= LIMIT:
                continue
            link = url.strip() if isinstance(url, str) and len(url) <= 8192 and valid_link(url.strip()) else ""
            name = _display_name(label, number, not link)
            stamp = (identity, name, link, metadata.st_mtime_ns, metadata.st_size, metadata.st_ino)
            key = hashlib.sha256(repr(stamp).encode("utf8")).digest()
            item = Snapshot(identity, name, bool(link), metadata.st_mtime_ns, key,
                            asdict(parse_subscription(info)), bool(link) and link == typed_link)
            yield item, path, link, metadata.st_size


def _root():
    try:
        return Path(flclash_setup.find_client_root())
    except flclash_setup.SetupError:
        raise Problem("未找到本机 FlClash 订阅。请导入 HTTPS 链接或选择文件。") from None


def choices(typed_link=""):
    try:
        items = [item for item, *_ in _profiles(_root(), typed_link.strip())]
    except (sqlite3.Error, OSError, ValueError):
        raise Problem("暂时无法读取 FlClash 的订阅目录。请稍后重试或选择文件。") from None
    if not items:
        raise Problem("未找到可用的 FlClash 本机副本。请先在 FlClash 更新订阅，或选择文件。")
    return items


def read(selected):
    try:
        for current, path, link, size in _profiles(_root(), "", selected):
            if current.signature != selected.signature:
                break
            with path.open("rb") as stream:
                raw = stream.read(LIMIT + 1)
            stat = path.stat()
            if len(raw) != size or stat.st_size != size or stat.st_mtime_ns != current.modified_ns:
                break
            return current, link, raw
    except (sqlite3.Error, OSError, ValueError):
        raise Problem("无法读取所选副本。请重新展开 FlClash 订阅列表。") from None
    raise Problem("所选副本已经变化。请重新展开 FlClash 订阅列表再选择。")

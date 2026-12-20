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

    def path(self, root):
        return root/'profiles'/f'{self.identity}.yaml'

    def caption(self):
        try:
            date = datetime.fromtimestamp(self.modified).strftime("%m-%d %H:%M")
        except (ValueError, OSError, OverflowError):
            date = "未知日期"
        kind = "可在线更新" if self.online else "仅本地"
        return "  ·  ".join((self.label, date, kind))


class CacheChoices(list):
    """A normal list plus a safe count of rows skipped for local corruption."""

    def __init__(self, values=(), *, skipped=0):
        super().__init__(values)
        self.skipped = int(skipped)


def _field(value, name):
    if value is None:
        return None
    if type(value) is not str:
        raise Problem(f"FlClash 缓存中的{name}字段类型损坏，请刷新订阅列表或选择文件。")
    try:
        value.encode("utf-8", "strict")
    except UnicodeError:
        raise Problem(f"FlClash 缓存中的{name}字段编码损坏，请刷新订阅列表或选择文件。") from None
    return value


def _profiles(root, typed_link, selected=None, skipped=None):
    with _profile_reader(root) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(profiles)")}
        if "id" not in cols:
            raise Problem("无法识别 FlClash 订阅目录。请改用「选择文件」。")
        # Read only the fields needed for this selection. Never send the URL to Tk.
        fields = ["id"]
        for name, limit in (("label", 41), ("url", 8193), ("subscription_info", 8192)):
            fields.append(f'CASE WHEN typeof("{name}")=\'text\' THEN substr("{name}",1,{limit}) ELSE "{name}" END'
                          if name in cols else "NULL")
        order = '"order", id' if 'order' in cols else "id"
        rows = db.execute("SELECT " + ", ".join(fields) + f" FROM profiles ORDER BY {order} LIMIT ?",
                          (PROFILE_LIMIT,)).fetchall()
        for number, (identity, label, url, info) in enumerate(rows, 1):
            if selected is not None and type(identity) is int and identity != selected.identity:
                continue
            try:
                if type(identity) is not int or not 0 <= identity <= 2**63 - 1:
                    raise Problem("FlClash 缓存中的订阅编号损坏，请刷新订阅列表或选择文件。")
                if selected is not None and identity != selected.identity:
                    continue
                label = _field(label, "订阅名称")
                url = _field(url, "订阅地址")
                info = _field(info, "订阅信息")
                path = root/"profiles"/f"{identity}.yaml"
                try:
                    if (not path.is_file() or path.is_symlink()
                            or path.resolve().parent != root.resolve()/"profiles"):
                        raise Problem("所选副本路径无效。请重新展开 FlClash 订阅列表。")
                    metadata = path.stat()
                except (OSError, RuntimeError):
                    raise Problem("无法读取所选副本。请重新展开 FlClash 订阅列表。") from None
                if not 8 <= metadata.st_size <= LIMIT:
                    raise Problem("所选副本为空或过大。请重新展开 FlClash 订阅列表。")
                link = url.strip() if isinstance(url, str) and len(url) <= 8192 and valid_link(url.strip()) else ""
                name = _display_name(label, number, not link)
                stamp = (identity, name, link, metadata.st_mtime_ns, metadata.st_size, metadata.st_ino)
                key = hashlib.sha256(repr(stamp).encode("utf8")).digest()
                item = Snapshot(identity, name, bool(link), metadata.st_mtime_ns, key,
                                asdict(parse_subscription(info)), bool(link) and link == typed_link)
                yield item, path, link, metadata.st_size
            except (TypeError, UnicodeError, OverflowError, ValueError, OSError, RuntimeError):
                if selected is not None:
                    raise Problem("所选 FlClash 缓存记录已损坏。请刷新订阅列表或选择文件。") from None
                if skipped is not None:
                    skipped[0] += 1
                continue
            except Problem:
                if selected is not None:
                    raise
                if skipped is not None:
                    skipped[0] += 1
                continue


def _root():
    try:
        return Path(flclash_setup.find_client_root())
    except flclash_setup.SetupError:
        raise Problem("未找到本机 FlClash 订阅。请导入 HTTPS 链接或选择文件。") from None


def choices(typed_link=""):
    skipped = [0]
    try:
        values = [item for item, *_ in _profiles(_root(), typed_link.strip(), skipped=skipped)]
        items = CacheChoices(values, skipped=skipped[0])
    except (sqlite3.Error, OSError, ValueError, TypeError, UnicodeError, OverflowError):
        raise Problem("暂时无法读取 FlClash 的订阅目录。请稍后重试或选择文件。") from None
    if not items:
        if skipped[0]:
            raise Problem(f"FlClash 缓存中有 {skipped[0]} 条损坏记录，暂无可导入项。请刷新订阅列表或选择文件。")
        raise Problem("未找到可用的 FlClash 本机副本。请先在 FlClash 更新订阅，或选择文件。")
    return items


@dataclass(frozen=True, repr=False)
class FileSnapshot(Snapshot):
    provider_key: str
    filename: str

    def path(self, root):
        return root/'profiles'/'providers'/str(self.identity)/'proxies'/self.filename


def file_choices(root, profile):
    """Use only the active FlClash File cache, never arbitrary paths from an override."""
    from local_provider import plain_path, stamp
    import re
    import yaml
    result = CacheChoices()
    path = root/'config.yaml'
    if type(profile) is not int or profile < 0 or not path.is_file():
        return result
    if not plain_path(root, path) or path.stat().st_size > 16*1024*1024:
        raise Problem('运行配置路径异常，无法核对本地来源。')
    try:
        config = yaml.safe_load(path.read_text('utf-8-sig'))
    except (yaml.YAMLError, RecursionError, ValueError, OSError):
        raise Problem('无法解析本机运行配置，请在 FlClash 核对当前配置。') from None
    providers = config.get('proxy-providers') if isinstance(config, dict) else None
    if not isinstance(providers, dict):
        return result
    folder = root/'profiles'/'providers'/str(profile)/'proxies'
    for title, item in providers.items():
        if not isinstance(item, dict) or item.get('type') != 'file' or item.get('url'):
            continue
        try:
            if not isinstance(title, str) or not isinstance(item.get('path'), str):
                raise ValueError
            cache = root/item['path']
            if (cache.parent != folder or not re.fullmatch('[0-9a-fA-F]{32}',cache.name)
                    or not plain_path(root,cache) or not cache.is_file()):
                raise ValueError
            info = cache.stat()
            if not 8 <= info.st_size <= LIMIT:
                raise ValueError
            key = hashlib.sha256(repr((profile,title)).encode()).hexdigest()
            sig = hashlib.sha256(repr((key,cache.name,stamp(info))).encode()).digest()
            result.append(FileSnapshot(profile, _display_name(title,len(result)+1,True), False,
                                       info.st_mtime_ns,sig,{},False,key,cache.name))
        except (OSError, ValueError, RuntimeError):
            result.skipped += 1
    return result


def active_profile(root):
    try:
        value = flclash_setup.read_preferences(root)[1].get('currentProfileId')
        return value if type(value) is int else None
    except (flclash_setup.SetupError, OSError, AttributeError, KeyError, TypeError, ValueError):
        return None


def repair_choices():
    root = _root()
    try:
        local = file_choices(root, active_profile(root))
    except (OSError, Problem, ValueError, RuntimeError):
        local = CacheChoices(skipped=1)
    try:
        options = choices()
    except Problem:
        if not local:
            raise
        options = CacheChoices(skipped=1)
    options.extend(local)
    options.skipped += local.skipped
    return options


def read_file(selected):
    """Re-derive the path on each read. File IDs cannot be supplied by the UI."""
    import yaml
    from local_provider import plain_path, stamp
    root = _root()
    profile = active_profile(root)
    if profile != selected.identity or selected not in file_choices(root, profile):
        raise Problem('本地节点来源已变化，请重新确认。')
    folder = root/'profiles'/'providers'/str(profile)/'proxies'
    try:
        for path in (selected.path(root),):
            if not plain_path(root,path) or not path.is_file():
                continue
            info = path.stat()
            token = hashlib.sha256(repr((selected.provider_key,path.name,stamp(info))).encode()).digest()
            if token != selected.signature:
                continue
            with path.open('rb') as stream:
                raw = stream.read(LIMIT+1)
            if len(raw) != info.st_size or stamp(path.stat()) != stamp(info):
                break
            obj = yaml.safe_load(raw)
            nodes = obj.get('proxies') if isinstance(obj,dict) else None
            if not isinstance(nodes,list) or not nodes or not all(isinstance(n,dict) for n in nodes):
                break
            if set(obj) != {'proxies'}:
                # Do not import scripts, controller settings, listeners or unrelated rules.
                raw = yaml.safe_dump({'proxies':nodes}, allow_unicode=True).encode()
            return selected, '', raw
    except (OSError, TypeError, ValueError, RecursionError, yaml.YAMLError):
        pass
    raise Problem('本地节点文件发生变化或无法解析，请刷新后重试。')


def batch_key(options):
    """Bind consent to the selected cache inventory without passing links on restart."""
    return hashlib.sha256(b''.join(p.signature for p in options)).hexdigest()


def fill_missing(backend, options):
    """Copy only missing snapshots. No activation, update, controller writes or fetch."""
    from .engine import inspect
    store = backend.sources
    if store.recovery_required:
        raise Problem('请先在「连接与订阅」恢复订阅目录。')
    known = set()
    origins = {p.get('provider_key') for p in store.items if p.get('provider_key')}
    def key(link, raw):
        return ('url', link) if link else ('file', hashlib.sha256(raw).digest())
    for item in store.items:
        known.add(key(*store.read(item)))
    added = existing = 0
    failed = []
    ordered = list(options)
    if not store.items:
        # A first import must not choose the first row merely because it sorts first.
        try:
            active = flclash_setup.read_preferences(_root())[1].get('currentProfileId')
        except (flclash_setup.SetupError, Problem, OSError, AttributeError, ValueError, KeyError, TypeError):
            active = None
        if type(active) is int:
            ordered.sort(key=lambda p: (isinstance(p, FileSnapshot), p.identity != active))
    for option in ordered:
        try:
            current, link, raw = read(option)
            marker = key(link, raw)
            if marker in known:
                existing += 1
                continue
            if isinstance(current, FileSnapshot) and current.provider_key in origins:
                failed.append(current.label + ' 已有不同版本')
                continue
            store.save(current.label, link, raw, '', lambda data: inspect(data, backend.root),
                       snapshot=current, activate=False)
            known.add(marker)
            added += 1
        except (Problem, OSError, ValueError, RuntimeError):
            failed.append(option.label)
    note = f'新增 {added} 份 · 已有 {existing} 份'
    if failed:
        note += f' · 失败 {len(failed)} 份（' + '、'.join(failed[:3]) + '），请更新缓存后重试'
    if getattr(options, 'skipped', 0):
        note += f' · {options.skipped} 条缓存无效'
    return note + '。请勾选需要的节点并应用选择。'


def read(selected):
    if isinstance(selected, FileSnapshot):
        return read_file(selected)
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
    except Problem:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError, UnicodeError, OverflowError):
        raise Problem("无法读取所选副本。请重新展开 FlClash 订阅列表。") from None
    raise Problem("所选副本已经变化。请重新展开 FlClash 订阅列表再选择。")

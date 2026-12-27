"""An explicit, read-only import from the user's FlClash. No controller or network calls."""
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
import hashlib
import os
from pathlib import Path
import re
import sqlite3

import flclash_setup
from subscription_summary import _display_name, _profile_reader, parse_subscription, PROFILE_LIMIT
from .sources import LIMIT, Problem, _plain_stat, _read_checked, valid_link
from .source_groups import UniqueLoader


def _root_key(root):
    return hashlib.sha256(os.path.normcase(str(root)).encode('utf8')).hexdigest()


@dataclass(frozen=True, repr=False)
class Snapshot:
    identity: int
    label: str
    online: bool
    modified_ns: int
    signature: bytes
    usage: dict
    matched: bool
    root_key: str = field(default='', kw_only=True)
    confirmed_digest: bytes = field(default=b'', kw_only=True, compare=False)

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

    def matches(self, item):
        return (not item.get('provider_key') and item.get('profile_id') == self.identity
                and item.get('cache_root', self.root_key) == self.root_key)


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
    from local_provider import stamp
    _plain_stat(root/'database.sqlite')
    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = root/('database.sqlite'+suffix)
        if os.path.lexists(sidecar):
            _plain_stat(sidecar)
    root_key = _root_key(root)
    with _profile_reader(root) as db:
        # Defer malformed UTF-8 to _field so a corrupt label affects only its row.
        db.text_factory = lambda raw: raw.decode('utf-8', 'surrogateescape')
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
        counts = Counter(row[0] for row in rows if type(row[0]) is int)
        for number, (identity, label, url, info) in enumerate(rows, 1):
            if selected is not None and (type(identity) is not int or identity != selected.identity):
                continue
            try:
                if type(identity) is not int or not 0 <= identity <= 2**63 - 1 or counts[identity] != 1:
                    raise Problem("FlClash 缓存中的订阅编号损坏，请刷新订阅列表或选择文件。")
                label = _field(label, "订阅名称")
                url = _field(url, "订阅地址")
                info = _field(info, "订阅信息")
                path = root/"profiles"/f"{identity}.yaml"
                try:
                    metadata = _plain_stat(path)
                except (OSError, RuntimeError, ValueError):
                    raise Problem("无法读取所选副本。请重新展开 FlClash 订阅列表。") from None
                if not 8 <= metadata.st_size <= LIMIT:
                    raise Problem("所选副本为空或过大。请重新展开 FlClash 订阅列表。")
                link = url.strip() if isinstance(url, str) and len(url) <= 8192 and valid_link(url.strip()) else ""
                name = _display_name(label, number, not link)
                version = (root_key, identity, name, link, stamp(metadata))
                key = hashlib.sha256(repr(version).encode("utf8")).digest()
                item = Snapshot(identity, name, bool(link), metadata.st_mtime_ns, key,
                                asdict(parse_subscription(info)), bool(link) and link == typed_link,
                                root_key=root_key)
                yield item, path, link, metadata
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
    provider_name: str = ''

    def path(self, root):
        return root/'profiles'/'providers'/str(self.identity)/'proxies'/self.filename

    def matches(self, item):
        # Older indexes already store the hash of (profile, unmodified provider name).
        return (self.provider_key == item.get('provider_key')
                and item.get('profile_id', self.identity) == self.identity
                and item.get('cache_root', self.root_key) == self.root_key)

    def caption(self):
        return '本地提供器 · ' + super().caption()


def _provider_filter(item):
    """Accept a single anchored literal. Never execute a provider's regular expression."""
    for key in item:
        if (isinstance(key, str) and key != 'filter'
                and key.lower().replace('_', '').replace('-', '') in ('filter', 'excludefilter', 'excludetype')):
            raise ValueError
    if 'filter' not in item:
        return None
    value = item['filter']
    match = re.fullmatch(r'\^([\w ·-]+)\$', value) if isinstance(value, str) else None
    if not match or not match[1].strip():
        raise ValueError
    return match[1]


def _file_signature(root_key, key, filename, info, literal):
    from local_provider import stamp
    version = (root_key, key, filename, stamp(info))
    # Keep the old signature for unrestricted providers and the same origin key
    # across filter changes, but invalidate consent even if the file never changed.
    if literal is not None:
        version += (literal,)
    return hashlib.sha256(repr(version).encode()).digest()


def _file_providers(root, profile, skipped=None):
    """Keep the filter in the reader. Only its effect on the signature reaches the UI."""
    import yaml
    import flclash_runtime
    if type(profile) is not int or not 0 <= profile <= 2**63 - 1:
        return
    try:
        if os.path.lexists(root/'accepted.json'):
            raw = flclash_runtime.read(root, flclash_runtime.revision(root), profile=profile)
        elif os.path.lexists(root/'config.yaml'):
            path = root/'config.yaml'
            raw = _read_checked(path, _plain_stat(path), 16*1024*1024)
            if os.path.lexists(root/'accepted.json'):
                raise ValueError
        else:
            return
        config = yaml.load(raw.decode('utf-8-sig'), Loader=UniqueLoader)
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, LookupError,
            AttributeError, OverflowError, OSError):
        raise Problem('无法解析本机运行配置，请在 FlClash 核对当前配置。') from None
    providers = config.get('proxy-providers') if isinstance(config, dict) else None
    if not isinstance(providers, dict):
        return
    folder = root/'profiles'/'providers'/str(profile)/'proxies'
    root_key = _root_key(root)
    number = 0
    for title, item in providers.items():
        if not isinstance(item, dict) or item.get('type') != 'file' or item.get('url'):
            continue
        try:
            if not isinstance(title, str) or not title.strip() or not isinstance(item.get('path'), str):
                raise ValueError
            literal = _provider_filter(item)
            cache = root/item['path']
            if cache.parent != folder or not re.fullmatch('[0-9a-fA-F]{32}',cache.name):
                raise ValueError
            info = _plain_stat(cache)
            if not 8 <= info.st_size <= LIMIT:
                raise ValueError
            key = hashlib.sha256(repr((profile,title)).encode()).hexdigest()
            sig = _file_signature(root_key, key, cache.name, info, literal)
            number += 1
            yield FileSnapshot(profile, _display_name(title, number, True), False,
                               info.st_mtime_ns, sig, {}, False, key, cache.name, title,
                               root_key=root_key), literal
        except (OSError, ValueError, RuntimeError):
            if skipped is not None:
                skipped[0] += 1


def file_choices(root, profile):
    """Use only the active FlClash File cache, never arbitrary paths from an override."""
    skipped = [0]
    values = [snapshot for snapshot, _ in _file_providers(root, profile, skipped)]
    return CacheChoices(values, skipped=skipped[0])


def active_profile(root):
    try:
        prefs = root/'shared_preferences.json'
        if os.path.lexists(prefs):
            _plain_stat(prefs)
        value = flclash_setup.read_preferences(root)[1].get('currentProfileId')
        return value if type(value) is int else None
    except (flclash_setup.SetupError, OSError, AttributeError, KeyError, TypeError, ValueError):
        return None


def repair_choices(typed_link=''):
    root = _root()
    try:
        local = file_choices(root, active_profile(root))
    except (OSError, Problem, ValueError, RuntimeError):
        local = CacheChoices(skipped=1)
    try:
        options = choices(typed_link) if typed_link else choices()
    except Problem:
        if not local:
            raise
        options = CacheChoices(skipped=1)
    options.extend(local)
    options.skipped += local.skipped
    return options


def update_choice(item):
    """Resolve only a previously bound local copy. Never guess from a caption."""
    if item.get('web'):
        raise Problem('在线订阅请使用原链接更新。')
    if item.get('provider_key'):
        root = _root()
        options = file_choices(root, active_profile(root))
    elif 'profile_id' in item:
        options = choices()
    else:
        raise Problem('此副本没有来源记录，请手动选择文件。')
    matches = [p for p in options if not p.online and p.matches(item)]
    if len(matches) != 1:
        raise Problem('未找到唯一对应的本地副本。请核对 FlClash 当前配置和提供器，原订阅已保留。')
    return preview(matches[0])


def preview(choice):
    """Bind an overwrite confirmation to content even if size and mtime are reused."""
    raw = read(choice)[2]
    return replace(choice, confirmed_digest=hashlib.sha256(raw).digest())


def _check_confirmation(selected, raw):
    if selected.confirmed_digest and selected.confirmed_digest != hashlib.sha256(raw).digest():
        raise Problem('确认后本地副本内容已变化，请重新核对。')


def read_file(selected):
    """Re-derive the path on each read. File IDs cannot be supplied by the UI."""
    import yaml
    from .subscription_update import _ReviewLoader
    root = _root()
    profile = active_profile(root)
    if profile != selected.identity:
        raise Problem('本地节点来源已变化，请重新确认。')
    for current, literal in _file_providers(root, profile):
        if current == selected:
            break
    else:
        raise Problem('本地节点来源已变化，请重新确认。')
    try:
        path = current.path(root)
        info = _plain_stat(path)
        if _file_signature(_root_key(root), current.provider_key, path.name, info, literal) != selected.signature:
            raise ValueError
        raw = _read_checked(path, info)
        # Like update review, preserve SSH credential spellings such as on and 0123.
        obj = yaml.load(raw, Loader=_ReviewLoader)
        nodes = obj.get('proxies') if isinstance(obj, dict) else None
        if not isinstance(nodes, list) or not nodes or not all(isinstance(n, dict) for n in nodes):
            raise ValueError
        visible = nodes
        if literal is not None:
            visible = [node for node in nodes if node.get('name') == literal]
            if len(visible) != 1:
                raise ValueError
        if set(obj) != {'proxies'} or len(visible) != len(nodes):
            # Do not import scripts, controller settings, listeners or unrelated rules.
            raw = yaml.safe_dump({'proxies': visible}, allow_unicode=True).encode()
        if active_profile(root) != profile or selected not in file_choices(root, profile):
            raise ValueError
        _check_confirmation(selected, raw)
        return selected, '', raw
    except (yaml.YAMLError, RecursionError, ValueError, TypeError, LookupError,
            AttributeError, OverflowError, OSError):
        pass
    raise Problem('本地节点文件发生变化或无法解析，请刷新后重试。')


def batch_key(options):
    """Bind consent to the selected cache inventory without passing links on restart."""
    return hashlib.sha256(b''.join(p.signature for p in options)).hexdigest()


@dataclass(frozen=True, repr=False)
class LocalFile:
    path: Path
    version: tuple
    confirmed_digest: bytes = b''


def select_file(path, *, preview_update=False):
    """Bind a file-dialog choice to the version shown before confirmation."""
    from local_provider import stamp
    try:
        path = Path(path).absolute()
        info = _plain_stat(path)
        digest = hashlib.sha256(_read_checked(path, info)).digest() if preview_update else b''
        return LocalFile(path, stamp(info), digest)
    except (OSError, ValueError, RuntimeError):
        raise Problem('请选择本机普通文件，不支持链接或重定向目录。') from None


def read_local(choice):
    from local_provider import stamp
    if not isinstance(choice, LocalFile):
        choice = select_file(choice)
    try:
        info = _plain_stat(choice.path)
        if stamp(info) == choice.version:
            raw = _read_checked(choice.path, info)
            if not choice.confirmed_digest or choice.confirmed_digest == hashlib.sha256(raw).digest():
                return raw
    except (OSError, ValueError, RuntimeError):
        pass
    raise Problem('文件已变化、不可读或超过 8 MB，请重新选择。')


_SESSION_HEADER = re.compile(rb'\A# local-session [0-9a-fA-F]{24}\r?\n')


def _same_local_copy(current, data, raw):
    # Only the repair notice ignores the first-line marker. Preview and import
    # continue to compare and store the actual bytes, including that comment.
    return data == raw or (isinstance(current, FileSnapshot)
                           and _SESSION_HEADER.sub(b'', data) == _SESSION_HEADER.sub(b'', raw))


def fill_missing(backend, options, *, settings=None):
    """Copy only missing snapshots. No activation, update, controller writes or fetch."""
    from .engine import inspect
    store = backend.sources
    if store.recovery_required:
        raise Problem('请先在「连接与订阅」恢复订阅目录。')
    # A legacy URL can account for one profile only. Unbound files (even
    # byte-identical ones) are never evidence of a specific local provider.
    ordered = list(options)
    legacy = Counter(store.read(p)[0] for p in store.items
                     if p.get('web') and 'profile_id' not in p) if any(p.online for p in ordered) else {}
    added = existing = 0
    changed = []
    failed = []
    if not store.items:
        # A first import must not choose the first row merely because it sorts first.
        active = active_profile(_root())
        if type(active) is int:
            ordered.sort(key=lambda p: (isinstance(p, FileSnapshot), p.identity != active))
    for option in ordered:
        try:
            current, link, raw = read(option)
            matches = [p for p in store.items if current.matches(p)]
            if matches:
                if len(matches) != 1:
                    raise Problem('来源不唯一。')
                previous, data = store.read(matches[0])
                if previous != link:
                    raise Problem('订阅地址已变化。')
                if not link and not _same_local_copy(current, data, raw):
                    changed.append(f"#{matches[0]['number']}")
                existing += 1
                continue
            if link and legacy[link]:
                legacy[link] -= 1
                existing += 1
                continue
            store.save(current.label, link, raw, '', lambda data: inspect(data, backend.root),
                       snapshot=current, activate=False, settings=settings,
                       check=getattr(backend, '_check_selection', None))
            added += 1
        except (Problem, OSError, ValueError, RuntimeError):
            failed.append(option.label)
    note = f'新增 {added} 份 · 已有 {existing} 份'
    groups = store.source_groups
    if groups.owners:
        note += f' · 合并显示为 {len(store.display_items)} 份来源（含 {len(groups.copies)} 个自建节点）'
    if changed:
        note += f' · {len(changed)} 份本地副本有变化（{"、".join(changed[:5])}），请在「连接与订阅」逐份确认更新'
    if failed:
        note += f' · 失败 {len(failed)} 份（' + '、'.join(failed[:3]) + '），请更新缓存后重试'
    if getattr(options, 'skipped', 0):
        note += f' · {options.skipped} 条缓存无效'
    return note + '。请勾选需要的节点并应用选择。'


def read(selected):
    if isinstance(selected, FileSnapshot):
        return read_file(selected)
    current, link, raw = _read_profile(selected)
    _check_confirmation(selected, raw)
    return current, link, raw


def _read_profile(selected):
    try:
        for current, path, link, info in _profiles(_root(), "", selected):
            if current.signature != selected.signature:
                break
            return current, link, _read_checked(path, info)
    except Problem:
        raise
    except (sqlite3.Error, OSError, ValueError, TypeError, UnicodeError, OverflowError):
        raise Problem("无法读取所选副本。请重新展开 FlClash 订阅列表。") from None
    raise Problem("所选副本已经变化。请重新展开 FlClash 订阅列表再选择。")

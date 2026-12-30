"""Local-only Windows subscription storage. Never log source strings or response bodies."""
import ctypes
from contextlib import contextmanager
from ctypes import wintypes as wt
from datetime import timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import stat
import tempfile
from threading import RLock
import time
from urllib.parse import urljoin, urlsplit

import requests

from file_ops import replace_staged, retry_if_busy
from subscription_summary import Profile, Subscription, Subscriptions, _display_name

LIMIT = 8 * 1024 * 1024
_CATALOG_LOCK = RLock()
_UNSET = object()


@contextmanager
def catalog_guard(store, expected):
    """Compare and publish under one lock, including for two views of the same index.

    Do not hold this lock across downloads, controller calls or UI callbacks.
    The on-disk stamp is still checked in _publish for independent store instances.
    """
    with _CATALOG_LOCK:
        if expected is not _UNSET and getattr(store, 'revision', None) != expected:
            raise Problem('订阅目录已变化，未覆盖新的选择。请刷新后重试。')
        yield


class Problem(Exception):
    """A safe explanation for the operator."""
    def __init__(self, message, *, code=None, status=None, retry_after=None, retryable=False):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after
        self.retryable = bool(retryable)


class Blob(ctypes.Structure):
    _fields_ = [('size', wt.DWORD), ('data', ctypes.c_void_p)]


def seal(data, *, decrypt=False):
    library = ctypes.WinDLL('crypt32', use_last_error=True)
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = (ctypes.POINTER(Blob), wt.LPVOID, wt.LPVOID, wt.LPVOID, wt.LPVOID, wt.DWORD, ctypes.POINTER(Blob))
    function.restype = wt.BOOL
    buf = ctypes.create_string_buffer(data)
    original = Blob(len(data), ctypes.addressof(buf))
    result = Blob()
    if not function(ctypes.byref(original), None, None, None, None, 1, ctypes.byref(result)):
        raise Problem("无法用当前 Windows 账户读取或保存订阅，原数据已保留。")
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        free(result.data)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.routewatch-', delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        replace_staged(tmp, path)
    finally:
        retry_if_busy(lambda: tmp.unlink(missing_ok=True))


def _plain_stat(path):
    """Check every component before following a file in a local import."""
    from local_provider import plain_path
    if not path.is_absolute() or not plain_path(Path(path.anchor), path):
        raise ValueError
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    return info


def _read_checked(path, expected, limit=LIMIT):
    from local_provider import stamp
    if expected.st_size > limit or stamp(_plain_stat(path)) != stamp(expected):
        raise ValueError
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_ino and stamp(opened) != stamp(expected):
            raise ValueError
        raw = stream.read(limit + 1)
    if len(raw) != expected.st_size or stamp(_plain_stat(path)) != stamp(expected):
        raise ValueError
    return raw


def _is_local_or_private_host(host):
    import ipaddress
    low = (host or '').rstrip('.').lower()
    if not low or low == 'localhost' or low.endswith(('.localhost', '.local')):
        return True
    try:
        ip = ipaddress.ip_address(low)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (ip.is_loopback or ip.is_private or ip.is_link_local
            or ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def checked_redirect(current, location):
    if not isinstance(location, str) or not location:
        raise Problem("订阅跳转地址无效。")
    if any(c.isspace() or ord(c) < 32 or c == '\\' for c in location):
        raise Problem("订阅跳转地址无效。")
    try:
        target = urljoin(current, location)
        if not valid_link(target):
            raise ValueError
        host = urlsplit(target).hostname
        if _is_local_or_private_host(host):
            raise ValueError
        return target
    except (ValueError, TypeError, UnicodeError):
        raise Problem("订阅跳转地址不受允许（拒绝明文、异常字符或本机/内网地址）。") from None


def valid_link(url):
    try:
        parts = urlsplit(url)
        return (len(url) <= 8192 and parts.scheme == 'https' and bool(parts.hostname)
                and parts.username is None and not parts.fragment and parts.port != 0
                and not any(c.isspace() or ord(c) < 32 or c == '\\' for c in url))
    except (ValueError, TypeError, UnicodeError):
        return False


def _parse_retry_after(value, *, now=None):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r'[0-9]+', text):
        digits = text.lstrip('0') or '0'
        return 3600 if len(digits) > 4 else min(int(digits), 3600)
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    current = time.time() if now is None else now
    try:
        delta = math.ceil(dt.timestamp() - current)
    except (OverflowError, OSError, ValueError):
        return None
    return min(delta, 3600) if delta > 0 else 0


def download_problem_info(exc):
    # requests errors can contain the full secret URL, redirect or response body.
    cause = exc
    for _ in range(8):
        if isinstance(cause, ssl.SSLCertVerificationError):
            return ("订阅网站证书验证失败。请核对系统时间和订阅地址，或导入 FlClash 已有副本。", 'tls_cert', False)
        if isinstance(cause, socket.gaierror):
            return ("无法解析订阅域名。请检查网络和 DNS，或导入 FlClash 已有副本。", 'dns_error', True)
        if isinstance(cause, ssl.SSLEOFError):
            return ("HTTPS 握手时连接中断。请稍后重试，或点「导入已有副本」使用本机缓存。", 'tls_eof', True)
        if not isinstance(cause, BaseException):
            break
        cause = cause.__cause__ or cause.__context__
    if isinstance(exc, requests.exceptions.SSLError):
        return ("无法建立安全的 HTTPS 连接。请核对订阅地址，或导入 FlClash 已有副本。", 'tls_error', False)
    if isinstance(exc, requests.Timeout):
        return ("订阅服务器响应超时。请稍后重试，或导入 FlClash 已有副本。", 'timeout', True)
    if isinstance(exc, requests.ConnectionError):
        return ("无法连接订阅服务器。请检查网络，或导入 FlClash 已有副本。", 'connection_error', True)
    return ("订阅下载未完成。请检查链接格式，或导入 FlClash 已有副本。", 'download_error', False)


def download_problem(exc):
    return download_problem_info(exc)[0]


def fetch(link):
    try:
        with requests.Session() as client:
            client.trust_env = False
            url = link.strip()
            for _ in range(4):
                if not valid_link(url):
                    raise Problem("订阅跳转地址无效，已停止下载。" if _ else "请输入完整的 HTTPS 订阅链接。")
                with client.get(url, stream=True, timeout=(9, 15), allow_redirects=False,
                                headers={'User-Agent': 'clash.meta/1.19.34', 'Accept-Encoding': 'identity'}) as res:
                    if res.is_redirect:
                        url = checked_redirect(url, res.headers.get('Location', ''))
                        continue
                    if res.status_code != 200:
                        status = res.status_code
                        retryable = status == 429 or status >= 500
                        headers = getattr(res, 'headers', None) or {}
                        raw_ra = headers.get('Retry-After') if hasattr(headers, 'get') else None
                        retry_after = _parse_retry_after(raw_ra) if retryable else None
                        code = ('rate_limited' if status == 429 else
                                'server_error' if status >= 500 else f'http_{status}')
                        wait_hint = f"请在 {retry_after} 秒后重试。" if retry_after else "请稍后重试。"
                        hint = ("请核对订阅权限或有效期。" if status in (401, 403) else
                                "请确认订阅链接是否已更换。" if status in (404, 410) else
                                f"请求太频繁，{wait_hint}" if status == 429 else
                                f"服务暂时不可用，{wait_hint}" if status >= 500 else "请核对链接。")
                        raise Problem(f"订阅服务器返回 HTTP {status}。{hint}",
                                      code=code, status=status, retry_after=retry_after, retryable=retryable)
                    # iter_content yields decoded bytes. Compare only an identity
                    # response with a wire length, including on older urllib3.
                    length = res.headers.get('Content-Length')
                    expected = None
                    if (isinstance(length, str) and not res.headers.get('Transfer-Encoding')
                            and res.headers.get('Content-Encoding', '').strip().lower() in ('', 'identity')):
                        if not re.fullmatch('[0-9]+', length.strip()):
                            raise Problem("订阅响应长度无效，已停止下载。")
                        digits = length.strip().lstrip('0') or '0'
                        if len(digits) > len(str(LIMIT)) or int(digits) > LIMIT:
                            raise Problem("订阅不能超过 8 MB。")
                        expected = int(digits)
                    raw = bytearray()
                    started = time.monotonic()
                    for part in res.iter_content(32768):
                        if time.monotonic() - started > 45:
                            raise Problem("订阅下载超时，请稍后重试。", code='timeout', retryable=True)
                        if len(raw) + len(part) > LIMIT:
                            raise Problem("订阅不能超过 8 MB。")
                        raw.extend(part)
                    if expected is not None and len(raw) != expected:
                        raise Problem("订阅下载不完整，请重试。", code='download_error', retryable=True)
                    if not raw:
                        raise Problem("服务器返回了空订阅，请核对链接和有效期。")
                    if raw[:256].lstrip().lower().startswith((b'<!doctype html', b'<html')):
                        raise Problem("收到的是网页。请复制订阅下载链接，或导入 FlClash 已有副本。")
                    return bytes(raw), res.headers.get('Subscription-Userinfo', '')
            raise Problem("重定向次数过多，请使用原始订阅链接。")
    except (requests.RequestException, ValueError, UnicodeError, OSError) as exc:
        msg, code, retryable = download_problem_info(exc)
        raise Problem(msg, code=code, retryable=retryable) from None


def usage(header):
    tokens = {name: int(value) for name, value in re.findall(
        r'(?:^|;)\s*(expire|total|upload|download)\s*=\s*(\d{1,15})(?=\s*(?:;|$))', header or '')}
    used = sum(tokens.get(k, 0) for k in ('upload', 'download')) if tokens.keys() & {'upload', 'download'} else None
    expires = tokens.get('expire') or None
    if expires and expires > 253402300799:
        expires = None
    return dict(used=used, total=tokens.get('total') or None, expires=expires)


class Sources:
    def __init__(self, root):
        self.folder = Path(root) / 'sources'
        self.index = self.folder / 'index.bin'
        self.backup = self.folder / 'index.recovery.bin'
        self.sync_marker = self.folder / 'index.unsynced'
        self._legacy_digests = {}
        self._wg_evidence = {}
        self._groups_cache = None
        self.data = dict(active=None, items=[])
        self.recovery_required = False
        self.backup_warning = ''
        self._stamp = None
        with _CATALOG_LOCK:
            self._load()

    def _load(self):
        try:
            raw = self._current()
            if raw is None:
                if not self.backup.exists() and not any(self.folder.glob('*.source')):
                    return
                raise Problem('订阅目录缺失。')
            self._stamp = hashlib.sha256(raw).digest()
            self.data = self._parse(raw)
        except (OSError, Problem, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            # Never infer deletion from a missing, unreadable, or partial index.
            self.recovery_required = True
            return
        self._finish_sync(raw)

    def _current(self):
        from local_provider import plain_path
        folder = self.folder.absolute()
        while not os.path.lexists(folder) and folder != folder.parent:
            folder = folder.parent
        if folder.anchor.startswith('\\\\') or (folder != folder.parent and not plain_path(Path(folder.anchor), folder)):
            raise Problem('订阅目录不能使用链接或重定向路径。')
        for path in (self.index, self.backup, self.sync_marker):
            if os.path.lexists(path):
                try:
                    _plain_stat(path.absolute())
                except ValueError:
                    raise Problem('订阅索引不能使用链接或重定向路径。') from None
        try:
            return self.index.read_bytes()
        except FileNotFoundError:
            return None

    def _unchanged(self):
        raw = self._current()
        if (None if raw is None else hashlib.sha256(raw).digest()) != self._stamp:
            raise Problem('订阅目录已从外部改变。请重新打开软件，避免覆盖其他修改。')
        return raw

    def _parse(self, raw):
        data = json.loads(seal(raw, decrypt=True))
        ids, blobs, labels = set(), set(), set()
        def valid(ok):
            if not ok:
                raise Problem('订阅目录异常，原文件已保留。')
        def mapping(d):
            return isinstance(d, dict) and all(isinstance(k, str) and isinstance(v, str)
                                                for k, v in d.items())
        valid(isinstance(data['items'], list))
        for i, item in enumerate(data['items'], 1):
            item.setdefault('number', i)
            self.file(item)
            if 'blob_sha256' in item:
                valid(isinstance(item['blob_sha256'], str) and re.fullmatch('[0-9a-f]{64}', item['blob_sha256']))
            if 'rollback' in item:
                previous = item['rollback']
                valid(isinstance(previous, dict) and re.fullmatch('[0-9a-f]{64}', previous['sha256'])
                      and mapping(previous['picks']))
                Subscription(**previous['usage'])
            if 'profile_id' in item:
                valid(type(item['profile_id']) is int and 0 <= item['profile_id'] < 2**63)
            for field in ('provider_key', 'cache_root'):
                if field in item:
                    valid(isinstance(item[field], str) and re.fullmatch('[0-9a-f]{64}', item[field]))
            valid(not ('provider_key' in item and item['web']))
            valid('cache_root' not in item or 'profile_id' in item)
            if 'display_parent' in item:
                valid(not item['web'] and type(item['display_parent']) is int and item['display_parent'] != item['id'])
            valid(type(item['id']) is int and item['id'] not in ids and
                  type(item['number']) is int and item['number'] > 0 and item['number'] not in labels
                  and item['blob'] not in blobs and isinstance(item['name'], str)
                  and type(item['count']) is int and type(item['web']) is bool
                  and isinstance(item['usage'], dict) and mapping(item['picks']))
            Subscription(**item['usage'])
            if 'names' in item:
                valid(isinstance(item['names'], list) and all(isinstance(n, str) for n in item['names']))
            ids.add(item['id'])
            blobs.add(item['blob'])
            labels.add(item['number'])
        # All fallback blobs may be unavailable. Keep the remaining rows
        # manageable without implicitly selecting a damaged subscription.
        valid(data['active'] is None or type(data['active']) is int and data['active'] in ids)
        mix = data.get('mix', {})
        valid(isinstance(mix, dict))
        if mix:
            selected = mix['ids']
            valid(isinstance(selected, list) and selected and all(type(i) is int for i in selected)
                  and len(set(selected)) == len(selected)
                  and selected[0] == data['active'] and not set(selected) - ids
                  and mapping(mix.get('picks', {})) and isinstance(mix.get('excluded', {}), dict))
            for field in ('excluded', 'missing_selected'):
                entries = mix.get(field, {})
                valid(isinstance(entries, dict))
                for names in entries.values():
                    valid(isinstance(names, list) and all(isinstance(n, str) for n in names))
        from .resident import validate
        validate(data, ids)
        valid(isinstance(data.get('retired', []), list))
        for key in data.get('retired', []):
            self.file(dict(blob=key))
            valid(key not in blobs)
        return data

    def _mirror(self, raw):
        try:
            if not self.backup.is_file() or self.backup.read_bytes() != raw:
                atomic(self.backup, raw)
            if self.sync_marker.exists():
                self.sync_marker.unlink()
            self.backup_warning = ''
        except OSError:
            # The primary is already committed. Do not roll back a published blob.
            self.backup_warning = '订阅已保存，但恢复副本未同步。请检查可用空间和写入权限。'

    @property
    def sync_status(self):
        """A failed mirror is a maintenance task, never a failed primary commit."""
        retired = self.data.get('retired', ())
        count = sum(os.path.lexists(self.file(dict(blob=k)).with_suffix(ext))
                    for k in retired for ext in ('.source', '.previous'))
        age = max(0, int(time.time()) - self.data.get('retired_since', int(time.time())))
        return dict(pending=bool(self.backup_warning or count), warning=self.backup_warning,
                    retained_files=count, age_seconds=age, review_required=bool(count and age >= 7 * 86400))

    def retry_recovery_sync(self, *, collect_unreferenced=False):
        """Explicit retry. Never discard the last usable recovery copy, even after a week."""
        with _CATALOG_LOCK:
            if self.recovery_required or self.revision is None:
                raise Problem('请先核对并恢复订阅目录。')
            self._finish_sync(self._unchanged(), collect_unreferenced=collect_unreferenced)
            return self.sync_status

    def _finish_sync(self, raw, *, collect_unreferenced=False):
        try:
            if self._unchanged() != raw:
                raise Problem('主目录已变化。')
            self._mirror(raw)
            protected = set()
            if self.backup_warning:
                if not collect_unreferenced and not self.sync_status['review_required']:
                    return
                # Bound growth during a long outage. Keep every blob still in
                # the last readable mirror. Unknown ownership forbids collection.
                backup = self.backup.read_bytes()
                protected = {row['blob'] for row in self._parse(backup)['items']}
            else:
                backup = raw
            if self.backup.read_bytes() != backup or self._unchanged() != raw:
                raise Problem('恢复副本已变化。')
            for key in self.data.get('retired', ()):
                if key not in protected and not self._cleanup_blob(dict(blob=key)):
                    self.backup_warning = self.backup_warning or '恢复副本已同步，旧订阅文件被占用，待重试清理。'
        except Exception:
            # No exception from a post-commit observer can cause save() to
            # remove the new blob or make a live installer undo a published bank.
            self.backup_warning = '订阅已保存，恢复副本待核对。请检查可用空间和写入权限后重试。'


    def _publish(self, data):
        raw = seal(json.dumps(data, ensure_ascii=False).encode('utf8'))
        self._unchanged()
        # If a crash or full disk leaves an older mirror with the same set of
        # files but obsolete choices, do not offer it as a complete recovery.
        marker = hashlib.sha256(raw).hexdigest().encode('ascii')
        was_synced = not self.sync_marker.exists()
        atomic(self.sync_marker, marker)
        try:
            self._unchanged()
            atomic(self.index, raw)
        except OSError:
            # replace_staged may already have published the primary when
            # staging cleanup reports a sharing violation.
            try:
                installed = self._current() == raw
            except (OSError, Problem):
                installed = False
            if not installed:
                try:
                    if (was_synced and self.sync_marker.read_bytes() == marker
                            and self._unchanged() == self.backup.read_bytes()):
                        self.sync_marker.unlink()
                except (OSError, Problem):
                    pass
                raise
        self._stamp = hashlib.sha256(raw).digest()
        self._remembered_revision = None
        self.data = data
        self.recovery_required = False
        self._finish_sync(raw)

    def recovery_plan(self):
        """Read only. The confirmation is bound to the inspected backup and files."""
        self._unchanged()
        if not self.recovery_required:
            raise Problem('当前订阅目录无需恢复。')
        paths = sorted(p for p in self.folder.glob('*.source')
                       if re.fullmatch('[0-9a-f]{32}', p.stem) and p.is_file() and not p.is_symlink())
        files = tuple((p.stem, p.stat().st_mtime_ns, p.stat().st_size) for p in paths)
        try:
            raw = self.backup.read_bytes()
        except FileNotFoundError:
            raw = None
        stamp = None if raw is None else hashlib.sha256(raw).digest()
        if raw is not None and not self.sync_marker.exists():
            try:
                data = self._parse(raw)
                present = {key for key, _, _ in files}
                active = {p['blob'] for p in data['items']}
                # Extra files do not invalidate a nonempty, synced catalog.
                if active <= present and (active or present <= set(data.get('retired', []))):
                    return 'mirror', stamp, files, len(active)
            except (Problem, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                pass
        return 'manual', stamp, files, len(files)

    def restore_index(self, plan, inspect=None, *, empty=False):
        if plan != self.recovery_plan():
            raise Problem('文件已有变化，请再核对一次后恢复。')
        method, _, files, _ = plan
        if empty:
            data = dict(items=[], active=None)
        elif method == 'mirror':
            raw = self.backup.read_bytes()
            if hashlib.sha256(raw).digest() != plan[1]:
                raise Problem('恢复副本已变化，请重新核对。')
            data = self._parse(raw)
            for item in data['items']:
                self.read(item)
        else:
            if not files or inspect is None:
                raise Problem('没有可读取的本地副本。原文件已保留。')
            items = []
            for i, (key, _, _) in enumerate(files, 1):
                link, raw, digest = self._read_blob(dict(blob=key))
                nodes = list(inspect(raw))
                if not nodes:
                    raise Problem('有副本缺少可用节点，未重建目录。')
                number = secrets.randbelow(2_000_000_000) + 1
                while any(item['id'] == number for item in items):
                    number = secrets.randbelow(2_000_000_000) + 1
                items.append(dict(names=nodes, number=i, name=f'恢复的订阅 {i}', id=number,
                                  blob=key, blob_sha256=digest, count=len(nodes),
                                  web=bool(link), usage=usage(''),
                                  picks={}, updated=0))
            data = dict(items=items, active=items[0]['id'])
        with _CATALOG_LOCK:
            if plan != self.recovery_plan():
                raise Problem('核对时文件发生变化，请重新恢复。')
            for name, raw in [('index', self._unchanged()),
                              ('recovery', self.backup.read_bytes() if plan[1] is not None else None)]:
                if raw is not None:
                    atomic(self.folder / f'{name}-{secrets.token_hex(8)}.bak', raw)
            self._publish(data)
        if empty:
            return '已建立空目录，旧文件仍保留在本机。可重新导入订阅。'
        return f"已恢复 {len(self.items)} 份订阅。请先核对选择，再连接。"

    @property
    def items(self):
        return self.data['items']

    @property
    def source_groups(self):
        from .source_groups import SourceGroups, group_sources, wg_nodes
        rows = self.items
        if self._groups_cache and self._groups_cache[0] is rows:
            return self._groups_cache[1]
        groups = SourceGroups()
        if rows:
            for p in rows:
                if not p.get('names'):
                    # A legacy row will be indexed later without a blob change.
                    # Do not cache negative evidence before its names are known.
                    continue
                if p['blob'] in self._wg_evidence:
                    continue
                try:
                    # Older indexes carry no configuration fingerprints. Never infer
                    # that an unreadable copy belongs to a similarly named source.
                    self._wg_evidence[p['blob']] = wg_nodes(self.read(p)[1], p.get('names', ()))
                except (OSError, Problem):
                    return SourceGroups()
            groups = group_sources(rows, self._wg_evidence)
        self._groups_cache = rows, groups
        return groups

    @property
    def display_groups(self):
        return self.source_groups.with_manual(self.items)

    @property
    def display_items(self):
        return self.display_groups.items(self.items)

    def group_provider(self, local, parent=None, *, settings=None):
        """Explicit, reversible grouping. Never modify a payload, mix or routing ID."""
        revision = self.revision
        if (local not in self.items or local['web']
                or (not local.get('provider_key') and 'profile_id' in local)
                or any(p.get('display_parent') == local['id'] for p in self.items)):
            raise Problem('请选择尚未归组的本地来源。')
        changed = dict(local)
        if parent is None:
            changed.pop('display_parent', None)
        elif (parent not in self.items or parent == local or parent.get('provider_key')
              or parent.get('display_parent') or local['id'] in self.source_groups.owners):
            raise Problem('目标订阅或本地来源已变化，请重新选择。')
        else:
            changed['display_parent'] = parent['id']
        if changed != local:
            from .pair_policy import verify_catalog
            rows = [changed if p == local else p for p in self.items]
            verify_catalog(settings, self, rows, self.selected, self.mix.get('excluded', {}), self.picks)
            self.commit(rows, self.data['active'], expected=revision)
        return changed

    @property
    def active(self):
        return next((p for p in self.items if p['id'] == self.data['active']), None)

    def file(self, item):
        key = item['blob']
        if not re.fullmatch('[0-9a-f]{32}', key):
            raise Problem("订阅文件索引异常。")
        return self.folder / (key + '.source')

    def _read_blob(self, item, *, previous=False):
        try:
            path = self.file(item).absolute()
            if previous:
                path = path.with_suffix('.previous')
            encrypted = _read_checked(path, _plain_stat(path), LIMIT + 65536)
        except (OSError, ValueError, RuntimeError):
            raise Problem('无法读取订阅文件，请检查文件是否存在及访问权限。') from None
        digest = hashlib.sha256(encrypted).hexdigest()
        expected = item['rollback']['sha256'] if previous else item.get('blob_sha256', digest)
        if expected != digest:
            raise Problem('订阅文件与目录不匹配，请恢复对应文件或重新导入。')
        try:
            header, raw = seal(encrypted, decrypt=True).split(b'\0', 1)
            link = header.decode('utf8')
        except ValueError:
            raise Problem('订阅文件格式异常，请恢复原文件或重新导入。') from None
        if (not 8 <= len(raw) <= LIMIT or (link and not valid_link(link))
                or item.get('web', bool(link)) != bool(link)):
            raise Problem('订阅文件内容无效，请恢复原文件或重新导入。')
        # Older encrypted catalogs and recovery copies predate the import guard.
        from .source_groups import check_aliases
        check_aliases(raw)
        return link, raw, digest

    def read(self, item):
        link, raw, digest = self._read_blob(item)
        self._last_blob_digest = (item['blob'], raw, digest)
        if 'blob_sha256' not in item:
            self._legacy_digests[item['blob']] = digest
        return link, raw

    def previous_version(self, item):
        if item not in self.items or not item.get('rollback'):
            raise Problem('此订阅没有可回退的上一版。')
        self._unchanged()
        link, raw, _ = self._read_blob(item, previous=True)
        if link != self.read(item)[0]:
            raise Problem('上一版来源不符，请重新核对。')
        return raw

    def _stage_previous(self, old, item, original):
        path = self.file(old).absolute()
        data = _read_checked(path, _plain_stat(path), LIMIT + 65536)
        digest = hashlib.sha256(data).hexdigest()
        if digest != old.get('blob_sha256', self._legacy_digests.get(old['blob'])):
            raise Problem('原订阅已变化，未覆盖。')
        meta = dict(sha256=digest, usage=old['usage'], picks=old['picks'])
        if 'cached_at' in old:
            meta['cached_at'] = old['cached_at']
        item['rollback'] = meta
        atomic(self.file(item).with_suffix('.previous'), data)
        if self._read_blob(item, previous=True)[1] != original:
            raise Problem('未通过上一版副本校验，已保留原订阅。')

    @property
    def mix(self):
        return self.data.get('mix') or {}

    @property
    def revision(self):
        with _CATALOG_LOCK:
            return getattr(self, '_stamp', None)

    @property
    def live_revision(self):
        """For an already running UI only. File and edit guards always use revision."""
        with _CATALOG_LOCK:
            saved = getattr(self, '_remembered_revision', None)
            return saved if saved is not None else self.revision

    def verify_node(self, source_id, name, inspect):
        item = next((p for p in self.items if p['id'] == source_id), None)
        if not item or source_id not in self.selected:
            raise Problem('来源未启用，请先应用勾选。')
        _, raw, digest = self._read_blob(item)
        names = set(inspect(raw))
        if name not in names or names != set(item.get('names', ())):
            raise Problem('实际节点与目录不一致，请更新订阅后重新选择。')
        # A local probe can take several seconds. Recheck both files before saving.
        self._unchanged()
        self._read_blob(dict(item, blob_sha256=digest))
        if 'blob_sha256' not in item:
            self._legacy_digests[item['blob']] = digest

    @property
    def resident_ids(self):
        return tuple(self.data.get('resident_ids', ()))

    @property
    def selected(self):
        return tuple(self.mix.get('ids', ())) or ((self.active['id'],) if self.active else ())

    @property
    def picks(self):
        return self.mix.get('picks', {}) if self.mix else (self.active or {}).get('picks', {})

    def commit(self, items, active, *, mix=None, expected=_UNSET, residents=None, temporary=False, cleared=(),
               confirmed=None):
        with catalog_guard(self, expected):
            self._commit(items, active, mix, residents, temporary=temporary, cleared=cleared, confirmed=confirmed)

    def _commit(self, items, active, mix, residents=None, *, temporary=False, cleared=(), confirmed=None):
        ids = {p['id'] for p in items}
        if (len(ids) != len(items) or any(type(i) is not int for i in ids)
                or active is not None and (type(active) is not int or active not in ids)):
            raise Problem('订阅目录已变化，请重新选择。')
        data = dict(items=items, active=active)
        if mix is None:
            mix = self.mix if active == self.data['active'] else {}
        if mix:
            if (not mix.get('ids') or any(type(i) is not int for i in mix['ids'])
                    or active != mix['ids'][0] or len(set(mix['ids'])) != len(mix['ids'])
                    or set(mix['ids']) - ids):
                raise Problem("请先在「全部节点」取消勾选这份订阅，再删除。")
            selected = {str(i) for i in mix['ids']}
            data['mix'] = dict(mix, excluded={k:v for k,v in mix.get('excluded', {}).items()
                                              if k in selected and v})
        if self.recovery_required:
            raise Problem('请先在「连接与订阅」恢复目录。原文件已保留。')
        from .resident import preserve
        preserve(self, data, ids, residents, temporary=temporary, cleared=cleared, confirmed=confirmed)
        # Only previously indexed, explicitly retired blobs may be collected.
        active_keys = {p['blob'] for p in items}
        retired = {p['blob'] for p in self.items} - active_keys
        retired.update(k for k in self.data.get('retired', ()) if k not in active_keys and any(
            os.path.lexists(self.file(dict(blob=k)).with_suffix(ext)) for ext in ('.source', '.previous')))
        if retired:
            data['retired'] = sorted(retired)
            prior = self.data.get('retired_since')
            data['retired_since'] = (prior if type(prior) is int and retired.intersection(
                self.data.get('retired', ())) else int(time.time()))
        self._publish(data)

    @staticmethod
    def _node_index(digest, names):
        return hashlib.sha256(json.dumps([digest, sorted(names)], ensure_ascii=False).encode()).hexdigest()

    def _validated_candidate(self, row, inspect=None):
        """Bind a verified payload to the exact index of names used for selection."""
        from monitor import valid_snapshot_name
        _, raw = self.read(row)
        has_folder = hasattr(self, 'folder')
        if has_folder:
            last = getattr(self, '_last_blob_digest', None)
            if last is not None and last[0] == row['blob'] and last[1] == raw:
                digest = last[2]
            else:
                _, fresh_raw, digest = self._read_blob(row)
                if fresh_raw != raw:
                    raise Problem('订阅文件已变化，请刷新后重选。')
        else:
            digest = row.get('blob_sha256') or hashlib.sha256(raw).hexdigest()
        listed = row.get('names')
        count = row['count'] if has_folder or 'count' in row else (len(listed) if listed is not None else 0)
        if type(count) is not int or count < 1 or (listed is not None and (
                len(listed) != count or len(set(listed)) != count
                or not all(valid_snapshot_name(n) for n in listed))):
            raise Problem('订阅节点名称、数量或唯一性与目录不符。')
        if 'blob_sha256' not in row and any(
                p['id'] != row['id'] and p.get('blob_sha256') == digest for p in self.items):
            raise Problem('旧订阅文件与其他来源重合，无法确认原来源。')
        proof = row.get('node_index_sha256')
        if proof and listed and proof != self._node_index(digest, listed):
            raise Problem('订阅节点目录与已核验的文件不匹配。')
        if not proof and listed and 'blob_sha256' in row and b'proxies' in raw:
            # Older rows have no independent index binding. For plain Clash
            # providers verify the actual names without starting the kernel.
            import yaml
            from .source_groups import UniqueLoader
            try:
                parsed = yaml.load(raw, Loader=UniqueLoader)
                actual = [entry['name'] for entry in parsed['proxies']]
                if len(actual) != count or set(actual) != set(listed):
                    raise Problem('订阅节点目录与实际文件不匹配。')
            except (yaml.YAMLError, ValueError, RecursionError, KeyError, TypeError, AttributeError):
                if not inspect:
                    raise Problem('无法核对订阅中的实际节点，请刷新后重试。') from None
                actual = list(inspect(raw) or ())
                if len(actual) != count or set(actual) != set(listed):
                    raise Problem('订阅节点目录与实际文件不匹配。')
        # A digest and the names persisted by a successful import are
        # sufficient for an unchanged payload. A partial legacy row is not.
        names = listed
        if not listed or (has_folder and 'blob_sha256' not in row):
            names = list(inspect(raw) or ()) if inspect else []
            if (len(names) != count or len(set(names)) != count
                    or not all(valid_snapshot_name(n) for n in names)
                    or (listed and set(names) != set(listed))):
                raise Problem('无法核对旧订阅的节点，已保留原选择。请核对文件或重新导入。')
        if set(row.get('picks', {}).values()) - set(names):
            raise Problem('订阅保存的选点不在实际节点中。')
        return dict(row, names=names, blob_sha256=digest, node_index_sha256=self._node_index(digest, names))

    def _recheck_candidate(self, row):
        if hasattr(self, 'folder') and self._read_blob(row)[2] != row['blob_sha256']:
            raise Problem('订阅文件已变化，请刷新后重选。')


    def select(self, item, *, inspect=None, settings=None, check=None, temporary=False):
        from copy import copy
        from .poolset import validate_transition
        revision = self.revision
        if item not in self.items:
            raise Problem("订阅已变动，请重新选择。")

        def checked(row):
            if row != item and (row['id'] not in self.selected or row.get('names')):
                return row
            return self._validated_candidate(row, inspect)

        # Old indexes may need names on both sides. Stage them without publishing.
        rows = [checked(row) for row in self.items]
        previous = copy(self)
        previous.data = dict(self.data, items=rows)
        from .poolset import returning_picks
        from .pair_policy import verify_catalog
        before, after = validate_transition(previous, rows, [item['id']], {}, settings)
        picks = returning_picks(previous, item, before, after, settings)
        verify_catalog(settings, previous, rows, [item['id']], {}, picks)
        rows = [dict(p, picks=picks) if p['id']==item['id'] else p for p in rows]
        if check:
            check()
        self._recheck_candidate(next(p for p in rows if p['id'] == item['id']))
        self.commit(rows, item['id'], mix={}, expected=revision, temporary=temporary)

    def _cleanup_blob(self, item):
        self._wg_evidence.pop(item['blob'], None)
        try:
            self.file(item).with_suffix('.previous').unlink(missing_ok=True)
            self.file(item).unlink(missing_ok=True)
        except OSError:
            # The index commit already succeeded. A locked cache file is an
            # orphan that Sources.__init__ collects on the next start; it must
            # never make a completed delete/refresh look like a failed action.
            return False
        return True

    def rename(self, item, name):
        """Only change the catalog caption. Never rewrite the underlying provider."""
        revision = self.revision
        if item not in self.items:
            raise Problem('订阅已变化，请重新选择。')
        clean = ' '.join(name.split())
        if not clean or _display_name(clean, 0, not item.get('web')) != clean:
            raise Problem('请用 1 到 40 个字的名称，可用中文、字母、数字和短横线。请勿填写链接或密钥。')
        if clean == item['name']:
            return item
        renamed = dict(item, name=clean)
        self.commit([renamed if p == item else p for p in self.items], self.data['active'], expected=revision)
        return renamed

    @staticmethod
    def _protect_origin(item, settings, remaining=()):
        """A restored policy can refer to a source outside the current selection."""
        from .policy_scope import STAMP, fingerprint
        suffix = f" 〔{item['number']}〕"
        for policy in getattr(settings, 'group_policies', {}).values():
            pin = policy.get('pinned_node')
            proof = policy.get(STAMP)
            if not pin or not proof:
                continue
            for raw in {pin, pin.removesuffix(suffix)}:
                if raw not in remaining and proof == fingerprint(pin, (item['id'], raw)):
                    raise Problem('此订阅包含原先锁定的节点，请先核对来源或解除锁定。')

    def delete(self, item, *, settings=None, check=None, inspect=None):
        revision = self.revision
        if item not in self.items:
            raise Problem('订阅已变化，请重新选择。')
        from .pair_policy import bindings
        if item == self.active and bindings(settings):
            raise Problem('当前订阅有同机备用。请先解除对应组的绑定，再删除订阅。')
        if item == self.active and any(policy.get('pinned_node') for policy in
                                       getattr(settings, 'group_policies', {}).values()):
            raise Problem('当前订阅含锁定节点。请先解除对应组的锁定，再删除。')
        if self.mix and item['id'] in self.selected:
            raise Problem("请先在「全部节点」取消勾选这份订阅，再删除。")
        self._protect_origin(item, settings)
        items = [p for p in self.items if p != item]
        items = [{k:v for k,v in p.items() if k != 'display_parent'}
                 if p.get('display_parent') == item['id'] else p for p in items]
        active = self.active
        mix = None
        if item == active:
            from .resident import fallback_mix
            active = None
            from .pair_policy import verify_catalog
            from .poolset import outline
            for index, row in enumerate(items):
                try:
                    candidate = self._validated_candidate(row, inspect)
                    proposal = fallback_mix(self, candidate)
                    excluded = proposal.get('excluded', {})
                    picks = proposal.get('picks', candidate['picks'])
                    _, origins = outline([candidate], [candidate['id']], excluded)
                    if not origins or set(picks.values()) - origins.keys():
                        continue
                    verify_catalog(settings, self, [candidate], [candidate['id']], excluded, picks)
                    self._recheck_candidate(candidate)
                except (Problem, OSError, ValueError, KeyError, TypeError):
                    continue
                items[index] = active = candidate
                mix = proposal
                break
            if active and settings is not None and self.picks:
                from .policy_scope import staged_groups
                from .policy_scope import SelectionOperation, retain_only
                from .preflight import verify_mix_resume
                if any(retain_only(settings, g, SelectionOperation.INCREMENTAL) for g in self.picks):
                    raise Problem('删除会移除已暂停组的原节点，请先明确切换主订阅或预选节点。')
                verify_mix_resume(settings, self.picks, {}, groups=staged_groups(self))
        if check:
            check()
        if item == self.active and active:
            self._recheck_candidate(active)
        self.commit(items, active and active['id'], mix=mix, expected=revision)

    @staticmethod
    def _snapshot_metadata(item, snapshot):
        item.update(cached_at=snapshot.modified, profile_id=snapshot.identity)
        if snapshot.root_key:
            item['cache_root'] = snapshot.root_key
        if snapshot.usage:
            item['usage'] = dict(snapshot.usage)
        if getattr(snapshot, 'provider_key', None):
            item['provider_key'] = snapshot.provider_key

    def refresh_metadata(self, old, header, *, snapshot=None, check=None, expected=_UNSET):
        """A byte-identical download needs no new identity or live group writes."""
        revision = self.revision if expected is _UNSET else expected
        if old not in self.items:
            raise Problem("订阅已变化，请重新选择。")
        fresh = dict(old, updated=int(time.time()))
        if snapshot is None:
            fresh.pop('cached_at', None)
        elif snapshot.matches(old) and not old['web'] and not snapshot.online:
            self._snapshot_metadata(fresh, snapshot)
        else:
            raise Problem('本地副本来源不符，已保留原订阅。')
        if (header or '').strip():
            fresh['usage'] = usage(header)
        if check:
            check()
        self.commit([fresh if p == old else p for p in self.items], self.data['active'], expected=revision)
        return fresh

    def save(self, name, link, raw, header, inspect, old=None, *, snapshot=None,
             activate=True, install=None, settings=None, preview=False, rollback=False, review=None,
             check=None):
        from .source_groups import check_aliases, wg_nodes
        from .subscription_update import Review, review as build_review, ssh_changes
        if self.recovery_required:
            raise Problem('请先恢复订阅目录。')
        if review is not None and (preview or type(review) is not Review or not old or review.rollback != rollback):
            raise Problem('操作与已确认的预检不符。')
        if (preview or rollback) and (not old or not old.get('names')):
            raise Problem('请先刷新原订阅的节点列表。')
        if not 8 <= len(raw) <= LIMIT or '\0' in link:
            raise Problem("订阅为空或过大，请导入小于 8 MB 的节点列表。")
        if (link and not valid_link(link)) or (snapshot is not None and snapshot.online != bool(link)):
            raise Problem('订阅地址与来源不符，请重新核对。')
        revision = self.revision
        if old is not None:
            if old not in self.items:
                raise Problem('订阅已变化，请刷新后重新选择。')
            original_link, original = self.read(old)
            # Older callers omit an unchanged URL. Never erase it or accept a
            # different one. A local snapshot may not supply online data.
            if not link and snapshot is None:
                link = original_link
            bound = 'profile_id' in old or 'provider_key' in old
            if rollback and (snapshot is not None or raw != self.previous_version(old)):
                raise Problem('回退副本已变化，请重新核对。')
            if (link != original_link or (not link and bound and snapshot is None and not rollback)
                    or (snapshot is not None and (link or not snapshot.matches(old)))):
                raise Problem('更新来源与原订阅不符，已保留原订阅。')
            if not preview and snapshot is not None and raw == original and old.get('names') and old.get('blob_sha256'):
                if review is not None and review.unpack(
                        self, old, names=old['names'], original=original) != (raw, header):
                    raise Problem('操作与已确认的预检不符。')
                return self.refresh_metadata(old, '', snapshot=snapshot, check=check, expected=revision)
        elif snapshot is not None and any(snapshot.matches(row) for row in self.items):
            raise Problem('已保存此来源，请在「连接与订阅」选中原副本并更新。')
        check_aliases(raw)
        nodes = (list(old['names']) if preview and raw == original and old.get('blob_sha256')
                 else list(inspect(raw) or ()))
        if not nodes:
            raise Problem("找不到可用节点。请使用包含 proxies 的 Clash 订阅或节点链接列表。")
        active_single = old is not None and not self.mix and old == self.active
        known = set(nodes)
        if len(known) != len(nodes):
            raise Problem('同一来源内存在重复节点名，请先在原订阅中区分名称。')
        if revision != self.revision:
            raise Problem('校验期间订阅目录已变化，请重新确认。')
        if active_single and set(old['picks'].values()) - known:
            raise Problem('更新移除了选中的节点。已保留原订阅，请先切换节点再更新。')
        next_mix = None
        number = old['id'] if old else secrets.randbelow(2_000_000_000) + 1
        if old is None:
            used_ids = {p['id'] for p in self.items}
            while number in used_ids:
                number = secrets.randbelow(2_000_000_000) + 1
        used = {p.get('number', i) for i, p in enumerate(self.items, 1)}
        number_tag = (old.get('number', self.items.index(old)+1) if old else
                      next(i for i in range(1, len(used)+2) if i not in used))
        item = dict(names=nodes, number=number_tag, name=old['name'] if old else _display_name(name.strip(), len(self.items) + 1, not link), id=number,
                    blob=secrets.token_hex(16), count=len(nodes), web=bool(link), usage=usage(header),
                    picks=old['picks'] if old else {}, updated=int(time.time()))
        if old is not None and not (header or '').strip():
            item['usage'] = dict(old['usage'])
        if old is not None:
            for key in ('profile_id', 'cache_root', 'provider_key', 'display_parent'):
                if key in old:
                    item[key] = old[key]
        if snapshot is not None:
            self._snapshot_metadata(item, snapshot)
        if rollback:
            saved = old['rollback']
            item['usage'] = dict(saved['usage'])
            if 'cached_at' in saved:
                item['cached_at'] = saved['cached_at']
        if old is None:
            # Importing a new row must not silently displace a resident primary.
            activate = activate and not self.mix and not self.resident_ids
            items, active = [*self.items, item], number if activate or not self.active else self.active['id']
            if active == number and self.active and any(
                    p.get('pinned_node') for p in getattr(settings, 'group_policies', {}).values()):
                raise Problem('当前存在锁定节点。请先解除锁定，或仅导入而不切换。')
        else:
            self._protect_origin(old, settings, known)
            items, active = [item if p == old else p for p in self.items], self.data['active']
            # Single-source history is dormant while another source or a mix is in use.
            if not active_single:
                item['picks'] = {g: n for g, n in old['picks'].items() if n in known}
                if rollback:
                    item['picks'] = {**{g:n for g,n in saved['picks'].items() if n in known}, **item['picks']}
            if old['id'] in self.selected and (self.mix or old.get('names')):
                from .poolset import refreshed_mix, validate_transition
                next_mix = refreshed_mix(self, self.mix, item) if self.mix else {}
                validate_transition(self, items, self.selected, next_mix.get('excluded', {}),
                                    settings, refresh=True)
        self._unchanged()
        try:
            evidence = wg_nodes(raw, nodes)
            if preview or (old and not review and old.get('names')):
                before_wg = wg_nodes(original, old['names'])
        except (LookupError, AttributeError):
            # Malformed explicit YAML tags can raise exceptions containing a
            # scalar even before the SSH check runs on a mixed subscription.
            raise Problem('无法安全核对节点配置，请检查订阅内容。') from None
        if preview:
            return build_review(self, old, nodes, raw, header, before_wg, evidence, rollback,
                                original=original)
        if review is not None:
            if review.unpack(self, old, names=nodes, original=original) != (raw, header):
                raise Problem('操作与已确认的预检不符。')
        elif rollback or (old and old['web'] and set(old.get('names', ())) - known):
            raise Problem('更新将移除原有节点，请先预检并确认。')
        elif old and old.get('names') and any(before_wg.get(n) != evidence.get(n)
                                              for n in known.intersection(old['names'])):
            raise Problem('同名 WireGuard 节点发生变化，请先预检并确认。')
        elif old and ssh_changes(original, raw, old.get('names'), known)['changed_ssh']:
            raise Problem('同名 SSH 节点发生变化，请先预检并确认。')
        from .pair_policy import bindings, verify_catalog
        if bindings(settings):
            mix = next_mix if next_mix is not None else self.mix
            primary = next(r for r in items if r['id'] == active)
            verify_catalog(settings, self, items, mix.get('ids') or [active],
                           mix.get('excluded', {}), mix.get('picks', {}) if mix else primary['picks'],
                           replacement=(item, raw))
        path = self.file(item)
        if os.path.lexists(path) or os.path.lexists(path.with_suffix('.previous')):
            raise Problem('本机已有同名文件，未写入。请重试。')
        encrypted = seal(link.encode('utf8') + b'\0' + raw)
        item['blob_sha256'] = hashlib.sha256(encrypted).hexdigest()
        item['node_index_sha256'] = self._node_index(item['blob_sha256'], nodes)
        atomic(path, encrypted)
        published = False
        try:
            if old is not None:
                self._stage_previous(old, item, original)
            # An installer may inspect a prospective catalog before publishing.
            # Key the new evidence only by its fresh blob. Current readers still
            # see the old rows, and _cleanup_blob drops it if staging fails.
            self._wg_evidence[item['blob']] = evidence
            if install is None:
                if check:
                    check()
                self.commit(items, active, mix=next_mix, expected=revision)
            else:
                # Keep the previous encrypted blob until runtime AND index are confirmed.
                def publish(picks):
                    nonlocal published
                    if published or revision != self.revision:
                        raise Problem('订阅目录已变化，未覆盖新的选择。')
                    if next_mix:
                        self.commit(items, active, mix=dict(next_mix, picks=dict(picks)), expected=revision)
                    else:
                        item['picks'] = dict(picks)
                        self.commit(items, active, expected=revision)
                    published = True
                install(item, raw, publish)
                if not published:
                    raise Problem('未确认新节点已生效，已保留原订阅。')
        except Exception:
            if not published:
                self._cleanup_blob(item)
            raise
        return item

    def remember(self, picks, *, group=None):
        # Attach legacy digests only to the selection confirmed by the core.
        from .resident import confirmed_plan
        revision = self.revision
        selected = set(self.selected)
        rows = [dict(p, blob_sha256=self._legacy_digests[p['blob']])
                if p['id'] in selected and 'blob_sha256' not in p and p['blob'] in self._legacy_digests
                else p for p in self.items]
        # An offline preselection confirms one group, not all dormant choices
        # copied from the same row. A controller readback confirms every group.
        confirmed = picks if group is None else {group: picks[group]}
        if not self.active or (rows == self.items and picks == self.picks
                               and confirmed_plan(self.data, confirmed) == self.data.get('previous_mix')):
            return
        key = self.data['active']
        with catalog_guard(self, revision):
            live = self.live_revision
            if self.mix:
                self.commit(rows, key, mix=dict(self.mix, picks=dict(picks)), expected=revision)
            else:
                self.commit([dict(p, picks=dict(picks)) if p['id'] == key else p for p in rows], key,
                            expected=revision, confirmed=confirmed)
            # Writing confirmed, already visible choices does not replace the live node
            # set. An offline preselection or any other publication starts a new scope.
            if group is None:
                self._remembered_revision = live

    def summary(self):
        from .poolset import source_captions, source_label
        snap = self.data
        groups = self.display_groups
        visible = groups.items(snap['items'])
        captions = source_captions(visible)
        selected = {groups.owner(k) for k in snap.get('mix',{}).get('ids',())}
        active = groups.owner(snap['active'])
        # The home date list is not a provider inventory. Keep each real
        # subscription with its own timestamp, and summarize file providers once.
        files = [p for p in visible if p.get('provider_key')]
        rows = [Profile(p['id'], captions[source_label(p)]+(' · 已勾选' if p['id'] in selected else ''),
                        Subscription(**p['usage']), not p['web']) for p in visible if not p.get('provider_key')]
        if files:
            ids = {p['id'] for p in files}
            picked = len(ids & (selected or {active}))
            label = (captions[source_label(files[0])] if len(files) == 1 else f'{len(files)} 个本地来源')
            if picked:
                label += f' · 已选 {picked} 个'
            rows.append(Profile(active if active in ids else files[0]['id'], label, Subscription(), True))
        return Subscriptions(next((p for p in rows if p.identity == active), None),
                             tuple(p for p in rows if p.identity != active))

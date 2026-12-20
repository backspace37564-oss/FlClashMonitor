"""Local-only Windows subscription storage. Never log source strings or response bodies."""
import ctypes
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
import tempfile
import time
from urllib.parse import urljoin, urlsplit

import requests

from subscription_summary import Profile, Subscription, Subscriptions, _display_name

LIMIT = 8 * 1024 * 1024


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
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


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
    if re.fullmatch(r'\d+', text):
        seconds = int(text)
        return min(seconds, 3600) if seconds > 0 else 0
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    current = time.time() if now is None else now
    delta = math.ceil(dt.timestamp() - current)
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
                        url = urljoin(url, res.headers['Location'])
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
                    raw = bytearray()
                    started = time.monotonic()
                    for part in res.iter_content(32768):
                        if time.monotonic() - started > 45:
                            raise Problem("订阅下载超时，请稍后重试。", code='timeout', retryable=True)
                        if len(raw) + len(part) > LIMIT:
                            raise Problem("订阅不能超过 8 MB。")
                        raw.extend(part)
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
        self.data = dict(active=None, items=[])
        self.recovery_required = False
        self.backup_warning = ''
        self._stamp = None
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
        self._mirror(raw)
        if not self.backup_warning:
            for key in self.data.get('retired', ()):
                self._cleanup_blob(dict(blob=key))

    def _current(self):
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
        valid(data['active'] in ids if ids else data['active'] is None)
        mix = data.get('mix', {})
        valid(isinstance(mix, dict))
        if mix:
            selected = mix['ids']
            valid(isinstance(selected, list) and selected and len(set(selected)) == len(selected)
                  and selected[0] == data['active'] and not set(selected) - ids
                  and mapping(mix.get('picks', {})) and isinstance(mix.get('excluded', {}), dict))
            for field in ('excluded', 'missing_selected'):
                entries = mix.get(field, {})
                valid(isinstance(entries, dict))
                for names in entries.values():
                    valid(isinstance(names, list) and all(isinstance(n, str) for n in names))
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

    def _publish(self, data):
        raw = seal(json.dumps(data, ensure_ascii=False).encode('utf8'))
        self._unchanged()
        # If a crash or full disk leaves an older mirror with the same set of
        # files but obsolete choices, do not offer it as a complete recovery.
        atomic(self.sync_marker, hashlib.sha256(raw).hexdigest().encode('ascii'))
        self._unchanged()
        atomic(self.index, raw)
        self._stamp = hashlib.sha256(raw).digest()
        self.data = data
        self.recovery_required = False
        self._mirror(raw)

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
    def active(self):
        return next((p for p in self.items if p['id'] == self.data['active']), None)

    def file(self, item):
        key = item['blob']
        if not re.fullmatch('[0-9a-f]{32}', key):
            raise Problem("订阅文件索引异常。")
        return self.folder / (key + '.source')

    def _read_blob(self, item):
        try:
            encrypted = self.file(item).read_bytes()
        except OSError:
            raise Problem('无法读取订阅文件，请检查文件是否存在及访问权限。') from None
        digest = hashlib.sha256(encrypted).hexdigest()
        if item.get('blob_sha256', digest) != digest:
            raise Problem('订阅文件与目录不匹配，请恢复对应文件或重新导入。')
        try:
            header, raw = seal(encrypted, decrypt=True).split(b'\0', 1)
            link = header.decode('utf8')
        except ValueError:
            raise Problem('订阅文件格式异常，请恢复原文件或重新导入。') from None
        if not 8 <= len(raw) <= LIMIT or (link and not valid_link(link)):
            raise Problem('订阅文件内容无效，请恢复原文件或重新导入。')
        return link, raw, digest

    def read(self, item):
        link, raw, digest = self._read_blob(item)
        if 'blob_sha256' not in item:
            self._legacy_digests[item['blob']] = digest
        return link, raw

    @property
    def mix(self):
        return self.data.get('mix') or {}

    @property
    def revision(self):
        return self._stamp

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
    def selected(self):
        return tuple(self.mix.get('ids', ())) or ((self.active['id'],) if self.active else ())

    @property
    def picks(self):
        return self.mix.get('picks', {}) if self.mix else (self.active or {}).get('picks', {})

    def commit(self, items, active, *, mix=None):
        data = dict(items=items, active=active)
        if mix is None:
            mix = self.mix if active == self.data['active'] else {}
        if mix:
            if (not mix['ids'] or active != mix['ids'][0]
                    or set(mix['ids']) - {p['id'] for p in items}):
                raise Problem("请先在「全部节点」取消勾选这份订阅，再删除。")
            selected = {str(i) for i in mix['ids']}
            data['mix'] = dict(mix, excluded={k:v for k,v in mix.get('excluded', {}).items()
                                              if k in selected and v})
        if self.recovery_required:
            raise Problem('请先在「连接与订阅」恢复目录。原文件已保留。')
        # Only previously indexed, explicitly retired blobs may be collected.
        active_keys = {p['blob'] for p in items}
        retired = {p['blob'] for p in self.items} - active_keys
        retired.update(k for k in self.data.get('retired', ())
                       if k not in active_keys and self.file(dict(blob=k)).exists())
        if retired:
            data['retired'] = sorted(retired)
        self._publish(data)

    def select(self, item, *, inspect=None, settings=None):
        from copy import copy
        from .poolset import validate_transition
        if item not in self.items:
            raise Problem("订阅已变动，请重新选择。")

        def checked(row):
            if row != item and (row['id'] not in self.selected or row.get('names')):
                return row
            _, raw, digest = self._read_blob(row)
            if row.get('names') and 'blob_sha256' in row:
                return row
            names = list(inspect(raw)) if inspect else []
            if not names or (row.get('names') and set(names) != set(row['names'])):
                raise Problem('无法核对旧订阅的节点，已保留原选择。请核对文件或重新导入。')
            return dict(row, names=names, blob_sha256=digest)

        # Old indexes may need names on both sides. Stage them without publishing.
        rows = [checked(row) for row in self.items]
        previous = copy(self)
        previous.data = dict(self.data, items=rows)
        validate_transition(previous, rows, [item['id']], {}, settings)
        self.commit(rows, item['id'], mix={})

    def _cleanup_blob(self, item):
        try:
            self.file(item).unlink(missing_ok=True)
        except OSError:
            # The index commit already succeeded. A locked cache file is an
            # orphan that Sources.__init__ collects on the next start; it must
            # never make a completed delete/refresh look like a failed action.
            return False
        return True

    def rename(self, item, name):
        """Only change the catalog caption. Never rewrite the underlying provider."""
        if item not in self.items:
            raise Problem('订阅已变化，请重新选择。')
        clean = ' '.join(name.split())
        if not clean or _display_name(clean, 0, not item.get('web')) != clean:
            raise Problem('请用 1 到 40 个字的名称，可用中文、字母、数字和短横线。请勿填写链接或密钥。')
        if clean == item['name']:
            return item
        renamed = dict(item, name=clean)
        self.commit([renamed if p == item else p for p in self.items], self.data['active'])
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

    def delete(self, item, *, settings=None):
        if item not in self.items:
            raise Problem('订阅已变化，请重新选择。')
        if item == self.active and any(policy.get('pinned_node') for policy in
                                       getattr(settings, 'group_policies', {}).values()):
            raise Problem('当前订阅含锁定节点。请先解除对应组的锁定，再删除。')
        if self.mix and item['id'] in self.selected:
            raise Problem("请先在「全部节点」取消勾选这份订阅，再删除。")
        self._protect_origin(item, settings)
        items = [p for p in self.items if p != item]
        active = self.active if item != self.active else (items or [None])[0]
        self.commit(items, active and active['id'])
        self._cleanup_blob(item)

    def refresh_metadata(self, old, header):
        """A byte-identical download needs no new identity or live group writes."""
        if old not in self.items:
            raise Problem("订阅已变化，请重新选择。")
        fresh = dict(old, updated=int(time.time()))
        fresh.pop('cached_at', None)
        if (header or '').strip():
            fresh['usage'] = usage(header)
        self.commit([fresh if p == old else p for p in self.items], self.data['active'])
        return fresh

    def save(self, name, link, raw, header, inspect, old=None, *, snapshot=None,
             activate=True, install=None, settings=None):
        if self.recovery_required:
            raise Problem('请先恢复订阅目录。')
        if not 8 <= len(raw) <= LIMIT or '\0' in link:
            raise Problem("订阅为空或过大，请导入小于 8 MB 的节点列表。")
        nodes = inspect(raw)
        if not nodes:
            raise Problem("找不到可用节点。请使用包含 proxies 的 Clash 订阅或节点链接列表。")
        active_single = old is not None and not self.mix and old == self.active
        known = set(nodes)
        if old is not None and old not in self.items:
            raise Problem('订阅已变化，请刷新后重新选择。')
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
        item = dict(names=list(nodes), number=number_tag, name=_display_name(name.strip(), len(self.items) + 1, not link), id=number,
                    blob=secrets.token_hex(16), count=len(nodes), web=bool(link), usage=usage(header),
                    picks=old['picks'] if old else {}, updated=int(time.time()))
        if old is not None and not (header or '').strip():
            item['usage'] = dict(old['usage'])
        if snapshot is not None:
            item.update(cached_at=snapshot.modified, usage=snapshot.usage)
            if getattr(snapshot, 'provider_key', None):
                item['provider_key'] = snapshot.provider_key
        if old is None:
            items, active = [*self.items, item], number if (activate and not self.mix) or not self.active else self.active['id']
            if active == number and self.active and any(
                    p.get('pinned_node') for p in getattr(settings, 'group_policies', {}).values()):
                raise Problem('当前存在锁定节点。请先解除锁定，或仅导入而不切换。')
        else:
            self._protect_origin(old, settings, known)
            items, active = [item if p == old else p for p in self.items], self.data['active']
            # Single-source history is dormant while another source or a mix is in use.
            if not active_single:
                item['picks'] = {g: n for g, n in old['picks'].items() if n in known}
            if old['id'] in self.selected and (self.mix or old.get('names')):
                from .poolset import refreshed_mix, validate_transition
                next_mix = refreshed_mix(self, self.mix, item) if self.mix else {}
                validate_transition(self, items, self.selected, next_mix.get('excluded', {}),
                                    settings, refresh=True)
        path = self.file(item)
        if os.path.lexists(path):
            raise Problem('本机已有同名文件，未写入。请重试。')
        encrypted = seal(link.encode('utf8') + b'\0' + raw)
        item['blob_sha256'] = hashlib.sha256(encrypted).hexdigest()
        atomic(path, encrypted)
        try:
            if install is None:
                self.commit(items, active, mix=next_mix)
            else:
                # Keep the previous encrypted blob until runtime AND index are confirmed.
                def publish(picks):
                    if next_mix:
                        self.commit(items, active, mix=dict(next_mix, picks=dict(picks)))
                    else:
                        item['picks'] = dict(picks)
                        self.commit(items, active)
                install(item, raw, publish)
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        if old is not None:
            self._cleanup_blob(old)
        return item

    def remember(self, picks):
        # Attach legacy digests only to the selection confirmed by the core.
        selected = set(self.selected)
        rows = [dict(p, blob_sha256=self._legacy_digests[p['blob']])
                if p['id'] in selected and 'blob_sha256' not in p and p['blob'] in self._legacy_digests
                else p for p in self.items]
        if not self.active or (rows == self.items and picks == self.picks):
            return
        key = self.data['active']
        if self.mix:
            self.commit(rows, key, mix=dict(self.mix, picks=dict(picks)))
        else:
            self.commit([dict(p, picks=dict(picks)) if p['id'] == key else p for p in rows], key)

    def summary(self):
        snap = self.data
        selected = set(snap.get('mix',{}).get('ids',()))
        rows = [Profile(p['id'], p['name']+(' · 已勾选' if p['id'] in selected else ''),
                        Subscription(**p['usage']), not p['web']) for p in snap['items']]
        return Subscriptions(next((p for p in rows if p.identity == snap['active']), None),
                             tuple(p for p in rows if p.identity != snap['active']))

"""Local-only Windows subscription storage. Never log source strings or response bodies."""
import ctypes
from ctypes import wintypes as wt
from datetime import timezone
from email.utils import parsedate_to_datetime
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
        self.data = dict(active=None, items=[])
        if self.index.exists():
            self.data = json.loads(seal(self.index.read_bytes(), decrypt=True))
            if self.items and not self.active:
                raise Problem('订阅目录损坏，原文件已保留。')
        keep = {self.file(p) for p in self.items}
        for path in self.folder.glob('*.source'):
            if path not in keep:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    # Orphan cleanup is recovery work, never a startup blocker.
                    pass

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

    def read(self, item):
        payload = seal(self.file(item).read_bytes(), decrypt=True)
        link, raw = payload.split(b'\0', 1)
        return link.decode('utf8'), raw

    def commit(self, items, active):
        data = dict(items=items, active=active)
        atomic(self.index, seal(json.dumps(data, ensure_ascii=False).encode('utf8')))
        self.data = data

    def select(self, item):
        if item not in self.items:
            raise Problem("订阅已变动，请重新选择。")
        self.commit(self.items, item['id'])

    def _cleanup_blob(self, item):
        try:
            self.file(item).unlink(missing_ok=True)
        except OSError:
            # The index commit already succeeded. A locked cache file is an
            # orphan that Sources.__init__ collects on the next start; it must
            # never make a completed delete/refresh look like a failed action.
            return False
        return True

    def delete(self, item):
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
             activate=True, install=None):
        if not 8 <= len(raw) <= LIMIT or '\0' in link:
            raise Problem("订阅为空或过大，请导入小于 8 MB 的节点列表。")
        nodes = inspect(raw)
        if not nodes:
            raise Problem("找不到可用节点。请使用包含 proxies 的 Clash 订阅或节点链接列表。")
        if old is not None and (old not in self.items or set(old.get('picks', {}).values()) - set(nodes)):
            raise Problem("订阅已变化或移除了选中的节点。已保留原订阅，请作为新订阅导入后重新选择。")
        number = old['id'] if old else secrets.randbelow(2_000_000_000) + 1
        if old is None:
            used_ids = {p['id'] for p in self.items}
            while number in used_ids:
                number = secrets.randbelow(2_000_000_000) + 1
        item = dict(name=_display_name(name.strip(), len(self.items) + 1, not link), id=number,
                    blob=secrets.token_hex(16), count=len(nodes), web=bool(link), usage=usage(header),
                    picks=old['picks'] if old else {}, updated=int(time.time()))
        if old is not None and not (header or '').strip():
            item['usage'] = dict(old['usage'])
        if snapshot is not None:
            item.update(cached_at=snapshot.modified, usage=snapshot.usage)
        if old is None:
            items, active = [*self.items, item], number if activate or not self.active else self.active['id']
        else:
            items, active = [item if p == old else p for p in self.items], self.data['active']
        path = self.file(item)
        atomic(path, seal(link.encode('utf8') + b'\0' + raw))
        try:
            if install is None:
                self.commit(items, active)
            else:
                # Keep the previous encrypted blob until runtime AND index are confirmed.
                def publish(picks):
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
        p = self.active
        if p and picks != p['picks']:
            self.commit([dict(item,picks=picks) if item == p else item for item in self.items], p['id'])

    def summary(self):
        snap = self.data
        rows = [Profile(p['id'], p['name'], Subscription(**p['usage']), not p['web']) for p in snap['items']]
        return Subscriptions(next((p for p in rows if p.identity == snap['active']), None),
                             tuple(p for p in rows if p.identity != snap['active']))

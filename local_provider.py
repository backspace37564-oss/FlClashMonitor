"""Reconnect a confirmed, local file provider after FlClash rewrites its path."""
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
from tkinter import messagebox
from urllib.parse import quote

import classic_multisub
import flclash_runtime
import flclash_setup as setup
from monitor import Controller, ControllerHTTPError, ProbeUnavailable, local_controller_port
from standalone.mode import data_dir


class Unavailable(ValueError):
    pass


@dataclass(frozen=True)
class Mapping:
    provider: str
    source: Path
    cache: Path
    profile: int
    controller: int
    stamp: tuple
    # Keep the approval token of legacy, explicit-controller mappings stable.
    host_port: int | None = field(default=None, repr=False)

    @property
    def token(self):
        context = repr(self) if self.host_port is None else repr((self, self.host_port))
        return hashlib.sha256(context.encode('utf8')).hexdigest()


def plain_path(root, path):
    """Only the expected local tree. Do not follow junctions or symlinks."""
    if not path.is_relative_to(root) or path == root or path.anchor.startswith('\\\\'):
        return False
    current = root
    for part in ('', *path.relative_to(root).parts):
        current /= part
        if '..' == part or ':' in part or part.rstrip(' .') != part:
            return False
        if current.is_symlink() or (getattr(current.lstat(),'st_file_attributes',0)
                                    & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return False
    return True


def _declarations(script):
    """Mask literals and comments. Do not parse interpolations or regular expressions."""
    if not isinstance(script, str) or len(script) > 1024 * 1024 or '\0' in script:
        return '', {}
    tokens, literals, i = [], {}, 0
    end_line = re.compile(r'[\r\n\u2028\u2029]')
    while i < len(script):
        ch = script[i]
        if script.startswith('//', i):
            end = end_line.search(script, i+2)
            if not end:
                break
            i = end.end()
            tokens.append(' ')
        elif script.startswith('/*', i):
            end = script.find('*/', i+2)
            if end < 0:
                return '', {}
            i = end + 2
            tokens.append(' ')
        elif ch in ('"', "'", chr(96)):
            end, escaped = i+1, False
            while end < len(script) and script[end] != ch:
                if script[end] == '\\':
                    escaped = True
                    end += 1
                end += 1
            if end >= len(script):
                return '', {}
            value = script[i+1:end]
            if ch == chr(96) and '$'+'{' in value:
                return '', {}
            token = '\0' + str(len(literals)) + '\0'
            literals[token] = '' if escaped or ch == chr(96) else value
            tokens.append(token)
            i = end+1
        elif ch == '/':
            # The next token could be a regex literal. Never guess its extent.
            return '', {}
        else:
            tokens.append(ch)
            i += 1
    return ''.join(tokens), literals


def original_files(script):
    """Recognize a small, unambiguous subset of the original override. Never run JS."""
    code, literals = _declarations(script)
    literal = r'\x00\d+\x00'
    key = r'[A-Za-z_$][\w$]*'
    const = re.compile(rf'const\s+({key})\s*=\s*({literal})\s*;')
    source = re.compile(rf'(?:let|const|var)\s+({key})\s*=\s*({key})\s*\[\s*({literal})\s*\]'
                        r'(?:\s*(?:\|\||\?\?)\s*\{\s*\})?\s*;')
    declaration = re.compile(
        rf'({key})\s*\[\s*({key}|{literal})\s*\]\s*=\s*\{{\s*type\s*:\s*({literal})\s*,'
        rf'\s*path\s*:\s*({literal})\s*,?\s*\}}\s*(?:;|(?=\}}|$))')
    # An assignment must be a statement at file scope or directly in main().
    main = re.compile(r'function\s+main\s*\(([\w$,\s]*)\)\s*\{')
    write = re.compile(rf'(?:(?:let|const|var)\s+)?({key})\s*=(?!=|>)')
    root = 'config'
    ids, aliases, found = {}, {'providers'}, {}
    i, depth, base, start = 0, 0, 0, True
    terminal = re.compile(r'(?:return|throw)\b')
    while i < len(code):
        ch = code[i]
        if ch.isspace():
            i += 1
            continue
        if start and depth == base:
            m = main.match(code,i) if not depth else None
            if m:
                depth = base = 1
                params = [v.strip() for v in m[1].split(',')]
                root = params[0]
                aliases.difference_update(params)
                i = m.end()
                continue
            m = const.match(code,i)
            if m:
                var, token = m.groups()
                if var in ids or var in aliases or var == root:
                    return
                ids[var] = literals[token]
                i = m.end()
                continue
            m = source.match(code,i)
            if m:
                if m[1] in ids or m[1] == root:
                    return
                aliases.discard(m[1])
                if m[2] == root and literals[m[3]] == 'proxy-providers':
                    aliases.add(m[1])
                i = m.end()
                continue
            m = declaration.match(code,i)
            if m:
                variable, ident, kind, token = m.groups()
                name, path = literals.get(ident,ids.get(ident)), literals[token]
                if variable in aliases and name:
                    if name in found:
                        return
                    found[name] = path if literals[kind]=='file' else None
                i = m.end()
                continue
            if terminal.match(code,i):
                break
        if (ch.isalpha() or ch in '_$') and (i==0 or not (code[i-1].isalnum() or code[i-1] in '_$.')):
            m = write.match(code,i)
            if m and (m[1] in aliases or m[1] in ids or m[1] == root):
                return
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth < base:
                break
        start = ch == ';' or (ch == '}' and depth == base)
        i += 1
    for name, path in found.items():
        if (path and re.fullmatch(r'[\w .-]{1,90}',name) and name not in ('.','..')
                and re.fullmatch(r'\./[\w .-]+/[\w .-]+\.ya?ml',path)
                and all(part not in ('.','..') and not part.endswith((' ','.')) for part in path.split('/')[1:])):
            yield name, path


def stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def resolve(settings, root=None):
    root = root or setup.find_client_root()
    port = local_controller_port(settings.api)
    if not port or not settings.secret:
        raise Unavailable('请先连接带密钥的本机 FlClash 控制器。')
    _, prefs, _ = setup.read_preferences(root)
    with closing(sqlite3.connect((root/'database.sqlite').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
        state = setup.open_profile(db,prefs)
        _, previous = setup.inspect_profile(db,root,state,restore=False)
    profile = state[0]
    try:
        revision = flclash_runtime.revision(root)
        content = flclash_runtime.read(root, revision, profile=profile, script=setup.active_script_id(*state[1:]))
        runtime = classic_multisub._config(content)
        raw = content.decode('utf-8-sig')
    except (OSError, ValueError):
        raise Unavailable('本地运行配置无法核对。') from None
    if setup.runtime_controller(root, raw, config=runtime, profile=profile, revision=revision) != (
            settings.api,settings.secret):
        raise Unavailable('当前控制器与 FlClash 配置不一致，未修改。')
    host_port = setup.separate_host_port(raw, runtime, revision)
    providers = runtime.get('proxy-providers',{})
    directory = root/'profiles'/'providers'/str(profile)/'proxies'
    options = []
    for name, relative in original_files(previous):
        config = providers.get(name)
        if not isinstance(config,dict) or config.get('type')!='file' or config.get('url'):
            continue
        target = root/str(config.get('path') or '')
        source = root/relative
        if (target.parent!=directory or not re.fullmatch('[0-9a-fA-F]{32}',target.name)
                or os.path.lexists(target) or not directory.is_dir() or not source.is_file()
                or not plain_path(root,directory) or not plain_path(root,source)):
            continue
        info = source.stat()
        if 0 < info.st_size <= 8*1024*1024:
            options.append(Mapping(name,source,target,profile,port,stamp(info),host_port))
    if len(options)!=1:
        raise Unavailable('未找到唯一缺失的本地来源。可切换到独立代理，将本地 YAML 作为另一份订阅导入。')
    return options[0]


def available(api, name):
    rows = api.provider_rows(timeout=4)
    item = rows.get(name)
    if not item or item.get('vehicleType')!='File' or not isinstance(item.get('proxies'),list):
        raise Unavailable('运行内核未确认该文件来源，请先核对订阅。')
    return {n['name'] for n in item['proxies'] if n.get('name') and n.get('type')!='Compatible'}


def reconnect(settings, plan, *, root=None):
    api = Controller(settings)
    if plan.host_port is not None:
        port = api.configs().get('mixed-port')
        if type(port) is not int or port != plan.host_port:
            raise Unavailable('FlClash 的混合端口与当前连接不一致，请重新连接。')
    names = available(api,plan.provider)
    if not names:
        if resolve(settings,root) != plan:
            raise Unavailable('订阅或节点文件已变化，请重新确认。')
        # The File vehicle only accepts a PUT after opening its rewritten path.
        # Create no independent key copy and never replace an existing file.
        os.link(plan.source,plan.cache)
        try:
            if not plan.cache.samefile(plan.source) or stamp(plan.cache.stat()) != plan.stamp:
                raise Unavailable('文件身份不一致。')
            api.request('PUT','/providers/proxies/'+quote(plan.provider,safe=''),timeout=6)
        finally:
            for retry in range(4):
                try:
                    if os.path.lexists(plan.cache) and (not plan.cache.is_symlink()
                             and stamp(plan.cache.stat())[:2] == plan.stamp[:2]):
                        plan.cache.unlink()
                    break
                except OSError:
                    if retry==3:
                        raise Unavailable('临时入口未清理成功，请核对本地提供器缓存。') from None
                    time.sleep(.15)
        names = available(api,plan.provider)
    data = api.proxies()
    loaded = {n for n in names if data.get(n,{}).get('provider-name')==plan.provider}
    if not loaded:
        raise Unavailable('未确认节点已加入策略组。请检查文件、重名或分组过滤。')
    return len(loaded)


class Recovery:
    def __init__(self,app,button):
        self.app,self.button = app,button
        self.path = data_dir()/'classic'/'file-source.txt'
        self.busy = False
        self.next = self.limited_until = 0
        try:
            self.token = self.path.read_text('ascii').strip()
        except (OSError,UnicodeError):
            self.token = ''
        self.label()

    def label(self):
        short = getattr(self, 'short_label', False)
        self.button.set_text('核对中…' if self.busy else
                             ('停用找回' if short else '停用自动找回') if self.token else
                             ('找回节点' if short else '找回本地节点'))

    def toggle(self):
        if self.busy:
            return
        if self.token:
            try:
                setup.write_atomic(self.path,'')
                self.token=''
                self.label()
                self.app.display('已停用自动找回，当前连接保持不变。','gray')
            except OSError:
                self.app.display('未能保存设置，请重试。','#deab22')
        else:
            self.check()

    def check(self, *, auto=False, approved=None):
        app = self.app
        if auto and (not self.token or time.monotonic()<self.next):
            return
        wait = getattr(self, 'limited_until', 0) - time.monotonic()
        if wait > 0:
            if not auto:
                app.display(f'控制器要求稍候，请在 {max(1, int(wait+0.99))} 秒后再试。','gray')
            return
        if (self.busy or app._restore_blocked() or app.config_read_failed or app.connection_stale
                or app.busy or not app.data or app.app_routes.writing):
            if not auto:
                app.display('请先连接本机 FlClash，等待任务结束后重试。','gray')
            return
        self.next = time.monotonic()+60
        self.busy = True
        self.label()
        settings,gen = app.s,app.generation
        def run():
            error, confirm, count = '', None, 0
            try:
                if auto:
                    providers = Controller(settings).provider_rows()
                    if not any(v.get('vehicleType') == 'File' and not any(
                            n.get('name') and n.get('type') != 'Compatible' for n in (v.get('proxies') or [])
                    ) for v in providers.values()):
                        return
                plan=resolve(settings)
                if not auto and approved is None:
                    confirm = plan
                elif (auto and plan.token==self.token) or (not auto and plan==approved):
                    with app.switch_lock:
                        if gen!=app.generation or app.closing or app.override_cancel is not None:
                            return
                        count = reconnect(settings,plan)
                        if not auto:
                            try:
                                self.path.parent.mkdir(parents=True,exist_ok=True)
                                setup.write_atomic(self.path,plan.token)
                            except OSError:
                                raise Unavailable('自动找回设置未保存，请检查本机写入权限。') from None
                            self.token=plan.token
                else:
                    raise Unavailable('订阅或节点文件已变化，请先停用自动找回，再重新确认。')
            except (ProbeUnavailable, ControllerHTTPError) as exc:
                retry = exc.retry_after or (60 if getattr(exc,'status_code',0)==429 else 0)
                if retry:
                    self.limited_until = time.monotonic() + retry
                    error = f'控制器暂不可用，请在 {retry} 秒后再试。'
                else:
                    error = '未能从控制器读取本地节点，请稍后再试。'
            except Exception as exc:
                error = str(exc) if isinstance(exc,Unavailable) else '未能核实本地来源，请检查 FlClash、文件权限与缓存路径。'
            finally:
                app.events.put(('file_source',gen,auto,confirm,count,error))
        threading.Thread(target=run,name='local-provider',daemon=True).start()

    def done(self,gen,auto,plan,count,error):
        self.busy=False
        self.label()
        app=self.app
        if gen != app.generation:
            return
        if plan:
            if messagebox.askyesno('找回本地节点',
                f'来源「{plan.provider}」指向不存在的缓存。确认使用下列文件吗？\n{plan.source}\n\n'
                '将临时创建硬链接，刷新该来源后移除链接。以后只为同一订阅和文件自动找回，可随时停用。'
                '不重启 FlClash，不主动切换节点。',parent=app.root,default='no'):
                self.check(approved=plan)
        elif count:
            status = f'已核对 {count} 个本地节点。'+(error or '已启用自动找回。')
            app.launch('refresh')
            app.display(status,'#deab22' if error else '#219b67')
        elif error and (not auto or error != getattr(self,'last_error','')):
            app.display(error,'#deab22')
        self.last_error = error

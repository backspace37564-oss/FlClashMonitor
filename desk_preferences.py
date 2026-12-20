"""Per-mode desktop preferences. Never modify proxy or monitor settings here."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path

from file_ops import atomic_write as atomic
from standalone.sources import Problem, seal


SERVICES = ('claude', 'google', 'codex', 'muse', 'domestic', 'other')
CHOICES = {
    'accent': ('blue', 'jade', 'iris', 'amber'),
    'start': ('home', 'library', 'groups', 'sources'),
    'layout': ('usage', 'routes'),
    'focus': ('last', *SERVICES),
    'last_service': SERVICES,
    'gesture': ('double','single'),
    'view': ('cards', 'list'),
    'density': ('normal', 'compact'),
    'traffic': ('off', 'rates', 'graph'),
    'sort': ('source', 'delay', 'region', 'name'),
}
DEFAULTS = {k: v[0] for k, v in CHOICES.items()}
ACCENTS = {
    'blue': ('#225BCE', '#154AB9', '#2864D7', '#92B8FF'),
    'jade': ('#027767', '#035F55', '#067568', '#6EDECA'),
    'iris': ('#6945BA', '#5735A6', '#6951BB', '#C0ABFF'),
    'amber': ('#A94B18', '#90370F', '#A74B1A', '#FFB88D'),
}
MAX_FILE = 4 * 1024 * 1024
LIMIT = 40


def palette_for(base, accent):
    """Derive both contrast pairs together, leaving semantic colors alone."""
    from ui_kit import mix_color
    p = base.copy()
    normal, hover, night, bright = ACCENTS.get(accent, ACCENTS['blue'])
    dark = p['name'] == 'dark'
    primary, ink = (night, bright) if dark else (normal, normal)
    tint = mix_color(p['card'], ink, .18 if dark else .115)
    p.update(primary=primary, primary_hover=mix_color(night, '#ffffff', .08) if dark else hover,
             primary_container=tint, on_primary_container=ink, active_badge_bg=tint, active_badge_fg=ink,
             active_card=mix_color(p['card'], ink, .12 if dark else .06),
             active_border=mix_color(p['card'], ink, .79), chart=ink, tree_sel=tint,
             card_hover=mix_color(p['card'], ink, .10 if dark else .075))
    return p


def star_key(source, node):
    # A display label or controller alias can change. Independent sources have stable IDs.
    raw = json.dumps([source, node], ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf8')).hexdigest()


def capture(groups, selected, excluded):
    """Save a positive snapshot. New nodes must never sneak into an old selection."""
    names = {key: nodes for key, _, nodes in groups}
    if not selected or not set(selected).issubset(names):
        raise Problem('先勾选至少一个节点，再保存方案。')
    result = {}
    for key in selected:
        disabled = set(excluded.get(str(key), ()))
        choice = [n for n in names[key] if n not in disabled]
        if not choice:
            raise Problem('勾选已变化，请核对可用节点。')
        result[str(key)] = choice
    return result


def restore(groups, plan):
    """Build a draft or reject it whole if a subscription/node was removed."""
    current = {str(key): (key, set(nodes)) for key, _, nodes in groups}
    ids, skip, missing = [], {}, 0
    for key, names in plan.items():
        if key not in current:
            missing += len(names)
            continue
        token, group = current[key]
        missing += len(set(names) - group)
        ids.append(token)
        skip[key] = group - set(names)
    if missing or not ids:
        raise Problem(f'方案中有 {missing} 个节点已不可用。保留当前勾选，请重新选取并保存方案。')
    return ids, skip


class Preferences:
    """Write through one encrypted file on successful user actions only."""
    def __init__(self, folder):
        self.path = Path(folder) / 'desktop-views.bin'
        self._raw = dict(DEFAULTS)
        self._saved_blob = None
        self._undo = {}
        self.values = dict(DEFAULTS)
        self.stars = frozenset()
        self.plans = {}
        self.warning = ''
        self._original = None
        try:
            self._original = self._identity()
            if self._original[-1] > MAX_FILE:
                raise ValueError()
            blob = self.path.read_bytes()
            obj = json.loads(seal(blob, decrypt=True))
            if not isinstance(obj, dict) or obj.get('version') != 1:
                raise ValueError()
            values, stars, plans = obj['values'], obj['stars'], obj['plans']
            if not isinstance(values, dict):
                raise ValueError()
            if not isinstance(stars, list) or not all(isinstance(x, str) and re.fullmatch('[0-9a-f]{64}', x) for x in stars):
                raise ValueError()
            if not isinstance(plans, dict) or len(plans) > LIMIT:
                raise ValueError()
            for title, sources in plans.items():
                if not title or len(title) > 40 or not isinstance(sources, dict) or not sources:
                    raise ValueError()
                for key, rows in sources.items():
                    if not key.isdecimal() or not isinstance(rows, list) or not rows or not all(
                            isinstance(n, str) and n for n in rows):
                        raise ValueError()
            self._load_values(values)
            self._saved_blob = blob
            self.stars = frozenset(stars)
            self.plans = plans
        except FileNotFoundError:
            pass
        except (Problem, OSError, ValueError, TypeError, KeyError, RecursionError):
            self.warning = '无法读取本机视图偏好，原文件已保留。可在「设置 → 外观」备份并重建。'

    def _load_values(self, values):
        # Preserve other v1 choices on disk. Widgets only receive supported options.
        self._raw = {**DEFAULTS, **values}
        self.values = {k: self._raw[k] if self._raw[k] in choices else choices[0]
                       for k, choices in CHOICES.items()}

    def _identity(self):
        stat = self.path.stat()
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size

    def recover(self):
        """Only called after the user agrees to archive an unreadable file."""
        if not self.warning:
            raise Problem('当前视图偏好可用，无需重建。')
        backup = self.path.with_suffix('.' + secrets.token_hex(8) + '.bak')
        try:
            if (self.path.is_symlink() or not self.path.is_file()
                    or self._identity() != self._original or backup.exists()):
                raise Problem('偏好文件已变化，请重新打开软件后再试。')
            self.path.rename(backup)
        except OSError:
            raise Problem('无法备份偏好，原文件已保留。请核对文件权限。') from None
        warning, self.warning = self.warning, ''
        try:
            self._commit(values=dict(DEFAULTS), stars=frozenset(), plans={})
        except Problem:
            self.warning = warning
            try:
                if not self.path.exists():
                    backup.rename(self.path)
            except OSError:
                raise Problem('重建失败，原文件已保留在同目录的 .bak 备份中。') from None
            raise

    def _commit(self, *, values=None, stars=None, plans=None):
        if self.warning:
            raise Problem(self.warning)
        v = values if values is not None else self._raw
        s = stars if stars is not None else self.stars
        p = plans if plans is not None else self.plans
        try:
            blob = seal(json.dumps(dict(version=1, values=v, stars=sorted(s), plans=p),
                                   ensure_ascii=False, separators=(',', ':')).encode('utf8'))
            if len(blob) > MAX_FILE:
                raise Problem('本机方案空间不足，请删除不用的方案后重试。')
            atomic(self.path, blob, expected=self._saved_blob)
        except (OSError, ValueError, Problem) as exc:
            if isinstance(exc, Problem) and '方案空间' in str(exc):
                raise
            raise Problem('保存偏好失败，文件已变化或无法写入。请核对权限后重新打开软件。') from None
        self._saved_blob = blob
        self._load_values(v)
        self.stars, self.plans = frozenset(s), p

    def set(self, key, value):
        if value not in CHOICES.get(key, ()):
            raise Problem('无效的显示选项。')
        if self._raw[key] != value:
            previous = self._raw[key]
            self._commit(values={**self._raw, key: value})
            if key == 'last_service':
                self._undo.pop(key, None)
            else:
                self._undo = {key: previous}

    @property
    def home_service(self):
        focus = self.values['focus']
        return self.values['last_service'] if focus == 'last' else focus

    def remember_service(self, slot):
        if self.values['focus'] == 'last':
            self.set('last_service', slot)

    @property
    def undo_key(self):
        if len(self._undo) > 1:
            return 'reset'
        return next(iter(self._undo), None)

    def undo(self):
        if not self._undo:
            raise Problem('当前没有可撤销的视图调整。')
        self._commit(values={**self._raw, **self._undo})
        self._undo = {}

    def cards_home(self):
        values = dict(start='home',view='cards',accent='iris',layout='usage',density='normal')
        self._commit(values={**self._raw,**values})
        self._undo = {}

    def reset(self):
        previous = {k: self._raw[k] for k, default in DEFAULTS.items() if self._raw[k] != default}
        if previous:
            self._commit(values={**self._raw, **DEFAULTS})
            self._undo = previous

    def toggle_star(self, identity):
        self._commit(stars=self.stars ^ {identity})

    def remember(self, title, plan):
        if not title.strip() or len(title) > 40 or not title.isprintable() or '://' in title:
            raise Problem('请输入 1 到 40 个字的方案名，请勿使用订阅链接。')
        if title not in self.plans and len(self.plans) >= LIMIT:
            raise Problem('方案已达 40 个，请先删除不用的方案。')
        self._commit(plans={**self.plans, title: plan})

    def forget(self, title):
        if title not in self.plans:
            raise Problem('请选择已有方案。')
        self._commit(plans={k: v for k, v in self.plans.items() if k != title})

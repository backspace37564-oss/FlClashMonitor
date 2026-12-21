"""Offline independent home. All counts come from the local, encrypted catalog."""
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from math import cos, pi, sin

from PIL import Image, ImageDraw
from exit_regions import local_reader
from monitor import region
from ui_kit import mix_color


@dataclass(frozen=True)
class Launch:
    identity: tuple
    sources: int
    total: int
    selected: int
    regions: tuple
    name: str
    usage: str
    fraction: float | None
    expires: str
    task: str
    live: bool
    port: int
    owned: bool
    interrupted: bool
    draft: bool
    recovery: bool = False
    capture_label: str = ''


def usage_line(item):
    info = item.get('usage') or {}
    expires = ''
    try:
        if info.get('expires'):
            expires = datetime.fromtimestamp(info['expires']).strftime('%Y-%m-%d') + ' 到期'
    except (OverflowError, ValueError, OSError, TypeError):
        pass
    total, used = info.get('total'), info.get('used')
    if not isinstance(total, (float, int)) or total <= 0 or not isinstance(used, (float, int)) or used < 0:
        return '暂无流量信息' if item.get('web') else '本地文件', None, expires
    return f'已用 {used/2**30:.1f} / {total/2**30:.1f} GB', min(1., used/total), expires


@lru_cache(maxsize=64)
def _regions(names):
    return tuple(Counter(region(n) for n in names).most_common())


def snapshot(app):
    store, core = app.backend.sources, app.backend.core
    active = set(store.selected)
    skip = store.mix.get('excluded', {})
    total = count = 0
    regions = Counter()
    stamp = []
    read_area = local_reader(store) if getattr(getattr(store, 'areas', None), 'entries', None) else None
    for item in store.items:
        key = item['id']
        total += item['count']
        if key not in active:
            continue
        ignore = frozenset(skip.get(str(key), ()))
        stamp.append((key, item['blob'], ignore))
        if item.get('names'):
            names = tuple(n for n in item['names'] if n not in ignore)
            count += len(names)
            if read_area:
                regions.update(region(n, {n: {'_exit': read_area((key,n))}}) for n in names)
            else:
                regions.update(dict(_regions(names)))
        else:
            count += item['count']
    active_item = store.active or {}
    usage, fraction, expires = usage_line(active_item)
    name = active_item.get('name', '暂无订阅')
    if len(active) > 1:
        name = f'{name} 等 {len(active)} 份订阅'
        usage, fraction, expires = '分别查看各订阅的流量与到期日', None, ''
    interrupted = bool(app.connection_loss or (core and (not core.alive() or core.live and core.live.failed)))
    owned = bool(core and not interrupted and app.backend.lease.owns(core.port))
    capture_label = ''
    if core and not interrupted and hasattr(app, '_current_tun'):
        from standalone.takeover import status_for
        tun = None if getattr(app, '_home_failed_runtime', False) else app._current_tun()
        capture_label = status_for(app, tun, owned, app.backend.lease.path.exists())
    return Launch(tuple(stamp), len(store.items), total, count, tuple(regions.most_common()),
                  name, usage, fraction, expires, app.local_task, bool(core), core.port if core else 0,
                  owned, interrupted,
                  bool(getattr(getattr(app, 'inventory', None), 'dirty', False)),
                  bool(getattr(store,'recovery_required',False)), capture_label)


@lru_cache(maxsize=12)
def globe(edge, ink, background):
    """A cached wire globe drawn at device resolution. Decorative, never a traffic reading."""
    n = edge * 3
    img = Image.new('RGBA', (n, n))
    draw = ImageDraw.Draw(img)
    k = n / 240
    def point(x, y):
        return round(x*k), round(y*k)
    def path(points, tone, width=1):
        draw.line([point(x, y) for x, y in points], fill=tone, width=max(1, round(width*k)), joint='curve')
    def dot(x, y, size, tone):
        draw.ellipse([point(x-size, y-size), point(x+size, y+size)], fill=tone)
    def rotate(x, y):
        return 120 + .955*x + .296*y, 120 - .296*x + .955*y
    pale, line = mix_color(background, ink, .065), mix_color(background, ink, .21)
    dot(120, 120, 93, pale)
    dot(120, 120, 82, line)
    dot(120, 120, 80.6, background)
    for meridian in (-.78, -.44, 0., .44, .78):
        path([rotate(81*meridian*cos(i*pi/100), 81*sin(i*pi/100)) for i in range(-50,51)], line)
    for y in (-60, -32, 0, 32, 60):
        r = (81**2-y*y)**.5
        path([rotate(i*r/40,y+7*(1-(i/40)**2)) for i in range(-40,41)], line)
    for start, stop, bend, alpha in ((29,201,24,.4),(50,169,47,.92),(101,216,64,.68)):
        a, b = (137,78) if start == 29 else (112,142) if start == 50 else (174,87)
        arc = [(start+(stop-start)*i/100, a+(b-a)*i/100-4*bend*i*(100-i)/10000) for i in range(101)]
        tone = mix_color(background, ink, alpha)
        path(arc, tone, 2)
        for x, y in arc[::100]:
            dot(x,y,7,background)
            dot(x,y,4.5,tone)
    return img.resize((edge,edge), Image.Resampling.LANCZOS)


def offline(surface, w, pad, d):
    """The same two explicitly scoped connect actions as the subscription page."""
    p = surface._palette
    text, box = surface._text, surface._box
    wide = w >= 580
    small = w < 450
    art = 214 if w >= 700 else 172 if wide else 0
    end = w-pad-art
    bottom = 222 if not small else 255
    box(1, 1, w-1, bottom, 21, p['card'], p['border'])
    if art:
        surface.stamp((w-art-16)*surface.scale, (bottom-art)*surface.scale/2, globe,
                      round(art*surface.scale), p['chart'], p['card'])
    surface._icon('power', pad, 24, 19, p['chart'])
    text(pad+27, 34, '独立代理', 90, 10, 'on_primary_container', True)
    surface._button('rescue', w-pad-102, 34, 102, '网络急救', dark=True)
    title = '导入第一份订阅' if not d.sources else '代理未连接'
    note = '可使用订阅链接、本地文件或 FlClash 已下载的副本。'
    if d.recovery:
        title, note = '订阅目录需要恢复', '已暂停连接，原文件仍保留。请先核对本机副本。'
    if d.sources:
        note = f'{d.name}   ·   已选 {d.selected} 个节点'
    if d.draft:
        note = '有未应用的节点勾选，连接时仍使用上次生效的范围。'
    text(pad, 79, d.task or title, end-pad, 20 if small else 23, 'text', True)
    text(pad, 118, note, end-pad, 10, 'muted')
    if d.task:
        text(pad, 166, '正在核对，请稍候…', end-pad, 10, 'on_primary_container', True)
    elif d.sources:
        surface._button('desk-connect', pad, 165, 167, '连接并启用系统代理', dark=True)
        surface._button('desk-port', pad if small else pad+178, 208 if small else 165, 122, '仅开本机端口')
        text(pad, bottom-19, '仅开端口时，只有指定了该端口的应用使用代理。', w-pad*2-art, 9, 'muted')
    else:
        surface._button('desk-sources', pad, 168, 124, '恢复订阅目录' if d.recovery else '添加订阅', dark=True)
    y = bottom + 14
    if not d.sources:
        surface._button('desk-design', pad, y+22, 110, '外观与布局')
        return y+54
    count = f'{d.selected} / {d.total}'
    def summary(key, x, top, width):
        source = key == 'sources'
        surface._face('desk-'+key, x, top, x+width, top+144, 18, p['card'], p['card_hover'], p['border'])
        left, room = x+20, width-40
        surface._icon('sources' if source else 'library', left, top+18, 18, p['chart'])
        text(left+26,top+27,'订阅与用量' if source else '全部节点',room-48,10,'muted',True)
        surface._icon('next', x+width-32,top+19,16,p['muted'])
        text(left,top+62,d.name if source else count,room,15,'text',True)
        if source:
            text(left,top+93,d.usage,room,10,'muted')
            if d.fraction is not None:
                box(left,top+110,left+room,top+115,2,p['card_hover'])
                if d.fraction > 0:
                    box(left,top+110,left+max(3,room*d.fraction),top+115,2,
                        p['warn'] if d.fraction >= .9 else p['chart'])
            text(left,top+128,d.expires or '管理订阅',room,9,'muted')
        else:
            text(left,top+93, f'共收录 {d.sources} 份订阅' + ('，有待应用的勾选' if d.draft else ''),room,10,'muted')
            text(left,top+123,'勾选节点与保存方案',room,9,'on_primary_container',True)
    half = (w-14)/2 if wide else w-2
    first, second = ('nodes','sources') if surface.route_first else ('sources','nodes')
    summary(first,1,y,half)
    summary(second,half+13 if wide else 1,y if wide else y+156,half)
    y += 158 if wide else 314
    box(1,y,w-1,y+117,18,p['card'],p['border'])
    text(pad,y+29,'已选节点分布',w-2*pad-115,11,'text',True)
    surface._button('desk-groups',w-pad-109,y+29,109,'分组预选')
    surface.region_links = {}
    if d.regions:
        limit = max(2,min(6,int((w-2*pad)/111)))
        visible = list(d.regions[:limit])
        if len(d.regions)>limit:
            visible[-1] = ('其余', sum(v for _,v in d.regions[limit-1:]))
        left, room = pad, w-2*pad
        for i,(region_name, amount) in enumerate(visible):
            ink = (p['chart'],p['success'],p['warn'],'#9472D8','#308CA9',p['muted'])[i]
            length = room*amount/max(d.selected,1)
            if length > 1:
                box(left,y+60,left+max(1,length-2),y+68,4,ink)
            left += length
            cell = room/len(visible)
            x = pad+i*cell
            surface._face(f'desk-region/{i}',x-4,y+75,x+cell-5,y+109,10,p['card'],p['card_hover'])
            surface._dot(x+8,y+92,3.5,ink)
            text(x+20,y+92,f'{region_name}  {amount}',cell-28,9,'text')
            surface.region_links[f'desk-region/{i}'] = (tuple(n for n,_ in d.regions[i:])
                                                         if region_name == '其余' else (region_name,))
    else:
        text(pad,y+81,'打开「全部节点」读取旧订阅的地区信息。',w-2*pad,10,'muted')
    return y+120

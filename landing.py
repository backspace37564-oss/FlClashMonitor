"""Shared independent home. All counts come from the local, encrypted catalog."""
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from math import cos, pi, sin

from PIL import Image, ImageDraw
from exit_regions import local_reader
from monitor import region
from subscription_summary import Subscription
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
    source_label: str = ''
    has_local_sources: bool = False
    selected_sources: int | None = None


def usage_line(item):
    return Subscription.from_item(item).compact(web=item.get('web'))


@lru_cache(maxsize=64)
def _regions(names):
    return tuple(Counter(region(n) for n in names).most_common())


def snapshot(app):
    from standalone.source_groups import display, source_count
    store, core = app.backend.sources, app.backend.core
    active = set(store.selected)
    skip = store.mix.get('excluded', {})
    groups = display(store)
    visible = groups.items(store.items)
    owners = groups.selected_owners(active)
    selected = [p for p in visible if p['id'] in owners]
    hidden = groups.hidden(active, skip)
    total = count = 0
    regions = Counter()
    stamp = []
    read_area = local_reader(store) if getattr(getattr(store, 'areas', None), 'entries', None) else None
    for item in store.items:
        key = item['id']
        total += item['count']
        if hidden and item.get('names'):
            total -= sum((key,n) in hidden for n in item['names'])
        if key not in active:
            continue
        ignore = frozenset(skip.get(str(key), ()))
        stamp.append((key, item['blob'], ignore))
        if item.get('names'):
            names = tuple(n for n in item['names'] if n not in ignore and (key,n) not in hidden)
            count += len(names)
            if read_area:
                regions.update(region(n, {n: {'_exit': read_area((key,n))}}) for n in names)
            else:
                regions.update(dict(_regions(names)))
        else:
            count += item['count']
    active_item = store.active or {}
    if len(selected) == 1:
        active_item = selected[0]
    usage, fraction, expires = usage_line(active_item)
    name = active_item.get('name', '暂无订阅')
    local = any(p.get('provider_key') for p in selected)
    if len(selected) > 1:
        name = source_count(selected) if local else f'{name} 等 {len(selected)} 份订阅'
        usage = ('本地来源不计订阅日期' if local else '按订阅查看用量和日期')
        fraction, expires = None, ''
    elif local:
        usage, fraction, expires = '本地节点 · 无订阅日期', None, ''
    interrupted = bool(app.connection_loss or (core and (not core.alive() or core.live and core.live.failed)))
    from standalone.takeover import display_ownership
    owned = bool(core and not interrupted and display_ownership(app.backend.lease, core.port))
    capture_label = ''
    if core and not interrupted and hasattr(app, '_current_tun'):
        from standalone.takeover import status_for
        tun = None if getattr(app, '_home_failed_runtime', False) else app._current_tun()
        capture_label = status_for(app, tun, owned, app.backend.lease.path.exists())
    return Launch(tuple(stamp), len(visible), total, count, tuple(regions.most_common()),
                  name, usage, fraction, expires, app.local_task, bool(core), core.port if core else 0,
                  owned, interrupted,
                  bool(getattr(getattr(app, 'inventory', None), 'dirty', False)),
                  bool(getattr(store,'recovery_required',False)), capture_label,
                  source_count(visible), local, len(selected))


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


def globe_size(w, *, live):
    """Use fixed raster sizes during a resize, leaving room for the live controls."""
    if w < 580:
        return 0
    if live:
        return 148 if w >= 720 else 104
    return 214 if w >= 700 else 172


def draw_globe(surface, x, y, edge):
    p, s = surface._palette, surface.scale
    surface.stamp(x*s, y*s, globe, round(edge*s), p['chart'], p['card'])


def selection_summary(d):
    """Show selected and catalog counts in the same order in both home layouts."""
    if getattr(d, 'selected_sources', None) is None:
        return f'共 {d.sources} 个来源 · 已选 {d.selected}/{d.total} 个节点'
    return f'已选 {d.selected_sources}/{d.sources} 个来源 · {d.selected}/{d.total} 个节点'


def offline_summary(d):
    """The two home renderers must agree on what the saved catalog permits."""
    ready = bool(d.sources and d.selected and not d.recovery)
    title = '导入第一份订阅' if not d.sources else '代理未连接'
    note = '可使用订阅链接、本地文件或 FlClash 已下载的副本。'
    if d.recovery:
        title, note = '订阅目录需要恢复', '已暂停连接，原文件仍保留。请先核对本机副本。'
    elif d.sources:
        if not ready:
            title = '先选择节点'
        note = selection_summary(d)
    return ready, d.task or title, note


def offline(surface, w, pad, d):
    """The same two explicitly scoped connect actions as the subscription page."""
    p = surface._palette
    text, box = surface._text, surface._box
    wide = w >= 580
    small = w < 450
    dense = getattr(surface, '_density', 0) in (2, 3)
    art = 0 if dense else globe_size(w, live=False)
    end = w-pad-art
    ready, title, note = offline_summary(d)
    bottom = 222 if not small or not ready else 267
    offset = (22 if d.draft and d.sources else 0) - (20 if dense else 0)
    bottom += offset
    orbit = getattr(surface, "orbit", False) is True
    if orbit:
        edge = surface._planet(w, 1, bottom-1)
        end = max(edge, min(w-pad, pad+304))
        art = max(0, w-pad-end)
    else:
        box(1, 1, w-1, bottom, 21, p['card'], p['border'])
    if art and not orbit:
        draw_globe(surface, w-art-16, (bottom-art)/2, art)
    surface._icon('power', pad, 24, 19, p['chart'])
    text(pad+27, 34, '独立代理', 90, 10, 'on_primary_container', True)
    # Keep the quiet secondary action off the illustration and out of the connect row.
    surface._button('rescue', pad+112, 34, 92, '网络急救')
    text(pad, 71 if dense else 79, title, end-pad, 20 if small or dense else 23, 'text', True)
    text(pad, 100 if dense else 118, note, end-pad, 10, 'muted')
    if d.draft and d.sources:
        hint = '勾选待应用，连接仍用上次生效的范围' if ready else '节点勾选尚未应用'
        text(pad, 122 if dense else 140, hint, end-pad, 9, 'warn', True)
    if d.task:
        text(pad, 166+offset, '正在核对，请稍候…', end-pad, 10, 'on_primary_container', True)
    elif ready:
        surface._button('desk-connect', pad, 165+offset, 167, '连接并启用系统代理', dark=True)
        surface._button('desk-port', pad if small else pad+178, (208 if small else 165)+offset, 122, '仅开本机端口')
        text(pad, bottom-19, '仅开端口时，只有指定了该端口的应用使用代理。', w-pad*2-art, 9, 'muted')
    elif d.sources and not d.recovery:
        surface._button('desk-nodes', pad, 168+offset, 124, '选择节点', dark=True)
    else:
        surface._button('desk-sources', pad, 168+offset, 124, '恢复订阅目录' if d.recovery else '添加订阅', dark=True)
    y = bottom + (8 if dense else 14)
    if not ready:
        if d.sources and not d.recovery:
            surface._button('desk-sources', pad, y+22, 110, '管理订阅')
            return y+54
        if orbit and not (d.recovery or d.task):
            y = _import_choices(surface, w, pad, y)
        surface._button('desk-design', pad, y+22, 110, '外观与布局')
        return y+54
    count = f'已选 {d.selected} 个节点'
    def summary(key, x, top, width):
        source = key == 'sources'
        surface._face('desk-'+key, x, top, x+width, top+144, 18, p['card'], p['card_hover'], p['border'])
        left, room = x+20, width-40
        surface._icon('sources' if source else 'library', left, top+18, 18, p['chart'])
        label = '节点来源' if d.has_local_sources else '订阅与用量'
        text(left+26,top+27,label if source else '全部节点',room-48,10,'muted',True)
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
            total_label = d.source_label or f'{d.sources} 份订阅'
            text(left,top+93, f'{total_label} · 共 {d.total} 条记录',room,10,'muted')
            text(left,top+123,'勾选待应用' if d.draft else '勾选节点与保存方案',
                 room,9,'warn' if d.draft else 'on_primary_container',True)
    half = (w-14)/2 if wide else w-2
    first, second = ('nodes','sources') if surface.route_first else ('sources','nodes')
    summary(first,1,y,half)
    summary(second,half+13 if wide else 1,y if wide else y+156,half)
    return distribution(surface, w, pad, y + (158 if wide else 314), d)


def region_cells(regions, room):
    """Keep the visible count and its exact inventory filter together, including overflow."""
    limit = max(2, min(6, int(room/111)))
    split = limit-1 if len(regions) > limit else len(regions)
    cells = [(name, count, (name,)) for name, count in regions[:split]]
    if split < len(regions):
        rest = regions[split:]
        cells.append(('其余', sum(count for _, count in rest), tuple(name for name, _ in rest)))
    return tuple(cells)


def _import_choices(surface, w, pad, top):
    """Offer shortcuts into the same protected import flow as the subscriptions page."""
    p = surface._palette
    columns = 3 if w >= 658 else 1
    gap = 14 if columns == 3 else 8
    width = (w-2-gap*(columns-1))/columns
    height = 128 if columns == 3 else 76
    surface._text(1, top+22, '选择导入方式', w-6, 13, 'text', True)
    y = top + 46
    for i, (action, title, note, glyph, ink) in enumerate((
            ('link', '使用订阅链接', '可粘贴多条 HTTPS 链接', 'sources', 'chart'),
            ('file', '选择本地文件', '可一次选择多个配置文件', 'library', 'success'),
            ('cache', '从 FlClash 导入', '选择本机已下载的副本', 'routes', 'chart'))):
        left = 1 + i*(width+gap) if columns == 3 else 1
        t = y if columns == 3 else y+i*(height+gap)
        right = left + width
        surface._face('desk-import/'+action, left, t, right, t+height, 16,
                      p['card'], p['card_hover'], p['border'])
        x = left+18
        surface._icon(glyph, x, t+(18 if columns == 3 else 27), 22, p[ink])
        text_left = x if columns == 3 else x+35
        center = t+(66 if columns == 3 else 25)
        room = right-text_left-(15 if columns == 3 else 39)
        surface._text(text_left, center, title, room, 11, 'text', True)
        surface._text(text_left, center+27, note, room, 9, 'muted')
        surface._icon('next', right-34, t+(20 if columns == 3 else 30), 16, p['muted'])
    return y+(height if columns == 3 else 3*height+2*gap)+10


def distribution_actions(right, *, live):
    """The offline summary already owns desk-nodes. The live toolbar owns desk-sources."""
    if live:
        return (('desk-nodes', right-158, 82, '全部节点'),
                ('desk-groups', right-68, 68, '策略组'))
    return (('desk-groups', right-109, 109, '分组预选'),)


def distribution(surface, w, pad, y, d):
    """Share the catalog's selected regions across both independent home layouts."""
    p, text = surface._palette, surface._text
    right, room = w-pad, w-2*pad
    actions = distribution_actions(right, live=d.live)
    title_room = actions[0][1]-pad-6
    center = y + (26 if d.live else 29)
    bar = y + (51 if d.live else 60)
    compact = d.live and title_room < 360
    if compact:
        bar += 23
    if d.live and d.draft:
        bar += 22
    surface._box(1, y, w-1, bar+57, 18, p['card'], p['border'])
    text(pad, center, '已选节点分布', min(100, title_room), 11, 'text', True)
    if d.live:
        offset = 0 if compact else 106
        count = selection_summary(d)
        text(pad+offset, y+56 if compact else center, count, room if compact else title_room-offset, 9, 'muted')
        if d.draft:
            text(pad, bar-12, '勾选待应用，运行中的组合保持不变', room, 9, 'warn', True)
    for key, x, width, label in actions:
        surface._button(key, x, center, width, label)
    cells = region_cells(d.regions, room)
    if not cells:
        note = '打开「全部节点」读取旧订阅的地区信息。' if d.selected else '尚未选择节点。'
        text(pad, bar+21, note, room, 10, 'muted')
        return bar+60
    left, cell = pad, room/len(cells)
    colors = p['region_inks']
    for i, (name, amount, places) in enumerate(cells):
        ink = colors[i]
        length = room*amount/max(d.selected, 1)
        if length > 1:
            surface._box(left, bar, left+max(1, length-2), bar+8, 4, ink)
        left += length
        x = pad+i*cell
        key = f'desk-region/{i}'
        surface._face(key, x-4, bar+15, x+cell-5, bar+49, 10, p['card'], p['card_hover'])
        surface._dot(x+8, bar+32, 3.5, ink)
        text(x+20, bar+32, f'{name}  {amount} 个', cell-28, 9, 'text')
        surface.region_links[key] = places
    return bar+60

"""DPI-sized artwork for Tk. No network, font glyphs or platform-specific icon files."""

from functools import lru_cache
from math import cos, hypot, pi, sin
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

AA = 5
LANCZOS = Image.Resampling.LANCZOS


@lru_cache(maxsize=192)
def _cached_corner(radius, border, fill, outline, top_highlight, inner_outline):
    # Sample the perimeter only. A 2000px-wide panel costs the same as a button.
    if not radius or not (fill or outline or top_highlight or inner_outline):
        return (Image.new('RGBA', (radius, radius)),) * 4
    size = (radius + 1) * 2
    image = Image.new("RGBA", (size * AA, size * AA))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, size * AA - 1, size * AA - 1), radius * AA,
                           fill=fill or None, outline=outline or None, width=border * AA)
    # Only the left-hand corners are used. Passing a box to resize keeps
    # neighbouring pixels available to the filter, unlike cropping first.
    if inner_outline or top_highlight:
        inset = (border if outline else 0) * AA
        for color, top in ((inner_outline, False), (top_highlight, True)):
            if not color or 2*inset >= size*AA:
                continue
            edge = Image.new("RGBA", image.size)
            ImageDraw.Draw(edge).rounded_rectangle(
                (inset, inset, size*AA-1-inset, size*AA-1-inset),
                max(0, radius*AA-inset), outline=color, width=AA)
            if top:
                fade = Image.linear_gradient("L").resize(image.size).point(lambda v: max(0, 255-2*v))
                edge.putalpha(ImageChops.multiply(edge.getchannel("A"), fade))
            image.alpha_composite(edge)
            inset += AA
        image = image.resize((radius, size), LANCZOS, box=(0, 0, radius*AA, size*AA))
        quarter = image.crop((0, 0, radius, radius))
        lower = image.crop((0, size-radius, radius, size))
    else:
        quarter = image.resize((radius, radius), LANCZOS, box=(0, 0, radius*AA, radius*AA))
        lower = ImageOps.flip(quarter)
    return quarter, ImageOps.mirror(quarter), lower, ImageOps.mirror(lower)


# At 200% scaling even a 21 logical pixel panel needs a 42 pixel radius.
# Keep a small separate LRU so its four corners share a single render.
_large_corner = lru_cache(maxsize=12)(_cached_corner.__wrapped__)


def _corner(radius, border, fill, outline, top_highlight="", inner_outline="", *, cache=True):
    render = _cached_corner.__wrapped__
    if cache and radius <= 80:
        render = _cached_corner if radius <= 40 else _large_corner
    return render(radius, border, fill, outline, top_highlight, inner_outline)


def corner(radius, stroke, fill, outline, index, top_highlight="", inner_outline=""):
    return _corner(radius, stroke, fill, outline, top_highlight, inner_outline)[index]


def round_rect(width, height, radius, fill, outline="", border=1, top_highlight="", inner_outline="", *,
               cache=True):
    """Rasterize at final device resolution and preserve a crisp one-pixel baseline."""
    radius = max(0, min(radius, width // 2, height // 2))
    image = Image.new("RGBA", (width, height), fill or (0, 0, 0, 0))
    if outline and border:
        ImageDraw.Draw(image).rectangle((0, 0, width - 1, height - 1), outline=outline, width=border)
    inset = border if outline else 0
    if inner_outline and 2*inset < min(width, height):
        ImageDraw.Draw(image).rectangle((inset, inset, width-1-inset, height-1-inset), outline=inner_outline)
        inset += 1
    if top_highlight and inset < height and 2*radius < width:
        ImageDraw.Draw(image).line((radius, inset, width-1-radius, inset), fill=top_highlight)
    if radius:
        corners = _corner(radius, border, fill, outline, top_highlight, inner_outline, cache=cache)
        for tile, (x, y) in zip(corners, ((0, 0), (width-radius, 0),
                                         (0, height-radius), (width-radius, height-radius)), strict=True):
            image.paste(tile, (x, y))
    return image


def check_stroke(size, color, progress=1., stroke_width=None):
    """Trace a round-capped check at constant speed along both segments."""
    side = size * AA
    image = Image.new("RGBA", (side, side))
    if progress <= 0:
        return Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    weight = max(1, round((stroke_width or max(1.6, size * .155)) * AA))
    radius = (weight - 1) / 2
    points = [(x * (side-1), y * (side-1)) for x, y in ((.12, .52), (.39, .79), (.88, .23))]
    lengths = [hypot(c-a, d-b) for (a, b), (c, d) in zip(points, points[1:])]
    remaining = min(progress, 1.) * sum(lengths)
    for (x, y), (u, v), length in zip(points, points[1:], lengths):
        fraction = min(1., remaining / length)
        end = x + (u-x)*fraction, y + (v-y)*fraction
        draw.line(((x, y), end), fill=color, width=weight)
        for a, b in ((x, y), end):
            draw.ellipse((a-radius, b-radius, a+radius, b+radius), fill=color)
        remaining -= length
        if remaining <= 0:
            break
    return image.resize((size, size), LANCZOS)


def raised_pill(width, height, radius, fill, outline, highlight, shade, *, cache=True):
    """Two light contact shadows within a fixed inset. No per-frame blur."""
    depth = min(2, max(0, height//6))
    body = height - depth
    image = Image.new("RGBA", (width, height))
    for dy, opacity in ((depth, 22), (1, 43)):
        shadow = round_rect(width, body, radius, shade, cache=cache)
        shadow.putalpha(shadow.getchannel("A").point(lambda v: v * opacity / 255))
        image.alpha_composite(shadow, (0, dy))
    face = round_rect(width, body, radius, fill, outline, 1,
                      highlight if width > 2*radius else "", cache=cache)
    image.alpha_composite(face)
    return image


def sheen_band(width, height, radius, color, progress, *, mask=None, band=None):
    """Clip a diagonal glint to an inset rounded mask, supersampling only the glint."""
    if mask is None:
        mask = round_rect(width, height, radius, "#ffffff", cache=False).getchannel("A")
    if band is None:
        span = min(width, max(10, min(110, width//3)))
        skew = min(height//3, span//2)
        ramp = Image.new("L", ((span+skew)*AA, height*AA))
        pen = ImageDraw.Draw(ramp)
        for index in range(span*AA):
            strength = max(0., 1-abs(2*index/(span*AA)-1))
            pen.line((index+skew*AA, 0, index, height*AA), fill=round(72*strength**1.5),
                     width=2)
        band = ramp.resize((span+skew, height), LANCZOS)
    if progress is None:
        return mask, band
    alpha = Image.new("L", (width, height))
    offset = round((width+band.width)*max(0., min(1., progress))) - band.width
    alpha.paste(band, (offset, 0))
    image = Image.new("RGBA", (width, height), color)
    image.putalpha(ImageChops.multiply(mask, alpha))
    return image


def page_glint(width, height, color):
    image = Image.new("RGBA", (width, height), color)
    ramp = Image.new("L", (width, 1))
    ramp.putdata([round(255*sin(pi*x/max(1, width-1))**2) for x in range(width)])
    image.putalpha(ramp.resize((width, height)))
    return image


# The Google G comes directly from Google. Codex and Muse use Lobe Icons.
# See REFERENCES.md for source URLs, versions, terms and integrity.
BRAND_FILES = {
    "google": ("google.png", 192),
    "codex": ("openai.png", 640),
    "muse": ("muse.png", 640),
}


@lru_cache(maxsize=len(BRAND_FILES))
def _brand_source(style):
    filename, edge = BRAND_FILES[style]
    with Image.open(Path(__file__).resolve().parent / "assets" / "brands" / filename, formats=("PNG",)) as source:
        if source.size != (edge, edge):
            raise ValueError("Unexpected service icon dimensions")
        return source.convert("RGBA")


def icon(style, size, ink):
    """Consistent round stroke caps, geometric arcs and optical margins on a 24-unit grid."""
    if style in BRAND_FILES:
        source = _brand_source(style)
        if style == "codex":
            # ChatGPT uses the same silhouette in both themes. Keep the route ID intact.
            image = Image.new("RGBA", (size, size), ink)
            image.putalpha(source.getchannel("A").resize((size, size), LANCZOS))
            return image
        return source.resize((size, size), LANCZOS)
    n = size * 6
    art = Image.new("RGBA", (n, n))
    draw = ImageDraw.Draw(art)
    k = n / 24
    weight = max(1, round(1.93 * k))

    def xy(*points):
        return tuple(round(i * k) for i in points)

    def path(*points, thick=weight):
        coords = xy(*points)
        draw.line(coords, fill=ink, width=thick, joint="curve")
        r = thick * .46
        for x, y in zip(coords[::2], coords[1::2], strict=True):
            draw.ellipse((x-r, y-r, x+r, y+r), fill=ink)

    def ring(x, y, r, fill=None, thick=weight):
        draw.ellipse(xy(x-r, y-r, x+r, y+r), fill=fill, outline=ink, width=thick)

    if style == "home":
        path(3, 10.4, 11.2, 3.5, 12.8, 3.5, 21, 10.4, 21, 19, 19.5, 20.5,
             15, 20.5, 15, 14, 9, 14, 9, 20.5, 4.5, 20.5, 3, 19, 3, 10.4)
    elif style == "library":
        for x in (3, 13.5):
            for y in (3, 13.5):
                draw.rounded_rectangle(xy(x, y, x+7.5, y+7.5), round(2*k), outline=ink, width=weight)
    elif style == "sources":
        path(2.5, 7.5, 12, 2.8, 21.5, 7.5, 12, 12, 2.5, 7.5)
        path(2.5, 12, 12, 16.5, 21.5, 12)
        path(2.5, 16.5, 12, 21, 21.5, 16.5)
    elif style in ("starred", "star"):
        points = [(12+sin(i*pi/5)*(10 if not i%2 else 5), 12-cos(i*pi/5)*(10 if not i%2 else 5)) for i in range(10)]
        draw.polygon([xy(x,y) for x,y in points], fill=ink if style == "starred" else None,
                     outline=ink, width=weight)
    elif style in ("checked", "box", "partial"):
        draw.rounded_rectangle(xy(2.5, 2.5, 21.5, 21.5), round(k*5),
                               outline=ink, width=weight, fill=ink if style != "box" else None)
        if style != "box":
            coords = xy(6.5, 12.2, 10.3, 16, 17.5, 8.4) if style == "checked" else xy(6.5,12,17.5,12)
            draw.line(coords, fill="white", width=max(weight,round(2.4*k)), joint="curve")
    elif style == "automatic":
        draw.arc(xy(3, 3, 21, 21), 190, 330, fill=ink, width=weight)
        draw.arc(xy(3, 3, 21, 21), 10, 150, fill=ink, width=weight)
        path(20, 3, 20, 8.3, 14.7, 8.3)
        path(4, 21, 4, 15.7, 9.3, 15.7)
    elif style == "paused":
        for x in (6.5, 14):
            draw.rounded_rectangle(xy(x, 4, x+3.5, 20), max(1, round(1.5*k)), fill=ink)
    elif style == "power":
        draw.arc(xy(2.4, 2.6, 21.6, 21.8), -54, 234, fill=ink, width=round(2.3*k))
        path(12, 2.1, 12, 11.8, thick=round(2.3*k))
    elif style == "calendar":
        draw.rounded_rectangle(xy(2.5, 4.5, 21.5, 21.5), round(k*4), outline=ink, width=weight)
        path(3.7, 10, 20.3, 10)
        path(7.8, 2.6, 7.8, 6.1)
        path(16.2, 2.6, 16.2, 6.1)
        ring(8, 15, .8, ink)
        ring(12, 15, .8, ink)
    elif style == "warn":
        path(2, 19, 11.1, 3.4, 12.9, 3.4, 22, 19, 21, 20.5, 3, 20.5, 2, 19)
        path(12, 9.2, 12, 13.7, thick=round(2.2*k))
        ring(12, 17, 1.1, ink)
    elif style == "danger":
        ring(12, 12, 10.3)
        path(8.4, 8.4, 15.6, 15.6)
        path(8.4, 15.6, 15.6, 8.4)
    elif style in ("info", "check", "history"):
        ring(12, 12, 10.3)
        if style == "info":
            ring(12, 7.2, 1.2, ink)
            path(12, 11, 12, 16.9, thick=round(2.2*k))
        elif style == "check":
            path(7.2, 12, 10.5, 15.3, 17.1, 8.9, thick=round(2.1*k))
        else:
            path(12, 6.8, 12, 12.1, 15.8, 14.2)
    elif style == "next":
        path(2.5, 12, 20.5, 12)
        path(14.8, 6.3, 20.5, 12, 14.8, 17.7)
    elif style in ("up", "down"):
        y, v = (15, 9) if style == "up" else (9, 15)
        path(5.5, y, 12, v, 18.5, y)
    elif style in ("left", "right"):
        x, v = (15, 9) if style == "left" else (9, 15)
        path(x, 5.5, v, 12, x, 18.5)
    elif style == "claude":
        for i in range(12):
            theta = pi * (i+.35) / 6
            dx, dy = cos(theta), sin(theta)
            extent = 10.2 if i % 3 else 9.2
            path(12+dx*2.8, 12+dy*2.8, 12+dx*extent, 12+dy*extent, thick=round(k*2.15))
    elif style == "domestic":
        path(2, 10.6, 12, 3, 22, 10.6)
        path(4.4, 9, 4.4, 19.2, 5.7, 20.6, 18.3, 20.6, 19.6, 19.2, 19.6, 9)
        path(9, 14.7, 11.5, 16.9, 15.4, 12.2)
    elif style == "other":
        ring(12, 12, 10.35)
        draw.ellipse(xy(7.4, 2, 16.6, 22), outline=ink, width=round(k*1.66))
        path(3, 12, 21, 12, thick=round(k*1.66))
    elif style == "screen":
        draw.rounded_rectangle(xy(2, 4, 22, 17), round(k*2.7), outline=ink, width=weight)
        path(12, 17, 12, 20)
        path(8, 20, 16, 20)
    elif style == "terminal":
        draw.rounded_rectangle(xy(2, 3, 22, 21), round(k*4.5), outline=ink, width=weight)
        path(6, 8, 10, 12, 6, 16)
        path(13, 16, 17, 16)
    elif style == "quality":
        for x, top in ((5, 14), (12, 9), (19, 4)):
            path(x, top, x, 19.5, thick=round(k*3.7))
    elif style == "routes":
        path(3.5, 7.5, 20.5, 7.5, 16, 3)
        path(20.5, 16.5, 3.5, 16.5, 8, 21)
    elif style == "watch":
        path(1.5, 12, 5.5, 12, 9, 4.7, 14, 19.3, 17.3, 12, 22.5, 12)
    elif style == "settings":
        for y, x in ((7, 8), (17, 16)):
            path(2.5, y, x-2.7, y)
            path(x+2.7, y, 21.5, y)
            ring(x, y, 3.5)
    else:
        path(4, 12, 9, 17, 20, 6)
    return art.resize((size, size), LANCZOS)


def _glow(layer, color, x, y, sx, sy, strength):
    width, height = layer.size
    mask = Image.radial_gradient("L").point([round(strength*255*(1-i/255)**1.7) for i in range(256)])
    mask = mask.resize((round(2*sx*width), round(2*sy*height)), Image.Resampling.BILINEAR)
    left, top = round((x-sx)*width), round((y-sy)*height)
    layer.paste(color, (left, top, left+mask.width, top+mask.height), mask)


@lru_cache(maxsize=2)
def _silk(dark, material=None):
    """A static, wide tonal field. The left third stays quiet for status text."""
    w, h = 1120, 210
    if material is None:
        from ui_kit import THEMES
        material = THEMES["dark" if dark else "light"]["silk"]
    base, blue, lilac, blush, foam, rim = material
    layer = Image.new("RGB", (w, h), base)
    _glow(layer, foam, .96, .03, .43, 1.18, .9)
    _glow(layer, lilac, .72, .18, .38, 1.48, .9)
    _glow(layer, blue, .61, .88, .37, 1.37, .86)
    _glow(layer, blush, .89, .95, .29, 1.1, .83)
    # Broad translucent folds with a light rim, independent of network readings.
    for offset, lean, amp, phase, tint, alpha in (
            (.57, -.52, .30, .35, blue, .37),
            (.62, -.19, .245, .48, lilac, .28),
            (.76, .21, .245, .34, blush, .28),
            (.81, .27, .19, .47, foam, .19)):
        curve = [(i, round(h*(offset + lean*(i/w-.68) + amp*cos(13.5*(i/w-phase)))))
                 for i in range(-4, w+7, 4)]
        mask = Image.new("L", (w, h))
        ImageDraw.Draw(mask).polygon(curve + [(w+8, h*2), (-5, h*2)], fill=255)
        broad = mask.filter(ImageFilter.GaussianBlur(23))
        side = ImageChops.subtract(broad, mask).point(lambda i: min(255, int(i*alpha*2.8)))
        layer.paste(tint, (0, 0, w, h), side)
        inside = ImageChops.subtract(mask, broad).point(lambda i: int(i*(.45 if dark else 1.25)))
        layer.paste(rim, (0, 0, w, h), inside)
        edge = Image.new("L", (w, h))
        ImageDraw.Draw(edge).line(curve, fill=87 if dark else 192, width=1)
        layer.paste(rim, (0, 0, w, h), edge.filter(ImageFilter.GaussianBlur(.55)))
    ramp = Image.linear_gradient("L")
    right = ramp.transpose(Image.Transpose.ROTATE_90).point(
        lambda x: round(255 * min(1, max(0, (x/255-.25)*3.15)) ** 1.7)).resize((w, h))
    bottom = ramp.point(lambda y: round(255 * min(1, (1-y/255)*4.4))).resize((w, h))
    mask = ImageChops.multiply(right, bottom).point(lambda v: round(v * (.125 if dark else .075)))
    return Image.composite(layer, Image.new("RGB", (w, h), base), mask)


def header(width, height, radius, dark, material=None):
    # Keep the quiet quarter transparent to layout: the card supplies that
    # solid fill. Only the right illustration and its top corner are rasterized.
    base = _silk(dark, material)
    area = (base.width//4-2, 0, base.width, base.height)
    image = base.resize((width, height), Image.Resampling.BILINEAR, box=area).convert("RGBA")
    radius = min(radius, height//2, width//2)
    if radius:
        mask = _corner(radius, 0, "#ffffff", "")[1]
        tile = image.crop((width-radius, 0, width, radius))
        tile.putalpha(mask.getchannel("A"))
        image.paste(tile, (width-radius, 0))
    return image


def usage_ring(size, ticks, track, ink):
    """Only for measured subscription usage. One thousand ticks equal the full allowance."""
    dim = size * AA
    surface = Image.new("RGBA", (dim, dim))
    pen = ImageDraw.Draw(surface)
    edge = max(AA*2, round(dim*.085))
    box = (AA, AA, dim-AA-1, dim-AA-1)
    pen.ellipse(box, outline=track, width=edge)
    if ticks > 0:
        angle = min(1., ticks/1000.)*2*pi
        pen.arc(box, -90, -90+360*min(1., ticks/1000.), fill=ink, width=edge)
        for x in (0., angle):
            radius = (dim-edge)/2 - AA
            a, b = dim/2+sin(x)*radius, dim/2-cos(x)*radius
            pen.ellipse((a-edge/2, b-edge/2, a+edge/2, b+edge/2), fill=ink)
    return surface.resize((size, size), LANCZOS)


def sparkline(width, height, samples, scale, peak, total, small, ink, warn, failure):
    """A single antialiased layer. Missing probes split paths, never interpolate them."""
    aa = 3 if not small else AA
    pad = round((3 if small else 5)*scale)
    points = []
    for i, value in enumerate(samples):
        x = pad + (width-2*pad) * (i/(len(samples)-1) if len(samples) > 1 else .5)
        x, y = round(x*aa), round((height-pad-(height-2*pad)*(value or 0)/peak)*aa)
        points.append((x, y, value))
    # A first reading can be a single dot on a 4K display. Supersample
    # just the ink, with room for halos, failure marks and the Lanczos filter.
    left, top, right, bottom = 0, 0, width, height
    if not small and points:
        margin = round(6*scale) + 5
        left = max(0, min(x for x, _, _ in points)//aa - margin)
        right = min(width, max(x for x, _, _ in points)//aa + margin + 1)
        top = max(0, min(y for _, y, _ in points)//aa - margin)
        bottom = min(height, max(y for _, y, _ in points)//aa + margin + 1)
    if not points or left >= right or top >= bottom:
        return Image.new("RGBA", (width, height))
    w, h = right-left, bottom-top
    image = Image.new("RGBA", (w*aa, h*aa))
    draw = ImageDraw.Draw(image)
    weight = max(1, round(aa*scale*(1.65 if small else 2.2)))
    prev = None
    for i, (x, y, value) in enumerate(points):
        x, y = x-left*aa, y-top*aa
        if value is None:
            d = round((2 if small else 3.4)*scale*aa)
            for dx in (d, -d):
                draw.line((x-dx, y-d, x+dx, y+d), fill=failure, width=weight)
            prev = None
            continue
        if prev:
            draw.line((*prev, x, y), fill=ink, width=weight)
        dot = not small or not prev or i == len(samples)-1
        r = (1.7 if small else 3.4)*scale*aa if dot else weight/2
        if dot and not small:
            halo = r + 1.8*scale*aa
            draw.ellipse((x-halo, y-halo, x+halo, y+halo), fill=ink+"30")
        draw.ellipse((x-r, y-r, x+r, y+r), fill=warn if total and value < total else ink)
        prev = x, y
    layer = image.resize((w, h), LANCZOS)
    if (w, h) == (width, height):
        return layer
    result = Image.new("RGBA", (width, height))
    result.paste(layer, (left, top))
    return result

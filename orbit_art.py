"""Self-contained artwork for the Orbit dashboard. No network, DNS or geolocation."""

from functools import lru_cache
import math
from pathlib import Path
from threading import Thread

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageOps, WebPImagePlugin

ASSETS = Path(__file__).resolve().parent / "assets" / "orbit"
LANCZOS = Image.Resampling.LANCZOS


@lru_cache(maxsize=8)
def rail_mark(size):
    """Two folded planes from the local motion study, rasterized at the UI scale."""
    side = 264
    art = Image.new("RGBA", (side, side))

    def plane(points, low, high, angle):
        mask = Image.new("L", art.size)
        ImageDraw.Draw(mask).polygon([(round(6*x), round(6*y)) for x, y in points], fill=255)
        field = Image.linear_gradient("L").resize((side*2, side*2)).rotate(angle)
        field = ImageOps.autocontrast(field.crop((side//2, side//2, side*3//2, side*3//2)))
        art.paste(ImageOps.colorize(field, low, high), mask=mask)

    plane([(2.7,11.4),(2.5,10.2),(3.6,9.5),(40.4,2),(41.9,2.1),(41.35,3.3),
           (30.85,15.05),(28.45,16.3),(10.65,19.7)], "#7b74ff", "#e0d5ff", 135)
    plane([(11.4,22.75),(28.3,19.4),(29.2,19.6),(28.85,20.23),
           (11.05,41),(10,41.4),(9.88,40.42)], "#d0c5ff", "#825fff", 42)
    fold = Image.new("RGBA", art.size)
    ImageDraw.Draw(fold).polygon([(64,118),(248,20),(185,90),(171,98)], fill=(133,112,245,166))
    return Image.alpha_composite(art, fold).resize((size, size), LANCZOS)


# Schematic anchors in the two projections, not coordinates or exit claims.
ANCHORS = {
    "pacific": ((.165, .794), (.856, .704)),
    "west": ((.165, .794), (.782, .561)),
    "japan": ((.311, .636), (.703, .465)),
    "korea": ((.311, .636), (.453, .368)),
    "relay": ((.165, .794), (.66, .44)),
}


def projection(area):
    return {"日本": "japan", "韩国": "korea", "美国": "pacific",
            "加拿大": "west"}.get(area, "relay")


def point(view, t):
    """Parametric arc used by both the painted trail and the moving highlight."""
    (x0, y0), (x3, y3) = ANCHORS[view]
    sweep = .14 if view in ("japan", "korea") else .22
    apex = .114 if view in ("japan", "korea") else .09
    control = (apex - (y0 + y3) / 8) / .75
    u = 1 - t
    return (x0 + (x3 - x0) * (t*t*t + 3*u*t*(u*sweep + t*(1-sweep))),
            u**3 * y0 + 3*t*u*control + t**3 * y3)


@lru_cache(maxsize=2)
def _source(view):
    try:
        with Image.open(ASSETS / (view + ".webp"), formats=("WEBP",)) as image:
            return image.convert("RGB")
    except (OSError, ValueError):
        # A damaged asset must not block proxy controls or the repair page.
        return None


@lru_cache(maxsize=1)
def warm_plates():
    """Decode the two local textures during widget creation. No Tk handles leave the UI thread."""
    def decode():
        for plate in ("pacific", "asia"):
            _source(plate)
    if WebPImagePlugin.SUPPORTED:
        try:
            Thread(target=decode, name="orbit-art", daemon=True).start()
        except RuntimeError:
            pass  # A later synchronous load is still valid.


def _rgb(ink):
    return ImageColor.getrgb(ink)


def _mask(width, height, solid, stop):
    ramp = Image.new("L", (256, 1))
    def smooth(x):
        t = max(0., min(1., (x - solid) / (stop - solid)))
        return round(t*t*(3 - 2*t)*255)
    ramp.putdata([smooth(i / 255) for i in range(256)])
    return ramp.resize((width, height), Image.Resampling.BILINEAR)


@lru_cache(maxsize=2)
def _texture(plate, width, height, dark, base, crop=False):
    """Resample only on an art-direction breakpoint. Never in a motion callback."""
    full = _source(plate)
    bed = Image.new("RGB", (width, height), base)
    if full is None:
        return bed
    # Compact illustrations have no map pins. Crop their side margins
    # instead of squeezing a panoramic globe into a near-square window.
    box = None
    if crop and width * full.height < full.width * height:
        span = full.height * width / height
        left = (full.width - span) * .5
        box = (left, 0, left + span, full.height)
    sky = full.resize((width, height), Image.Resampling.BILINEAR, box=box, reducing_gap=1.5)
    if not dark:
        sky = ImageOps.colorize(sky.convert("L"), "#f4f6ff", "#7461ce", "#c3c7ff",
                                blackpoint=15, midpoint=107)
    # Leave the leading edge empty so the node name is always on solid ink.
    return Image.composite(sky, bed, _mask(width, height, .0, .16 if dark else .21))


def scene(width, height, radius, dark, base, view, show_route):
    """One cached, right-aligned image; the left side can stretch with the window."""
    plate = "asia" if view in ("japan", "korea") else "pacific"
    img = _texture(plate, width, height, dark, base, crop=not show_route).convert("RGBA")
    if show_route and _source(plate) is not None:
        unit = height / 270
        aa = 2 if height < 385 else 1
        pts = [point(view, i / 120) for i in range(121)]
        coords = [(round(x*width*aa), round(y*height*aa)) for x, y in pts]
        over = Image.new("RGBA", (width*aa, height*aa))
        pen = ImageDraw.Draw(over)
        def dot(x, y, r, fill, outline=None, line=1):
            r = max(1, round(r*unit*aa))
            pen.ellipse((x-r, y-r, x+r, y+r), fill, outline, max(1, round(line*unit*aa)))
        beam = (226, 216, 255) if dark else (80, 62, 197)
        for size, opacity in ((8, 22), (4, 38), (1.65, 230)):
            pen.line(coords, (*beam, opacity), max(1, round(unit*size*aa)), joint="curve")
        for i, (x, y) in enumerate((coords[0], coords[-1])):
            color = ((74, 231, 205) if dark else (3, 140, 118)) if i else (
                (200, 175, 255) if dark else (101, 70, 217))
            for r, opacity in ((22, 20), (17, 45)):
                dot(x, y, r, (*color, opacity))
            dot(x, y, 12, (*color, 65), (*color, 225))
            dot(x, y, 5, color, "#ffffff", 1.8)
        if aa != 1:
            over = over.resize((width, height), LANCZOS)
        img.alpha_composite(over)
    # Only the right-hand corners are rounded. Keep the edge smooth at odd DPIs.
    r = min(radius, width//2, height//2)
    if r > 0:
        shape = Image.new("L", (r*4, r*4))
        ImageDraw.Draw(shape).ellipse((-4*r, 0, 4*r-1, 8*r-1), fill=255)
        corner = shape.resize((r, r), LANCZOS)
        mask = Image.new("L", (width, height), 255)
        mask.paste(corner, (width-r, 0))
        mask.paste(ImageOps.flip(corner), (width-r, height-r))
        img.putalpha(mask)
    return img


def flare(diameter, light):
    """Small movable overlay. A route animation never swaps the full background."""
    d = diameter * 3
    img = Image.new("RGBA", (d, d))
    pen = ImageDraw.Draw(img)
    tint = (97, 58, 209) if light else (221, 207, 255)
    for inset, alpha in ((.02, 20), (.13, 56), (.24, 128), (.36, 255)):
        m = round(d*inset)
        pen.ellipse((m, m, d-1-m, d-1-m), (*tint, alpha) if alpha < 255 or light else "white")
    return img.resize((diameter, diameter), LANCZOS)


def ring(size, ticks, track, ink, light):
    """Thousandth units, with no fictitious sliver on a zero or unknown quota."""
    n = size * 3
    img = Image.new("RGBA", (n, n))
    pen = ImageDraw.Draw(img)
    center = (n-1) / 2
    weight = max(3, round(n*.085))
    radius = (n - weight - 3) / 2
    border = (1, 1, n-2, n-2)
    pen.ellipse(border, outline=track, width=weight)
    if ticks <= 0:
        return img.resize((size, size), LANCZOS)
    if ticks >= 1000:
        pen.ellipse(border, outline=ink, width=weight)
    else:
        start, end = _rgb(light), _rgb(ink)
        span = ticks*math.tau/1000
        steps = max(1, round(span*radius/2))
        r = weight/2
        for i in range(steps+1):
            t = i/steps
            a = t*span
            x, y = center+radius*math.sin(a), center-radius*math.cos(a)
            col = tuple(round(u + (v-u)*t) for u, v in zip(start, end))
            pen.ellipse((x-r, y-r, x+r, y+r), fill=col)
    return img.resize((size, size), LANCZOS)


def peak_for(rows):
    high = max((max(down, up) for _, down, up in rows), default=0)
    if high <= 0:
        return 1
    unit = 1024**min(6, max(0, int(math.log(high, 1024))))
    value = high/unit
    step = next(x for x in (1, 2, 4, 8, 12, 16, 20, 24, 32, 40, 48, 64, 80, 100,
                             128, 160, 200, 256, 320, 400, 512, 640, 800, 1024, float("inf"))
                if x >= value)
    return math.ceil(high) if not math.isfinite(step) else int(step*unit)


def _spline(coords):
    """Piecewise monotone interpolation, bounded by each pair of observations."""
    if len(coords) < 2:
        return coords
    out = [coords[0]]
    slopes = [(y1-y0)/max(1e-6, x1-x0)
              for (x0, y0), (x1, y1) in zip(coords, coords[1:])]
    tangents = [slopes[0]]
    for left, right in zip(slopes, slopes[1:]):
        tangents.append(2*left*right/(left+right) if left*right > 0 else 0.)
    tangents.append(slopes[-1])
    for i, ((x0, y0), (x1, y1)) in enumerate(zip(coords, coords[1:])):
        dx = x1-x0
        steps = max(1, min(30, round(dx/4)))
        for k in range(1, steps+1):
            t = k/steps
            u = 1-t
            y = y0 + (y1-y0)*t*t*(3-2*t) + dx*t*u*(u*tangents[i]-t*tangents[i+1])
            out.append((x0+dx*t, max(min(y0, y1), min(max(y0, y1), y))))
    return out


def graph(width, height, points, seconds, peak, down, up, grid, unit):
    """Paint reduced aggregate rates only. Leading unsampled time stays empty."""
    aa = 3 if width < 960 else 2
    w, h = width*aa, height*aa
    img = Image.new("RGBA", (w, h))
    pen = ImageDraw.Draw(img)
    scale = unit*aa
    pad = round(6*scale)
    step = max(3, round(scale*6))
    for i in range(4):
        y = pad+(h-pad*2)*i/3
        for x in range(pad, w-pad, step):
            pen.line((x,y,x+scale*1.5,y), fill=grid, width=max(1, round(.9*scale)))
    if not points:
        return img.resize((width, height), LANCZOS)
    finish = points[-1][0]
    for channel, ink in ((1, down), (2, up)):
        coords = [(pad+(w-pad*2)*(1-(finish-p[0])/seconds),
                   pad+(h-pad*2)*(1-p[channel]/peak)) for p in points if 0 <= finish-p[0] <= seconds]
        stroke = _spline(coords)
        if len(stroke)>1:
            mask = Image.new("L", (w, h))
            ImageDraw.Draw(mask).polygon([*stroke, (stroke[-1][0], h-pad), (stroke[0][0], h-pad)], fill=255)
            ramp = Image.linear_gradient("L").resize((1,h)).point(lambda x: round((255-x)*.27)).resize((w,h))
            fill = Image.new("RGBA", (w, h), ink)
            fill.putalpha(ImageChops.multiply(mask, ramp))
            img.alpha_composite(fill)
            pen.line(stroke, fill=ink, width=max(2,round(1.9*scale)), joint="curve")
        x, y = stroke[-1]
        for rad, color in ((6, (*_rgb(ink), 75)), (3.2, ink)):
            r = rad*scale
            pen.ellipse((x-r,y-r,x+r,y+r), fill=color)
    return img.resize((width,height), LANCZOS)

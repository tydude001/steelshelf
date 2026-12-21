"""Find the steelbook in a spine photo, so the shelf can show the real spine.

A spine photo is a case held upright in a hand over carpet or a table, shot from
above. `detect` straightens the small tilt a hand gives it, finds the case, and
returns the box as fractions of the straightened frame; `cut` takes that box out
of the full photo for the shelf.

The case is found by being unlike what it lies on. Its face is smooth running top
to bottom where carpet and wood grain are rough, and where the art is busy it is
still not the ground's colour: columns that are one or the other, joined across a
line of print, give the long edges; rows the same between them give the ends.
Each is then snapped to the sharpest edge nearby. Tuned on 72 real spine
photos (2026-09-25): a gold case on brown carpet is not found, and a
hand under a case's foot can come along in the crop; the crop editor fixes both.
"""

import io
import json
import math
from array import array
from dataclasses import asdict, dataclass

from PIL import Image, ImageChops, ImageFilter, ImageMath, ImageOps, ImageStat

WORK_H = 640  # detection runs on the photo scaled to this height
ANGLES = [-8.0 + 0.5 * i for i in range(33)]  # tilt searched, degrees
# A case's spine face is 1:14 and a slipcover's about 1:5; outside these it is not one.
MIN_RATIO, MAX_RATIO = 0.04, 0.26
SLIP_RATIO = 0.16  # wider than this: shot in its slipcover
SMOOTH = 0.45  # a case column is at most this rough, against the ground's roughness
SMOOTH_ROWS = 0.6  # rows are judged on their smoothest fifth, which carpet shares more of
GROUND = 0.35  # a case column or row has less of the ground's colour than this
STRIP_H = 600  # the derived strip's height


# Where the crop editor starts when nothing was found: a tall strip down the middle.
DEFAULT = (0.4, 0.05, 0.6, 0.95)


@dataclass
class Box:
    """The spine face in the upright photo, turned `turns` quarter turns clockwise and
    then straightened by `angle` degrees; x0..y1 are fractions of that frame."""

    x0: float
    y0: float
    x1: float
    y1: float
    angle: float = 0.0
    turns: int = 0

    def ratio(self, size: tuple[int, int]) -> float:
        """Width over height of the box, in pixels of a frame of this (w, h)."""
        w, h = size
        return (self.x1 - self.x0) * w / max(1e-6, (self.y1 - self.y0) * h)

    def dumps(self) -> str:
        return json.dumps({k: round(v, 4) if isinstance(v, float) else v
                           for k, v in asdict(self).items()})

    @classmethod
    def loads(cls, text: str | None) -> "Box | None":
        if not text:
            return None
        try:
            d = json.loads(text)
            return cls(**{k: d[k] for k in ("x0", "y0", "x1", "y1", "angle", "turns")})
        except (ValueError, KeyError, TypeError):
            return None


def open_upright(data: bytes, height: int | None = None) -> Image.Image | None:
    """Decode a photo upright (EXIF applied), optionally scaled to `height`."""
    try:
        img = Image.open(io.BytesIO(data))
        if height:
            img.draft("RGB", (height * 2, height * 2))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        return None
    if height and img.height > height:
        img = img.resize((round(img.width * height / img.height), height), Image.BILINEAR)
    return img


def frame(img: Image.Image, turns: int, angle: float) -> Image.Image:
    """The photo turned and straightened the way a Box's fractions are measured."""
    if turns % 4:
        img = img.transpose([None, Image.ROTATE_270, Image.ROTATE_180,
                             Image.ROTATE_90][turns % 4])
    if angle:
        img = img.rotate(angle, resample=Image.BICUBIC, fillcolor=(0, 0, 0))
    return img


# The detector works on Pillow "F" (float) images and plain lists, so the image needs
# no numpy. Pixel values are whole numbers, so gradients, medians and percentiles
# come out as they did when it was tuned with numpy.


def _grad(gray: Image.Image, axis: int) -> Image.Image:
    """|difference| between neighbours down (axis 0) or across (axis 1); the last row
    or column, which has no neighbour, is zero."""
    w, h = gray.size
    out = Image.new("F", (w, h), 0.0)
    if axis == 0 and h > 1:
        a, b = gray.crop((0, 1, w, h)), gray.crop((0, 0, w, h - 1))
    elif axis == 1 and w > 1:
        a, b = gray.crop((1, 0, w, h)), gray.crop((0, 0, w - 1, h))
    else:
        return out
    out.paste(ImageMath.lambda_eval(lambda e: abs(e["a"] - e["b"]), a=a, b=b), (0, 0))
    return out


def _col_sums(img: Image.Image) -> list[float]:
    w, h = img.size
    return [v * h for v in array("f", img.resize((w, 1), Image.BOX).tobytes())]


def _row_sums(img: Image.Image) -> list[float]:
    w, h = img.size
    return [v * w for v in array("f", img.resize((1, h), Image.BOX).tobytes())]


def _rows(img: Image.Image) -> list[array]:
    w = img.width
    data = array("f", img.tobytes())
    return [data[y * w: (y + 1) * w] for y in range(img.height)]


def _median(values) -> float:
    s = sorted(values)
    n = len(s)
    return float(s[n // 2]) if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _percentile(values, q: float) -> float:
    """numpy's default (linear) percentile."""
    s = sorted(values)
    pos = (len(s) - 1) * q / 100
    i = math.floor(pos)
    if i + 1 >= len(s):
        return float(s[i])
    return s[i] + (s[i + 1] - s[i]) * (pos - i)


def _box_mean(profile: list[float], k: int) -> list[float]:
    """The mean over a centred window of k (odd), zeros beyond the ends: numpy's
    convolve(profile, ones(k) / k, mode="same")."""
    pre = [0.0]
    for v in profile:
        pre.append(pre[-1] + v)
    n, r = len(profile), k // 2
    return [(pre[min(n, i + r + 1)] - pre[max(0, i - r)]) / k for i in range(n)]


def _peaks(profile: list[float], spread: int) -> list[float]:
    """The profile less its local mean: straight edges stand out, texture sinks."""
    return [p - m for p, m in zip(profile, _box_mean(profile, spread))]


def _gray(img: Image.Image) -> Image.Image:
    return img.convert("L").filter(ImageFilter.BoxBlur(1)).convert("F")


def _tilt(img: Image.Image) -> float:
    """The tilt that makes the frame's long vertical edges straightest: the column sums
    of the horizontal gradient peak hardest where a straight edge runs the height."""
    best = (-1.0, 0.0)
    w, h = img.size
    rows = (0, int(h * 0.1), w, int(h * 0.9))
    for a in ANGLES:
        g = _grad(_gray(img.rotate(a, resample=Image.BILINEAR)), 1).crop(rows)
        prof = _peaks(_col_sums(g), 25)
        score = sum(sorted(prof)[-2:])  # the two strongest edges
        if score > best[0]:
            best = (score, a)
    return best[1]


def _texture(img: Image.Image) -> Image.Image:
    """Local roughness: the vertical gradient of the unblurred frame, which carpet and
    table grain are full of and a case's face, running top to bottom, is not."""
    return _grad(img.convert("L").convert("F"), 0)


def _ground(img: Image.Image) -> Image.Image:
    """Per pixel, whether it looks like what the case lies on (255) or not (0): within
    two spreads of the colour down both sides of the frame, above where a hand holds it."""
    w, h = img.size
    m = max(4, w // 10)
    y0, y1 = int(h * 0.05), int(h * 0.6)
    left = ImageStat.Stat(img.crop((0, y0, m, y1)))
    right = ImageStat.Stat(img.crop((w - m, y0, w, y1)))
    n = left.count[0] + right.count[0]
    masks = []
    for c, band in enumerate(img.split()):
        mean = (left.sum[c] + right.sum[c]) / n
        var = (left.sum2[c] + right.sum2[c]) / n - mean * mean
        lim = 2 * (math.sqrt(max(0.0, var)) + 4.0)
        masks.append(band.point(lambda v, mean=mean, lim=lim: 255 if abs(v - mean) < lim else 0))
    return ImageChops.darker(ImageChops.darker(masks[0], masks[1]), masks[2])


def _runs(smooth: list[bool], gap: int) -> list[tuple[int, int]]:
    """Runs of True, joining runs split by `gap` or fewer False (a line of print)."""
    runs: list[list[int]] = []
    for x, v in enumerate(smooth):
        if not v:
            continue
        if runs and x - runs[-1][1] <= gap + 1:
            runs[-1][1] = x
        else:
            runs.append([x, x])
    return [(a, b + 1) for a, b in runs]


def _snap(edge: list[float], x: int, reach: int) -> int:
    """The strongest edge within `reach` of x."""
    lo, hi = max(0, x - reach), min(len(edge), x + reach + 1)
    return max(range(lo, hi), key=edge.__getitem__)


def _edges(img: Image.Image) -> tuple[int, int] | None:
    """The case's left and right edge columns in a straightened frame: the widest
    smooth run of columns that is case-shaped, snapped to the edges beside it."""
    w, h = img.size
    rows = (0, int(h * 0.08), w, int(h * 0.55))
    tex = array("f", _texture(img).crop(rows).tobytes())
    prof = [_median(tex[x::w]) for x in range(w)]
    margin = max(4, w // 10)
    rough = _median(prof[:margin] + prof[-margin:])
    ground = _ground(img).crop(rows).tobytes()
    n = rows[3] - rows[1]
    case = [p < rough * SMOOTH or sum(ground[x::w]) / 255 / n < GROUND
            for x, p in enumerate(prof)]
    runs = [r for r in _runs(case, max(1, w // 24))
            if MIN_RATIO * h * 0.7 <= r[1] - r[0] <= MAX_RATIO * h * 1.1]
    if not runs:
        return None
    run = max(runs, key=lambda r: r[1] - r[0])
    edge = _col_sums(_grad(_gray(img), 1).crop(rows))
    reach = max(2, (run[1] - run[0]) // 8)
    return _snap(edge, run[0], reach), _snap(edge, run[1] - 1, reach)


def _best_segment(smooth: list[bool]) -> tuple[int, int]:
    """The stretch with the most smooth rows net of rough ones (a rough row costs two):
    the case, with a line of print inside it, rather than a lucky patch of carpet."""
    best, cur, start, span = 0.0, 0.0, 0, (0, len(smooth))
    for y, v in enumerate(smooth):
        if cur <= 0:
            cur, start = 0.0, y
        cur += 1.0 if v else -2.0
        if cur > best:
            best, span = cur, (start, y + 1)
    return span


def _ends(img: Image.Image, lo: int, hi: int) -> tuple[int, int]:
    """Top and bottom rows of the case between its edge columns, snapped to the
    strongest end edge nearby. Rows are judged on their smoothest fifth, so a line
    of print across the middle of the face still counts as case."""
    w, h = img.size
    pad = max(2, (hi - lo) // 6)
    c0, c1 = lo + pad, min(w, max(lo + pad + 1, hi - pad))
    rows = _rows(_texture(img))
    prof = [_percentile(r[c0:c1], 20) for r in rows]
    left, right = max(1, lo - 10), min(w - 1, hi + 10)
    rough = _median([_percentile(r[:left] + r[right:], 20) for r in rows])
    smooth = [v < max(1.0, rough * SMOOTH_ROWS) for v in _box_mean(prof, 5)]
    cw = c1 - c0
    ground = _ground(img).crop((c0, 0, c1, h)).tobytes()
    unlike = [sum(ground[y * cw: (y + 1) * cw]) / 255 / cw < GROUND for y in range(h)]
    top, bot = _best_segment([s or u for s, u in zip(smooth, unlike)])
    edge = _row_sums(_grad(_gray(img), 0).crop((c0, 0, c1, h)))
    reach = max(3, h // 50)
    return _snap(edge, top, reach), _snap(edge, bot - 1, reach)


def detect(data: bytes, turns: int = 0) -> Box | None:
    """The spine face in a spine photo turned `turns` quarter turns, or None when no
    case-shaped box is found."""
    img = open_upright(data, WORK_H)
    if img is None:
        return None
    img = frame(img, turns, 0)
    angle = _tilt(img)
    straight = img.rotate(angle, resample=Image.BILINEAR)
    w, h = straight.size
    pair = _edges(straight)
    if pair is None:
        return None
    lo, hi = pair
    top, bot = _ends(straight, lo, hi)
    box = Box(lo / w, top / h, (hi + 1) / w, (bot + 1) / h, round(angle, 2), turns % 4)
    if not MIN_RATIO <= box.ratio((w, h)) <= MAX_RATIO:
        return None
    return box


def cut(data: bytes, box: Box) -> Image.Image | None:
    """The box cut from the full-size photo, STRIP_H tall at its true proportions."""
    img = open_upright(data, STRIP_H * 3)
    if img is None:
        return None
    img = frame(img, box.turns, box.angle)
    w, h = img.size
    crop = img.crop((round(box.x0 * w), round(box.y0 * h), round(box.x1 * w),
                     round(box.y1 * h)))
    if crop.width < 2 or crop.height < 2:
        return None
    return crop.resize((max(1, round(crop.width * STRIP_H / crop.height)), STRIP_H),
                       Image.LANCZOS)


# A spine reads when its print stands off the metal at shelf size: enough of the
# face, scaled to a shelf spine's height, is crossed by sharp edges. Grey lettering
# on dark steel under a sleeve's glare is not, and the shelf shows the front edge
# instead. 6% splits the faint spines in those 72 photos from
# the rest; the few borderline ones land on /review, where a tap overrides it.
READS_EDGES = 0.06
SHELF_H = 172


def reads(strip: Image.Image) -> bool:
    """Whether the spine's print is legible enough at shelf size to stand in for a title."""
    small = strip.resize((max(3, round(strip.width * SHELF_H / strip.height)), SHELF_H))
    g = small.convert("L")
    side = max(1, g.width // 6)
    w, h = g.width - 2 * side, g.height - 8
    if w < 1 or h < 1:
        return False
    px = g.crop((side, 4, side + w, 4 + h)).tobytes()
    across = sum(abs(px[i + 1] - px[i]) > 30
                 for y in range(h) for i in range(y * w, (y + 1) * w - 1))
    down = sum(abs(px[i + w] - px[i]) > 30 for i in range((h - 1) * w))
    total = h * (w - 1) + (h - 1) * w
    return total > 0 and (across + down) / total >= READS_EDGES


def strip_jpeg(strip: Image.Image) -> bytes:
    out = io.BytesIO()
    strip.save(out, "JPEG", quality=86, optimize=True)
    return out.getvalue()

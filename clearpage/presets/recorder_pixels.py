"""Pixel-level recorder profiles. Each mask contains only stamp strokes.

Check evidence across the whole stamp before touching the source. A match
never authorizes cleanup outside that layout or on another page.
"""
from functools import lru_cache

import cv2 as cv
import numpy as np

from clearpage.paths import RESOURCE_ROOT


@lru_cache(maxsize=24)
def mask(name):
    with np.load(RESOURCE_ROOT / 'assets/recorder-stamps.npz', allow_pickle=False) as data:
        return np.unpackbits(data[name], axis=1).astype(bool)


def expand(a, side):
    return cv.dilate(a.astype('uint8'), np.ones((side, side), 'uint8')) != 0


# Coordinates are native scan pixels. The legal and letter variants have
# different dot screens, even when the text looks identical at page scale.
SCREENS = {
    (1700, 2200): ('essex2200', 0, 0),
    (1700, 2800): ('essex2800', 0, 0),
    (2550, 3300): ('essex3300', 267, 676),
    (2030, 2643): ('essex2030x2643', 213, 541),
    (2026, 3371): ('essex2026x3371', 212, 691),
    (2025, 2643): ('essex2025x2643', 212, 541),
    (2025, 2644): ('essex2025x2644', 212, 542),
    (2025, 3369): ('essex2025x3369', 212, 690),
    (1728, 2200): ('essex1728x2200', 181, 451),
}


def screened(gray, layout):
    name, left, top = layout
    y, x = np.nonzero(mask(name))
    y, x = y + top, x + left
    ink = gray == 0
    if y.max() >= len(gray)-3 or x.max() >= gray.shape[1]-3:
        return None
    # A dark photograph can hit all the probes. Require contrast too.
    hits = ink[y, x].astype('float32')
    contrast = hits - ink[y+2, x+3].astype('float32')
    if hits.mean() < .85 or np.median([v.mean() for v in np.array_split(contrast, 8)]) < .32:
        return None
    # Estimate only covered samples. Keep opposite strokes through a dot,
    # including single-pixel rules, and combine nearby unobscured evidence.
    paper = ink.copy()
    paper[y, x] = False
    covered = np.zeros_like(ink)
    covered[y, x] = True
    votes = np.zeros(len(x))
    weight = np.zeros(len(x))
    bridge = np.zeros(len(x), bool)
    for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
        ends = []
        for sign in (1, -1):
            step = 1 + covered[y+sign*dy, x+sign*dx].astype(int)
            px, py = x+sign*dx*step, y+sign*dy*step
            ends.append(paper[py, px])
            w = 1 / (step * (dx*dx + dy*dy)**.75)
            votes += ends[-1] * w
            weight += (~covered[py, px]) * w
        bridge |= ends[0] & ends[1]
    remove = ~bridge & (votes < .5 * weight)
    out = gray.copy()
    out[y[remove], x[remove]] = 255
    return out


def outlined(gray, layouts):
    ink = gray == 0
    best = 0
    chosen = None
    for name in layouts:
        ref = mask(name)
        y, x = np.nonzero(ref)
        if y.max() >= len(gray) or x.max() >= gray.shape[1]-6:
            continue
        scores = ink[y, x].astype(float) - ink[y, x+6]
        bands = [b.mean() for b in np.array_split(scores, 8)]
        if np.count_nonzero(np.array(bands) > .18) >= 5 and scores.mean() > max(best, .32):
            best, chosen = scores.mean(), ref
    if chosen is None:
        return None
    h, w = np.minimum(gray.shape, chosen.shape)
    ref = chosen[:h, :w]
    scope = expand(ref, 3)
    # Outlines stop at the printed ink. Preserve connected characters,
    # punctuation and pen strokes that extend beyond the template.
    _, labels, stats, _ = cv.connectedComponentsWithStats(ink[:h, :w].astype('uint8'))
    sizes = stats[:, 4]
    overlap = np.bincount(labels[scope], minlength=len(sizes))
    exact = np.bincount(labels[ref], minlength=len(sizes))
    eligible = (overlap >= .97*sizes) & (exact >= .75*sizes) & (sizes >= 5)
    eligible[0] = False
    out = gray.copy()
    remove = eligible[labels]
    # A long arc may just touch a comma or underline. Clear only its
    # corroborated samples away from that contact, leaving the rest intact.
    detached = ref & ink[:h, :w] & ~expand(ink[:h, :w] & ~scope, 7)
    remove |= detached & (sizes[labels] >= 28)
    out[:h, :w][remove] = 255
    return out


def grayson(gray):
    # This tiled security background has two disjoint tone ranges. Refuse
    # continuous-tone scans, including photographs and interpolated copies.
    if np.any((gray > 55) & (gray < 120)):
        return None
    letters = (gray >= 120) & (gray < 182)
    if not .023 < letters.mean() < .095 or (gray < 55).mean() > .55:
        return None
    for band in np.array_split(letters, 4):
        if band.mean() < .012 or (band[:, 415:] & band[:, :-415]).sum() < .48 * band[:, 415:].sum():
            return None
    return np.where(gray < 80, np.uint8(0), np.uint8(255))


def horizontal(gray):
    ref = mask('horizontal')[:, :gray.shape[1]]
    for block, region in zip(np.array_split(ref, 4, axis=1), np.array_split(gray, 4, axis=1)):
        sample = region[block]
        if np.mean((sample > 180) & (sample < 225)) < .55:
            return None
    out = gray.copy()
    scope = expand(ref, 5)
    out[scope & (gray >= 165) & ~expand(gray < 140, 3)] = 255
    overlap = ref & (gray > 60) & (gray < 230)
    out[overlap] = np.maximum(out[overlap], np.minimum(gray[overlap].astype(float)*1.25, 255))
    return out


def rensselaer(gray):
    # The two repeated, rising imprints are screened or JPEG resampled.
    # The slope varies with the page aspect ratio. Require isolated gray
    # letter strokes spanning both halves of the page in the same band.
    h, w = gray.shape
    score = cv.GaussianBlur(((gray > 99) & (gray < 227)).astype('float32'), (0, 0), 1.15)
    _, labels, stats, _ = cv.connectedComponentsWithStats(np.uint8(score > .52))
    keep = stats[:, 4] > (35 if w < 1000 else 72)
    keep[0] = False
    core = keep[labels]
    y, x = np.nonzero(core)
    if not .012 < len(x)/gray.size < .055:
        return None
    across = y/h + x/w
    if np.mean(np.abs(across - 1) < .106) < .75:
        return None
    outside = np.abs(across - 1) > .11
    core[y[outside], x[outside]] = False
    if min(part.mean() for part in np.array_split(core, 6, axis=1)) < .007:
        return None
    # Recover the cut-off part of each stroke from its repeated occurrence.
    half = (int(.45*h), int(.45*w))
    patch = core[:half[0], -half[1]:].astype('uint8')
    score, (left, top) = cv.minMaxLoc(cv.matchTemplate(
        core[h//2:, :int(.56*w)].astype('uint8'), patch, cv.TM_CCORR_NORMED))[1::2]
    if score < .49:
        return None
    dy, dx = h//2 + top, w-half[1]-left
    fused = core.copy()
    fused[dy:, :-dx] |= core[:-dy, dx:]
    fused[:-dy, dx:] |= core[dy:, :-dx]
    filled = cv.morphologyEx(fused.astype('uint8'), cv.MORPH_CLOSE,
                            cv.getStructuringElement(cv.MORPH_ELLIPSE, (7, 7)))
    scope = expand(filled, 9)
    field = cv.GaussianBlur(filled.astype('float32'), (0, 0), .8)
    weight = np.clip((field[scope]-.045)*1.3, 0, 1)
    v = gray[scope].astype('float32')
    recovered = np.interp(v, [0, 40, 75, 100, 120, 146, 170, 255],
                          [0, 58, 109, 159, 207, 249, 255, 255])
    out = gray.copy()
    out[scope] = np.rint(v + (recovered-v)*weight)
    dark = (gray < 80) | ((gray < 100) & (cv.boxFilter(
        np.uint8(gray < 113), cv.CV_16U, (3, 3), normalize=False) >= 4))
    out[scope & ~expand(dark, 5)] = 255
    return out


def bergen(gray):
    if not np.all((gray == 0) | (gray == 255)):
        return None
    ink = gray == 0
    _, labels, stats, _ = cv.connectedComponentsWithStats(ink.astype('uint8'))
    tiny = (stats[:, 2] <= 2) & (stats[:, 3] <= 2) & (stats[:, 4] <= 3)
    y, x = np.nonzero(tiny[labels])
    slope, offset, width = (.831, 604, 148) if len(gray) == 3312 else (1.376, 450, 202)
    valid = np.abs(y - slope*x - offset) < width
    if not 1550 < valid.sum() < 3100 or valid.mean() < .45:
        return None
    if min(np.histogram(y[valid], bins=6)[0]) < 35:
        return None
    out = gray.copy()
    seeds = np.zeros_like(ink)
    seeds[y[valid], x[valid]] = True
    out[seeds] = 255
    # Reverse dots leave pinholes inside heavy black strokes. Only fill
    # tiny enclosed holes within the detected diagonal, near other dots.
    _, holes, stats, _ = cv.connectedComponentsWithStats((~ink).astype('uint8'), connectivity=4)
    tiny = (stats[:, 2] <= 2) & (stats[:, 3] <= 2) & (stats[:, 4] <= 3)
    hy, hx = np.nonzero(tiny[holes])
    inside = np.abs(hy - slope*hx - offset) < width
    pins = np.zeros_like(ink)
    pins[hy[inside], hx[inside]] = True
    clustered = cv.boxFilter(pins.astype('uint8'), cv.CV_16U, (29, 29), normalize=False) >= 5
    out[pins & (expand(seeds, 65) | clustered)] = 0
    return out

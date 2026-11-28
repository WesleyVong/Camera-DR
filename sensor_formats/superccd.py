"""Fujifilm SuperCCD (.raf from the S2 Pro / S3 Pro / IS Pro era and similar compacts).

The photosites sit on a grid rotated 45 degrees. LibRaw stores them as rows of the
rotated grid and only maps them onto an upright image when it renders (dcraw's
fuji_width layout followed by fuji_rotate). For these files LibRaw's "visible" area is
sized for that rendered image, not for the stored rows, so raw_image_visible cuts off
part of the sensor (on the IS Pro, the right sixth of every row).

In the stored rows (fuji_layout 0) each raw row is one row of photosites of the final
image and each raw column half a photosite across, with odd columns offset by half a row.
So the stored array is already upright, only stretched 2:1 horizontally; patch geometry,
per-colour planes and noise statistics can be measured on it directly. This module
returns that full stored area with LibRaw's colour pattern, and reports the sensor size
as the equivalent square-pixel image (width / sqrt 2 by height * sqrt 2, the same
photosite count) so the photographic-DR circle of confusion is scaled correctly.

Only fuji_layout 0 is handled (verified on the IS Pro). The other layout stores two raw
rows per image row; it raises a clear error until a sample is available to verify it.
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

import numpy as np
import rawpy

from .base import AnalysisError, RawFrame, Saturation, apply_flip, soft_clip


def _layout(s) -> int | None:
    """0 or 1 for a SuperCCD file, None for an ordinary sensor. dcraw/LibRaw size the
    rendered SuperCCD image as width = rows + fuji_width (layout 0) or rows / 2 +
    fuji_width (layout 1), with height = width - 1."""
    w, h, cw, ch = s.width, s.height, s.crop_width, s.crop_height
    if not (cw and ch) or h != w - 1:
        return None
    if w == ch + cw // 2:
        return 0
    if w == ch // 2 + cw:
        return 1
    return None


@lru_cache(maxsize=None)
def _file_layout(path: str) -> int | None:
    with rawpy.imread(path) as r:
        return _layout(r.sizes)


def handles(path: Path) -> bool:
    """True only for SuperCCD files; other .raf files (Bayer, X-Trans) go through LibRaw."""
    return _file_layout(str(path)) is not None


def load_raw(meta) -> RawFrame:
    """The full stored photosite area (crop margins from LibRaw), its colour pattern and
    LibRaw's black and white levels."""
    with rawpy.imread(str(meta.path)) as r:
        s = r.sizes
        if _layout(s) != 0:
            raise AnalysisError(f"{meta.path.name}: SuperCCD raw layout 1 is not supported "
                                "yet (no sample to verify the pixel arrangement)")
        top, left, h, w = s.crop_top_margin, s.crop_left_margin, s.crop_height, s.crop_width
        flip = int(s.flip or 0)
        # always copy: raw_image is a view into LibRaw's buffer, freed on close
        raw = np.array(apply_flip(r.raw_image[top:top + h, left:left + w], flip),
                       order="C", copy=True)
        n = np.array(r.raw_pattern).shape[0]
        colors_map = r.raw_colors[top:top + h, left:left + w]
        pattern = np.array(apply_flip(colors_map, flip)[:n, :n])
        colors, seen = [], {}
        for ch in r.color_desc.decode():
            seen[ch] = seen.get(ch, 0) + 1
            colors.append(ch if seen[ch] == 1 else f"{ch}{seen[ch]}")
        black = np.array(r.black_level_per_channel, dtype=float)
        # equivalent square-pixel image: same photosite count, upright aspect
        px = (round(w / math.sqrt(2)), round(h * math.sqrt(2)))
        if flip & 4:
            px = px[::-1]
        return RawFrame(meta, raw, pattern, colors, black, int(r.white_level), px, flip)


def saturation(metas, hi: RawFrame) -> Saturation | None:
    """Soft clipping below the white level, else None (generic detection). At its lowest
    ISO the IS Pro's photosites fill before the ADC does: the data spread over about
    14940-15030 DN instead of reaching the 15872 white level, which the plateau test
    can't see."""
    if len(metas) < 2:
        return None
    soft = soft_clip(hi, load_raw(metas[-2]))
    white = hi.white - hi.black
    if soft is None or not (np.nanmin(soft[0]) < 0.98 * np.min(white)):
        return None
    level = np.where(np.isnan(soft[0]), white, soft[0])
    # a colour that clips lower caps all colours' rejection threshold
    reject = np.full_like(level, np.nanmin(soft[1]))
    max_dn = float(max(np.max(p) - hi.black[ci] for _, ci, *_, p in hi.planes()))
    return Saturation(level, reject, "observed soft clipping (below the white level)", max_dn)

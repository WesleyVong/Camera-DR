"""Types shared by dr_analysis.py and the sensor-format modules."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import rawpy


class AnalysisError(RuntimeError):
    """Raised for any condition that should stop the analysis with a clear message."""


@dataclass
class RawFrame:
    meta: object                    # dr_analysis.FrameMeta
    raw: np.ndarray                 # visible raw data (uint16): H x W, or H x W x layers
    pattern: np.ndarray             # n x n CFA pattern of color indices (1 x 1 if no CFA)
    colors: list[str]               # name per color index ('R', 'G', 'B', 'G2', 'layer1'...)
    black: np.ndarray               # black level per color index
    white: int                      # metadata white level
    sensor_px: tuple[int, int]      # (width, height) of the active image in pixels
    flip: int = 0                   # LibRaw orientation code applied on load (0 = none)
    black_note: str = ""            # where `black` came from, if not LibRaw's metadata

    @property
    def layered(self) -> bool:
        """Stacked-photodiode sensor (Foveon): raw is H x W x layers, no CFA."""
        return self.raw.ndim == 3

    @property
    def n(self) -> int:
        return self.pattern.shape[0]

    def planes(self):
        """Every single-color plane as (key, color index, row offset, col offset, step,
        plane): one per CFA position for a mosaic, one per layer for a layered sensor.
        A plane pixel (y, x) sits at full-resolution (offset + step * index)."""
        if self.layered:
            for c in range(self.raw.shape[2]):
                yield (c,), c, 0, 0, 1, self.raw[:, :, c]
        else:
            n = self.n
            for i in range(n):
                for j in range(n):
                    yield (i, j), int(self.pattern[i, j]), i, j, n, self.raw[i::n, j::n]


@dataclass
class Saturation:
    """Clipping point per color index, in DN above black (black may differ per frame)."""
    level: np.ndarray       # clip level: the saturation used for EDR/PDR
    reject: np.ndarray      # pixels at or above this count as clipped
    source: str             # how it was found (shown in the plot and CSV)
    max_dn: float           # brightest value seen in the most exposed frame, DN above black
    # clipping plateau of each color on its own, DN above black (nan: that color has none).
    # Used only for cameras that scale some colors in the raw file (see channel_scaling).
    channel_clip: dict[str, float] = field(default_factory=dict)

    @property
    def dn(self) -> float:
        return float(np.min(self.level))


def apply_flip(a: np.ndarray, flip: int) -> np.ndarray:
    """Rotate/mirror an array into display orientation using LibRaw's `flip` code
    (bit 0: mirror columns, bit 1: mirror rows, bit 2: swap axes; 3 = 180 deg,
    5 = 90 deg CCW, 6 = 90 deg CW), exactly as LibRaw does when it renders an image."""
    if flip & 2:
        a = a[::-1, :]
    if flip & 1:
        a = a[:, ::-1]
    if flip & 4:
        a = a.swapaxes(0, 1)            # rows <-> columns; keeps a trailing layer axis
    return a


def load_libraw(meta) -> RawFrame:
    """The visible raw data as LibRaw describes it, rotated into the orientation the camera
    recorded: used for every file without a format module, and by modules that correct only
    part of LibRaw's data. Rotating only re-indexes pixels, so the noise statistics are
    untouched; the CFA pattern is taken from LibRaw's per-pixel color map after the same
    rotation."""
    with rawpy.imread(str(meta.path)) as r:
        flip = int(r.sizes.flip or 0)
        # always copy: raw_image_visible is a view into LibRaw's buffer, freed on close
        raw = np.array(apply_flip(r.raw_image_visible, flip), order="C", copy=True)
        if raw.ndim != 2:
            raise AnalysisError(f"{meta.path.name}: raw data has {raw.shape[2]} values per "
                                "pixel; this format needs a module in sensor_formats/.")
        pattern = r.raw_pattern
        if pattern is None:                      # monochrome / linear sensors
            pattern = np.zeros((1, 1), dtype=int)
            desc = "L"
        else:
            pattern = _visible_pattern(r, flip)
            desc = r.color_desc.decode()
        # Name color indices; duplicates (e.g. second G in RGBG) become 'G2'
        colors, seen = [], {}
        for ch in desc:
            seen[ch] = seen.get(ch, 0) + 1
            colors.append(ch if seen[ch] == 1 else f"{ch}{seen[ch]}")
        black = np.array(r.black_level_per_channel, dtype=float)
        s = r.sizes
        w = s.crop_width or s.width
        h = s.crop_height or s.height
        if flip & 4:
            w, h = h, w
        return RawFrame(meta, raw, pattern, colors, black, int(r.white_level), (w, h), flip)


def _visible_pattern(r: rawpy.RawPy, flip: int) -> np.ndarray:
    """The n x n CFA tile at the origin of the visible area after apply_flip, i.e.
    apply_flip(r.raw_colors_visible, flip)[:n, :n], without building LibRaw's color map of
    every pixel (60 MP on an a7R V). That map is raw_pattern repeated from the raw origin,
    so only the row and column indices need flipping; broadcast_to keeps them 1-D."""
    pattern = np.asarray(r.raw_pattern)
    n = pattern.shape[0]
    s = r.sizes
    rows = np.broadcast_to(((np.arange(s.height) + s.top_margin) % n)[:, None],
                           (s.height, s.width))
    cols = np.broadcast_to(((np.arange(s.width) + s.left_margin) % n)[None, :],
                           (s.height, s.width))
    return pattern[apply_flip(rows, flip)[:n, :n], apply_flip(cols, flip)[:n, :n]]


def soft_clip(hi: RawFrame, lo: RawFrame):
    """Clipping that spreads over a range of values instead of one plateau (Foveon, some
    CCDs at their lowest ISO). Found by comparing the most exposed frame `hi` with the next
    one `lo`: unclipped areas scale with the exposure ratio K, clipped ones don't. Uses
    4x4-pixel block means of each single-color plane so noise and sub-pixel movement don't
    matter. Returns (level, reject) per color index in DN above black (nan for a color that doesn't clip), or None if nothing clips."""
    nc = len(hi.colors)
    level, reject = np.full(nc, np.nan), np.full(nc, np.nan)
    for (_, ci, _, _, _, pa), (_, _, _, _, _, pb) in zip(hi.planes(), lo.planes()):
        if pa.shape != pb.shape:
            return None
        h, w = pa.shape[0] // 4 * 4, pa.shape[1] // 4 * 4
        A = (pa[:h, :w].astype(np.float32) - hi.black[ci]).reshape(h // 4, 4, w // 4, 4)
        B = (pb[:h, :w].astype(np.float32) - lo.black[ci]).reshape(h // 4, 4, w // 4, 4)
        Ab, Bb = A.mean(axis=(1, 3)), B.mean(axis=(1, 3))
        top = float(np.percentile(Ab, 99.9))
        mid = (Ab > 0.02 * top) & (Ab < 0.4 * top) & (Bb > 0)
        if top <= 0 or mid.sum() < 100:
            continue
        K = float(np.median(Ab[mid] / Bb[mid]))
        if not K > 1.2:                       # frames must differ in exposure
            continue
        clipped = (K * Bb > 1.3 * Ab) & (Ab > 0.5 * top)
        if clipped.sum() < max(50, 1e-3 * Ab.size):
            continue
        level[ci] = float(np.median(Ab[clipped]))
        reject[ci] = float(np.percentile(A.transpose(0, 2, 1, 3)[clipped], 0.5))
    return None if np.isnan(level).all() else (level, reject)

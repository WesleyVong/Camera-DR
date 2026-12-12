"""Types shared by dr_analysis.py and the sensor-format modules."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np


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

"""Types shared by dr_analysis.py and the sensor-format modules."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


class AnalysisError(RuntimeError):
    """Raised for any condition that should stop the analysis with a clear message."""


@dataclass
class RawFrame:
    meta: object                    # dr_analysis.FrameMeta
    raw: np.ndarray                 # visible raw data (uint16): H x W, or H x W x layers
    pattern: np.ndarray             # n x n CFA pattern of colour indices (1 x 1 if no CFA)
    colors: list[str]               # name per colour index ('R', 'G', 'B', 'G2', 'layer1'...)
    black: np.ndarray               # black level per colour index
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
        """Every single-colour plane as (key, colour index, row offset, col offset, step,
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
    """Clipping point per colour index, in DN above black (black may differ per frame)."""
    level: np.ndarray       # clip level: the saturation used for EDR/PDR
    reject: np.ndarray      # pixels at or above this count as clipped
    source: str             # how it was found (shown in the plot and CSV)
    max_dn: float           # brightest value seen in the most exposed frame, DN above black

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

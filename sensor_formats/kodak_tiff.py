"""Kodak DCS raw files stored as TIFF (.tif): the DCS 520/620 generation (verified on the
DCS 620; the Canon EOS D2000C is the same camera with a Canon badge).

These cameras write their raw files as TIFFs: a small RGB preview in the main IFD and the
CFA data (12-bit lossless JPEG, linearized through the TIFF's GrayResponseCurve) in a
SubIFD. LibRaw decodes the data correctly but takes the black level from a fixed per-model
table (177 DN for the DCS620C). The data are not black-subtracted, and their real black is
lower and moves from frame to frame: 94-102 DN on the DCS 620 sample, jumping by about 8 DN
between consecutive frames at ISO 640-800.

The camera records the black of every frame in its Kodak maker IFD (TIFF tag 0x8290): tag
0x03EF (LibRaw's BlackLevelTop) and 0x03F0 (BlackLevelBottom). LibRaw uses them only for
the EOS D2000C. This module uses the top value. In underexposed frames it lies 1-2 DN below
the darkest image areas, and in the most exposed frames it rises by at most 2 DN. The bottom
value picks up light: it reaches 257 DN in the DCS 620's brightest frames. There are no
masked pixels to measure instead, because the 4-pixel border around LibRaw's crop is image.

Kodak's .DCR files carry the same tags, but their data are already black-subtracted (the
DCS 720x, DCS Pro Back 645M and Pro SLR/n samples), so they go through LibRaw. A TIFF whose
darkest pixels lie far below the recorded black is refused for the same reason.
"""

from __future__ import annotations

import struct
from functools import lru_cache
from pathlib import Path

import numpy as np

from .base import AnalysisError, RawFrame, load_libraw

_KODAK_IFD = 0x8290     # TIFF tag: offset of the Kodak maker IFD
_BLACK_TOP = 0x03EF     # Kodak IFD tag: black level of this frame (LibRaw's BlackLevelTop)


def _entries(f, order: str, offset: int):
    """(tag, type, count, 4-byte value field) of every entry of the IFD at `offset`."""
    f.seek(offset)
    n, = struct.unpack(order + "H", f.read(2))
    data = f.read(12 * n)
    return [struct.unpack_from(order + "HHI4s", data, 12 * i) for i in range(n)]


@lru_cache(maxsize=None)
def _black_top(path: str) -> int | None:
    """Tag 0x03EF of the file's Kodak maker IFD, or None if it has none."""
    try:
        with open(path, "rb") as f:
            order = {b"II": "<", b"MM": ">"}.get(f.read(2))
            if order is None:
                return None
            f.seek(4)
            ifd0, = struct.unpack(order + "I", f.read(4))
            kodak = [v for tag, _, _, v in _entries(f, order, ifd0) if tag == _KODAK_IFD]
            if not kodak:
                return None
            for tag, typ, count, v in _entries(f, order, struct.unpack(order + "I", kodak[0])[0]):
                if tag == _BLACK_TOP and typ == 3 and count == 1:  # one SHORT, left-justified
                    return struct.unpack(order + "H", v[:2])[0]
    except (OSError, struct.error):
        pass
    return None


def handles(path: Path) -> bool:
    """True for Kodak raw TIFFs; other raw TIFFs go through LibRaw."""
    return _black_top(str(path)) is not None


def load_raw(meta) -> RawFrame:
    """LibRaw's data, with the black level the camera recorded for this frame."""
    frame = load_libraw(meta)
    black = _black_top(str(meta.path))
    floor = float(np.percentile(frame.raw[::3, ::3], 0.1))
    if floor < 0.5 * black:
        raise AnalysisError(
            f"{meta.path.name}: the darkest pixels ({floor:.0f} DN) lie far below the black "
            f"level the camera recorded ({black} DN), so this camera's data appear to be "
            "black-subtracted already. sensor_formats/kodak_tiff.py has only been verified "
            "on the DCS 620, whose data are not.")
    frame.black = np.full(len(frame.colors), float(black))
    frame.black_note = "sensor by the camera itself (Kodak maker note, BlackLevelTop)"
    return frame

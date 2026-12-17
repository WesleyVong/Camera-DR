"""Sigma X3F (Foveon) support.

Foveon sensors stack three photodiode layers at every pixel, so LibRaw returns the raw
data as H x W x 3 with no CFA. LibRaw's black and white levels for these files are fixed
per-model constants, but the camera adds a black offset that changes from shot to shot.
Like Sigma's converter (and the Kalpanika x3f tools, which this follows), the black level
is measured in every frame on the dark-shielded areas the camera declares in the file's
CAMF calibration block, and the clipping level is read from the same block.

CAMF decoding is a port of x3f_io.c / x3f_meta.c / x3f_process.c from
https://github.com/Kalpanika/x3f (BSD license, Roland and Erik Karlsson).
"""

from __future__ import annotations

import struct
from functools import lru_cache
from pathlib import Path

import numpy as np
import rawpy

from .base import AnalysisError, RawFrame, Saturation, apply_flip, soft_clip

EXTENSIONS = {".x3f"}

_CAMF_HEADER_SIZE = 28
# CAMF matrix element type -> struct format code
_MATRIX_TYPES = {0: "h", 1: "I", 2: "I", 3: "f", 5: "B", 6: "H"}


# --------------------------------------------------------------------------- CAMF

def _u32(b: bytes, off: int) -> int:
    return struct.unpack_from("<I", b, off)[0]


def _find_camf(data: bytes) -> tuple[int, int] | None:
    """(offset, size) of the CAMF section, from the directory at the end of the file."""
    if data[:4] != b"FOVb":
        raise AnalysisError("not an X3F file")
    d = _u32(data, len(data) - 4)
    if data[d:d + 4] != b"SECd":
        raise AnalysisError("X3F directory not found")
    for k in range(_u32(data, d + 8)):
        off, size = _u32(data, d + 12 + 12 * k), _u32(data, d + 16 + 12 * k)
        if data[off:off + 4] == b"SECc":
            return off, size
    return None


def _decode_type2(body: bytes, key: int) -> bytes:
    """Byte-wise XOR obfuscation (SD9 - SD15, DP1/DP2)."""
    out = bytearray(len(body))
    for i, old in enumerate(body):
        key = ((key * 1597 + 51749) & 0xFFFFFFFF) % 244944     # uint32 arithmetic
        tmp = (key * 301593171) >> 24
        out[i] = old ^ (((((key << 8) - tmp) >> 1) + tmp) >> 17) & 0xFF
    return bytes(out)


class _Bits:
    """MSB-first bit reader."""

    def __init__(self, buf: bytes, pos: int):
        self.buf, self.byte, self.bit = buf, pos, 0

    def get(self) -> int:
        b = (self.buf[self.byte] >> (7 - self.bit)) & 1
        self.bit += 1
        if self.bit == 8:
            self.bit, self.byte = 0, self.byte + 1
        return b


def _huffman_setup(body: bytes):
    """Huffman table at the start of a type 4/5 body -> ({(length, code): value}, start)."""
    codes, p = {}, 0
    while body[p] != 0:
        length, code = body[p], body[p + 1]
        if length:
            codes[(length, (code >> (8 - length)) & 0xFF)] = p // 2
        p += 2
    return codes, 32


def _true_diff(bits: _Bits, codes: dict) -> int:
    length, code = 0, 0
    while (length, code) not in codes:
        code = (code << 1) | bits.get()
        length += 1
        if length > 32:
            raise AnalysisError("corrupt CAMF Huffman data")
    n = codes[(length, code)]
    if n == 0:
        return 0
    first = bits.get()
    diff = first
    for _ in range(1, n):
        diff = (diff << 1) | bits.get()
    return diff - ((1 << n) - 1) if first == 0 else diff


def _decode_type4(body: bytes, size: int, bias: int, block_size: int, blocks: int) -> bytes:
    """Huffman-coded 12-bit predictor stream (TRUE engine: Merrill)."""
    codes, start = _huffman_setup(body)
    bits = _Bits(body, start)
    out = bytearray(size)
    row_start = [[bias, bias], [bias, bias]]
    o, odd = 0, False
    for row in range(blocks):
        acc = [0, 0]
        for col in range(block_size):
            value = (row_start[row & 1][col & 1] if col < 2 else acc[col & 1]) + \
                _true_diff(bits, codes)
            acc[col & 1] = value
            if col < 2:
                row_start[row & 1][col & 1] = value
            if not odd:
                out[o] = (value >> 4) & 0xFF
                o += 1
                if o >= size:
                    return bytes(out)
                out[o] = (value << 4) & 0xF0
            else:
                out[o] |= (value >> 8) & 0x0F
                o += 1
                if o >= size:
                    return bytes(out)
                out[o] = value & 0xFF
                o += 1
                if o >= size:
                    return bytes(out)
            odd = not odd
    return bytes(out)


def _decode_type5(body: bytes, size: int, bias: int) -> bytes:
    """Huffman-coded byte predictor stream (Quattro)."""
    codes, start = _huffman_setup(body)
    bits = _Bits(body, start)
    out, acc = bytearray(size), bias
    for i in range(size):
        acc += _true_diff(bits, codes)
        out[i] = acc & 0xFF
    return bytes(out)


def _parse_entries(dec: bytes) -> dict:
    """CAMF entries -> {name: value}: matrices as numpy arrays, property lists as dicts,
    text as str."""
    out, p = {}, 0
    while p + 20 <= len(dec):
        ident = dec[p:p + 4]
        if ident not in (b"CMbM", b"CMbP", b"CMbT"):
            break
        size, name_off, value_off = (_u32(dec, p + 8), _u32(dec, p + 12),
                                     _u32(dec, p + 16))
        e = dec[p:p + size]
        name = e[name_off:e.index(b"\0", name_off)].decode("latin-1")
        v = value_off
        if ident == b"CMbM":
            mtype, dim, data_off = _u32(e, v), _u32(e, v + 4), _u32(e, v + 8)
            shape = [_u32(e, v + 12 + 12 * i) for i in range(dim)]
            if mtype in _MATRIX_TYPES:
                fmt = _MATRIX_TYPES[mtype]
                n = int(np.prod(shape)) if shape else 1
                vals = struct.unpack_from(f"<{n}{fmt}", e, data_off)
                out[name] = np.array(vals).reshape(shape) if shape else np.array(vals)
        elif ident == b"CMbP":
            num, off = _u32(e, v), _u32(e, v + 4)
            props = {}
            for i in range(num):
                no, vo = off + _u32(e, v + 8 + 8 * i), off + _u32(e, v + 12 + 8 * i)
                props[e[no:e.index(b"\0", no)].decode("latin-1")] = \
                    e[vo:e.index(b"\0", vo)].decode("latin-1")
            out[name] = props
        else:
            n = _u32(e, v)
            out[name] = e[v + 4:v + 4 + n].split(b"\0")[0].decode("latin-1")
        p += size
    return out


@lru_cache(maxsize=8)
def read_camf(path: str) -> dict:
    """Decoded CAMF calibration entries of an X3F file."""
    data = Path(path).read_bytes()
    sec = _find_camf(data)
    if sec is None:
        raise AnalysisError(f"{Path(path).name}: no CAMF calibration block")
    off, size = sec
    ctype, v0, v1, v2, v3 = struct.unpack_from("<5I", data, off + 8)
    body = data[off + _CAMF_HEADER_SIZE:off + size]
    if ctype == 2:
        dec = _decode_type2(body, v3)
    elif ctype == 4:
        dec = _decode_type4(body, v0, v1, v2, v3)
    elif ctype == 5:
        dec = _decode_type5(body, v0, v1)
    else:
        raise AnalysisError(f"{Path(path).name}: unknown CAMF type {ctype}")
    return _parse_entries(dec)


# --------------------------------------------------------------------------- levels

def _true_engine(camf: dict) -> bool:
    return (("WhiteBalanceColorCorrections" in camf
             or "DP1_WhiteBalanceColorCorrections" in camf)
            and ("WhiteBalanceGains" in camf or "DP1_WhiteBalanceGains" in camf))


def max_raw(camf: dict) -> np.ndarray:
    """Raw clipping level per layer (raw values, black not subtracted)."""
    if "ImageDepth" in camf:                                  # Merrill, Quattro
        return np.full(3, float((1 << int(np.ravel(camf["ImageDepth"])[0])) - 1))
    key = "RawSaturationLevel" if _true_engine(camf) else "SaturationLevel"
    if key not in camf:
        raise AnalysisError(f"CAMF has no {key}")
    return np.asarray(camf[key], float).ravel()[:3]


def dark_shield_areas(camf: dict, shape: tuple[int, int]) -> list[tuple[slice, slice]]:
    """Dark-shielded (masked) areas as (row slice, column slice) in the full raw image:
    the DarkShieldTop/Bottom rectangles and the DarkShieldColRange column ranges, given
    in KeepImageArea coordinates and rescaled to the raw image."""
    if "KeepImageArea" not in camf:
        raise AnalysisError("CAMF has no KeepImageArea")
    k0, k1, k2, k3 = (int(x) for x in np.ravel(camf["KeepImageArea"])[:4])
    rows, cols = shape
    kc, kr = k2 - k0 + 1, k3 - k1 + 1

    def to_image(r):
        x0, y0, x1, y1 = r
        if x0 > k2 or y0 > k3 or x1 < k0 or y1 < k1:
            return None
        x0, y0, x1, y1 = max(x0, k0) - k0, max(y0, k1) - k1, min(x1, k2) - k0, min(y1, k3) - k1
        x0, x1 = x0 * cols // kc, x1 * cols // kc
        y0, y1 = y0 * rows // kr, y1 * rows // kr
        if x0 > x1 or y0 > y1 or x1 >= cols or y1 >= rows:
            return None
        return slice(y0, y1 + 1), slice(x0, x1 + 1)

    rects = []
    model = str(camf.get("CAMMODEL", ""))
    for name in ("DarkShieldTop", "DarkShieldBottom"):
        # DP2 and sd Quattro H firmware declare DarkShieldBottom wrongly
        if name == "DarkShieldBottom" and (model == "SIGMA DP2"
                                           or np.ravel(camf.get("CAMERAID", [0]))[0] == 41):
            continue
        if name in camf:
            rects.append([int(x) for x in np.ravel(camf[name])[:4]])
    if "DarkShieldColRange" in camf:
        c = [int(x) for x in np.ravel(camf["DarkShieldColRange"])[:4]]
        rects += [[c[0], 0, c[1], 2 ** 32 - 1], [c[2], 0, c[3], 2 ** 32 - 1]]
    areas = [a for a in (to_image(r) for r in rects) if a is not None]
    if not areas:
        raise AnalysisError("CAMF declares no usable dark-shield area")
    return areas


# --------------------------------------------------------------------------- handler

def make_model(path: Path) -> tuple[str, str]:
    """Make and model from the property list (PROP section), the only place the SD9 records
    them."""
    data = Path(path).read_bytes()
    found = {}
    directory = _u32(data, len(data) - 4)
    for k in range(_u32(data, directory + 8)):
        entry = directory + 12 + 12 * k
        if data[entry + 8:entry + 12] != b"PROP":
            continue
        # header (24 bytes), then per property the offsets of its name and value, in
        # characters, into the UTF-16 text that follows them
        prop = _u32(data, entry)
        count = _u32(data, prop + 8)
        text = data[prop + 24 + 8 * count:prop + _u32(data, entry + 4)].decode("utf-16-le", "replace")
        for i in range(count):
            name, value = (text[_u32(data, prop + 24 + 8 * i + j):].split("\0")[0] for j in (0, 4))
            found[name] = value.strip()
    return found.get("CAMMANUF", ""), found.get("CAMMODEL", "")


def load_raw(meta) -> RawFrame:
    """Raw layers with this frame's black level, measured on the declared dark-shield areas:
    the mean of each area, per layer, then the median over the areas. (x3f_tools pools all
    the pixels instead; the median keeps one deviating area, such as the DP2 Merrill's
    right-hand columns, from shifting the result.)"""
    camf = read_camf(str(meta.path))
    with rawpy.imread(str(meta.path)) as r:
        full = r.raw_image
        if full.ndim != 3:
            raise AnalysisError(f"{meta.path.name}: expected stacked-layer (Foveon) data")
        areas = dark_shield_areas(camf, full.shape[:2])
        means = [full[rs, cs].reshape(-1, full.shape[2]).mean(axis=0) for rs, cs in areas]
        black = np.median(means, axis=0).astype(float)
        flip = int(r.sizes.flip or 0)
        raw = np.array(apply_flip(r.raw_image_visible, flip), order="C", copy=True)
        s = r.sizes
        w, h = s.width, s.height
        if flip & 4:
            w, h = h, w
        white = max_raw(camf)
        return RawFrame(meta, raw, np.zeros((1, 1), dtype=int),
                        [f"layer{k + 1}" for k in range(raw.shape[2])], black,
                        int(white.max()), (w, h), flip,
                        black_note="dark-shield areas (CAMF)")


def saturation(metas, hi: RawFrame) -> Saturation:
    """Clipping level per layer, in DN above the black level of the brightest frame `hi`
    (metas[-1]): the CAMF saturation level, or the observed soft clipping where the data
    clip lower than that."""
    level = max_raw(read_camf(str(metas[-1].path))) - hi.black
    reject = level - 2
    source = "CAMF saturation level"
    soft = soft_clip(hi, load_raw(metas[-2])) if len(metas) > 1 else None
    if soft is not None:
        lower = soft[0] < level                      # nan compares False
        if lower.any():
            # a layer that clips lower caps all layers' rejection threshold
            level = np.where(lower, soft[0], level)
            reject = np.minimum(np.where(lower, soft[1], reject), np.nanmin(soft[1]))
            source = "observed soft clipping (below the CAMF saturation level)"
    return Saturation(level, reject, source,
                      float(max(np.max(p) - hi.black[ci] for _, ci, *_, p in hi.planes())))

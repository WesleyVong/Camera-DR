"""
Camera dynamic-range analysis from bracketed RAW shots of DR_Grid.jpg on a monitor.

Folder layout (one folder per camera, optional per-ISO sub-folders):

    samples/<camera>/<iso>/*.ARW|*.CR3|*.NEF|...

For every ISO the script
  1. reads ISO, shutter and aperture of every file (EXIF, else LibRaw, else the ISO
     folder's exposure.md) and checks the ISO against the folder name (fails on mismatch),
  2. computes the bracket (relative EV) from shutter speed and aperture,
  3. finds the 11 x 7 patch grid on the reference (median-exposure) frame,
  4. measures mean signal and noise of every patch, per CFA colour, in every frame
     directly on the un-demosaiced raw data (no resampling, no white balance),
  5. fits the sensor noise model  var(S) = read^2 + S/gain + (prnu*S)^2  (all in DN),
  6. derives
       Engineering DR  = log2(saturation / read_noise)                 (SNR = 1 floor)
       Photographic DR = log2(saturation / S20)  where S20 is the signal at which the
                         SNR, normalised to a circle of confusion of diagonal/1440
                         (Bill Claff / photonstophotos.net definition), equals 20.

Nothing camera-specific is hard-coded: black level, white level, CFA layout and sensor
pixel dimensions are read from each file through rawpy/LibRaw; ISO, shutter and
aperture from EXIF/LibRaw, or from exposure.md for files that don't record them.
"""

from __future__ import annotations

import argparse
import csv
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import exifread
import logging
import matplotlib

matplotlib.use("Agg")
logging.getLogger("exifread").setLevel(logging.CRITICAL)   # quiet on non-TIFF raws
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import rawpy  # noqa: E402
from scipy.ndimage import gaussian_filter1d, map_coordinates  # noqa: E402
from scipy.optimize import least_squares  # noqa: E402

# --------------------------------------------------------------------------- constants

# Every RAW file extension LibRaw (and so rawpy) can decode. LibRaw identifies the format
# from the file contents, so an extension only decides which files are picked up.
RAW_EXTENSIONS = {
    ".3fr", ".ari", ".arw", ".bay", ".bmq", ".cap", ".cine", ".cr2", ".cr3", ".crw",
    ".cs1", ".dc2", ".dcr", ".dcs", ".dng", ".drf", ".eip", ".erf", ".fff", ".gpr",
    ".ia", ".iiq", ".k25", ".kc2", ".kdc", ".mdc", ".mef", ".mfw", ".mos", ".mrw",
    ".nef", ".nrw", ".obm", ".orf", ".ori", ".pef", ".ptx", ".pxn", ".qtk", ".raf",
    ".raw", ".rdc", ".rw2", ".rwl", ".rwz", ".sr2", ".srf", ".srw", ".sti", ".x3f",
}
EXPOSURE_SHEET = "exposure.md"   # per-folder exposure table for files without metadata

GRID_COLS = 11          # DR_Grid.jpg layout
GRID_ROWS = 7
COC_DIVISOR = 1442      # Claff: CoC 0.030 mm on a 43.27 mm full-frame diagonal, scaled with
                        # sensor size -> CoC = diagonal / 1442 (resolution-normalised)
PDR_SNR = 20.0          # Claff: photographic DR low end is SNR 20 at the CoC
DETECT_WIDTH = 1600     # working width of the chart-detection image
EV_STEP = 1 / 3         # camera exposure-scale step used to de-nominalise EXIF (--ev-step)

# Plot styling (validated reference palette; sequential blue ramp for ordered ISOs)
SEQ_BLUE = ["#86b6ef", "#6da7ec", "#5598e7", "#3987e5", "#2a78d6",
            "#256abf", "#1c5cab", "#184f95", "#104281", "#0d366b"]
SERIES_1, SERIES_2 = "#2a78d6", "#eb6834"
INK, INK_2, MUTED, GRID_C, AXIS_C, SURFACE = (
    "#0b0b0b", "#52514e", "#898781", "#e1e0d9", "#c3c2b7", "#fcfcfb")


class AnalysisError(RuntimeError):
    """Raised for any condition that should stop the analysis with a clear message."""


# --------------------------------------------------------------------------- metadata

@dataclass
class FrameMeta:
    path: Path
    iso: int
    exposure_time: float
    f_number: float
    make: str
    model: str
    notes: list = field(default_factory=list)   # warnings raised while reading metadata

    @property
    def ev(self) -> float:
        """Exposure on the sensor in stops (larger = more light): log2(t / N^2).

        EXIF stores *nominal* values (1/30 s is really 2^-5 = 1/32 s, f/5.6 is 2^2.5), so
        each term is snapped to the camera's stop scale (EV_STEP, default 1/3 stop)."""
        t, n = math.log2(self.exposure_time), 2.0 * math.log2(self.f_number)
        if EV_STEP > 0:
            t, n = round(t / EV_STEP) * EV_STEP, round(n / EV_STEP) * EV_STEP
        return t - n


def _tag_float(tags, *keys):
    for k in keys:
        if k in tags:
            v = tags[k].values
            v = v[0] if isinstance(v, (list, tuple)) else v
            try:
                return float(v)
            except (TypeError, ValueError):
                try:
                    return v.num / v.den
                except Exception:
                    pass
    return None


def _iso_from_tags(tags) -> float | None:
    iso = _tag_float(tags, "EXIF ISOSpeedRatings", "EXIF PhotographicSensitivity")
    if iso is None or iso >= 65535:   # 16-bit tag overflow -> newer EXIF 2.3 tags
        iso = _tag_float(tags, "EXIF RecommendedExposureIndex", "EXIF ISOSpeed",
                         "EXIF StandardOutputSensitivity") or iso
    return iso


def _positive(v):
    return v if v is not None and 0 < v < 1e7 else None


def file_metadata(path: Path) -> dict:
    """ISO, exposure time and f-number stored in the file itself: EXIF first, then
    LibRaw's own parser (which understands maker formats EXIF readers miss). Values that
    are absent are None."""
    tags = {}
    try:
        with open(path, "rb") as fh:
            tags = exifread.process_file(fh, details=False)
    except Exception:
        pass
    md = {"iso": _positive(_iso_from_tags(tags)),
          "t": _positive(_tag_float(tags, "EXIF ExposureTime")),
          "n": _positive(_tag_float(tags, "EXIF FNumber")),
          "make": str(tags.get("Image Make", "")).strip(),
          "model": str(tags.get("Image Model", "")).strip()}
    if None in (md["iso"], md["t"], md["n"]):
        try:
            with rawpy.imread(str(path)) as r:
                o = r.other
                md["iso"] = md["iso"] or _positive(float(o.iso_speed))
                md["t"] = md["t"] or _positive(float(o.shutter_speed))
                md["n"] = md["n"] or _positive(float(o.aperture))
        except Exception:
            pass
    return md


def read_iso(path: Path) -> int | None:
    """ISO stored in a file (EXIF or LibRaw), or None if the file has none."""
    iso = file_metadata(path)["iso"]
    return int(round(iso)) if iso else None


# ---- exposure.md: exposure values for files that don't carry them

_SHEET_COLUMNS = {
    "file": ("file", "filename", "file name", "image", "name"),
    "t": ("shutter", "shutter speed", "exposure", "exposure time", "time", "speed"),
    "n": ("aperture", "f-number", "f number", "fnumber", "f-stop", "f"),
    "iso": ("iso",),
}

SHEET_HELP = (
    "exposure.md is a Markdown table in the ISO folder with one row per RAW file:\n\n"
    "    | File     | Shutter | Aperture | ISO |\n"
    "    |----------|---------|----------|-----|\n"
    "{rows}\n\n"
    "Shutter as 1/60, 0.4 or 2s; aperture as f/2.8 or 2.8.")


def _sheet_template(files) -> str:
    rows = [f"    | {p.name:<8} |         |          |     |" for p in files] or \
           ["    | M001.MDC | 1/60    | f/2.8    | 800 |"]
    return SHEET_HELP.format(rows="\n".join(rows))


def _parse_shutter(s: str) -> float | None:
    s = re.sub(r'(?i)(sec|s|")$', "", s.strip().replace(" ", ""))
    try:
        if "/" in s:
            a, b = s.split("/", 1)
            return _positive(float(a) / float(b))
        return _positive(float(s))
    except (ValueError, ZeroDivisionError):
        return None


def _parse_aperture(s: str) -> float | None:
    s = re.sub(r"(?i)^\s*f\s*/?\s*", "", s.strip())
    try:
        return _positive(float(s))
    except ValueError:
        return None


def _parse_iso(s: str) -> float | None:
    s = re.sub(r"(?i)^\s*iso\s*", "", s.strip())
    try:
        return _positive(float(s))
    except ValueError:
        return None


def read_exposure_sheet(folder: Path) -> dict[str, dict] | None:
    """Parse <folder>/exposure.md. Returns {file name (lower case): {'t','n','iso'}}, or
    None if the folder has no exposure.md. Raises AnalysisError on a malformed sheet."""
    sheet = folder / EXPOSURE_SHEET
    if not sheet.is_file():
        return None
    lines = [ln.strip() for ln in sheet.read_text(encoding="utf-8-sig").splitlines()]
    rows = [[c.strip() for c in ln.strip("|").split("|")] for ln in lines
            if ln.startswith("|")]
    rows = [r for r in rows if not all(re.fullmatch(r":?-{2,}:?", c) for c in r if c)]
    if not rows:
        raise AnalysisError(f"{sheet}: no table found.\n" + _sheet_template([]))
    header = [c.lower() for c in rows[0]]
    col = {}
    for key, names in _SHEET_COLUMNS.items():
        hit = [i for i, h in enumerate(header) if h in names]
        if not hit:
            raise AnalysisError(f"{sheet}: the table needs a column for {key!r} "
                                f"(header found: {rows[0]}).\n" + _sheet_template([]))
        col[key] = hit[0]
    out, bad = {}, []
    for k, r in enumerate(rows[1:], start=2):
        r = r + [""] * (len(header) - len(r))
        name = r[col["file"]]
        if not name:
            continue
        vals = {"t": _parse_shutter(r[col["t"]]), "n": _parse_aperture(r[col["n"]]),
                "iso": _parse_iso(r[col["iso"]])}
        if None in vals.values():
            bad.append(f"  row {k} ({name}): could not read "
                       + ", ".join(c for c, key in (("shutter", "t"), ("aperture", "n"),
                                                    ("ISO", "iso")) if vals[key] is None))
            continue
        out[name.lower()] = vals
    if bad:
        raise AnalysisError(f"{sheet}: invalid entries:\n" + "\n".join(bad)
                            + "\nShutter as 1/60, 0.4 or 2s; aperture as f/2.8 or 2.8.")
    return out


def _sheet_entry(sheet: dict, path: Path):
    return sheet.get(path.name.lower()) or sheet.get(path.stem.lower())


def read_meta(path: Path, sheet: dict | None = None, folder_files=()) -> FrameMeta:
    """Exposure metadata of one frame. Values come from the file (EXIF / LibRaw); if any
    is missing, from the folder's exposure.md (`sheet`). A file listed in exposure.md takes
    the sheet's values; where they disagree with the file's own metadata, a warning is kept
    in `notes` (and reported with that ISO's results)."""
    md = file_metadata(path)
    entry = _sheet_entry(sheet, path) if sheet else None
    notes = []
    if entry:
        diffs = []
        if md["iso"] and round(md["iso"]) != round(entry["iso"]):
            diffs.append(f"ISO {md['iso']:g} vs {entry['iso']:g}")
        if md["t"] and abs(math.log2(md["t"] / entry["t"])) > 0.17:
            diffs.append(f"shutter {_fmt_t(md['t'])} vs {_fmt_t(entry['t'])}")
        if md["n"] and abs(2 * math.log2(md["n"] / entry["n"])) > 0.17:
            diffs.append(f"aperture f/{md['n']:g} vs f/{entry['n']:g}")
        if diffs:
            notes.append(f"{path.name}: {EXPOSURE_SHEET} overrides the file's metadata "
                         f"(file vs sheet): {'; '.join(diffs)}")
        for k in ("iso", "t", "n"):
            md[k] = entry[k]
    missing = [name for name, k in (("ISO", "iso"), ("shutter speed", "t"),
                                    ("aperture", "n")) if not md[k]]
    if missing:
        where = path.parent / EXPOSURE_SHEET
        if sheet is None:
            raise AnalysisError(
                f"{path}: the file has no {', '.join(missing)} in its metadata and there "
                f"is no {where}.\nCreate it with the exposure of every frame. "
                + _sheet_template(folder_files or [path]))
        raise AnalysisError(f"{path}: the file has no {', '.join(missing)} in its metadata "
                            f"and {path.name} is not listed in {where}.")
    return FrameMeta(path, int(round(md["iso"])), md["t"], md["n"], md["make"], md["model"],
                     notes)


def folder_iso(folder: Path) -> int | None:
    """ISO encoded in a folder name ('100', 'ISO100', 'iso_3200', 'ISO 800'), else None.
    Names like 'a7rv' or 'R5' are camera names, not ISOs."""
    m = re.fullmatch(r"(?i)(?:iso[\s_-]*)?(\d+)", folder.name.strip())
    return int(m.group(1)) if m else None


def discover(camera_dir: Path) -> dict[int, list[FrameMeta]]:
    """Return {iso: [frames]} after checking each frame's ISO against its folder name."""
    files = sorted(p for p in camera_dir.rglob("*") if p.suffix.lower() in RAW_EXTENSIONS)
    if not files:
        raise AnalysisError(f"No RAW files found under {camera_dir}")
    groups: dict[int, list[FrameMeta]] = {}
    mismatches = []
    sheets = {}
    for p in files:
        if p.parent not in sheets:
            sheets[p.parent] = read_exposure_sheet(p.parent)
        meta = read_meta(p, sheets[p.parent], [f for f in files if f.parent == p.parent])
        fiso = folder_iso(p.parent) if p.parent != camera_dir else None
        if fiso is not None and fiso != meta.iso:
            mismatches.append(f"  {p.relative_to(camera_dir)}: folder says ISO {fiso}, "
                              f"metadata says ISO {meta.iso}")
        groups.setdefault(meta.iso, []).append(meta)
    if mismatches:
        raise AnalysisError("ISO mismatch between folder name and image metadata:\n"
                            + "\n".join(mismatches)
                            + "\nMove the file(s) to the correct ISO folder and re-run.")
    return dict(sorted(groups.items()))


# --------------------------------------------------------------------------- raw data

@dataclass
class RawFrame:
    meta: FrameMeta
    raw: np.ndarray                 # visible raw mosaic (uint16)
    pattern: np.ndarray             # n x n CFA pattern of colour indices
    colors: list[str]               # colour name per colour index ('R', 'G', 'B', 'G2'...)
    black: np.ndarray               # black level per colour index
    white: int                      # metadata white level
    sensor_px: tuple[int, int]      # (width, height) of the active image in pixels
    flip: int = 0                   # LibRaw orientation code applied on load (0 = none)
    libraw_black: np.ndarray | None = None   # LibRaw's black level, when `black` came from
                                             # the masked border instead

    @property
    def layered(self) -> bool:
        """Stacked-photodiode sensor (Sigma Foveon): raw is H x W x layers, no CFA."""
        return self.raw.ndim == 3

    @property
    def n(self) -> int:
        return self.pattern.shape[0]

    def planes(self):
        """Every single-colour plane as (key, colour index, row offset, col offset, step,
        plane): one per CFA position for a mosaic, one per layer for a Foveon sensor.
        A plane pixel (y, x) sits at full-resolution (offset + step * index)."""
        if self.layered:
            for c in range(self.raw.shape[2]):
                yield (c,), c, 0, 0, 1, self.raw[:, :, c]
        else:
            n = self.n
            for i in range(n):
                for j in range(n):
                    yield (i, j), int(self.pattern[i, j]), i, j, n, self.raw[i::n, j::n]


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


def _optical_black(r, ncol: int, layered: bool) -> np.ndarray | None:
    """Black level per colour index from the sensor's masked border (optical black), or None.

    Only trusted where the border really looks like optical black: dark (not brighter than
    the darkest image pixels), uniform, noisy and at or above LibRaw's black level. Many
    cameras fill the border with image data (Sony), constant padding or zeros (iPhone DNG),
    so most borders are rejected and LibRaw's value is kept."""
    s = r.sizes
    t, l = s.top_margin, s.left_margin
    b0, r0 = t + s.height, l + s.width
    if not (t or l or s.raw_height > b0 or s.raw_width > r0):
        return None
    full = r.raw_image
    vis = r.raw_image_visible
    lo = float(np.percentile(vis[::4, ::4], 0.1))
    libraw_min = float(min(r.black_level_per_channel))
    cols = None
    if not layered and ncol > 1:
        try:
            cols = r.raw_colors
        except Exception:
            return None
    vals = {c: [] for c in range(ncol)}
    for rs, cs in ((slice(0, t), slice(None)), (slice(b0, None), slice(None)),
                   (slice(t, b0), slice(0, l)), (slice(t, b0), slice(r0, None))):
        reg = full[rs, cs]
        if min(reg.shape[:2]) < 8:
            continue
        # stay 2 px away from the region's edges (light bleeding in from the image area)
        reg = reg[2:-2, 2:-2]
        med = float(np.median(reg))
        sd = 1.4826 * float(np.median(np.abs(reg - med)))
        if not (0 < sd <= 0.01 * r.white_level and med >= libraw_min - 2
                and med <= lo + max(3 * sd, 2)):
            continue
        for c in range(ncol):
            if layered:
                vals[c].append(reg[..., c].ravel())
            elif cols is not None:
                vals[c].append(reg[cols[rs, cs][2:-2, 2:-2] == c])
            else:
                vals[c].append(reg.ravel())
    if not all(vals[c] and sum(v.size for v in vals[c]) > 100 for c in range(ncol)):
        return None
    return np.array([float(np.median(np.concatenate(vals[c]))) for c in range(ncol)])


def load_raw(meta: FrameMeta) -> RawFrame:
    """Load the visible raw mosaic, rotated into the orientation the camera recorded
    (some backs, e.g. Leaf, store the sensor in portrait and flag a 90 deg rotation).
    Rotating only re-indexes pixels, so the noise statistics are untouched; the CFA
    pattern is taken from LibRaw's per-pixel colour map after the same rotation."""
    with rawpy.imread(str(meta.path)) as r:
        flip = int(r.sizes.flip or 0)
        # always copy: raw_image_visible is a view into LibRaw's buffer, freed on close
        raw = np.array(apply_flip(r.raw_image_visible, flip), order="C", copy=True)
        pattern = r.raw_pattern
        layered = raw.ndim == 3
        if layered:                              # Foveon: one value per layer per pixel
            pattern = np.zeros((1, 1), dtype=int)
            colors = [f"layer{k + 1}" for k in range(raw.shape[2])]
        elif pattern is None:                    # monochrome / linear sensors
            pattern = np.zeros((1, 1), dtype=int)
            colors = ["L"]
        else:
            n = np.array(pattern).shape[0]
            pattern = np.array(apply_flip(r.raw_colors_visible, flip)[:n, :n])
            # Name colour indices; duplicates (e.g. second G in RGBG) become 'G2'
            colors, seen = [], {}
            for ch in r.color_desc.decode():
                seen[ch] = seen.get(ch, 0) + 1
                colors.append(ch if seen[ch] == 1 else f"{ch}{seen[ch]}")
        libraw_black = np.array(r.black_level_per_channel, dtype=float)[:len(colors)]
        if libraw_black.size < len(colors):
            libraw_black = np.full(len(colors), float(np.median(libraw_black)))
        black, replaced = libraw_black, None
        ob = _optical_black(r, len(colors), layered)
        if ob is not None:
            black = ob
            if np.abs(ob - libraw_black).max() > 2:
                replaced = libraw_black
        s = r.sizes
        w = s.crop_width or s.width
        h = s.crop_height or s.height
        if flip & 4:
            w, h = h, w
        return RawFrame(meta, raw, pattern, colors, black, int(r.white_level), (w, h), flip,
                        replaced)


def base_color(name: str) -> str:
    """'G2' -> 'G' (the second green of an RGBG mosaic is the same colour); Foveon
    'layer1'..'layer3' are distinct colours and stay as they are."""
    return re.sub(r"^([A-Z])\d+$", r"\1", name)


def detection_image(fr: RawFrame) -> tuple[np.ndarray, float]:
    """Linear green image (black-subtracted) downsampled for chart detection.

    Returns (image, scale) where full-res coordinate = detection coordinate * scale.
    Green is used because the pink chart has its largest patch-vs-white-border
    contrast in green (R is nearly saturated in both). Sensors without a green channel
    (monochrome, Foveon layers) use the average of all planes."""
    n = fr.n
    ph, pw = fr.raw.shape[0] // n, fr.raw.shape[1] // n
    acc = np.zeros((ph, pw), np.float32)
    k = 0
    want = "G" if any(base_color(c) == "G" for c in fr.colors) else None
    for _, ci, _, _, _, p in fr.planes():
        if want and base_color(fr.colors[ci]) != want:
            continue
        acc += p[:ph, :pw].astype(np.float32) - fr.black[ci]
        k += 1
    acc /= k
    dw = min(DETECT_WIDTH, pw)
    dh = int(round(ph * dw / pw))
    det = cv2.resize(acc, (dw, dh), interpolation=cv2.INTER_AREA)
    return det, fr.raw.shape[1] / dw


# --------------------------------------------------------------------------- chart grid

@dataclass
class ChartGrid:
    """Maps canonical chart coordinates (u in [0, 11], v in [0, 7]) to detection-image
    pixels with a Coons patch spanned by the four (curved) chart edges, so barrel /
    pincushion distortion and mild perspective are followed without a camera model."""
    edges: dict                      # 'top','bottom' -> poly y(x);  'left','right' -> poly x(y)
    corners: np.ndarray              # TL, TR, BR, BL (detection coords)
    scale: float                     # detection -> full-res
    vb: np.ndarray | None = None     # refined row boundaries    [GRID_ROWS+1, GRID_COLS]  (v)
    ub: np.ndarray | None = None     # refined column boundaries [GRID_COLS+1, GRID_ROWS]  (u)
    boxes: dict = field(default_factory=dict)   # (row, col) -> (x0, x1, y0, y1) full-res
    renumbered: str = ""             # how patch labels were reoriented ('' = as detected)

    def to_img(self, u, v):
        u = np.asarray(u, float) / GRID_COLS
        v = np.asarray(v, float) / GRID_ROWS
        tl, tr, br, bl = self.corners
        e = self.edges
        tx = tl[0] + (tr[0] - tl[0]) * u
        bx = bl[0] + (br[0] - bl[0]) * u
        ly = tl[1] + (bl[1] - tl[1]) * v
        ry = tr[1] + (br[1] - tr[1]) * v
        out = []
        for d, (T, B, L, R) in enumerate((
                (tx, bx, np.polyval(e["left"], ly), np.polyval(e["right"], ry)),
                (np.polyval(e["top"], tx), np.polyval(e["bottom"], bx), ly, ry))):
            out.append((1 - v) * T + v * B + (1 - u) * L + u * R
                       - (1 - u) * (1 - v) * tl[d] - u * (1 - v) * tr[d]
                       - u * v * br[d] - (1 - u) * v * bl[d])
        return out[0], out[1]


def _robust_poly(t, x, deg=2, iters=5):
    """Polynomial fit with iterative MAD-based outlier rejection. Returns (coef, inliers)."""
    t, x = np.asarray(t, float), np.asarray(x, float)
    keep = np.isfinite(x)
    coef = None
    for _ in range(iters):
        if keep.sum() < deg + 2:
            return None, keep
        coef = np.polyfit(t[keep], x[keep], deg)
        res = x - np.polyval(coef, t)
        mad = np.median(np.abs(res[keep])) * 1.4826
        new = np.isfinite(x) & (np.abs(res) < max(3 * mad, 1.0))
        if (new == keep).all():
            break
        keep = new
    return coef, keep


EDGE_MIN_STEP = 0.3      # EV: smallest brightness step accepted as a chart edge
BEZEL_DROP = 1.0         # EV: the fall that ends the white border (monitor bezel, room)
_FLAT = 0.004            # EV/px: slower changes than this count as flat


def _runs(q: np.ndarray, min_size: float):
    """Monotone brightness steps in a smoothed log profile, sized in stops so blur (which
    spreads a step over more pixels) doesn't matter. Returns [(pos, size, start, end)]
    with pos = steepest point and size in EV (+ = getting brighter)."""
    g = np.gradient(q)
    sgn = np.where(np.abs(g) < _FLAT, 0, np.sign(g))
    out, i, n = [], 0, len(g)
    while i < n:
        if sgn[i] == 0:
            i += 1
            continue
        j = i
        while j < n and sgn[j] == sgn[i]:
            j += 1
        size = float(q[min(j, n - 1)] - q[max(i - 1, 0)])
        if abs(size) >= min_size:
            out.append((i + int(np.argmax(np.abs(g[i:j]))), size, i, j))
        i = j
    return out


def _border_index(prof: np.ndarray) -> float:
    """Index of the chart -> white-border edge on a profile that starts inside the chart
    and runs outward, or nan.

    The white border is the brightest thing on the monitor, so it is the *last* rise into
    a new brightest level before the first large fall (the bezel), or before the image
    edge if the border runs off the frame. Rises between chart rows are always followed by
    further rises, so they are passed over however small the border step is, whatever the
    sensor's aspect ratio or whatever lies outside the monitor."""
    q = gaussian_filter1d(np.asarray(prof, float), 2.5)
    steps = _runs(q, EDGE_MIN_STEP)
    first = steps[0][2] if steps else len(q)
    best = float(np.median(q[:max(first, 1)]))
    last = float("nan")
    for m, (k, size, i, j) in enumerate(steps):
        nxt = steps[m + 1][2] if m + 1 < len(steps) else len(q)
        seg = q[j:nxt]
        level = float(np.median(seg)) if seg.size else float(q[min(j, len(q) - 1)])
        if size > 0 and level > best + EDGE_MIN_STEP:
            last = float(k)                       # newest brightest level so far
        elif size <= -BEZEL_DROP and np.isfinite(last):
            return last                           # bright border ends at the bezel
        best = max(best, level)
    return last


def _outward_scan(L, positions, start, side):
    """Border position (image coordinate) on each scan line, walking outward from `start`
    (x for left/right, y for top/bottom) towards `side`."""
    h, w = L.shape
    s0 = int(round(start))
    out = []
    for a in positions:
        a = int(round(a))
        if side in ("left", "right"):
            if not (0 <= a < h):
                out.append(np.nan)
                continue
            line = L[a, s0::-1] if side == "left" else L[a, s0:]
        else:
            if not (0 <= a < w):
                out.append(np.nan)
                continue
            line = L[s0::-1, a] if side == "top" else L[s0:, a]
        k = _border_index(line)
        out.append(s0 - k if side in ("left", "top") else s0 + k)
    return np.array(out, float)


def _edge_scan(L, positions, vertical, sign, guess, win):
    """Refinement: on each scan line, the steepest step of the given sign within +-win of
    `guess`, accepted if the whole step is at least EDGE_MIN_STEP EV (vertical=True scans
    columns). Judging the step's size rather than its slope keeps blurred edges."""
    out = []
    for i, a in enumerate(positions):
        a = int(round(a))
        if not (0 <= a < (L.shape[1] if vertical else L.shape[0])) or not np.isfinite(guess[i]):
            out.append(np.nan)
            continue
        q = gaussian_filter1d(L[:, a] if vertical else L[a, :], 2.5)
        g = np.gradient(q) * sign
        w0, w1 = int(max(guess[i] - win, 0)), int(min(guess[i] + win, g.size))
        if w1 - w0 < 5:
            out.append(np.nan)
            continue
        k = w0 + int(np.argmax(g[w0:w1]))
        i0, i1 = k, k
        while i0 > 0 and g[i0 - 1] > _FLAT:
            i0 -= 1
        while i1 < g.size - 1 and g[i1 + 1] > _FLAT:
            i1 += 1
        size = (q[i1] - q[i0]) * sign
        out.append(k if g[k] > 0 and size >= EDGE_MIN_STEP else np.nan)
    return np.array(out, float)


def _intersect_corners(e):
    def meet(horiz, vert, x):
        for _ in range(50):
            x = np.polyval(e[vert], np.polyval(e[horiz], x))
        return np.array([x, np.polyval(e[horiz], x)])
    xl, xr = np.polyval(e["left"], 0.0), np.polyval(e["right"], 0.0)
    return np.array([meet("top", "left", xl), meet("top", "right", xr),
                     meet("bottom", "right", xr), meet("bottom", "left", xl)])


def find_chart(det: np.ndarray):
    """Locate the dark chart inside its bright white border.

    Edges are found by walking outward from inside the chart (see _border_index), so the
    sensor's aspect ratio and whatever surrounds the monitor don't matter; the chart only
    has to cover the image centre. A rough pass along lines near the centre gives the
    chart's extent; pass 1 then scans the central 60% of each side and fits straight lines;
    pass 2 rescans the full side near that line and fits robust quadratics to follow lens
    distortion. Steps are judged by their size in stops, not their steepness, so a
    defocused chart works. Returns (edges, corners)."""
    h, w = det.shape
    hi = np.percentile(det, 99.5)
    if hi <= 0:
        raise AnalysisError("Reference frame is black; cannot locate the chart.")
    L = np.log2(np.maximum(cv2.GaussianBlur(det, (0, 0), 1.5), hi * 1e-4))

    # Rough extent: lines through (and just around) the image centre
    cx, cy = w / 2, h / 2
    near_y = cy + np.linspace(-0.06, 0.06, 9) * h
    near_x = cx + np.linspace(-0.06, 0.06, 9) * w
    rough = {}
    for side, pos, start in (("left", near_y, cx), ("right", near_y, cx),
                             ("top", near_x, cy), ("bottom", near_x, cy)):
        hits = _outward_scan(L, pos, start, side)
        if np.isfinite(hits).sum() < 3:
            raise AnalysisError(
                f"Could not find the {side} edge of the chart. The chart must cover the "
                "image centre, with the white border visible on all four sides of the grid.")
        rough[side] = float(np.nanmedian(hits))
    x0, x1, y0, y1 = rough["left"], rough["right"], rough["top"], rough["bottom"]
    ccx, ccy = (x0 + x1) / 2, (y0 + y1) / 2

    ys = np.linspace(y0 + 0.2 * (y1 - y0), y1 - 0.2 * (y1 - y0), 41)
    xs = np.linspace(x0 + 0.2 * (x1 - x0), x1 - 0.2 * (x1 - x0), 41)
    samples = {side: (pos, _outward_scan(L, pos, start, side))
               for side, pos, start in (("left", ys, ccx), ("right", ys, ccx),
                                        ("top", xs, ccy), ("bottom", xs, ccy))}
    win = 0.03 * max(w, h)
    for deg in (1, 2):
        edges = {}
        for name, (t, x) in samples.items():
            coef, keep = _robust_poly(t, x, deg)
            if coef is None or keep.mean() < 0.5:
                raise AnalysisError(
                    f"Could not find the {name} edge of the chart. The white border must be "
                    "visible on all four sides of the grid.")
            edges[name] = coef
        corners = _intersect_corners(edges)
        if deg == 2:
            break
        tl, tr, br, bl = corners
        yl = np.linspace(tl[1], bl[1], 61)[2:-2]
        yr = np.linspace(tr[1], br[1], 61)[2:-2]
        xt = np.linspace(tl[0], tr[0], 61)[2:-2]
        xb = np.linspace(bl[0], br[0], 61)[2:-2]
        samples = {
            "left": (yl, _edge_scan(L, yl, False, -1, np.polyval(edges["left"], yl), win)),
            "right": (yr, _edge_scan(L, yr, False, +1, np.polyval(edges["right"], yr), win)),
            "top": (xt, _edge_scan(L, xt, True, -1, np.polyval(edges["top"], xt), win)),
            "bottom": (xb, _edge_scan(L, xb, True, +1, np.polyval(edges["bottom"], xb), win)),
        }
    if not (-1 <= corners[:, 0].min() and corners[:, 0].max() <= w and
            -1 <= corners[:, 1].min() and corners[:, 1].max() <= h):
        raise AnalysisError("Detected chart corners fall outside the image; the whole chart "
                            "and some white border must be in frame.")
    return edges, corners


def _refine(logimg, grid, fixed, span, along_v, window=0.3, samples=61, strip=(0.3, 0.7)):
    """Position (canonical units) of the strongest edge within +-window of `fixed`, or nan
    if there is no clear edge. along_v=True: row edge at v=fixed inside column `span`."""
    t = np.linspace(fixed - window, fixed + window, samples)
    a = np.linspace(span + strip[0], span + strip[1], 15)
    T, A = np.meshgrid(t, a)
    u, v = (A, T) if along_v else (T, A)
    x, y = grid.to_img(u, v)
    prof = map_coordinates(logimg, [y.ravel(), x.ravel()], order=1,
                           mode="nearest").reshape(T.shape).mean(0)
    grad = np.abs(np.gradient(gaussian_filter1d(prof, 2)))
    i = int(grad.argmax())
    if 4 <= i <= samples - 5 and grad[i] > 4 * np.median(grad) and grad[i] > 2e-3:
        return float(t[i])
    return float("nan")


def build_grid(det: np.ndarray, scale: float, margin: float) -> ChartGrid:
    edges, corners = find_chart(det)
    g = ChartGrid(edges, corners, scale)
    logimg = np.log2(np.maximum(cv2.GaussianBlur(det, (0, 0), 1.5),
                                np.percentile(det, 99.5) * 1e-4))
    # Interior boundaries: measure, then smooth each with a robust low-order fit so a single
    # bad measurement cannot distort a patch; keep nominal positions when unmeasurable.
    vb = np.tile(np.arange(GRID_ROWS + 1, dtype=float)[:, None], (1, GRID_COLS))
    ub = np.tile(np.arange(GRID_COLS + 1, dtype=float)[:, None], (1, GRID_ROWS))
    cc, rr = np.arange(GRID_COLS) + 0.5, np.arange(GRID_ROWS) + 0.5
    for k in range(1, GRID_ROWS):
        meas = np.array([_refine(logimg, g, k, c, True) for c in range(GRID_COLS)])
        coef, keep = _robust_poly(cc, meas * 100, 2)      # x100: MAD floor in 0.01 units
        if coef is not None and keep.sum() >= 5:
            vb[k] = np.clip(np.polyval(coef, cc) / 100, k - 0.3, k + 0.3)
    for k in range(1, GRID_COLS):
        meas = np.array([_refine(logimg, g, k, r, False) for r in range(GRID_ROWS)])
        coef, keep = _robust_poly(rr, meas * 100, 1)
        if coef is not None and keep.sum() >= 4:
            ub[k] = np.clip(np.polyval(coef, rr) / 100, k - 0.3, k + 0.3)
    g.vb, g.ub = vb, ub
    H, W = det.shape
    for r in range(GRID_ROWS):
        for c in range(GRID_COLS):
            v0, v1 = vb[r, c], vb[r + 1, c]
            u0, u1 = ub[c, r], ub[c + 1, r]
            du, dv = (u1 - u0) * margin, (v1 - v0) * margin
            xs, ys = g.to_img(np.array([u0 + du, u1 - du, u1 - du, u0 + du]),
                              np.array([v0 + dv, v0 + dv, v1 - dv, v1 - dv]))
            # axis-aligned box inscribed in the (slightly rotated) inner quad
            x0, x1 = max(xs[0], xs[3], 0), min(xs[1], xs[2], W - 1)
            y0, y1 = max(ys[0], ys[1], 0), min(ys[2], ys[3], H - 1)
            if x1 - x0 > 4 and y1 - y0 > 4:
                g.boxes[(r, c)] = tuple(int(round(z * scale)) for z in (x0, x1, y0, y1))
    _number_patches(g, logimg)
    return g


def _number_patches(g: ChartGrid, logimg: np.ndarray):
    """Give every box its DR_Grid patch number regardless of how the chart lies in the
    image. DR_Grid runs dark -> bright in reading order (left -> right within a row, rows
    top -> bottom), so patch 0 is the darkest. If the chart's brightness runs the other
    way along an axis (camera upside down, a mirrored flip code), relabel along that axis.
    Only the labels change; the measured areas stay where they are."""
    t = np.linspace(0.3, 0.7, 5)
    P = np.empty((GRID_ROWS, GRID_COLS))
    for r in range(GRID_ROWS):
        for c in range(GRID_COLS):
            U, V = np.meshgrid(c + t, r + t)
            x, y = g.to_img(U.ravel(), V.ravel())
            P[r, c] = map_coordinates(logimg, [y, x], order=1, mode="nearest").mean()
    down = np.mean(P[-1] - P[0])            # >0: rows get brighter downwards (as printed)
    right = np.mean(P[:, -1] - P[:, 0])     # >0: columns get brighter to the right
    flip_r, flip_c = down < 0, right < 0
    if not (flip_r or flip_c):
        return
    g.boxes = {((GRID_ROWS - 1 - r) if flip_r else r, (GRID_COLS - 1 - c) if flip_c else c): b
               for (r, c), b in g.boxes.items()}
    g.renumbered = ("rotated 180 deg" if flip_r and flip_c else
                    "upside down (rows mirrored)" if flip_r else "mirrored left-right")


# --------------------------------------------------------------------------- patch stats

@dataclass
class PatchStat:
    frame: int
    row: int
    col: int
    color: str
    mean: float       # DN above black
    var: float        # DN^2, spatial variance after removing a planar trend
    npix: int


def _detrended_var(block: np.ndarray) -> tuple[float, float, int]:
    """Mean and variance after removing a best-fit plane (vignetting / screen falloff),
    with 5-sigma clipping of outliers (hot pixels, dust)."""
    h, w = block.shape
    yy, xx = np.mgrid[0:h, 0:w]
    A = np.column_stack([np.ones(block.size), xx.ravel() - w / 2, yy.ravel() - h / 2])
    z = block.ravel()
    keep = np.ones(z.size, bool)
    for _ in range(3):
        coef, *_ = np.linalg.lstsq(A[keep], z[keep], rcond=None)
        res = z - A @ coef
        sd = res[keep].std()
        if sd < 1e-6:
            break
        new = np.abs(res) < 5 * sd
        if new.sum() == keep.sum():
            break
        keep = new
    return float(z[keep].mean()), float(res[keep].var(ddof=3)), int(keep.sum())


def measure_frame(fr: RawFrame, grid: ChartGrid, fidx: int, sat: Saturation):
    """Per-patch, per-colour mean and noise. Also returns the black-subtracted pixel blocks
    {(row, col, *plane key): float32} of unclipped patches for the bracket-pair check."""
    out = []
    blocks = {}
    plane_min = {}
    # clipping threshold per colour in this frame's raw values (black can vary per frame)
    clip_raw = fr.black + sat.reject
    for (r, c), (x0, x1, y0, y1) in grid.boxes.items():
        per_color: dict[str, list] = {}
        patch_blocks = {}
        reject = False
        for key, ci, i, j, n, p in fr.planes():
            ys0, ys1 = max(math.ceil((y0 - i) / n), 0), min(math.floor((y1 - i) / n), p.shape[0])
            xs0, xs1 = max(math.ceil((x0 - j) / n), 0), min(math.floor((x1 - j) / n), p.shape[1])
            if ys1 - ys0 < 8 or xs1 - xs0 < 8:
                continue
            blk = p[ys0:ys1, xs0:xs1]
            # clipping at the top: any meaningful fraction at/near the white point
            if (blk >= clip_raw[ci]).mean() > 1e-4:
                reject = True
                break
            if key not in plane_min:
                plane_min[key] = int(p.min())
            # clipping at the bottom (cameras that clip at black): many pixels at floor
            floor_frac = (blk <= plane_min[key]).mean()
            m, v, k = _detrended_var(blk.astype(np.float64))
            per_color.setdefault(base_color(fr.colors[ci]), []).append(
                (m - fr.black[ci], v, k, floor_frac))
            if floor_frac <= 0.005:
                patch_blocks[(r, c, *key)] = blk.astype(np.float32) - np.float32(fr.black[ci])
        if reject:
            continue
        blocks.update(patch_blocks)
        for col, items in per_color.items():
            k = np.array([t[2] for t in items], float)
            m = float(np.average([t[0] for t in items], weights=k))
            v = float(np.average([t[1] for t in items], weights=k))
            if max(t[3] for t in items) > 0.005:
                continue
            if m + 4 * math.sqrt(max(v, 0)) >= sat.dn:
                continue
            out.append(PatchStat(fidx, r, c, col, m, v, int(k.sum())))
    return out, blocks


def bracket_pair(prev: dict, cur: dict):
    """Compare two bracketed frames of the same chart.

    The measured exposure ratio K = sum(cur means) / sum(prev means) over shared patches.
    D = cur - K * prev cancels everything that scales with exposure (chart / monitor
    texture, PRNU, vignetting), leaving temporal noise:
        var(D) = var_t(S_cur) + K^2 var_t(S_prev).
    Returns (log2 K, rows of (S_prev, S_cur, K, var(D)))."""
    keys = [k for k in prev if k in cur and prev[k].shape == cur[k].shape]
    means = {k: (float(prev[k].mean()), float(cur[k].mean())) for k in keys}
    use = [k for k in keys if means[k][0] > 5]
    if len(use) < 3:
        return float("nan"), []
    K = sum(means[k][1] for k in use) / sum(means[k][0] for k in use)
    rows = []
    for k in keys:
        d = cur[k].astype(np.float64) - K * prev[k]
        _, vd, _ = _detrended_var(d)
        rows.append((means[k][0], means[k][1], K, vd))
    return math.log2(K), rows


def fit_pairs(rows) -> tuple[float, float]:
    """Fit var(D) = read^2 (1 + K^2) + (S_cur + K^2 S_prev) / gain  (relative least squares,
    MAD outlier rejection). Returns (read noise DN, gain e-/DN) or nans."""
    if len(rows) < 8:
        return float("nan"), float("nan")
    si, sj, K, vd = np.array(rows).T
    keep = (si > 0.2) & (vd > 0)
    sol = None
    for _ in range(5):
        if keep.sum() < 8:
            break
        A = np.column_stack([1 + K ** 2, sj + K ** 2 * si])
        sol, *_ = np.linalg.lstsq(A[keep] / vd[keep, None], np.ones(keep.sum()), rcond=None)
        pred = A @ sol
        with np.errstate(invalid="ignore", divide="ignore"):
            r = np.log(vd / pred)
        mad = np.median(np.abs(r[keep])) * 1.4826
        new = (si > 0.2) & (vd > 0) & np.isfinite(r) & (np.abs(r) < max(4 * mad, 0.1))
        if (new == keep).all():
            break
        keep = new
    if sol is None or sol[0] <= 0 or sol[1] <= 0:
        return float("nan"), float("nan")
    return math.sqrt(sol[0]), 1.0 / sol[1]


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


def _clip_plateau(fr: RawFrame) -> float | None:
    """Raw value of a sharp clipping plateau: a value far more common than most, with almost
    no pixels above it (most cameras). None if there isn't one."""
    white = fr.white
    sub = fr.raw[::3, ::3].ravel()
    vals, counts = np.unique(sub[sub > 0.5 * white], return_counts=True)
    if vals.size:
        big = counts > max(1e-3 * sub.size, 20 * np.median(counts))
        # a clip is the top of the data: almost nothing above it. This rejects the periodic
        # histogram spikes of processed DNGs (iPhone) and the peak of soft clipping (Foveon)
        above = (counts.sum() - np.cumsum(counts)) / sub.size
        idx = np.nonzero(big & (above < 5e-3))[0]
        if idx.size:
            return float(min(vals[idx[-1]], white))
    return None


def _clip_by_linearity(hi: RawFrame, lo: RawFrame):
    """Soft clipping (clipped pixels spread over a range of values, e.g. Sigma Foveon):
    compare the most exposed frame with the next one. Unclipped areas scale with the
    exposure ratio K, clipped ones don't. Works on 4x4-pixel block means so noise and
    sub-pixel movement don't matter. Returns (level, reject) per colour index in DN above
    black, or None if nothing clips."""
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
    if np.isnan(level).all():
        return None
    # a colour that never clipped shares the others' clip point
    level[np.isnan(level)] = np.nanmedian(level)
    reject[np.isnan(reject)] = np.nanmedian(reject)
    return level, reject


def measure_saturation(metas: list[FrameMeta]) -> Saturation:
    """Clipping point of one ISO, from its most exposed frame (metas sorted by exposure):
    a sharp clipping plateau if there is one, else soft clipping found by comparing with the
    next frame, else the metadata white level."""
    hi = load_raw(metas[-1])
    max_dn = float(max(np.max(p) - hi.black[ci] for _, ci, *_, p in hi.planes()))
    raw = _clip_plateau(hi)
    if raw is not None:
        level = raw - hi.black
        return Saturation(level, level - 2, "observed clipping plateau", max_dn)
    if len(metas) > 1:
        found = _clip_by_linearity(hi, load_raw(metas[-2]))
        if found is not None:
            return Saturation(*found, "observed clipping (frames stop scaling)", max_dn)
    level = hi.white - hi.black
    return Saturation(level, level - 2, "metadata white level (nothing clips)", max_dn)


def share_saturation(sats: dict[int, Saturation]) -> dict[int, str]:
    """ISOs whose brightest frame doesn't clip fall back to the metadata white level. If
    other ISOs of the same camera clip well below it (>5%), that white level is evidently
    wrong for this camera (LibRaw guesses it for some formats), so use the clip point those
    ISOs measured instead. Returns a warning per changed ISO."""
    measured = {i: s for i, s in sats.items() if s.source.startswith("observed")}
    notes = {}
    if not measured:
        return notes
    shared = np.median([s.level for s in measured.values()], axis=0)
    shared_rej = np.median([s.reject for s in measured.values()], axis=0)
    for iso, s in sats.items():
        if iso in measured or not float(np.min(shared)) < 0.95 * s.dn:
            continue
        if s.max_dn > float(np.max(shared)):
            continue                  # this ISO reached above it, so it isn't the clip
        from_isos = ", ".join(str(i) for i in sorted(measured))
        sats[iso] = Saturation(shared.copy(), shared_rej.copy(), f"clipping measured at ISO {from_isos}",
                               s.max_dn)
        notes[iso] = (f"brightest frame doesn't clip and the metadata white level "
                      f"({s.dn:.0f} DN above black) is contradicted by the clipping measured at "
                      f"ISO {from_isos}; using that ({float(np.min(shared)):.0f} DN)")
    return notes


# --------------------------------------------------------------------------- noise model

@dataclass
class NoiseFit:
    read_var: float       # DN^2
    inv_gain: float       # DN per electron  (shot-noise slope)
    prnu: float           # fractional
    ok: bool

    def var(self, s):
        s = np.asarray(s, float)
        return self.read_var + self.inv_gain * s + (self.prnu * s) ** 2

    def snr(self, s):
        s = np.asarray(s, float)
        return s / np.sqrt(self.var(s))

    @property
    def read_noise(self) -> float:
        return math.sqrt(self.read_var)

    @property
    def gain_e_per_dn(self) -> float:
        return 1.0 / self.inv_gain if self.inv_gain > 0 else float("nan")

    def signal_at_snr(self, t: float) -> float:
        """Solve s / sqrt(var(s)) = t for s (smallest positive root)."""
        a = 1 - t * t * self.prnu ** 2
        b = -t * t * self.inv_gain
        c = -t * t * self.read_var
        if a <= 0:
            return float("nan")   # PRNU caps SNR below t
        return (-b + math.sqrt(b * b - 4 * a * c)) / (2 * a)


def fit_noise(s: np.ndarray, v: np.ndarray) -> NoiseFit:
    good = (s > 0.5) & (v > 0)
    s, v = s[good], v[good]
    if s.size < 6:
        return NoiseFit(float("nan"), float("nan"), float("nan"), False)
    x0 = np.log([max(v.min(), 1e-3), max(np.median(v / s), 1e-6), 1e-6])

    def resid(x):
        a, k, p2 = np.exp(x)
        return np.log(a + k * s + p2 * s * s) - np.log(v)

    r = least_squares(resid, x0, loss="soft_l1", f_scale=0.1)
    a, k, p2 = np.exp(r.x)
    return NoiseFit(float(a), float(k), float(math.sqrt(p2)), bool(r.success))


# --------------------------------------------------------------------------- per-ISO run

@dataclass
class IsoResult:
    iso: int
    frames: list[FrameMeta]
    rel_ev: list[float]             # from EXIF, relative to reference frame
    measured_ev: list[float]        # from overlapping patches (nan where not measurable)
    ref_index: int
    sat_dn: float
    stats: list[PatchStat]
    fit: NoiseFit
    channel_gain: dict[str, float]
    edr: float
    pdr: float
    edr_measured: float             # direct SNR=1 crossing from data (nan if not reached)
    read_extrapolated: bool
    pair_read: float                # bracket-pair (texture-free) cross-check
    pair_gain: float
    warnings: list[str]
    black: float = float("nan")     # black level (DN, median over CFA channels)
    sat_source: str = ""            # how the saturation level was found


def analyse_iso(iso: int, metas: list[FrameMeta], margin: float, debug_dir: Path | None,
                camera_dir: Path, sat: Saturation, sat_note: str | None = None) -> IsoResult:
    warnings = [n for m in metas for n in m.notes]      # exposure.md overrides
    if sat_note:
        warnings.append(sat_note)
    metas = sorted(metas, key=lambda m: m.ev)
    evs = np.array([m.ev for m in metas])
    ref = int(np.argsort(evs)[(len(evs) - 1) // 2])          # median exposure = 0 EV
    rel_ev = [float(e - evs[ref]) for e in evs]
    apertures = {m.f_number for m in metas}
    print(f"  ISO {iso}: {len(metas)} frames, bracket "
          f"{min(rel_ev):+.2f} .. {max(rel_ev):+.2f} EV "
          f"(shutter {', '.join(_fmt_t(m.exposure_time) for m in metas)}; "
          f"f/{', f/'.join(f'{a:g}' for a in sorted(apertures))})")

    ref_frame = load_raw(metas[ref])
    ref_flip = ref_frame.flip
    det, scale = detection_image(ref_frame)
    grid = build_grid(det, scale, margin)
    if ref_flip:
        print(f"         raw data rotated into display orientation (LibRaw flip {ref_flip})")
    if grid.renumbered:
        print(f"         chart appears {grid.renumbered}; patches renumbered to match DR_Grid")
    if ref_frame.layered:
        print(f"         stacked-layer (Foveon) sensor: {len(ref_frame.colors)} layers measured "
              f"as separate channels")
    black = float(np.median(ref_frame.black))
    del ref_frame
    if debug_dir is not None:
        save_debug(det, grid, debug_dir / f"iso_{iso}_patches.jpg", iso)
    sat_dn = sat.dn
    if not sat.source.startswith("observed clipping plateau"):
        print(f"         saturation {sat_dn:.0f} DN above black: {sat.source}")

    # Frames one at a time (darkest first); keep the previous frame's blocks for the pair check
    stats, pair_rows, steps, prev = [], [], [], None
    border_blacks, libraw_black = [], None
    for fi, m in enumerate(metas):
        fr = load_raw(m)
        if fr.flip != ref_flip:
            raise AnalysisError(
                f"{m.path.name} has orientation flag {fr.flip} but the reference frame "
                f"{metas[ref].path.name} has {ref_flip}. The camera's orientation sensor "
                "changed within the bracket, so the frames don't line up. Re-shoot, or keep "
                "the camera level so every frame records the same orientation.")
        st, blocks = measure_frame(fr, grid, fi, sat)
        if fr.libraw_black is not None:
            border_blacks.append(float(np.median(fr.black)))
            libraw_black = float(np.median(fr.libraw_black))
        del fr
        stats += st
        if prev is not None:
            step, rows = bracket_pair(prev, blocks)
            steps.append(step)
            pair_rows += rows
        prev = blocks
    del prev, blocks
    if border_blacks:
        rng = (f"{min(border_blacks):.0f}" if max(border_blacks) - min(border_blacks) < 1
               else f"{min(border_blacks):.0f}-{max(border_blacks):.0f}")
        print(f"         black level {rng} DN from the sensor's masked border, per frame "
              f"(LibRaw reports {libraw_black:.0f} DN)")
    # measured exposure of each frame relative to the reference, chained through the steps
    cum = np.concatenate([[0.0], np.cumsum(steps)]) if steps else np.zeros(1)
    measured = list(cum - cum[ref]) if np.isfinite(cum).all() else [float("nan")] * len(metas)
    pair_read, pair_gain = fit_pairs(pair_rows)

    s = np.array([st.mean for st in stats])
    v = np.array([st.var for st in stats])
    fit = fit_noise(s, v)
    if not fit.ok or not np.isfinite(fit.read_var):
        raise AnalysisError(f"ISO {iso}: noise model fit failed ({len(stats)} valid patches).")

    channel_gain = {}
    for col in sorted({st.color for st in stats}):
        sel = np.array([st.color == col for st in stats])
        if sel.sum() >= 8:
            channel_gain[col] = fit_noise(s[sel], v[sel]).gain_e_per_dn
    g = [x for x in channel_gain.values() if np.isfinite(x)]
    if len(g) > 1 and (max(g) / min(g) > 1.2):
        warnings.append("per-channel gains differ by >20% (camera may scale channels "
                        "digitally; pooled fit may be biased)")

    edr = math.log2(sat_dn / fit.read_noise)
    diag = math.hypot(*frames_px(metas))
    t = PDR_SNR * COC_DIVISOR / diag          # per-pixel SNR equivalent to SNR 20 at the CoC
    s20 = fit.signal_at_snr(t)
    pdr = math.log2(sat_dn / s20) if s20 > 0 else float("nan")

    # direct (model-free) SNR = 1 crossing if the data reach that low
    order = np.argsort(s)
    snr = s[order] / np.sqrt(v[order])
    edr_measured = float("nan")
    if snr.size and snr.min() < 1 < snr.max():
        k = int(np.argmax(snr >= 1))
        if k > 0:
            x0, x1 = math.log2(max(s[order][k - 1], 1e-6)), math.log2(s[order][k])
            y0, y1 = snr[k - 1], snr[k]
            sx = 2 ** (x0 + (1 - y0) * (x1 - x0) / (y1 - y0))
            edr_measured = math.log2(sat_dn / sx)

    read_extrapolated = v.min() > 2.0 * fit.read_var
    if read_extrapolated:
        warnings.append("darkest patch is well above the read-noise floor; read noise "
                        "(and EDR) are extrapolated from the model")
    for e, m, meta in zip(rel_ev, measured, metas):
        if np.isfinite(m) and abs(m - e) > 0.35:
            warnings.append(f"{meta.path.name}: EXIF bracket {e:+.2f} EV but measured "
                            f"{m:+.2f} EV (monitor flicker, shutter error or movement?)")
    if np.isfinite(pair_read) and np.isfinite(pair_gain):
        dr_ = abs(pair_read / fit.read_noise - 1)
        dg_ = abs(pair_gain / fit.gain_e_per_dn - 1)
        if dr_ > 0.10 or dg_ > 0.10:
            warnings.append(f"bracket-pair check disagrees with the main fit (read "
                            f"{pair_read:.2f} vs {fit.read_noise:.2f} DN, gain "
                            f"{pair_gain:.3f} vs {fit.gain_e_per_dn:.3f} e-/DN): chart texture or "
                            "camera movement between frames may bias the result")
    else:
        warnings.append("bracket-pair check could not be computed")

    res = IsoResult(iso, metas, rel_ev, measured, ref, sat_dn, stats, fit, channel_gain,
                    edr, pdr, edr_measured, read_extrapolated, pair_read, pair_gain, warnings,
                    black, sat.source)
    print(f"         {len(stats)} patch measurements | read {fit.read_noise:.2f} DN | "
          f"gain {fit.gain_e_per_dn:.3f} e-/DN | sat {sat_dn:.0f} DN | "
          f"EDR {edr:.2f} EV | PDR {pdr:.2f} EV")
    print(f"         measured bracket {', '.join(f'{x:+.2f}' for x in measured)} EV | "
          f"pair check: read {pair_read:.2f} DN, gain {pair_gain:.3f} e-/DN")
    for w in warnings:
        print(f"         WARNING: {w}")
    return res


_PX_CACHE: dict[Path, tuple[int, int]] = {}


def frames_px(metas: list[FrameMeta]) -> tuple[int, int]:
    p = metas[0].path
    if p not in _PX_CACHE:
        with rawpy.imread(str(p)) as r:
            s = r.sizes
            _PX_CACHE[p] = (s.crop_width or s.width, s.crop_height or s.height)
    return _PX_CACHE[p]


def _fmt_t(t: float) -> str:
    return f"{t:g}s" if t >= 0.3 else f"1/{round(1 / t)}"


# --------------------------------------------------------------------------- output

def save_debug(det, grid: ChartGrid, path: Path, iso: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    hi = np.percentile(det, 99.5)
    img = (np.clip(det / hi, 0, 1) ** (1 / 2.2) * 255).astype(np.uint8)
    img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    t = np.linspace(0, 1, 100)
    lines = [(t * GRID_COLS, np.full_like(t, k)) for k in range(GRID_ROWS + 1)]
    lines += [(np.full_like(t, k), t * GRID_ROWS) for k in range(GRID_COLS + 1)]
    for u, v in lines:          # nominal grid on the detected (curved) chart outline
        x, y = grid.to_img(u, v)
        cv2.polylines(img, [np.stack([x, y], 1).astype(np.int32).reshape(-1, 1, 2)], False,
                      (0, 200, 255), 1, cv2.LINE_AA)
    for (r, c), (x0, x1, y0, y1) in grid.boxes.items():
        p0 = (int(x0 / grid.scale), int(y0 / grid.scale))
        p1 = (int(x1 / grid.scale), int(y1 / grid.scale))
        cv2.rectangle(img, p0, p1, (60, 220, 60), 2)
        cv2.putText(img, str(r * GRID_COLS + c), (p0[0] + 4, p0[1] + 18),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (60, 220, 60), 1, cv2.LINE_AA)
    cv2.putText(img, f"ISO {iso} - reference frame", (10, img.shape[0] - 12),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 200, 255), 2, cv2.LINE_AA)
    cv2.imwrite(str(path), img)


def _style(ax):
    ax.set_facecolor(SURFACE)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(AXIS_C)
    ax.tick_params(colors=MUTED, labelcolor=INK_2, labelsize=9)
    ax.grid(True, color=GRID_C, linewidth=0.6)
    ax.set_axisbelow(True)


def _iso_colors(n):
    idx = np.linspace(0, len(SEQ_BLUE) - 1, n).round().astype(int)
    return [SEQ_BLUE[i] for i in idx]


def _full_stop(iso: int) -> bool:
    """True for ISOs on the full-stop scale (100, 200, 400, ... 12800, 25600, also 50, 64...)."""
    x = math.log2(iso / 100)
    return abs(x - round(x)) < 0.05


def plot_results(results: list[IsoResult], camera_dir: Path, out_path: Path):
    """Figure that scales with the number of ISOs: two noise panels, a full-width DR-vs-ISO
    panel, and a full-width table that grows one row per ISO. With more than 10 ISOs the
    per-series legends become a single ISO colour bar and only full-stop ISOs are labelled."""
    from matplotlib.cm import ScalarMappable
    from matplotlib.colors import BoundaryNorm, ListedColormap

    meta0 = results[0].frames[0]
    w, h = frames_px(results[0].frames)
    diag = math.hypot(w, h)
    t_pdr = PDR_SNR * COC_DIVISOR / diag
    n = len(results)
    many = n > 10
    colors = _iso_colors(n)
    markers = {"R": "o", "G": "s", "B": "^", "L": "o"}
    isos = np.array([r.iso for r in results])
    labelled = {i for i in isos if _full_stop(i)} | {isos[0], isos[-1]} if many else set(isos)

    # Heights in inches: header, noise panels, DR panel, table (grows per ISO), notes
    row_in = 0.27
    heights = [5.6, 4.0, row_in * (n + 1.6), 1.45]
    gaps = 1.0 + 0.75 + 0.55 + 0.25          # header + space under each row
    fig_h = sum(heights) + gaps
    fig = plt.figure(figsize=(16, fig_h), facecolor=SURFACE)
    gs = fig.add_gridspec(4, 2, height_ratios=heights, hspace=0.0, wspace=0.2,
                          left=0.06, right=0.94 if many else 0.98,
                          top=1 - 1.0 / fig_h, bottom=0.2 / fig_h)
    # explicit vertical gaps: shrink each axes row from the top
    ax_snr, ax_noise = fig.add_subplot(gs[0, 0]), fig.add_subplot(gs[0, 1])
    ax_dr = fig.add_subplot(gs[1, :])
    ax_tab = fig.add_subplot(gs[2, :])
    ax_notes = fig.add_subplot(gs[3, :])
    for ax, gap in ((ax_snr, 0.75), (ax_noise, 0.75), (ax_dr, 0.55), (ax_tab, 0.25)):
        p = ax.get_position()
        ax.set_position([p.x0, p.y0 + gap / fig_h, p.width, p.height - gap / fig_h])
    for ax in (ax_snr, ax_noise, ax_dr):
        _style(ax)

    for res, col in zip(results, colors):
        s = np.array([st.mean for st in res.stats])
        v = np.array([st.var for st in res.stats])
        for ch in sorted({st.color for st in res.stats}):
            sel = np.array([st.color == ch for st in res.stats]) & (s > 0)
            ax_snr.scatter(np.log2(s[sel] / res.sat_dn), s[sel] / np.sqrt(v[sel]),
                           s=6 if many else 9, color=col, marker=markers.get(ch, "o"),
                           alpha=0.45 if many else 0.55, linewidths=0)
            ax_noise.scatter(s[sel], np.sqrt(v[sel]), s=6 if many else 9, color=col,
                             marker=markers.get(ch, "o"), alpha=0.45 if many else 0.55,
                             linewidths=0)
        xs = np.logspace(math.log10(max(res.fit.read_noise * 0.05, 1e-2)),
                         math.log10(res.sat_dn), 300)
        lw = 1.4 if many else 2
        ax_snr.plot(np.log2(xs / res.sat_dn), res.fit.snr(xs), color=col, lw=lw,
                    label=f"ISO {res.iso}")
        ax_noise.plot(xs, np.sqrt(res.fit.var(xs)), color=col, lw=lw, label=f"ISO {res.iso}")

    ax_snr.set_yscale("log")
    ax_snr.axhline(1, color=INK_2, lw=1, ls="--")
    ax_snr.axhline(t_pdr, color=INK_2, lw=1, ls=":")
    xl = ax_snr.get_xlim()
    ax_snr.set_xlim(max(xl[0], -18), 0.3)
    ax_snr.set_ylim(0.1, None)
    box = dict(facecolor=SURFACE, edgecolor="none", alpha=0.85, pad=1.5)
    # labels sit at the right end, where every curve is well above both floors
    ax_snr.text(-0.2, 0.92, "SNR = 1  (engineering DR floor)", color=INK_2, fontsize=8.5,
                va="top", ha="right", bbox=box, zorder=5)
    ax_snr.text(-0.2, t_pdr * 0.92,
                f"SNR = {t_pdr:.2f} per pixel  =  SNR {PDR_SNR:g} at CoC (diag/{COC_DIVISOR:g})"
                "\n(photographic DR floor)", color=INK_2, fontsize=8.5, va="top", ha="right",
                bbox=box, zorder=5)
    ax_snr.set_xlabel("Signal relative to saturation (EV)", color=INK_2)
    ax_snr.set_ylabel("Per-pixel SNR", color=INK_2)
    ax_snr.set_title("SNR vs. signal  (points: patches, lines: noise model)",
                     color=INK, fontsize=11, loc="left")

    ax_noise.set_xscale("log")
    ax_noise.set_yscale("log")
    ax_noise.set_xlabel("Signal above black (DN)", color=INK_2)
    ax_noise.set_ylabel("Noise σ (DN)", color=INK_2)
    ax_noise.set_title("Noise vs. signal   (marker: ○ R  □ G  △ B)",
                       color=INK, fontsize=11, loc="left")

    if many:
        # one ordered colour bar instead of two 20+ entry legends
        sm = ScalarMappable(norm=BoundaryNorm(np.arange(n + 1) - 0.5, n),
                            cmap=ListedColormap(colors))
        p = ax_noise.get_position()
        cax = fig.add_axes([p.x1 + 0.008, p.y0, 0.011, p.height])
        cb = fig.colorbar(sm, cax=cax)
        idx = [k for k, i in enumerate(isos) if i in labelled]
        cb.set_ticks(idx)
        cb.set_ticklabels([str(isos[k]) for k in idx])
        cb.ax.tick_params(labelsize=8.5, colors=MUTED, labelcolor=INK_2, length=0)
        cb.outline.set_visible(False)
        cb.set_label("ISO", color=INK_2)
    else:
        for ax in (ax_snr, ax_noise):
            ax.legend(frameon=False, fontsize=8.5, loc="upper left", labelcolor=INK_2,
                      ncol=2 if n > 5 else 1)

    edr = np.array([r.edr for r in results])
    pdr = np.array([r.pdr for r in results])
    ms = 6 if many else 8
    ax_dr.plot(isos, edr, color=SERIES_1, lw=2, marker="o", ms=ms, label="Engineering DR",
               mec=SURFACE, mew=1.5)
    ax_dr.plot(isos, pdr, color=SERIES_2, lw=2, marker="o", ms=ms, label="Photographic DR",
               mec=SURFACE, mew=1.5)
    for x, ye, yp in zip(isos, edr, pdr):
        if x not in labelled:
            continue
        ax_dr.annotate(f"{ye:.1f}", (x, ye), textcoords="offset points", xytext=(0, 9),
                       ha="center", fontsize=8.5, color=INK_2)
        ax_dr.annotate(f"{yp:.1f}", (x, yp), textcoords="offset points", xytext=(0, -16),
                       ha="center", fontsize=8.5, color=INK_2)
    ax_dr.set_xscale("log", base=2)
    ax_dr.set_xticks(isos)
    ax_dr.set_xticklabels([str(i) if i in labelled else "" for i in isos])
    ax_dr.minorticks_off()
    lo = np.nanmin(pdr) if np.isfinite(pdr).any() else 0
    ax_dr.set_ylim(max(0, math.floor(lo) - 1.5), math.ceil(np.nanmax(edr)) + 1)
    ax_dr.set_xlabel("ISO" + ("   (all measured ISOs ticked; full stops labelled — every value "
                              "is in the table below and dr_summary.csv)" if many else ""),
                     color=INK_2)
    ax_dr.set_ylabel("Dynamic range (EV)", color=INK_2)
    ax_dr.set_title("Dynamic range vs. ISO", color=INK, fontsize=11, loc="left")
    ax_dr.legend(frameon=False, fontsize=9, loc="upper right", labelcolor=INK_2)

    ax_tab.axis("off")
    header = ["ISO", "Bracket EXIF (EV)", "Bracket meas. (EV)", "Read σ (DN)",
              "Gain (e⁻/DN)", "Read (e⁻)", "Full well (e⁻)", "Pair check read / gain",
              "EDR (EV)", "PDR (EV)", "Patches"]

    def pct(a, b):
        return f"{100 * (a / b - 1):+.0f}%" if np.isfinite(a) and np.isfinite(b) else "–"

    rows = []
    for r in results:
        meas = [m for m in r.measured_ev if np.isfinite(m)]
        g = r.fit.gain_e_per_dn
        rows.append([
            str(r.iso),
            f"{min(r.rel_ev):+.1f} … {max(r.rel_ev):+.1f}  ({len(r.frames)})",
            f"{min(meas):+.1f} … {max(meas):+.1f}" if len(meas) > 1 else "–",
            f"{r.fit.read_noise:.2f}" + ("*" if r.read_extrapolated else ""),
            f"{g:.3f}",
            f"{r.fit.read_noise * g:.2f}",
            f"{r.sat_dn * g:,.0f}",
            f"{pct(r.pair_read, r.fit.read_noise)} / {pct(r.pair_gain, g)}",
            f"{r.edr:.2f}",
            f"{r.pdr:.2f}",
            str(len(r.stats)),
        ])
    tab = ax_tab.table(cellText=rows, colLabels=header, cellLoc="center", bbox=[0, 0, 1, 1],
                       colWidths=[0.06, 0.13, 0.12, 0.08, 0.09, 0.08, 0.1, 0.13, 0.07, 0.07,
                                  0.07])
    tab.auto_set_font_size(False)
    tab.set_fontsize(9)
    for (ri, ci), cell in tab.get_celld().items():
        cell.set_edgecolor(GRID_C)
        cell.set_facecolor(SURFACE)
        cell.set_text_props(color=INK_2 if ri == 0 else INK, weight="bold" if ri == 0 else None)

    ax_notes.axis("off")
    notes = [
        f"Sensor {w}×{h} px  ·  CoC = diagonal/{COC_DIVISOR:g} = {diag / COC_DIVISOR:.2f} px  ·  "
        f"PDR floor: SNR {PDR_SNR:g} at CoC = {t_pdr:.2f} per pixel  ·  " +
        (f"Saturation {results[0].sat_dn:.0f} DN above black ({results[0].sat_source})"
         if len({r.sat_source for r in results}) == 1
         else "Saturation differs by ISO; values and how each was found: dr_summary.csv"),
        "EDR = log2(saturation / read noise).  PDR = log2(saturation / signal at PDR floor).  "
        "Noise model: σ² = read² + S/gain + (PRNU·S)², all CFA channels pooled.",
        "Pair check: temporal-only fit from adjacent brackets (frame_j − k·frame_i cancels "
        "chart texture & PRNU); % difference vs. main fit.",
        "Data: dr_summary.csv (per ISO) and dr_patches.csv (every patch measurement) in this "
        "folder.",
    ]
    if any(r.read_extrapolated for r in results):
        notes.append("* read noise extrapolated: darkest measured patch above the noise floor.")
    warn = sum(len(r.warnings) for r in results)
    if warn:
        notes.append(f"{warn} warning(s) — see console output or the 'warnings' column of "
                     "dr_summary.csv.")
    ax_notes.text(0.0, 1.0, "\n".join(notes), transform=ax_notes.transAxes, fontsize=8.5,
                  color=INK_2, va="top", linespacing=1.6)

    name = f"{meta0.make} {meta0.model}".strip() or camera_dir.name
    fig.text(0.06, 1 - 0.42 / fig_h, f"{name} — dynamic range", fontsize=17, color=INK,
             weight="bold")
    fig.text(0.06, 1 - 0.68 / fig_h, f"{camera_dir.name}  ·  {n} ISO settings  ·  "
             f"{sum(len(r.frames) for r in results)} RAW frames  ·  "
             f"chart: DR_Grid {GRID_COLS}×{GRID_ROWS}", fontsize=10, color=INK_2)
    fig.savefig(out_path, dpi=130, facecolor=SURFACE)
    plt.close(fig)


# --------------------------------------------------------------------------- driver

def is_camera_dir(d: Path) -> bool:
    return any(p.suffix.lower() in RAW_EXTENSIONS for p in d.glob("*")) or any(
        p.suffix.lower() in RAW_EXTENSIONS for p in d.glob("*/*"))


def _num(x, fmt="{:.6g}"):
    """CSV cell for a number: empty for nan/None so spreadsheets and pandas read it as missing."""
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return ""
    return fmt.format(x) if isinstance(x, float) else x


def write_csvs(results: list[IsoResult], camera_dir: Path) -> tuple[Path, Path]:
    """dr_summary.csv: one row per ISO (model + DR). dr_patches.csv: every patch measurement,
    enough to refit the noise model or re-plot without re-reading the RAW files."""
    meta0 = results[0].frames[0]
    w, h = frames_px(results[0].frames)
    diag = math.hypot(w, h)
    t_pdr = PDR_SNR * COC_DIVISOR / diag

    summary = camera_dir / "dr_summary.csv"
    cols = ["camera_folder", "make", "model", "iso", "n_frames",
            "bracket_exif_min_ev", "bracket_exif_max_ev",
            "bracket_measured_min_ev", "bracket_measured_max_ev",
            "black_level_dn", "saturation_dn", "saturation_source", "read_noise_dn", "gain_e_per_dn", "prnu",
            "read_noise_e", "full_well_e",
            "engineering_dr_ev", "photographic_dr_ev", "engineering_dr_measured_ev",
            "pdr_signal_dn", "pdr_snr_per_pixel", "coc_divisor", "sensor_width_px",
            "sensor_height_px", "pair_read_noise_dn", "pair_gain_e_per_dn",
            "read_noise_extrapolated", "n_patch_measurements"]
    chans = sorted({c for r in results for c in r.channel_gain})
    cols += [f"gain_{c}_e_per_dn" for c in chans] + ["warnings"]
    with open(summary, "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(cols)
        for r in results:
            meas = [m for m in r.measured_ev if math.isfinite(m)]
            g = r.fit.gain_e_per_dn
            wr.writerow([
                camera_dir.name, meta0.make, meta0.model, r.iso, len(r.frames),
                _num(min(r.rel_ev)), _num(max(r.rel_ev)),
                _num(min(meas)) if meas else "", _num(max(meas)) if meas else "",
                _num(r.black), _num(r.sat_dn), r.sat_source, _num(r.fit.read_noise), _num(g),
                _num(r.fit.prnu), _num(r.fit.read_noise * g), _num(r.sat_dn * g),
                _num(r.edr), _num(r.pdr), _num(r.edr_measured),
                _num(r.fit.signal_at_snr(t_pdr)), _num(t_pdr), _num(float(COC_DIVISOR)),
                w, h, _num(r.pair_read), _num(r.pair_gain),
                int(r.read_extrapolated), len(r.stats),
                *[_num(r.channel_gain.get(c, float("nan"))) for c in chans],
                " | ".join(r.warnings),
            ])

    patches = camera_dir / "dr_patches.csv"
    with open(patches, "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(["iso", "file", "exposure_time_s", "f_number", "rel_ev_exif",
                     "rel_ev_measured", "is_reference_frame", "patch_row", "patch_col",
                     "patch_index", "color", "mean_dn", "variance_dn2", "noise_dn", "snr",
                     "signal_rel_saturation_ev", "n_pixels"])
        for r in results:
            for st in r.stats:
                fm = r.frames[st.frame]
                sd = math.sqrt(st.var) if st.var > 0 else float("nan")
                wr.writerow([
                    r.iso, fm.path.name, _num(fm.exposure_time), _num(fm.f_number),
                    _num(r.rel_ev[st.frame]), _num(r.measured_ev[st.frame]),
                    int(st.frame == r.ref_index), st.row, st.col,
                    st.row * GRID_COLS + st.col, st.color, _num(st.mean),
                    _num(st.var), _num(sd), _num(st.mean / sd if sd > 0 else float("nan")),
                    _num(math.log2(st.mean / r.sat_dn)) if st.mean > 0 else "",
                    st.npix,
                ])
    return summary, patches


def run_camera(camera_dir: Path, margin: float, debug: bool) -> Path:
    print(f"\n=== {camera_dir} ===")
    groups = discover(camera_dir)
    debug_dir = camera_dir / "debug" if debug else None
    sats = {iso: measure_saturation(sorted(metas, key=lambda m: m.ev))
            for iso, metas in groups.items()}
    sat_notes = share_saturation(sats)
    results = [analyse_iso(iso, metas, margin, debug_dir, camera_dir, sats[iso],
                           sat_notes.get(iso))
               for iso, metas in groups.items()]
    summary, patches = write_csvs(results, camera_dir)
    out = camera_dir / "dr_results.png"
    try:
        plot_results(results, camera_dir, out)
    except OSError as e:
        raise AnalysisError(f"could not write {out} ({e.strerror}); it is probably open in "
                            f"another program. Close it and re-run. The CSVs were written: "
                            f"{summary}, {patches}") from e
    print(f"  -> {out}")
    print(f"  -> {summary}")
    print(f"  -> {patches}")
    if debug_dir:
        print(f"  -> {debug_dir}{Path('/')}iso_*_patches.jpg (patch detection overlays)")
    return out


def main(argv=None):
    global EV_STEP, COC_DIVISOR
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", type=Path,
                    help="camera folder(s) (e.g. samples/a7rv) or a parent folder of "
                         "camera folders (e.g. samples)")
    ap.add_argument("--margin", type=float, default=0.25,
                    help="fraction of each patch trimmed on every side before measuring "
                         "(default 0.25 -> central 50%%)")
    ap.add_argument("--no-debug", action="store_true",
                    help="do not write patch-detection overlay images")
    ap.add_argument("--ev-step", type=float, default=1 / 3,
                    help="camera exposure-scale step in stops used to convert nominal EXIF "
                         "shutter/aperture to exact values (default 1/3; use 0.5 for "
                         "half-stop cameras, 0 to use EXIF values as-is)")
    ap.add_argument("--coc-divisor", type=float, default=COC_DIVISOR,
                    help=f"circle of confusion = sensor diagonal / this (default {COC_DIVISOR}, "
                         "Claff's 0.030 mm on full frame)")
    args = ap.parse_args(argv)
    EV_STEP, COC_DIVISOR = args.ev_step, args.coc_divisor

    cameras = []
    for p in args.paths:
        if not p.is_dir():
            ap.error(f"{p} is not a folder")
        if any(q.is_dir() and is_camera_dir(q) and folder_iso(q) is None for q in p.iterdir()):
            cameras += sorted(q for q in p.iterdir()
                              if q.is_dir() and folder_iso(q) is None and is_camera_dir(q))
        elif is_camera_dir(p):
            cameras.append(p)
        else:
            ap.error(f"No RAW files found under {p}")

    failed = 0
    for cam in cameras:
        try:
            run_camera(cam, args.margin, not args.no_debug)
        except AnalysisError as e:
            failed += 1
            print(f"\nERROR ({cam}): {e}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

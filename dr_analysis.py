"""
Camera dynamic-range analysis from bracketed RAW shots of DR_Grid.jpg on a monitor.

Folder layout (one folder per camera, in it one per test of that camera, optional per-ISO
sub-folders):

    samples/<camera>/sample-1/<iso>/*.ARW|*.CR3|*.NEF|...
    samples/<camera>/sample-2/<iso>/...

Each sample is analyzed on its own, and the average of their results goes into the camera folder.
A camera folder without sample-N folders (samples/<camera>/<iso>/...) is analyzed as it is. RAW
files directly in a sample's folder are first moved into per-ISO sub-folders (see sort_by_iso.py).

For every ISO the script
  1. reads ISO, shutter and aperture of every file (EXIF, else LibRaw, else the ISO
     folder's exposure.md) and checks the ISO against the folder name (fails on mismatch),
  2. computes the bracket (relative EV) from shutter speed and aperture,
  3. finds the 11 x 7 patch grid on the reference (median-exposure) frame,
  4. measures mean signal and noise of every patch, per CFA color (or Foveon layer), in
     every frame directly on the un-demosaiced raw data (no resampling, no white balance),
  5. fits the sensor noise model  var(S) = read^2 + S/gain + (prnu*S)^2  (all in DN; all
     colors pooled, or for a stacked-layer sensor the mean of the per-layer models),
  6. derives
       Engineering DR  = log2(saturation / read_noise)                 (read-noise floor)
       Photographic DR = log2(saturation / S20)  where S20 is the signal at which the
                         SNR, normalized to a circle of confusion of diagonal/1442
                         (Bill Claff / photonstophotos.net definition), equals 20.

Nothing camera-specific is hard-coded: black level, white level, CFA layout and sensor
pixel dimensions come from each file through rawpy/LibRaw (black level from the masked
sensor border where that is genuine optical black); ISO, shutter and aperture from
EXIF/LibRaw, or from exposure.md for files that don't record them.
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
from scipy.optimize import least_squares, nnls  # noqa: E402

from camera_info import create_camera_json, create_general_json  # noqa: E402
from sensor_formats import handler_for  # noqa: E402
from sensor_formats.base import (AnalysisError, RawFrame, Saturation,  # noqa: E402
                                 load_libraw)

# --------------------------------------------------------------------------- constants

# Version of the analysis, written to every row of dr_summary.csv. Raise it with any change
# (here or in sensor_formats) that can alter the results: --outdated re-analyzes the cameras
# whose results an older version wrote.
__version__ = "0.1.0"

# Every RAW file extension LibRaw (and so rawpy) can decode. LibRaw identifies the format
# from the file contents, so an extension only decides which files are picked up.
RAW_EXTENSIONS = {
    ".3fr", ".ari", ".arw", ".bay", ".bmq", ".cap", ".cine", ".cr2", ".cr3", ".crw",
    ".cs1", ".dc2", ".dcr", ".dcs", ".dng", ".drf", ".eip", ".erf", ".fff", ".gpr",
    ".ia", ".iiq", ".k25", ".kc2", ".kdc", ".mdc", ".mef", ".mfw", ".mos", ".mrw",
    ".nef", ".nrw", ".obm", ".orf", ".ori", ".pef", ".ptx", ".pxn", ".qtk", ".raf",
    ".raw", ".rdc", ".rw2", ".rwl", ".rwz", ".sr2", ".srf", ".srw", ".sti", ".x3f",
}
# TIFF is only a container: most cameras' TIFFs are processed images, but some (Kodak DCS
# 520/620 generation) store their raw data in one. is_raw_file lets LibRaw tell them apart.
TIFF_EXTENSIONS = {".tif", ".tiff"}
EXPOSURE_SHEET = "exposure.md"   # per-folder exposure table for files without metadata
SAMPLE_SPREAD = 0.25    # EV: samples of one camera whose EDR or PDR differ by more get a warning

GRID_COLS = 11          # DR_Grid.jpg layout
GRID_ROWS = 7
COC_DIVISOR = 1442      # Claff: CoC 0.030 mm on a 43.27 mm full-frame diagonal, scaled with
                        # sensor size -> CoC = diagonal / 1442 (resolution-normalized)
PDR_SNR = 20.0          # Claff: photographic DR low end is SNR 20 at the CoC
DETECT_WIDTH = 1600     # working width of the chart-detection image
EV_STEP = 1 / 3         # camera exposure-scale step used to de-nominalize EXIF (--ev-step)

# Plot styling; the sequential blue ramp colors ISOs in order
SEQ_BLUE = ["#86b6ef", "#6da7ec", "#5598e7", "#3987e5", "#2a78d6",
            "#256abf", "#1c5cab", "#184f95", "#104281", "#0d366b"]
SERIES_1, SERIES_2 = "#2a78d6", "#eb6834"
INK, INK_2, MUTED, GRID_C, AXIS_C, SURFACE = (
    "#0b0b0b", "#52514e", "#898781", "#e1e0d9", "#c3c2b7", "#fcfcfb")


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


def sample_number(folder: Path) -> int | None:
    """N of a 'sample-N' folder (one test of a camera), else None."""
    m = re.fullmatch(r"(?i)sample[\s_-]*(\d+)", folder.name.strip())
    return int(m.group(1)) if m else None


def sample_dirs(camera_dir: Path) -> list[Path]:
    """The camera folder's sample-N folders by number; empty if it has its ISO folders directly
    in the camera folder."""
    return sorted((d for d in camera_dir.iterdir() if d.is_dir() and sample_number(d) is not None),
                  key=lambda d: (sample_number(d), d.name))


def camera_label(camera_dir: Path) -> str:
    """Folder name for the outputs, with the camera's in front for a sample-N folder."""
    d = camera_dir.resolve()
    return f"{d.parent.name}/{d.name}" if sample_number(d) is not None else camera_dir.name


def is_raw_file(path: Path) -> bool:
    """A file to analyse: any RAW extension, or a TIFF that holds raw sensor data. LibRaw
    identifies a TIFF by its contents and refuses processed images (the RD3000's and the
    S1 Pro's TIFFs, for example), so a TIFF counts as raw if LibRaw opens it."""
    ext = path.suffix.lower()
    if ext in RAW_EXTENSIONS:
        return True
    if ext not in TIFF_EXTENSIONS or not path.is_file():
        return False
    try:
        with rawpy.imread(str(path)):
            return True
    except rawpy.LibRawError:
        return False


def discover(camera_dir: Path) -> dict[int, list[FrameMeta]]:
    """Return {iso: [frames]} after checking each frame's ISO against its folder name."""
    files = sorted(p for p in camera_dir.rglob("*") if is_raw_file(p))
    if not files:
        tifs = [p for p in camera_dir.rglob("*") if p.suffix.lower() in TIFF_EXTENSIONS]
        if tifs:
            raise AnalysisError(
                f"{camera_dir} holds only TIFF images ({len(tifs)} files), no RAW files. "
                "LibRaw doesn't recognize them as raw data: they are processed images "
                "(demosaiced, usually 8-bit, black clipped), so dynamic range can't be "
                "measured from them.")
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

def load_raw(meta: FrameMeta) -> RawFrame:
    """Load the visible raw data, rotated into the orientation the camera recorded.
    Formats with a module in sensor_formats/ are loaded by it; everything else through
    LibRaw (sensor_formats.base.load_libraw)."""
    handler = handler_for(meta.path)
    if handler is None:
        return load_libraw(meta)
    frame = handler.load_raw(meta)
    _PX_CACHE[meta.path] = frame.sensor_px
    return frame


def base_color(name: str) -> str:
    """'G2' -> 'G' (the second green of an RGBG mosaic is the same color); Foveon
    'layer1'..'layer3' are distinct colors and stay as they are."""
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

    The white border is the brightest thing on the monitor, so the edge is the *last* rise
    to a new brightest level before the first large fall (the bezel) or the end of the
    profile. Rises between chart rows are always followed by further rises, so they are
    skipped."""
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
    (x for left/right, y for top/bottom) toward `side`."""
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
    has to cover the image center. A rough pass along lines near the center gives the
    chart's extent; pass 1 then scans the central 60% of each side and fits straight lines;
    pass 2 rescans the full side near that line and fits robust quadratics to follow lens
    distortion. Steps are judged by their size in stops, not their steepness, so a
    defocused chart works. Returns (edges, corners)."""
    h, w = det.shape
    hi = np.percentile(det, 99.5)
    if hi <= 0:
        raise AnalysisError("Reference frame is black; cannot locate the chart.")
    L = np.log2(np.maximum(cv2.GaussianBlur(det, (0, 0), 1.5), hi * 1e-4))

    # Rough extent: lines through (and just around) the image center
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
                "image center, with the white border visible on all four sides of the grid.")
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


def _subtract_plane(z: np.ndarray, keep: np.ndarray | None = None) -> np.ndarray:
    """z (2-D float64) minus its least-squares plane a + b*x + c*y, fitted to the pixels
    where `keep` is True (every pixel if None) and subtracted from all of them. The 3x3
    normal equations are built from row and column sums, so no N x 3 design matrix is
    needed: the same plane as lstsq to rounding error, several times faster on the large
    patch blocks of high-resolution sensors."""
    h, w = z.shape
    x, y = np.arange(w) - w / 2, np.arange(h) - h / 2      # centered: well conditioned
    if keep is None:
        nx, ny = np.full(w, float(h)), np.full(h, float(w))     # pixels per column / row
        zx, zy = z.sum(0), z.sum(1)                              # sum per column / row
        sxy = x.sum() * y.sum()
    else:
        k = keep.astype(np.float64)
        nx, ny = k.sum(0), k.sum(1)
        zk = z * k
        zx, zy = zk.sum(0), zk.sum(1)
        sxy = y @ k @ x
    sx, sy = nx @ x, ny @ y
    a, b, c = np.linalg.solve([[nx.sum(), sx, sy], [sx, nx @ (x * x), sxy],
                               [sy, sxy, ny @ (y * y)]], [zx.sum(), zx @ x, zy @ y])
    return z - ((a + b * x) + c * y[:, None])


def _detrended_var(block: np.ndarray) -> tuple[float, float, int]:
    """Mean and variance after removing a best-fit plane (vignetting / screen falloff),
    with 5-sigma clipping of outliers (hot pixels, dust)."""
    keep = None                     # None: every pixel
    for _ in range(3):
        res = _subtract_plane(block, keep)
        kept = res if keep is None else res[keep]
        sd = kept.std()
        if sd < 1e-6:
            break
        new = np.abs(res) < 5 * sd
        if new.sum() == kept.size:
            break
        keep = new
    if keep is None:
        return float(block.mean()), float(res.var(ddof=3)), block.size
    return float(block[keep].mean()), float(res[keep].var(ddof=3)), int(keep.sum())


def measure_frame(fr: RawFrame, grid: ChartGrid, fidx: int, sat: Saturation):
    """Per-patch, per-color mean and noise. Also returns the black-subtracted pixel blocks
    {(row, col, *plane key): float32} of unclipped patches for the bracket-pair check."""
    out = []
    blocks = {}
    plane_min = {}
    # clipping threshold per color in this frame's raw values (black can vary per frame)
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
    Returns (log2 K, {block key: (S_prev, S_cur, K, var(D))})."""
    keys = [k for k in prev if k in cur and prev[k].shape == cur[k].shape]
    means = {k: (float(prev[k].mean()), float(cur[k].mean())) for k in keys}
    use = [k for k in keys if means[k][0] > 5]
    if len(use) < 3:
        return float("nan"), {}
    K = sum(means[k][1] for k in use) / sum(means[k][0] for k in use)
    rows = {}
    for k in keys:
        d = cur[k].astype(np.float64) - K * prev[k]
        _, vd, _ = _detrended_var(d)
        rows[k] = (means[k][0], means[k][1], K, vd)
    return math.log2(K), rows


def _plane_residual(block: np.ndarray) -> np.ndarray:
    """Block minus its best-fit plane, with 5-sigma outliers set to 0."""
    res = _subtract_plane(np.asarray(block, dtype=np.float64))
    sd = res.std()
    if sd > 0:
        res[np.abs(res) > 5 * sd] = 0.0
    return res


def noise_texture(prev: dict, cur: dict, step: float) -> list[tuple]:
    """Spatial structure of the temporal noise, from D = cur - K*prev in every shared patch
    block (one color plane each). Raw noise is independent from pixel to pixel; noise
    reduction smooths it (neighbors correlate, binned noise falls slower than 1/k^2),
    sharpening or remosaicing anti-correlates it. Per block returns
    (mean signal, corr horizontal, corr vertical, binning ratio 2x2, binning ratio 4x4),
    with binning ratio = k^2 var(k x k block means) / var(pixels): 1 for white noise."""
    if not np.isfinite(step):
        return []
    K = 2.0 ** step
    out = []
    for k in prev:
        if k not in cur or cur[k].shape != prev[k].shape or min(cur[k].shape) < 16:
            continue
        D = _plane_residual(cur[k].astype(np.float64) - K * prev[k])
        v = D.var()
        if v <= 0:
            continue
        ratios = []
        for b in (2, 4):
            # ddof=3 on both: the plane removed from D takes 3 degrees of freedom out of the
            # n/b^2 bin means as well as out of the n pixels, which would otherwise pull the
            # ratio of white noise below 1 on small blocks (0.82 at 16 x 16 pixels)
            h, w = D.shape[0] // b * b, D.shape[1] // b * b
            ratios.append(b * b * D[:h, :w].reshape(h // b, b, w // b, b).mean(axis=(1, 3))
                          .var(ddof=3) / D[:h, :w].var(ddof=3))
        out.append((float(cur[k].mean()),
                    float((D[:, 1:] * D[:, :-1]).mean() / v),
                    float((D[1:] * D[:-1]).mean() / v), *ratios))
    return out


def summarize_texture(texture: list[tuple]) -> dict:
    """Medians of the noise_texture measures over all patch blocks and bracket pairs, plus the
    4x4 binning ratio of the darker and brighter half of the blocks separately (noise
    reduction is often stronger in the shadows). Empty if there are too few blocks."""
    if len(texture) < 20:
        return {}
    t = np.array(texture)
    dark = t[:, 0] <= np.median(t[:, 0])
    return {"corr_h": float(np.median(t[:, 1])), "corr_v": float(np.median(t[:, 2])),
            "bin2": float(np.median(t[:, 3])), "bin4": float(np.median(t[:, 4])),
            "bin4_dark": float(np.median(t[dark, 4])),
            "bin4_bright": float(np.median(t[~dark, 4])), "n_blocks": len(t)}


# Noise-reduction thresholds. Clean raw noise gives a 4x4 binning ratio of 1.00-1.08 and
# neighbor correlation below 0.03; in-camera raw NR raises them to ~1.2-1.5 and ~0.05-0.12.
NR_BIN4_RISE = 0.10     # rise of the 4x4 binning ratio over the camera's cleanest ISO
NR_CORR_RISE = 0.02     # rise of the mean neighbor correlation over the cleanest ISO
SMOOTHED_BIN4 = 1.15    # 4x4 ratio at the cleanest ISO above this: smoothed at every ISO
SHARPENED_BIN4 = 0.90   # ... below this: anti-correlated (sharpened / processed) at every ISO


def flag_noise_reduction(results: list) -> str:
    """Set IsoResult.nr_flag per ISO, comparing its noise texture with the camera's cleanest
    ISO (lowest 4x4 binning ratio). An ISO is flagged "noise reduction" when both the binning
    ratio and the neighbor correlation rise past the thresholds. Returns a camera-wide note
    when even the cleanest ISO is far from white noise (raw data processed at every ISO),
    else ""."""
    tx = [r for r in results if r.texture]
    if not tx:
        return ""
    corr = {r.iso: (r.texture["corr_h"] + r.texture["corr_v"]) / 2 for r in tx}
    base_bin4 = min(r.texture["bin4"] for r in tx)
    base_corr = min(corr.values())
    for r in tx:
        if (r.texture["bin4"] - base_bin4 >= NR_BIN4_RISE
                and corr[r.iso] - base_corr >= NR_CORR_RISE):
            r.nr_flag = "noise reduction"
            r.warnings.append(
                f"noise reduction detected: 4x4 binning ratio {r.texture['bin4']:.2f} vs "
                f"{base_bin4:.2f}, neighbor corr {corr[r.iso]:+.3f} vs {base_corr:+.3f} at the "
                "cleanest ISO; gain, read noise and DR at this ISO are biased")
    if base_bin4 >= SMOOTHED_BIN4:
        return (f"noise is spatially smoothed at every ISO (4x4 binning ratio >= "
                f"{base_bin4:.2f}): raw data filtered or interpolated in camera; gain and read "
                "noise are biased")
    if base_bin4 <= SHARPENED_BIN4:
        return (f"noise is anti-correlated at every ISO (4x4 binning ratio <= {base_bin4:.2f}): "
                "raw data sharpened or processed in camera; gain and read noise are biased")
    return ""


def fit_pairs(rows) -> tuple[float, float, float]:
    """Fit var(D) = read^2 (1 + K^2) + (S_cur + K^2 S_prev) / gain + (leak * S_cur)^2
    (non-negative relative least squares, MAD outlier rejection).

    The first two terms are the temporal noise of both frames. `leak` is the fraction of the
    signal's fixed pattern (chart and monitor texture) that didn't cancel in D: the frames
    don't line up (camera movement), the exposure ratio varies across the frame (monitor
    flicker), or the raw values don't scale exactly with exposure. Without this term a leak
    would be taken for shot noise and bias the gain. Returns (read noise DN, gain e-/DN,
    leak) or nans."""
    nan = float("nan")
    if len(rows) < 8:
        return nan, nan, nan
    si, sj, K, vd = np.array(rows).T
    keep = (si > 0.2) & (vd > 0)
    sol = None
    for _ in range(5):
        if keep.sum() < 8:
            break
        A = np.column_stack([1 + K ** 2, sj + K ** 2 * si, sj ** 2])
        W = A[keep] / vd[keep, None]
        scale = np.linalg.norm(W, axis=0)            # columns span ~7 decades
        scale[scale == 0] = 1.0
        sol, _ = nnls(W / scale, np.ones(keep.sum()))
        sol = sol / scale
        pred = A @ sol
        with np.errstate(invalid="ignore", divide="ignore"):
            r = np.log(vd / pred)
        mad = np.median(np.abs(r[keep])) * 1.4826
        new = (si > 0.2) & (vd > 0) & np.isfinite(r) & (np.abs(r) < max(4 * mad, 0.1))
        if (new == keep).all():
            break
        keep = new
    if sol is None or sol[0] <= 0 or sol[1] <= 0:
        return nan, nan, nan
    return math.sqrt(sol[0]), 1.0 / sol[1], math.sqrt(sol[2])


def _clip_plateau(fr: RawFrame) -> float | None:
    """Raw value of a sharp clipping plateau: a value far more common than most, with almost
    no pixels above it (most cameras). None if there isn't one."""
    return _plateau(fr.raw[::3, ::3].ravel(), fr.white)


def _channel_clips(fr: RawFrame) -> dict[str, float]:
    """Clipping plateau of each color on its own, in DN above black (the lower one where a
    color has two CFA positions, nan where it has no plateau). Cameras that scale some colors
    in the raw file clip those at the white level and the unscaled color lower."""
    found: dict[str, list[float]] = {}
    for _, ci, *_, p in fr.planes():
        raw = _plateau(p[::2, ::2].ravel(), fr.white)
        found.setdefault(base_color(fr.colors[ci]), []).append(
            float("nan") if raw is None else raw - float(fr.black[ci]))
    return {c: min((x for x in v if math.isfinite(x)), default=float("nan"))
            for c, v in found.items()}


def _plateau(sub: np.ndarray, white: float) -> float | None:
    """The clipping plateau among the raw values `sub` (see _clip_plateau)."""
    vals, counts = np.unique(sub[sub > 0.5 * white], return_counts=True)
    if vals.size:
        big = counts > max(1e-3 * sub.size, 20 * np.median(counts))
        # a clip is the top of the data: almost nothing above it. This rules out histogram
        # spikes lower down (processed DNGs)
        above = (counts.sum() - np.cumsum(counts)) / sub.size
        idx = np.nonzero(big & (above < 5e-3))[0]
        if idx.size:
            return float(min(vals[idx[-1]], white))
    return None


def measure_saturation(metas: list[FrameMeta], hi: RawFrame) -> Saturation:
    """Clipping point of one ISO, from its most exposed frame `hi` (metas sorted by
    exposure, hi loaded from metas[-1]). A format module's level is used if it has one,
    unless the data visibly clip lower; otherwise the clipping plateau, else the metadata
    white level."""
    sat = _saturation(metas, hi)
    sat.channel_clip = _channel_clips(hi)
    return sat


def _saturation(metas: list[FrameMeta], hi: RawFrame) -> Saturation:
    max_dn = float(max(np.max(p) - hi.black[ci] for _, ci, *_, p in hi.planes()))
    raw = _clip_plateau(hi)
    plateau = None
    if raw is not None:
        level = raw - hi.black
        plateau = Saturation(level, level - 2, "observed clipping plateau", max_dn)
    handler = handler_for(metas[-1].path)
    if handler is not None and hasattr(handler, "saturation"):
        sat = handler.saturation(metas, hi)
        if sat is not None:
            if plateau is not None and plateau.dn < sat.dn:
                plateau.source += f" (below the {sat.source})"
                return plateau
            return sat
    if plateau is not None:
        return plateau
    level = hi.white - hi.black
    return Saturation(level, level - 2, "metadata white level (nothing clips)", max_dn)


# --------------------------------------------------------------------------- noise model

# A noise fit in which shot noise never carries this share of the variance anywhere in the
# measured signal range found no shot noise: the data aren't linear raw (or are heavily
# processed), so the gain, and everything in electrons, can't be measured. Measured: 0.000 for
# the nonlinear Minolta RD-175. Every other fit of the sample cameras reaches at least 0.11
# (DP2 Merrill ISO 6400, layer2, whose gain is poorly determined but not zero), most 0.3 or more.
SHOT_SHARE_MIN = 0.05


@dataclass
class NoiseFit:
    read_var: float       # DN^2
    inv_gain: float       # DN per electron  (shot-noise slope)
    prnu: float           # fractional
    ok: bool
    degenerate: bool = False    # no shot noise in the data (see SHOT_SHARE_MIN)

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
        """nan if the fit found no shot noise (degenerate): the gain isn't measurable then."""
        return 1.0 / self.inv_gain if self.inv_gain > 0 and not self.degenerate else float("nan")

    def shot_share(self, lo: float, hi: float) -> float:
        """Largest share of the variance that shot noise carries for signals in [lo, hi] DN.
        S/gain over the total is largest at S = read / prnu (read noise and PRNU are equal
        there), so that point, clipped to the range, is the maximum."""
        if not (hi > lo > 0) or not self.inv_gain > 0:
            return 0.0
        peak = self.read_noise / self.prnu if self.prnu > 0 else math.inf
        x = min(max(peak, lo), hi)
        return float(self.inv_gain * x / self.var(x))

    def signal_at_snr(self, t: float) -> float:
        """Solve s / sqrt(var(s)) = t for s (smallest positive root)."""
        a = 1 - t * t * self.prnu ** 2
        b = -t * t * self.inv_gain
        c = -t * t * self.read_var
        if a <= 0:
            return float("nan")   # PRNU caps SNR below t
        return (-b + math.sqrt(b * b - 4 * a * c)) / (2 * a)


def fit_noise(s: np.ndarray, v: np.ndarray) -> NoiseFit:
    """Fit var(S) = read^2 + S/gain + (prnu*S)^2 to patch means s and variances v (DN), in
    log variance with a robust loss. Patches at or just below black (where the black level's
    own noise puts the mean) are the purest read-noise data, so they are kept, with S clamped
    at 0 in the model. The fit is marked degenerate when it finds no shot noise
    (SHOT_SHARE_MIN)."""
    good = np.isfinite(s) & (v > 0)
    s, v = s[good], v[good]
    if s.size < 6:
        return NoiseFit(float("nan"), float("nan"), float("nan"), False)
    sp = np.maximum(s, 0.0)
    lit = s > 0.5
    k0 = float(np.median(v[lit] / s[lit])) if lit.any() else 1.0
    x0 = np.log([max(v.min(), 1e-3), max(k0, 1e-6), 1e-6])

    def resid(x):
        a, k, p2 = np.exp(x)
        return np.log(a + k * sp + p2 * sp * sp) - np.log(v)

    r = least_squares(resid, x0, loss="soft_l1", f_scale=0.1)
    a, k, p2 = np.exp(r.x)
    fit = NoiseFit(float(a), float(k), float(math.sqrt(p2)), bool(r.success))
    if lit.any():
        fit.degenerate = fit.shot_share(float(s[lit].min()), float(s.max())) < SHOT_SHARE_MIN
    return fit


def mean_fit(fits: list[NoiseFit]) -> NoiseFit:
    """The mean of several noise models, as one model of the same form: their variances
    averaged at every signal (mean read^2, mean 1/gain, mean prnu^2). Used for stacked-layer
    sensors, whose layers differ in gain and read noise."""
    return NoiseFit(float(np.mean([f.read_var for f in fits])),
                    float(np.mean([f.inv_gain for f in fits])),
                    float(math.sqrt(np.mean([f.prnu ** 2 for f in fits]))),
                    all(f.ok for f in fits), any(f.degenerate for f in fits))


def snr1_crossing(s: np.ndarray, v: np.ndarray) -> float:
    """Signal (DN) at which the patches' own SNR crosses 1, without the noise model: a
    straight line fitted to log SNR against log signal over the patches with SNR 0.5-2,
    accepted only with at least 3 patches on each side of 1. nan if the data don't cross."""
    pos = (s > 0) & (v > 0)
    ls = np.log2(s[pos])
    lq = ls - 0.5 * np.log2(v[pos])
    near = np.abs(lq) <= 1
    if (lq[near] < 0).sum() < 3 or (lq[near] > 0).sum() < 3:
        return float("nan")
    b, a = np.polyfit(ls[near], lq[near], 1)
    return float(2 ** (-a / b)) if b > 0 else float("nan")


# Bracket nonlinearity: the measured bracket is a consistent multiple of the EXIF one
NONLINEAR_SLOPE = 0.10      # slope (measured / EXIF) off 1 by more than this ...
NONLINEAR_RESID = 0.15      # ... with every frame within this many EV of slope * EXIF


def bracket_slope(rel_ev, measured_ev) -> tuple[float, float]:
    """Slope of the measured bracket against the EXIF one, through the reference frame, and
    the largest deviation (EV) of any frame from that line. A raw response proportional to
    exposure gives 1; DN ~ exposure^g gives g. nans with fewer than 3 measured frames besides
    the reference or a bracket narrower than 2 EV."""
    e, m = np.asarray(rel_ev, float), np.asarray(measured_ev, float)
    ok = np.isfinite(m) & (e != 0)
    if ok.sum() < 3 or np.ptp(e[ok]) < 2:
        return float("nan"), float("nan")
    b = float((m[ok] * e[ok]).sum() / (e[ok] ** 2).sum())
    return b, float(np.abs(m[ok] - b * e[ok]).max())


# --------------------------------------------------------------------------- per-ISO run

@dataclass
class IsoResult:
    iso: int
    frames: list[FrameMeta]
    rel_ev: list[float]             # from metadata, relative to the reference frame
    measured_ev: list[float]        # from overlapping patches (nan where not measurable)
    ref_index: int
    stats: list[PatchStat]
    sat: Saturation                 # clipping point of this ISO (measure_saturation)
    pair_rows: dict[str, list]      # bracket-pair rows per color (fit_pairs input)
    channel_fit: dict[str, NoiseFit]    # noise model of each color fitted on its own
    notes: list[str] = field(default_factory=list)  # warnings from reading the metadata
    black: float = float("nan")     # reference frame's black level (DN, median over colors)
    texture: dict = field(default_factory=dict)   # noise_texture medians (see summarize_texture)
    layered: bool = False           # stacked-layer sensor (Foveon)
    # set by fit_dr
    fit: NoiseFit | None = None
    sat_dn: float = float("nan")    # saturation used for EDR/PDR, DN above black
    sat_source: str = ""            # how the saturation level was found
    edr: float = float("nan")
    pdr: float = float("nan")
    edr_measured: float = float("nan")  # log2(sat / SNR=1 crossing of the data), nan if not reached
    edr_snr1: float = float("nan")      # the same from the noise model, for the same colors
    read_extrapolated: bool = False
    bracket_slope: float = float("nan")  # measured bracket / EXIF bracket (1 = linear response)
    pair_read: float = float("nan")     # bracket-pair (temporal-only) cross-check
    pair_gain: float = float("nan")
    pair_leak: float = float("nan")     # fixed pattern left in the frame differences (fraction)
    n_fit: int = 0                  # patch measurements in the fit
    fit_color: str = ""             # the one color the fit uses ("" = all colors)
    noise_model: str = ""           # "pooled", "layer mean" or "<color> only"
    warnings: list[str] = field(default_factory=list)
    # factor by which the camera multiplied each color in the raw file, relative to fit_color
    # (empty unless apply_channel_scaling found scaled colors)
    channel_scale: dict[str, float] = field(default_factory=dict)
    nr_flag: str = ""               # noise-reduction verdict, set per camera (flag_noise_reduction)

    @property
    def channel_gain(self) -> dict[str, float]:
        return {c: f.gain_e_per_dn for c, f in self.channel_fit.items()}

    def scale_of(self, color: str) -> float:
        """Factor by which the camera multiplied `color` in the raw file (1 if it didn't)."""
        return self.channel_scale.get(color, 1.0)

    @property
    def dark_fpn(self) -> float:
        """Dark fixed-pattern noise (DN): the part of the single-frame read noise that the
        bracket-pair differences cancel (banding, DSNU). 0 if the two agree."""
        if not (np.isfinite(self.pair_read) and self.fit is not None):
            return float("nan")
        return math.sqrt(max(self.fit.read_var - self.pair_read ** 2, 0.0))


def analyse_iso(iso: int, metas: list[FrameMeta], margin: float, debug_dir: Path | None,
                camera_dir: Path) -> IsoResult:
    notes = [n for m in metas for n in m.notes]      # exposure.md overrides
    metas = sorted(metas, key=lambda m: m.ev)
    evs = np.array([m.ev for m in metas])
    ref = int(np.argsort(evs)[(len(evs) - 1) // 2])          # median exposure = 0 EV
    rel_ev = [float(e - evs[ref]) for e in evs]
    # Each frame is decoded once: the brightest (saturation) and the reference (chart grid)
    # are kept until the frame loop below measures them.
    last = len(metas) - 1
    kept = {last: load_raw(metas[last])}
    sat = measure_saturation(metas, kept[last])
    apertures = {m.f_number for m in metas}
    print(f"  ISO {iso}: {len(metas)} frames, bracket "
          f"{min(rel_ev):+.2f} .. {max(rel_ev):+.2f} EV "
          f"(shutter {', '.join(_fmt_t(m.exposure_time) for m in metas)}; "
          f"f/{', f/'.join(f'{a:g}' for a in sorted(apertures))})")

    if ref not in kept:
        kept[ref] = load_raw(metas[ref])
    ref_frame = kept[ref]
    ref_flip = ref_frame.flip
    det, scale = detection_image(ref_frame)
    grid = build_grid(det, scale, margin)
    if ref_flip:
        print(f"         raw data rotated into display orientation (LibRaw flip {ref_flip})")
    if grid.renumbered:
        print(f"         chart appears {grid.renumbered}; patches renumbered to match DR_Grid")
    layered = ref_frame.layered
    if layered:
        print(f"         stacked-layer sensor: {len(ref_frame.colors)} layers measured "
              f"as separate channels")
    black = float(np.median(ref_frame.black))
    del ref_frame
    if debug_dir is not None:
        save_debug(det, grid, debug_dir / f"iso_{iso}_patches.jpg", iso)
    if not sat.source.startswith("observed clipping plateau"):
        print(f"         saturation {sat.dn:.0f} DN above black: {sat.source}")

    # Frames one at a time (darkest first); keep the previous frame's blocks for the pair check
    stats, pair_rows, steps, prev, texture = [], {}, [], None, []
    frame_blacks, black_note = [], ""
    for fi, m in enumerate(metas):
        fr = kept.pop(fi) if fi in kept else load_raw(m)
        if fr.flip != ref_flip:
            raise AnalysisError(
                f"{m.path.name} has orientation flag {fr.flip} but the reference frame "
                f"{metas[ref].path.name} has {ref_flip}. The camera's orientation sensor "
                "changed within the bracket, so the frames don't line up. Re-shoot, or keep "
                "the camera level so every frame records the same orientation.")
        st, blocks = measure_frame(fr, grid, fi, sat)
        plane_color = {key: base_color(fr.colors[ci]) for key, ci, *_ in fr.planes()}
        if fr.black_note:
            frame_blacks.append(float(np.median(fr.black)))
            black_note = fr.black_note
        del fr
        stats += st
        if prev is not None:
            step, rows = bracket_pair(prev, blocks)
            steps.append(step)
            for k, row in rows.items():               # block key = (row, col, *plane key)
                pair_rows.setdefault(plane_color[k[2:]], []).append(row)
            texture += noise_texture(prev, blocks, step)
        prev = blocks
    del prev, blocks
    if frame_blacks:
        rng = (f"{min(frame_blacks):.0f}" if max(frame_blacks) - min(frame_blacks) < 1
               else f"{min(frame_blacks):.0f}-{max(frame_blacks):.0f}")
        print(f"         black level {rng} DN, measured per frame on the {black_note}")
    # measured exposure of each frame relative to the reference, chained through the steps
    cum = np.concatenate([[0.0], np.cumsum(steps)]) if steps else np.zeros(1)
    measured = list(cum - cum[ref]) if np.isfinite(cum).all() else [float("nan")] * len(metas)

    s = np.array([st.mean for st in stats])
    v = np.array([st.var for st in stats])
    channel_fit = {}
    for col in sorted({st.color for st in stats}):
        sel = np.array([st.color == col for st in stats])
        if sel.sum() >= 8:
            channel_fit[col] = fit_noise(s[sel], v[sel])

    res = IsoResult(iso, metas, rel_ev, measured, ref, stats, sat, pair_rows, channel_fit,
                    notes, black, summarize_texture(texture), layered)
    fit_dr(res)
    print(f"         {res.n_fit} patch measurements ({res.noise_model}) | read "
          f"{res.fit.read_noise:.2f} DN | gain {res.fit.gain_e_per_dn:.3f} e-/DN | sat "
          f"{res.sat_dn:.0f} DN | EDR {res.edr:.2f} EV | PDR {res.pdr:.2f} EV")
    print(f"         measured bracket {', '.join(f'{x:+.2f}' for x in measured)} EV | "
          f"pair check: read {res.pair_read:.2f} DN, gain {res.pair_gain:.3f} e-/DN, "
          f"leak {res.pair_leak:.2%}")
    tx = res.texture
    if tx:
        print(f"         noise texture: neighbor corr {tx['corr_h']:+.3f} / {tx['corr_v']:+.3f} "
              f"(h / v), binning ratio {tx['bin2']:.2f} (2x2) / {tx['bin4']:.2f} (4x4)")
    for w in res.warnings:
        print(f"         WARNING: {w}")
    return res


# Bracket-pair read noise or gain differing from the main fit by this gets a warning. The pair
# fit's leak (fixed pattern left in the frame differences) gets none: its own term keeps it out
# of the gain, and it is common (up to ~2% on cameras with sensor or lens stabilization, which
# moves between frames even on a tripod) without biasing anything. It is in dr_summary.csv.
PAIR_TOL = 0.10


def _pair_check(groups: list[list]) -> tuple[float, float, float]:
    """fit_pairs on each group of bracket-pair rows, combined like mean_fit (mean read^2,
    mean 1/gain, mean leak^2): one group for a pooled or one-color fit, one per layer for a
    stacked-layer sensor. nans if any group can't be fitted."""
    fits = np.array([fit_pairs(rows) for rows in groups], float).reshape(-1, 3)
    if not len(fits) or not np.isfinite(fits).all():
        return float("nan"), float("nan"), float("nan")
    r, g, leak = fits.T
    return (math.sqrt(np.mean(r ** 2)), 1.0 / float(np.mean(1.0 / g)),
            math.sqrt(np.mean(leak ** 2)))


def fit_dr(res: IsoResult, color: str | None = None) -> None:
    """Fit the noise model of one ISO and derive EDR, PDR and the fit checks, into `res`.

    color=None: all colors, against the ISO's saturation (measure_saturation): pooled into one
    fit, or for a stacked-layer sensor (Foveon) the mean of the per-layer fits (mean_fit),
    since its layers differ in gain and read noise and one pooled fit would follow whichever
    layer the robust loss doesn't treat as outliers.
    color='G' (say): that color alone, against its own clipping point, for cameras that scale
    the other colors in the raw file (apply_channel_scaling).
    Raises AnalysisError, leaving `res` unchanged, if the fit fails."""
    sat_dn, sat_source = res.sat.dn, res.sat.source
    warnings = list(res.notes)
    if color is None:
        stats = res.stats
    else:
        clip = res.sat.channel_clip.get(color, float("nan"))
        if math.isfinite(clip):
            sat_dn, sat_source = clip, f"observed clipping plateau of {color}"
        else:
            warnings.append(f"{color} never clips in the brightest frame; saturation is the "
                            f"{sat_source} of all colors, which may be too high for {color}")
        # patches the pooled level let through can sit on this color's (lower) clip
        stats = [st for st in res.stats if st.color == color
                 and st.mean + 4 * math.sqrt(max(st.var, 0.0)) < sat_dn]
    colors = [color] if color else sorted({st.color for st in stats})
    s = np.array([st.mean for st in stats])
    v = np.array([st.var for st in stats])
    of = {c: np.array([st.color == c for st in stats], bool) for c in colors}

    layer_fits = None                   # per-layer fits whose mean is the model (Foveon)
    if color is None and res.layered:
        layer_fits = {c: res.channel_fit.get(c) for c in colors}
        if not all(f is not None and f.ok and np.isfinite(f.read_var)
                   for f in layer_fits.values()):
            layer_fits = None
            warnings.append("not every layer could be fitted on its own; the noise model "
                            "pools all layers")
    if layer_fits:
        fit, noise_model = mean_fit(list(layer_fits.values())), "layer mean"
        pair_groups = [res.pair_rows.get(c, []) for c in colors]
    else:
        fit = fit_noise(s, v)
        noise_model = f"{color} only" if color else "pooled"
        pair_groups = [res.pair_rows.get(color, [])] if color else \
            [[row for rows in res.pair_rows.values() for row in rows]]
    if not fit.ok or not np.isfinite(fit.read_var):
        raise AnalysisError(f"ISO {res.iso}: noise model fit failed ({len(stats)} valid "
                            f"{color + ' ' if color else ''}patches).")

    if color is None:
        cf = {c: f for c, f in res.channel_fit.items() if np.isfinite(f.read_var)}
        g = [f.gain_e_per_dn for f in cf.values() if np.isfinite(f.gain_e_per_dn)]
        rd = [f.read_noise for f in cf.values()]
        if (len(g) > 1 and max(g) / min(g) > 1.2) or (len(rd) > 1 and max(rd) / min(rd) > 1.2):
            per = ", ".join(f"{c} {f.read_noise:.2f} DN / {f.gain_e_per_dn:.3g} e-/DN"
                            for c, f in sorted(cf.items()))
            warnings.append(
                f"the layers differ by >20% in read noise or gain ({per}); the noise model, EDR "
                "and PDR use the mean of the per-layer models" if layer_fits else
                f"per-channel read noise or gain differ by >20% ({per}); the camera may scale "
                "colors in the raw file, and the pooled fit may be biased")
    if fit.degenerate:
        warnings.append(f"no shot noise found: the noise doesn't grow with the signal (shot noise "
                        f"never reaches {SHOT_SHARE_MIN:.0%} of the variance), so these aren't "
                        "linear raw data; the gain and all values in electrons are left out")

    edr = math.log2(sat_dn / fit.read_noise)
    diag = math.hypot(*frames_px(res.frames))
    t = PDR_SNR * COC_DIVISOR / diag          # per-pixel SNR equivalent to SNR 20 at the CoC
    s20 = fit.signal_at_snr(t)
    pdr = math.log2(sat_dn / s20) if s20 > 0 else float("nan")

    # SNR = 1 point. EDR is measured to the read-noise floor; the SNR = 1 point lies higher
    # because shot noise adds to the read noise there, by 0.7 EV at 1 e- read noise. The data's
    # own crossing (per color, then averaged in EV) is checked against the model's. For a
    # stacked-layer sensor both are means over the layers, each layer against its own fit.
    meas = [math.log2(sat_dn / x) for x in (snr1_crossing(s[of[c]], v[of[c]]) for c in colors)
            if np.isfinite(x)]
    edr_measured = float(np.mean(meas)) if meas else float("nan")
    edr_snr1 = float(np.mean([math.log2(sat_dn / f.signal_at_snr(1.0))
                              for f in (layer_fits.values() if layer_fits else [fit])]))

    if layer_fits:      # any layer whose darkest patch is far above its own floor
        read_extrapolated = any(v[of[c]].min() > 2.0 * layer_fits[c].read_var
                                for c in colors if of[c].any())
    else:
        read_extrapolated = bool(v.min() > 2.0 * fit.read_var)
    if read_extrapolated:
        warnings.append("darkest patch is well above the read-noise floor; read noise "
                        "(and EDR) are extrapolated from the model")

    slope, dev = bracket_slope(res.rel_ev, res.measured_ev)
    if np.isfinite(slope) and abs(slope - 1) > NONLINEAR_SLOPE and dev < NONLINEAR_RESID:
        warnings.append(f"the measured bracket is {slope:.2f}x the EXIF bracket in every frame: "
                        f"the raw data aren't proportional to exposure (DN ~ exposure^{slope:.2f}),"
                        " but the noise model, gain and DR assume they are")
    else:
        for e, m, meta in zip(res.rel_ev, res.measured_ev, res.frames):
            if np.isfinite(m) and abs(m - e) > 0.35:
                warnings.append(f"{meta.path.name}: EXIF bracket {e:+.2f} EV but measured "
                                f"{m:+.2f} EV (monitor flicker, shutter error or movement?)")

    pair_read, pair_gain, pair_leak = _pair_check(pair_groups)
    if np.isfinite(pair_read):
        if pair_read < (1 - PAIR_TOL) * fit.read_noise:
            fpn = math.sqrt(fit.read_var - pair_read ** 2)
            warnings.append(f"dark fixed-pattern noise: the read noise is {pair_read:.2f} DN "
                            f"between frames (temporal) but {fit.read_noise:.2f} DN within one "
                            f"frame, so {fpn:.2f} DN of it is fixed pattern (banding, DSNU); EDR "
                            "and PDR include it")
        elif pair_read > (1 + PAIR_TOL) * fit.read_noise:
            warnings.append(f"the bracket-pair (temporal) read noise {pair_read:.2f} DN exceeds "
                            f"the single-frame {fit.read_noise:.2f} DN: the frame differences "
                            "don't cancel cleanly, or the model is off at the dark end")
        gain = fit.gain_e_per_dn
        if np.isfinite(gain) and abs(pair_gain / gain - 1) > PAIR_TOL:
            warnings.append(f"the bracket-pair (temporal) gain {pair_gain:.3f} e-/DN differs from "
                            f"the noise model's {gain:.3f}: the shot noise between frames doesn't "
                            "match the noise within one frame (processed raw data, or a fixed "
                            "pattern growing with the signal)")
    else:
        warnings.append("bracket-pair check could not be computed")

    res.fit, res.sat_dn, res.sat_source = fit, sat_dn, sat_source
    res.edr, res.pdr, res.edr_measured, res.edr_snr1 = edr, pdr, edr_measured, edr_snr1
    res.read_extrapolated, res.bracket_slope = read_extrapolated, slope
    res.pair_read, res.pair_gain, res.pair_leak = pair_read, pair_gain, pair_leak
    res.n_fit, res.fit_color, res.noise_model = len(stats), color or "", noise_model
    res.warnings = warnings


# Colors the camera multiplies in the raw file. Unscaled cameras show per-color gain ratios
# up to ~1.08 (fit scatter, a7R V); scaled ones from ~1.12 (Nikon D200) to ~1.8 (Nikon D1).
SCALE_MIN = 1.10        # gain and read noise (DN) both differ from the reference by this much
SCALE_E_TOL = 0.15      # and every color's read noise in electrons matches within this fraction


def channel_scaling(results: list[IsoResult]) -> tuple[str, dict[str, float]] | None:
    """Colors that the camera multiplies in the raw file: a white balance applied before the
    raw is written, digitally or as a separate analog gain per color. A scaled color carries
    the same photosites' signal times a factor: its gain (e-/DN) is lower and its read noise
    (DN) higher by that factor, so its read noise in electrons is unchanged. Colors whose read
    noise in electrons differs (Foveon layers, processed DNGs) are not scaled copies, and then
    nothing is returned. Medians over the camera's ISOs decide, so one noisy fit can't.

    Returns (reference color, {other color: scale factor}), the reference being the least
    amplified color, or None if no color is scaled by SCALE_MIN or more."""
    use = [r for r in results if not r.layered and len(r.channel_fit) > 1
           and all(np.isfinite(f.read_var) and np.isfinite(f.gain_e_per_dn)
                   for f in r.channel_fit.values())]
    if not use:
        return None
    colors = sorted(set.intersection(*(set(r.channel_fit) for r in use)))
    if len(colors) < 2:
        return None

    def median_ratio(a: str, b: str, by: str) -> float:
        """Median over the ISOs of a's gain (e-/DN) or read noise (DN) over b's."""
        get = (lambda f: f.gain_e_per_dn) if by == "gain" else (lambda f: f.read_noise)
        return float(np.median([get(r.channel_fit[a]) / get(r.channel_fit[b]) for r in use]))

    ref = max(colors, key=lambda c: median_ratio(c, colors[0], "gain"))
    scale, scaled = {}, False
    for c in colors:
        if c == ref:
            continue
        by_gain = median_ratio(ref, c, "gain")
        by_read = median_ratio(c, ref, "read")
        if abs(by_read / by_gain - 1) > SCALE_E_TOL:
            return None                 # read noise in electrons differs: not a scaled copy
        scaled |= min(by_gain, by_read) >= SCALE_MIN
        scale[c] = math.sqrt(by_gain * by_read)
    return (ref, scale) if scaled else None


def apply_channel_scaling(results: list[IsoResult]) -> str:
    """If the camera scales some colors in the raw file (channel_scaling), refit every ISO on
    the least amplified color alone, against that color's own clipping point. Pooling would
    mix noise at different scales, and a scaled color reaches the white level with less light
    than the photosites hold. Returns a note for the console, or "" if nothing is scaled."""
    found = channel_scaling(results)
    if found is None:
        return ""
    ref, scale = found
    desc = ", ".join(f"{c} x{s:.2f}" for c, s in sorted(scale.items()))
    note = (f"colors scaled in the raw file: {desc} relative to {ref} (same read noise in "
            f"electrons); noise model, saturation and DR from {ref} alone")
    for r in results:
        try:
            fit_dr(r, ref)
        except AnalysisError as e:
            r.warnings.append(f"{e} DR is from all colors pooled, which the scaled colors "
                              "bias.")
            continue
        r.channel_scale = {ref: 1.0, **scale}
        r.warnings.append(note)
    return note


_PX_CACHE: dict[Path, tuple[int, int]] = {}


def frames_px(metas: list[FrameMeta]) -> tuple[int, int]:
    """Active image size (width, height) in pixels: from the format module if one loaded
    the frame, else LibRaw's crop size."""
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


COLOR_ORDER = ["R", "G", "B", "C", "M", "Y"]
PATCH_MARKERS = ["o", "s", "^", "D"]
MARKER_GLYPH = {"o": "○", "s": "□", "^": "△", "D": "◇"}


def plot_colors(colors) -> list[str]:
    """Patch colors in display order: R G B, then C M Y (Kodak DCS 620x/720x), then any other
    code in natural order (Foveon layer1..3), monochrome L last. Same order as the viewer."""
    def key(c):
        rank = COLOR_ORDER.index(c) if c in COLOR_ORDER else 99 if c == "L" else len(COLOR_ORDER)
        return rank, [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", c)]
    return sorted(colors, key=key)


def _full_stop(iso: int) -> bool:
    """True for ISOs on the full-stop scale (100, 200, 400, ... 12800, 25600, also 50, 64...)."""
    x = math.log2(iso / 100)
    return abs(x - round(x)) < 0.05


def plot_results(results: list[IsoResult], camera_dir: Path, out_path: Path):
    """Figure that scales with the number of ISOs: two noise panels, a full-width DR-vs-ISO
    panel, and a full-width table that grows one row per ISO. With more than 10 ISOs the
    per-series legends become a single ISO color bar and only full-stop ISOs are labeled."""
    from matplotlib.cm import ScalarMappable
    from matplotlib.colors import BoundaryNorm, ListedColormap

    meta0 = results[0].frames[0]
    w, h = frames_px(results[0].frames)
    diag = math.hypot(w, h)
    t_pdr = PDR_SNR * COC_DIVISOR / diag
    n = len(results)
    many = n > 10
    colors = _iso_colors(n)
    # marker by each color's position in the camera's own colors (RGB, CMY, Foveon layers)
    chans = plot_colors({st.color for r in results for st in r.stats})
    markers = {c: PATCH_MARKERS[i % len(PATCH_MARKERS)] for i, c in enumerate(chans)}
    isos = np.array([r.iso for r in results])
    labeled = {i for i in isos if _full_stop(i)} | {isos[0], isos[-1]} if many else set(isos)

    # Heights in inches: header, noise panels, DR panel, table (grows per ISO), notes
    row_in = 0.27
    heights = [5.6, 4.0, row_in * (n + 1.6),
               1.45 + (0.2 if any(r.channel_scale for r in results) else 0.0)]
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
        for ch in plot_colors({st.color for st in res.stats}):
            sel = np.array([st.color == ch for st in res.stats]) & (s > 0)
            k = res.scale_of(ch)        # scaled colors back on the fitted color's scale
            ax_snr.scatter(np.log2(s[sel] / k / res.sat_dn), s[sel] / np.sqrt(v[sel]),
                           s=6 if many else 9, color=col, marker=markers.get(ch, "o"),
                           alpha=0.45 if many else 0.55, linewidths=0)
            ax_noise.scatter(s[sel] / k, np.sqrt(v[sel]) / k, s=6 if many else 9, color=col,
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
    legend = "  ".join(f"{MARKER_GLYPH[markers[c]]} {c}" for c in chans)
    ax_noise.set_title("Noise vs. signal" + (f"   (marker: {legend})" if len(chans) > 1 else ""),
                       color=INK, fontsize=11, loc="left")

    if many:
        # one ordered color bar instead of two 20+ entry legends
        sm = ScalarMappable(norm=BoundaryNorm(np.arange(n + 1) - 0.5, n),
                            cmap=ListedColormap(colors))
        p = ax_noise.get_position()
        cax = fig.add_axes([p.x1 + 0.008, p.y0, 0.011, p.height])
        cb = fig.colorbar(sm, cax=cax)
        idx = [k for k, i in enumerate(isos) if i in labeled]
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
        if x not in labeled:
            continue
        ax_dr.annotate(f"{ye:.1f}", (x, ye), textcoords="offset points", xytext=(0, 9),
                       ha="center", fontsize=8.5, color=INK_2)
        ax_dr.annotate(f"{yp:.1f}", (x, yp), textcoords="offset points", xytext=(0, -16),
                       ha="center", fontsize=8.5, color=INK_2)
    ax_dr.set_xscale("log", base=2)
    ax_dr.set_xticks(isos)
    ax_dr.set_xticklabels([str(i) if i in labeled else "" for i in isos])
    ax_dr.minorticks_off()
    lo = np.nanmin(pdr) if np.isfinite(pdr).any() else 0
    ax_dr.set_ylim(max(0, math.floor(lo) - 1.5), math.ceil(np.nanmax(edr)) + 1)
    ax_dr.set_xlabel("ISO" + ("   (all measured ISOs ticked; full stops labeled — every value "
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
            str(r.iso) + (" †" if r.nr_flag else ""),
            f"{min(r.rel_ev):+.1f} … {max(r.rel_ev):+.1f}  ({len(r.frames)})",
            f"{min(meas):+.1f} … {max(meas):+.1f}" if len(meas) > 1 else "–",
            f"{r.fit.read_noise:.2f}" + ("*" if r.read_extrapolated else ""),
            f"{g:.3f}" if np.isfinite(g) else "–",      # nan: no shot noise in the data
            f"{r.fit.read_noise * g:.2f}" if np.isfinite(g) else "–",
            f"{r.sat_dn * g:,.0f}" if np.isfinite(g) else "–",
            f"{pct(r.pair_read, r.fit.read_noise)} / {pct(r.pair_gain, g)}",
            f"{r.edr:.2f}",
            f"{r.pdr:.2f}",
            str(r.n_fit),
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
    sats = [r.sat_dn for r in results]
    models = {r.noise_model for r in results}
    model_note = {"pooled": "all color channels pooled.",
                  "layer mean": "the mean of the per-layer models (the layers differ in gain "
                                "and read noise)."}
    scaled = next((r for r in results if r.channel_scale), None)
    notes = [
        f"Sensor {w}×{h} px  ·  CoC = diagonal/{COC_DIVISOR:g} = {diag / COC_DIVISOR:.2f} px  ·  "
        f"PDR floor: SNR {PDR_SNR:g} at CoC = {t_pdr:.2f} per pixel  ·  " +
        (f"Saturation {min(sats):.0f}{'' if max(sats) - min(sats) < 1 else f'–{max(sats):.0f}'}"
         f" DN above black ({results[0].sat_source})"
         if len({r.sat_source for r in results}) == 1
         else "Saturation differs by ISO; values and how each was found: dr_summary.csv"),
        "EDR = log2(saturation / read noise).  PDR = log2(saturation / signal at PDR floor).  "
        "Noise model: σ² = read² + S/gain + (PRNU·S)², " +
        ("fitted per ISO as listed in dr_summary.csv." if len(models) > 1
         else model_note.get(next(iter(models)), f"fitted to {next(iter(models))}.")),
    ]
    if scaled is not None:
        ref = scaled.fit_color
        others = ", ".join(f"{c} ×{k:.2f}" for c, k in sorted(scaled.channel_scale.items())
                           if c != ref)
        notes.append(f"Colors scaled in the raw file: {others} relative to {ref} (same read "
                     f"noise in electrons). They are plotted divided by that factor; saturation "
                     f"is {ref}'s own clipping point.")
    notes += [
        "Pair check: temporal-only fit from adjacent brackets (frame_j − k·frame_i cancels "
        "chart texture & PRNU); % difference vs. main fit.",
        "Data: dr_summary.csv (per ISO) and dr_patches.csv (every patch measurement) in this "
        "folder.",
    ]
    if any(r.read_extrapolated for r in results):
        notes.append("* read noise extrapolated: darkest measured patch above the noise floor.")
    if any(r.nr_flag for r in results):
        notes.append("† noise reduction detected in the raw data (noise spatially smoothed): "
                     "gain, read noise and DR at these ISOs are biased.")
    warn = sum(len(r.warnings) for r in results)
    if warn:
        notes.append(f"{warn} warning(s) — see console output or the 'warnings' column of "
                     "dr_summary.csv.")
    ax_notes.text(0.0, 1.0, "\n".join(notes), transform=ax_notes.transAxes, fontsize=8.5,
                  color=INK_2, va="top", linespacing=1.6)

    name = f"{meta0.make} {meta0.model}".strip() or camera_dir.name
    fig.text(0.06, 1 - 0.42 / fig_h, f"{name} — dynamic range", fontsize=17, color=INK,
             weight="bold")
    fig.text(0.06, 1 - 0.68 / fig_h, f"{camera_label(camera_dir)}  ·  {n} ISO settings  ·  "
             f"{sum(len(r.frames) for r in results)} RAW frames  ·  "
             f"chart: DR_Grid {GRID_COLS}×{GRID_ROWS}", fontsize=10, color=INK_2)
    fig.savefig(out_path, dpi=130, facecolor=SURFACE)
    plt.close(fig)


# --------------------------------------------------------------------------- driver

def is_camera_dir(d: Path) -> bool:
    """A folder of camera files: RAW, or TIFFs (analysed if raw, else reported), or a camera
    with such files in its sample-N folders."""
    if any(is_camera_dir(s) for s in sample_dirs(d)):
        return True
    exts = RAW_EXTENSIONS | TIFF_EXTENSIONS
    return any(p.suffix.lower() in exts for p in d.glob("*")) or any(
        p.suffix.lower() in exts for p in d.glob("*/*"))


def _num(x, fmt="{:.6g}"):
    """CSV cell for a number: empty for nan/None so spreadsheets and pandas read it as missing."""
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return ""
    return fmt.format(x) if isinstance(x, float) else x


def write_csvs(results: list[IsoResult], camera_dir: Path) -> tuple[Path, Path]:
    """dr_summary.csv: one row per ISO (model + DR). dr_patches.csv: every patch measurement,
    enough to refit the noise model or re-plot without re-reading the RAW files.

    The summary is written last: it holds the version that --outdated goes by."""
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
                    _num(math.log2(st.mean / r.scale_of(st.color) / r.sat_dn))
                    if st.mean > 0 else "",
                    st.npix,
                ])

    meta0 = results[0].frames[0]
    w, h = frames_px(results[0].frames)
    diag = math.hypot(w, h)
    t_pdr = PDR_SNR * COC_DIVISOR / diag

    summary = camera_dir / "dr_summary.csv"
    cols = ["camera_folder", "make", "model", "iso", "n_frames",
            "bracket_exif_min_ev", "bracket_exif_max_ev",
            "bracket_measured_min_ev", "bracket_measured_max_ev", "bracket_slope",
            "black_level_dn", "saturation_dn", "saturation_source", "noise_model",
            "read_noise_dn", "gain_e_per_dn", "prnu",
            "read_noise_e", "full_well_e",
            "engineering_dr_ev", "photographic_dr_ev", "engineering_dr_measured_ev",
            "engineering_dr_snr1_ev",
            "pdr_signal_dn", "pdr_snr_per_pixel", "coc_divisor", "sensor_width_px",
            "sensor_height_px", "pair_read_noise_dn", "pair_gain_e_per_dn", "pair_leak",
            "dark_fpn_dn", "read_noise_extrapolated", "n_patch_measurements",
            "noise_corr_h", "noise_corr_v", "noise_bin2_ratio", "noise_bin4_ratio",
            "noise_reduction"]
    chans = sorted({c for r in results for c in r.channel_gain})
    cols += [f"gain_{c}_e_per_dn" for c in chans]
    cols += [f"channel_scale_{c}" for c in chans] + ["warnings", "analysis_version"]
    with open(summary, "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(cols)
        for r in results:
            meas = [m for m in r.measured_ev if math.isfinite(m)]
            g = r.fit.gain_e_per_dn
            wr.writerow([
                camera_label(camera_dir), meta0.make, meta0.model, r.iso, len(r.frames),
                _num(min(r.rel_ev)), _num(max(r.rel_ev)),
                _num(min(meas)) if meas else "", _num(max(meas)) if meas else "",
                _num(r.bracket_slope),
                _num(r.black), _num(r.sat_dn), r.sat_source, r.noise_model,
                _num(r.fit.read_noise), _num(g),
                _num(r.fit.prnu), _num(r.fit.read_noise * g), _num(r.sat_dn * g),
                _num(r.edr), _num(r.pdr), _num(r.edr_measured), _num(r.edr_snr1),
                _num(r.fit.signal_at_snr(t_pdr)), _num(t_pdr), _num(float(COC_DIVISOR)),
                w, h, _num(r.pair_read), _num(r.pair_gain), _num(r.pair_leak),
                _num(r.dark_fpn), int(r.read_extrapolated), r.n_fit,
                *[_num(r.texture.get(k, float("nan"))) for k in
                  ("corr_h", "corr_v", "bin2", "bin4")],
                int(bool(r.nr_flag)) if r.texture else "",
                *[_num(r.channel_gain.get(c, float("nan"))) for c in chans],
                *[_num(r.channel_scale.get(c, float("nan"))) for c in chans],
                " | ".join(r.warnings), __version__,
            ])
    return summary, patches


def _read_csv(path: Path) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


# How average_samples combines the columns of dr_summary.csv. Scale-like values get the geometric
# mean, the mean in stops: with it, EDR = log2(saturation / read noise) and PDR = log2(saturation
# / PDR signal) also hold for the averages. Columns not named here get the arithmetic mean.
AVG_GEOMETRIC = re.compile(r"saturation_dn|read_noise_dn|read_noise_e|full_well_e|pdr_signal_dn|"
                           r"pair_(read_noise|gain_e_per)_dn|gain_\w+|channel_scale_\w+")
AVG_SUM = {"n_frames", "n_patch_measurements"}
AVG_MIN = {"bracket_exif_min_ev", "bracket_measured_min_ev"}
AVG_MAX = {"bracket_exif_max_ev", "bracket_measured_max_ev", "read_noise_extrapolated",
           "noise_reduction"}
AVG_TEXT = {"saturation_source", "noise_model"}                         # the different ones
AVG_SAME = ("make", "model", "sensor_width_px", "sensor_height_px")     # expected to be equal


def _average_cell(col: str, cells: list[str]):
    """The samples' values of one dr_summary.csv column at one ISO, combined. Blank if a sample
    doesn't have the value: the others alone wouldn't be comparable with the averages."""
    if col in AVG_TEXT:
        return " / ".join(dict.fromkeys(c for c in cells if c))
    if "" in cells:
        return ""
    x = [float(c) for c in cells]
    if col in AVG_SUM:
        return int(sum(x))
    if col in AVG_MIN or col in AVG_MAX:
        return _num(min(x) if col in AVG_MIN else max(x))
    if AVG_GEOMETRIC.fullmatch(col):
        return _num(math.prod(x) ** (1 / len(x)))
    return _num(sum(x) / len(x))


def average_samples(camera_dir: Path, samples: list[Path]) -> None:
    """Write the average of the samples' results into the camera folder: dr_summary.csv with one
    row per ISO, every sample counting the same, and dr_patches.csv with all their patches.
    Reads the CSVs in the sample folders, so one sample can be re-analyzed without the others.
    A single sample's results are passed on as they are.

    An ISO that only some samples have is averaged over those and gets a warning: samples differ
    by a few tenths of a stop, so it doesn't line up with ISOs averaged over other samples."""
    several = len(samples) > 1
    if several:
        print(f"\n=== {camera_dir}: average of {', '.join(s.name for s in samples)} ===")
    data = {s.name: _read_csv(s / "dr_summary.csv") for s in samples}
    every = [r for rows in data.values() for r in rows]
    if len({float(r["coc_divisor"]) for r in every}) > 1:
        raise AnalysisError("average not updated: the samples were analyzed with different "
                            "--coc-divisor values. Re-run the whole camera folder.")
    notes = []
    for col in AVG_SAME:
        values = list(dict.fromkeys(r[col] for r in every))
        if len(values) > 1:
            notes.append(f"the samples differ in {col} ({', '.join(values)}): check that they are "
                         "the same camera in the same recording mode")
    for note in notes:
        print(f"  WARNING: {note}")

    # the first sample's columns, plus the per-color ones only other samples have
    cols = list(dict.fromkeys(c for r in every for c in r
                              if c not in ("warnings", "analysis_version")))
    out = []
    for iso in sorted({int(r["iso"]) for r in every}):
        rows = {name: r for name, rs in data.items() for r in rs if int(r["iso"]) == iso}
        row = {c: _average_cell(c, [r.get(c) or "" for r in rows.values()])
               for c in cols if c not in ("camera_folder", *AVG_SAME)}
        row |= {"camera_folder": camera_dir.resolve().name, **{c: every[0][c] for c in AVG_SAME}}
        row |= {"n_samples": len(rows), "samples": " ".join(rows)}
        warnings, shown = [], []
        if len(rows) < len(samples):
            warnings.append(f"only {' and '.join(rows)} of {len(samples)} samples tested at this "
                            "ISO: not directly comparable with the other ISOs")
        for label, key in (("EDR", "engineering_dr"), ("PDR", "photographic_dr")):
            each = [r[f"{key}_ev"] for r in rows.values()]
            x = [float(e) for e in each if e]
            spread = max(x) - min(x) if len(x) > 1 else float("nan")
            row[f"{key}_spread_ev"] = _num(spread)
            per = ", ".join(f"{float(e):.2f}" if e else "none" for e in each)
            avg = row[f"{key}_ev"]
            shown.append(f"{label} {f'{float(avg):.2f} EV' if avg != '' else 'none'} ({per})")
            if spread > SAMPLE_SPREAD:
                warnings.append(f"the samples' {label} differs by {spread:.2f} EV ({per})")
        if len({r["noise_model"] for r in rows.values()}) > 1:
            warnings.append("the samples' noise models are of different kinds ("
                            + ", ".join(f"{n}: {r['noise_model']}" for n, r in rows.items()) + ")")
        if several:
            print(f"  ISO {iso}: {' | '.join(shown)}")
        for w in warnings:
            print(f"         WARNING: {w}")
        warnings += notes + [f"{n}: {w}" if several else w for n, r in rows.items()
                             for w in r["warnings"].split(" | ") if w]
        row["warnings"] = " | ".join(warnings)
        # the oldest, so that --outdated finds the camera if any sample is
        row["analysis_version"] = min((r.get("analysis_version") or "" for r in rows.values()),
                                      key=version_key)
        out.append(row)
    cols += ["n_samples", "samples", "engineering_dr_spread_ev", "photographic_dr_spread_ev",
             "warnings", "analysis_version"]

    patches, summary = camera_dir / "dr_patches.csv", camera_dir / "dr_summary.csv"
    points = [{**r, "file": f"{s.name}/{r['file']}"} if several else r    # names can repeat
              for s in samples for r in _read_csv(s / "dr_patches.csv")]
    try:
        for path, fields, rows in ((patches, list(points[0]), points), (summary, cols, out)):
            with open(path, "w", newline="", encoding="utf-8") as fh:
                wr = csv.DictWriter(fh, fields)
                wr.writeheader()
                wr.writerows(rows)
    except OSError as e:
        raise AnalysisError(f"could not write {path} ({e.strerror}); it is probably open in "
                            "another program. Close it and re-run.") from e
    print(f"  -> {summary}")
    print(f"  -> {patches}")


def results_version(camera_dir: Path) -> str | None:
    """Version that wrote the folder's dr_summary.csv: "" if it doesn't say (written before
    versions were recorded), None if there is no dr_summary.csv."""
    path = camera_dir / "dr_summary.csv"
    if not path.is_file():
        return None
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        row = next(csv.DictReader(fh), {})
    return (row.get("analysis_version") or "").strip()


def version_key(version: str) -> tuple[int, ...]:
    """Sortable form of a version: "0.10.0" -> (0, 10, 0). One that is missing or can't be read
    gives (), older than every real version."""
    if not re.fullmatch(r"\d+(\.\d+)*", version):
        return ()
    return tuple(int(p) for p in version.split("."))


def outdated_cameras(cameras: list[Path]) -> list[Path]:
    """The camera folders whose results an older version of this script wrote (--outdated)."""
    old, missing = [], []
    for cam in cameras:
        version = results_version(cam)
        if version is None:
            missing.append(cam)
        elif version_key(version) < version_key(__version__):
            old.append((cam, version))
    print(f"{len(old)} of {len(cameras)} camera folder(s) have results older than version "
          f"{__version__}" + (":" if old else "."))
    for cam, version in old:
        print(f"  {cam} ({version or 'no version recorded'})")
    if missing:
        print("Skipped, no results yet (run without --outdated to analyze): "
              + ", ".join(map(str, missing)))
    return [cam for cam, _ in old]


def sort_loose_files(camera_dir: Path) -> None:
    """Move RAW files lying directly in the camera folder into its ISO folders, as
    sort_by_iso.py does. Not done in a folder that is an ISO folder itself (samples/a7rv/100),
    nor in one with its own exposure.md, which has to stay with the files it describes.
    Raises AnalysisError if a file can't be moved because its ISO folder already has one with
    that name: the analysis would count a copied frame twice."""
    if folder_iso(camera_dir.resolve()) is not None or (camera_dir / EXPOSURE_SHEET).is_file():
        return
    loose = [p for p in camera_dir.iterdir() if p.is_file() and is_raw_file(p)]
    if not loose:
        return
    from sort_by_iso import sort_camera     # not at the top: sort_by_iso imports this module
    try:
        sort_camera(camera_dir, dry_run=False, fix=False)
    except OSError as e:
        raise AnalysisError(f"could not sort the RAW files into ISO folders ({e}). Close any "
                            "program that has them open and re-run; files already moved are "
                            "fine where they are.") from e
    # a file without an ISO also stays; discover() explains what to do about that
    clash = [p.name for p in loose if p.exists() and read_iso(p) is not None]
    if clash:
        raise AnalysisError(f"{len(clash)} RAW file(s) in {camera_dir} could not be moved, because "
                            "their ISO folder already has a file with that name: "
                            f"{', '.join(clash[:5])}{', ...' if len(clash) > 5 else ''}. Delete "
                            "them if they are copies, else rename them, and re-run.")


def run_camera(camera_dir: Path, margin: float, debug: bool, errors: list[str],
               new_info: list[str]):
    """Analyze one camera folder. An ISO that fails is reported, added to `errors` and left
    out of the outputs. Raises AnalysisError if the camera can't be analyzed at all.
    A camera.json created for the folder is added to `new_info`."""
    print(f"\n=== {camera_dir} ===")
    sort_loose_files(camera_dir)
    groups = discover(camera_dir)
    try:
        created = create_camera_json(camera_dir, next(iter(groups.values()))[0].path,
                                     is_sample=sample_number(camera_dir.resolve()) is not None)
        if created:
            new_info.append(created)
    except Exception as e:      # the analysis does not need it: never stop for it
        print(f"  WARNING: could not create camera.json: {e}")
    debug_dir = camera_dir / "debug" if debug else None
    results, failed = [], []
    for iso, metas in groups.items():
        try:
            results.append(analyse_iso(iso, metas, margin, debug_dir, camera_dir))
        except AnalysisError as e:
            failed.append(f"ISO {iso}: {e}")
            errors.append(f"{camera_dir}, ISO {iso}: {e}")
            sys.stdout.flush()
            print(f"         ERROR: ISO {iso} skipped: {e}", file=sys.stderr)
    if not results:
        raise AnalysisError("no ISO could be analyzed:\n  " + "\n  ".join(failed))
    printed = {r.iso: set(r.warnings) for r in results}
    scaling = apply_channel_scaling(results)
    if scaling:
        print(f"  NOTE: {scaling}")
        for r in results:
            print(f"    ISO {r.iso}: {r.n_fit} {r.noise_model} patch measurements | "
                  f"read {r.fit.read_noise:.2f} DN | gain {r.fit.gain_e_per_dn:.3f} e-/DN | "
                  f"sat {r.sat_dn:.0f} DN | EDR {r.edr:.2f} EV | PDR {r.pdr:.2f} EV | "
                  f"pair check: read {r.pair_read:.2f} DN, gain {r.pair_gain:.3f} e-/DN")
            for w in r.warnings:
                if w != scaling and w not in printed[r.iso]:
                    print(f"         WARNING: {w}")
    camera_note = flag_noise_reduction(results)
    nr = [r.iso for r in results if r.nr_flag]
    if nr:
        print(f"  WARNING: noise reduction detected at ISO {', '.join(map(str, nr))}")
    if camera_note:
        print(f"  WARNING: {camera_note}")
        for r in results:
            r.warnings.append(camera_note)
    out = camera_dir / "dr_results.png"
    try:
        plot_results(results, camera_dir, out)
    except OSError as e:
        raise AnalysisError(f"could not write {out} ({e.strerror}); it is probably open in "
                            f"another program. Close it and re-run. The CSVs were not "
                            f"updated either.") from e
    summary, patches = write_csvs(results, camera_dir)      # last: they record the version
    print(f"  -> {out}")
    print(f"  -> {summary}")
    print(f"  -> {patches}")
    if debug_dir:
        print(f"  -> {debug_dir}{Path('/')}iso_*_patches.jpg (patch detection overlays)")


def run_samples(camera_dir: Path, samples: list[Path], margin: float, debug: bool,
                errors: list[str], new_info: list[str]):
    """Analyze each sample-N folder of a camera as run_camera does, then average them. Raises
    AnalysisError, leaving the old average alone, if a sample can't be analyzed at all."""
    outside = sorted({q.relative_to(camera_dir).parts[0] for glob in ("*", "*/*")
                      for q in camera_dir.glob(glob) if is_raw_file(q)}
                     - {s.name for s in samples})
    if outside:
        raise AnalysisError(f"RAW files both in and outside the sample-N folders (outside: "
                            f"{', '.join(outside[:8])}{', ...' if len(outside) > 8 else ''}). "
                            "Move them into a sample-N folder of their own.")
    failed = []
    for s in samples:
        try:
            run_camera(s, margin, debug, errors, new_info)
        except AnalysisError as e:
            if len(samples) == 1:
                raise               # reported by main; there is no average to speak of
            failed.append(s.name)
            errors.append(f"{s}: {e}")
            sys.stdout.flush()
            print(f"\nERROR ({s}): {e}", file=sys.stderr)
    try:
        created = create_general_json(camera_dir, samples[0])
        if created:
            new_info.append(created)
    except Exception as e:      # the analysis does not need it: never stop for it
        print(f"\n  WARNING: could not create {camera_dir / 'camera.json'} from the one in "
              f"{samples[0].name}: {e}")
    if failed:
        raise AnalysisError(f"average not updated, because {', '.join(failed)} could not be "
                            "analyzed")
    average_samples(camera_dir, samples)


def analyze(path: Path, margin: float, debug: bool, errors: list[str], new_info: list[str]):
    """Analyze a camera folder, with or without sample-N folders, or a single sample-N folder,
    which also updates its camera's average."""
    samples = sample_dirs(path)
    if samples:
        run_samples(path, samples, margin, debug, errors, new_info)
        return
    run_camera(path, margin, debug, errors, new_info)
    if sample_number(path.resolve()) is not None:
        camera_dir = path.resolve().parent
        samples = sample_dirs(camera_dir)
        missing = [s.name for s in samples if results_version(s) is None]
        if missing:
            print(f"  The average in {camera_dir} was not updated: no results yet for "
                  f"{', '.join(missing)}")
        else:
            average_samples(camera_dir, samples)


def main(argv=None):
    global EV_STEP, COC_DIVISOR
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("paths", nargs="+", type=Path,
                    help="camera folder(s) (e.g. samples/a7rv), a parent folder of camera "
                         "folders (e.g. samples), or one sample of a camera "
                         "(e.g. samples/a7rv/sample-2)")
    ap.add_argument("--outdated", action="store_true",
                    help="only re-analyze cameras whose dr_summary.csv was written by a version "
                         f"older than this one ({__version__}) or records no version; cameras "
                         "without results are skipped")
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
        if sample_dirs(p):
            cameras.append(p)           # one camera with several samples
        elif any(q.is_dir() and is_camera_dir(q) and folder_iso(q) is None for q in p.iterdir()):
            cameras += sorted(q for q in p.iterdir()
                              if q.is_dir() and folder_iso(q) is None and is_camera_dir(q))
        else:
            cameras.append(p)           # a folder without RAW files is reported below
    if args.outdated:
        cameras = outdated_cameras(cameras)

    errors, new_info = [], []
    for cam in cameras:
        try:
            analyze(cam, args.margin, not args.no_debug, errors, new_info)
        except AnalysisError as e:
            errors.append(f"{cam}: {e}")
            sys.stdout.flush()
            print(f"\nERROR ({cam}): {e}", file=sys.stderr)
    if new_info:
        print(f"\nCreated {len(new_info)} camera.json with the make and model the files record; "
              "check them and fill in the rest by hand:")
        for line in new_info:
            print(f"  {line}")
        sys.stdout.flush()
    if errors:
        print(f"\n{len(errors)} error(s); these were skipped:", file=sys.stderr)
        for e in errors:
            print(f"  {e.splitlines()[0]}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())

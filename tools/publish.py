"""Copy the viewer's data from samples\\ into site\\data\\ for publishing (GitHub Pages).

    .venv\\Scripts\\python tools\\publish.py                 # samples\\ -> site\\data\\ (CSVs only)
    .venv\\Scripts\\python tools\\publish.py --png --debug   # also the static report and overlays
    .venv\\Scripts\\python tools\\publish.py --remove        # also drop cameras gone from samples\\

Per camera folder that has a dr_summary.csv, copies dr_summary.csv and dr_patches.csv, which is
all the page needs (about 1.4 MB per camera). Two optional extras are left out by default to keep
the site and the git history small:
    --png     dr_results.png (~0.8 MB per camera; the page redraws everything in it)
    --debug   debug\\iso_<ISO>_patches.jpg (~7 MB per camera; chart-detection overlays)
Both are per sample (samples\\<camera>\\sample-N\\), so they are only available for a camera with a
single sample. For a camera that is in samples\\, files published earlier that are no longer
selected are removed.

Cameras published earlier whose folder is no longer in samples\\ are kept, both their files and
their cameras.json entry, so samples\\ only needs to hold the cameras being added or updated.
Pass --remove to delete them instead.

RAW files are never touched. Writes site\\data\\cameras.json, the list of camera folders the page
reads (a static host can't list directories), with the make, model, release year and sensor specs
from each folder's camera.json where it has them (only those fields, never the owner; camera.json
itself is not published). Unchanged files are left alone, so a commit only contains what really
changed.

Standard library only.
"""

from __future__ import annotations

import argparse
import filecmp
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
SITE_DATA = ROOT / "site" / "data"

CAMERA_FILES = ("dr_summary.csv", "dr_patches.csv")
PNG_FILE = "dr_results.png"
CAMERA_INFO = "camera.json"       # per-camera make/model/owner/sensor info, completed by hand
# the only fields of it that are published
INFO_TEXT = ("make", "model")
INFO_YEAR = "release-year"
INFO_SENSOR = "sensor-info"
SENSOR_NUMBERS = ("horizontal", "vertical", "width", "height")   # px, px, mm, mm
SENSOR_TEXT = ("technology",)
DEBUG_RE = re.compile(r"iso_(\d+)_patches\.jpg$", re.I)
SAMPLE_RE = re.compile(r"sample[\s_-]*\d+", re.I)     # as in dr_analysis.py (sample_number)


def camera_files(cam_dir: Path, debug: bool = True, png: bool = True) -> dict[str, Path]:
    """Published name (relative to the camera folder, '/'-separated) -> source file. The PNG and
    the overlays are those of the camera's only sample; with several there are none, since the
    camera folder then holds an average."""
    out = {name: cam_dir / name for name in CAMERA_FILES if (cam_dir / name).is_file()}
    samples = [d for d in cam_dir.iterdir() if d.is_dir() and SAMPLE_RE.fullmatch(d.name.strip())]
    if len(samples) > 1:
        return out
    src = samples[0] if samples else cam_dir
    if png and (src / PNG_FILE).is_file():
        out[PNG_FILE] = src / PNG_FILE
    if debug and (src / "debug").is_dir():
        for p in sorted((src / "debug").iterdir()):
            if p.is_file() and DEBUG_RE.match(p.name):
                out[f"debug/{p.name}"] = p
    return out


def _texts(data: dict, keys) -> dict:
    return {k: v.strip() for k in keys if isinstance(v := data.get(k), str) and v.strip()}


def _numbers(data: dict, keys) -> dict:
    return {k: v for k in keys
            if isinstance(v := data.get(k), (int, float)) and not isinstance(v, bool) and v > 0}


def camera_info(cam_dir: Path) -> dict:
    """make, model, release year and sensor specs from the folder's camera.json, the ones that are
    filled in. Only these fields are published, never the file itself: camera.json also holds the
    owner's name."""
    path = cam_dir / CAMERA_INFO
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        print(f"warning: {path}: {e}; using the EXIF make and model", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        return {}
    out = {**_texts(data, INFO_TEXT), **_numbers(data, (INFO_YEAR,))}
    sensor = data.get(INFO_SENSOR)
    if isinstance(sensor, dict):
        specs = {**_numbers(sensor, SENSOR_NUMBERS), **_texts(sensor, SENSOR_TEXT)}
        if specs:
            out[INFO_SENSOR] = specs
    return out


def camera_entry(cam_dir: Path, files) -> dict:
    """One cameras.json entry. `files` = published names available for this camera.
    The camera.json fields are there only when it has them; for make/model the page then falls
    back to EXIF."""
    debug = sorted(int(m.group(1)) for f in files if (m := DEBUG_RE.search(f)) and f.startswith("debug/"))
    return {
        "folder": cam_dir.name,
        **camera_info(cam_dir),
        "has_patches": "dr_patches.csv" in files,
        "has_png": PNG_FILE in files,
        "debug_isos": debug,
    }


def scan(samples: Path, debug: bool = True, png: bool = True) -> list[tuple[Path, dict[str, Path]]]:
    """Camera folders under `samples` that have a dr_summary.csv, with their publishable files."""
    if not samples.is_dir():
        return []
    return [(d, camera_files(d, debug, png)) for d in sorted(samples.iterdir())
            if d.is_dir() and (d / "dr_summary.csv").is_file()]


def cameras_json(entries: dict[str, dict]) -> str:
    """cameras.json text for entries by folder name, in folder order."""
    return json.dumps({"cameras": [entries[name] for name in sorted(entries, key=Path)]},
                      indent=1, ensure_ascii=False) + "\n"


def published_entries(index: Path) -> dict[str, dict]:
    """Folder name -> entry of an existing cameras.json; empty if there is none yet. Raises
    ValueError if it is unreadable."""
    if not index.is_file():
        return {}
    try:
        return {e["folder"]: e for e in json.loads(index.read_text(encoding="utf-8-sig"))["cameras"]}
    except (KeyError, TypeError) as e:
        raise ValueError(f"unexpected structure ({e!r})") from e


def published_dirs(out: Path) -> list[Path]:
    """Published camera folders (only folders this script made)."""
    if not out.is_dir():
        return []
    return [d for d in sorted(out.iterdir()) if d.is_dir() and (d / "dr_summary.csv").is_file()]


def kept_entry(cam_dir: Path, old_entries: dict[str, dict]) -> dict:
    """Entry of a published camera that isn't in samples\\: its existing one, else one built from
    its published files."""
    return old_entries.get(cam_dir.name) or camera_entry(cam_dir, camera_files(cam_dir))


def publish(samples: Path, out: Path, debug: bool, png: bool, remove: bool = False) -> int:
    cams = scan(samples, debug, png)
    if not cams:
        print(f"No camera folders with a dr_summary.csv under {samples}", file=sys.stderr)
        return 1
    index = out / "cameras.json"
    old_entries = {}
    if not remove:
        # the only copy of the make/model/sensor info of cameras that left samples\, so don't
        # overwrite it if it can't be read
        try:
            old_entries = published_entries(index)
        except ValueError as e:
            print(f"error: {index}: {e}; fix or restore it first", file=sys.stderr)
            return 1
    out.mkdir(parents=True, exist_ok=True)
    copied = removed = 0
    total = 0
    for cam_dir, files in cams:
        dest = out / cam_dir.name
        n_new = 0
        for rel, src in files.items():
            dst = dest / rel
            total += src.stat().st_size
            if dst.is_file() and filecmp.cmp(src, dst, shallow=False):
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n_new += 1
        # files published earlier that are no longer wanted (extras not selected, deleted ISO)
        if dest.is_dir():
            for p in sorted(dest.rglob("*"), reverse=True):
                rel = p.relative_to(dest).as_posix()
                if p.is_file() and rel not in files:
                    p.unlink()
                    removed += 1
                elif p.is_dir() and not any(p.iterdir()):
                    p.rmdir()
        copied += n_new
        print(f"  {cam_dir.name:<20} {len(files):>3} files" + (f"  ({n_new} updated)" if n_new else ""))

    # published cameras that are no longer in samples\
    entries = {d.name: camera_entry(d, files) for d, files in cams}
    kept = 0
    for d in published_dirs(out):
        if d.name in entries:
            continue
        if remove:
            shutil.rmtree(d)
            print(f"  {d.name:<20} removed (not in {samples.name})")
            removed += 1
        else:
            entries[d.name] = kept_entry(d, old_entries)
            kept += 1

    text = cameras_json(entries)
    if not index.exists() or index.read_bytes() != text.encode():
        index.write_bytes(text.encode())          # LF line ends on every OS
        copied += 1
    print(f"{len(cams)} camera(s), {total / 1e6:.1f} MB -> {out}  "
          f"({copied} file(s) written, {removed} removed)")
    if kept:
        print(f"{kept} published camera(s) not in {samples.name} kept (--remove deletes them)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--samples", type=Path, default=SAMPLES, help="camera folders (default: samples\\)")
    ap.add_argument("--out", type=Path, default=SITE_DATA, help="destination (default: site\\data\\)")
    ap.add_argument("--png", action="store_true", help="also publish dr_results.png")
    ap.add_argument("--debug", action="store_true", help="also publish the debug overlay JPEGs")
    ap.add_argument("--remove", action="store_true",
                    help="delete published cameras whose folder is no longer in samples\\")
    a = ap.parse_args()
    return publish(a.samples.resolve(), a.out.resolve(), debug=a.debug, png=a.png, remove=a.remove)


if __name__ == "__main__":
    sys.exit(main())

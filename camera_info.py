"""Creates a camera folder's camera.json (make, model, owner, release year, sensor specs) with
the make and model read from a RAW file. Everything else is left blank to fill in by hand; in
particular the owner is never taken from a file, not even from an EXIF artist or owner tag.
An existing camera.json is never changed.

With sample-N folders, each has a camera.json with that sample's owner and optionally notes, and
the camera folder has a general one without either.
"""

from __future__ import annotations

import io
import json
import re
from pathlib import Path

import exifread
import rawpy

from sensor_formats import handler_for

CAMERA_INFO = "camera.json"
SAMPLE_FIELDS = ("owner", "notes")      # about one sample, so not in a general camera.json

# Brand names as they are normally written; EXIF has them as "NIKON CORPORATION", "SONY", ...
# A name that contains another one comes first.
BRANDS = ("Konica Minolta", "Minolta", "Apple", "Canon", "Casio", "DJI", "Epson", "Fujifilm",
          "Google", "GoPro", "Hasselblad", "Kodak", "Leaf", "Leica", "Mamiya", "Nikon",
          "Olympus", "Panasonic", "Pentax", "Phase One", "Ricoh", "Samsung", "Sigma", "Sony")


def _exif_make_model(data) -> tuple[str, str]:
    """EXIF make and model, "" where absent, without the padding of fixed-width fields
    ("NC2000G         FILE VERSION 3")."""
    try:
        tags = exifread.process_file(data, details=False)
    except Exception:       # exifread raises all sorts on formats it doesn't know
        tags = {}
    return tuple(re.split(r"\s{2,}|\0", str(tags.get(f"Image {name}", "")).strip())[0]
                 for name in ("Make", "Model"))


def _recorded_make_model(path: Path) -> tuple[str, str]:
    """Make and model as the file has them, from the first place that names a model."""
    with open(path, "rb") as fh:
        found = _exif_make_model(fh)
        if found[1]:
            return found
        fh.seek(0)
        head = fh.read(1 << 20)
    if head[:4] == b"\0MRM" and (start := head.find(b"MM\0*")) > 0:
        found = _exif_make_model(io.BytesIO(head[start:]))      # Minolta .mrw: EXIF after a header
        if found[1]:
            return found
    handler = handler_for(path)
    if hasattr(handler, "make_model"):
        return handler.make_model(path)
    try:
        with rawpy.imread(str(path)) as r:
            thumb = r.extract_thumb()
        if thumb.format == rawpy.ThumbFormat.JPEG:
            # LibRaw adds the make and model to a preview without EXIF data of its own
            return _exif_make_model(io.BytesIO(thumb.data))
    except rawpy.LibRawError:
        pass
    return found


def brand_and_model(make: str, model: str) -> tuple[str, str]:
    """("NIKON CORPORATION", "NIKON D810") -> ("Nikon", "D810"). A brand at the start of the
    model wins over the make: Pentax bodies made by Ricoh say "RICOH IMAGING" / "PENTAX K-1"."""
    brand = next((b for b in BRANDS if model.lower().startswith(b.lower() + " ")), None) or next(
        (b for b in BRANDS if b.lower() in make.lower()), make)
    if brand and model.lower().startswith(brand.lower() + " "):
        model = model[len(brand):].strip()
    return brand, model


def _write_new(path: Path, info: dict) -> str:
    """Write a new camera.json. Returns a line for the report."""
    with open(path, "x", encoding="utf-8") as fh:       # "x": never overwrite
        json.dump(info, fh, indent=4, ensure_ascii=False)
    name = f"{info.get('make') or ''} {info.get('model') or ''}".strip()
    return f"{path}: {name or 'the files do not name the make and model'}"


def create_general_json(camera_dir: Path, sample_dir: Path) -> str | None:
    """Create the general camera.json of a camera with sample-N folders from one sample's, unless
    it has one. Returns a line for the report, or None if nothing was created."""
    path = camera_dir / CAMERA_INFO
    if path.exists():
        return None
    info = json.loads((sample_dir / CAMERA_INFO).read_text(encoding="utf-8-sig"))
    return _write_new(path, {k: v for k, v in info.items() if k not in SAMPLE_FIELDS})


def create_camera_json(camera_dir: Path, raw_file: Path, is_sample: bool = False) -> str | None:
    """Create the folder's camera.json from one of its RAW files unless it has one; a sample-N
    folder's also gets an empty notes field. Returns a line for the report, or None if nothing
    was created."""
    path = camera_dir / CAMERA_INFO
    if path.exists():
        return None
    make, model = brand_and_model(*_recorded_make_model(raw_file))
    info = {"make": make, "model": model, "owner": "", **({"notes": ""} if is_sample else {}),
            "release-year": None,
            "sensor-info": {"horizontal": None, "vertical": None, "width": None, "height": None,
                            "technology": ""}}
    return _write_new(path, info)

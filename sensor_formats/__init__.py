"""Sensor-format modules: handling for RAW formats that LibRaw's generic data doesn't
describe correctly.

dr_analysis.py reads every file through LibRaw unless its extension is listed in
HANDLERS; then the named module in this package is imported (only when such a file is
found) and used instead. A format module provides:

    load_raw(meta) -> RawFrame
        the visible raw data, color layout, black level and pixel dimensions of one frame
    handles(path) -> bool                  (optional)
        False if this particular file is ordinary and should go through LibRaw (for an
        extension shared by several sensor types, such as Fujifilm .raf)
    saturation(metas, brightest_frame) -> Saturation | None        (optional)
        clipping level of one ISO; metas are sorted by exposure, brightest last.
        Without it, or when it returns None, the generic detection in dr_analysis.py is
        used. Shared helpers (load_libraw, soft_clip, apply_flip) are in base.py;
        load_libraw is the generic LibRaw reader, for a module that corrects only part
        of LibRaw's data.
    make_model(path) -> (make, model)      (optional)
        for a new camera.json, if the format records them outside EXIF

TIFFs reach a module only if LibRaw recognizes them as raw (dr_analysis.is_raw_file);
processed TIFFs are never analysed.

Raise base.AnalysisError for anything that should stop the analysis of a file.
To support a new format, add a module here and its extensions to HANDLERS.
"""

from __future__ import annotations

import importlib
from pathlib import Path

HANDLERS = {
    ".x3f": "x3f",          # Sigma Foveon: per-frame black from the CAMF dark shields
    ".raf": "superccd",     # Fujifilm SuperCCD: diagonal photosite layout
    ".tif": "kodak_tiff",   # Kodak DCS raw in a TIFF: per-frame black from the maker note
    ".tiff": "kodak_tiff",
}


def handler_for(path: Path):
    """The format module for this file, or None to use LibRaw's generic data."""
    name = HANDLERS.get(Path(path).suffix.lower())
    if not name:
        return None
    module = importlib.import_module(f".{name}", __name__)
    handles = getattr(module, "handles", None)
    return module if handles is None or handles(Path(path)) else None

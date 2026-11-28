"""Sensor-format modules: handling for RAW formats that LibRaw's generic data doesn't
describe correctly.

dr_analysis.py reads every file through LibRaw unless its extension is listed in
HANDLERS; then the named module in this package is imported (only when such a file is
found) and used instead. A format module provides:

    EXTENSIONS                set of lower-case extensions it handles
    load_raw(meta) -> RawFrame
        the visible raw data, colour layout, and black level of one frame
    saturation(metas) -> Saturation        (optional)
        clipping level of one ISO; metas are sorted by exposure, brightest last.
        Without it, the generic detection in dr_analysis.py is used.

Raise base.AnalysisError for anything that should stop the analysis of a file.
To support a new format, add a module here and its extensions to HANDLERS.
"""

from __future__ import annotations

import importlib
from pathlib import Path

HANDLERS = {
    ".x3f": "x3f",          # Sigma Foveon: per-frame black from the CAMF dark shields
}


def handler_for(path: Path):
    """The format module for this file, or None to use LibRaw's generic data."""
    name = HANDLERS.get(Path(path).suffix.lower())
    return importlib.import_module(f".{name}", __name__) if name else None

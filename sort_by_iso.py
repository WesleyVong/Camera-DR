"""
Sort a camera folder's RAW files into ISO sub-folders based on the ISO in their metadata.

    samples/a7rv/DSC0001.ARW  (ISO 100)    ->  samples/a7rv/100/DSC0001.ARW

* Only RAW files directly in the camera folder are sorted (the same files
  dr_analysis.py reads, including TIFFs that hold raw data). Companion files with the
  same name (e.g. DSC0001.JPG, DSC0001.xmp) move together with their RAW.
* Files without an ISO in their metadata stay where they are and are listed.
* Nothing is ever overwritten: if the destination already has a file with that name,
  the file is skipped and reported.
* --fix also re-files RAWs already inside an ISO folder whose ISO disagrees
  (the mismatch dr_analysis.py refuses to run with).
* --dry-run prints the plan without moving anything.

dr_analysis.py does the same (without --fix) to every camera folder it analyzes.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict
from pathlib import Path

from dr_analysis import folder_iso, is_raw_file, read_iso, sample_dirs


def companions(raw: Path) -> list[Path]:
    """Non-RAW files next to `raw` sharing its stem (JPEG preview, XMP sidecar, ...)."""
    return sorted(p for p in raw.parent.iterdir()
                  if p.is_file() and p != raw and p.stem == raw.stem
                  and not is_raw_file(p))


def plan(camera_dir: Path, fix: bool):
    """Return (moves [(src, dst_dir, iso)], no_iso [paths], already_ok count)."""
    candidates = [p for p in camera_dir.iterdir() if p.is_file() and is_raw_file(p)]
    if fix:
        for d in camera_dir.iterdir():
            if d.is_dir() and folder_iso(d) is not None:
                candidates += [p for p in d.iterdir() if p.is_file() and is_raw_file(p)]
    moves, no_iso, ok = [], [], 0
    for p in sorted(candidates):
        iso = read_iso(p)
        if iso is None:
            no_iso.append(p)
            continue
        if p.parent != camera_dir and folder_iso(p.parent) == iso:
            ok += 1
            continue
        moves.append((p, camera_dir / str(iso), iso))
    return moves, no_iso, ok


def existing_iso_dir(camera_dir: Path, iso: int) -> Path:
    """Reuse an existing folder for this ISO ('ISO100', 'iso_100'), else '<iso>'."""
    for d in camera_dir.iterdir():
        if d.is_dir() and folder_iso(d) == iso:
            return d
    return camera_dir / str(iso)


def sort_camera(camera_dir: Path, dry_run: bool, fix: bool) -> int:
    """Sort one camera folder and print what was done. Returns the number of files that could
    not be sorted."""
    moves, no_iso, ok = plan(camera_dir, fix)
    if not moves:
        print("  Nothing to sort." + (f" ({ok} file(s) already in the right ISO folder)"
                                      if ok else ""))
    problems = 0
    moved = Counter()
    for src, _, iso in moves:
        dst_dir = existing_iso_dir(camera_dir, iso)
        group = [src] + companions(src)
        clash = [p for p in group if (dst_dir / p.name).exists()]
        rel = src.relative_to(camera_dir)
        if clash:
            problems += 1
            print(f"  SKIP  {rel}: {dst_dir.name}/{clash[0].name} already exists")
            continue
        extra = f" (+{', '.join(p.suffix for p in group[1:])})" if len(group) > 1 else ""
        print(f"  {'would move' if dry_run else 'move'}  {rel} -> {dst_dir.name}/{extra}")
        if not dry_run:
            dst_dir.mkdir(exist_ok=True)
            for p in group:
                p.rename(dst_dir / p.name)      # not shutil.move: it copies a locked file
        moved[iso] += 1
    for p in no_iso:
        problems += 1
        print(f"  LEFT  {p.relative_to(camera_dir)}: no ISO in metadata (sort by hand, add exposure.md)")

    # Summary: frames per ISO folder after sorting (or as planned)
    counts = Counter()
    for d in camera_dir.iterdir():
        if d.is_dir() and folder_iso(d) is not None:
            counts[folder_iso(d)] += sum(1 for p in d.iterdir()
                                         if p.is_file() and is_raw_file(p))
    if dry_run:
        counts.update(moved)
        for src, _, iso in moves:
            if src.parent != camera_dir:          # --fix: leaving its old folder
                counts[folder_iso(src.parent)] -= 1
    counts = Counter({k: v for k, v in counts.items() if v > 0})
    if counts:
        typical = Counter(counts.values()).most_common(1)[0][0]
        print(f"\n  {'Planned' if dry_run else 'Result'}: {sum(moved.values())} RAW file(s) "
              f"{'to move' if dry_run else 'moved'}; frames per ISO folder:")
        for iso in sorted(counts):
            flag = (f"   <- differs from the usual {typical}; incomplete bracket?"
                    if counts[iso] != typical else "")
            print(f"    ISO {iso:>6}: {counts[iso]}{flag}")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[1].strip(),
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog=__doc__.split("\n\n", 2)[2])
    ap.add_argument("camera_dirs", nargs="+", type=Path, help="camera folder(s), e.g. samples/a7rv")
    ap.add_argument("--dry-run", action="store_true", help="show what would move, change nothing")
    ap.add_argument("--fix", action="store_true",
                    help="also re-file RAWs already in an ISO folder whose ISO disagrees")
    args = ap.parse_args(argv)
    problems = 0
    for d in args.camera_dirs:
        if not d.is_dir():
            ap.error(f"{d} is not a folder")
        for s in sample_dirs(d) or [d]:         # each sample-N folder has its own ISO folders
            print(f"=== {s} ===")
            problems += sort_camera(s, args.dry_run, args.fix)
    if problems:
        print(f"\n{problems} file(s) could not be sorted (see SKIP / LEFT above).")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

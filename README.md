# Camera dynamic range from a monitor chart

`dr_analysis.py` measures a camera's **engineering** and **photographic dynamic range** from
bracketed RAW photos of `DR_Grid.jpg` shown on a monitor. `sort_by_iso.py` sorts those photos
into the per-ISO folders `dr_analysis.py` reads.

## Setup

The commands below are for Windows PowerShell. On macOS or Linux, use `python3` for `py` and
`.venv/bin/python` for `.venv\Scripts\python`.

```powershell
cd Camera-DR   # the folder you cloned or unpacked this project into
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## 1. Shoot the chart

1. Put the camera on a tripod with the chart covering the image center and the chart's white
   border visible on all four sides. Slight defocus is fine (it hides the monitor's pixel grid).
2. Show `DR_Flat.jpg` full screen and set the exposure so it meters 0 EV.
3. Switch to `DR_Grid.jpg` and shoot a bracket (e.g. −6, −3, 0, +3, +6 EV) without moving the camera.
4. Repeat for each ISO.

Copy the RAW files into one folder per camera, e.g. `samples\a7rv\`.

## 2. Sort the shots by ISO: `sort_by_iso.py`

You can skip this step: `dr_analysis.py` sorts any RAWs it finds directly in a camera folder the
same way before it analyzes them. Run it yourself to preview the moves, or to repair wrongly
sorted files with `--fix`, which `dr_analysis.py` never does.

```powershell
.venv\Scripts\python sort_by_iso.py samples\a7rv --dry-run   # preview what would move
.venv\Scripts\python sort_by_iso.py samples\a7rv             # move into 100\, 200\, ...
```

| Option | Meaning |
|---|---|
| `--dry-run` | Show what would move; change nothing |
| `--fix` | Also move RAWs that are already in the wrong ISO folder |

* Each RAW goes into a folder named after the ISO in its metadata. An existing folder like `ISO100` is reused.
* Files with the same name and a different extension (JPEG, `.xmp`) move with their RAW.
* Nothing is overwritten. Files without an ISO in their metadata stay where they are and are
  listed: sort those by hand and add an `exposure.md` (see below).
* The summary flags any ISO whose frame count differs from the rest (an incomplete bracket).

The result should look like this:

```
samples/
  <camera>/          one folder per camera, any name
    <iso>/           e.g. 100, ISO100, iso_3200
      *.ARW|*.CR3|*.NEF|*.RAF|*.DNG|...   the bracketed frames for that ISO
      exposure.md    only if the files don't record ISO/shutter/aperture
```

## 3. Analyze: `dr_analysis.py`

```powershell
# one camera
.venv\Scripts\python dr_analysis.py samples\a7rv

# every camera folder under samples\
.venv\Scripts\python dr_analysis.py samples

# only the cameras whose results an older version of the script wrote
.venv\Scripts\python dr_analysis.py samples --outdated
```

| Option | Default | Meaning |
|---|---|---|
| `--outdated` | off | Only re-analyze cameras whose `dr_summary.csv` was written by an older version of the script, or has no version. Cameras without results are skipped. The other options aren't remembered from the earlier run, so pass them again if you used any |
| `--margin` | `0.25` | Fraction trimmed from each side of a patch before measuring (0.25 = central 50%) |
| `--ev-step` | `1/3` | Camera exposure scale, used to turn nominal EXIF values into exact ones. Use `0.5` for half-stop cameras, `0` to take EXIF as-is |
| `--coc-divisor` | `1442` | Circle of confusion = sensor diagonal / this (0.030 mm on full frame) |
| `--no-debug` | off | Skip the patch-overlay images |

Output, written into each camera folder:

| File | Contents |
|---|---|
| `dr_results.png` | SNR vs. signal, noise vs. signal, DR vs. ISO, and a summary table |
| `dr_summary.csv` | One row per ISO: noise model, DR results, checks, and the script version that wrote it (`analysis_version`) |
| `dr_patches.csv` | Every patch measurement (one row per frame × patch × color) |
| `camera.json` | Camera specs, with only the make and model filled in. Only created if the folder has none; see below |
| `debug\iso_<ISO>_patches.jpg` | Detected chart grid and measured patches. Check these when adding a new camera |

RAW files directly in the camera folder are first moved into ISO folders, as in step 2. This is
skipped if you pass a single ISO folder (`samples\a7rv\100`), or if the camera folder has its own
`exposure.md`. If an ISO folder already has a file with the same name, the camera is skipped with an
error, because a copied frame would be counted twice.

If an ISO folder's name contains a number that doesn't match the ISO in a file's metadata,
the run stops and lists the files to move. Other errors (e.g. the chart isn't found at one
ISO) skip that ISO or camera; all errors are listed at the end and the script exits with code 1.

The version is `__version__` in `dr_analysis.py`. Raise it with any change that can alter the
results (including in `sensor_formats`), then run with `--outdated` to bring every camera up to date.

### `camera.json` (camera specs)

A camera folder without a `camera.json` gets one with the `make` and `model` its RAW files record.
Check their spelling, mostly on Kodak bodies (`DCS620C` is a DCS 620), and fill in the rest by
hand: `owner`, `release-year`, and the sensor's `horizontal` and `vertical` pixels, `width` and
`height` in mm, and `technology`. An existing `camera.json` is never changed.

### `exposure.md` (cameras that don't record exposure data)

If a file's ISO, shutter or aperture can't be read from its metadata, the run stops and prints
a ready-to-fill table. Save it as `exposure.md` in that ISO folder:

```markdown
| File     | Shutter | Aperture | ISO |
|----------|---------|----------|-----|
| M001.MDC | 1/8     | f/6.7    | 800 |
| M002.MDC | 1/2     | 6.7      | 800 |
```

* Column names and file names are not case sensitive; file names may omit the extension.
* Shutter as `1/60`, `0.4`, `2s` or `2"`; aperture as `f/2.8`, `F2.8` or `2.8`; ISO as `800` or `ISO 800`.
* Use the values the camera was set to. Every file with incomplete metadata must be listed.

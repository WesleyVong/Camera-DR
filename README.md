# Camera dynamic range from a monitor chart

`dr_analysis.py` measures the **engineering** and **photographic dynamic range** of a camera
from bracketed RAW photos of `DR_Grid.jpg` displayed on a monitor. Nothing camera-specific
is hard-coded: black level, white level, CFA layout and sensor resolution come from each RAW
file (via rawpy/LibRaw), and ISO, shutter and aperture from its metadata (or from an
`exposure.md` for cameras that don't record them). Every RAW format LibRaw can decode is
picked up, including raw files stored as TIFFs (Kodak DCS 520/620 generation). LibRaw
tells those apart from processed TIFFs by their contents.

## Setup (once)

```powershell
cd Camera-DR   # the folder you cloned or unpacked this project into
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

## Usage

```powershell
# one camera
.venv\Scripts\python dr_analysis.py samples\a7rv

# every camera folder under samples\
.venv\Scripts\python dr_analysis.py samples
```

Output, written into each camera folder:

| File | Contents |
|---|---|
| `dr_results.png` | SNR vs. signal, noise vs. signal, DR vs. ISO, and a summary table |
| `dr_summary.csv` | One row per ISO: the noise model, DR results, bracket info and checks (columns below) |
| `dr_patches.csv` | Every patch measurement (one row per frame × patch × color), enough to refit the noise model or re-plot without reading the RAW files again |
| `debug\iso_<ISO>_patches.jpg` | Detected chart grid (yellow) and measured patch areas (green). Check these when adding a new camera |

Options:

| Option | Default | Meaning |
|---|---|---|
| `--margin` | `0.25` | Fraction trimmed from each side of a patch before measuring (0.25 = central 50%) |
| `--ev-step` | `1/3` | Camera exposure scale, used to turn nominal EXIF values (1/30 s, f/5.6) into exact ones. Use `0.5` for half-stop cameras, `0` to take EXIF as-is |
| `--coc-divisor` | `1442` | Circle of confusion = sensor diagonal / this (Claff: 0.030 mm on full frame) |
| `--no-debug` | off | Skip the patch-overlay images |

Errors don't stop the run. An ISO that fails (for example, the chart isn't found) is
reported and left out of that camera's outputs; the other ISOs are still analyzed. A
camera that fails as a whole (an ISO mismatch, no ISO analysable, or a folder holding only
processed TIFFs, which LibRaw doesn't recognize as raw data) is reported and skipped. All errors
are listed again at the end, and the script then exits with code 1.

### CSV columns

Missing values (e.g. a measurement that wasn't possible) are left empty. All signal values are in DN above black.

**`dr_summary.csv`**

| Column | Meaning |
|---|---|
| `camera_folder`, `make`, `model`, `iso`, `n_frames` | Identification |
| `bracket_exif_min_ev` / `_max_ev` | Bracket range from shutter and aperture (relative to the median exposure) |
| `bracket_measured_min_ev` / `_max_ev` | The same, measured from the images |
| `bracket_slope` | Measured bracket divided by the EXIF bracket (1 for raw data proportional to exposure; see *How it works*, step 7) |
| `black_level_dn`, `saturation_dn` | Black level (raw, of the median-exposure frame) and clipping point (DN above black) |
| `saturation_source` | How the clipping point was found (see *How it works*, step 4) |
| `noise_model` | What the noise model was fitted to: `pooled` (all colors), `layer mean` (stacked-layer sensors) or `<color> only` (cameras that scale colors); see step 5 |
| `read_noise_dn`, `gain_e_per_dn`, `prnu` | Fitted noise model: σ² = read² + S/gain + (PRNU·S)². The gain is empty if the data show no shot noise |
| `read_noise_e`, `full_well_e` | Read noise and saturation in electrons (empty without a gain) |
| `engineering_dr_ev`, `photographic_dr_ev` | The two DR results |
| `engineering_dr_measured_ev` | Saturation over the signal where the patches' own SNR crosses 1, without the model (empty if the data never reach SNR 1) |
| `engineering_dr_snr1_ev` | The same from the noise model. This is the value to compare `engineering_dr_measured_ev` with: both include shot noise at the floor, which `engineering_dr_ev` leaves out |
| `pdr_signal_dn`, `pdr_snr_per_pixel`, `coc_divisor` | Signal at the photographic DR floor, the per-pixel SNR that floor corresponds to, and the CoC divisor used |
| `sensor_width_px`, `sensor_height_px` | Active sensor size |
| `pair_read_noise_dn`, `pair_gain_e_per_dn` | Bracket-pair (temporal-only) check |
| `pair_leak` | Fixed pattern left over in the bracket-pair differences, as a fraction of the signal (0 when the frames cancel exactly) |
| `dark_fpn_dn` | Dark fixed-pattern noise: √(read² − pair read²), the part of the read noise that is the same in every frame (banding, DSNU) |
| `read_noise_extrapolated` | 1 if the darkest patch never reached the read-noise floor |
| `n_patch_measurements` | Number of patch measurements used in the fit |
| `noise_corr_h`, `noise_corr_v`, `noise_bin2_ratio`, `noise_bin4_ratio` | Spatial structure of the temporal noise (see *How it works*, step 8) |
| `noise_reduction` | 1 if noise reduction was detected at this ISO |
| `gain_<color>_e_per_dn` | Gain fitted separately for each color channel |
| `channel_scale_<color>` | Factor by which the camera multiplied this color in the raw file, relative to the fitted color (empty unless scaled colors were found; see *How it works*, step 5) |
| `warnings` | Warnings for this ISO, separated by ` \| ` |

**`dr_patches.csv`**: `iso`, `file`, `exposure_time_s`, `f_number`, `rel_ev_exif`,
`rel_ev_measured`, `is_reference_frame`, `patch_row`, `patch_col`, `patch_index` (0–76, row
by row from the top left), `color` (the sensor's own colors: `R`/`G`/`B`; `C`/`M`/`Y` on
Kodak's CMY sensors such as the DCS 720x; `layer1`–`layer3` on Foveon; `L` on monochrome),
`mean_dn`, `variance_dn2`, `noise_dn`, `snr`,
`signal_rel_saturation_ev`, `n_pixels`. Means and variances are as measured, in the raw
file's DN. For a scaled color, `signal_rel_saturation_ev` uses its mean divided by
`channel_scale_<color>`.

Example: refit or re-plot in pandas:

```python
import pandas as pd
p = pd.read_csv("samples/a7rv/dr_patches.csv")
iso100 = p[p.iso == 100]          # mean_dn vs variance_dn2 -> your own noise fit
s = pd.read_csv("samples/a7rv/dr_summary.csv")
s.plot(x="iso", y=["engineering_dr_ev", "photographic_dr_ev"], logx=True)
```

## Interactive viewer (`site\`)

A static web page (plain HTML/JS, no build step) that reads the CSVs directly. It runs on
GitHub Pages or on localhost.

```powershell
# local: reads samples\ live, opens http://localhost:8000
.venv\Scripts\python tools\serve.py

# publish: copy the CSVs (never RAW files) into site\data\, then commit site\
.venv\Scripts\python tools\publish.py              # --png / --debug also copy dr_results.png / the overlays
.venv\Scripts\python tools\serve.py --published    # preview exactly what will be published
```

| Path | Contents |
|---|---|
| `site\index.html`, `app.js`, `plot.js`, `loader.js`, `style.css` | The page: views, canvas charts, CSV loading |
| `site\data\cameras.json` | List of camera folders, with the make and model from each folder's `camera.json`. A static host can't list directories, so `publish.py` writes it |
| `site\data\<camera>\` | `dr_summary.csv` and `dr_patches.csv` copied from `samples\` (about 1 MB per camera). `dr_results.png` and `debug\*.jpg` only with `--png` / `--debug`: together they add ~8 MB per camera, and every republish adds them to the git history again |
| `tools\publish.py` | `samples\` → `site\data\`. Copies only changed files and removes cameras that are gone |
| `tools\serve.py` | Local server. Live mode builds `cameras.json` on each request and serves only those output files from `samples\` |

The page must be served over http; opening `index.html` as a file shows an error explaining this.
`samples\` is in `.gitignore`.

Cameras are named by the `make` and `model` in `samples\<camera>\camera.json`. Where those are
missing, the page uses the make and model from the EXIF, and then the folder name. Only these two
fields reach `cameras.json`; the rest of `camera.json` (owner, sensor details) is never published.
Cameras are listed by make, then model. Folders of the same camera (`a7rv-12bit`, `a7rv-14bit`)
are told apart by their folder name. The page has two views:

* **Camera**: pick a make, then a model. The same charts and table as `dr_results.png`. You can toggle ISOs and color
  channels, hover a patch to see its frame, patch number, signal and SNR, and click a table row to
  show only that ISO. Each of the camera's colors has its own point marker, and colors the camera
  scaled in the raw file are plotted divided by their `channel_scale`, as in `dr_results.png`. Links lead to the CSVs, and to `dr_results.png` and the debug overlays when
  they're available: always in `serve.py` live mode, online only if published with `--png` / `--debug`.
* **Compare**: up to 8 cameras, picked from chips grouped by make. None are selected at first. Shows DR vs. ISO (EDR solid, PDR dashed), read noise and full well
  vs. ISO, and SNR curves at one ISO. SNR can be per pixel or normalized to the CoC, against
  EV or electrons. A side-by-side table follows.

In every chart: scroll to zoom (scroll over an axis to zoom only that axis), drag to pan,
Shift+drag to box-zoom, double-click to reset. The URL (`#camera=a7rv-14bit`,
`#compare=a7rv-14bit,a100&iso=400`) restores the view, so it can be bookmarked.

## Sorting new shots into ISO folders

Copy the RAW files straight into the camera folder, then:

```powershell
.venv\Scripts\python sort_by_iso.py samples\a7rv --dry-run   # preview
.venv\Scripts\python sort_by_iso.py samples\a7rv             # move into 100\, 200\, ...
```

* Each RAW goes into the folder named after the ISO in its metadata. An existing folder like `ISO100` is reused.
* Files with the same name and a different extension (JPEG, `.xmp`) move with their RAW.
* Nothing is overwritten. Files without an ISO in their metadata stay where they are and
  are listed. Sort those by hand and add an `exposure.md`.
* `--fix` also moves RAWs that are already in the wrong ISO folder.
* The summary flags any ISO whose frame count differs from the rest (an incomplete bracket).

## Folder layout

```
samples/
  <camera>/            any name; one folder per camera
    <iso>/             e.g. 100, ISO100, iso_3200 (optional)
      *.ARW|*.CR3|*.NEF|*.RAF|*.DNG|*.MDC|...   the bracketed frames for that ISO
      exposure.md      only needed if the files don't record ISO/shutter/aperture
```

* Files are grouped by their **ISO** (see *Exposure metadata* below). If the parent folder
  name contains a number, it must match that ISO. **On any mismatch the run stops** and lists every offending file:

  ```
  ERROR (samples\a7rv): ISO mismatch between folder name and image metadata:
    200\DSC09577.ARW: folder says ISO 200, metadata says ISO 100
  Move the file(s) to the correct ISO folder and re-run.
  ```
* The bracket can be any number of frames and any spacing. Relative exposure is computed
  per frame as `log2(t / N²)`, so shutter and aperture differences are both counted. The
  median exposure is 0 EV.

## Exposure metadata

ISO, shutter speed and aperture are read per file, in this order:

1. **EXIF** in the RAW file.
2. **LibRaw's own parser**, which reads some maker formats EXIF readers don't.
3. **`exposure.md`** in the file's ISO folder, for anything still missing. Some older
   cameras record no exposure data at all.

If a value is missing and the folder has no `exposure.md`, **the run stops**. The error message
includes a ready-to-fill table listing that folder's files. Format:

```markdown
| File     | Shutter | Aperture | ISO |
|----------|---------|----------|-----|
| M001.MDC | 1/8     | f/6.7    | 800 |
| M002.MDC | 1/2     | 6.7      | 800 |
```

* Column names are not case sensitive. `Shutter Speed`, `Exposure`, `F-number` and `f`
  are also accepted. Column order doesn't matter.
* File names are matched case-insensitively, with or without the extension.
* Shutter as `1/60`, `0.4`, `2s` or `2"`; aperture as `f/2.8`, `F2.8` or `2.8`; ISO as `800`
  or `ISO 800`.
* Every file whose metadata is incomplete must be listed. Otherwise the run stops and names
  the missing file.
* If a file has its own metadata *and* is listed, the sheet wins. Any disagreement (ISO
  at all, shutter or aperture by more than 1/6 stop) is reported as a warning so a stale
  sheet doesn't go unnoticed.
* Use the values the camera was set to. They are snapped to the `--ev-step` scale like EXIF
  values.

## Capture procedure

1. Tripod, chart in focus or slightly defocused (defocus hides the monitor pixel grid), the
   **chart covering the image center**, and the **white border visible on all four sides** of
   the grid. The border may run off the edge of the frame. Any sensor aspect ratio works, and
   whatever surrounds the monitor (desk, cables) doesn't matter.
2. Show `DR_Flat.jpg` full screen and set the exposure so it meters 0 EV.
3. Switch to `DR_Grid.jpg` and shoot the bracket (e.g. −6, −3, 0, +3, +6 EV) without
   moving the camera. The pair check below needs the frames aligned.
4. Repeat per ISO into its own folder.

## How it works

1. **Orientation.** Raw data is rotated into the orientation the camera recorded (LibRaw's
   flip flag), since some cameras store the sensor in portrait. This only moves pixels; the
   color pattern is rotated with it. All frames of an ISO must carry the same flag. Patches are numbered as on `DR_Grid.jpg`: patch 0 is the
   darkest and numbering follows reading order. The numbering is corrected automatically if
   the chart appears upside down.
2. **Chart detection.** Uses the median-exposure frame of each ISO. Scan lines start inside
   the chart and walk outward. Each brightness profile (log scale, so vignetting doesn't
   matter) is split into steps sized in stops. The edge is the last rise to a new brightest
   level before the bezel's drop or the image edge; that is the white border, the brightest
   thing on the monitor. Row-to-row steps inside the chart are always followed by further
   rises, so they are skipped. Steps are judged by size, not steepness (minimum 0.3 EV), so
   defocused charts work. Edges are fitted with quadratics so lens distortion is followed, and
   the 11×7 grid is mapped with a Coons patch. Interior row and column boundaries are then
   refined from the image. Patch boxes are taken directly in raw coordinates; the image is
   never resampled.
3. **Patch statistics.** Measured per CFA color on the un-demosaiced raw data, black level
   (from the file, via LibRaw) subtracted. A fitted plane is removed from each patch
   (vignetting, screen falloff) and hot pixels are clipped. Patches with any pixel at the
   clipping point are dropped. Formats that need special handling go through a sensor-format
   module instead (see below).
4. **Saturation.** Found from the brightest frame of each ISO, in DN above black: a
   clipping plateau (a raw value far more common than most, with almost nothing above it;
   histogram spikes further down are not taken for clipping), otherwise the metadata white
   level. A sensor-format module can supply its own level; the plateau still wins if the
   data clip lower. With several colors, the lowest clip point is used (except for cameras
   that scale colors in the raw file; see step 5).
5. **Noise model.** `σ² = read² + S/gain + (PRNU·S)²` in DN, fitted to all colors pooled.
   All photosites share one gain, and the pink chart puts R/B and G at different levels,
   which widens the coverage. The fit is robust (outliers weigh less) and works on the log of
   the variance, so dark and bright patches count alike. Patches at black, whose mean is
   only noise around 0, are kept: they measure the read noise most directly. Each color is
   also fitted on its own, with a warning if the colors' read noise or gain differ by more
   than 20%.

   If shot noise never reaches 5% of the variance anywhere in the measured range, the data
   show no shot noise at all. Such data aren't linear raw (the Minolta RD-175's are not), so
   the gain and the values in electrons are left empty, with a warning.

   **Stacked-layer sensors (Foveon).** The three layers are separate photodiodes that differ
   in gain and read noise (on the DP2 Merrill, 1.0 to 3.3 DN). A pooled fit would follow
   whichever layers the robust fit doesn't treat as outliers. So each layer is fitted on its
   own and the noise model is their mean: the layers' variances averaged at every signal
   (mean read², mean 1/gain, mean PRNU²). The pair check (step 7) is combined the same way.

   **Scaled colors.** Some cameras multiply colors in the raw file before writing it (a
   white balance applied digitally or as a separate analog gain per color, e.g. the Nikon
   D1 and D200 and the Pentax *ist D). A scaled color carries the same photosites' signal
   times a factor: its gain (e⁻/DN) is lower and its read noise (DN) higher by that factor,
   so its read noise in electrons is the same. It also reaches the white level with less
   light than the photosites hold. Pooling such colors mixes noise at different scales and
   understates the DR. So, per camera, using medians over all its ISOs:
   * the least amplified color (highest gain) is the reference;
   * a color is **scaled** when its gain and its read noise (DN) both differ from the
     reference's by at least ×1.10, and the camera counts as scaling colors only if every
     color's read noise in electrons matches the reference's within 15%. Colors that differ
     in electrons are not copies of one signal (a processed DNG, for example), and
     stacked-layer sensors (Foveon) are never treated as scaled.

   For such a camera the noise model, EDR and PDR come from the reference color alone.
   Saturation is that color's own clipping plateau in the brightest frame. If the reference
   color never clips, saturation stays the level of step 4, with a warning that it may be
   too high. The scale factors are written to `dr_summary.csv`, and the plot shows the
   scaled colors divided by their factor.
6. **Dynamic range.**
   * **Engineering DR** = `log2(saturation / read noise)`, measured to the read-noise floor.
     The signal where SNR = 1 lies higher, since shot noise adds to the read noise there:
     by 0.7 EV at 1 e⁻ read noise, 0.25 EV at 3 e⁻, 0.07 EV at 10 e⁻. The CSV gives both
     that point from the model and the crossing read straight from the patches, so the two
     can be compared like for like.
   * **Photographic DR** (Bill Claff / photonstophotos.net) = `log2(saturation / S₂₀)`, where
     S₂₀ is the signal at which SNR **normalized to a circle of confusion of diagonal/1442**
     reaches 20. Per pixel that is SNR = 20 · 1442 / diagonal_px (2.52 for a 61 MP sensor).
     This makes cameras of different resolutions comparable.
7. **Bracket checks.**
   * *Measured bracket:* exposure steps measured from the patch means, compared with the
     metadata.
     A warning appears above 0.35 EV. If every frame sits on one line whose slope is off 1
     by more than 0.10 (within 0.15 EV per frame), the raw values aren't proportional to
     exposure (DN ∝ exposureᵍ, with g the slope; 0.66 on the RD-175). That is reported once
     instead of a warning per frame.
   * *Pair check:* `frame_j − k·frame_i` from adjacent brackets cancels everything that
     scales with exposure (chart and monitor texture, PRNU), leaving pure temporal noise.
     Read noise and gain are refitted from these differences and compared with the main fit.
     A difference above 10% gets a warning:
     * *Read noise lower than the main fit's:* dark fixed-pattern noise (banding, DSNU). It is
       the same in every frame, so the differences cancel it. A single frame contains it, and
       so do EDR and PDR. It is reported in `dark_fpn_dn`.
     * *Gain different:* the shot noise between frames doesn't match the noise within one
       frame.

     The refit has a third term, `(leak·S)²`, for fixed pattern that didn't cancel: frames
     that moved, monitor flicker, or raw values that don't scale exactly with exposure.
     Without it, such a leak would be taken for shot noise and bias the gain. The leak is
     reported in `pair_leak` without a warning. It is common: about 2% on the iPhone and up
     to 2% on the a7R V, both stabilized cameras, and its own term keeps it out of the
     results.
8. **Noise-reduction check.** The same bracket-pair differences contain only temporal
   noise, which is independent from pixel to pixel in untouched raw data. In every patch
   (one color plane, minus a fitted plane) the script measures:
   * *neighbor correlation*, horizontal and vertical (0 for raw noise);
   * *binning ratio* `k² · var(k×k block means) / var(pixels)` for k = 2 and 4 (1 for raw
     noise; above 1 when the noise is smoothed, below 1 when it is sharpened). Both variances
     allow for the 3 degrees of freedom the fitted plane takes. Otherwise small patches would
     read low (0.82 for white noise at 16×16 pixels).

   An ISO is flagged when, compared with the camera's cleanest ISO, the 4×4 ratio rises by
   at least 0.10 **and** the mean correlation by at least 0.02. Such ISOs get a warning and
   a † in the table; their gain, read noise and DR are biased (smoothing lowers the
   measured noise). If even the cleanest ISO has a 4×4 ratio above 1.15 or below 0.90, the
   camera gets a warning that its raw data are processed at every ISO.

## Sensor-format modules (`sensor_formats\`)

Most RAW formats are read through LibRaw. A format whose LibRaw data is incomplete or wrong
gets a module in `sensor_formats\`, listed by extension in `HANDLERS` in
`sensor_formats\__init__.py`. The module is imported only when a file with that extension
is found. It provides `load_raw(meta)` (raw data, color layout, black level and pixel
dimensions of one frame), and optionally `handles(path)` (to pass ordinary files with a
shared extension back to LibRaw) and `saturation(metas, brightest_frame)`; see the
docstring in `__init__.py`. To support another unusual format, add a module and its
extensions there.

| Module | Formats | What it does |
|---|---|---|
| `x3f.py` | Sigma `.X3F` (Foveon) | Each pixel has three stacked photodiodes, so each layer is measured as its own channel (`layer1`–`layer3`) at the true per-layer resolution. LibRaw's black and white levels for these files are fixed per-model guesses, but the black offset changes from shot to shot. The module decodes the file's CAMF calibration block (a port of the [Kalpanika x3f tools](https://github.com/Kalpanika/x3f)) and, like Sigma's converter, measures the black level in every frame on the dark-shielded areas the camera declares (the mean of each area, then the median over the areas, so one deviating area can't shift it). The clipping level comes from the same block (`SaturationLevel`, `RawSaturationLevel` or `ImageDepth`, depending on the model). Foveon data clip softly (clipped pixels spread over a range of values), so the brightest frame is also compared with the next one; where the data stop scaling with exposure below the declared level, that lower level is used. |
| `superccd.py` | Fujifilm SuperCCD `.RAF` (S3 Pro, IS Pro, …); other `.RAF` files go through LibRaw | The photosites sit on a 45°-rotated grid. LibRaw stores them as rows of that grid, already upright but sampled twice as densely across as down, and its "visible" area is sized for the rendered image, which cuts off part of every row. The module measures the full stored area with LibRaw's color pattern, and reports the sensor as the equivalent square-pixel image (same photosite count) for the photographic-DR circle of confusion. Where the data clip softly below the white level (the IS Pro at ISO 100), that level is used. Only the stored layout seen on the IS Pro is supported; the other one raises an error. |
| `kodak_tiff.py` | Kodak DCS raw `.TIF` (DCS 520/620 generation); other raw TIFFs go through LibRaw | These cameras store their raw data in a TIFF. LibRaw decodes it, but takes the black level from a fixed per-model table (177 DN for the DCS 620). The data aren't black-subtracted, and their real black is lower and changes from frame to frame: 94–102 DN on the DCS 620 sample, jumping by about 8 DN between consecutive frames at some ISOs. The module uses the black the camera records for every frame in its Kodak maker note (`BlackLevelTop`). The companion `BlackLevelBottom` value picks up light in exposed frames, and the sensor has no masked pixels to measure on instead. With LibRaw's 177 DN, the DCS 620 read noise came out 0.8 DN high, DR about 0.4 EV low, and the chart wasn't found at two ISOs. Kodak `.DCR` files carry the same tags, but their data are already black-subtracted, so they go through LibRaw; a TIFF whose darkest pixels lie far below the recorded black is refused for the same reason. |

## Notes / limitations

* A monitor covers only about 10 stops in one frame. The bracket extends the measured
  range, and EDR/PDR come from the fitted model. If the darkest patches never reach the
  read-noise floor, the read noise is marked `*` (extrapolated) in the table.
* Read noise always comes from the chart's darkest patches, never from the sensor's masked
  border.
* Cameras that clip at black (some Nikons): patches with many pixels at the floor are
  excluded automatically.
* Raw files with in-camera noise reduction report optimistic numbers. That's a property of
  the file, not the script; such ISOs are flagged (step 8), not corrected.

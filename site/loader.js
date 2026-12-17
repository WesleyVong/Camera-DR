/* Data loading: reads data/cameras.json and each camera's CSVs straight from the server.
   Works on any static host (GitHub Pages) or tools/serve.py; not from file://. */
"use strict";

const DATA_ROOT = "data";
const TEXT_COLS = new Set(["camera_folder", "make", "model", "saturation_source", "noise_model", "warnings",
  "analysis_version"]);

/* Patch color codes are whatever the camera's CFA has: R G B, C M Y (Kodak DCS 620x/720x),
   layer1..3 (Foveon), L (monochrome). Display order: RGB, then CMY, then any other code in
   natural order, monochrome last. */
const COLOR_ORDER = ["R", "G", "B", "C", "M", "Y"];
const colorRank = (c) => { const i = COLOR_ORDER.indexOf(c); return i >= 0 ? i : c === "L" ? 99 : COLOR_ORDER.length; };
const sortColors = (codes) => codes.sort((a, b) =>
  colorRank(a) - colorRank(b) || a.localeCompare(b, undefined, { numeric: true }));

/* RFC 4180 CSV -> array of rows (arrays of strings). Handles quoted fields with commas,
   doubled quotes and newlines, and CRLF line ends. */
function parseCSV(text) {
  const rows = [];
  let row = [], field = "", i = 0, q = false;
  const n = text.length;
  while (i < n) {
    const ch = text[i];
    if (q) {
      if (ch === '"') {
        if (text[i + 1] === '"') { field += '"'; i += 2; continue; }
        q = false; i++; continue;
      }
      field += ch; i++; continue;
    }
    if (ch === '"') { q = true; i++; }
    else if (ch === ",") { row.push(field); field = ""; i++; }
    else if (ch === "\n" || ch === "\r") {
      row.push(field); field = "";
      if (row.length > 1 || row[0] !== "") rows.push(row);
      row = [];
      i += ch === "\r" && text[i + 1] === "\n" ? 2 : 1;
    } else { field += ch; i++; }
  }
  if (field !== "" || row.length) { row.push(field); rows.push(row); }
  return rows;
}

const num = (s) => {
  if (s === undefined || s === "") return null;
  const v = Number(s);
  return Number.isFinite(v) ? v : null;
};

async function fetchText(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
  return r.text();
}

/* dr_summary.csv -> one object per ISO, sorted by ISO */
function summaryRows(text) {
  const [head, ...rows] = parseCSV(text);
  return rows.map((cells) => {
    const o = {};
    head.forEach((k, j) => { o[k] = TEXT_COLS.has(k) ? (cells[j] || "").trim() : num(cells[j]); });
    o.warnings = (o.warnings || "").split(" | ").map((w) => w.trim()).filter(Boolean);
    return o;
  }).filter((o) => o.iso != null).sort((a, b) => a.iso - b.iso);
}

/* dr_patches.csv -> {colors: [color codes present, display order],
                      isos: {iso: {frames:[...], f,p,c,m,v: parallel arrays; c = color code}}} */
function patchGroups(text) {
  const [head, ...rows] = parseCSV(text);
  const col = Object.fromEntries(head.map((k, j) => [k, j]));
  const need = ["iso", "file", "patch_index", "color", "mean_dn", "variance_dn2"];
  for (const k of need) if (!(k in col)) throw new Error(`dr_patches.csv: missing column ${k}`);
  const out = {}, colors = new Set();
  for (const r of rows) {
    const iso = String(Math.round(Number(r[col.iso])));
    const g = out[iso] || (out[iso] = { frames: [], _fi: new Map(), f: [], p: [], c: [], m: [], v: [] });
    const file = r[col.file];
    let fi = g._fi.get(file);
    if (fi === undefined) {
      fi = g.frames.length;
      g._fi.set(file, fi);
      g.frames.push({
        file,
        t: num(r[col.exposure_time_s]),
        n: num(r[col.f_number]),
        ev_exif: num(r[col.rel_ev_exif]),
        ev_meas: num(r[col.rel_ev_measured]),
        ref: ["1", "True", "true"].includes(r[col.is_reference_frame]),
      });
    }
    const m = num(r[col.mean_dn]), v = num(r[col.variance_dn2]);
    if (m === null || v === null) continue;
    g.f.push(fi);
    g.p.push(Math.round(Number(r[col.patch_index])));
    const c = (r[col.color] || "").trim() || "?";
    colors.add(c);
    g.c.push(c);
    g.m.push(m);
    g.v.push(v);
  }
  for (const k in out) delete out[k]._fi;
  return { colors: sortColors([...colors]), isos: out };
}

/* EXIF make/model, used when camera.json doesn't give them: drop the company suffix
   ("NIKON CORPORATION" -> "NIKON") and the make repeated in the model ("NIKON D1" -> "D1"). */
const CORP_SUFFIX = /[\s,]+(corporation|corp\.?|co\.?,?\s*ltd\.?|ltd\.?|inc\.?|company)$/i;
function exifMakeModel(summary) {
  const make = (summary.find((s) => s.make)?.make || "").replace(CORP_SUFFIX, "").trim();
  let model = summary.find((s) => s.model)?.model || "";
  if (make && model.toLowerCase().startsWith(make.toLowerCase() + " ")) model = model.slice(make.length).trim();
  return { make, model };
}

/* All cameras with their summaries. Cameras whose summary fails to load are skipped.
   make/model: camera.json (via cameras.json), else EXIF; model falls back to the folder name.
   Specs, from camera.json only (null / "" where it has none): year, px = [w, h] of the largest
   image the camera records, mm = sensor [w, h], tech = sensor type. */
async function loadCameras() {
  const r = await fetch(`${DATA_ROOT}/cameras.json`, { cache: "no-cache" });
  if (!r.ok) throw new Error(`${DATA_ROOT}/cameras.json: HTTP ${r.status}`);
  const index = await r.json();
  const cams = await Promise.all(index.cameras.map(async (c) => {
    const path = `${DATA_ROOT}/${encodeURIComponent(c.folder)}`;
    try {
      const summary = summaryRows(await fetchText(`${path}/dr_summary.csv`));
      if (!summary.length) return null;
      const exif = exifMakeModel(summary);
      const s = c["sensor-info"] || {};
      return {
        id: c.folder,
        folder: c.folder,
        path,
        make: c.make || exif.make,
        model: c.model || exif.model || c.folder,
        year: c["release-year"] || null,
        px: s.horizontal && s.vertical ? [s.horizontal, s.vertical] : null,
        mm: s.width && s.height ? [s.width, s.height] : null,
        tech: s.technology || "",
        has_png: !!c.has_png,
        has_patches: !!c.has_patches,
        debug_isos: c.debug_isos || [],
        summary,
      };
    } catch (e) {
      console.warn(`skipping ${c.folder}:`, e);
      return null;
    }
  }));
  return cams.filter(Boolean);
}

const _patchCache = new Map();
/* Patch groups for one camera, fetched and parsed once; resolves to null on failure. */
function loadPatchesFor(cam) {
  if (!cam || !cam.has_patches) return Promise.resolve(null);
  if (!_patchCache.has(cam.id)) {
    _patchCache.set(cam.id, fetchText(`${cam.path}/dr_patches.csv`).then(patchGroups).catch((e) => {
      console.warn(`patches for ${cam.folder}:`, e);
      return null;
    }));
  }
  return _patchCache.get(cam.id);
}

window.DRData = { loadCameras, loadPatchesFor, parseCSV };

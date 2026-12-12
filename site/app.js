/* Camera DR viewer: per-camera report (like dr_results.png) and multi-camera comparison. */
"use strict";

// Same palette as dr_analysis.py
const SEQ_BLUE = ["#86b6ef", "#6da7ec", "#5598e7", "#3987e5", "#2a78d6",
                  "#256abf", "#1c5cab", "#184f95", "#104281", "#0d366b"];
const SERIES_1 = "#2a78d6", SERIES_2 = "#eb6834";
// Colors for compared cameras, assigned in this fixed order
const CAT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const MAX_CMP = CAT.length;
const PDR_SNR = 20;

/* Patch colors are the camera's own CFA codes (R G B, C M Y, layer1..3, L), in the order
   DRData gives them. Each gets a marker by its position in that order, as in dr_results.png. */
const MARKERS = ["o", "s", "^", "d"];
const GLYPH = { o: "○", s: "□", "^": "△", d: "◇" };
const markerOf = (colors) => Object.fromEntries(colors.map((c, i) => [c, MARKERS[i % MARKERS.length]]));
const chanLabel = (c) => c.replace(/^layer(\d+)$/, "layer $1");
// Factor by which the camera multiplied color c in the raw file (dr_summary channel_scale_<c>); 1 if it didn't
const scaleOf = (r, c) => (r[`channel_scale_${c}`] > 0 ? r[`channel_scale_${c}`] : 1);
const scaledColors = (r) => Object.keys(r).filter((k) => k.startsWith("channel_scale_") && r[k] > 0)
  .map((k) => ({ c: k.slice("channel_scale_".length), k: r[k] }));

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const fx = (v, d = 2) => (v == null || !isFinite(v) ? "–" : v.toFixed(d));
const sgn = (v, d = 1) => (v == null || !isFinite(v) ? "–" : (v >= 0 ? "+" : "−") + Math.abs(v).toFixed(d));
const thou = (v) => (v == null || !isFinite(v) ? "–" : Math.round(v).toLocaleString("en-US"));
const fullStop = (iso) => { const x = Math.log2(iso / 100); return Math.abs(x - Math.round(x)) < 0.05; };

let CAMS = [];          // filled by main() from data/cameras.json + each dr_summary.csv, sorted by make, model
let byId = {};
let MAKES = [];         // [{key, name, cams}]: CAMS grouped by make, in the same order
const camName = (c) => [c.make, c.model].filter(Boolean).join(" ") || c.folder;
// Several folders can be the same camera (a7rv 12-bit / 14-bit / uncompressed): the folder tells them apart
const modelLabel = (c) => c.model + (c.dup ? ` — ${c.folder}` : "");
const camLabel = (c) => camName(c) + (c.dup ? ` (${c.folder})` : "");

/* ---------------------------------------------------------------- make / model ordering */
const NO_MAKE = "Other";
// plain alphabetical: numeric collation would put ILCE-7RM5 before ILCE-6400
const cmpText = (a, b) => a.localeCompare(b, undefined, { sensitivity: "base" });
// by make (cameras without one last), then model, then folder
const byMakeModel = (a, b) => (!a.make - !b.make) || cmpText(a.make, b.make) || cmpText(a.model, b.model) || cmpText(a.folder, b.folder);

function groupByMake(cams) {
  const groups = new Map();
  for (const c of cams) {
    const key = c.make.toLowerCase();      // "SONY" (EXIF) and "Sony" (camera.json) are one make
    let g = groups.get(key);
    if (!g) groups.set(key, (g = { key, name: c.make || NO_MAKE, cams: [] }));
    else if (g.name === g.name.toUpperCase() && c.make !== c.make.toUpperCase()) g.name = c.make;   // prefer "Sony"
    g.cams.push(c);
    c.group = g;
  }
  return [...groups.values()];
}

function markDuplicates(cams) {
  const n = {};
  const key = (c) => `${c.make}\n${c.model}`.toLowerCase();
  cams.forEach((c) => { n[key(c)] = (n[key(c)] || 0) + 1; });
  cams.forEach((c) => { c.dup = n[key(c)] > 1; });
}

/* ---------------------------------------------------------------- patch loading */
const patchStore = {};   // id -> {colors, isos} from DRData (or null if unavailable)
function loadPatches(id) {
  return DRData.loadPatchesFor(byId[id]).then((d) => { patchStore[id] = d; return d; });
}

/* ---------------------------------------------------------------- noise model */
const modelVar = (r, S) => r.read_noise_dn ** 2 + S / r.gain_e_per_dn + (r.prnu * S) ** 2;
function modelCurve(r, n = 300) {
  const lo = Math.log10(Math.max(r.read_noise_dn * 0.05, 1e-2)), hi = Math.log10(r.saturation_dn);
  const S = [];
  for (let i = 0; i < n; i++) S.push(10 ** (lo + (hi - lo) * i / (n - 1)));
  return S;
}
const diagPx = (r) => Math.hypot(r.sensor_width_px, r.sensor_height_px);
const cocDiv = (r) => r.coc_divisor || 1442;
const pdrFloor = (r) => r.pdr_snr_per_pixel || PDR_SNR * cocDiv(r) / diagPx(r);

function isoColors(n) {
  return Array.from({ length: n }, (_, k) =>
    SEQ_BLUE[Math.round(n > 1 ? k * (SEQ_BLUE.length - 1) / (n - 1) : 0)]);
}

/* ---------------------------------------------------------------- state */
const state = {
  mode: "camera",
  cam: null,
  isoOn: new Set(),
  chanOff: new Set(),     // color codes hidden in the camera view
  showPts: true,
  showModel: true,
  cmp: [],            // [{id, slot}]
  cmpMetric: "both",
  cmpIso: null,
  cmpNorm: "coc",
  cmpX: "ev",
  cmpPts: false,
};

/* ---------------------------------------------------------------- legend helpers */
function swatchLine(color, dash, marker = true) {
  return `<svg width="30" height="12"><line x1="1" y1="6" x2="29" y2="6" stroke="${color}" stroke-width="2"
    ${dash ? 'stroke-dasharray="5 3"' : ""}/>${marker ? `<circle cx="15" cy="6" r="3.5" fill="${color}" stroke="#fcfcfb" stroke-width="1.5"/>` : ""}</svg>`;
}

/* DR-chart point markers: filled circle = clean raw noise, cross = noise reduction detected */
const isNR = (r) => r.noise_reduction === 1;
const NR_INK = "#5f6368";
function nrLegend(rows) {
  const dot = `<svg width="12" height="12"><circle cx="6" cy="6" r="4" fill="${NR_INK}"/></svg>`;
  const cross = `<svg width="12" height="12"><path d="M2.2 2.2L9.8 9.8M2.2 9.8L9.8 2.2" stroke="${NR_INK}" stroke-width="2.2" stroke-linecap="round"/></svg>`;
  const any = rows.some(isNR);
  return `<span class="item">${dot} no noise reduction detected</span>
    <span class="item${any ? "" : " muted"}">${cross} noise reduction detected in the raw data (noise spatially smoothed, so DR reads high)</span>`;
}
const nrTip = (r) => (isNR(r) ? `<br><span class="warn-badge">× noise reduction detected</span>` : "");

/* ================================================================ CAMERA VIEW */
const plots = {};
function camPlots() {
  if (plots.snr) return;
  plots.snr = new Plot($("#p-snr"), {
    yLog: true, height: 440, xLabel: "Signal relative to saturation (EV)", yLabel: "Per-pixel SNR",
    home: { x: [-18, 0.3], y: [0.1, null] },
  });
  plots.noise = new Plot($("#p-noise"), {
    xLog: true, yLog: true, height: 440, xLabel: "Signal above black (DN)", yLabel: "Noise σ (DN)",
  });
  plots.dr = new Plot($("#p-dr"), { xLog: true, height: 360, xLabel: "ISO", yLabel: "Dynamic range (EV)" });
}

function initCameraControls() {
  const makeSel = $("#make-select"), sel = $("#cam-select");
  makeSel.innerHTML = MAKES.map((g) => `<option value="${esc(g.key)}">${esc(g.name)} (${g.cams.length})</option>`).join("");
  // a new make opens its first model
  makeSel.onchange = () => { selectCamera(MAKES.find((g) => g.key === makeSel.value).cams[0].id); writeHash(); };
  sel.onchange = () => { selectCamera(sel.value); writeHash(); };
  $("#iso-all").onclick = () => { state.isoOn = new Set(byId[state.cam].summary.map((r) => r.iso)); renderCamera(true); };
  $("#iso-none").onclick = () => { state.isoOn = new Set(); renderCamera(true); };
  $("#show-pts").onchange = (e) => { state.showPts = e.target.checked; renderCamera(true); };
  $("#show-model").onchange = (e) => { state.showModel = e.target.checked; renderCamera(true); };
}

function selectCamera(id) {
  if (!byId[id]) id = CAMS[0].id;
  state.cam = id;
  state.isoOn = new Set(byId[id].summary.map((r) => r.iso));
  state.chanOff = new Set();
  const g = byId[id].group;
  $("#make-select").value = g.key;
  $("#cam-select").innerHTML = g.cams.map((c) =>
    `<option value="${esc(c.id)}">${esc(modelLabel(c))}</option>`).join("");
  $("#cam-select").value = id;
  renderCamera(false);
  loadPatches(id).then(() => { if (state.cam === id && state.mode === "camera") renderCamera(false); });
}

function renderCamera(keepView) {
  camPlots();
  const cam = byId[state.cam];
  const rows = cam.summary;
  const n = rows.length, many = n > 10;
  const isos = rows.map((r) => r.iso);
  const colors = isoColors(n);
  const colorOf = Object.fromEntries(isos.map((iso, k) => [iso, colors[k]]));
  const labeled = new Set(many ? isos.filter((i) => fullStop(i)).concat([isos[0], isos[n - 1]]) : isos);
  const r0 = rows[0];
  const P = patchStore[cam.id];

  // header
  $("#cam-title").textContent = `${camName(cam)} — dynamic range`;
  const frames = rows.reduce((a, r) => a + (r.n_frames || 0), 0);
  $("#cam-sub").innerHTML = `${esc(cam.folder)} &nbsp;·&nbsp; ${n} ISO setting${n > 1 ? "s" : ""} &nbsp;·&nbsp; ${frames} RAW frames
    &nbsp;·&nbsp; chart: DR_Grid 11×7` +
    (cam.has_png ? ` &nbsp;·&nbsp; <a href="${esc(cam.path)}/dr_results.png" target="_blank">static report (dr_results.png)</a>` : "");

  // ISO chips
  $("#iso-chips").innerHTML = isos.map((iso) =>
    `<span class="chip ${state.isoOn.has(iso) ? "" : "off"}" data-iso="${iso}"><span class="sw" style="background:${colorOf[iso]}"></span>${iso}</span>`).join("");
  $("#iso-chips").querySelectorAll(".chip").forEach((el) => {
    el.onclick = (e) => {
      const iso = +el.dataset.iso;
      if (e.shiftKey) state.isoOn = new Set([iso]);
      else if (state.isoOn.has(iso)) state.isoOn.delete(iso);
      else state.isoOn.add(iso);
      renderCamera(true);
    };
  });

  // channel toggles (the camera's own colors, with their point markers)
  const mkOf = P ? markerOf(P.colors) : {};
  $("#chan-toggles").innerHTML = P ? P.colors.map((c) =>
    `<label><input type="checkbox" data-ch="${esc(c)}" ${state.chanOff.has(c) ? "" : "checked"}> ${GLYPH[mkOf[c]]} ${esc(chanLabel(c))}</label>`).join(" ")
    : `<span class="hint">${cam.has_patches ? "loading patches…" : "no dr_patches.csv"}</span>`;
  $("#noise-markers").innerHTML = P && P.colors.length > 1
    ? `(marker: ${P.colors.map((c) => `${GLYPH[mkOf[c]]} ${esc(chanLabel(c))}`).join(" &nbsp;")})` : "";
  $("#chan-toggles").querySelectorAll("input").forEach((el) => {
    el.onchange = () => { const c = el.dataset.ch; el.checked ? state.chanOff.delete(c) : state.chanOff.add(c); renderCamera(true); };
  });

  // noise panels
  const snrL = [], noiseL = [], snrLines = [], noiseLines = [];
  rows.forEach((r) => {
    if (!state.isoOn.has(r.iso)) return;
    const col = colorOf[r.iso], sat = r.saturation_dn;
    const g = P && P.isos[String(r.iso)];
    if (state.showPts && g) {
      const ax = [], ay = [], bx = [], by = [], mk = [], idx = [];
      for (let i = 0; i < g.m.length; i++) {
        const m = g.m[i], v = g.v[i], c = g.c[i];
        if (!(m > 0 && v > 0) || state.chanOff.has(c)) continue;
        // colors the camera scaled go back on the fitted color's scale (SNR is unchanged)
        const sd = Math.sqrt(v), k = scaleOf(r, c);
        ax.push(Math.log2(m / k / sat)); ay.push(m / sd);
        bx.push(m / k); by.push(sd / k);
        mk.push(mkOf[c]); idx.push(i);
      }
      const tip = (i) => {
        const j = idx[i], f = g.frames[g.f[j]], c = g.c[j], k = scaleOf(r, c);
        const m = g.m[j] / k, sd = Math.sqrt(g.v[j]) / k;
        return `<b>ISO ${r.iso}</b> · ${esc(chanLabel(c))} · patch ${g.p[j]}<br>
          <span class="k">frame</span> ${esc(f.file)} (${sgn(f.ev_exif)} EV${f.ref ? ", reference" : ""})<br>
          <span class="k">signal</span> ${fmtNum(+m.toPrecision(4))} DN = ${sgn(Math.log2(m / sat), 2)} EV<br>
          <span class="k">noise σ</span> ${fmtNum(+sd.toPrecision(4))} DN · <span class="k">SNR</span> ${fmtNum(+(m / sd).toPrecision(3))}` +
          (k !== 1 ? `<br><span class="k">divided by</span> ${k.toFixed(2)} (${esc(chanLabel(c))} scaled in the raw file)` : "");
      };
      const size = many ? 3.5 : 4.5, alpha = many ? 0.45 : 0.55;
      snrL.push({ type: "points", x: ax, y: ay, markers: mk, color: col, size, alpha, hover: tip });
      noiseL.push({ type: "points", x: bx, y: by, markers: mk, color: col, size, alpha, hover: tip });
    }
    if (state.showModel && r.read_noise_dn > 0 && r.gain_e_per_dn > 0) {
      const S = modelCurve(r);
      const sd = S.map((s) => Math.sqrt(modelVar(r, s)));
      const tip = (i) => `<b>ISO ${r.iso}</b> · noise model<br>
        <span class="k">signal</span> ${fmtNum(+S[i].toPrecision(4))} DN = ${sgn(Math.log2(S[i] / sat), 2)} EV<br>
        <span class="k">noise σ</span> ${fmtNum(+sd[i].toPrecision(4))} DN · <span class="k">SNR</span> ${fmtNum(+(S[i] / sd[i]).toPrecision(3))}`;
      const lw = many ? 1.4 : 2;
      snrLines.push({ type: "line", x: S.map((s) => Math.log2(s / sat)), y: S.map((s, i) => s / sd[i]), color: col, width: lw, hover: tip, noAuto: true });
      noiseLines.push({ type: "line", x: S, y: sd, color: col, width: lw, hover: tip, noAuto: !!P && state.showPts });
    }
  });
  const tp = pdrFloor(r0);
  plots.snr.setData({
    layers: [...snrL, ...snrLines],
    hlines: [
      { y: 1, dash: [6, 4], label: "SNR = 1  (engineering DR floor)" },
      { y: tp, dash: [1.5, 3], label: `SNR = ${tp.toFixed(2)} per pixel  =  SNR ${PDR_SNR} at CoC (diag/${cocDiv(r0)})\n(photographic DR floor)` },
    ],
  }, keepView);
  if (!snrL.length && snrLines.length) {   // model only: fit the view to the curves
    plots.snr.layers.forEach((L) => (L.noAuto = false));
    plots.snr.home = plots.snr._autoHome();
    if (!keepView) plots.snr.resetView();
  }
  plots.noise.setData({ layers: [...noiseL, ...noiseLines] }, keepView);

  // DR vs ISO
  const edr = rows.map((r) => r.engineering_dr_ev), pdr = rows.map((r) => r.photographic_dr_ev);
  const drTip = (i) => `<b>ISO ${isos[i]}</b><br><span class="k">engineering DR</span> ${fx(edr[i])} EV<br><span class="k">photographic DR</span> ${fx(pdr[i])} EV${nrTip(rows[i])}`;
  const nr = rows.map(isNR);
  const lo = Math.min(...pdr.filter(isFinite)), hi = Math.max(...edr.filter(isFinite));
  plots.dr.setOpts({
    xTicks: isos, xTickFmt: (v) => (labeled.has(v) ? String(v) : ""),
    home: { y: [Math.max(0, Math.floor(lo) - 1.5), Math.ceil(hi) + 1] },
    xLabel: "ISO" + (many ? "   (all measured ISOs ticked; full stops labeled)" : ""),
  });
  const ms = many ? 6 : 8;
  const labels = [];
  isos.forEach((iso, i) => {
    if (!labeled.has(iso)) return;
    if (isFinite(edr[i])) labels.push({ x: iso, y: edr[i], text: edr[i].toFixed(1), dy: -13 });
    if (isFinite(pdr[i])) labels.push({ x: iso, y: pdr[i], text: pdr[i].toFixed(1), dy: 15 });
  });
  plots.dr.setData({
    layers: [
      { type: "line", x: isos, y: edr, color: SERIES_1, pointMarkers: true, markerSize: ms, crosses: nr, hover: drTip },
      { type: "line", x: isos, y: pdr, color: SERIES_2, pointMarkers: true, markerSize: ms, crosses: nr, hover: drTip },
    ],
    labels,
  }, keepView);
  $("#dr-legend").innerHTML = `<span class="item">${swatchLine(SERIES_1)} Engineering DR</span>
    <span class="item">${swatchLine(SERIES_2)} Photographic DR</span>
    <span class="break"></span>${nrLegend(rows)}`;

  renderCamTable(cam, colorOf);
}

function pct(a, b) { return a != null && b ? (100 * (a / b - 1) >= 0 ? "+" : "−") + Math.abs(100 * (a / b - 1)).toFixed(0) + "%" : "–"; }

function renderCamTable(cam, colorOf) {
  const rows = cam.summary;
  const solo = state.isoOn.size === 1 ? [...state.isoOn][0] : null;
  const head = ["ISO", "Bracket EXIF (EV)", "Bracket meas. (EV)", "Read σ (DN)", "Gain (e⁻/DN)", "Read (e⁻)",
    "Full well (e⁻)", "Pair check read / gain", "EDR (EV)", "PDR (EV)", "Patches",
    ...(cam.debug_isos.length ? ["Overlay"] : []), "⚠"];
  const body = rows.map((r) => {
    const meas = r.bracket_measured_min_ev != null ? `${sgn(r.bracket_measured_min_ev)} … ${sgn(r.bracket_measured_max_ev)}` : "–";
    // debug overlays are only there in live mode (serve.py) or with publish.py --debug
    const dbg = !cam.debug_isos.length ? "" : `<td>${cam.debug_isos.includes(r.iso)
      ? `<a href="${esc(cam.path)}/debug/iso_${r.iso}_patches.jpg" target="_blank" onclick="event.stopPropagation()">view</a>` : "–"}</td>`;
    const cls = r.iso === solo ? "solo" : state.isoOn.has(r.iso) ? "" : "dim";
    return `<tr data-iso="${r.iso}" class="${cls}">
      <td><span class="sw" style="background:${colorOf[r.iso]}"></span>${r.iso}</td>
      <td>${sgn(r.bracket_exif_min_ev)} … ${sgn(r.bracket_exif_max_ev)} &nbsp;(${r.n_frames})</td>
      <td>${meas}</td>
      <td>${fx(r.read_noise_dn)}${r.read_noise_extrapolated ? "*" : ""}</td>
      <td>${fx(r.gain_e_per_dn, 3)}</td>
      <td>${fx(r.read_noise_e)}</td>
      <td>${thou(r.full_well_e)}</td>
      <td>${pct(r.pair_read_noise_dn, r.read_noise_dn)} / ${pct(r.pair_gain_e_per_dn, r.gain_e_per_dn)}</td>
      <td>${fx(r.engineering_dr_ev)}</td>
      <td>${fx(r.photographic_dr_ev)}</td>
      <td>${r.n_patch_measurements ?? "–"}</td>
      ${dbg}
      <td>${r.warnings.length ? `<span class="warn-badge" title="${esc(r.warnings.join("\n"))}">${r.warnings.length}</span>` : ""}</td>
    </tr>`;
  }).join("");
  const t = $("#cam-table");
  t.innerHTML = `<thead><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${body}</tbody>`;
  t.querySelectorAll("tbody tr").forEach((tr) => {
    tr.onclick = () => {
      const iso = +tr.dataset.iso;
      state.isoOn = solo === iso ? new Set(rows.map((r) => r.iso)) : new Set([iso]);
      renderCamera(true);
    };
  });

  const r0 = rows[0], diag = diagPx(r0), tp = pdrFloor(r0);
  // how saturation was found: one source for the camera, or each source with its ISOs
  const sats = rows.map((r) => r.saturation_dn).filter((v) => v != null);
  const satLo = Math.min(...sats), satHi = Math.max(...sats);
  const bySource = new Map();
  rows.forEach((r) => { const s = r.saturation_source || "source not recorded"; bySource.set(s, [...(bySource.get(s) || []), r.iso]); });
  const satNote = `Saturation ${thou(satLo)}${satHi - satLo < 1 ? "" : `–${thou(satHi)}`} DN above black (` +
    (bySource.size === 1 ? esc([...bySource.keys()][0])
      : [...bySource].map(([s, isos]) => `${esc(s)}: ISO ${isos.join(", ")}`).join("; ")) + ")";
  // colors the camera scaled in the raw file: the fit uses the color with scale 1 alone
  // (an ISO whose single-color fit failed has no scales and stays pooled)
  const scaled = rows.map(scaledColors).find((s) => s.length);
  const ref = scaled && scaled.find((s) => s.k === 1)?.c;
  const refIsos = rows.filter((r) => scaledColors(r).length).map((r) => r.iso);
  // stacked-layer sensors (Foveon): the model is the mean of the per-layer models
  const meanIsos = rows.filter((r) => r.noise_model === "layer mean").map((r) => r.iso);
  const layerNote = "the mean of the per-layer models (the layers differ in gain and read noise)";
  const notes = [
    `Sensor ${r0.sensor_width_px}×${r0.sensor_height_px} px &nbsp;·&nbsp; CoC = diagonal/${cocDiv(r0)} = ${(diag / cocDiv(r0)).toFixed(2)} px
     &nbsp;·&nbsp; PDR floor: SNR ${PDR_SNR} at CoC = ${tp.toFixed(2)} per pixel &nbsp;·&nbsp; ${satNote}`,
    "EDR = log2(saturation / read noise). &nbsp;PDR = log2(saturation / signal at PDR floor). &nbsp;Noise model: σ² = read² + S/gain + (PRNU·S)², " +
      (meanIsos.length && meanIsos.length === rows.length ? `${layerNote}.`
        : meanIsos.length ? `${layerNote} at ISO ${meanIsos.join(", ")}; all layers pooled at the other ISOs.`
        : !ref ? "all color channels pooled."
        : refIsos.length === rows.length ? `fitted to ${esc(chanLabel(ref))} only.`
        : `fitted to ${esc(chanLabel(ref))} only at ISO ${refIsos.join(", ")}; all color channels pooled at the other ISOs.`),
  ];
  if (ref) {
    const others = scaled.filter((s) => s.c !== ref).map((s) => `${esc(chanLabel(s.c))} ×${s.k.toFixed(2)}`).join(", ");
    notes.push(`Colors scaled in the raw file: ${others} relative to ${esc(chanLabel(ref))} (same read noise in electrons).
      They are plotted divided by that factor; saturation is ${esc(chanLabel(ref))}'s own clipping point.`);
  }
  notes.push(
    "Pair check: temporal-only fit from adjacent brackets (frame_j − k·frame_i cancels chart texture &amp; PRNU); % difference vs. main fit.",
    `Data: <a href="${esc(cam.path)}/dr_summary.csv">dr_summary.csv</a> (per ISO) and <a href="${esc(cam.path)}/dr_patches.csv">dr_patches.csv</a> (every patch measurement).`,
  );
  if (rows.some((r) => r.read_noise_extrapolated)) notes.push("* read noise extrapolated: darkest measured patch above the noise floor.");
  $("#cam-notes").innerHTML = notes.join("<br>");

  const warn = rows.filter((r) => r.warnings.length);
  const nw = warn.reduce((a, r) => a + r.warnings.length, 0);
  $("#cam-warnings").innerHTML = nw ? `<details><summary>${nw} warning${nw > 1 ? "s" : ""}</summary><ul>${
    warn.map((r) => r.warnings.map((w) => `<li><b>ISO ${r.iso}:</b> ${esc(w)}</li>`).join("")).join("")}</ul></details>` : "";
}

/* ================================================================ COMPARE VIEW */
function cmpPlots() {
  if (plots.cdr) return;
  plots.cdr = new Plot($("#c-dr"), { xLog: true, height: 400, xLabel: "ISO", yLabel: "Dynamic range (EV)" });
  plots.cread = new Plot($("#c-read"), { xLog: true, yLog: true, height: 320, xLabel: "ISO", yLabel: "Read noise (e⁻)" });
  plots.cfw = new Plot($("#c-fw"), { xLog: true, yLog: true, height: 320, xLabel: "ISO", yLabel: "Full well (e⁻)" });
  plots.csnr = new Plot($("#c-snr"), { yLog: true, height: 460 });
}

function cmpColor(id) { const e = state.cmp.find((c) => c.id === id); return e ? CAT[e.slot] : null; }

function toggleCmp(id) {
  const i = state.cmp.findIndex((c) => c.id === id);
  if (i >= 0) state.cmp.splice(i, 1);
  else {
    if (state.cmp.length >= MAX_CMP) return;
    const used = new Set(state.cmp.map((c) => c.slot));
    state.cmp.push({ id, slot: [...Array(MAX_CMP).keys()].find((s) => !used.has(s)) });
  }
  writeHash();
  renderCompare(false);
}

function initCompareControls() {
  document.querySelectorAll('input[name="cmp-metric"]').forEach((el) => (el.onchange = () => { state.cmpMetric = el.value; renderCompare(true); }));
  document.querySelectorAll('input[name="cmp-norm"]').forEach((el) => (el.onchange = () => { state.cmpNorm = el.value; renderCmpSnr(false); }));
  document.querySelectorAll('input[name="cmp-x"]').forEach((el) => (el.onchange = () => { state.cmpX = el.value; renderCmpSnr(false); }));
  $("#cmp-iso").onchange = (e) => { state.cmpIso = +e.target.value; writeHash(); renderCmpSnr(true); renderCmpTable(); };
  $("#cmp-pts").onchange = (e) => { state.cmpPts = e.target.checked; renderCmpSnr(true); };
}

function nearestRow(cam, iso) {
  let best = null, bd = Infinity;
  for (const r of cam.summary) {
    const d = Math.abs(Math.log2(r.iso / iso));
    if (d < bd - 1e-9) { bd = d; best = r; }
  }
  return best;
}

function renderCompare(keepView) {
  cmpPlots();
  const sel = state.cmp.map((c) => byId[c.id]);

  const chip = (c) => {
    const col = cmpColor(c.id);
    const full = !col && state.cmp.length >= MAX_CMP;
    return `<span class="chip ${col ? "" : "off"} ${full ? "disabled" : ""}" data-id="${esc(c.id)}" title="${esc(camName(c))} · folder ${esc(c.folder)}">
      <span class="sw" style="background:${col || "transparent"}"></span>${esc(c.model)}${c.dup ? ` <small>${esc(c.folder)}</small>` : ""}</span>`;
  };
  $("#cmp-cams").innerHTML = MAKES.map((g) =>
    `<div class="make-group"><span class="make">${esc(g.name)}</span>${g.cams.map(chip).join("")}</div>`).join("");
  $("#cmp-cams").querySelectorAll(".chip").forEach((el) => (el.onclick = () => toggleCmp(el.dataset.id)));

  // ISO options: union over selected cameras (all cameras if none selected)
  const isoSet = new Set();
  (sel.length ? sel : CAMS).forEach((c) => c.summary.forEach((r) => isoSet.add(r.iso)));
  const allIsos = [...isoSet].sort((a, b) => a - b);
  if (state.cmpIso == null || !isoSet.has(state.cmpIso)) state.cmpIso = isoSet.has(100) ? 100 : allIsos[0];
  $("#cmp-iso").innerHTML = allIsos.map((i) => `<option ${i === state.cmpIso ? "selected" : ""}>${i}</option>`).join("");

  const labeled = new Set(allIsos.length > 12 ? allIsos.filter(fullStop).concat([allIsos[0], allIsos[allIsos.length - 1]]) : allIsos);
  const xOpts = { xTicks: allIsos, xTickFmt: (v) => (labeled.has(v) ? String(v) : "") };

  // DR vs ISO
  const layers = [];
  let lo = Infinity, hi = -Infinity;
  for (const cam of sel) {
    const col = cmpColor(cam.id), rows = cam.summary, isos = rows.map((r) => r.iso);
    const edr = rows.map((r) => r.engineering_dr_ev), pdr = rows.map((r) => r.photographic_dr_ev);
    const tip = (i) => `<b>${esc(camLabel(cam))}</b> · ISO ${isos[i]}<br>
      <span class="k">engineering DR</span> ${fx(edr[i])} EV<br><span class="k">photographic DR</span> ${fx(pdr[i])} EV${nrTip(rows[i])}`;
    const nr = rows.map(isNR);
    if (state.cmpMetric !== "pdr") {
      layers.push({ type: "line", x: isos, y: edr, color: col, pointMarkers: true, markerSize: 6, crosses: nr, hover: tip });
      edr.forEach((v) => { if (isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
    }
    if (state.cmpMetric !== "edr") {
      layers.push({ type: "line", x: isos, y: pdr, color: col, dash: [7, 4], pointMarkers: true, markerSize: 6, crosses: nr, hover: tip });
      pdr.forEach((v) => { if (isFinite(v)) { lo = Math.min(lo, v); hi = Math.max(hi, v); } });
    }
  }
  plots.cdr.setOpts({ ...xOpts, home: isFinite(lo) ? { y: [Math.max(0, Math.floor(lo) - 1), Math.ceil(hi) + 1] } : {} });
  plots.cdr.setData({ layers }, keepView);
  $("#cmp-legend").innerHTML = sel.map((cam) => `<span class="item">${swatchLine(cmpColor(cam.id), false)}${
    state.cmpMetric === "both" ? swatchLine(cmpColor(cam.id), true) : ""} ${esc(camLabel(cam))}</span>`).join("")
    + (!sel.length ? `<span class="item muted">Select cameras above to compare them.</span>`
      : (state.cmpMetric === "both" ? `<span class="item muted">— solid EDR, dashed PDR</span>` : "")
        + `<span class="break"></span>${nrLegend(sel.flatMap((c) => c.summary))}`);

  // read noise and full well vs ISO
  const metricLayers = (key, unit, digits) => sel.map((cam) => {
    const rows = cam.summary.filter((r) => r[key] > 0);
    return {
      type: "line", x: rows.map((r) => r.iso), y: rows.map((r) => r[key]), color: cmpColor(cam.id),
      pointMarkers: true, markerSize: 6,
      hover: (i) => `<b>${esc(camLabel(cam))}</b> · ISO ${rows[i].iso}<br>${digits === 0 ? thou(rows[i][key]) : fx(rows[i][key], digits)} ${unit}`,
    };
  });
  plots.cread.setOpts(xOpts);
  plots.cfw.setOpts(xOpts);
  plots.cread.setData({ layers: metricLayers("read_noise_e", "e⁻ read noise", 2) }, keepView);
  plots.cfw.setData({ layers: metricLayers("full_well_e", "e⁻ full well", 0) }, keepView);

  renderCmpSnr(keepView);
  renderCmpTable();
}

function renderCmpSnr(keepView) {
  const sel = state.cmp.map((c) => byId[c.id]);
  const coc = state.cmpNorm === "coc", inE = state.cmpX === "e";
  plots.csnr.setOpts({
    xLog: inE,
    xLabel: inE ? "Signal (electrons per pixel)" : "Signal relative to saturation (EV)",
    yLabel: coc ? `SNR normalized to CoC (diag/1442)` : "Per-pixel SNR",
    home: inE ? { y: [coc ? 1 : 0.1, null] } : { x: [-18, 0.3], y: [coc ? 1 : 0.1, null] },
  });
  const layers = [], pts = [];
  for (const cam of sel) {
    const r = nearestRow(cam, state.cmpIso);
    if (!r || !(r.gain_e_per_dn > 0)) continue;
    const col = cmpColor(cam.id), sat = r.saturation_dn, g = r.gain_e_per_dn;
    const k = coc ? diagPx(r) / cocDiv(r) : 1;
    const X = (S) => (inE ? S * g : Math.log2(S / sat));
    const approx = r.iso !== state.cmpIso ? "≈ " : "";
    const S = modelCurve(r);
    const y = S.map((s) => (s / Math.sqrt(modelVar(r, s))) * k);
    layers.push({
      type: "line", x: S.map(X), y, color: col, width: 2,
      hover: (i) => `<b>${esc(camLabel(cam))}</b> · ${approx}ISO ${r.iso} · model<br>
        <span class="k">signal</span> ${sgn(Math.log2(S[i] / sat), 2)} EV = ${fmtNum(+(S[i] * g).toPrecision(3))} e⁻<br>
        <span class="k">SNR</span> ${fmtNum(+y[i].toPrecision(3))} ${coc ? "(CoC)" : "(per pixel)"}`,
    });
    if (state.cmpPts) {
      const P = patchStore[cam.id];
      if (!P) { loadPatches(cam.id).then((d) => d && state.mode === "compare" && renderCmpSnr(true)); continue; }
      const gp = P.isos[String(r.iso)];
      if (!gp) continue;
      const ax = [], ay = [], mk = [], mkOf = markerOf(P.colors);
      for (let i = 0; i < gp.m.length; i++) {
        const m = gp.m[i], v = gp.v[i], c = gp.c[i];
        if (!(m > 0 && v > 0)) continue;
        ax.push(X(m / scaleOf(r, c))); ay.push((m / Math.sqrt(v)) * k); mk.push(mkOf[c]);
      }
      pts.push({ type: "points", x: ax, y: ay, markers: mk, color: col, size: 3.5, alpha: 0.35, noAuto: true });
    }
  }
  const hl = coc
    ? [{ y: PDR_SNR, dash: [1.5, 3], label: `SNR ${PDR_SNR} at CoC  (photographic DR floor, same for every camera)` }]
    : [{ y: 1, dash: [6, 4], label: "SNR = 1  (engineering DR floor)" }];
  plots.csnr.setData({ layers: [...pts, ...layers], hlines: hl }, keepView);
}

function renderCmpTable() {
  const sel = state.cmp.map((c) => byId[c.id]);
  $("#cmp-table-sub").textContent = `(at ISO ${state.cmpIso}; ≈ marks the nearest available ISO)`;
  const head = ["Make", "Model", "Sensor", "ISO", "Read (e⁻)", "Gain (e⁻/DN)", "Full well (e⁻)", "EDR (EV)", "PDR (EV)", "Best PDR (EV)", "Base ISO range"];
  const body = sel.map((cam) => {
    const r = nearestRow(cam, state.cmpIso);
    const best = cam.summary.reduce((a, b) => ((b.photographic_dr_ev ?? -1) > (a.photographic_dr_ev ?? -1) ? b : a));
    const mp = (r.sensor_width_px * r.sensor_height_px) / 1e6;
    const isos = cam.summary.map((x) => x.iso);
    return `<tr data-id="${esc(cam.id)}" title="Open ${esc(camLabel(cam))} in the camera view">
      <td class="l"><span class="sw" style="background:${cmpColor(cam.id)}"></span>${esc(cam.group.name)}</td>
      <td class="l">${esc(modelLabel(cam))}</td>
      <td>${r.sensor_width_px}×${r.sensor_height_px} (${mp.toFixed(1)} MP)</td>
      <td>${r.iso !== state.cmpIso ? "≈ " : ""}${r.iso}</td>
      <td>${fx(r.read_noise_e)}</td>
      <td>${fx(r.gain_e_per_dn, 3)}</td>
      <td>${thou(r.full_well_e)}</td>
      <td>${fx(r.engineering_dr_ev)}</td>
      <td>${fx(r.photographic_dr_ev)}</td>
      <td>${fx(best.photographic_dr_ev)} <span class="muted">@ ${best.iso}</span></td>
      <td>${isos[0]} – ${isos[isos.length - 1]}</td>
    </tr>`;
  }).join("");
  const t = $("#cmp-table");
  t.innerHTML = `<thead><tr>${head.map((h, i) => `<th class="${i < 2 ? "l" : ""}">${h}</th>`).join("")}</tr></thead><tbody>${body}</tbody>`;
  t.querySelectorAll("tbody tr").forEach((tr) => (tr.onclick = () => { setMode("camera"); selectCamera(tr.dataset.id); writeHash(); }));
  $("#cmp-notes").innerHTML = sel.length ? "EDR/PDR use the same definitions as the camera view. PDR is normalized to a CoC of diagonal/1442, so sensors of different resolution compare directly; per-pixel SNR does not."
    : "Select cameras above to compare them.";
}

/* ================================================================ routing */
function setMode(mode) {
  state.mode = mode;
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("on", b.dataset.mode === mode));
  $("#camera-view").hidden = mode !== "camera";
  $("#compare-view").hidden = mode !== "compare";
  if (mode === "camera") { if (!plots.snr) selectCamera(state.cam || CAMS[0].id); else renderCamera(true); }
  else renderCompare(true);
}

function writeHash() {
  const h = state.mode === "camera" ? `camera=${encodeURIComponent(state.cam)}`
    : `compare=${state.cmp.map((c) => encodeURIComponent(c.id)).join(",")}&iso=${state.cmpIso ?? ""}`;
  history.replaceState(null, "", "#" + h);
}

function readHash() {
  const p = new URLSearchParams(location.hash.slice(1));
  if (p.has("compare")) {
    state.cmp = [];
    p.get("compare").split(",").filter((id) => byId[id]).slice(0, MAX_CMP).forEach((id, slot) => state.cmp.push({ id, slot }));
    if (p.get("iso")) state.cmpIso = +p.get("iso");
    return "compare";
  }
  if (p.has("camera")) state.cam = byId[p.get("camera")] ? p.get("camera") : null;
  return "camera";
}

async function main() {
  try {
    CAMS = await DRData.loadCameras();
  } catch (e) {
    console.error(e);
    $("#nodata-detail").textContent = String(e.message || e);
  }
  CAMS.sort(byMakeModel);
  MAKES = groupByMake(CAMS);
  markDuplicates(CAMS);
  byId = Object.fromEntries(CAMS.map((c) => [c.id, c]));
  $("#loading").hidden = true;
  if (!CAMS.length) { $("#nodata").hidden = false; return; }
  initCameraControls();
  initCompareControls();
  document.querySelectorAll(".tabs button").forEach((b) => (b.onclick = () => { setMode(b.dataset.mode); writeHash(); }));
  setMode(readHash());
  writeHash();
}

main();

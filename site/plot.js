/* Minimal canvas plotter: linear/log axes, wheel zoom, drag pan, shift-drag box zoom,
   double-click reset, nearest-mark hover tooltip. Styled like dr_analysis.py's figures. */
"use strict";

const STYLE = {
  ink: "#0b0b0b", ink2: "#52514e", muted: "#898781", grid: "#e1e0d9", axis: "#c3c2b7",
  surface: "#fcfcfb", font: '12px system-ui, "Segoe UI", "DejaVu Sans", sans-serif',
  fontSmall: '11px system-ui, "Segoe UI", "DejaVu Sans", sans-serif',
};

const SUP = { "-": "⁻", 0: "⁰", 1: "¹", 2: "²", 3: "³", 4: "⁴", 5: "⁵", 6: "⁶", 7: "⁷", 8: "⁸", 9: "⁹" };
const supText = (n) => String(n).split("").map((c) => SUP[c] ?? c).join("");

function fmtNum(v) {
  if (v === 0) return "0";
  const a = Math.abs(v);
  if (a >= 1e5 || a < 1e-3) {
    const e = Math.floor(Math.log10(a));
    const m = v / 10 ** e;
    return (Math.abs(m - 1) < 1e-9 ? "" : +m.toFixed(2) + "×") + "10" + supText(e);
  }
  return String(+v.toPrecision(6));
}

function niceStep(span, target) {
  const raw = span / Math.max(target, 1);
  const p = 10 ** Math.floor(Math.log10(raw));
  const f = raw / p;
  return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * p;
}

function linTicks(a, b, target) {
  const st = niceStep(b - a, target);
  const out = [];
  for (let v = Math.ceil(a / st) * st; v <= b + st * 1e-9; v += st) out.push(Math.abs(v) < st * 1e-9 ? 0 : v);
  const dec = Math.min(10, Math.max(0, -Math.floor(Math.log10(st) + 1e-9)));
  return { ticks: out, fmt: (v) => String(+v.toFixed(dec)) };
}

/* log axis ticks in data units; a, b are log10 bounds */
function logTicks(a, b, target) {
  const span = b - a;
  if (span > 2.2) {
    const step = Math.max(1, Math.ceil(span / target));
    const out = [];
    for (let k = Math.ceil(a); k <= b; k++) if (k % step === 0) out.push(10 ** k);
    return { ticks: out, fmt: (v) => "10" + supText(Math.round(Math.log10(v))) };
  }
  if (span > 0.45) {
    const mults = span > 1.2 ? [1, 2, 5] : [1, 2, 3, 5];
    const out = [];
    for (let k = Math.floor(a); k <= Math.ceil(b); k++)
      for (const m of mults) {
        const v = m * 10 ** k;
        const l = Math.log10(v);
        if (l >= a - 1e-9 && l <= b + 1e-9) out.push(v);
      }
    return { ticks: out, fmt: fmtNum };
  }
  const lt = linTicks(10 ** a, 10 ** b, target);
  return { ticks: lt.ticks.filter((v) => v > 0), fmt: fmtNum };
}

const _spriteCache = new Map();
function sprite(color, marker, size, alpha) {
  const dpr = window.devicePixelRatio || 1;
  const key = `${color}|${marker}|${size}|${alpha}|${dpr}`;
  let c = _spriteCache.get(key);
  if (c) return c;
  const px = Math.ceil((size + 2) * dpr);
  c = document.createElement("canvas");
  c.width = c.height = px;
  const g = c.getContext("2d");
  g.scale(dpr, dpr);
  g.globalAlpha = alpha;
  g.fillStyle = color;
  const r = size / 2, o = (size + 2) / 2;
  g.beginPath();
  if (marker === "s") g.rect(o - r * 0.85, o - r * 0.85, r * 1.7, r * 1.7);
  else if (marker === "^") { g.moveTo(o, o - r); g.lineTo(o + r, o + r * 0.8); g.lineTo(o - r, o + r * 0.8); g.closePath(); }
  else if (marker === "d") { g.moveTo(o, o - r); g.lineTo(o + r * 0.8, o); g.lineTo(o, o + r); g.lineTo(o - r * 0.8, o); g.closePath(); }
  else g.arc(o, o, r, 0, Math.PI * 2);
  g.fill();
  c._off = (size + 2) / 2;
  _spriteCache.set(key, c);
  return c;
}

/* "×" point marker of diameter ~ms, with a surface-colored halo so it reads on top of the line */
function drawCross(g, x, y, ms, color) {
  const r = ms / 2 + 0.5;
  g.lineCap = "round";
  for (const [w, c] of [[2.4 + 3, STYLE.surface], [2.4, color]]) {
    g.lineWidth = w; g.strokeStyle = c;
    g.beginPath();
    g.moveTo(x - r, y - r); g.lineTo(x + r, y + r);
    g.moveTo(x - r, y + r); g.lineTo(x + r, y - r);
    g.stroke();
  }
  g.lineCap = "butt";
}

/* "■" point marker of width ~ms, with the same halo; cross: an "×" cut out of a larger one */
function drawSquare(g, x, y, ms, color, cross) {
  const r = ms / 2 + (cross ? 2 : 0.5);
  for (const [h, c] of [[r + 1.5, STYLE.surface], [r, color]]) {
    g.fillStyle = c;
    g.fillRect(x - h, y - h, 2 * h, 2 * h);
  }
  if (!cross) return;
  const k = r - 1.5;
  g.lineWidth = 1.8; g.strokeStyle = STYLE.surface;
  g.beginPath();
  g.moveTo(x - k, y - k); g.lineTo(x + k, y + k);
  g.moveTo(x - k, y + k); g.lineTo(x + k, y - k);
  g.stroke();
}

class Plot {
  /* opts: xLog, yLog, xLabel, yLabel, xTicks (fixed data values), xTickFmt, height,
     home: {x:[a,b], y:[a,b]} in data units (any entry may be null -> auto) */
  constructor(el, opts = {}) {
    this.el = el;
    this.o = Object.assign({ xLog: false, yLog: false, height: 420 }, opts);
    el.classList.add("plot");
    this.canvas = document.createElement("canvas");
    this.tip = document.createElement("div");
    this.tip.className = "tip";
    this.box = document.createElement("div");
    this.box.className = "zoombox";
    const reset = document.createElement("button");
    reset.className = "reset";
    reset.textContent = "Reset view";
    reset.title = "Reset zoom (or double-click the chart)";
    reset.onclick = () => this.resetView();
    el.append(this.canvas, this.tip, this.box, reset);
    this.layers = [];
    this.hlines = [];
    this.labels = [];
    this.view = null;
    this.margin = { l: 62, r: 16, t: 12, b: 46 };
    this._bind();
    new ResizeObserver(() => this._resize()).observe(el);
    this._resize();
  }

  tx(v) { return this.o.xLog ? Math.log10(v) : v; }
  ty(v) { return this.o.yLog ? Math.log10(v) : v; }
  ix(v) { return this.o.xLog ? 10 ** v : v; }
  iy(v) { return this.o.yLog ? 10 ** v : v; }

  /* line layers may set crosses:[bool] and squares:[bool] to draw "×" or "■" instead of "●" at
     those points (pointMarkers), and an "×" in a "■" where both are set
     layers: [{type:'points'|'line', x:[], y:[], color, size, alpha, marker | markers:[] ('o' 's' '^' 'd'),
               width, dash, hover:(i)=>html, pointMarkers:bool}]
     hlines: [{y, dash, label}], labels: [{x, y, text, dy}] */
  setData({ layers = [], hlines = [], labels = [] }, keepView = false) {
    this.layers = layers;
    this.hlines = hlines;
    this.labels = labels;
    this.home = this._autoHome();
    if (!keepView || !this.view) this.view = { ...this.home };
    this.draw();
  }

  setOpts(o) { Object.assign(this.o, o); }

  _autoHome() {
    let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
    for (const L of this.layers) {
      if (L.noAuto) continue;
      for (let i = 0; i < L.x.length; i++) {
        const x = this.tx(L.x[i]), y = this.ty(L.y[i]);
        if (!isFinite(x) || !isFinite(y)) continue;
        if (x < x0) x0 = x; if (x > x1) x1 = x;
        if (y < y0) y0 = y; if (y > y1) y1 = y;
      }
    }
    if (!isFinite(x0)) { x0 = 0; x1 = 1; y0 = 0; y1 = 1; }
    const h = this.o.home || {};
    const pad = (a, b, f) => { const d = (b - a) || Math.abs(a) || 1; return [a - d * f, b + d * f]; };
    let [ax, bx] = pad(x0, x1, 0.04);
    let [ay, by] = pad(y0, y1, 0.06);
    if (h.x) { if (h.x[0] != null) ax = Math.max(ax, this.tx(h.x[0])); if (h.x[1] != null) bx = this.tx(h.x[1]); }
    if (h.xMin != null) ax = this.tx(h.xMin);
    if (h.y) { if (h.y[0] != null) ay = this.ty(h.y[0]); if (h.y[1] != null) by = this.ty(h.y[1]); }
    if (bx <= ax) bx = ax + 1;
    if (by <= ay) by = ay + 1;
    return { x0: ax, x1: bx, y0: ay, y1: by };
  }

  resetView() { this.view = { ...this.home }; this.draw(); }

  _resize() {
    const dpr = window.devicePixelRatio || 1;
    const w = this.el.clientWidth;
    const h = this.o.height;
    if (!w || (w === this.W && h === this.H && dpr === this.dpr)) return;
    this.W = w; this.H = h;
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(h * dpr);
    this.canvas.style.width = w + "px";
    this.canvas.style.height = h + "px";
    this.dpr = dpr;
    // resizing clears the canvas: repaint now, not on the next frame
    if (this._raf) { cancelAnimationFrame(this._raf); this._raf = 0; }
    if (this.view) this._draw();
  }

  get pw() { return this.W - this.margin.l - this.margin.r; }
  get ph() { return this.H - this.margin.t - this.margin.b; }
  sx(tv) { return this.margin.l + (tv - this.view.x0) / (this.view.x1 - this.view.x0) * this.pw; }
  sy(tv) { return this.margin.t + (1 - (tv - this.view.y0) / (this.view.y1 - this.view.y0)) * this.ph; }
  ux(px) { return this.view.x0 + (px - this.margin.l) / this.pw * (this.view.x1 - this.view.x0); }
  uy(py) { return this.view.y0 + (1 - (py - this.margin.t) / this.ph) * (this.view.y1 - this.view.y0); }

  draw() {
    if (!this.view || !this.W) return;
    if (this._raf) return;
    this._raf = requestAnimationFrame(() => { this._raf = 0; this._draw(); });
  }

  _ticksX() {
    const v = this.view;
    if (this.o.xTicks) {
      const t = this.o.xTicks.filter((x) => { const l = this.tx(x); return l >= v.x0 - 1e-9 && l <= v.x1 + 1e-9; });
      return { ticks: t, fmt: this.o.xTickFmt || fmtNum };
    }
    const target = Math.max(3, Math.floor(this.pw / 80));
    return this.o.xLog ? logTicks(v.x0, v.x1, target) : linTicks(v.x0, v.x1, target);
  }

  _ticksY() {
    const v = this.view, target = Math.max(3, Math.floor(this.ph / 45));
    return this.o.yLog ? logTicks(v.y0, v.y1, target) : linTicks(v.y0, v.y1, target);
  }

  _draw() {
    const g = this.canvas.getContext("2d");
    const { l, t } = this.margin, pw = this.pw, ph = this.ph;
    g.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    g.fillStyle = STYLE.surface;
    g.fillRect(0, 0, this.W, this.H);

    const xt = this._ticksX(), yt = this._ticksY();
    // grid
    g.strokeStyle = STYLE.grid;
    g.lineWidth = 0.75;
    g.beginPath();
    for (const v of xt.ticks) { const x = Math.round(this.sx(this.tx(v))) + 0.5; g.moveTo(x, t); g.lineTo(x, t + ph); }
    for (const v of yt.ticks) { const y = Math.round(this.sy(this.ty(v))) + 0.5; g.moveTo(l, y); g.lineTo(l + pw, y); }
    g.stroke();

    // data (clipped)
    g.save();
    g.beginPath();
    g.rect(l, t, pw, ph);
    g.clip();
    for (const L of this.layers) (L.type === "line" ? this._drawLine : this._drawPoints).call(this, g, L);
    for (const h of this.hlines) {
      const y = this.sy(this.ty(h.y));
      g.strokeStyle = h.color || STYLE.ink2;
      g.lineWidth = 1;
      g.setLineDash(h.dash || []);
      g.beginPath(); g.moveTo(l, y); g.lineTo(l + pw, y); g.stroke();
      g.setLineDash([]);
      if (h.label) {
        g.font = STYLE.fontSmall;
        const lines = h.label.split("\n");
        const w = Math.max(...lines.map((s) => g.measureText(s).width));
        const x = l + pw - 8, y0 = y + 4;
        g.fillStyle = "rgba(252,252,251,0.85)";
        g.fillRect(x - w - 3, y0 - 1, w + 6, lines.length * 14 + 2);
        g.fillStyle = STYLE.ink2;
        g.textAlign = "right"; g.textBaseline = "top";
        lines.forEach((s, i) => g.fillText(s, x, y0 + i * 14));
      }
    }
    g.font = STYLE.fontSmall;
    g.fillStyle = STYLE.ink2;
    g.textAlign = "center";
    g.textBaseline = "middle";
    for (const a of this.labels) {
      const x = this.sx(this.tx(a.x)), y = this.sy(this.ty(a.y)) + (a.dy || 0);
      if (isFinite(x) && isFinite(y)) g.fillText(a.text, x, y);
    }
    if (this._hi) this._drawHighlight(g);
    g.restore();

    // axes
    g.strokeStyle = STYLE.axis;
    g.lineWidth = 1;
    g.beginPath();
    g.moveTo(l + 0.5, t); g.lineTo(l + 0.5, t + ph + 0.5); g.lineTo(l + pw, t + ph + 0.5);
    g.stroke();
    g.font = STYLE.font;
    g.fillStyle = STYLE.ink2;
    g.textAlign = "center"; g.textBaseline = "top";
    let lastR = -Infinity;
    for (const v of xt.ticks) {
      const x = this.sx(this.tx(v)), s = xt.fmt(v);
      if (!s) continue;
      const w = g.measureText(s).width;
      if (x - w / 2 < lastR + 6) continue;   // avoid overlapping labels
      g.fillText(s, x, t + ph + 6);
      lastR = x + w / 2;
    }
    g.textAlign = "right"; g.textBaseline = "middle";
    for (const v of yt.ticks) g.fillText(yt.fmt(v), l - 7, this.sy(this.ty(v)));
    g.textAlign = "center"; g.textBaseline = "bottom";
    if (this.o.xLabel) g.fillText(this.o.xLabel, l + pw / 2, this.H - 4);
    if (this.o.yLabel) {
      g.save(); g.translate(14, t + ph / 2); g.rotate(-Math.PI / 2);
      g.textBaseline = "middle"; g.fillText(this.o.yLabel, 0, 0); g.restore();
    }
  }

  _drawLine(g, L) {
    g.strokeStyle = L.color;
    g.lineWidth = L.width || 2;
    g.globalAlpha = L.alpha ?? 1;
    g.setLineDash(L.dash || []);
    g.lineJoin = "round";
    g.beginPath();
    let pen = false;
    for (let i = 0; i < L.x.length; i++) {
      const x = this.sx(this.tx(L.x[i])), y = this.sy(this.ty(L.y[i]));
      if (!isFinite(x) || !isFinite(y)) { pen = false; continue; }
      if (pen) g.lineTo(x, y); else { g.moveTo(x, y); pen = true; }
    }
    g.stroke();
    g.setLineDash([]);
    g.globalAlpha = 1;
    if (L.pointMarkers) {
      const ms = L.markerSize || 8;
      for (let i = 0; i < L.x.length; i++) {
        const x = this.sx(this.tx(L.x[i])), y = this.sy(this.ty(L.y[i]));
        if (!isFinite(x) || !isFinite(y)) continue;
        if (L.squares && L.squares[i]) { drawSquare(g, x, y, ms, L.color, L.crosses && L.crosses[i]); continue; }
        if (L.crosses && L.crosses[i]) { drawCross(g, x, y, ms, L.color); continue; }
        g.beginPath(); g.arc(x, y, ms / 2 + 1.5, 0, 7); g.fillStyle = STYLE.surface; g.fill();
        g.beginPath(); g.arc(x, y, ms / 2, 0, 7); g.fillStyle = L.color; g.fill();
      }
    }
  }

  _drawPoints(g, L) {
    const size = L.size || 4, alpha = L.alpha ?? 0.55;
    const sprites = {};
    const { l, t } = this.margin, pw = this.pw, ph = this.ph;
    for (let i = 0; i < L.x.length; i++) {
      const x = this.sx(this.tx(L.x[i])), y = this.sy(this.ty(L.y[i]));
      if (!(x >= l - 5 && x <= l + pw + 5 && y >= t - 5 && y <= t + ph + 5)) continue;
      const mk = L.markers ? L.markers[i] : L.marker || "o";
      const sp = sprites[mk] || (sprites[mk] = sprite(L.color, mk, size, alpha));
      g.drawImage(sp, x - sp._off, y - sp._off, sp.width / this.dpr, sp.height / this.dpr);
    }
  }

  _drawHighlight(g) {
    const { L, i } = this._hi;
    const x = this.sx(this.tx(L.x[i])), y = this.sy(this.ty(L.y[i]));
    g.beginPath(); g.arc(x, y, 5.5, 0, 7);
    g.fillStyle = L.color; g.fill();
    g.lineWidth = 2; g.strokeStyle = STYLE.surface; g.stroke();
  }

  _nearest(px, py) {
    let best = null, bd = 12 * 12;
    for (const L of this.layers) {
      if (!L.hover) continue;
      for (let i = 0; i < L.x.length; i++) {
        const dx = this.sx(this.tx(L.x[i])) - px;
        if (dx > 12 || dx < -12) continue;
        const dy = this.sy(this.ty(L.y[i])) - py;
        const d = dx * dx + dy * dy;
        if (d < bd) { bd = d; best = { L, i }; }
      }
    }
    return best;
  }

  _zoom(cx, cy, fx, fy) {
    const v = this.view;
    const ux = this.ux(cx), uy = this.uy(cy);
    this.view = {
      x0: ux - (ux - v.x0) * fx, x1: ux + (v.x1 - ux) * fx,
      y0: uy - (uy - v.y0) * fy, y1: uy + (v.y1 - uy) * fy,
    };
    this.draw();
  }

  _bind() {
    const c = this.canvas;
    const pos = (e) => { const r = c.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    c.addEventListener("wheel", (e) => {
      e.preventDefault();
      const [x, y] = pos(e);
      const f = Math.exp(Math.sign(e.deltaY) * Math.min(Math.abs(e.deltaY), 120) * 0.0018);
      const inX = x < this.margin.l ? false : true;       // over y-axis: zoom y only
      const inY = y > this.margin.t + this.ph ? false : true; // over x-axis: zoom x only
      this._zoom(x, y, e.altKey || !inX ? 1 : f, e.shiftKey || !inY ? 1 : f);
    }, { passive: false });

    let drag = null;
    c.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const [x, y] = pos(e);
      c.setPointerCapture(e.pointerId);
      drag = { x, y, view: { ...this.view }, box: e.shiftKey };
      this._hideTip();
    });
    c.addEventListener("pointermove", (e) => {
      const [x, y] = pos(e);
      if (drag) {
        if (drag.box) {
          Object.assign(this.box.style, {
            display: "block", left: Math.min(x, drag.x) + "px", top: Math.min(y, drag.y) + "px",
            width: Math.abs(x - drag.x) + "px", height: Math.abs(y - drag.y) + "px",
          });
        } else {
          const v = drag.view;
          const dx = (x - drag.x) / this.pw * (v.x1 - v.x0);
          const dy = (y - drag.y) / this.ph * (v.y1 - v.y0);
          this.view = { x0: v.x0 - dx, x1: v.x1 - dx, y0: v.y0 + dy, y1: v.y1 + dy };
          this.draw();
        }
        return;
      }
      this._hover(x, y);
    });
    const end = (e) => {
      if (!drag) return;
      const [x, y] = pos(e);
      if (drag.box) {
        this.box.style.display = "none";
        if (Math.abs(x - drag.x) > 6 && Math.abs(y - drag.y) > 6) {
          const a = [this.ux(drag.x), this.ux(x)].sort((p, q) => p - q);
          const b = [this.uy(drag.y), this.uy(y)].sort((p, q) => p - q);
          this.view = { x0: a[0], x1: a[1], y0: b[0], y1: b[1] };
          this.draw();
        }
      }
      drag = null;
    };
    c.addEventListener("pointerup", end);
    c.addEventListener("pointercancel", end);
    c.addEventListener("dblclick", () => this.resetView());
    c.addEventListener("pointerleave", () => this._hideTip());
  }

  _hover(x, y) {
    const n = this._nearest(x, y);
    const same = n && this._hi && n.L === this._hi.L && n.i === this._hi.i;
    if (same) return;
    this._hi = n;
    this.draw();
    if (!n) { this.tip.style.display = "none"; return; }
    this.tip.innerHTML = n.L.hover(n.i);
    this.tip.style.display = "block";
    const px = this.sx(this.tx(n.L.x[n.i])), py = this.sy(this.ty(n.L.y[n.i]));
    const tw = this.tip.offsetWidth, th = this.tip.offsetHeight;
    let left = px + 14, top = py - th - 10;
    if (left + tw > this.W - 4) left = px - tw - 14;
    if (top < 2) top = py + 14;
    this.tip.style.left = left + "px";
    this.tip.style.top = top + "px";
  }

  _hideTip() {
    this.tip.style.display = "none";
    if (this._hi) { this._hi = null; this.draw(); }
  }
}

window.Plot = Plot;
window.fmtNum = fmtNum;

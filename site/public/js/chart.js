// Small canvas charts for the agent page, no dependencies.
//   EchoChart.candles(el): price candles with the agent's fills as markers, entry/liq lines, crosshair
//   EchoChart.line(el):    equity curve with a filled area, baseline and crosshair
// Both: chart.set({...}) to redraw; they resize with their container.
(function () {
  const css = (k) => getComputedStyle(document.documentElement).getPropertyValue(k).trim();
  const C = () => ({
    bg: css("--bg") || "#0b0c0b", line: css("--line") || "#262a27", line2: css("--line2") || "#3a3f3b",
    text: css("--text") || "#ece7da", muted: css("--muted") || "#a3a79f", dim: css("--dim") || "#5d625c",
    acc: css("--accent") || "#8ff0d4", rose: css("--rose") || "#e8a3a0",
  });
  const FONT = "11px 'IBM Plex Mono', ui-monospace, monospace";
  const PAD = { l: 8, r: 70, t: 14, b: 24 };

  function fmtPx(v) {
    const a = Math.abs(v);
    const dp = a >= 1000 ? 0 : a >= 100 ? 1 : a >= 1 ? 3 : a >= 0.01 ? 5 : 7;
    return v.toLocaleString(undefined, { minimumFractionDigits: dp, maximumFractionDigits: dp });
  }
  function fmtUsd(v) {
    return (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }
  function fmtVol(v) {
    const a = Math.abs(v);
    return a >= 1e9 ? (v / 1e9).toFixed(2) + "B" : a >= 1e6 ? (v / 1e6).toFixed(2) + "M" : a >= 1e3 ? (v / 1e3).toFixed(1) + "K" : v.toFixed(a >= 10 ? 0 : 2);
  }
  function fmtTime(ms, span) {
    const d = new Date(ms);
    if (span < 2 * 86400e3) return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
    if (span < 120 * 86400e3) return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
    return d.toLocaleDateString(undefined, { month: "short", year: "2-digit" });
  }
  function fmtFull(ms) {
    return new Date(ms).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }
  function niceTicks(lo, hi, n) {
    const span = hi - lo || Math.abs(hi) || 1;
    const step0 = span / n;
    const mag = Math.pow(10, Math.floor(Math.log10(step0)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= step0) || step0;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(v);
    return out;
  }

  class Base {
    constructor(el) {
      this.el = el;
      this.cv = document.createElement("canvas");
      this.cv.style.cssText = "display:block;width:100%;height:100%;cursor:crosshair";
      el.appendChild(this.cv);
      this.data = null;
      this.hover = null;
      this.cv.addEventListener("mousemove", (e) => { const r = this.cv.getBoundingClientRect(); this.hover = { x: e.clientX - r.left, y: e.clientY - r.top }; this.draw(); });
      this.cv.addEventListener("mouseleave", () => { this.hover = null; this.draw(); });
      this.cv.addEventListener("touchmove", (e) => { const r = this.cv.getBoundingClientRect(), t = e.touches[0]; this.hover = { x: t.clientX - r.left, y: t.clientY - r.top }; this.draw(); }, { passive: true });
      this.cv.addEventListener("touchend", () => { this.hover = null; this.draw(); });
      if (window.ResizeObserver) new ResizeObserver(() => this.draw()).observe(el);
      else window.addEventListener("resize", () => this.draw());
    }
    set(data) { this.data = data; this.draw(); }
    ctx() {
      const dpr = window.devicePixelRatio || 1;
      const w = this.el.clientWidth, h = this.el.clientHeight;
      if (this.cv.width !== Math.round(w * dpr) || this.cv.height !== Math.round(h * dpr)) {
        this.cv.width = Math.round(w * dpr); this.cv.height = Math.round(h * dpr);
      }
      const g = this.cv.getContext("2d");
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, h);
      g.font = FONT;
      g.textBaseline = "middle";
      return { g, w, h, c: C() };
    }
    empty(g, w, h, c, text) {
      g.fillStyle = c.dim; g.textAlign = "center";
      g.fillText(text, w / 2, h / 2);
    }
    grid(g, w, h, c, ticks, y, fmt) {
      g.textAlign = "left";
      ticks.forEach((v) => {
        const yy = Math.round(y(v)) + 0.5;
        if (yy < PAD.t - 2 || yy > h - PAD.b + 2) return;
        g.strokeStyle = c.line; g.lineWidth = 1; g.setLineDash([]);
        g.beginPath(); g.moveTo(PAD.l, yy); g.lineTo(w - PAD.r, yy); g.stroke();
        g.fillStyle = c.dim; g.fillText(fmt(v), w - PAD.r + 8, yy);
      });
    }
    timeAxis(g, w, h, c, t0, t1, x) {
      const span = t1 - t0;
      const n = Math.max(2, Math.floor((w - PAD.l - PAD.r) / 110));
      g.fillStyle = c.dim; g.textAlign = "center";
      for (let i = 0; i <= n; i++) {
        const t = t0 + (span * i) / n;
        const xx = x(t);
        if (xx < PAD.l + 20 || xx > w - PAD.r - 20) continue;
        g.fillText(fmtTime(t, span), xx, h - PAD.b / 2 + 2);
      }
    }
    tag(g, w, y, text, fg, bg) {
      const tw = g.measureText(text).width + 10;
      g.fillStyle = bg; g.fillRect(w - PAD.r + 2, y - 9, tw, 18);
      g.fillStyle = fg; g.textAlign = "left"; g.fillText(text, w - PAD.r + 7, y);
    }
    tip(g, w, lines, c, top) {
      g.textAlign = "left";
      const lh = 16, pad = 8;
      const tw = Math.max(...lines.map((l) => g.measureText(l.text).width)) + pad * 2;
      const x = PAD.l + 6, y = top != null ? top : PAD.t;
      g.fillStyle = "rgba(11,12,11,.88)"; g.fillRect(x, y, tw, lines.length * lh + pad);
      g.strokeStyle = c.line2; g.strokeRect(x + 0.5, y + 0.5, tw - 1, lines.length * lh + pad - 1);
      lines.forEach((l, i) => { g.fillStyle = l.color || c.text; g.fillText(l.text, x + pad, y + pad / 2 + lh / 2 + i * lh + 1); });
    }
  }

  // ------------------------------------------------------------ candles + fills
  class Candles extends Base {
    // data: { candles:[{t,o,h,l,c}], intervalMs, markers:[{t,px,buy,sz,usd,dir}], lines:[{px,label,color}], coin }
    draw() {
      const { g, w, h, c } = this.ctx();
      const d = this.data;
      if (!d || !d.candles || !d.candles.length) return this.empty(g, w, h, c, d && d.loading ? "loading…" : "no price data");
      const cs = d.candles;
      const iv = d.intervalMs || (cs.length > 1 ? cs[1].t - cs[0].t : 60e3);
      const t0 = cs[0].t, t1 = cs[cs.length - 1].t + iv;
      const markers = (d.markers || []).filter((m) => m.t >= t0 && m.t < t1);
      let lo = Math.min(...cs.map((k) => k.l)), hi = Math.max(...cs.map((k) => k.h));
      markers.forEach((m) => { lo = Math.min(lo, m.px); hi = Math.max(hi, m.px); });
      const visLines = (d.lines || []).filter((l) => l.px > 0 && l.px > lo - (hi - lo) * 0.6 && l.px < hi + (hi - lo) * 0.6);
      visLines.forEach((l) => { lo = Math.min(lo, l.px); hi = Math.max(hi, l.px); });
      const m = (hi - lo) * 0.08 || hi * 0.01 || 1;
      lo -= m; hi += m;
      // layout: OHLC readout on top, price, then a volume pane (like an exchange chart)
      const PT = 34;
      const hasVol = cs.some((k) => k.v > 0);
      const volH = hasVol ? Math.round((h - PT - PAD.b) * 0.18) : 0;
      const volTop = h - PAD.b - volH;
      const pw = w - PAD.l - PAD.r, ph = h - PT - PAD.b - (volH ? volH + 10 : 0);
      const x = (t) => PAD.l + ((t - t0) / (t1 - t0)) * pw;
      const y = (v) => PT + (1 - (v - lo) / (hi - lo)) * ph;
      this.grid(g, w, h, c, niceTicks(lo, hi, Math.max(3, Math.floor(ph / 48))), y, fmtPx);
      this.timeAxis(g, w, h, c, t0, t1, x);

      if (volH) {
        const vmax = Math.max(...cs.map((k) => k.v || 0)) || 1;
        const vbw = Math.max(1, (pw / cs.length) * 0.62);
        g.strokeStyle = c.line; g.setLineDash([]); g.lineWidth = 1;
        g.beginPath(); g.moveTo(PAD.l, volTop - 5.5); g.lineTo(w - PAD.r, volTop - 5.5); g.stroke();
        cs.forEach((k) => {
          const vh = Math.max(1, ((k.v || 0) / vmax) * (volH - 4));
          g.fillStyle = k.c >= k.o ? c.acc : c.rose; g.globalAlpha = 0.32;
          g.fillRect(x(k.t + iv / 2) - vbw / 2, h - PAD.b - vh, vbw, vh);
        });
        g.globalAlpha = 1;
        const lv = cs[cs.length - 1].v || 0;
        g.fillStyle = c.dim; g.textAlign = "left";
        g.fillText("VOL", PAD.l + 4, volTop + 6);
        g.fillText(fmtVol(lv), w - PAD.r + 8, h - PAD.b - Math.max(1, (lv / vmax) * (volH - 4)));
      }

      const bw = Math.max(1, (pw / cs.length) * 0.62);
      cs.forEach((k) => {
        const up = k.c >= k.o;
        const cx = x(k.t + iv / 2);
        g.strokeStyle = up ? c.acc : c.rose; g.fillStyle = up ? c.acc : c.rose; g.lineWidth = 1;
        g.globalAlpha = 0.9;
        g.beginPath(); g.moveTo(Math.round(cx) + 0.5, y(k.h)); g.lineTo(Math.round(cx) + 0.5, y(k.l)); g.stroke();
        const yo = y(k.o), yc = y(k.c);
        const top = Math.min(yo, yc), bh = Math.max(1, Math.abs(yo - yc));
        if (bw >= 3 && !up) g.fillRect(cx - bw / 2, top, bw, bh);
        else if (bw >= 3) { g.fillStyle = c.bg; g.fillRect(cx - bw / 2, top, bw, bh); g.strokeRect(Math.round(cx - bw / 2) + 0.5, Math.round(top) + 0.5, Math.round(bw) - 1, Math.max(1, Math.round(bh) - 1)); }
        else g.fillRect(cx - bw / 2, top, bw, bh);
        g.globalAlpha = 1;
      });

      visLines.forEach((l) => {
        const yy = Math.round(y(l.px)) + 0.5;
        g.strokeStyle = l.color === "rose" ? c.rose : l.color === "muted" ? c.muted : c.acc;
        g.setLineDash([4, 4]); g.lineWidth = 1;
        g.beginPath(); g.moveTo(PAD.l, yy); g.lineTo(w - PAD.r, yy); g.stroke(); g.setLineDash([]);
        const lc = g.strokeStyle;
        g.fillStyle = "rgba(11,12,11,.82)"; g.fillRect(PAD.l + 2, yy - 17, g.measureText(l.label).width + 8, 16);
        g.fillStyle = lc; g.textAlign = "left";
        g.fillText(l.label, PAD.l + 6, yy - 8);
      });

      const last = cs[cs.length - 1];
      const lastCol = last.c >= last.o ? c.acc : c.rose;
      g.strokeStyle = lastCol; g.globalAlpha = 0.55; g.setLineDash([1, 3]); g.lineWidth = 1;
      g.beginPath(); g.moveTo(PAD.l, Math.round(y(last.c)) + 0.5); g.lineTo(w - PAD.r, Math.round(y(last.c)) + 0.5); g.stroke();
      g.setLineDash([]); g.globalAlpha = 1;
      this.tag(g, w, y(last.c), fmtPx(last.c), c.bg, lastCol);

      // the agent's own fills
      markers.forEach((mk) => {
        const mx = x(mk.t), my = y(mk.px);
        const s = 6;
        g.fillStyle = mk.buy ? c.acc : c.rose; g.strokeStyle = c.bg; g.lineWidth = 1.5;
        g.beginPath();
        if (mk.buy) { g.moveTo(mx, my - s); g.lineTo(mx - s, my + s * 0.8); g.lineTo(mx + s, my + s * 0.8); }
        else { g.moveTo(mx, my + s); g.lineTo(mx - s, my - s * 0.8); g.lineTo(mx + s, my - s * 0.8); }
        g.closePath(); g.stroke(); g.fill();
        // a trade from the last 2 minutes gets a ring and a label, so a fresh echo is easy to spot
        const age = Date.now() - mk.t;
        if (age >= 0 && age < 120e3) {
          const col = mk.buy ? c.acc : c.rose;
          const pulse = 11 + 3 * Math.abs(Math.sin(Date.now() / 260));
          g.strokeStyle = col; g.lineWidth = 1.5;
          g.beginPath(); g.arc(mx, my, pulse, 0, Math.PI * 2); g.stroke(); g.lineWidth = 1;
          const label = `${(mk.dir || (mk.buy ? "Buy" : "Sell")).toUpperCase()} ${fmtUsd(mk.usd)} @ ${fmtPx(mk.px)}`;
          const tw = g.measureText(label).width + 12;
          const lx = Math.max(PAD.l + 2, mx - tw - 18), ly = mk.buy ? my + 26 : my - 26;
          g.fillStyle = col; g.fillRect(lx, ly - 10, tw, 20);
          g.fillStyle = c.bg; g.textAlign = "left"; g.fillText(label, lx + 6, ly + 1);
          g.strokeStyle = col; g.beginPath(); g.moveTo(lx + tw, ly); g.lineTo(mx - 8, my); g.stroke();
        }
      });

      if (this.hover && this.hover.x > PAD.l && this.hover.x < w - PAD.r) {
        const hx = this.hover.x;
        const i = Math.max(0, Math.min(cs.length - 1, Math.floor(((hx - PAD.l) / pw) * cs.length)));
        const k = cs[i];
        const cx = Math.round(x(k.t + iv / 2)) + 0.5;
        g.strokeStyle = c.line2; g.setLineDash([2, 3]);
        g.beginPath(); g.moveTo(cx, PT); g.lineTo(cx, h - PAD.b); g.stroke();
        if (this.hover.y > PT && this.hover.y < PT + ph) {
          const hy = Math.round(this.hover.y) + 0.5;
          g.beginPath(); g.moveTo(PAD.l, hy); g.lineTo(w - PAD.r, hy); g.stroke();
          g.setLineDash([]);
          this.tag(g, w, hy, fmtPx(lo + (1 - (this.hover.y - PT) / ph) * (hi - lo)), c.text, c.line2);
        }
        g.setLineDash([]);
        const lines = [{ text: fmtFull(k.t), color: c.muted }];
        markers.filter((mk) => mk.t >= k.t && mk.t < k.t + iv).slice(0, 4).forEach((mk) =>
          lines.push({ text: `${mk.dir || (mk.buy ? "Buy" : "Sell")} ${mk.sz} @ ${fmtPx(mk.px)} · ${fmtUsd(mk.usd)}`, color: mk.buy ? c.acc : c.rose }));
        this.tip(g, w, lines, c, PT + 2);
        this.readout(g, d, k, c);
      } else this.readout(g, d, cs[cs.length - 1], c);
    }
    // the OHLC line across the top: "ZEC · 15m · Hyperliquid  O … H … L … C … +1.2 (+0.4%)"
    readout(g, d, k, c) {
      const chg = k.c - k.o, pct = (chg / k.o) * 100, col = chg >= 0 ? c.acc : c.rose;
      let xx = PAD.l + 6;
      const put = (t, color) => { g.fillStyle = color; g.textAlign = "left"; g.fillText(t, xx, 16); xx += g.measureText(t).width; };
      put(`${d.coin || ""}${d.ivLabel ? " · " + d.ivLabel : ""} · Hyperliquid`, c.text);
      put("   ", c.dim);
      [["O", k.o], ["H", k.h], ["L", k.l], ["C", k.c]].forEach(([l, v]) => { put(l, c.dim); put(fmtPx(v) + "  ", col); });
      const ak = Math.abs(k.c), dp = ak >= 1000 ? 0 : ak >= 100 ? 1 : ak >= 1 ? 3 : ak >= 0.01 ? 5 : 7;
      put(`${chg >= 0 ? "+" : "−"}${Math.abs(chg).toFixed(dp)} (${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%)`, col);
    }
  }

  // ------------------------------------------------------------ equity curve
  class Line extends Base {
    // data: { points:[[t, v]], label, baseline? }
    draw() {
      const { g, w, h, c } = this.ctx();
      const d = this.data;
      const pts = d && d.points ? d.points.filter((p) => isFinite(p[1])) : [];
      if (pts.length < 2) return this.empty(g, w, h, c, d && d.loading ? "loading…" : (d && d.emptyText) || "not enough history yet");
      const t0 = pts[0][0], t1 = pts[pts.length - 1][0];
      let lo = Math.min(...pts.map((p) => p[1])), hi = Math.max(...pts.map((p) => p[1]));
      const base = d.baseline != null ? d.baseline : pts[0][1];
      lo = Math.min(lo, base); hi = Math.max(hi, base);
      const m = (hi - lo) * 0.1 || Math.max(1, Math.abs(hi) * 0.02);
      lo -= m; hi += m;
      const pw = w - PAD.l - PAD.r, ph = h - PAD.t - PAD.b;
      const x = (t) => PAD.l + ((t - t0) / ((t1 - t0) || 1)) * pw;
      const y = (v) => PAD.t + (1 - (v - lo) / (hi - lo)) * ph;
      this.grid(g, w, h, c, niceTicks(lo, hi, Math.max(3, Math.floor(ph / 48))), y, (v) => fmtUsd(v).replace(/\.00$/, ""));
      this.timeAxis(g, w, h, c, t0, t1, x);
      const last = pts[pts.length - 1][1];
      const col = last >= base ? c.acc : c.rose;

      const yb = Math.round(y(base)) + 0.5;
      g.strokeStyle = c.dim; g.setLineDash([3, 4]);
      g.beginPath(); g.moveTo(PAD.l, yb); g.lineTo(w - PAD.r, yb); g.stroke(); g.setLineDash([]);

      const grad = g.createLinearGradient(0, PAD.t, 0, h - PAD.b);
      grad.addColorStop(0, col + "40"); grad.addColorStop(1, col + "00");
      g.beginPath();
      pts.forEach((p, i) => (i ? g.lineTo(x(p[0]), y(p[1])) : g.moveTo(x(p[0]), y(p[1]))));
      g.lineTo(x(t1), h - PAD.b); g.lineTo(x(t0), h - PAD.b); g.closePath();
      g.fillStyle = grad; g.fill();
      g.beginPath();
      pts.forEach((p, i) => (i ? g.lineTo(x(p[0]), y(p[1])) : g.moveTo(x(p[0]), y(p[1]))));
      g.strokeStyle = col; g.lineWidth = 1.6; g.stroke(); g.lineWidth = 1;
      const lx = x(t1), ly = y(last);
      g.fillStyle = col; g.beginPath(); g.arc(lx, ly, 3, 0, Math.PI * 2); g.fill();
      this.tag(g, w, ly, fmtUsd(last), c.bg, col);

      if (this.hover && this.hover.x > PAD.l && this.hover.x < w - PAD.r) {
        const tt = t0 + ((this.hover.x - PAD.l) / pw) * (t1 - t0);
        let best = pts[0];
        for (const p of pts) if (Math.abs(p[0] - tt) < Math.abs(best[0] - tt)) best = p;
        const hx = Math.round(x(best[0])) + 0.5, hy = y(best[1]);
        g.strokeStyle = c.line2; g.setLineDash([2, 3]);
        g.beginPath(); g.moveTo(hx, PAD.t); g.lineTo(hx, h - PAD.b); g.stroke(); g.setLineDash([]);
        g.fillStyle = c.text; g.beginPath(); g.arc(hx, hy, 3.5, 0, Math.PI * 2); g.fill();
        const diff = best[1] - base;
        this.tip(g, w, [
          { text: fmtFull(best[0]), color: c.muted },
          { text: `${d.label || "value"} ${fmtUsd(best[1])}`, color: c.text },
          { text: `${diff >= 0 ? "+" : "−"}${fmtUsd(Math.abs(diff))} vs start`, color: diff >= 0 ? c.acc : c.rose },
        ], c);
      }
    }
  }

  window.EchoChart = { candles: (el) => new Candles(el), line: (el) => new Line(el), fmtPx, fmtUsd };
})();

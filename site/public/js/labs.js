// Trading labs: the record of every test, simulation and trading experiment run with Echo agents.
// Records live in /data/labs.json (newest last); this draws them newest first, each with a pixel chart,
// its headline numbers and a full breakdown (question, method, results, decision, caveats).
(function () {
  const root = document.getElementById("labLog");
  if (!root) return;
  const css = getComputedStyle(document.documentElement);
  const COL = (k) => css.getPropertyValue("--" + k).trim() || "#888";
  const esc = (s) => Echo.esc(s);
  const fmtDate = (d) => new Date(d + "T12:00:00Z").toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });

  // ------------------------------------------------------------ pixel charts (same blocks as the censor art)
  function grid(cv, block) {
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = cv.clientWidth, h = cv.clientHeight;
    cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const cols = Math.max(8, Math.floor(w / block)), rows = Math.max(4, Math.floor(h / block));
    const put = (c, r, color, a = 1) => {
      if (c < 0 || r < 0 || c >= cols || r >= rows) return;
      ctx.globalAlpha = a; ctx.fillStyle = color;
      ctx.fillRect(c * block, r * block, block - 1, block - 1);
      ctx.globalAlpha = 1;
    };
    // faint checker, like the classified previews
    for (let c = 0; c < cols; c++) for (let r = 0; r < rows; r++) if ((c + r) % 2 === 0) put(c, r, COL("line"), 0.45);
    return { ctx, cols, rows, put, w, h };
  }

  const draw = {
    meter(cv, v) {
      const g = grid(cv, 10);
      const per = Math.floor(g.rows / v.rows.length);
      v.rows.forEach((row, i) => {
        const r0 = i * per + Math.floor((per - 2) / 2);
        const n = Math.round((row.pct / 100) * g.cols);
        for (let c = 0; c < g.cols; c++) for (let r = r0; r < r0 + 2; r++) {
          g.put(c, r, c < n ? COL(row.color) : COL("line2"), c < n ? 1 : 0.5);
        }
      });
    },
    strip(cv, v) {
      const g = grid(cv, Math.max(9, Math.floor(cv.clientWidth / 36)));   // ~36 columns: one per 1/6 second
      const bins = g.cols, stack = {};
      const med = [...v.values].sort((a, b) => a - b)[Math.floor((v.values.length - 1) / 2)];
      v.values.forEach((x) => {
        const c = Math.min(bins - 1, Math.floor((x / v.max) * bins));
        stack[c] = (stack[c] || 0) + 1;
        g.put(c, g.rows - 1 - stack[c], COL("accent"));
      });
      const mc = Math.min(bins - 1, Math.floor((med / v.max) * bins));
      for (let r = 0; r < g.rows - 1; r++) if (r % 2 === 0) g.put(mc, r, COL("text"), 0.35);
      for (let c = 0; c < bins; c++) g.put(c, g.rows - 1, COL("line2"), 0.8);
      // second ticks
      for (let s = 0; s <= v.max; s++) { const c = Math.min(bins - 1, Math.floor((s / v.max) * bins)); g.put(c, g.rows - 1, COL("muted"), 0.9); }
    },
    lines(cv, v) {
      const g = grid(cv, 8);
      const pts = v.points, n = pts.length;
      const all = pts.flat(), lo = Math.min(...all), hi = Math.max(...all);
      const rowOf = (y) => Math.round((1 - (y - lo) / (hi - lo || 1)) * (g.rows - 2)) + 1;
      // zero line
      if (lo < 0 && hi > 0) for (let c = 0; c < g.cols; c++) if (c % 2 === 0) g.put(c, rowOf(0), COL("line2"), 0.9);
      v.series.forEach((s, k) => {
        let prev = null;
        for (let c = 0; c < g.cols; c++) {
          const i = Math.round((c / (g.cols - 1)) * (n - 1));
          const r = rowOf(pts[i][k]);
          if (prev != null) for (let rr = Math.min(prev, r); rr <= Math.max(prev, r); rr++) g.put(c, rr, COL(s.color), k ? 0.95 : 1);
          else g.put(c, r, COL(s.color));
          prev = r;
        }
      });
    },
  };

  function legend(v) {
    if (v.type === "lines") return v.series.map((s) => `<span><i style="background:var(--${s.color})"></i>${esc(s.label)}</span>`).join("");
    if (v.type === "meter") return v.rows.map((r) => `<span><i style="background:var(--${r.color})"></i>${esc(r.label)} · ${r.pct}%</span>`).join("");
    if (v.type === "strip") return `<span><i style="background:var(--accent)"></i>ONE COPY</span><span>0 → ${v.max}${esc(v.unit)}</span>`;
    return "";
  }

  function card(e, i) {
    const b = e.breakdown || {};
    const list = (xs) => `<ul>${(xs || []).map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
    return `
      <article class="labexp" id="exp-${esc(e.id)}">
        <header>
          <span class="k">EXPERIMENT ${esc(e.id)}</span>
          <span class="kind">${esc(e.kind)}</span>
          <span class="date">${esc(fmtDate(e.date))}</span>
          ${i === 0 ? '<span class="latest">LATEST</span>' : ""}
        </header>
        <h2 class="serif">${esc(e.title)}</h2>
        <p class="verdict">${esc(e.verdict)}</p>
        <div class="labviz">
          <canvas data-i="${i}" role="img" aria-label="${esc(e.visual.caption || e.title)}"></canvas>
          <div class="leg">${legend(e.visual)}</div>
          ${e.visual.caption ? `<div class="cap">${esc(e.visual.caption)}</div>` : ""}
        </div>
        <div class="labstats">${(e.stats || []).map((s) => `<div><span class="v">${esc(s.v)}</span><span class="s">${esc(s.k)}</span></div>`).join("")}</div>
        <details${i === 0 ? " open" : ""}>
          <summary>The breakdown</summary>
          <div class="labbreak">
            <div><span class="k">THE QUESTION</span><p>${esc(b.question)}</p></div>
            <div><span class="k">HOW WE RAN IT</span>${list(b.method)}</div>
            <div><span class="k">WHAT WE FOUND</span>${list(b.results)}</div>
            <div><span class="k">WHAT WE DID</span><p>${esc(b.decision)}</p></div>
            ${b.caveats ? `<div><span class="k">LIMITS</span><p class="muted">${esc(b.caveats)}</p></div>` : ""}
          </div>
        </details>
      </article>`;
  }

  fetch("/data/labs.json", { cache: "no-store" }).then((r) => r.json()).then((d) => {
    const exps = (d.experiments || []).slice().reverse();
    const count = document.getElementById("labCount");
    if (count) count.textContent = `${exps.length} RUN${exps.length === 1 ? "" : "S"} RECORDED`;
    root.innerHTML = exps.map(card).join("");
    const paint = () => root.querySelectorAll(".labviz canvas").forEach((cv) => {
      const v = exps[+cv.dataset.i].visual;
      if (draw[v.type]) draw[v.type](cv, v);
    });
    paint();
    let t;
    window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(paint, 120); });
    if (location.hash) { const el = document.querySelector(location.hash); if (el) el.scrollIntoView(); }
  }).catch(() => {
    root.innerHTML = '<p class="muted">The lab record couldn\'t load. Refresh to try again.</p>';
  });
})();

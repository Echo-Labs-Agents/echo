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

  // ------------------------------------------------------------ paper experiments running now (keeper /paper)
  const PAL = ["#8ff0d4", "#e8a3a0", "#f0d48f", "#c9dcff"];
  function ago(ms) {
    const s = Math.max(0, (Date.now() - ms) / 1000);
    return s < 3600 ? Math.round(s / 60) + "m" : s < 172800 ? Math.round(s / 3600) + "h" : Math.round(s / 86400) + "d";
  }
  function drawCurves(cv, e, pal = PAL) {
    const g = grid(cv, 8);
    const series = e.variants.map((v) => v.curve.map((p) => p[1]));
    const all = series.flat().concat([e.startUsd]);
    let lo = Math.min(...all), hi = Math.max(...all);
    if (hi - lo < e.startUsd * 0.01) { lo = e.startUsd * 0.995; hi = e.startUsd * 1.005; }   // flat so far: don't blow up noise
    const rowOf = (y) => Math.round((1 - (y - lo) / (hi - lo)) * (g.rows - 2)) + 1;
    for (let c = 0; c < g.cols; c++) if (c % 2 === 0) g.put(c, rowOf(e.startUsd), COL("line2"), 0.9);
    const t0 = e.startedMs, t1 = Math.max(Date.now(), t0 + 1);
    e.variants.forEach((v, k) => {
      let prev = null;
      v.curve.forEach((p, i) => {
        const c = Math.round(((p[0] * 1000 - t0) / (t1 - t0)) * (g.cols - 1));
        const r = rowOf(p[1]);
        const pc = prev ? prev[0] : c;
        for (let cc = pc; cc <= c; cc++) {
          const rr = prev ? Math.round(prev[1] + ((r - prev[1]) * (cc - pc)) / Math.max(1, c - pc)) : r;
          g.put(cc, rr, pal[k % pal.length]);
        }
        prev = [c, r];
      });
    });
  }
  function paperCard(e, i) {
    const pct = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + x.toFixed(2) + "%");
    const rows = e.variants.map((v, k) => `<tr>
        <td><i style="background:${PAL[k % PAL.length]}"></i>${esc(v.name)}</td>
        <td class="${v.returnPct > 0 ? "up" : v.returnPct < 0 ? "down" : ""}">${pct(v.returnPct)}</td>
        <td>${pct(v.maxDrawdownPct)}</td><td>${v.trades}</td><td>${v.winRate == null ? "—" : v.winRate + "%"}</td>
        <td>$${v.equity.toFixed(2)}</td></tr>`).join("");
    return `<article class="labexp paper">
        <header><span class="k">PAPER</span><span class="kind">LIVE PRICES</span><span class="date">started ${ago(e.startedMs)} ago</span>
          <span class="date">testing: ${esc(e.setting)}</span></header>
        <h2 class="serif">${esc(e.title)}</h2>
        <p class="verdict">${esc(e.question)}</p>
        <div class="labviz"><canvas data-p="${i}" role="img" aria-label="Paper equity of each variant over time"></canvas>
          <div class="cap">EQUITY OF EACH $1,000 VARIANT SINCE THE START · DOTTED LINE = $1,000 · TRADERS ${e.leaders.map((l) => esc(Echo.short(l))).join(", ")}</div></div>
        <table class="labtable"><thead><tr><th>Variant</th><th>Return</th><th>Max drawdown</th><th>Trades</th><th>Win rate</th><th>Equity</th></tr></thead>
          <tbody>${rows}</tbody></table>
      </article>`;
  }
  // ------------------------------------------------------------ AI traders (keeper /paper/ai)
  const PAL6 = ["#8ff0d4", "#e8a3a0", "#f0d48f", "#c9dcff", "#d6b4f5", "#a3a79f"];
  const AI_IDS = ["macro", "sentiment", "contrarian", "momentum", "carry", "catalyst"];   // colour stays with the agent as rankings move
  const aiCol = (a, k) => { const i = AI_IDS.indexOf(a.id); return PAL6[i < 0 ? k % 6 : i]; };
  const usd = (n) => (n < 0 ? "−$" : "$") + Math.abs(n).toLocaleString(undefined, { maximumFractionDigits: 2, minimumFractionDigits: 2 });
  const px = (p) => (p == null ? "—" : p >= 1000 ? p.toLocaleString(undefined, { maximumFractionDigits: 0 }) : p >= 1 ? p.toFixed(2) : p.toPrecision(3));
  const sgn = (x) => (x > 0 ? "+" : "") + x.toFixed(2) + "%";
  function aiCard(a, k) {
    const pos = a.positions.length ? a.positions.map((p) => `<li><b class="${p.side === "long" ? "up" : "down"}">${p.side.toUpperCase()}</b> ${esc(p.coin)} ${usd(p.sizeUsd)}
        <span class="muted">· entry ${px(p.entry)} · stop ${px(p.stop)}${p.target ? " · target " + px(p.target) : ""} ·</span>
        <span class="${p.pnl >= 0 ? "up" : "down"}">${usd(p.pnl)}</span>${p.reason ? `<div class="why">${esc(p.reason)}</div>` : ""}</li>`).join("")
      : '<li class="muted">Flat right now.</li>';
    const recent = a.recent.length ? a.recent.slice(0, 4).map((t) => `<li>${esc(t.coin)} ${t.side}
        <span class="${t.pnl >= 0 ? "up" : "down"}">${usd(t.pnl)}</span> <span class="muted">· ${px(t.entry)} → ${px(t.exit)} · ${esc(t.exitWhy || "")}</span></li>`).join("")
      : '<li class="muted">No closed trades yet.</li>';
    const v = a.lastView;
    const next = Math.max(0, Math.round((a.nextMs - Date.now()) / 60000));
    return `<article class="aicard">
        <header><i style="background:${aiCol(a, k)}"></i><b>${esc(a.name)}</b><span class="kind">${esc(a.style.toUpperCase())}</span>
          <span class="eq ${a.returnPct >= 0 ? "up" : "down"}">${sgn(a.returnPct)}</span></header>
        <p class="muted brief">${esc(a.brief)}</p>
        ${v ? `<div class="read"><span class="k">LATEST READ · ${esc(ago(v.time))} AGO</span><p>${esc(v.view)}</p>${v.did && v.did.length ? `<p class="did">${v.did.map(esc).join(" · ")}</p>` : ""}</div>`
            : '<div class="read"><span class="k">FIRST CALL SOON</span></div>'}
        <div class="cols"><div><span class="k">OPEN</span><ul>${pos}</ul></div><div><span class="k">RECENT</span><ul>${recent}</ul></div></div>
        <div class="foot muted">${usd(a.equity)} equity · ${a.trades} trade${a.trades === 1 ? "" : "s"}${a.busted ? " · retired" : ` · next call in ${next}m`}</div>
      </article>`;
  }
  function renderAI(d) {
    const el = document.getElementById("labAI");
    if (!el) return;
    if (!d || !d.agents || !d.agents.length) { el.innerHTML = '<p class="muted">The AI traders aren\'t running yet.</p>'; return; }
    const e = { startedMs: d.startedMs, startUsd: d.startUsd, variants: d.agents.map((a) => ({ curve: a.curve })) };
    const rows = d.agents.map((a, k) => `<tr><td>${k + 1}</td><td><i style="background:${aiCol(a, k)}"></i>${esc(a.name)} <span class="muted">${esc(a.style)}</span></td>
        <td class="${a.returnPct > 0 ? "up" : a.returnPct < 0 ? "down" : ""}">${sgn(a.returnPct)}</td><td>${a.maxDrawdownPct.toFixed(2)}%</td>
        <td>${a.trades}</td><td>${a.winRate == null ? "—" : a.winRate + "%"}</td><td>${a.positions.length}</td><td>${usd(a.equity)}</td></tr>`).join("");
    el.innerHTML = `<div class="labviz"><canvas id="aiCurve" role="img" aria-label="Paper equity of the six AI traders"></canvas>
        <div class="leg">${d.agents.map((a, k) => `<span><i style="background:${aiCol(a, k)}"></i>${esc(a.name.toUpperCase())}</span>`).join("")}</div>
        <div class="cap">EQUITY OF EACH $${d.startUsd.toLocaleString()} AI TRADER SINCE ${new Date(d.startedMs).toLocaleDateString(undefined, { month: "short", day: "numeric" }).toUpperCase()} · DOTTED LINE = START</div></div>
      <table class="labtable"><thead><tr><th>#</th><th>Agent</th><th>Return</th><th>Max drawdown</th><th>Trades</th><th>Win rate</th><th>Open</th><th>Equity</th></tr></thead><tbody>${rows}</tbody></table>
      <div class="aigrid">${d.agents.map(aiCard).join("")}</div>`;
    drawCurves(document.getElementById("aiCurve"), e, d.agents.map(aiCol));
  }

  function loadPaper() {
    const base = (Echo.cfg.keeperUrl || "").replace(/\/$/, "");
    const wrap = document.getElementById("labPaper"), list = document.getElementById("labPaperList");
    if (!wrap) return;
    if (!base) { document.getElementById("labAI").innerHTML = '<p class="muted">Paper trading isn\'t connected yet.</p>'; return; }
    Promise.all([
      fetch(base + "/paper", { cache: "no-store" }).then((r) => r.json()).catch(() => []),
      fetch(base + "/paper/ai", { cache: "no-store" }).then((r) => r.json()).catch(() => null),
    ]).then(([exps, ai]) => {
      const live = (exps || []).filter((e) => !e.endedMs && e.variants && e.variants.length);
      if (live.length) {
        list.innerHTML = live.map(paperCard).join("");
        list.querySelectorAll("canvas[data-p]").forEach((cv) => drawCurves(cv, live[+cv.dataset.p]));
      }
      renderAI(ai);
    });
  }
  // tabs: the page (Paper trading | Lab record, kept in the URL hash) and the paper sub-tabs (AI traders | Copy settings)
  function showTab(group, name) {
    const tabs = [...document.querySelectorAll(`.labtabs[data-group="${group}"] [role=tab]`)];
    if (!tabs.some((t) => t.dataset.tab === name)) return false;
    tabs.forEach((t) => { t.setAttribute("aria-selected", t.dataset.tab === name ? "true" : "false"); t.tabIndex = t.dataset.tab === name ? 0 : -1; });
    document.querySelectorAll(`.labtab[data-group="${group}"]`).forEach((p) => (p.hidden = p.dataset.panel !== name));
    // canvases in a hidden panel have no size: redraw once shown (record charts and the censor art listen for resize)
    if (name === "paper" || group === "paper") loadPaper(); else window.dispatchEvent(new Event("resize"));
    return true;
  }
  document.querySelectorAll(".labtabs").forEach((list) => {
    const tabs = [...list.querySelectorAll("[role=tab]")];
    tabs.forEach((b, i) => {
      b.addEventListener("click", () => {
        showTab(list.dataset.group, b.dataset.tab);
        if (list.dataset.group === "page") history.replaceState(null, "", "#" + b.dataset.tab);
      });
      b.addEventListener("keydown", (ev) => {
        const d = ev.key === "ArrowRight" ? 1 : ev.key === "ArrowLeft" ? -1 : 0;
        if (!d) return;
        const n = tabs[(i + d + tabs.length) % tabs.length];
        n.focus(); n.click();
      });
    });
  });
  const fromHash = () => {
    const h = location.hash.slice(1);
    if (showTab("page", h || "paper")) return;
    const el = h && document.getElementById(h);   // a link to one experiment in the record
    showTab("page", el && el.closest("#panel-record") ? "record" : "paper");
  };
  window.addEventListener("hashchange", fromHash);
  fromHash();
  setInterval(() => { if (!document.getElementById("panel-paper").hidden) loadPaper(); }, 60000);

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
    const h = location.hash.slice(1), el = h && document.getElementById(h);
    if (el && root.contains(el)) { showTab("page", "record"); el.scrollIntoView(); }
  }).catch(() => {
    root.innerHTML = '<p class="muted">The lab record couldn\'t load. Refresh to try again.</p>';
  });
})();

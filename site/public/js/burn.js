// /burn: every $ECHO buyback + burn, live. An ASCII furnace in the middle, the agents watching it,
// and a full log underneath. Polls the keeper's /buybacks; a new burn drops into the fire and the
// agents react.
(function () {
  const $ = (id) => document.getElementById(id);
  const EXP = (Echo.cfg.explorer || "https://elysium.kinetiq.xyz").replace(/\/$/, "");
  const DEAD = "0x000000000000000000000000000000000000dEaD";
  const calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const num = (n, dp = 0) => Number(n || 0).toLocaleString(undefined, { maximumFractionDigits: dp, minimumFractionDigits: dp });
  const hype = (n) => Number(n || 0).toLocaleString(undefined, { maximumFractionDigits: n && n < 1 ? 4 : 2 });
  const ago = (ms) => {
    const m = Math.max(0, Math.round((Date.now() - ms) / 60000));
    return m < 1 ? "just now" : m < 60 ? m + "m ago" : m < 1440 ? Math.round(m / 60) + "h ago" : Math.round(m / 1440) + "d ago";
  };
  const when = (ms) => new Date(ms).toISOString().slice(5, 16).replace("T", " ") + " UTC";
  const hx = (h) => (h && !/^0x/i.test(h) ? "0x" + h : h);   // the keeper stores some hashes without 0x
  const tx = (h, label) => (h ? `<a href="${EXP}/tx/${Echo.esc(hx(h))}" target="_blank" rel="noopener">${Echo.esc(label || Echo.short(hx(h)))}</a>` : `<span class="muted">—</span>`);
  const addr = (a) => `<a href="${EXP}/address/${Echo.esc(a)}" target="_blank" rel="noopener">${Echo.esc(Echo.short(a))}</a>`;

  // ------------------------------------------------------------ the furnace (classic "doom fire", in ASCII)
  const fireEl = $("bnFire");
  const RAMP = " .,:;-~=+*#%@";
  const MAXH = 36;
  // heat bands -> colours, dim embers up to white-hot
  const BANDS = [[0, ""], [4, "f0"], [10, "f1"], [17, "f2"], [24, "f3"], [31, "f4"]];
  const band = (h) => { let c = ""; for (const [t, k] of BANDS) if (h >= t) c = k; return c; };
  let cols = 0, rows = 18, heat = [], boostUntil = 0;

  function size() {
    const probe = document.createElement("span");
    probe.textContent = "0".repeat(20);
    probe.style.visibility = "hidden";
    fireEl.appendChild(probe);
    const cw = probe.getBoundingClientRect().width / 20 || 7;
    probe.remove();
    const want = Math.max(30, Math.min(84, Math.floor(fireEl.clientWidth / cw)));
    rows = window.innerWidth < 640 ? 16 : 22;
    if (want !== cols) { cols = want; heat = new Array(cols * rows).fill(0); }
  }

  function seed() {
    const hot = Date.now() < boostUntil;
    const mid = cols / 2, span = cols * (hot ? 0.46 : 0.26);
    for (let x = 0; x < cols; x++) {
      const d = Math.abs(x - mid) / span;               // 0 at the centre
      let h = d >= 1 ? 0 : Math.round(MAXH * (1 - d * d) * (hot ? 0.9 + Math.random() * 0.1 : 0.6 + Math.random() * 0.4));
      heat[(rows - 1) * cols + x] = h;
    }
  }

  function step() {
    const hot = Date.now() < boostUntil;
    for (let y = 1; y < rows; y++) {
      for (let x = 0; x < cols; x++) {
        const src = y * cols + x;
        const r = (Math.random() * 3) | 0;
        const dst = src - cols - r + 1;               // drift with a little wind
        if (dst < 0 || dst >= heat.length) continue;
        heat[dst] = Math.max(0, heat[src] - (r & 1) - (Math.random() < (hot ? 0.12 : 0.3) ? 1 : 0));
      }
    }
  }

  function paint() {
    let out = "";
    for (let y = 0; y < rows - 1; y++) {               // the seed row stays hidden
      let run = "", cur = null;
      for (let x = 0; x < cols; x++) {
        const h = heat[y * cols + x];
        const k = band(h);
        const ch = RAMP[Math.min(RAMP.length - 1, Math.floor((h / MAXH) * (RAMP.length - 1)))];
        if (k !== cur) { if (run) out += cur ? `<span class="${cur}">${run}</span>` : run; run = ""; cur = k; }
        run += ch;
      }
      if (run) out += cur ? `<span class="${cur}">${run}</span>` : run;
      out += "\n";
    }
    fireEl.innerHTML = out;
  }

  function frame() { seed(); step(); paint(); }
  size();
  window.addEventListener("resize", () => { size(); });
  for (let i = 0; i < rows * 2; i++) { seed(); step(); }  // warm up so it doesn't start dark
  paint();
  setInterval(frame, calm ? 400 : 70);

  // ------------------------------------------------------------ the agents watching
  const watchersEl = $("bnWatchers");
  const captionEl = $("bnCaption");
  let watchers = [];          // [{id, name}]
  let hotUntil = 0;
  const LINES = ["gone forever", "into the fire", "bye supply", "burn it", "no way back", "supply down",
    "another one", "lfg", "warm in here", "dEaD eats", "toasty"];
  let said = {};              // agentId -> line, during a burn

  function renderWatchers() {
    const list = watchers.length ? watchers : [1, 2, 3, 4].map((i) => ({ id: i, name: "" }));
    // half on each side of the fire, in an arc: the top of each side sits furthest out, the bottom
    // closest to the flames
    const sides = [[], []];
    list.forEach((a, i) => sides[i % 2].push(a));
    const html = (arr, side) => arr.map((a, i) => {
      const out = Math.round(((arr.length - 1 - i) / Math.max(1, arr.length - 1)) * 34);
      return `
      <div class="bn-w ${side}" data-id="${a.id}" style="--out:${out}px">
        <span class="bn-say" hidden></span>
        <pre></pre>
        <span class="bn-name">${a.name ? `<a href="/agent/${a.id}">${Echo.esc(a.name)}</a>` : "&nbsp;"}</span>
      </div>`;
    }).join("");
    $("bnLeft").innerHTML = html(sides[0], "l");
    $("bnRight").innerHTML = html(sides[1], "r");
    paintWatchers();
  }

  function paintWatchers() {
    const hot = Date.now() < hotUntil;
    watchersEl.querySelectorAll(".bn-w").forEach((el) => {
      const id = Number(el.dataset.id);
      el.querySelector("pre").textContent = Echo.avatar(id, hot);
      el.classList.toggle("hot", hot);
      const say = el.querySelector(".bn-say");
      if (hot && said[id]) { say.textContent = said[id]; say.hidden = false; } else { say.hidden = true; }
    });
  }
  document.addEventListener("echo:tick", () => { if (Echo.tick % 2 === 0) paintWatchers(); });

  async function loadWatchers() {
    try {
      const list = await Echo.api("/agents");
      watchers = list.filter((a) => a.status === "Live" || a.status === "Stopped")
        .sort((a, b) => (b.equity || 0) - (a.equity || 0)).slice(0, 8)
        .map((a) => ({ id: a.id, name: a.name }));
    } catch (_) { watchers = []; }
    renderWatchers();
  }

  // ------------------------------------------------------------ a burn lands
  function celebrate(b, live) {
    boostUntil = Date.now() + (calm ? 1500 : 3200);
    hotUntil = Date.now() + 4200;
    said = {};
    const pool = (watchers.length ? watchers : [{ id: 1 }, { id: 2 }, { id: 3 }, { id: 4 }]).map((w) => w.id);
    // agents sit in pairs across the fire (left, right, left, ...): one speaker per row so bubbles never meet
    const want = window.innerWidth < 640 ? 2 : 3, rowsUsed = new Set(), speakers = [];
    for (const i of pool.map((_, i) => i).sort(() => Math.random() - 0.5)) {
      const row = i >> 1;
      if (rowsUsed.has(row)) continue;
      rowsUsed.add(row); speakers.push(pool[i]);
      if (speakers.length === want) break;
    }
    const lines = LINES.slice().sort(() => Math.random() - 0.5);
    speakers.forEach((id, i) => (said[id] = lines[i]));
    paintWatchers();
    const drop = document.createElement("div");
    drop.className = "bn-drop" + (calm ? " calm" : "");
    drop.textContent = `[ +${num(b.echo)} $ECHO ]`;
    $("bnDrops").appendChild(drop);
    setTimeout(() => drop.remove(), 3200);
    captionEl.innerHTML = `${live ? "Just now" : "Latest"}: <b>${num(b.echo)} $ECHO</b> bought with ${hype(b.hype)} HYPE and burned · ${tx(b.tx, "view tx")}`;
  }

  // ------------------------------------------------------------ numbers + log
  let seen = null;             // tx hashes already shown
  let shownTotal = 0;

  function countTo(el, to) {
    const from = shownTotal;
    shownTotal = to;
    if (calm || !from) { el.textContent = num(to); return; }
    const t0 = performance.now(), dur = 1400;
    const tickN = (t) => {
      const k = Math.min(1, (t - t0) / dur);
      el.textContent = num(from + (to - from) * (1 - Math.pow(1 - k, 3)));
      if (k < 1) requestAnimationFrame(tickN);
    };
    requestAnimationFrame(tickN);
  }

  function bars(buys) {
    const day = (ms) => Math.floor(ms / 86400000);
    const today = day(Date.now());
    const per = {};
    for (const b of buys) per[day(b.time)] = (per[day(b.time)] || 0) + Number(b.echo || 0);
    const days = [];
    const first = buys.length ? Math.min(...buys.map((b) => day(b.time))) : today;
    for (let d = Math.max(today - 13, first); d <= today; d++) days.push([d, per[d] || 0]);
    const max = Math.max(1, ...days.map((x) => x[1]));
    const W = window.innerWidth < 640 ? 14 : 30;
    return days.map(([d, v]) => {
      const n = v ? Math.max(1, Math.round((v / max) * W)) : 0;
      const label = new Date(d * 86400000).toISOString().slice(5, 10);
      return `<span class="muted">${label}</span> <span class="bar">${"█".repeat(n)}</span>${"·".repeat(W - n)} ${v ? num(v) : '<span class="muted">0</span>'}`;
    }).join("\n");
  }

  function render(bb) {
    const buys = (bb.buys || []).slice().sort((a, b) => b.time - a.time);
    countTo($("bnTotal"), Number(bb.totalEchoBurned || 0));
    $("bnTotalSub").textContent = `for ${hype(bb.totalHype)} HYPE, sent to ${Echo.short(DEAD)}`;
    $("stHype").textContent = hype(bb.totalHype) + " HYPE";
    $("stBuys").textContent = buys.length >= 60 ? "60+" : String(buys.length);
    $("stLast").textContent = buys[0] ? ago(buys[0].time) : "—";
    const pb = bb.poolBurn || {};
    if (pb.bps) {   // the share is a keeper setting: show whatever it is now
      const pct = Math.round(pb.bps / 100) + "%";
      $("bnPoolPct").textContent = pct;
      $("bnPoolPct2").textContent = pct + " of each payout";
    }
    $("stOwed").textContent = pb.enabled ? hype(pb.owedHype) + " HYPE" : "—";
    $("bnCount").textContent = buys.length ? `${buys.length >= 60 ? "latest 60" : buys.length} · newest first` : "";
    $("bnBars").innerHTML = bars(buys);

    $("bnLog").innerHTML = buys.length ? buys.map((b) => `
      <div class="bn-row${seen && !seen.has(b.tx) ? " new" : ""}">
        <span class="bn-glyph" aria-hidden="true">)^(</span>
        <span class="bn-amt"><b>${num(b.echo)}</b> $ECHO</span>
        <span class="muted">for ${hype(b.hype)} HYPE</span>
        <span class="muted bn-when" title="${when(b.time)}">${ago(b.time)}</span>
        <span class="bn-tx">${tx(b.tx)}</span>
      </div>`).join("") : `<div class="br-empty">No burns yet. The first one shows up here the moment it lands.</div>`;

    const pays = pb.payouts || [];
    $("bnPool").innerHTML = pays.length ? pays.map((p) => `
      <div class="bn-row">
        <span class="muted">${new Date(p.epoch * 86400000).toISOString().slice(0, 10)}</span>
        <span class="bn-amt"><b>${hype(p.hype)}</b> HYPE</span>
        <span class="${p.status === "sent" ? "muted" : "warn"}" title="${p.status === "sent" ? "sent to the buyback wallet, bought and burned" : "set aside, waiting to be sent"}">${p.status === "sent" ? "sent" : "queued"}</span>
        <span class="bn-tx">${tx(p.tx)}</span>
      </div>`).join("") : `<div class="br-empty">${pb.enabled ? "Nothing yet: the first share is set aside at the next daily payout." : "Not switched on yet."}</div>`;

    const rowsA = [
      ["EchoBuyback (buys + burns)", bb.contract],
      ["Buyback wallet (receives the HYPE)", bb.wallet],
      ["$ECHO token", Echo.cfg.tokenAddress],
      ["Dead address (where it ends up)", DEAD],
    ].filter((r) => r[1]);
    $("bnAddrs").innerHTML = rowsA.map(([k, a]) => `<div class="bn-row"><span class="muted">${Echo.esc(k)}</span><span class="bn-tx">${addr(a)}</span></div>`).join("");

    // new burns since the last poll: drop the newest into the fire
    if (seen) {
      const fresh = buys.filter((b) => b.tx && !seen.has(b.tx));
      if (fresh.length) celebrate(fresh[0], true);
    } else if (buys[0]) {
      setTimeout(() => celebrate(buys[0], false), 900);   // first visit: replay the latest one
    }
    seen = new Set(buys.map((b) => b.tx));
  }

  async function poll() {
    const st = $("bnStatus");
    try {
      const bb = await Echo.api("/buybacks");
      render(bb);
      st.innerHTML = `<span class="dot pulse"></span> <span>${bb.enabled ? "live · checks for new burns every 20s" : "buybacks not switched on yet"}</span>`;
    } catch (_) {
      st.innerHTML = `<span class="dot off"></span> <span>can't reach the keeper right now, retrying…</span>`;
    }
  }

  loadWatchers();
  poll();
  setInterval(poll, 20000);
  setInterval(loadWatchers, 5 * 60000);
})();

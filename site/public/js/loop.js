// "The loop" on the landing page, drawn instead of told: an animated ASCII flow of where the money goes.
//   01 $ECHO trades on Montra, 40% of creator fees fill the daily pool
//   02 once a day the pool burns 40% and splits 60% across the agents
//   03 a leader trades, the agents copy it
//   04 new profit stays in the agent, pays its deployer and buys back + burns $ECHO
// Plays when on screen, four 3.2s stages on a loop; the step buttons jump to a stage. Static for reduced motion.
(function () {
  const cv = document.getElementById("loopCv");
  if (!cv) return;
  const ctx = cv.getContext("2d");
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const MINT = [143, 240, 212], TEXT = [236, 231, 218], ROSE = [232, 163, 160], DIM = [93, 98, 92], LINE = [58, 63, 59];
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  const FACES = (window.Echo && Echo.FACES) || [];
  const STAGE = 3200, STAGES = 4;
  const steps = [...document.querySelectorAll(".loopsteps button")];
  const cap = document.getElementById("loopCap");
  const CAPS = [
    "$ECHO trades on Montra. 40% of its creator fees fill the daily pool.",
    "Once a day the pool burns 40% as $ECHO and splits 60% across every active agent.",
    "A top Hyperliquid trader moves. Each agent copies it at its own size, inside hard caps.",
    "New profit splits: most stays in the agent or goes to you, the rest buys back and burns $ECHO.",
  ];

  // two hand-placed layouts in a virtual box; everything scales with the canvas width
  const WIDE = {
    VW: 1000, VH: 400,
    echo: [110, 240, 150, 120], pool: [360, 240, 120, 120], flame: [360, 76], leader: [690, 66],
    agents: [[610, 262], [690, 262], [770, 262]], you: [915, 262],
    paths: {
      fee: [[185, 240], [300, 240]],
      burn: [[360, 180], [360, 118]],
      supply: [[322, 72], [110, 72], [110, 180]],
      fund: (x) => [[420, 240], [530, 240], [530, 335], [x, 335], [x, 296]],
      lead: (x) => [[690, 92], [x, 226]],
      keep: (x) => [[x, 232], [x, 200]],
      you: [[800, 262], [872, 262]],
      profitBurn: [[790, 228], [830, 228], [830, 22], [360, 22], [360, 44]],
    },
    labels: [["40% of fees", 242, 228], ["40% burned", 372, 150, "left"], ["supply ↓", 200, 60], ["60% split", 470, 228],
      ["copies", 735, 150, "left"], ["your share", 836, 250], ["buyback + burn", 600, 14]],
  };
  const TALL = {
    VW: 360, VH: 700,
    echo: [100, 80, 130, 100], pool: [268, 80, 100, 100], flame: [100, 262], leader: [180, 392],
    agents: [[105, 535], [180, 535], [255, 535]], you: [180, 650],
    paths: {
      fee: [[165, 80], [218, 80]],
      burn: [[268, 130], [268, 262], [140, 262]],
      supply: [[100, 228], [100, 130]],
      fund: (x) => [[318, 80], [345, 80], [345, 470], [x, 470], [x, 500]],
      lead: (x) => [[180, 414], [x, 498]],
      keep: (x) => [[x, 504], [x, 476]],
      you: [[180, 572], [180, 622]],
      profitBurn: [[70, 560], [18, 560], [18, 262], [62, 262]],
    },
    labels: [["40%", 192, 68], ["40% burned", 200, 250], ["supply ↓", 112, 180, "left"], ["60%", 336, 300, "right"],
      ["copies", 196, 455, "left"], ["you", 196, 600, "left"], ["burn", 26, 400, "left"]],
  };

  let L = WIDE, W = 0, H = 0, s = 1, dpr = 1;
  function resize() {
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    W = cv.clientWidth;
    L = W < 680 ? TALL : WIDE;
    s = W / L.VW;
    H = Math.round(L.VH * s);
    cv.style.height = H + "px";
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }

  // ---------------------------------------------------------------- path helpers
  function measure(p) {
    const seg = []; let len = 0;
    for (let i = 1; i < p.length; i++) { const d = Math.hypot(p[i][0] - p[i - 1][0], p[i][1] - p[i - 1][1]); seg.push(d); len += d; }
    return { p, seg, len };
  }
  function at(m, t) {
    let d = Math.max(0, Math.min(1, t)) * m.len;
    for (let i = 0; i < m.seg.length; i++) {
      if (d <= m.seg[i] || i === m.seg.length - 1) { const k = m.seg[i] ? d / m.seg[i] : 0; const a = m.p[i], b = m.p[i + 1]; return [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k]; }
      d -= m.seg[i];
    }
    return m.p[m.p.length - 1];
  }
  const P = (x, y) => [x * s, y * s];
  const fs = (n) => Math.max(9, n * s * (L === TALL ? 1.25 : 1));

  function dotted(path, col, a, on) {
    const m = measure(path), step = 7 / s;
    ctx.fillStyle = rgba(col, a);
    for (let d = 0; d <= m.len; d += step) {
      const [x, y] = at(m, d / m.len);
      ctx.fillRect(x * s - 0.8, y * s - 0.8, on ? 1.9 : 1.5, on ? 1.9 : 1.5);
    }
  }
  function text(str, x, y, size, col, a, align, weight) {
    ctx.font = `${weight || 400} ${size}px 'IBM Plex Mono', ui-monospace, monospace`;
    ctx.textAlign = align || "center"; ctx.textBaseline = "middle";
    ctx.fillStyle = rgba(col, a);
    ctx.fillText(str, x, y);
  }
  function box(cx, cy, w, h, col, a) {
    ctx.strokeStyle = rgba(col, a); ctx.lineWidth = 1;
    ctx.strokeRect(Math.round((cx - w / 2) * s) + 0.5, Math.round((cy - h / 2) * s) + 0.5, Math.round(w * s), Math.round(h * s));
  }

  // ---------------------------------------------------------------- packets
  let packets = [];
  function send(path, glyph, col, dur, delay) {
    packets.push({ m: measure(path), glyph, col, dur, t0: now + (delay || 0) });
  }

  // ---------------------------------------------------------------- state
  let t0 = performance.now(), now = t0, stage = -1, stageStart = t0, running = false, visible = false;
  const candles = Array.from({ length: 9 }, (_, i) => 0.42 + i * 0.035 + Math.sin(i * 1.7) * 0.14);
  let pool = 0.25, flame = 0.3, agentHot = [0, 0, 0], leaderPulse = 0, keepGlow = [0, 0, 0], youGlow = 0, supplyGlow = 0;

  function enterStage(k) {
    stage = k; stageStart = now; packets = packets.filter((p) => now - p.t0 < p.dur);
    steps.forEach((b, i) => { b.setAttribute("aria-selected", String(i === k)); b.style.setProperty("--fill", i < k ? 1 : 0); });
    if (cap) cap.textContent = CAPS[k];
    const A = L.agents.map((a) => a[0]);
    if (k === 0) for (let i = 0; i < 6; i++) send(L.paths.fee, "$", MINT, 1100, i * 380);
    if (k === 1) {
      for (let i = 0; i < 3; i++) send(L.paths.burn, "$", ROSE, 900, i * 300);
      A.forEach((x, j) => { for (let i = 0; i < 2; i++) send(L.paths.fund(x), "$", MINT, 1500, 500 + i * 420 + j * 120); });
      for (let i = 0; i < 2; i++) send(L.paths.supply, "−", ROSE, 1300, 1500 + i * 380);
    }
    if (k === 2) A.forEach((x, j) => { for (let i = 0; i < 2; i++) send(L.paths.lead(x), "›", TEXT, 650, 350 + i * 1200 + j * 90); });
    if (k === 3) {
      A.forEach((x, j) => send(L.paths.keep(x), "+", MINT, 900, j * 160));
      for (let i = 0; i < 3; i++) send(L.paths.you, "+", MINT, 800, 700 + i * 260);
      for (let i = 0; i < 2; i++) send(L.paths.profitBurn, "+", ROSE, 1700, 500 + i * 450);
    }
  }

  function draw() {
    const el = now - stageStart, k = stage;
    const lerp = (v, target, r) => v + (target - v) * r;
    // levels follow the stage
    pool = lerp(pool, k === 0 ? 0.25 + 0.6 * Math.min(1, el / (STAGE * 0.9)) : k === 1 ? 0.85 - 0.6 * Math.min(1, el / (STAGE * 0.7)) : 0.25, 0.08);
    flame = lerp(flame, (k === 1 && el > 400 && el < 2400) || (k === 3 && el > 1800) ? 1 : 0.35, 0.06);
    leaderPulse = k === 2 ? ((el % 1200) / 1200) : Math.max(0, leaderPulse - 0.03);
    agentHot = agentHot.map((h, j) => lerp(h, (k === 1 && el > 1500) || (k === 2 && el > 900 + j * 90) || k === 3 ? 1 : 0.2, 0.08));
    keepGlow = keepGlow.map((g) => lerp(g, k === 3 ? 1 : 0, 0.06));
    youGlow = lerp(youGlow, k === 3 && el > 1300 ? 1 : 0, 0.06);
    supplyGlow = lerp(supplyGlow, (k === 1 && el > 2200) ? 1 : 0, 0.06);

    ctx.clearRect(0, 0, W, H);
    const A = L.agents.map((a) => a[0]);
    const on = (st) => k === st;

    // paths (bright on their stage)
    dotted(L.paths.fee, MINT, on(0) ? 0.55 : 0.16, on(0));
    dotted(L.paths.burn, ROSE, on(1) ? 0.55 : 0.14, on(1));
    dotted(L.paths.supply, ROSE, on(1) ? 0.4 : 0.12, on(1));
    A.forEach((x) => dotted(L.paths.fund(x), MINT, on(1) ? 0.45 : 0.12, on(1)));
    A.forEach((x) => dotted(L.paths.lead(x), TEXT, on(2) ? 0.45 : 0.1, on(2)));
    dotted(L.paths.you, MINT, on(3) ? 0.5 : 0.12, on(3));
    dotted(L.paths.profitBurn, ROSE, on(3) ? 0.45 : 0.1, on(3));

    // $ECHO market: candles ticking while it trades
    const [ex, ey, ew, eh] = L.echo;
    box(ex, ey, ew, eh, on(0) ? MINT : LINE, on(0) ? 0.6 : 1);
    if (on(0) && Math.random() < 0.08) { candles.shift(); candles.push(Math.max(0.1, Math.min(0.9, candles[candles.length - 1] + (Math.random() - 0.42) * 0.3))); }
    candles.forEach((v, i) => {
      const cx = ex - ew / 2 + 18 + i * ((ew - 36) / (candles.length - 1)), prev = candles[i - 1] ?? v;
      const top = ey - eh / 2 + 14 + (1 - Math.max(v, prev)) * (eh - 44), bot = ey - eh / 2 + 14 + (1 - Math.min(v, prev)) * (eh - 44) + 3;
      ctx.fillStyle = rgba(v >= prev ? MINT : ROSE, on(0) ? 0.85 : 0.4);
      ctx.fillRect(cx * s - 2.5 * s, top * s, 5 * s, Math.max(2, (bot - top) * s));
    });
    text("$ECHO · MONTRA", ex * s, (ey + eh / 2 - 12) * s, fs(10), on(0) ? TEXT : DIM, 0.9);

    // the pool: a tank of ~ that fills with fees and empties once a day
    const [px, py, pw, ph] = L.pool;
    box(px, py, pw, ph, on(0) || on(1) ? MINT : LINE, on(0) || on(1) ? 0.6 : 1);
    const rows = 9, rh = (ph - 26) / rows;
    for (let r = 0; r < rows; r++) {
      const fill = (rows - r) / rows <= pool;
      if (!fill) continue;
      const y = py - ph / 2 + 8 + r * rh + rh / 2;
      const wave = "~≈~~≈~~≈~~≈~".slice((Math.floor(now / 220) + r) % 3, ((Math.floor(now / 220) + r) % 3) + 7);
      text(wave, px * s, y * s, fs(12), MINT, 0.25 + 0.5 * ((rows - r) / rows));
    }
    text("DAILY POOL", px * s, (py + ph / 2 - 10) * s, fs(10), on(0) || on(1) ? TEXT : DIM, 0.9);

    // burn: an ASCII flame that flares when $ECHO is bought and burned
    const [fx, fy] = L.flame;
    const fr = Math.floor(now / 110);
    const tips = [" ' ", "  '", " , ", "'  ", " . "], body = ["(*)", "{^)", "(^}", "(*}", "{*)"], base = ["\\#/", "\\@/", "\\%/"];
    const fsz = fs(15 + 7 * flame);
    text(tips[fr % tips.length], fx * s, (fy - 20) * s, fsz, ROSE, 0.35 + 0.4 * flame);
    text(body[(fr * 3) % body.length], fx * s, fy * s, fsz, ROSE, 0.5 + 0.5 * flame, "center", 600);
    text(base[fr % base.length], fx * s, (fy + 18) * s, fsz, ROSE, 0.5 + 0.4 * flame);
    text("BURN", (fx + (L === WIDE ? 40 : 34)) * s, fy * s, fs(10), on(1) || on(3) ? ROSE : DIM, 0.9, "left");

    // the leader: @ with echo rings while it trades
    const [lx, ly] = L.leader;
    if (on(2)) for (let r = 0; r < 2; r++) {
      const ph2 = (leaderPulse + r * 0.5) % 1;
      ctx.strokeStyle = rgba(TEXT, 0.5 * (1 - ph2)); ctx.lineWidth = 1;
      ctx.beginPath(); ctx.ellipse(lx * s, ly * s, (14 + ph2 * 46) * s, (8 + ph2 * 22) * s, 0, 0, 6.29); ctx.stroke();
    }
    text("@", lx * s, ly * s, fs(26), on(2) ? TEXT : DIM, on(2) ? 1 : 0.7, "center", 600);
    text("TOP TRADER", lx * s, (ly - 26) * s, fs(10), on(2) ? TEXT : DIM, 0.85);

    // agents
    L.agents.forEach(([ax, ay], j) => {
      const f = FACES[(j + 1) % (FACES.length || 1)] || { top: " .-. ", eyes: ["(o o)", "(- -)", "(O O)"], mouth: [" |=| ", " |o| "] };
      const h = agentHot[j], hot = h > 0.7 && (on(2) || on(3));
      const blink = (Math.floor(now / 90) + j * 13) % 40 < 2;
      const sz = fs(13);
      if (h > 0.4) {
        const g = ctx.createRadialGradient(ax * s, ay * s, 0, ax * s, ay * s, 34 * s);
        g.addColorStop(0, rgba(MINT, 0.12 * h)); g.addColorStop(1, rgba(MINT, 0));
        ctx.fillStyle = g; ctx.fillRect((ax - 40) * s, (ay - 40) * s, 80 * s, 80 * s);
      }
      text(f.top, ax * s, (ay - 15) * s, sz, TEXT, 0.4 + 0.6 * h);
      text(f.eyes[hot ? 2 : blink ? 1 : 0], ax * s, ay * s, sz, MINT, 0.5 + 0.5 * h);
      text(f.mouth[hot && Math.floor(now / 200) % 2 ? 1 : 0], ax * s, (ay + 15) * s, sz, TEXT, 0.4 + 0.6 * h);
      if (keepGlow[j] > 0.05) text("+ stays", ax * s, (ay + 34) * s, fs(9), MINT, 0.8 * keepGlow[j]);
    });
    if (L === WIDE) text("AGENTS", L.agents[1][0] * s, (L.agents[1][1] + (keepGlow[1] > 0.05 ? 50 : 36)) * s, fs(10), DIM, 0.9);

    // you, the deployer
    const [yx, yy] = L.you;
    const ya = 0.4 + 0.6 * youGlow;
    text(".-----.", yx * s, (yy - 15) * s, fs(13), TEXT, ya);
    text("|  $  |", yx * s, yy * s, fs(13), MINT, ya);
    text("'-----'", yx * s, (yy + 15) * s, fs(13), TEXT, ya);
    text("YOU", yx * s, (yy + 34) * s, fs(10), youGlow > 0.3 ? TEXT : DIM, 0.9);

    // small labels on the arrows, lit on their stage
    const lit = [0, 1, 1, 1, 2, 3, 3];
    L.labels.forEach(([str, x, y, al], i) => text(str, x * s, y * s, fs(9.5), lit[i] === 1 && (i === 1 || i === 2) ? ROSE : i === 6 ? ROSE : MINT, k === lit[i] ? 0.85 : 0.25, al || "center"));

    // packets
    for (const p of packets) {
      const t = (now - p.t0) / p.dur;
      if (t < 0 || t > 1) continue;
      const [x, y] = at(p.m, t);
      ctx.shadowColor = rgba(p.col, 0.8); ctx.shadowBlur = 8;
      text(p.glyph, x * s, y * s, fs(13), p.col, Math.min(1, (1 - t) * 3, t * 6), "center", 600);
      ctx.shadowBlur = 0;
    }
  }

  function frame(t) {
    if (!running) return;
    now = t;
    const k = Math.floor(((t - t0) % (STAGE * STAGES)) / STAGE);
    if (k !== stage) enterStage(k);
    steps.forEach((b, i) => { if (i === k) b.style.setProperty("--fill", ((t - t0) % STAGE) / STAGE); });
    draw();
    requestAnimationFrame(frame);
  }
  function start() { if (running || reduce || !visible || document.hidden) return; running = true; requestAnimationFrame(frame); }
  function stop() { running = false; }

  steps.forEach((b, i) => b.addEventListener("click", () => {
    const n = performance.now();
    t0 = n - i * STAGE; stage = -1; packets = [];   // a jump: drop the previous stage's coins mid-flight
    if (reduce) { now = n; enterStage(i); for (let j = 0; j < 40; j++) { now += 60; draw(); } }
  }));

  window.addEventListener("resize", () => { clearTimeout(resize._t); resize._t = setTimeout(() => { resize(); if (!running) draw(); }, 120); });
  new IntersectionObserver((es) => { visible = es[0].isIntersecting; visible ? start() : stop(); }, { threshold: 0.15 }).observe(cv);
  document.addEventListener("visibilitychange", () => (document.hidden ? stop() : start()));
  resize();
  if (reduce) { now = performance.now(); enterStage(3); agentHot = [1, 1, 1]; youGlow = 1; keepGlow = [1, 1, 1]; flame = 1; draw(); }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { resize(); if (!running) draw(); });
})();

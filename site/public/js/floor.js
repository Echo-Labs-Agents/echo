// "The floor": how an agent trades, as six stacked 3D ASCII layers you scroll through.
// Each layer is one part of the system (scout · pick · watch · check · trade · exit). The layer for the
// step in view opens up and its contents rise out of it; the others fold flat into thin plates.
// Motion is driven by real data: a trader's live fill on Hyperliquid sends a signal (it stops at the
// gates), a real agent fill (keeper feed) runs all the way through to that agent. Agents are shown by
// number only.
(function () {
  const HL_WS = "wss://api.hyperliquid.xyz/ws";
  const HL_INFO = "https://api.hyperliquid.xyz/info";
  const SPARK_COINS = ["BTC", "ETH", "SOL", "HYPE"];
  const PREVIEW_EQUITY = 1000;
  const SAMPLES = [
    { id: 101, name: "SAFE-01", caps: { lev: 2, pos: 0.05 }, label: "2x · 5%/pos" },
    { id: 102, name: "MID-02", caps: { lev: 5, pos: 0.10 }, label: "5x · 10%/pos" },
    { id: 103, name: "DEGEN-03", caps: { lev: 10, pos: 0.20 }, label: "10x · 20%/pos" },
  ];

  const S = {
    scored: [],
    leaders: [],
    tapeLeaders: [],
    tapeKeys: new Set(),
    agents: SAMPLES.map((a) => ({ ...a, hotUntil: 0, last: null, pos: {} })),
    realAgents: false,
    liveAgents: 0,
    followedCount: 0,
    poolTp: 8,
    mids: {},
    midDir: {},
    packets: [],
    tape: [],
    echoes: [],
    status: "connecting",
    tradeCount: 0,
    p: 0,
  };

  // ------------------------------------------------------------ data
  async function info(body) {
    const r = await fetch(HL_INFO, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error("info " + r.status);
    return r.json();
  }

  // Equity that works for classic and unified accounts: unified / portfolio-margin accounts keep
  // USDC in the shared spot balance, so perps account value alone can read ~0.
  async function loadBook(L) {
    try {
      const [s, spot, mode] = await Promise.all([
        info({ type: "clearinghouseState", user: L.address }),
        info({ type: "spotClearinghouseState", user: L.address }).catch(() => null),
        L.mode ? Promise.resolve(L.mode) : info({ type: "userAbstraction", user: L.address }).catch(() => "disabled"),
      ]);
      L.mode = typeof mode === "string" ? mode : (mode && (mode.abstraction || mode.type)) || "disabled";
      const pos = {};
      (s.assetPositions || []).forEach((ap) => {
        const z = Number(ap.position.szi);
        if (z) pos[ap.position.coin] = z;
      });
      let av = Number(s.marginSummary.accountValue) || 0;
      if (L.mode !== "disabled" && spot && spot.balances) {
        const u = spot.balances.find((b) => b.coin === "USDC");
        if (u) av += Number(u.total) || 0;
      }
      if (av <= 0 && L.accountValue) av = Number(L.accountValue);
      L.book = { av, pos };
    } catch (e) {
      L.book = L.book || { av: Number(L.accountValue) || 0, pos: {}, approx: true };
    }
  }

  function topPosition(L) {
    if (!L.book || !L.book.av) return null;
    let best = null;
    for (const [coin, z] of Object.entries(L.book.pos)) {
      const px = S.mids[coin];
      if (!px) continue;
      const exp = (z * px) / L.book.av;
      if (!best || Math.abs(exp) > Math.abs(best.exp)) best = { coin, exp };
    }
    return best;
  }

  function previewTarget(agent, coin) {
    const px = S.mids[coin];
    const live = S.leaders.filter((l) => l.book && l.book.av > 0);
    if (!px || !live.length) return 0;
    const sleeve = PREVIEW_EQUITY / live.length;
    let n = 0;
    live.forEach((l) => { n += (((l.book.pos[coin] || 0) * px) / l.book.av) * sleeve; });
    const cap = PREVIEW_EQUITY * agent.caps.pos * agent.caps.lev;
    return Math.max(-cap, Math.min(cap, n));
  }

  function money(n) {
    const a = Math.abs(n);
    return "$" + (a >= 1e6 ? (a / 1e6).toFixed(1) + "M" : a >= 1e3 ? (a / 1e3).toFixed(1) + "K" : a.toFixed(0));
  }
  function moneyShort(n) {
    const a = Math.abs(n);
    return "$" + (a >= 1e6 ? (a / 1e6).toFixed(a >= 1e7 ? 0 : 1) + "M" : a >= 1e3 ? (a / 1e3).toFixed(a >= 1e4 ? 0 : 1) + "K" : a.toFixed(0));
  }
  function dirOf(fill) {
    const d = fill.dir || "";
    if (d.startsWith("Open Long")) return "LONG";
    if (d.startsWith("Open Short")) return "SHORT";
    if (d.startsWith("Close Long")) return "CLOSE L";
    if (d.startsWith("Close Short")) return "CLOSE S";
    return fill.side === "B" ? "BUY" : "SELL";
  }
  const agentLabel = (a) => (S.realAgents ? "Agent #" + a.id : a.name);

  // ------------------------------------------------------------ events
  // Tape: newest leader fills across every followed + top active leader, newest first.
  const TAPE_MIN_USD = 10;      // dust is hidden (after merging)
  const TAPE_MERGE_MS = 15 * 60000; // one leader's same-coin same-direction fills this close = one line
  const TAPE_PER_LEADER = 3;     // so one busy wallet can't fill the whole list
  function pushTape(item, quiet) {
    const key = `${item.leader}|${item.t}|${item.coin}|${item.dir}|${item.usd}`;
    if (S.tapeKeys.has(key)) return;
    S.tapeKeys.add(key);
    const same = S.tape.find((x) => x.leader === item.leader && x.coin === item.coin && x.dir === item.dir
      && item.t >= x.t0 - TAPE_MERGE_MS && item.t <= x.t + TAPE_MERGE_MS);
    if (same) {
      same.usd += item.usd; same.n += 1;
      same.t = Math.max(same.t, item.t); same.t0 = Math.min(same.t0, item.t);
      same.live = same.live || item.live;
    } else {
      S.tape.push({ ...item, t0: item.t, n: 1 });
    }
    S.tape.sort((a, b) => b.t - a.t);
    S.tape = S.tape.slice(0, 60);
    if (!quiet) { renderLogs(); renderLive(); }
  }
  function tapeView() {
    const per = {};
    return S.tape.filter((x) => x.usd >= TAPE_MIN_USD && (per[x.leader] = (per[x.leader] || 0) + 1) <= TAPE_PER_LEADER).slice(0, 10);
  }
  async function seedTape(addresses) {
    const since = Date.now() - 7 * 86400000;
    const load = async (addr, tries = 2) => {
      try {
        // userFills = the wallet's most recent fills; sorted here so the API's order never matters
        const fills = (await info({ type: "userFills", user: addr, aggregateByTime: true })) || [];
        fills.filter((f) => Number(f.time) >= since && !String(f.coin).startsWith("@")) // perps only, like the agents
          .sort((a, b) => b.time - a.time).slice(0, 200).forEach((f) =>
            pushTape({ leader: addr, dir: dirOf(f), coin: f.coin, usd: Number(f.px) * Number(f.sz), t: Number(f.time), live: false }, true));
      } catch (_) {
        if (tries > 1) { await new Promise((r) => setTimeout(r, 1500)); return load(addr, tries - 1); }
      }
    };
    // a few at a time: Hyperliquid rate-limits bursts
    const queue = addresses.slice();
    await Promise.all([0, 1, 2].map(async () => { while (queue.length) { await load(queue.shift()); renderLogs(); renderLive(); } }));
  }

  function pushEcho(item) {
    const key = `${item.id}|${item.t}|${item.coin}|${item.side}|${Math.round(item.usd)}`;
    if (S.echoes.some((e) => e.key === key)) return;
    S.echoes.push({ ...item, key });
    S.echoes.sort((a, b) => b.t - a.t);
    S.echoes = S.echoes.slice(0, 8);
    renderLogs(); renderLive();
  }

  // A trader's live fill: a signal leaves their sphere and runs into the gates. Only a real agent
  // fill (below) travels all the way through to an agent.
  function signal(i, buy, label) {
    const now = performance.now();
    const L = S.leaders[i];
    if (!L) return;
    L.flashUntil = now + 2000;
    L.flashT0 = now;
    L.flashLabel = label;
    S.packets.push({ from: i, to: 0, t0: now, dur: 1300, upto: null, buy, kind: "signal" });
  }
  function trade(fromIdx, j, buy, label) {
    S.packets.push({ from: fromIdx, to: j, t0: performance.now(), dur: 1700, upto: 1, buy, label, kind: "trade" });
  }

  async function onLeaderFills(i, fills, live) {
    const L = S.leaders[i];
    if (!L || !fills.length) return;
    if (live) fills.filter((f) => !String(f.coin).startsWith("@")).forEach((f) => {
      pushTape({ leader: L.address, dir: dirOf(f), coin: f.coin, usd: Number(f.px) * Number(f.sz), t: Number(f.time), live });
    });
    if (!live) return;
    if (L.book && L.book.approx) {
      fills.forEach((x) => { L.book.pos[x.coin] = (L.book.pos[x.coin] || 0) + (x.side === "B" ? 1 : -1) * Number(x.sz); });
    }
    const f = fills[fills.length - 1];
    const buy = f.side === "B";
    signal(i, buy, `${buy ? "BUY" : "SELL"} ${f.coin} ${moneyShort(Number(f.px) * Number(f.sz))}`);
    if (S.realAgents) return;

    // before launch: three sample agents show what they'd copy (labelled as previews)
    if (!(L.book && L.book.approx)) await loadBook(L);
    setTimeout(() => {
      S.agents.forEach((a, j) => {
        const tgt = previewTarget(a, f.coin);
        const delta = tgt - (a.pos[f.coin] || 0);
        a.pos[f.coin] = tgt;
        if (Math.abs(delta) < 10) return;
        const side = delta > 0 ? "BUY" : "SELL";
        a.hotUntil = performance.now() + 2600;
        a.last = `${side} ${f.coin} ${money(delta)}`;
        trade(i, j, side === "BUY", a.last);
        pushEcho({ agent: a.name, id: a.id, side, coin: f.coin, usd: Math.abs(delta), leader: L.address, t: Date.now(), preview: true });
      });
    }, 1300);
  }

  // ------------------------------------------------------------ websocket
  let pingTimer = null;
  function connect() {
    let ws;
    try { ws = new WebSocket(HL_WS); } catch (e) { S.status = "offline"; return; }
    ws.onopen = () => {
      S.status = "live";
      const sub = (subscription) => ws.send(JSON.stringify({ method: "subscribe", subscription }));
      sub({ type: "allMids" });
      S.leaders.forEach((L) => sub({ type: "userFills", user: L.address }));
      S.tapeLeaders.filter((a) => !S.leaders.some((L) => L.address === a)).forEach((user) => sub({ type: "userFills", user }));
      SPARK_COINS.forEach((coin) => sub({ type: "trades", coin }));
    };
    ws.onmessage = (m) => {
      let msg;
      try { msg = JSON.parse(m.data); } catch (_) { return; }
      if (msg.channel === "allMids" && msg.data && msg.data.mids) {
        for (const [k, v] of Object.entries(msg.data.mids)) {
          const n = Number(v);
          if (S.mids[k] && n !== S.mids[k]) S.midDir[k] = n > S.mids[k] ? 1 : -1;
          S.mids[k] = n;
        }
      } else if (msg.channel === "trades" && Array.isArray(msg.data)) {
        S.tradeCount += msg.data.length;
      } else if (msg.channel === "userFills" && msg.data) {
        const user = (msg.data.user || "").toLowerCase();
        const i = S.leaders.findIndex((l) => l.address === user);
        if (i >= 0) onLeaderFills(i, msg.data.fills || [], !msg.data.isSnapshot);
        else if (!msg.data.isSnapshot && S.tapeLeaders.includes(user)) {
          (msg.data.fills || []).filter((f) => !String(f.coin).startsWith("@")).forEach((f) =>
            pushTape({ leader: user, dir: dirOf(f), coin: f.coin, usd: Number(f.px) * Number(f.sz), t: Number(f.time), live: true }));
        }
      }
    };
    ws.onclose = () => { S.status = "reconnecting"; setTimeout(connect, 3000); };
    ws.onerror = () => ws.close();
    clearInterval(pingTimer);
    pingTimer = setInterval(() => { if (ws.readyState === 1) ws.send(JSON.stringify({ method: "ping" })); }, 30000);
  }

  // ------------------------------------------------------------ real agents
  async function checkRealAgents() {
    try {
      const all = (await Echo.api("/agents")).filter((a) => a.status === "Live");
      S.liveAgents = all.length;
      const tp = all.map((a) => a.defaultTpPct).find((x) => x != null);
      if (tp != null) S.poolTp = tp;
      // newest agents first (higher id = deployed later)
      const live = all.sort((x, y) => y.id - x.id).slice(0, 3);
      // the last agent fills, however long ago: the general feed's latest 50 events are mostly buybacks
      Echo.api("/feed?type=fill&n=8").then((fills) => (fills || []).forEach((ev) =>
        pushEcho({ id: ev.agentId, side: ev.side, coin: ev.coin, usd: ev.notional, leader: ev.leader, t: ev.time, preview: false }))).catch(() => {});
      if (live.length) {
        S.realAgents = true;
        const prev = new Map(S.agents.map((a) => [a.id, a]));
        S.agents = live.map((a) => prev.get(a.id) || { id: a.id, hotUntil: 0, last: null, pos: {} });
        buildScene();
      }
      renderLive();
    } catch (_) {}
  }
  Echo.onFeed((ev, live) => {
    if (ev.type !== "fill") return;
    // real fills always go in the log, even ones that arrive before the agent list has loaded
    pushEcho({ id: ev.agentId, side: ev.side, coin: ev.coin, usd: ev.notional, leader: ev.leader, t: ev.time || Date.now(), preview: false });
    if (!live || !S.realAgents) return;
    const j = S.agents.findIndex((x) => x.id === ev.agentId);
    if (j < 0) return;
    const a = S.agents[j];
    a.hotUntil = performance.now() + 2600;
    a.last = `${ev.side} ${ev.coin} ${money(ev.notional)}`;
    const i = S.leaders.findIndex((l) => l.address === (ev.leader || "").toLowerCase());
    trade(i, j, ev.side !== "SHORT" && ev.side !== "SELL", a.last);
  });

  // ------------------------------------------------------------ 3D ASCII renderer: six stacked layers
  const RAMP = ".:-=+*#@";
  const LIGHT = (() => { const v = [-0.45, 0.75, -0.5]; const n = Math.hypot(...v); return v.map((x) => x / n); })();
  const N = 6;
  const NAMES = ["SCOUT", "PICK", "WATCH", "CHECK", "TRADE", "EXIT"];
  const PW = 2.55, PD = 0.7;              // a layer's half width (x) and half depth (z)
  const LANES = [-0.85, 0, 0.85];          // z of the traders / agents on a layer
  const TX = -1.75, AX = 1.75, GATE_X = [-0.95, 0, 0.95], GATE_R = 0.58, GATE_Y = 0.68;
  const GATE_NAMES = ["FRESH TRADE", "NEAR ITS ENTRY", "SIZED + CAPPED"];
  const SH = {};

  function sphere(R, step) {
    const out = [];
    for (let t = step / R / 2; t < Math.PI; t += step / R) {
      const st = Math.sin(t);
      for (let s = 0; s < Math.PI * 2; s += step / R / Math.max(0.25, st)) {
        const n = [st * Math.cos(s), Math.cos(t), st * Math.sin(s)];
        out.push({ p: [R * n[0], R * n[1], R * n[2]], n });
      }
    }
    return out;
  }
  function cube(h, step) {
    const out = [];
    for (let a = -h; a <= h + 1e-6; a += step) for (let b = -h; b <= h + 1e-6; b += step) {
      out.push({ p: [a, b, -h], n: [0, 0, -1] }, { p: [a, b, h], n: [0, 0, 1] }, { p: [-h, a, b], n: [-1, 0, 0] },
        { p: [h, a, b], n: [1, 0, 0] }, { p: [a, h, b], n: [0, 1, 0] }, { p: [a, -h, b], n: [0, -1, 0] });
    }
    return out;
  }
  // traders sit left of centre, agents right, in a row along the flow
  const rowL = (n) => (n <= 1 ? [-1.45] : n === 2 ? [-1.8, -1.1] : [-2.1, -1.45, -0.8]);
  const rowA = (n) => (n <= 1 ? [1.45] : n === 2 ? [1.1, 1.8] : [0.8, 1.45, 2.1]);
  function buildScene() {
    SH.outline = [];
    for (let x = -PW; x <= PW + 1e-6; x += 0.18) SH.outline.push([x, 0, -PD], [x, 0, PD]);
    for (let z = -PD + 0.15; z < PD - 1e-6; z += 0.15) SH.outline.push([-PW, 0, z], [PW, 0, z]);
    SH.sphere = sphere(0.21, 0.04);
    SH.cube = cube(0.18, 0.036);
    SH.gate = [];
    for (let a = 0; a < Math.PI * 2; a += 0.09) {   // turned a little so the ring reads as a ring, not a line
      const z = GATE_R * Math.sin(a);
      SH.gate.push([z * Math.sin(0.8), GATE_Y + GATE_R * Math.cos(a), z * Math.cos(0.8)]);
    }
    SH.lt = rowL(S.leaders.length || 3);
    SH.la = rowA(S.agents.length);
    // scout: one bar per scored wallet, height by score
    const list = S.scored.slice(0, 48), cols = 16;
    SH.bars = list.map((l, k) => {
      const c = k % cols, r = Math.floor(k / cols), rowsN = Math.ceil(list.length / cols);
      return { x: -PW + 0.45 + (c * (2 * PW - 0.9)) / (cols - 1), z: -PD + 0.35 + (rowsN > 1 ? (r * (2 * PD - 0.7)) / (rowsN - 1) : PD - 0.35),
        h: 0.2 + 1.1 * Math.max(0, Math.min(1, ((l.score || 0) - 30) / 60)), off: !!(l.slipping || l.inactive) };
    });
  }

  let cv, ctx, CW = 7, CH = 13, FS = 11, cols = 0, rows = 0, Wpx = 0, Hpx = 0, fontFam = "monospace";
  let zbuf, cell, colr;
  const COL = {};
  function readColors() {
    const cs = getComputedStyle(document.documentElement);
    ["text", "muted", "dim", "accent", "rose", "line2"].forEach((k) => (COL[k] = cs.getPropertyValue("--" + k).trim() || "#888"));
    fontFam = getComputedStyle(document.body).fontFamily || "monospace";
  }
  function size() {
    const r = cv.getBoundingClientRect(), dpr = Math.min(2, window.devicePixelRatio || 1);
    Wpx = Math.max(200, r.width); Hpx = Math.max(160, r.height);
    cv.width = Math.round(Wpx * dpr); cv.height = Math.round(Hpx * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    FS = Wpx < 520 ? 8 : Wpx < 760 ? 10 : 11;
    ctx.font = `${FS}px ${fontFam}`;
    CW = Math.max(4, ctx.measureText("M").width); CH = Math.round(FS * 1.18);
    cols = Math.floor(Wpx / CW); rows = Math.floor(Hpx / CH);
    zbuf = new Float32Array(cols * rows); cell = new Array(cols * rows); colr = new Array(cols * rows);
  }

  const cam = { ay: 0.5, ax: 0.5 };
  let F = 1;
  const DIST = 11;
  function project(p) {
    const cy = Math.cos(cam.ay), sy = Math.sin(cam.ay), cx = Math.cos(cam.ax), sx = Math.sin(cam.ax);
    const x1 = p[0] * cy + p[2] * sy, z1 = -p[0] * sy + p[2] * cy;
    const y2 = p[1] * cx - z1 * sx, z2 = p[1] * sx + z1 * cx + DIST;
    return [Wpx / 2 + (x1 * F) / z2, Hpx / 2 - (y2 * F) / z2, z2];
  }
  function rotN(n) {
    const cy = Math.cos(cam.ay), sy = Math.sin(cam.ay), cx = Math.cos(cam.ax), sx = Math.sin(cam.ax);
    const x1 = n[0] * cy + n[2] * sy, z1 = -n[0] * sy + n[2] * cy;
    return [x1, n[1] * cx - z1 * sx, n[1] * sx + z1 * cx];
  }
  function plot(px, py, z, ch, c, force) {
    const cx = Math.floor(px / CW), cy = Math.floor(py / CH);
    if (cx < 0 || cy < 0 || cx >= cols || cy >= rows) return;
    const k = cy * cols + cx, inv = 1 / z;
    if (!force && inv <= zbuf[k]) return;
    zbuf[k] = force ? 99 : inv; cell[k] = ch; colr[k] = c;
  }

  // a layer = a plate at height Y whose contents rise e (0 flat .. 1 open) out of it
  let layerY = [], layerE = [];
  const W3 = (k, x, y, z) => [x, layerY[k] + y * layerE[k], z];
  function solidAt(k, shape, at, color) {
    for (const q of shape) {
      const n = rotN(q.n);
      if (n[2] > 0.25) continue;
      const [px, py, z] = project(W3(k, at[0] + q.p[0], at[1] + q.p[1], at[2] + q.p[2]));
      const L = Math.max(0, -(n[0] * LIGHT[0] + n[1] * LIGHT[1] + n[2] * LIGHT[2]));
      plot(px, py, z, RAMP[Math.min(RAMP.length - 1, Math.floor((0.3 + 0.7 * L) * (RAMP.length - 1)))], color);
    }
  }
  function dotted(k, a, b, ch, color, step = 0.2) {
    const d = Math.hypot(b[0] - a[0], b[1] - a[1], b[2] - a[2]), n = Math.max(1, Math.round(d / step));
    for (let i = 0; i <= n; i++) {
      const u = i / n;
      const [px, py, z] = project(W3(k, a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u, a[2] + (b[2] - a[2]) * u));
      plot(px, py, z, ch, color);
    }
  }
  const lerp3 = (a, b, u) => [a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u, a[2] + (b[2] - a[2]) * u];
  function packetOn(k, a, b, u, c) {
    ["@", "*", "."].forEach((ch, d) => {
      const uu = u - d * 0.05;
      if (uu < 0) return;
      const [px, py, z] = project(W3(k, ...lerp3(a, b, uu)));
      plot(px, py, z, ch, c, true);
    });
  }

  let lastFrame = 0, visible = true;
  const tags = [];
  function tagAt(k, p, s, c, align = "center") {
    if (layerE[k] < 0.55) return;
    const [px, py] = project(W3(k, ...p));
    tags.push({ x: px, y: py + FS / 2 + 3, s, c, a: Math.min(1, (layerE[k] - 0.55) / 0.3), align });
  }

  function render(now) {
    const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
    S.pSmooth = S.pSmooth == null ? S.p : S.pSmooth + (S.p - S.pSmooth) * (reduce ? 1 : 0.16);
    const P = S.pSmooth;
    cam.ay = 0;
    cam.ax = -0.5 + (reduce ? 0 : Math.sin(now / 3600) * 0.04);   // looking down onto the plates, with a slow breath
    F = Math.min(Wpx / 6.1, Hpx / 4.0) * DIST;

    // open the layer in view, fold the rest: gaps widen around it
    layerE = Array.from({ length: N }, (_, k) => Math.exp(-((k - P) * (k - P)) / 0.3));
    const ys = [0];
    for (let k = 0; k < N - 1; k++) ys.push(ys[k] - (0.42 + 1.15 * (layerE[k] + layerE[k + 1])));
    const f = Math.min(N - 1, Math.max(0, P)), k0 = Math.floor(f), k1 = Math.min(N - 1, k0 + 1);
    const yc = ys[k0] + (ys[k1] - ys[k0]) * (f - k0);
    layerY = ys.map((y) => y - yc - 0.55);

    zbuf.fill(0); cell.fill(null); tags.length = 0;
    S.packets = S.packets.filter((pk) => now < pk.t0 + pk.dur + 400);

    for (let k = 0; k < N; k++) {
      const e = layerE[k], open = e > 0.08, on = e > 0.5;
      // the plate
      const plate = on ? COL.muted : COL.dim;
      for (const q of SH.outline) {
        if (q[2] !== -PD && e < 0.25) continue;    // folded: only the front edge
        const [px, py, z] = project([q[0], layerY[k], q[2]]);
        plot(px, py, z, q[2] === -PD ? (on ? "-" : "·") : q[2] === PD ? "·" : ":", plate);
      }
      const [lx, ly] = project([-PW, layerY[k], -PD]);
      tags.push({ x: lx - 8, y: ly, s: `0${k + 1} ${NAMES[k]}`, c: on ? COL.accent : COL.dim, a: 1, align: "right", plain: true });
      if (!open) continue;

      if (k === 0) {            // scout: every scored wallet, height by score; benched in rose
        for (const b of SH.bars) {
          for (let y = 0.1; y < b.h; y += 0.12) { const [px, py, z] = project(W3(k, b.x, y, b.z)); plot(px, py, z, ":", on ? COL.dim : COL.line2); }
          const [px, py, z] = project(W3(k, b.x, b.h, b.z));
          plot(px, py, z, b.off ? "x" : "o", b.off ? COL.rose : on ? COL.accent : COL.dim);
        }
        const ok = S.scored.filter((l) => !l.slipping && !l.inactive).length;
        if (S.scored.length) tagAt(k, [0, 1.6, 0], `${ok} COPYABLE · ${S.scored.length - ok} BENCHED`, COL.accent);
      } else if (k === 1) {     // pick: up to 3 traders feed one agent, one sleeve each
        const a = S.agents[0], ax = 1.6;
        SH.lt.forEach((x0, i) => {
          dotted(k, [x0 + 0.22, 0.3, 0], [ax - 0.22, 0.3, 0], "·", on ? COL.muted : COL.dim);
          solidAt(k, SH.sphere, [x0, 0.3, 0], on ? COL.text : COL.dim);
          const L = S.leaders[i];
          if (L) tagAt(k, [x0, i % 2 ? -0.05 : 0.68, 0], Echo.short(L.address), COL.muted);
        });
        solidAt(k, SH.cube, [ax, 0.3, 0], on ? COL.accent : COL.dim);
        if (a) tagAt(k, [ax, 0.68, 0], `${agentLabel(a)} · ${SH.lt.length} sleeve${SH.lt.length === 1 ? "" : "s"}`, COL.text);
      } else if (k === 2) {     // watch: traders; a live fill ripples out and sends a signal on
        dotted(k, [SH.lt[0], 0.3, 0], [1.6, 0.3, 0], "·", on ? COL.dim : COL.line2, 0.22);
        SH.lt.forEach((x0, i) => {
          const L = S.leaders[i];
          const hot = L && L.flashUntil > now;
          solidAt(k, SH.sphere, [x0, 0.3, 0], hot ? COL.accent : on ? COL.text : COL.dim);
          if (L && L.flashT0 && now - L.flashT0 < 1400) {
            const r = 0.25 + ((now - L.flashT0) / 1400) * 0.55;
            for (let t = 0; t < Math.PI * 2; t += 0.2) { const [px, py, z] = project(W3(k, x0 + r * Math.cos(t), 0.02, r * Math.sin(t))); plot(px, py, z, "o", COL.accent); }
          }
          if (L) tagAt(k, [x0, i % 2 ? -0.05 : 0.68, 0], hot && L.flashLabel ? L.flashLabel : Echo.short(L.address), hot ? COL.accent : COL.muted);
        });
        S.packets.forEach((pk) => {
          if (pk.kind !== "signal") return;
          const fr = (now - pk.t0) / pk.dur, x0 = SH.lt[pk.from] ?? SH.lt[0];
          if (fr >= 0 && fr <= 1) packetOn(k, [x0 + 0.25, 0.3, 0], [1.6, 0.3, 0], fr, pk.buy ? COL.accent : COL.rose);
        });
        tagAt(k, [1.75, 0.3, 0], "→ CHECK", COL.dim, "left");
      } else if (k === 3) {     // check: three gates on one line; signals stop at the middle one
        dotted(k, [-PW + 0.3, GATE_Y, 0], [PW - 0.3, GATE_Y, 0], "·", on ? COL.dim : COL.line2, 0.22);
        GATE_X.forEach((gx, g) => {
          for (const q of SH.gate) {
            const [px, py, z] = project(W3(k, gx + q[0], q[1], q[2]));
            const front = z < project(W3(k, gx, GATE_Y, 0))[2];
            plot(px, py, z, front ? "o" : "·", on ? (front ? COL.accent : COL.dim) : COL.line2);
          }
          tagAt(k, [gx, GATE_Y + GATE_R + 0.25, 0], Wpx < 560 ? ["FRESH", "NEAR", "CAPPED"][g] : GATE_NAMES[g], COL.accent);
        });
        S.packets.forEach((pk) => {
          const fr = (now - pk.t0) / pk.dur, c = pk.buy ? COL.accent : COL.rose;
          const a = [-PW + 0.3, GATE_Y, 0];
          if (pk.kind === "signal") {
            if (fr >= 0 && fr <= 1) packetOn(k, a, [GATE_X[1], GATE_Y, 0], fr, c);
            else if (fr > 1 && Math.floor(now / 90) % 2) { const [px, py, z] = project(W3(k, GATE_X[1], GATE_Y, 0)); plot(px, py, z, "x", COL.dim, true); }
          } else if (fr >= 0 && fr <= 1) packetOn(k, a, [PW - 0.3, GATE_Y, 0], fr, c);
        });
      } else if (k === 4) {     // trade: orders arrive at the agents' own accounts
        SH.la.forEach((x0, j) => {
          const a = S.agents[j];
          const hot = a && a.hotUntil > now;
          solidAt(k, SH.cube, [x0, 0.3, 0], hot ? COL.accent : on ? COL.accent : COL.dim);
          if (a) tagAt(k, [x0, j % 2 ? -0.05 : 0.68, 0], hot && a.last ? a.last : agentLabel(a), hot ? COL.accent : COL.text);
        });
        dotted(k, [-2.3, 0.3, 0], [SH.la[SH.la.length - 1], 0.3, 0], "·", on ? COL.dim : COL.line2, 0.22);
        tagAt(k, [-2.35, 0.3, 0], "CHECKED →", COL.dim, "right");
        S.packets.forEach((pk) => {
          if (pk.kind !== "trade") return;
          const fr = (now - pk.t0) / pk.dur, x0 = SH.la[pk.to] ?? SH.la[0];
          if (fr >= 0 && fr <= 1) packetOn(k, [-2.3, 0.3, 0], [x0 - 0.2, 0.3, 0], fr, pk.buy ? COL.accent : COL.rose);
        });
      } else {                  // exit: the agent inside its rules
        solidAt(k, SH.cube, [0, 0.3, 0], on ? COL.accent : COL.dim);
        const spin = now / 1300;
        for (let t = 0; t < Math.PI * 2; t += 0.08) {
          if (Math.cos((t - spin) * 3) < 0.15) continue;
          const [px, py, z] = project(W3(k, 0.55 * Math.cos(t), 0.3, 0.55 * Math.sin(t)));
          plot(px, py, z, "o", on ? COL.rose : COL.dim);
        }
        tagAt(k, [-0.75, 0.3, 0], "TRADER CLOSES → AGENT CLOSES", COL.text, "right");
        tagAt(k, [0.75, 0.3, 0], `STOP LOSS · TAKE PROFIT +${S.poolTp}%`, COL.rose, "left");
        tagAt(k, [0, 0.95, 0], "DAILY STOP → PAUSED TILL NEXT UTC DAY", COL.rose);
      }
    }

    // draw the character grid, one colour at a time
    ctx.clearRect(0, 0, Wpx, Hpx);
    ctx.font = `${FS}px ${fontFam}`; ctx.textBaseline = "top"; ctx.textAlign = "left";
    const byColor = {};
    for (let k = 0; k < cell.length; k++) if (cell[k]) (byColor[colr[k]] = byColor[colr[k]] || []).push(k);
    for (const c in byColor) {
      ctx.fillStyle = c;
      for (const k of byColor[c]) ctx.fillText(cell[k], (k % cols) * CW, Math.floor(k / cols) * CH);
    }
    for (const t of tags) {
      ctx.save(); ctx.globalAlpha = t.a; ctx.font = `${FS}px ${fontFam}`;
      const w = ctx.measureText(t.s).width + (t.plain ? 0 : 10);
      let bx = t.align === "right" ? t.x - w : t.align === "left" ? t.x : t.x - w / 2;
      bx = Math.max(2, Math.min(Wpx - w - 2, bx));
      if (!t.plain) { ctx.fillStyle = "rgba(15,17,15,.86)"; ctx.fillRect(bx, t.y - FS - 6, w, FS + 6); }
      ctx.fillStyle = t.c; ctx.fillText(t.s, bx + (t.plain ? 0 : 5), t.y - FS - 3 - (t.plain ? -FS / 2 : 0));
      ctx.restore();
    }
  }

  // scroll position -> layer index (continuous): the step whose middle crosses the reading line
  function readScroll() {
    if (!els.steps.length) return;
    const single = window.matchMedia && matchMedia("(max-width: 900px)").matches;
    const sb = els.sticky.getBoundingClientRect().bottom;
    const mid = single ? (Math.max(0, sb) + innerHeight) / 2 : innerHeight / 2;
    const c = els.steps.map((el) => { const r = el.getBoundingClientRect(); return r.top + r.height / 2; });
    let p = 0;
    if (mid <= c[0]) p = 0;
    else if (mid >= c[c.length - 1]) p = c.length - 1;
    else for (let k = 0; k < c.length - 1; k++) if (mid >= c[k] && mid < c[k + 1]) { p = k + (mid - c[k]) / (c[k + 1] - c[k]); break; }
    S.p = p;
    const on = Math.round(p);
    if (on !== S.on) { S.on = on; els.steps.forEach((el, k) => el.classList.toggle("on", k === on)); }
  }

  function loop(now) {
    requestAnimationFrame(loop);
    if (!visible || document.hidden || now - lastFrame < 45) return;
    lastFrame = now;
    readScroll();
    render(now);
  }

  // ------------------------------------------------------------ live lines (one per step)
  function ago(ms) {
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    return s < 60 ? s + "s" : s < 3600 ? Math.floor(s / 60) + "m" : s < 172800 ? Math.floor(s / 3600) + "h" : Math.floor(s / 86400) + "d";
  }
  function liveLine(k) {
    if (k === 0) {
      if (!S.scored.length) return "Loading the scout's scores…";
      const ok = S.scored.filter((l) => !l.slipping && !l.inactive).length;
      return `Now: ${ok} of ${S.scored.length} scored traders are copyable`;
    }
    if (k === 1) {
      if (!S.realAgents) return "Agents are previews until launch";
      return `Now: ${S.liveAgents} live agent${S.liveAgents === 1 ? "" : "s"} copying ${S.followedCount} trader${S.followedCount === 1 ? "" : "s"}`;
    }
    if (k === 2) {
      const x = tapeView()[0];
      return x ? `Latest fill: ${x.dir} ${x.coin} ${money(x.usd)} · ${Echo.short(x.leader)} · ${ago(x.t)} ago` : "Waiting for the next trader fill…";
    }
    if (k === 3) return "Balanced profile: 5x max leverage · 10% of equity per position";
    if (k === 4) {
      const e = S.echoes.find((x) => !x.preview);
      return e ? `Latest agent fill: ${e.side} ${e.coin} ${money(e.usd)} · Agent #${e.id} · ${ago(e.t)} ago` : "Waiting for the next agent fill…";
    }
    return `Pool take profit +${S.poolTp}% · daily stop −3% / −6% / −12% by profile`;
  }
  function renderLive() { (els.lives || []).forEach((el, k) => { if (el) el.textContent = liveLine(k); }); }

  function renderLogs() {
    const tape = tapeView();
    els.tape.innerHTML = tape.length
      ? tape.map((x) => `<li><span class="${/LONG|BUY|CLOSE S/.test(x.dir) ? "up" : "down"}">${x.dir}</span> ${Echo.esc(x.coin)} ${money(x.usd)}
          <span class="muted">· ${Echo.short(x.leader)} · ${x.n > 1 ? x.n + " fills · " : ""}${ago(x.t)} ago</span></li>`).join("")
      : `<li class="muted">Waiting for the first fill…</li>`;
    els.echo.innerHTML = S.echoes.length
      ? S.echoes.map((e) => `<li><span class="${/LONG|BUY/.test(e.side) ? "up" : "down"}">${e.side}</span> ${Echo.esc(e.coin)} ${money(e.usd)}
          <span class="muted">· ${e.preview ? Echo.esc(e.agent) : `<a href="/agent/${e.id}">Agent #${e.id}</a>`} · ${ago(e.t)}${e.preview ? " · preview" : ""}</span></li>`).join("")
      : `<li class="muted">Agent fills appear here as they happen.</li>`;
  }

  // ------------------------------------------------------------ boot
  let els = {};
  window.EchoFloor = {
    async mount(root) {
      cv = root.querySelector("canvas");
      ctx = cv.getContext("2d");
      els = {
        tape: document.getElementById("floorTape"), echo: document.getElementById("floorEchoes"),
        stat: document.getElementById("floorStat"), rate: document.getElementById("floorRate"),
        count: document.getElementById("floorCount"),
        sticky: root.closest(".floorsticky") || root,
        steps: [...document.querySelectorAll("#floorSteps .floorstep")],
      };
      els.lives = els.steps.map((el) => el.querySelector(".floorlive span:last-child"));
      readColors(); size(); buildScene();
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { readColors(); size(); });
      window.addEventListener("resize", () => size());
      if ("IntersectionObserver" in window) new IntersectionObserver((es) => { visible = es[0].isIntersecting; }).observe(cv);
      renderLive();
      renderLogs();
      requestAnimationFrame(loop);

      let lastCount = 0, rate = 0;
      setInterval(() => {
        rate = S.tradeCount - lastCount; lastCount = S.tradeCount;
        if (els.stat) els.stat.textContent = S.status === "live" ? "LIVE FROM HYPERLIQUID" : S.status.toUpperCase();
        if (els.rate) els.rate.textContent = S.status === "live" ? `${rate} MARKET TRADES/S` : "";
      }, 1000);
      setInterval(() => { renderLogs(); renderLive(); }, 15000);

      // Traders shown: the ones live agents actually copy first, then the top-scored to fill 3 slots.
      let scored = [];
      try {
        scored = await Echo.api("/leaders");
      } catch (_) {
        S.status = "keeper offline";
        return;
      }
      S.scored = scored;
      if (els.count) els.count.textContent = `${scored.filter((l) => !l.slipping && !l.inactive).length} TRADERS COPYABLE`;
      const byAddr = {};
      scored.forEach((l) => { byAddr[l.address.toLowerCase()] = l; });
      const followed = [];
      const quiet = new Set(); // followed leaders that are idle or failing checks
      try {
        (await Echo.api("/agents")).filter((a) => a.status === "Live").sort((x, y) => y.id - x.id).forEach((a) => {
          (a.leaders || []).forEach((x) => { x = x.toLowerCase(); if (!followed.includes(x)) followed.push(x); });
          (a.leaderInfo || []).forEach((li) => { if (li.inactive || li.slipping) quiet.add(li.address.toLowerCase()); });
        });
      } catch (_) {}
      S.followedCount = followed.length;
      const active = followed.filter((a) => !quiet.has(a));
      const picks = active.slice(0, 3).map((a) => ({ ...(byAddr[a] || {}), address: a, followed: true }));
      for (const l of scored) {
        if (picks.length >= 3) break;
        const a = l.address.toLowerCase();
        if (!l.slipping && !l.inactive && !picks.some((p) => p.address === a)) picks.push({ ...l, address: a });
      }
      for (const a of followed) {
        if (picks.length >= 3) break;
        if (!picks.some((p) => p.address === a)) picks.push({ ...(byAddr[a] || {}), address: a, followed: true });
      }
      // Tape: every followed leader plus the top active scored wallets.
      S.tapeLeaders = [...new Set([...followed, ...picks.map((p) => p.address),
        ...scored.filter((l) => !l.slipping && !l.inactive).slice(0, 10).map((l) => l.address.toLowerCase())])].slice(0, 16);
      S.leaders = picks.map((l) => ({ ...l, book: null, flashUntil: 0 }));
      buildScene();
      renderLive();
      try {
        const mids = await info({ type: "allMids" });
        for (const [k, v] of Object.entries(mids)) S.mids[k] = Number(v);
      } catch (_) {}
      await checkRealAgents();
      await Promise.all([...S.leaders.map(loadBook), seedTape(S.tapeLeaders)]);
      setInterval(checkRealAgents, 60000); // newly deployed agents show up without a reload
      connect();
      setInterval(() => S.leaders.forEach(loadBook), 60000);
    },
  };
})();

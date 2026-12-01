// "The floor": how an agent trades, as a live 3D ASCII scene plus a six-step walkthrough.
//   · left: the scout's scored wallets (a cloud) and the traders live agents copy (spheres)
//   · middle: the three gates every signal passes (fresh trade · within 2% of entry · sized + capped)
//   · right: live agents (cubes), each wrapped in its exit rules
// Motion is driven by real data: a trader's live fill on Hyperliquid sends a signal into the gates,
// a real agent fill (keeper feed) travels all the way through to that agent. The steps on the right
// explain each stage and show a live number for it. Agents are shown by number only.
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
  const STEP_MS = 8000;

  // ------------------------------------------------------------ the six steps
  const STEPS = [
    { title: "Scout", head: "The scout scores every wallet.",
      body: "Every 3 hours the scout re-scores Hyperliquid's top perps traders on 30-day return, drawdown, activity, consistency and copyability. Wallets that trade mostly spot or HIP-3, or open fewer than 10 copyable trades a week, are benched.",
      lit: ["cloud", "leaders"], ay: -0.55, ax: 0.3 },
    { title: "Pick", head: "You choose who it copies.",
      body: "Deploying an agent means picking 1–3 scored traders and a risk profile. The agent splits its equity into one sleeve per trader, and its holder can swap traders later.",
      lit: ["leaders", "agents", "wires"], ay: -0.3, ax: 0.24 },
    { title: "Watch", head: "It hears every fill.",
      body: "The keeper subscribes to each trader's fills on Hyperliquid's live feed. When a trader opens, adds, trims or closes, every agent copying them is re-checked right away.",
      lit: ["leaders", "wires"], ay: -0.12, ax: 0.2 },
    { title: "Check", head: "Every signal passes three gates.",
      body: "It opens only on a trader's fresh trade, never an old position, and only while the price is within 2% of the trader's entry, so it doesn't chase. The size matches the trader's exposure on that sleeve, then the risk profile caps leverage, size per position and total exposure. Orders under $10 are skipped.",
      lit: ["gates"], ay: 0.1, ax: 0.16 },
    { title: "Trade", head: "The agent places the order itself.",
      body: "Each agent trades from its own Hyperliquid account through a trade-only API key: it can place orders but never withdraw. Every fill is public, and shows on the agent's terminal.",
      lit: ["agents", "wires"], ay: 0.3, ax: 0.22 },
    { title: "Exit", head: "It knows when to get out.",
      body: "When the trader trims or closes, the agent follows. A stop loss, take profit or agent-wide target can close earlier, and pool agents bank wins at +8%. A daily stop closes everything and pauses the agent until the next UTC day. Holders can change any of it in chat.",
      lit: ["agents", "shields"], ay: 0.5, ax: 0.28 },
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
    step: 0,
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
    if (!S.realAgents || ev.type !== "fill") return;
    pushEcho({ id: ev.agentId, side: ev.side, coin: ev.coin, usd: ev.notional, leader: ev.leader, t: ev.time || Date.now(), preview: false });
    if (!live) return;
    const j = S.agents.findIndex((x) => x.id === ev.agentId);
    if (j < 0) return;
    const a = S.agents[j];
    a.hotUntil = performance.now() + 2600;
    a.last = `${ev.side} ${ev.coin} ${money(ev.notional)}`;
    const i = S.leaders.findIndex((l) => l.address === (ev.leader || "").toLowerCase());
    trade(i, j, ev.side !== "SHORT" && ev.side !== "SELL", a.last);
  });

  // ------------------------------------------------------------ 3D ASCII renderer
  const RAMP = ".:-=+*#@";
  const LIGHT = (() => { const v = [-0.45, 0.65, -0.62]; const n = Math.hypot(...v); return v.map((x) => x / n); })();
  const SHIFT = 0.45;   // the scene's centre sits a little right of x=0 (the cloud reaches further left)
  const G = { cloud: [], leaders: [], gates: [], agents: [], shields: [], wires: [] };
  const POS = { leaders: [], agents: [] };
  const GATE_X = [-1.25, 0, 1.25];
  const GATE_NAMES = ["FRESH TRADE", "WITHIN 2%", "SIZED + CAPPED"];
  const LEADER_X = -3.05, AGENT_X = 3.05, GATE_R = 1.15;
  const IN = [GATE_X[0] - 0.55, 0, 0], OUT = [GATE_X[2] + 0.55, 0, 0];

  const ys = (n) => (n <= 1 ? [0] : n === 2 ? [0.75, -0.75] : [1.35, 0, -1.35]);
  function sphere(c, R, step) {
    const out = [];
    for (let t = step / R / 2; t < Math.PI; t += step / R) {
      const st = Math.sin(t);
      for (let s = 0; s < Math.PI * 2; s += step / R / Math.max(0.25, st)) {
        const n = [st * Math.cos(s), Math.cos(t), st * Math.sin(s)];
        out.push({ p: [c[0] + R * n[0], c[1] + R * n[1], c[2] + R * n[2]], n });
      }
    }
    return out;
  }
  function cube(c, h, step) {
    const out = [];
    for (let a = -h; a <= h + 1e-6; a += step) for (let b = -h; b <= h + 1e-6; b += step) {
      out.push({ p: [c[0] + a, c[1] + b, c[2] - h], n: [0, 0, -1] }, { p: [c[0] + a, c[1] + b, c[2] + h], n: [0, 0, 1] },
        { p: [c[0] - h, c[1] + a, c[2] + b], n: [-1, 0, 0] }, { p: [c[0] + h, c[1] + a, c[2] + b], n: [1, 0, 0] },
        { p: [c[0] + a, c[1] + h, c[2] + b], n: [0, 1, 0] }, { p: [c[0] + a, c[1] - h, c[2] + b], n: [0, -1, 0] });
    }
    return out;
  }
  function buildScene() {
    const ly = ys(Math.max(1, S.leaders.length || 3)), ay = ys(Math.max(1, S.agents.length));
    POS.leaders = ly.map((y) => [LEADER_X, y, 0]);
    POS.agents = ay.map((y) => [AGENT_X, y, 0]);
    G.leaders = POS.leaders.map((c) => sphere(c, 0.24, 0.05));
    G.agents = POS.agents.map((c) => cube(c, 0.2, 0.045));
    G.shields = POS.agents.map((c) => {   // a halo facing the viewer
      const out = [];
      for (let t = 0; t < Math.PI * 2; t += 0.09) for (const dr of [0]) {
        const n = [Math.cos(t), Math.sin(t), -0.6];
        out.push({ p: [c[0] + (0.42 + dr) * Math.cos(t), c[1] + (0.42 + dr) * Math.sin(t), c[2]], n, t });
      }
      return out;
    });
    G.gates = GATE_X.map((x) => {   // a thin ring the trade passes through
      const out = [];
      for (let a = 0; a < Math.PI * 2; a += 0.06) out.push({ p: [x, GATE_R * Math.cos(a), GATE_R * Math.sin(a)] });
      return out;
    });
    // one pipeline: each trader feeds a shared trunk through the gates, which fans out to the agents
    const dots = (a, b) => { const n = Math.max(2, Math.round(Math.hypot(b[0] - a[0], b[1] - a[1]) / 0.2)); return Array.from({ length: n }, (_, k) => ({ p: [a[0] + ((b[0] - a[0]) * k) / n, a[1] + ((b[1] - a[1]) * k) / n, 0] })); };
    G.wires = [...POS.leaders.map((a) => dots(a, IN)), dots(IN, OUT), ...POS.agents.map((b) => dots(OUT, b))].flat();
    // the scout's cloud: every scored wallet, top scores closest; benched ones in rose
    const list = S.scored.slice(0, 48);
    G.cloud = list.map((l, k) => {
      const a = k * 2.399963, r = 0.35 + 1.55 * Math.sqrt((k + 0.5) / Math.max(list.length, 1));
      const off = !!(l.slipping || l.inactive);
      return { p: [-4.6 - (off ? 0.5 : 0) - 0.35 * Math.sin(k * 1.7), r * Math.sin(a) * 0.95, r * Math.cos(a) * 1.15],
        ch: (l.score || 0) >= 70 ? "@" : (l.score || 0) >= 50 ? "*" : "+", off };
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

  const cam = { ay: STEPS[0].ay, ax: STEPS[0].ax };
  const lit = {};
  let F = 1, DIST = 9.5;
  function project(p) {
    const x0 = p[0] + SHIFT, cy = Math.cos(cam.ay), sy = Math.sin(cam.ay), cx = Math.cos(cam.ax), sx = Math.sin(cam.ax);
    const x1 = x0 * cy + p[2] * sy, z1 = -x0 * sy + p[2] * cy;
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
  function solid(pts, color, glow) {
    for (const q of pts) {
      const [px, py, z] = project(q.p);
      const n = rotN(q.n);
      if (n[2] > 0.25) continue;                       // facing away
      const L = Math.max(0, -(n[0] * LIGHT[0] + n[1] * LIGHT[1] + n[2] * LIGHT[2]));
      const idx = Math.min(RAMP.length - 1, Math.floor((0.3 + 0.7 * L) * (RAMP.length - 1) * (glow || 1)));
      plot(px, py, z, RAMP[idx], color);
    }
  }
  function dim(name, color) { return lit[name] ? color : COL.dim; }

  function packetPoint(pk, u) {
    const a = pk.from >= 0 && POS.leaders[pk.from] ? POS.leaders[pk.from] : IN;
    const b = POS.agents[pk.to] || [AGENT_X, 0, 0];
    const pts = [a, IN, OUT, b], seg = [];
    let total = 0;
    for (let k = 0; k < 3; k++) { const d = Math.hypot(pts[k + 1][0] - pts[k][0], pts[k + 1][1] - pts[k][1]); seg.push(d); total += d; }
    let d = u * total;
    for (let k = 0; k < 3; k++) {
      if (d <= seg[k] || k === 2) { const f = seg[k] ? Math.min(1, d / seg[k]) : 0; return [pts[k][0] + (pts[k + 1][0] - pts[k][0]) * f, pts[k][1] + (pts[k + 1][1] - pts[k][1]) * f, 0]; }
      d -= seg[k];
    }
    return b;
  }
  // how far along a trader's path the middle gate is (where signals stop)
  function gateU(pk) {
    const a = pk.from >= 0 && POS.leaders[pk.from] ? POS.leaders[pk.from] : IN;
    const b = POS.agents[pk.to] || [AGENT_X, 0, 0];
    const s1 = Math.hypot(IN[0] - a[0], IN[1] - a[1]), s2 = OUT[0] - IN[0], s3 = Math.hypot(b[0] - OUT[0], b[1] - OUT[1]);
    return (s1 + (GATE_X[1] - IN[0])) / (s1 + s2 + s3);
  }

  let lastFrame = 0, visible = true;
  const labels = [];
  function render(now) {
    const st = STEPS[S.step];
    // one steady view with a slow sway; the steps light up parts of the scene instead of moving it
    const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
    cam.ay = 0.36 + (reduce ? 0 : Math.sin(now / 3200) * 0.07);
    cam.ax = 0.16;
    Object.keys(G).forEach((k) => (lit[k] = st.lit.includes(k)));

    F = Math.min(Wpx / (Wpx < 600 ? 9.2 : 10.4), Hpx / 5.9) * DIST;
    zbuf.fill(0); cell.fill(null);

    // the pipeline, faint unless this step is about it
    G.wires.forEach((q) => { const [px, py, z] = project(q.p); plot(px, py, z, "·", lit.wires ? COL.muted : COL.dim); });
    // the scout's cloud, only on its own step
    if (lit.cloud) G.cloud.forEach((q) => { const [px, py, z] = project(q.p); plot(px, py, z, q.ch, q.off ? COL.rose : COL.accent); });
    // gates: thin rings, front half solid
    G.gates.forEach((g, k) => g.forEach((q) => {
      const [px, py, z] = project(q.p);
      const front = z < project([GATE_X[k], 0, 0])[2];
      if (lit.gates) plot(px, py, z, front ? "o" : "·", front ? COL.accent : COL.dim);
      else if (front) plot(px, py, z, "·", COL.dim);
    }));
    G.leaders.forEach((g, i) => {
      const L = S.leaders[i];
      const hot = L && L.flashUntil > now;
      solid(g, hot ? COL.accent : dim("leaders", COL.text));
    });
    G.agents.forEach((g, j) => {
      const a = S.agents[j];
      const hot = a && a.hotUntil > now;
      solid(g, hot ? COL.accent : dim("agents", COL.accent));
    });
    if (lit.shields) {
      const spin = now / 1100;
      G.shields.forEach((g) => g.forEach((q) => {
        if (Math.cos((q.t - spin) * 3) < 0.2) return;
        const [px, py, z] = project(q.p);
        plot(px, py, z, "o", COL.rose);
      }));
    }

    // packets: signals stop at the gates, trades go through
    S.packets = S.packets.filter((pk) => now < pk.t0 + pk.dur + 300);
    labels.length = 0;
    S.packets.forEach((pk) => {
      const f = (now - pk.t0) / pk.dur;
      if (f < 0) return;
      const upto = pk.upto == null ? gateU(pk) : pk.upto;
      const u = Math.min(f, 1) * upto;
      const c = pk.buy ? COL.accent : COL.rose;
      const trail = ["@", "*", "."];
      const fade = pk.kind === "signal" && f > 1;   // the signal blinks out at the gate
      if (fade) {
        const [px, py, z] = project(packetPoint(pk, upto));
        if (Math.floor(now / 90) % 2) plot(px, py, z, "x", COL.dim, true);
        return;
      }
      if (f > 1) return;
      trail.forEach((ch, d) => {
        const uu = u - d * 0.03;
        if (uu < 0) return;
        const [px, py, z] = project(packetPoint(pk, uu));
        plot(px, py, z, ch, c, true);
      });
      if (pk.label && f > 0.55) labels.push({ p: packetPoint(pk, u), s: pk.label, c });
    });

    // draw the character grid, one colour at a time
    ctx.clearRect(0, 0, Wpx, Hpx);
    ctx.font = `${FS}px ${fontFam}`; ctx.textBaseline = "top"; ctx.textAlign = "left";
    const byColor = {};
    for (let k = 0; k < cell.length; k++) if (cell[k]) (byColor[colr[k]] = byColor[colr[k]] || []).push(k);
    for (const c in byColor) {
      ctx.fillStyle = c;
      for (const k of byColor[c]) ctx.fillText(cell[k], (k % cols) * CW, Math.floor(k / cols) * CH);
    }

    // labels
    const tag = (s, x, y, c, align) => {
      ctx.font = `${FS}px ${fontFam}`;
      const w = ctx.measureText(s).width + 10;
      const bx = align === "right" ? x - w : align === "center" ? x - w / 2 : x;
      ctx.fillStyle = "rgba(15,17,15,.86)"; ctx.fillRect(bx, y - 2, w, FS + 6);
      ctx.fillStyle = c; ctx.fillText(s, bx + 5, y + 1);
    };
    if (lit.gates) GATE_X.forEach((x, k) => {
      const [px, py] = project([x, GATE_R + 0.32, 0]);
      tag(GATE_NAMES[k], px, py - FS, COL.accent, "center");
    });
    POS.leaders.forEach((p, i) => {
      const L = S.leaders[i];
      const [px, py] = project([p[0], p[1] - 0.4, 0]);
      if (!L) { tag("loading…", px, py, COL.dim, "center"); return; }
      const hot = L.flashUntil > now;
      tag(hot && L.flashLabel ? L.flashLabel : Echo.short(L.address), px, py, hot ? COL.accent : lit.leaders ? COL.text : COL.muted, "center");
      if (lit.leaders && !lit.wires && !hot) {
        const tp = topPosition(L);
        const sub = tp ? `${tp.coin} ${tp.exp >= 0 ? "long" : "short"} ${Math.abs(tp.exp).toFixed(1)}x` : L.book ? "flat" : "";
        if (sub) tag(sub, px, py + FS + 6, tp ? (tp.exp >= 0 ? COL.accent : COL.rose) : COL.dim, "center");
      }
    });
    POS.agents.forEach((p, j) => {
      const a = S.agents[j];
      if (!a) return;
      const [px, py] = project([p[0], p[1] - 0.4, 0]);
      const hot = a.hotUntil > now;
      tag(agentLabel(a), px, py, hot ? COL.accent : lit.agents ? COL.text : COL.muted, "center");
    });
    if (lit.cloud && G.cloud.length) {
      const [px, py] = project([-4.7, 2.1, 0]);
      const ok = S.scored.filter((l) => !l.slipping && !l.inactive).length;
      tag(`${ok} COPYABLE · ${S.scored.length - ok} BENCHED`, px, py - FS, COL.accent, "center");
    }
    labels.forEach((l) => { const [px, py] = project(l.p); tag(l.s, px, py - FS - 10, l.c, "center"); });
  }

  function loop(now) {
    requestAnimationFrame(loop);
    if (!visible || document.hidden || now - lastFrame < 55) return;
    lastFrame = now;
    render(now);
    if (autoplay && now - stepAt > STEP_MS) setStep((S.step + 1) % STEPS.length, false);
    if (autoplay && els.tabs[S.step]) els.tabs[S.step].style.setProperty("--fill", Math.min(1, (now - stepAt) / STEP_MS).toFixed(3));
  }

  // ------------------------------------------------------------ steps + live lines
  let autoplay = true, stepAt = 0;
  function setStep(k, byUser) {
    S.step = k; stepAt = performance.now();
    if (byUser) autoplay = false;
    els.tabs.forEach((b, i) => { b.setAttribute("aria-selected", i === k ? "true" : "false"); b.tabIndex = i === k ? 0 : -1; b.style.setProperty("--fill", autoplay ? 0 : i === k ? 1 : 0); });
    const st = STEPS[k];
    if (els.head) els.head.textContent = st.head;
    if (els.body) els.body.textContent = st.body;
    renderLive();
  }
  function ago(ms) {
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    return s < 60 ? s + "s" : s < 3600 ? Math.floor(s / 60) + "m" : s < 172800 ? Math.floor(s / 3600) + "h" : Math.floor(s / 86400) + "d";
  }
  function liveLine() {
    const k = S.step;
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
  function renderLive() { if (els.live) els.live.textContent = liveLine(); }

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
        tabs: [...document.querySelectorAll("#floorSteps [role=tab]")],
        head: document.getElementById("floorHead"), body: document.getElementById("floorBody"), live: document.getElementById("floorLive"),
      };
      readColors(); size(); buildScene();
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { readColors(); size(); });
      window.addEventListener("resize", () => size());
      if ("IntersectionObserver" in window) new IntersectionObserver((es) => { visible = es[0].isIntersecting; }).observe(cv);
      els.tabs.forEach((b, i) => {
        b.addEventListener("click", () => setStep(i, true));
        b.addEventListener("keydown", (e) => {
          const d = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowUp" ? -1 : 0;
          if (!d) return;
          e.preventDefault();
          const n = (S.step + d + STEPS.length) % STEPS.length;
          setStep(n, true); els.tabs[n].focus();
        });
      });
      if (window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches) autoplay = false;
      setStep(0, false);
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

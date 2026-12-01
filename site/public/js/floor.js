// "The floor": how an agent trades, as one ASCII flow you scroll through, drawn like "The loop" below:
// scout · pick · watch · check · trade · exit. The step being read lights up and plays; the rest stays dim.
// Motion is driven by real data too: a trader's live fill on Hyperliquid sends a signal (it stops at the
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

  // ------------------------------------------------------------ 2D ASCII diagram, in the loop's visual language
  // One flow, scout → pick → watch → check → trade → exit, drawn as boxes, ASCII faces and dotted paths that
  // coins travel along (same palette, type and packets as "The loop" below). The step being read lights up;
  // the rest stays dim. Live trader fills and real agent fills send their own packets through it.
  const MINT = [143, 240, 212], TEXT = [236, 231, 218], ROSE = [232, 163, 160], DIM = [93, 98, 92], LINE = [58, 63, 59], AMBER = [240, 212, 143];
  const rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${a})`;
  const GATE_NAMES = ["FRESH TRADE", "NEAR ITS ENTRY", "SIZED + CAPPED"];
  const WIDE = {
    VW: 1000, VH: 690,
    scout: [170, 150, 270, 190], traders: [[480, 95], [480, 150], [480, 205]], gx: [705, 525, 345], gy: 360, gw: 150, gh: 66,
    agents: [[310, 585], [430, 585], [550, 585]], exit: [835, 585, 290, 140],
    pick: (i, T) => [[305, 150], [390, 150], [390, T[1]], [462, T[1]]],
    feed: (i, T) => [[500, T[1]], [625, T[1]], [625, 150], [880, 150], [880, 360], [790, 360]],
    gates: [[790, 360], [250, 360]],
    toAgent: (A) => [[250, 360], [250, 490], [A[0], 490], [A[0], 553]],
    out: [[595, 585], [690, 585]],
    tags: { scout: [40, 40, "left"], pick: [480, 52], watch: [752, 136], check: [525, 306], trade: [430, 650], exit: [835, 500] },
  };
  const TALL = {
    VW: 480, VH: 600,
    scout: [120, 100, 200, 130], traders: [[330, 60], [330, 100], [330, 140]], gx: [370, 240, 110], gy: 265, gw: 104, gh: 54,
    agents: [[140, 420], [240, 420], [340, 420]], exit: [240, 548, 420, 90],
    pick: (i, T) => [[220, 100], [270, 100], [270, T[1]], [316, T[1]]],
    feed: (i, T) => [[344, T[1]], [440, T[1]], [440, 265], [425, 265]],
    gates: [[425, 265], [50, 265]],
    toAgent: (A) => [[50, 265], [50, 360], [A[0], 360], [A[0], 392]],
    out: [[240, 456], [240, 500]],
    tags: { scout: [20, 22, "left"], pick: [330, 26], watch: [440, 196, "right"], check: [240, 222], trade: [470, 420, "right"], exit: [240, 488] },
  };
  let Lo = WIDE, sc = 1, ox = 0, oy = 0, Wpx = 0, Hpx = 0, fontFam = "'IBM Plex Mono', ui-monospace, monospace";
  const SH = {};
  function buildScene() {
    // scout: one bar per scored wallet, height by score, benched ones in rose
    SH.bars = S.scored.slice(0, 36).map((l) => ({ h: Math.max(0.12, Math.min(1, ((l.score || 0) - 30) / 60)), off: !!(l.slipping || l.inactive) }));
  }
  function readColors() { fontFam = "'IBM Plex Mono', ui-monospace, monospace"; }
  function size() {
    const r = cv.getBoundingClientRect(), dpr = Math.min(2, window.devicePixelRatio || 1);
    Wpx = Math.max(200, r.width); Hpx = Math.max(160, r.height);
    cv.width = Math.round(Wpx * dpr); cv.height = Math.round(Hpx * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    Lo = Wpx / Hpx < 1.12 ? TALL : WIDE;
    sc = Math.min((Wpx - 16) / Lo.VW, (Hpx - 40) / Lo.VH);
    ox = (Wpx - Lo.VW * sc) / 2; oy = (Hpx - 28 - Lo.VH * sc) / 2;
  }
  const X = (x) => ox + x * sc, Y = (y) => oy + y * sc;
  const fs = (n) => Math.max(8, n * sc * (Lo === TALL ? 1.18 : 1));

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
  const join = (...ps) => ps.reduce((out, p) => out.concat(out.length ? p.slice(1) : p), []);
  function dotted(path, col, a, on) {
    const m = measure(path), step = 7 / sc;
    ctx.fillStyle = rgba(col, a);
    for (let d = 0; d <= m.len; d += step) {
      const [x, y] = at(m, d / m.len);
      ctx.fillRect(X(x) - 0.8, Y(y) - 0.8, on ? 1.9 : 1.5, on ? 1.9 : 1.5);
    }
  }
  function txt(str, x, y, size, col, a, align, weight) {
    ctx.font = `${weight || 400} ${size}px ${fontFam}`;
    ctx.textAlign = align || "center"; ctx.textBaseline = "middle";
    ctx.fillStyle = rgba(col, a);
    ctx.fillText(str, X(x), Y(y));
  }
  function box(cx, cy, w, h, col, a) {
    ctx.strokeStyle = rgba(col, a); ctx.lineWidth = 1;
    ctx.strokeRect(Math.round(X(cx - w / 2)) + 0.5, Math.round(Y(cy - h / 2)) + 0.5, Math.round(w * sc), Math.round(h * sc));
  }

  // packets: each one rides a path; `stop` (0..1) ends it early with an x (stopped at a gate)
  const demo = [];
  function send(path, glyph, col, dur, delay, stop, label) {
    demo.push({ m: measure(path), glyph, col, dur, t0: performance.now() + (delay || 0), stop: stop == null ? 1 : stop, label });
  }
  const traderPos = (i) => Lo.traders[Math.max(0, Math.min(Lo.traders.length - 1, i))];
  const signalPath = (i) => { const T = traderPos(i); return join(Lo.feed(i, T), Lo.gates); };
  const tradePath = (i, j) => { const T = traderPos(i), A = Lo.agents[Math.max(0, Math.min(2, j))]; return join(Lo.feed(i, T), Lo.gates, Lo.toAgent(A)); };
  const gateStop = (path, g) => {   // fraction of a signal path at gate g's centre
    const m = measure(path), feedLen = measure(Lo.feed(0, traderPos(0))).len, gl = Math.abs(Lo.gates[0][0] - Lo.gx[g]);
    return Math.min(1, (feedLen + gl) / m.len);
  };

  // what each step shows on its own, so every step moves even between real fills
  let lastSpawn = 0, lastStep = -1;
  function spawn(k, now) {
    lastSpawn = now; lastStep = k;
    if (k === 1) Lo.traders.forEach((T, i) => send(Lo.pick(i, T), "·", MINT, 900, i * 220));
    if (k === 2) Lo.traders.forEach((T, i) => { S.leaders[i] && (S.leaders[i].demoRing = now + i * 380); send(Lo.feed(i, T), "@", i === 1 ? ROSE : MINT, 1500, 200 + i * 380); });
    if (k === 3) {
      const p = signalPath(0);
      send(p, "@", MINT, 2300, 0, 1, "COPY");
      send(signalPath(1), "@", ROSE, 2100, 650, gateStop(signalPath(1), 1), "PRICE ALREADY MOVED");
    }
    if (k === 4) Lo.agents.forEach((A, j) => send(Lo.toAgent(A), "›", MINT, 1300, j * 260));
    if (k === 5) [0, 1].forEach((n) => send(Lo.out, "‹", n ? ROSE : MINT, 900, n * 700));
  }

  let lastFrame = 0, visible = true;
  function render(now) {
    const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
    S.pSmooth = S.pSmooth == null ? S.p : S.pSmooth + (S.p - S.pSmooth) * (reduce ? 1 : 0.18);
    const P = S.pSmooth, k = Math.round(P);
    const w = (i) => Math.max(0, Math.min(1, 1 - Math.abs(P - i) * 1.6));      // how lit step i is
    const al = (i, lo = 0.16) => lo + (1 - lo) * w(i);
    if (!reduce && (k !== lastStep || now - lastSpawn > 2900)) spawn(k, now);
    ctx.clearRect(0, 0, Wpx, Hpx);

    // step tags
    const NAMES = ["01 SCOUT", "02 PICK", "03 WATCH", "04 CHECK", "05 TRADE", "06 EXIT"];
    ["scout", "pick", "watch", "check", "trade", "exit"].forEach((key, i) => {
      const [x, y, a] = Lo.tags[key];
      txt(NAMES[i], x, y, fs(10.5), w(i) > 0.5 ? MINT : DIM, 0.45 + 0.55 * w(i), a || "center", 600);
    });

    // paths
    Lo.traders.forEach((T, i) => dotted(Lo.pick(i, T), MINT, 0.1 + 0.4 * w(1), w(1) > 0.5));
    Lo.traders.forEach((T, i) => dotted(Lo.feed(i, T), TEXT, 0.08 + 0.36 * Math.max(w(2), w(3) * 0.6), w(2) > 0.5));
    dotted(Lo.gates, MINT, 0.1 + 0.4 * w(3), w(3) > 0.5);
    Lo.agents.forEach((A) => dotted(Lo.toAgent(A), MINT, 0.08 + 0.4 * w(4), w(4) > 0.5));
    dotted(Lo.out, ROSE, 0.1 + 0.45 * w(5), w(5) > 0.5);

    // 01 scout: the scored wallets as bars, a scan line sweeping them while the step is read
    const [sx, sy, sw, sh] = Lo.scout;
    box(sx, sy, sw, sh, w(0) > 0.5 ? MINT : LINE, w(0) > 0.5 ? 0.6 : 1);
    const bars = SH.bars && SH.bars.length ? SH.bars : Array.from({ length: 24 }, (_, i) => ({ h: 0.3 + 0.5 * Math.abs(Math.sin(i * 1.7)), off: i % 9 === 4 }));
    const bw = (sw - 30) / bars.length, scan = (now % 2600) / 2600;
    bars.forEach((b, i) => {
      const bx = sx - sw / 2 + 15 + bw * (i + 0.5), top = sy + sh / 2 - 34 - b.h * (sh - 64);
      const lit = w(0) > 0.5 && Math.abs(i / bars.length - scan) < 0.04;
      for (let y = sy + sh / 2 - 34; y > top; y -= 9) txt(":", bx, y, fs(9), b.off ? ROSE : lit ? MINT : DIM, al(0, 0.35) * (lit ? 1 : 0.7));
      txt(b.off ? "x" : "o", bx, top - 4, fs(11), b.off ? ROSE : MINT, al(0, 0.3), "center", 600);
    });
    const ok = S.scored.filter((l) => !l.slipping && !l.inactive).length;
    txt(S.scored.length ? `${ok} COPYABLE · ${S.scored.length - ok} BENCHED` : "SCORING…", sx, sy + sh / 2 - 14, fs(9.5), w(0) > 0.5 ? TEXT : DIM, 0.9);

    // 02/03 traders: @ with echo rings when they trade (live fills flash them too)
    Lo.traders.forEach(([tx, ty], i) => {
      const L = S.leaders[i], hot = (L && L.flashUntil > now) || (L && L.demoRing && now > L.demoRing && now - L.demoRing < 1400 && w(2) > 0.5);
      const t0 = L ? (L.flashUntil > now ? L.flashT0 : L.demoRing) : 0;
      if (hot && t0) for (let r = 0; r < 2; r++) {
        const ph = (((now - t0) / 1400) + r * 0.5) % 1;
        ctx.strokeStyle = rgba(L.flashUntil > now ? MINT : TEXT, 0.5 * (1 - ph)); ctx.lineWidth = 1;
        ctx.beginPath(); ctx.ellipse(X(tx), Y(ty), (10 + ph * 34) * sc, (6 + ph * 16) * sc, 0, 0, 6.29); ctx.stroke();
      }
      const lit = Math.max(w(1), w(2));
      txt("@", tx, ty, fs(20), hot ? MINT : lit > 0.5 ? TEXT : DIM, hot ? 1 : 0.45 + 0.55 * lit, "center", 600);
      const lab = L ? (L.flashUntil > now && L.flashLabel ? L.flashLabel : Echo.short(L.address)) : "scored trader";
      if (Lo === WIDE) txt(lab, tx + 18, ty, fs(9.5), hot ? MINT : DIM, 0.35 + 0.65 * lit, "left");
    });
    if (Lo === WIDE) txt("live fills", 752, 165, fs(9.5), TEXT, 0.2 + 0.6 * w(2));

    // 04 check: three gates on the line
    Lo.gx.forEach((gx, g) => {
      box(gx, Lo.gy, Lo.gw, Lo.gh, w(3) > 0.5 ? MINT : LINE, w(3) > 0.5 ? 0.55 : 1);
      txt(Lo === TALL ? ["FRESH", "NEAR ENTRY", "CAPPED"][g] : GATE_NAMES[g], gx, Lo.gy - Lo.gh / 2 + 16 * (Lo === TALL ? 0.9 : 1), fs(9.5), w(3) > 0.5 ? TEXT : DIM, 0.9);
      txt(["[ <60s ]", "[ ≤5.5% ]", "[ ≤ cap ]"][g], gx, Lo.gy + 10, fs(10), MINT, al(3, 0.2));
    });

    // 05 trade: the agents
    Lo.agents.forEach(([ax, ay], j) => {
      const a = S.agents[j], FACES = Echo.FACES || [];
      const f = FACES[(a ? a.id : j + 1) % (FACES.length || 1)] || { top: " .-. ", eyes: ["(o o)", "(- -)", "(O O)"], mouth: [" |=| ", " |o| "] };
      const hot = (a && a.hotUntil > now) || (w(4) > 0.5 && demo.some((p) => p.glyph === "›" && now - p.t0 > p.dur * 0.95 && now - p.t0 < p.dur + 1200 && Math.abs(at(p.m, 1)[0] - ax) < 2));
      const h = hot ? 1 : w(4) > 0.5 ? 0.75 : w(5) > 0.5 ? 0.6 : 0.25;
      const blink = (Math.floor(now / 90) + j * 13) % 40 < 2;
      if (hot) {
        const g = ctx.createRadialGradient(X(ax), Y(ay), 0, X(ax), Y(ay), 36 * sc);
        g.addColorStop(0, rgba(MINT, 0.14)); g.addColorStop(1, rgba(MINT, 0));
        ctx.fillStyle = g; ctx.fillRect(X(ax - 40), Y(ay - 40), 80 * sc, 80 * sc);
      }
      const z = fs(13);
      txt(f.top, ax, ay - 15, z, TEXT, 0.35 + 0.65 * h);
      txt(f.eyes[hot ? 2 : blink ? 1 : 0], ax, ay, z, MINT, 0.4 + 0.6 * h);
      txt(f.mouth[hot && Math.floor(now / 200) % 2 ? 1 : 0], ax, ay + 15, z, TEXT, 0.35 + 0.65 * h);
      const lab = a ? (a.hotUntil > now && a.last ? a.last : agentLabel(a)) : "";
      if (lab) txt(lab, ax, ay + 34, fs(9), hot ? MINT : DIM, 0.4 + 0.6 * Math.max(w(4), hot ? 1 : 0));
    });

    // 06 exit: the rules that close a position
    const [ex, ey, ew, eh] = Lo.exit;
    box(ex, ey, ew, eh, w(5) > 0.5 ? ROSE : LINE, w(5) > 0.5 ? 0.55 : 1);
    const lines = Lo === TALL
      ? [["trader closes → it closes", TEXT], [`stop · take profit +${S.poolTp}%`, ROSE], ["daily stop → paused", ROSE]]
      : [["trader closes → agent closes", TEXT], [`stop loss · take profit +${S.poolTp}%`, ROSE], ["daily stop → paused till next UTC day", ROSE]];
    lines.forEach(([s2, c], i) => txt(s2, ex, ey - eh / 2 + (Lo === TALL ? 22 : 34) + i * (Lo === TALL ? 23 : 34), fs(10), c, al(5, 0.2)));

    // packets: demo ones, then real trader signals and agent fills
    const glyph = (x, y, g, col, a) => { ctx.shadowColor = rgba(col, 0.8); ctx.shadowBlur = 8; txt(g, x, y, fs(13), col, a, "center", 600); ctx.shadowBlur = 0; };
    for (let n = demo.length - 1; n >= 0; n--) {
      const p = demo[n], t = (now - p.t0) / p.dur;
      if (t > p.stop + 0.45 || (p.stop === 1 && t > 1 && !p.label)) { demo.splice(n, 1); continue; }
      if (t < 0) continue;
      const u = Math.min(t, p.stop), [x, y] = at(p.m, u);
      if (t <= p.stop) glyph(x, y, p.glyph, p.col, Math.min(1, u * 8, p.stop === 1 ? (1 - u) * 6 : 1));
      else if (p.stop < 1) {
        txt("x", x, y, fs(14), DIM, Math.floor(now / 90) % 2 ? 1 : 0.5, "center", 600);
        if (p.label) txt(p.label, x, y + 46, fs(9), ROSE, 0.85);
      }
      if (p.label && p.stop === 1 && t > 0.97) txt(p.label, x, y - 18, fs(9), MINT, 0.85);
    }
    S.packets = S.packets.filter((pk) => now < pk.t0 + pk.dur * 1.6 + 400);
    S.packets.forEach((pk) => {
      const fr = (now - pk.t0) / (pk.kind === "signal" ? pk.dur * 1.4 : pk.dur * 1.6);
      if (fr < 0) return;
      const path = pk.kind === "signal" ? signalPath(pk.from) : tradePath(pk.from < 0 ? 0 : pk.from, pk.to);
      const stop = pk.kind === "signal" ? gateStop(path, 1) : 1, u = Math.min(fr, stop), [x, y] = at(measure(path), u);
      if (fr <= stop) glyph(x, y, "@", pk.buy ? MINT : ROSE, 1);
      else if (stop < 1) txt("x", x, y, fs(14), DIM, Math.floor(now / 90) % 2 ? 1 : 0.5, "center", 600);
    });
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

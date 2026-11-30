// "The floor": top-scored leaders on the left (real fills, live from Hyperliquid's public
// websocket), agents on the right. Constant motion comes from real data too:
//   · the pit in the middle sparks with every live market trade (green buys, red sells)
//   · wires carry a slow flowing signal; a leader's fill fires bright packets + a ripple
//   · a price tape scrolls along the bottom from live mids
// Until launch the agents are labelled previews; once real agents are live they take over.
(function () {
  const HL_WS = "wss://api.hyperliquid.xyz/ws";
  const HL_INFO = "https://api.hyperliquid.xyz/info";
  const COLS = 84, ROWS = 24;
  const BOX_W = 18, AGENT_X = 64;
  const LEADER_ROWS = [1, 8, 15];
  const AGENT_ROWS = [2, 9, 16];
  const PIT = { x0: 22, x1: 58, y0: 1, y1: 19 };
  const TAPE_ROW = 22;
  const TAPE_COINS = ["BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "AVAX", "LINK", "ARB"];
  const SPARK_COINS = ["BTC", "ETH", "SOL", "HYPE"];
  const PREVIEW_EQUITY = 1000;
  const SAMPLES = [
    { id: 101, name: "SAFE-01", caps: { lev: 2, pos: 0.05 }, label: "2x · 5%/pos" },
    { id: 102, name: "MID-02", caps: { lev: 5, pos: 0.10 }, label: "5x · 10%/pos" },
    { id: 103, name: "DEGEN-03", caps: { lev: 10, pos: 0.20 }, label: "10x · 20%/pos" },
  ];
  const SPIN = ["|", "/", "-", "\\"];

  const S = {
    leaders: [],
    tapeLeaders: [],
    tapeKeys: new Set(),
    agents: SAMPLES.map((a) => ({ ...a, hotUntil: 0, last: null, pos: {} })),
    realAgents: false,
    mids: {},
    prevMids: {},
    midDir: {},
    packets: [],
    ripples: [],
    sparks: [],
    tape: [],
    echoes: [],
    paths: {},
    status: "connecting",
    tradeCount: 0,
  };

  // ------------------------------------------------------------ geometry
  function line(x0, y0, x1, y1) {
    const pts = [];
    const dx = Math.abs(x1 - x0), dy = -Math.abs(y1 - y0);
    const sx = x0 < x1 ? 1 : -1, sy = y0 < y1 ? 1 : -1;
    let err = dx + dy, x = x0, y = y0;
    for (;;) {
      pts.push([x, y]);
      if (x === x1 && y === y1) break;
      const e2 = 2 * err;
      if (e2 >= dy) { err += dy; x += sx; }
      if (e2 <= dx) { err += dx; y += sy; }
    }
    return pts;
  }
  for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) {
    S.paths[i + "-" + j] = line(BOX_W + 1, LEADER_ROWS[i] + 2, AGENT_X - 2, AGENT_ROWS[j] + 1);
  }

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
  function price(p) {
    return p >= 1000 ? p.toLocaleString(undefined, { maximumFractionDigits: 0 }) : p >= 1 ? p.toFixed(2) : p.toPrecision(3);
  }
  function dirOf(fill) {
    const d = fill.dir || "";
    if (d.startsWith("Open Long")) return "LONG";
    if (d.startsWith("Open Short")) return "SHORT";
    if (d.startsWith("Close Long")) return "CLOSE L";
    if (d.startsWith("Close Short")) return "CLOSE S";
    return fill.side === "B" ? "BUY" : "SELL";
  }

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
    if (!quiet) renderLogs();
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
    await Promise.all([0, 1, 2].map(async () => { while (queue.length) { await load(queue.shift()); renderLogs(); } }));
  }

  function pushEcho(item) { S.echoes.unshift(item); S.echoes = S.echoes.slice(0, 8); renderLogs(); }

  function fire(i, buy, label) {
    const now = Date.now();
    const L = S.leaders[i];
    L.flashUntil = now + 1800;
    L.flashLabel = label;
    S.ripples.push({ x: BOX_W + 1, y: LEADER_ROWS[i] + 2, t0: now, buy });
    for (let j = 0; j < 3; j++) S.packets.push({ from: i, to: j, t0: now + j * 140, dur: 1200, buy, label: j === 1 ? label : null });
  }

  function spark(trade) {
    if (S.sparks.length > 70) return;
    const usd = Number(trade.px) * Number(trade.sz);
    S.tradeCount++;
    S.sparks.push({
      x: PIT.x0 + Math.floor(Math.random() * (PIT.x1 - PIT.x0)),
      y: PIT.y0 + Math.floor(Math.random() * (PIT.y1 - PIT.y0)),
      t0: Date.now(),
      buy: trade.side === "B",
      big: usd > 100000,
      mid: usd > 10000,
    });
  }

  async function onLeaderFills(i, fills, live) {
    const L = S.leaders[i];
    if (!L || !fills.length) return;
    if (live) fills.filter((f) => !String(f.coin).startsWith("@")).forEach((f) => {
      pushTape({ leader: L.address, dir: dirOf(f), coin: f.coin, usd: Number(f.px) * Number(f.sz), t: Number(f.time), live });
    });
    L.lastFill = Math.max(L.lastFill || 0, ...fills.map((f) => Number(f.time)));
    if (!live) return;

    if (L.book && L.book.approx) {
      fills.forEach((x) => { L.book.pos[x.coin] = (L.book.pos[x.coin] || 0) + (x.side === "B" ? 1 : -1) * Number(x.sz); });
    }
    const f = fills[fills.length - 1];
    const buy = f.side === "B";
    fire(i, buy, `${buy ? "BUY" : "SELL"} ${f.coin} ${moneyShort(Number(f.px) * Number(f.sz))}`);
    if (S.realAgents) return;

    if (!(L.book && L.book.approx)) await loadBook(L);
    setTimeout(() => {
      S.agents.forEach((a) => {
        const tgt = previewTarget(a, f.coin);
        const delta = tgt - (a.pos[f.coin] || 0);
        a.pos[f.coin] = tgt;
        a.hotUntil = Date.now() + 1800;
        if (Math.abs(delta) < 10) { a.last = `holds ${f.coin}`; return; }
        const side = delta > 0 ? "BUY" : "SELL";
        a.last = `${side} ${f.coin} ${money(delta)}`;
        a.lastSide = side;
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
        msg.data.slice(-6).forEach(spark);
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

  // ------------------------------------------------------------ real agents (after launch)
  async function checkRealAgents() {
    try {
      const list = await Echo.api("/agents");
      // newest agents first (higher id = deployed later)
      const live = list.filter((a) => a.status === "Live").sort((x, y) => y.id - x.id).slice(0, 3);
      if (live.length) {
        S.realAgents = true;
        const prev = new Map(S.agents.map((a) => [a.id, a]));
        S.agents = live.map((a) => prev.get(a.id) || { id: a.id, name: a.name.toUpperCase().slice(0, 10), label: "live agent", hotUntil: 0, last: null, pos: {} });
        document.getElementById("floorNote").textContent =
          "Left: top-scored traders, trades live from Hyperliquid. Middle: every live market trade. Right: live Echo Labs agents and their real trades.";
      }
    } catch (_) {}
  }
  Echo.onFeed((ev, live) => {
    if (!S.realAgents || !live || ev.type !== "fill") return;
    const a = S.agents.find((x) => x.id === ev.agentId);
    if (!a) return;
    a.hotUntil = Date.now() + 1800;
    a.last = `${ev.side} ${ev.coin} ${money(ev.notional)}`;
    a.lastSide = ev.side === "SHORT" ? "SELL" : "BUY";
    const i = S.leaders.findIndex((l) => l.address === (ev.leader || "").toLowerCase());
    if (i >= 0) S.packets.push({ from: i, to: S.agents.indexOf(a), t0: Date.now() - 1000, dur: 1200, buy: ev.side !== "SHORT" });
    pushEcho({ agent: a.name, id: a.id, side: ev.side, coin: ev.coin, usd: ev.notional, leader: ev.leader, t: ev.time || Date.now(), preview: false });
  });

  // ------------------------------------------------------------ render
  function render() {
    const now = Date.now(), t = Echo.tick;
    const g = () => Array.from({ length: ROWS }, () => Array(COLS).fill(" "));
    const dim = g(), txt = g(), acc = g(), rose = g();
    const layers = [dim, txt, acc, rose];
    const put = (L, x, y, s) => {
      for (let k = 0; k < s.length; k++) {
        const xx = x + k;
        if (xx < 0 || xx >= COLS || y < 0 || y >= ROWS) continue;
        layers.forEach((l) => { if (l !== L) l[y][xx] = " "; });
        L[y][xx] = s[k];
      }
    };
    const soft = (L, x, y, ch) => {  // only draw on empty cells
      if (x < 0 || x >= COLS || y < 0 || y >= ROWS) return;
      if (layers.every((l) => l[y][x] === " ")) L[y][x] = ch;
    };

    // 1. the pit: a spark per live market trade, fading * + . over ~1.5s
    S.sparks = S.sparks.filter((s) => now - s.t0 < 1600);
    S.sparks.forEach((s) => {
      const age = (now - s.t0) / 1600;
      const ch = s.big ? (age < 0.3 ? "#" : age < 0.6 ? "*" : "+") : s.mid ? (age < 0.4 ? "*" : age < 0.7 ? "+" : ".") : (age < 0.5 ? "+" : ".");
      const L = age > 0.75 ? dim : s.buy ? acc : rose;
      soft(L, s.x, s.y, ch);
      if (s.big && age < 0.5) { soft(L, s.x - 1, s.y, "-"); soft(L, s.x + 1, s.y, "-"); }
    });

    // 2. wires: a slow signal always flowing leader -> agent; brighter right after a fill
    for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) {
      const pts = S.paths[i + "-" + j];
      const L = S.leaders[i];
      const hot = L && L.flashUntil > now;
      pts.forEach(([x, y], k) => {
        const ph = (k - t) % 6;
        if (ph === 0) soft(hot ? txt : dim, x, y, hot ? ":" : ".");
        else if (k % 3 === 0) soft(dim, x, y, ".");
      });
    }

    // 3. ripples from a firing leader (ellipse, x stretched for character aspect)
    S.ripples = S.ripples.filter((r) => now - r.t0 < 1100);
    S.ripples.forEach((r) => {
      const rad = 1 + ((now - r.t0) / 1100) * 6;
      const L = r.buy ? acc : rose;
      for (let a = -Math.PI / 2; a <= Math.PI / 2; a += 0.12) {
        soft(L, Math.round(r.x + Math.cos(a) * rad * 2), Math.round(r.y + Math.sin(a) * rad), "o");
      }
    });

    // 4. packets with a trail, the middle one carries the order label
    S.packets = S.packets.filter((p) => now < p.t0 + p.dur + 200);
    S.packets.forEach((p) => {
      const pts = S.paths[p.from + "-" + p.to];
      const f = (now - p.t0) / p.dur;
      if (!pts || f < 0 || f > 1) return;
      const k = Math.floor(f * (pts.length - 1));
      const L = p.buy ? acc : rose;
      ["@", "*", "+", "."].forEach((ch, d) => { const pt = pts[k - d * 2]; if (pt) put(L, pt[0], pt[1], ch); });
      if (p.label && f > 0.15 && f < 0.85) {
        const pt = pts[k];
        put(L, Math.max(BOX_W + 2, Math.min(AGENT_X - p.label.length - 3, pt[0] - Math.floor(p.label.length / 2))), pt[1] - 1, p.label);
      }
    });

    // 5. leaders
    for (let i = 0; i < 3; i++) {
      const L = S.leaders[i];
      const y = LEADER_ROWS[i];
      const flash = L && L.flashUntil > now;
      const blink = flash && t % 4 < 2;
      const edgeCh = flash ? (blink ? "=" : "~") : "-";
      const edge = "+" + edgeCh.repeat(BOX_W - 2) + "+";
      const frame = flash ? acc : txt;
      put(frame, 0, y, edge);
      put(frame, 0, y + 4, edge);
      for (let r = 1; r <= 3; r++) { put(frame, 0, y + r, "|"); put(frame, BOX_W - 1, y + r, "|"); }
      if (!L) { put(dim, 2, y + 2, ("loading " + SPIN[t % 4]).padEnd(14)); continue; }
      put(txt, 2, y + 1, (L.address.slice(0, 6) + "…" + L.address.slice(-4)).padEnd(14));
      if (flash && L.flashLabel) {
        put(acc, 2, y + 2, L.flashLabel.slice(0, 14).padEnd(14));
      } else {
        put(dim, 2, y + 2, ((L.followed ? "copied" : Math.round(L.score ?? 0) + "pt") + (L.book ? " · " + money(L.book.av).replace(".0", "") : "")).slice(0, 14).padEnd(14));
      }
      const tp = topPosition(L);
      if (tp) {
        const d = S.midDir[tp.coin] || 0;
        const line3 = `${tp.coin} ${tp.exp >= 0 ? "^" : "v"} ${Math.abs(tp.exp).toFixed(1)}x`.slice(0, 12);
        put(tp.exp >= 0 ? acc : rose, 2, y + 3, line3.padEnd(12));
        if (d && t % 6 < 3) put(d > 0 ? acc : rose, BOX_W - 3, y + 3, d > 0 ? "+" : "-");
      } else {
        put(dim, 2, y + 3, (L.book ? "flat · watching" : "…").slice(0, 14));
      }
      put(flash ? acc : txt, BOX_W - 1, y + 2, flash ? ">" : "|");
    }

    // 6. agents: faces blink, idle agents scan, fresh echoes glow
    S.agents.forEach((a, j) => {
      const y = AGENT_ROWS[j];
      if (y == null) return;
      const hot = a.hotUntil > now;
      const face = Echo.avatar(a.id, hot).split("\n");
      const faceL = hot ? (a.lastSide === "SELL" ? rose : acc) : txt;
      face.forEach((ln, r) => put(faceL, AGENT_X - 1, y + r, ln));
      put(hot ? acc : txt, AGENT_X + 5, y, a.name.slice(0, 15));
      put(dim, AGENT_X + 5, y + 1, (a.label || "").slice(0, 15));
      if (hot && a.last) put(a.lastSide === "SELL" ? rose : acc, AGENT_X + 5, y + 2, a.last.slice(0, 15));
      else if (a.last) put(dim, AGENT_X + 5, y + 2, a.last.slice(0, 15));
      else put(dim, AGENT_X + 5, y + 2, `${SPIN[(t + j) % 4]} watching`);
    });

    // 7. price tape: live mids scrolling right to left
    const segs = [];
    TAPE_COINS.forEach((c) => {
      if (!S.mids[c]) return;
      const d = S.midDir[c] || 0;
      segs.push({ s: `${c} ${price(S.mids[c])} ${d > 0 ? "^" : d < 0 ? "v" : "-"}`, L: d > 0 ? acc : d < 0 ? rose : dim });
      segs.push({ s: "   ·   ", L: dim });
    });
    if (segs.length) {
      const flat = [];
      segs.forEach((sg) => { for (const ch of sg.s) flat.push([ch, sg.L]); });
      const off = Math.floor(t / 2) % flat.length;
      for (let x = 0; x < COLS; x++) {
        const [ch, L] = flat[(off + x) % flat.length];
        put(L, x, TAPE_ROW, ch);
      }
      put(dim, 0, TAPE_ROW - 1, "-".repeat(COLS));
    }

    const join = (L) => L.map((r) => r.join("")).join("\n");
    els.dim.textContent = join(dim);
    els.txt.textContent = join(txt);
    els.acc.textContent = join(acc);
    els.rose.textContent = join(rose);
  }

  function ago(ms) {
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    return s < 60 ? s + "s" : s < 3600 ? Math.floor(s / 60) + "m" : s < 172800 ? Math.floor(s / 3600) + "h" : Math.floor(s / 86400) + "d";
  }

  function renderLogs() {
    const tape = tapeView();
    els.tape.innerHTML = tape.length
      ? tape.map((x) => `<li><span class="${/LONG|BUY|CLOSE S/.test(x.dir) ? "up" : "down"}">${x.dir}</span> ${Echo.esc(x.coin)} ${money(x.usd)}
          <span class="muted">· ${Echo.short(x.leader)} · ${x.n > 1 ? x.n + " fills · " : ""}${ago(x.t)} ago</span></li>`).join("")
      : `<li class="muted">Waiting for the first fill…</li>`;
    els.echo.innerHTML = S.echoes.length
      ? S.echoes.map((e) => `<li><span class="${/LONG|BUY/.test(e.side) ? "up" : "down"}">${e.side}</span> ${Echo.esc(e.coin)} ${money(e.usd)}
          <span class="muted">· ${e.preview || !e.id ? Echo.esc(e.agent) : `<a href="/agent/${e.id}">${Echo.esc(e.agent)}</a>`} · ${ago(e.t)}${e.preview ? " · preview" : ""}</span></li>`).join("")
      : `<li class="muted">Echoes appear when a leader trades.</li>`;
  }

  // ------------------------------------------------------------ boot
  let els = {};
  window.EchoFloor = {
    async mount(root) {
      els = {
        dim: root.querySelector(".l-dim"), txt: root.querySelector(".l-txt"),
        acc: root.querySelector(".l-acc"), rose: root.querySelector(".l-rose"),
        tape: document.getElementById("floorTape"), echo: document.getElementById("floorEchoes"),
        stat: document.getElementById("floorStat"), rate: document.getElementById("floorRate"),
      };
      renderLogs();
      let lastCount = 0, rate = 0;
      setInterval(() => { rate = S.tradeCount - lastCount; lastCount = S.tradeCount; }, 1000);
      document.addEventListener("echo:tick", () => {
        render();
        if (els.stat) els.stat.textContent = S.status === "live" ? "LIVE FROM HYPERLIQUID" : S.status.toUpperCase();
        if (els.rate && Echo.tick % 5 === 0) els.rate.textContent = S.status === "live" ? `${rate} MARKET TRADES/S` : "";
        if (Echo.tick % 20 === 0) renderLogs();
      });
      // Leaders shown: the ones live agents actually copy first, then the top-scored to fill 3 slots.
      let scored = [];
      try {
        scored = await Echo.api("/leaders");
      } catch (_) {
        S.status = "keeper offline";
        return;
      }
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
      // Wires: followed leaders that are actually trading, then top active scored, then idle followed.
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
      try {
        const mids = await info({ type: "allMids" });
        for (const [k, v] of Object.entries(mids)) S.mids[k] = Number(v);
      } catch (_) {}
      await Promise.all([...S.leaders.map(loadBook), seedTape(S.tapeLeaders)]);
      await checkRealAgents();
      setInterval(checkRealAgents, 60000); // newly deployed agents show up without a reload
      connect();
      setInterval(() => S.leaders.forEach(loadBook), 60000);
    },
  };
})();

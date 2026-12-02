// One agent's own page: /agent/{id}
//   hero (face, status, accounts, leaders) · stats · price chart with its fills + equity curve side by side
//   control room (the live agent card: controls only for its deployer) · positions · activity with tx links
// Market data comes straight from Hyperliquid's public API; funding and payments from the keeper.
(function () {
  const $ = (id) => document.getElementById(id);
  const HL_INFO = "https://api.hyperliquid.xyz/info";
  const HL_WS = "wss://api.hyperliquid.xyz/ws";
  const HL_EXP = "https://app.hyperliquid.xyz/explorer";
  const BASESCAN = "https://basescan.org";
  const EXP = (Echo.cfg.explorer || "https://elysium.kinetiq.xyz").replace(/\/$/, "");
  const RISK = ["Conservative", "Balanced", "Degen"];
  const IVS = { "5m": 300e3, "15m": 900e3, "1h": 3600e3, "4h": 14400e3, "1d": 86400e3 };
  const RANGES = [["day", "24H"], ["week", "7D"], ["month", "30D"], ["allTime", "ALL"]];
  const esc = (s) => Echo.esc(String(s ?? ""));
  const fmtPx = (v) => EchoChart.fmtPx(v);
  const money = (x, dp = 2) => (x < 0 ? "−" : "") + "$" + Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: dp, maximumFractionDigits: dp });
  const signed = (x) => (x >= 0 ? "+" : "−") + "$" + Math.abs(x).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const cls = (x) => (x > 0 ? "accent" : x < 0 ? "rose" : "muted");
  const ext = (href, text) => `<a href="${esc(href)}" target="_blank" rel="noopener">${esc(text)} ↗</a>`;
  const hex = (tx) => (tx ? (String(tx).startsWith("0x") ? String(tx) : "0x" + tx) : "");

  const id = Number((location.pathname.match(/\/agent\/(\d+)/) || [])[1] || new URLSearchParams(location.search).get("id"));
  const S = {
    agent: null, book: null, raw: [], trades: [], portfolio: null, candles: [], coin: null, iv: "15m",
    range: "week", kind: "value", funding: [], scored: [], filter: "all", limit: 25, hotUntil: 0, ws: null, sub: null,
    view: /\/payments\/?$/.test(location.pathname) ? "payments" : "terminal",
    pays: null, payFilter: "all", payLimit: 25, spRange: "month", float: undefined,
  };

  async function info(body) {
    const r = await fetch(HL_INFO, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error("hyperliquid " + r.status);
    return r.json();
  }
  function ago(ms) {
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  const when = (ms) => new Date(ms).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const who = () => (S.agent && S.agent.nft ? "holder" : "deployer");
  const mine = () => !!(S.agent && window.EchoWallet && EchoWallet.account && S.agent.deployer === EchoWallet.account.toLowerCase());

  const pxChart = EchoChart.candles($("pxChart"));
  const eqChart = EchoChart.line($("eqChart"));

  // ------------------------------------------------------------ agent (keeper)
  async function loadAgent() {
    let list;
    try { list = await Echo.api("/agents"); } catch (_) {
      if (!S.agent) { $("apName").textContent = "Can't reach Echo right now"; $("apMeta").textContent = "Try again in a minute."; }
      return;
    }
    const a = list.find((x) => x.id === id);
    if (!a) { if (await initializing()) return; return notFound(); }
    a.deployer = (a.deployer || "").toLowerCase();
    a.account = a.account && !/^0x0{40}$/i.test(a.account) ? a.account : null;
    const first = !S.agent;
    S.agent = a;
    document.title = `#${a.id} ${a.name} — Echo Labs`;
    EchoAgents.update(list.filter((x) => x.id === id), $("agentCard"), "");
    renderHero();
    renderActivity();
    if (!first) { renderPayments(); openPayPanel(); }
    if (first && a.account) {
      await Promise.all([loadBook(), loadFills(), loadPortfolio()]);
      pickCoin();
      loadCandles();
      connectWs();
    } else if (first) {
      pxChart.set({ candles: [] }); eqChart.set({ points: [] });
      $("posTable").innerHTML = `<tbody><tr><td class="muted">Its Hyperliquid account is still being set up.</td></tr></tbody>`;
    }
  }

  // ------------------------------------------------------------ a brand-new agent the keeper hasn't picked up yet
  // Just deployed (the deploy pop-up links here with ?new) or already on-chain but not synced: show an
  // "initializing" screen and check every few seconds, then open the terminal as soon as it's there.
  const INIT_MAX_MS = 6 * 60 * 1000;
  const isNew = new URLSearchParams(location.search).has("new");
  const INIT = { start: 0, timer: null, onChain: false, on: false };
  async function initializing() {
    let st = null;
    try { st = await Echo.api("/status"); } catch (_) {}
    INIT.onChain = !!(st && id <= Number(st.agentCount || 0));
    if (!isNew && !INIT.onChain) return false;
    if (!INIT.start) INIT.start = Date.now();
    if (Date.now() - INIT.start > INIT_MAX_MS) { INIT.on = false; return false; }
    showInitializing();
    clearTimeout(INIT.timer);
    INIT.timer = setTimeout(async () => {
      try {
        const list = await Echo.api("/agents");
        if (list.some((x) => x.id === id)) { location.replace(`/agent/${id}`); return; }
      } catch (_) {}
      if (!(await initializing())) notFound();
    }, 4000);
    return true;
  }

  function showInitializing() {
    document.querySelectorAll(".stats, .ap-charts, .ap-grid, .ap-side, .ap-viewtabs").forEach((el) => (el.style.display = "none"));
    $("apEyebrow").textContent = `AGENT #${id}`;
    $("apChips").innerHTML = `<span class="ap-chip muted">○ INITIALIZING</span>`;
    if (!INIT.on) {
      INIT.on = true;
      $("apName").textContent = "Initializing agent…";
      document.title = `Initializing agent #${id} — Echo Labs`;
    }
    paintInit();
  }

  const SPIN = ["|", "/", "-", "\\"];
  function paintInit() {
    if (!INIT.on) return;
    const secs = Math.floor((Date.now() - INIT.start) / 1000);
    const spin = SPIN[Math.floor(Echo.tick / 2) % 4];
    const steps = [
      [INIT.onChain || secs > 20, "Deployed on Elysium"],
      [false, "The keeper is picking it up"],
      [false, "Creating its Hyperliquid account"],
      [false, "Opening its trading terminal"],
    ];
    let cur = steps.findIndex((x) => !x[0]);
    $("apMeta").innerHTML = `<div class="ap-init">${steps.map(([done, label], i) =>
      `<span class="${done ? "accent" : i === cur ? "" : "muted"}">[${done ? "✓" : i === cur ? spin : " "}] ${label}</span>`).join("")}
      <span class="muted">This usually takes under a minute (${secs}s so far). The page opens the terminal by itself.</span></div>`;
    const face = $("apFace");
    if (face) face.textContent = Echo.avatar(id, Echo.tick % 20 < 10);
  }
  document.addEventListener("echo:tick", () => { if (INIT.on && Echo.tick % 2 === 0) paintInit(); });

  function notFound() {
    INIT.on = false;
    $("apChips").innerHTML = "";
    $("apName").textContent = `Agent #${id || "?"} not found`;
    $("apMeta").innerHTML = `It may not be deployed yet. <a href="/agents">See all agents</a>.`;
    document.querySelectorAll(".stats, .ap-charts, .ap-grid, .ap-face, .ap-side, .ap-viewtabs").forEach((el) => (el.style.display = "none"));
  }

  function renderHero() {
    const a = S.agent;
    $("apEyebrow").textContent = `AGENT #${a.id}`;
    $("apName").textContent = a.name;
    const st = { Live: ["● LIVE", "accent"], Pending: ["○ SETTING UP", "muted"], Stopped: ["■ DAILY STOP", "rose"], Retired: ["RETIRED", "dim"] }[a.status] || [a.status, "muted"];
    const paused = a.controls && a.controls.paused;
    $("apChips").innerHTML = [
      `<span class="ap-chip ${paused ? "muted" : st[1]}">${paused ? "‖ PAUSED" : st[0]}</span>`,
      `<span class="ap-chip">${a.mode === "own" ? "OWN FUNDS" : "DAILY POOL"}</span>`,
      `<span class="ap-chip">${esc((RISK[a.risk] || "").toUpperCase())}${a.caps ? ` · ${a.caps.maxLeverage}x MAX` : ""}</span>`,
      a.nft ? (a.transferLocked || a.status === "Retired"
        ? `<span class="ap-chip muted" title="${a.status === "Retired" ? "Retired agents can't change hands." : "Own-funds agents holding money can't be transferred: withdraw everything to make it tradeable. New agents unlock within a minute or two."}">NFT · LOCKED</span>`
        : `<span class="ap-chip accent" title="Whoever holds this NFT controls the agent.">NFT · TRADEABLE</span>`) : "",
    ].join("");
    const since = a.createdAt ? `live since ${new Date(a.createdAt * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" })} · ${Math.max(0, Math.floor((Date.now() / 1000 - a.createdAt) / 86400))}d` : "";
    $("apMeta").innerHTML = [
      a.account ? `Hyperliquid account ${ext(`${HL_EXP}/address/${a.account}`, Echo.short(a.account))}` : "Hyperliquid account: setting up",
      a.nft ? `held by ${ext(`${EXP}/address/${a.deployer}`, Echo.short(a.deployer))}` : `deployed by ${ext(`${EXP}/address/${a.deployer}`, Echo.short(a.deployer))}`,
      a.nft && a.creator && a.creator !== a.deployer ? `created by ${ext(`${EXP}/address/${a.creator}`, Echo.short(a.creator))}` : "",
      a.nft && Echo.status && Echo.status.registry ? ext(`${EXP}/token/${Echo.status.registry}/instance/${a.id}`, "view NFT") : "",
      since,
    ].filter(Boolean).join(" · ");
    $("apOwner").innerHTML = mine()
      ? `<b class="accent">This is your agent.</b> <span class="muted">Fund, withdraw, pause, change leaders and set payments in the control room below.</span>`
      : `<span class="muted">Watching live. Only its ${who()} can change it${window.EchoWallet && EchoWallet.account ? "" : ` (sign in as the ${who()} to see controls)`}.</span>
         <button type="button" class="btn ghost ap-share" id="apShare">Copy link</button>`;
    const share = $("apShare");
    if (share) share.onclick = () => navigator.clipboard && navigator.clipboard.writeText(location.href).then(() => (share.textContent = "Copied"));
    const scored = (addr) => S.scored.find((l) => l.address === addr) || {};
    const infoOf = (addr) => (a.leaderInfo || []).find((l) => l.address === addr) || {};
    loadBrPosts();
    const br = S.brPosts == null ? ""
      : S.brPosts > 0 ? `<a class="ap-brlink" href="/labs?agent=${a.id}#backrooms">Its posts in the Backrooms →</a>`
      : `<span class="ap-brlink muted">No Backrooms posts yet. It posts after its first closed trade.</span>`;
    $("apLeaders").innerHTML = `${br}<span class="steplabel">COPYING ${a.leaders.length} LEADER${a.leaders.length === 1 ? "" : "S"}</span>` +
      a.leaders.map((addr) => {
        const s = scored(addr.toLowerCase()), i = infoOf(addr.toLowerCase());
        const bits = [s.roi30d != null ? `<span class="${cls(s.roi30d)}">${s.roi30d >= 0 ? "+" : ""}${Math.round(s.roi30d * 100)}% 30d</span>` : "",
          s.score != null ? `score ${s.score}` : "", i.inactive ? `<span class="rose">idle</span>` : i.lastFillMs ? `traded ${ago(i.lastFillMs)}` : "",
          i.copied && i.copied.trades >= 1 ? `<span class="${cls(i.copied.pnl)}" title="How every Echo agent copying this trader has done over the last 14 days, not just this one">all agents' copies ${i.copied.pnl >= 0 ? "+" : "−"}$${Math.abs(i.copied.pnl).toFixed(2)} over ${Math.round(i.copied.trades)} trade${Math.round(i.copied.trades) === 1 ? "" : "s"} (14d)</span>` : ""].filter(Boolean).join(" · ");
        const out = i.benched ? `<span class="rose">benched until ${new Date(i.benched.until).toLocaleDateString()}: ${esc(i.benched.reason || "copies lost money")}</span>`
          : i.slipping ? `<span class="rose">slipping</span>` : "";
        const sub = (out || i.standIn) ? `<div class="muted">↳ ${out}${i.standIn ? `${out ? " · " : ""}copying ${ext(`${HL_EXP}/address/${i.standIn}`, Echo.short(i.standIn))} in its place` : out ? " · this slot sits flat" : ""}</div>` : "";
        return `<div>${ext(`${HL_EXP}/address/${addr}`, Echo.short(addr))} <span class="muted">${bits}</span>${sub}</div>`;
      }).join("") + dipBag(a);
  }

  // dip buys: what the agent holds in HYPE/KNTQ from its pool-funding bucket (kept apart from trading)
  function dipBag(a) {
    const d = a.dip || {}, c = (a.controls && a.controls.dip) || {};
    const held = Object.entries(d.holdings || {});
    if (!c.on && !held.length && !(d.bucket > 0)) return "";
    const rows = held.map(([asset, h]) => {
      const bits = [h.qty ? `${Number(h.qty).toLocaleString(undefined, { maximumFractionDigits: 4 })} ${esc(asset)}` : "",
        h.qty ? `worth ${money(h.value)}` : "", h.qty ? `<span class="${cls(h.pnl)}">${h.pnl >= 0 ? "+" : ""}${money(h.pnl)}</span> on ${money(h.cost)}` : "",
        h.realized ? `<span class="${cls(h.realized)}">${h.realized >= 0 ? "+" : ""}${money(h.realized)} taken</span>` : ""].filter(Boolean).join(" · ");
      return `<div>${esc(asset)} <span class="muted">${bits || "all sold"}</span></div>`;
    }).join("");
    const rule = c.on ? `${c.pct}% of pool funding · buys ${(c.assets || []).map((x) => `${x} ${x === "KNTQ" ? (c.triggerKntq ?? 15) : c.trigger}%`).join(" + ")} under the 7-day high · ${c.mode === "hold" ? "holds" : `sells at +${c.target}%`}` : "dip buys off";
    return `<span class="steplabel" style="margin-top:14px">DIP BUYS</span>
      <div class="muted">${rule}</div>${rows}<div class="muted">${money(d.bucket || 0)} waiting for the next dip</div>`;
  }

  // ------------------------------------------------------------ Hyperliquid data
  async function loadBook() {
    if (!S.agent || !S.agent.account) return;
    try {
      const s = await info({ type: "clearinghouseState", user: S.agent.account });
      S.book = {
        av: Number(s.marginSummary.accountValue) || 0,
        free: Number(s.withdrawable) || 0,
        positions: (s.assetPositions || []).map((p) => p.position).filter((p) => Number(p.szi)).map((p) => ({
          coin: p.coin, szi: Number(p.szi), value: Number(p.positionValue), entry: Number(p.entryPx), upnl: Number(p.unrealizedPnl),
          roe: Number(p.returnOnEquity), liq: p.liquidationPx ? Number(p.liquidationPx) : null,
          lev: p.leverage ? p.leverage.value : null, levType: p.leverage ? p.leverage.type : "",
        })),
      };
      renderStats(); renderPositions(); drawPrice(); renderEqHead(); if (S.coins) coinMenu();
    } catch (_) {}
  }

  async function loadFills() {
    if (!S.agent || !S.agent.account) return;
    try {
      S.raw = await info({ type: "userFills", user: S.agent.account, aggregateByTime: true });
      groupFills();
    } catch (_) {}
  }

  function groupFills() {
    const by = new Map();
    for (const f of S.raw) {
      const k = (f.oid != null ? f.oid : f.tid != null ? "t" + f.tid : f.hash + f.time) + ":" + f.coin;
      const g = by.get(k) || { t: f.time, coin: f.coin, buy: f.side === "B", dir: f.dir, sz: 0, usd: 0, fee: 0, pnl: 0, hash: f.hash };
      const sz = Number(f.sz), px = Number(f.px);
      g.sz += sz; g.usd += sz * px; g.fee += Number(f.fee) || 0; g.pnl += Number(f.closedPnl) || 0;
      g.t = Math.min(g.t, f.time);
      by.set(k, g);
    }
    S.trades = [...by.values()].map((g) => ({ ...g, px: g.usd / g.sz, sz: Number(g.sz.toPrecision(6)) })).sort((x, y) => y.t - x.t);
    renderStats(); renderActivity(); drawPrice();
  }

  async function loadPortfolio() {
    if (!S.agent || !S.agent.account) return;
    try {
      const p = await info({ type: "portfolio", user: S.agent.account });
      S.portfolio = Object.fromEntries(p);
      renderStats(); drawEquity();
    } catch (_) { eqChart.set({ points: [] }); }
  }

  async function loadFunding() {
    try {
      const rows = await Echo.api("/funding-plan");
      S.funding = rows.filter((r) => r.agent_id === id);
      renderActivity();
    } catch (_) {}
  }

  function pickCoin() {
    const coins = [];
    (S.book ? S.book.positions : []).forEach((p) => coins.includes(p.coin) || coins.push(p.coin));
    S.trades.forEach((t) => coins.includes(t.coin) || coins.push(t.coin));
    ["BTC", "ETH", "HYPE"].forEach((c) => coins.length < 3 && !coins.includes(c) && coins.push(c));
    S.coins = coins.slice(0, 6);
    if (!S.coin || !S.coins.includes(S.coin)) S.coin = S.coins[0];
    renderTabs();
  }

  async function loadCandles() {
    const coin = S.coin, iv = S.iv;
    pxChart.set({ candles: [], loading: true });
    try {
      const now = Date.now();
      const rows = await info({ type: "candleSnapshot", req: { coin, interval: iv, startTime: now - IVS[iv] * 150, endTime: now } });
      if (coin !== S.coin || iv !== S.iv) return;
      S.candles = rows.map((k) => ({ t: k.t, o: +k.o, h: +k.h, l: +k.l, c: +k.c, v: +k.v }));
      drawPrice();
      subscribeCandles();
    } catch (_) { pxChart.set({ candles: [] }); }
  }

  // ------------------------------------------------------------ live (Hyperliquid websocket)
  function connectWs() {
    if (S.ws && S.ws.readyState <= 1) return;
    const ws = (S.ws = new WebSocket(HL_WS));
    S.sub = null;
    ws.onopen = () => {
      ws.send(JSON.stringify({ method: "subscribe", subscription: { type: "userFills", user: S.agent.account } }));
      subscribeCandles();
    };
    ws.onmessage = (m) => {
      let msg;
      try { msg = JSON.parse(m.data); } catch (_) { return; }
      if (msg.channel === "candle" && msg.data) {
        const k = msg.data;
        if (k.s !== S.coin || k.i !== S.iv) return;
        const c = { t: k.t, o: +k.o, h: +k.h, l: +k.l, c: +k.c, v: +k.v };
        const last = S.candles[S.candles.length - 1];
        if (last && last.t === c.t) S.candles[S.candles.length - 1] = c;
        else if (!last || c.t > last.t) { S.candles.push(c); if (S.candles.length > 400) S.candles.shift(); }
        $("pxLive").textContent = `${S.coin} ${fmtPx(c.c)}`;
        drawPrice();
      } else if (msg.channel === "userFills" && msg.data && !msg.data.isSnapshot) {
        const fresh = msg.data.fills || [];
        if (!fresh.length) return;
        const seen = new Set(S.raw.map((f) => f.tid));
        S.raw = fresh.filter((f) => !seen.has(f.tid)).concat(S.raw);
        S.hotUntil = Date.now() + 2500;
        groupFills();
        setTimeout(loadBook, 1200);
        if (!S.coins.includes(fresh[0].coin)) { S.coin = fresh[0].coin; pickCoin(); loadCandles(); }
      }
    };
    ws.onclose = () => setTimeout(connectWs, 3000);
    ws.onerror = () => ws.close();
  }
  setInterval(() => { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify({ method: "ping" })); }, 30000);

  function subscribeCandles() {
    if (!S.ws || S.ws.readyState !== 1 || !S.coin) return;
    const want = { type: "candle", coin: S.coin, interval: S.iv };
    if (S.sub && S.sub.coin === want.coin && S.sub.interval === want.interval) return;
    if (S.sub) S.ws.send(JSON.stringify({ method: "unsubscribe", subscription: S.sub }));
    S.ws.send(JSON.stringify({ method: "subscribe", subscription: want }));
    S.sub = want;
  }

  // ------------------------------------------------------------ render
  function renderTabs() {
    const tabs = (el, items, cur, attr) => {
      $(el).innerHTML = items.map(([v, label]) => `<button type="button" aria-pressed="${v === cur}" data-${attr}="${esc(v)}">${esc(label)}</button>`).join("");
    };
    coinMenu();
    tabs("ivTabs", Object.keys(IVS).map((k) => [k, k]), S.iv, "iv");
    tabs("eqTabs", RANGES, S.range, "range");
    tabs("eqKind", [["value", "Account value"], ["pnl", "PnL"]], S.kind, "kind");
    tabs("actTabs", [["all", "ALL"], ["trade", "TRADES"], ["funding", "FUNDING"], ["payment", "PAYMENTS"]], S.filter, "filter");
  }

  // ------------------------------------------------------------ market header (like an exchange's): coin picker + live stats
  function coinMenu() {
    const coins = S.coins || [];
    $("mkName").textContent = S.coin ? `${S.coin}-USD` : "—";
    $("coinBtn").classList.toggle("solo", coins.length < 2);
    $("coinTabs").innerHTML = coins.map((c) => {
      const p = S.book && S.book.positions.find((x) => x.coin === c);
      const side = p ? `<span class="${p.szi > 0 ? "accent" : "rose"}">${p.szi > 0 ? "LONG" : "SHORT"}</span>` : S.trades.some((t) => t.coin === c) ? `<span class="muted">traded</span>` : "";
      return `<button type="button" role="option" aria-selected="${c === S.coin}" aria-pressed="${c === S.coin}" data-coin="${esc(c)}"><b>${esc(c)}-USD</b>${side}</button>`;
    }).join("");
    renderCtx();
  }
  function menuOpen(on) {
    $("coinTabs").hidden = !on;
    $("coinBtn").setAttribute("aria-expanded", String(on));
  }
  $("coinBtn").addEventListener("click", (e) => { e.stopPropagation(); if ((S.coins || []).length > 1) menuOpen($("coinTabs").hidden); });
  document.addEventListener("click", (e) => { if (!e.target.closest(".mk-coin")) menuOpen(false); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") menuOpen(false); });

  const CTX = { by: {}, at: 0 };
  async function loadCtx() {
    if (document.hidden && CTX.at) return;
    try {
      const [meta, ctxs] = await info({ type: "metaAndAssetCtxs" });
      const by = {};
      meta.universe.forEach((u, i) => { by[u.name] = { ...ctxs[i], maxLeverage: u.maxLeverage }; });
      CTX.by = by; CTX.at = Date.now();
      renderCtx();
    } catch (_) {}
  }
  const compact = (v) => { v = Number(v) || 0; const a = Math.abs(v);
    return "$" + (a >= 1e9 ? (v / 1e9).toFixed(2) + "B" : a >= 1e6 ? (v / 1e6).toFixed(1) + "M" : a >= 1e3 ? (v / 1e3).toFixed(1) + "K" : v.toFixed(0)); };
  function renderCtx() {
    const k = S.coin && CTX.by[S.coin];
    const set = (el, html) => { $(el).innerHTML = html; };
    const pos = S.book && S.book.positions.find((p) => p.coin === S.coin);
    const lev = $("mkLev");
    if (pos && pos.lev) { lev.hidden = false; lev.className = "mk-lev " + (pos.szi > 0 ? "acc" : "rose"); lev.textContent = `${pos.szi > 0 ? "LONG" : "SHORT"} ${pos.lev}x`; }
    else if (k && k.maxLeverage) { lev.hidden = false; lev.className = "mk-lev"; lev.textContent = `${k.maxLeverage}x`; }
    else lev.hidden = true;
    if (!k) { ["mkMark", "mkOracle", "mkChg", "mkVol", "mkOi", "mkFund"].forEach((el) => set(el, "—")); return; }
    const mark = Number(k.markPx), prev = Number(k.prevDayPx), chg = mark - prev, pct = prev ? (chg / prev) * 100 : 0;
    const f = Number(k.funding) * 100;
    set("mkMark", fmtPx(mark));
    set("mkOracle", fmtPx(Number(k.oraclePx)));
    const a = Math.abs(mark), dp = a >= 1000 ? 0 : a >= 100 ? 1 : a >= 1 ? 3 : a >= 0.01 ? 5 : 7;
    set("mkChg", `<span class="${cls(chg)}">${chg >= 0 ? "+" : "−"}${Math.abs(chg).toFixed(dp)} / ${pct >= 0 ? "+" : "−"}${Math.abs(pct).toFixed(2)}%</span>`);
    set("mkVol", `<span title="${esc("$" + Number(k.dayNtlVlm).toLocaleString(undefined, { maximumFractionDigits: 2 }))}">${compact(k.dayNtlVlm)}</span>`);
    set("mkOi", `<span title="${esc(Number(k.openInterest).toLocaleString() + " " + S.coin)}">${compact(Number(k.openInterest) * mark)}</span>`);
    set("mkFund", `<span class="${cls(f)}">${f >= 0 ? "" : "−"}${Math.abs(f).toFixed(4)}%</span>`);
  }
  // funding pays every hour on the hour
  function tickCountdown() {
    const left = 3600e3 - (Date.now() % 3600e3), s = Math.floor(left / 1000);
    $("mkCd").textContent = [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60].map((n) => String(n).padStart(2, "0")).join(":");
  }
  tickCountdown();
  setInterval(tickCountdown, 1000);
  // fade the stats row's right edge while there's more to scroll to
  {
    const row = document.querySelector("#mkBar .mk-stats");
    const fade = () => row.classList.toggle("more", row.scrollLeft + row.clientWidth < row.scrollWidth - 4);
    row.addEventListener("scroll", fade, { passive: true });
    if (window.ResizeObserver) new ResizeObserver(fade).observe(row);
    setInterval(fade, 2000);
  }
  loadCtx();
  setInterval(loadCtx, 6000);

  function drawPrice() {
    if (!S.coin) return;
    const pos = S.book && S.book.positions.find((p) => p.coin === S.coin);
    const lines = [];
    if (pos) {
      lines.push({ px: pos.entry, label: `ENTRY ${pos.szi > 0 ? "LONG" : "SHORT"} ${fmtPx(pos.entry)}`, color: pos.szi > 0 ? "acc" : "rose" });
      if (pos.liq) lines.push({ px: pos.liq, label: `LIQUIDATION ${fmtPx(pos.liq)}`, color: "rose" });
    }
    const markers = S.trades.filter((t) => t.coin === S.coin).map((t) => ({ t: t.t, px: t.px, buy: t.buy, sz: t.sz, usd: t.usd, dir: t.dir }));
    pxChart.set({ coin: S.coin, ivLabel: S.iv, candles: S.candles, intervalMs: IVS[S.iv], markers, lines });
    const last = S.candles[S.candles.length - 1];
    if (last) $("pxLive").textContent = `${S.coin} ${fmtPx(last.c)}`;
  }

  function drawEquity() {
    const p = S.portfolio && S.portfolio[S.range];
    if (!p) return eqChart.set({ points: [] });
    let pts = (S.kind === "pnl" ? p.pnlHistory : p.accountValueHistory).map(([t, v]) => [Number(t), Number(v)]);
    if (S.kind === "value" && S.book && pts.length) pts = pts.concat([[Date.now(), S.book.av]]);
    eqChart.set({ points: pts, label: S.kind === "pnl" ? "pnl" : "equity", baseline: S.kind === "pnl" ? 0 : undefined });
    renderEqHead();
  }

  function renderEqHead() {
    $("eqLive").textContent = S.book ? money(S.book.av) : "—";
    const label = (RANGES.find((r) => r[0] === S.range) || [, ""])[1];
    $("eqRangeK").textContent = `PnL · ${label}`;
    const r = pnlOf(S.range);
    const startV = (() => { const h = S.portfolio && S.portfolio[S.range] && S.portfolio[S.range].accountValueHistory; return h && h.length ? Number(h[0][1]) : 0; })();
    $("eqRange").innerHTML = r == null ? "—" : `<span class="${cls(r)}">${signed(r)}${startV > 0 ? ` / ${r >= 0 ? "+" : "−"}${Math.abs((r / startV) * 100).toFixed(2)}%` : ""}</span>`;
  }

  function pnlOf(range) {
    const p = S.portfolio && S.portfolio[range];
    const h = p && p.pnlHistory;
    return h && h.length ? Number(h[h.length - 1][1]) - Number(h[0][1]) : null;
  }

  function renderStats() {
    const a = S.agent;
    if (!a) return;
    const eq = S.book ? S.book.av : a.equity;
    $("stEq").textContent = eq != null ? money(eq) : "—";
    const pf = a.poolFunding;
    {
      // what the equity is made of: pool payouts + the deployer's own money (net of withdrawals and payments) + trading
      const pool = pf && pf.usd > 0 ? pf.usd : 0, trade = pnlOf("allTime");
      const parts = [];
      if (eq != null && trade != null) {
        const own = eq - pool - trade;
        if (pool) parts.push(`${money(pool)} pool`);
        if (Math.abs(own) >= 0.01) parts.push(own > 0 ? `${money(own)} deposits` : `${money(-own)} taken out`);
        parts.push(`<span class="${cls(trade)}">${signed(trade)}</span> trading`);
      }
      $("stEqS").innerHTML = (parts.length ? parts.join(" · ") + "<br>" : "") + (S.book ? `${money(S.book.free)} free` : "");
    }
    $("stPoolBox").hidden = !(pf && pf.usd > 0);
    if (pf && pf.usd > 0) {
      $("stPool").innerHTML = `<span class="accent">+${money(pf.usd)}</span>`;
      $("stPoolS").textContent = `${pf.count} daily payout${pf.count === 1 ? "" : "s"} from $ECHO fees${pf.lastMs ? " · last " + ago(pf.lastMs) : ""} · not trading PnL`;
    }
    const all = pnlOf("allTime"), day = pnlOf("day");
    $("stAll").innerHTML = all == null ? "—" : `<span class="${cls(all)}">${signed(all)}</span>`;
    $("stDay").innerHTML = day == null ? "—" : `<span class="${cls(day)}">${signed(day)}</span>`;
    $("stDayS").textContent = day != null && eq ? `${day >= 0 ? "+" : "−"}${Math.abs((day / Math.max(eq - day, 1e-9)) * 100).toFixed(2)}% today` : " ";
    const ps = S.book ? S.book.positions : [];
    $("stPos").textContent = S.book ? ps.length : "—";
    const up = ps.reduce((s, p) => s + p.upnl, 0), ntl = ps.reduce((s, p) => s + Math.abs(p.value), 0);
    $("stPosS").innerHTML = ps.length ? `${money(ntl, 0)} open · <span class="${cls(up)}">${signed(up)}</span> unrealized` : "flat right now";
    const m30 = S.trades.filter((t) => Date.now() - t.t < 30 * 86400e3);
    $("stTr").textContent = S.book ? m30.length : "—";
    $("stTrS").textContent = m30.length ? `${money(m30.reduce((s, t) => s + t.usd, 0), 0)} volume · ${money(m30.reduce((s, t) => s + t.fee, 0))} fees` : "no trades in 30 days";
  }

  async function loadBreakdown() {
    try {
      const all = await Echo.api("/breakdown");
      const b = all && all.agents && all.agents[String(id)];
      if (!b || !b.fills || b.leaderMoves == null) { $("apWhy").hidden = true; return; }
      $("apWhy").hidden = false;
      const val = (el, x) => { $(el).innerHTML = `<span class="${cls(x)}">${signed(x)}</span>`; };
      val("whyLead", b.leaderMoves);
      val("whyGap", -b.copyGap);
      val("whyFee", -b.fees);
      val("whyPnl", b.tradingPnl);
      $("whyGapS").textContent = b.matched.count ? `on ${b.matched.count} copied fill${b.matched.count === 1 ? "" : "s"}` + (b.lagMedianSec != null ? ` · median ${b.lagMedianSec}s behind` : "") : "no fill matched a leader fill yet";
      const joined = Math.round(b.joinedShare * 100);
      $("whyFoot").textContent = `${b.fills} fills, ${money(b.volume, 0)} volume, last 30 days · ` +
        (joined ? `${joined}% of volume opened positions its leaders already held (no leader trade in the 2 min before), so those entries came at a later price than the leader's` : "every entry followed a fresh leader trade");
      $("whyNote").textContent = all.updated ? "updated " + ago(all.updated) : "";
    } catch (_) { $("apWhy").hidden = true; }
  }

  // Hyperliquid sends returnOnEquity; if it's missing, work it out from the margin the position uses
  const roeOf = (p) => (isFinite(p.roe) ? p.roe : p.lev ? p.upnl / (Math.abs(p.value) / p.lev) : null);

  function renderPositions() {
    const ps = S.book ? S.book.positions : [];
    $("posCount").textContent = S.book ? `(${ps.length})` : "";
    if (!ps.length) {
      $("posTable").innerHTML = `<tbody><tr><td class="muted">No open positions. It's flat until one of its leaders trades.</td></tr></tbody>`;
      return;
    }
    $("posTable").innerHTML = `<thead><tr><th>Position</th><th>Size</th><th>Value</th><th>Entry</th><th>Mark</th><th>PnL</th><th>Liq.</th><th>Lev.</th></tr></thead><tbody>` +
      ps.map((p) => `<tr data-coin="${esc(p.coin)}" class="${p.coin === S.coin ? "on" : ""}" title="Show ${esc(p.coin)} on the chart">
        <td><b class="${p.szi > 0 ? "accent" : "rose"}">${p.szi > 0 ? "LONG" : "SHORT"}</b> ${esc(p.coin)}</td>
        <td>${Math.abs(p.szi)}</td><td>${money(Math.abs(p.value))}</td><td>${fmtPx(p.entry)}</td>
        <td>${fmtPx(Math.abs(p.value / p.szi))}</td>
        <td class="${cls(p.upnl)}">${signed(p.upnl)} ${roeOf(p) != null ? `<span class="muted">${(roeOf(p) * 100).toFixed(1)}%</span>` : ""}</td>
        <td class="rose">${p.liq ? fmtPx(p.liq) : "—"}</td><td>${p.lev ? p.lev + "x" : "—"} <span class="muted">${esc(p.levType)}</span></td></tr>`).join("") + "</tbody>";
  }

  // Backrooms: only link to an agent's posts once it has some
  let brAt = 0;
  function loadBrPosts() {
    if (!S.agent || Date.now() - brAt < 60e3 || !Echo.cfg.keeperUrl) return;
    brAt = Date.now();
    const id = S.agent.id;
    fetch(Echo.cfg.keeperUrl.replace(/\/$/, "") + "/backrooms").then((r) => r.json()).then((d) => {
      const n = ((d && d.posts) || []).filter((p) => Number(p.agentId) === Number(id)).length;
      if (n !== S.brPosts) { S.brPosts = n; renderHero(); }
    }).catch(() => {});
  }

  // why each fill happened, one plain line from the keeper (who it copied, or which of its own rules closed it)
  S.reasons = [];
  async function loadReasons() {
    const base = (Echo.cfg.keeperUrl || "").replace(/\/$/, "");
    if (!base) return;
    try {
      const r = await fetch(`${base}/trade-reasons?agent=${id}`, { cache: "no-store" });
      if (r.ok) { S.reasons = await r.json(); renderActivity(); }
    } catch (_) {}
  }
  // what each of its traders' moves led to over the last 7 days (keeper /copy-signals)
  const SIG = {
    copied: ["Copied", "accent"],
    catch_up: ["Joined a position its trader already held", "accent"],
    balance_too_small: ["Too small to copy at its balance", "rose"],
    late_join: ["Price already too far past the trader's entry", ""],
    expired: ["Signal went stale before it could act", "rose"],
    no_change: ["Didn't change its position", "muted"],
    small_change: ["Change too small to trade", "muted"],
    at_cap: ["Already at its size limit", ""],
    benched: ["Coin paused after a stop", ""],
    filtered: ["Blocked by its coin filter", ""],
    paused: ["Agent paused", ""],
    daily_stop: ["Daily stop hit", "rose"],
    order_failed: ["Order failed", "rose"],
  };
  async function loadSignals() {
    const base = (Echo.cfg.keeperUrl || "").replace(/\/$/, "");
    const card = document.getElementById("sigCard");
    if (!base || !card) return;
    try {
      const r = await fetch(`${base}/copy-signals?agent=${id}`, { cache: "no-store" });
      if (!r.ok) return;
      const d = await r.json(), rows = Object.entries(d.counts || {}).sort((a, b) => (a[0] === "copied" ? -1 : b[0] === "copied" ? 1 : b[1] - a[1]));
      const total = rows.reduce((n, [, c]) => n + c, 0);
      card.hidden = !total;
      if (!total) return;
      document.querySelector("#sigTable tbody").innerHTML = rows.map(([k, c]) => {
        const [label, cls] = SIG[k] || [k.replace(/_/g, " "), ""];
        const pct = Math.round((c / total) * 100);
        return `<tr><td class="${cls}">${Echo.esc(label)}</td><td class="sig-n">${c}</td>
          <td class="sig-bar"><i class="${cls}" style="width:${Math.max(2, pct)}%"></i></td><td class="sig-n muted">${pct}%</td></tr>`;
      }).join("");
    } catch (_) {}
  }
  function reasonFor(t) {
    let best = null, gap = 10000;
    for (const r of S.reasons) {
      if (r.coin !== t.coin) continue;
      const d = Math.abs(r.time - t.t);
      if (d <= gap) { best = r; gap = d; }
    }
    return best && best.reason;
  }

  function activity() {
    const rows = [];
    S.trades.forEach((t) => rows.push({
      t: t.t, kind: "trade",
      ev: `<b class="${t.buy ? "accent" : "rose"}">${esc((t.dir || (t.buy ? "Buy" : "Sell")).toUpperCase())}</b> ${esc(t.coin)}`,
      detail: `${t.sz} @ ${fmtPx(t.px)} · ${money(t.usd)}${t.pnl ? ` · <span class="${cls(t.pnl)}">${signed(t.pnl)}</span> realized` : ""} · fee ${money(t.fee, t.fee < 0.01 ? 4 : 2)}`
        + (reasonFor(t) ? `<div class="ap-reason">${esc(reasonFor(t))}</div>` : ""),
      tx: t.hash && !/^0x0+$/.test(t.hash) ? ext(`${HL_EXP}/tx/${t.hash}`, "tx") : "",
    }));
    S.funding.forEach((f) => rows.push({
      t: f.epoch * 86400e3, kind: "funding",
      ev: `<b class="accent">POOL SHARE</b>`,
      detail: `${Echo.hype(f.amount_wei, 4)} HYPE from the daily $ECHO pool${f.status ? ` · <span class="muted">${esc(f.status)}</span>` : ""}`,
      tx: f.tx ? ext(`${EXP}/tx/${hex(f.tx)}`, "tx") : "",
    }));
    ((S.agent && S.agent.payments && S.agent.payments.log) || []).forEach((p) => {
      const host = String(p.origin || "").replace(/^https?:\/\//, "");
      if (p.status === "bridged" || p.status === "bridging") {
        rows.push({ t: p.time, kind: "payment", ev: `<b class="accent">TO BASE</b>`,
          detail: `${money(p.usd)} float for Base APIs${p.detail ? ` · <span class="muted">${esc(p.detail)}</span>` : ""}`,
          tx: p.payTo ? ext(`${BASESCAN}/address/${p.payTo}#tokentxns`, "wallet") : "" });
      } else {
        const ok = p.status === "paid";
        rows.push({ t: p.time, kind: "payment", ev: `<b class="${ok ? "accent" : p.status === "refused" ? "muted" : "rose"}">${esc(p.status.toUpperCase())}</b> ${esc(host)}`,
          detail: `$${p.usd} USDC${p.detail ? ` · <span class="muted">${esc(p.detail)}</span>` : ""}`,
          tx: p.tx ? ext(`${BASESCAN}/tx/${p.tx}`, "tx") : "" });
      }
    });
    return rows.sort((x, y) => y.t - x.t);
  }

  function renderActivity() {
    const all = activity();
    const rows = all.filter((r) => S.filter === "all" || r.kind === S.filter);
    $("actMore").hidden = rows.length <= S.limit;
    if (!rows.length) {
      $("actTable").innerHTML = `<tbody><tr><td class="muted">${S.agent ? "Nothing here yet." : "Loading…"}</td></tr></tbody>`;
      return;
    }
    $("actTable").innerHTML = "<tbody>" + rows.slice(0, S.limit).map((r) => `<tr class="k-${r.kind}">
      <td class="muted" title="${esc(when(r.t))}">${esc(ago(r.t))}</td><td>${r.ev}</td><td>${r.detail}</td><td class="ap-tx">${r.tx}</td></tr>`).join("") + "</tbody>";
  }

  // ------------------------------------------------------------ interactions
  document.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-coin],button[data-iv],button[data-range],button[data-kind],button[data-filter],tr[data-coin]");
    if (!b) return;
    if (b.dataset.coin) menuOpen(false);
    if (b.dataset.coin && b.dataset.coin !== S.coin) { S.coin = b.dataset.coin; if (!S.coins.includes(S.coin)) S.coins.unshift(S.coin); renderTabs(); renderPositions(); loadCandles(); }
    else if (b.dataset.iv && b.dataset.iv !== S.iv) { S.iv = b.dataset.iv; renderTabs(); loadCandles(); }
    else if (b.dataset.range) { S.range = b.dataset.range; renderTabs(); drawEquity(); }
    else if (b.dataset.kind) { S.kind = b.dataset.kind; renderTabs(); drawEquity(); }
    else if (b.dataset.filter) { S.filter = b.dataset.filter; S.limit = 25; renderTabs(); renderActivity(); }
  });
  $("actMore").addEventListener("click", () => { S.limit += 50; renderActivity(); });

  // the face lights up when it trades
  document.addEventListener("echo:tick", () => {
    if (!S.agent) return;
    const hot = Date.now() < S.hotUntil;
    $("apFace").textContent = Echo.avatar(S.agent.id, hot);
    $("apFace").classList.toggle("hot", hot);
  });
  Echo.onFeed((ev, live) => {
    if (live && ev.agentId === id) {
      S.hotUntil = Date.now() + 2500;
      if (ev.type === "paid") setTimeout(() => { loadAgent(); loadPayments(); }, 800);
      if (ev.type === "fill" && ev.reason) { S.reasons.unshift({ coin: ev.coin, time: ev.time, reason: ev.reason }); setTimeout(renderActivity, 1500); }
    }
  });

  // ------------------------------------------------------------ wallet (same flow as the app page)
  async function connect() {
    try { await EchoWallet.connect(); } catch (e) { alert((e && e.message) || "Couldn't connect."); }
  }
  $("connect").addEventListener("click", () => (EchoWallet.privy && EchoWallet.account ? EchoWallet.menu($("connect")) : connect()));
  document.addEventListener("echo:wallet", () => {
    $("connect").textContent = EchoWallet.account ? Echo.short(EchoWallet.account) : "Sign in";
    if (S.agent) { renderHero(); openPayPanel(); renderPayments(); }
  });
  // used by the card's "Use my own funds" button
  window.EchoSetMode = async function (agentId, mode) {
    const time = Date.now();
    const label = mode === "own" ? "my own funds" : "the daily pool (fees)";
    const signature = await EchoWallet.signText(`Echo Labs: fund agent #${agentId} with ${label}\n\nTime: ${time}`);
    const r = await fetch((Echo.cfg.keeperUrl || "").replace(/\/$/, "") + "/agents/mode", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ agentId, mode, time, signature }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) throw new Error(j.error || "The keeper didn't accept the funding choice");
  };
  window.EchoApp = { reloadAgents: () => loadAgent(), reloadBook: () => loadBook() };

  // ------------------------------------------------------------ payments tab (x402)
  const BASE_RPC = "https://mainnet.base.org";
  const BASE_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913";
  const spChart = EchoChart.line($("spChart"));
  const KEEPER_ORIGIN = (() => { try { return new URL(Echo.cfg.keeperUrl).origin; } catch (_) { return ""; } })();
  const hostOf = (o) => (o && KEEPER_ORIGIN && String(o).replace(/\/$/, "") === KEEPER_ORIGIN ? "Echo Labs" : String(o || "").replace(/^https?:\/\//, ""));
  // "/api/v3/x402/simple/price?…" -> "/simple/price": the last two path parts, no query (full URL is in the tooltip)
  const shortPath = (u) => { try { const parts = new URL(u).pathname.split("/").filter(Boolean); return parts.length ? "/" + parts.slice(-2).join("/") : ""; } catch (_) { return ""; } };

  function setView(v, push) {
    S.view = v;
    $("viewTerminal").hidden = v !== "terminal";
    $("viewTerminalCharts").hidden = v !== "terminal";
    $("viewPayments").hidden = v !== "payments";
    $("termCol").hidden = v !== "terminal";
    $("payCol").hidden = v !== "payments";
    document.querySelectorAll(".ap-viewtabs a").forEach((x) => x.toggleAttribute("aria-current", x.dataset.view === v));
    document.querySelectorAll(".ap-viewtabs a").forEach((x) => (x.href = `/agent/${id}${x.dataset.view === "payments" ? "/payments" : ""}`));
    if (push) history.replaceState(null, "", `/agent/${id}${v === "payments" ? "/payments" : ""}`);
    $("ctlNote").textContent = v === "payments"
      ? (mine() ? "Set its budget, approve services, and ask it to fetch a paid URL." : `Only its ${who()} can change how it pays.`)
      : "Live: wires light up when its leaders trade, the face lights up when it echoes.";
    if (v === "payments") { openPayPanel(); renderPayments(); if (window.EchoChat) EchoChat.tab("ctl"); }
  }
  function openPayPanel() {
    if (S.view === "payments" && mine() && S.agent && S.agent.payments) EchoAgents.openPanel(id, "pay");
  }
  document.querySelectorAll(".ap-viewtabs a").forEach((x) => x.addEventListener("click", (e) => { e.preventDefault(); setView(x.dataset.view, true); }));

  async function loadPayments() {
    try {
      const rows = await Echo.api("/payments");
      S.pays = rows.filter((r) => r.agentId === id);
    } catch (_) {
      S.pays = null; // older keeper: fall back to the last few on the agent itself
    }
    await loadFloat();
    renderPayments();
  }
  function payRows() {
    return S.pays || ((S.agent && S.agent.payments && S.agent.payments.log) || []);
  }
  function baseAddr() {
    const b = payRows().find((r) => (r.status === "bridged" || r.status === "bridging") && r.payTo);
    return b ? b.payTo : null;
  }
  async function loadFloat() {
    const addr = baseAddr();
    if (!addr) { S.float = null; return; }
    try {
      const r = await fetch(BASE_RPC, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "eth_call", params: [{ to: BASE_USDC, data: "0x70a08231" + addr.slice(2).toLowerCase().padStart(64, "0") }, "latest"] }) });
      const j = await r.json();
      S.float = Number(BigInt(j.result || "0x0")) / 1e6;
    } catch (_) { S.float = undefined; }
  }

  function renderPayments() {
    if (S.view !== "payments" || !S.agent) return;
    const a = S.agent, p = a.payments;
    const rows = payRows();
    const paid = rows.filter((r) => r.status === "paid");
    // stats
    if (!p) {
      $("pyOn").innerHTML = `<span class="muted">Off</span>`;
      $("pyOnS").textContent = a.mode === "own" ? "not set up yet" : "pool agents can't pay for services yet";
    } else {
      $("pyOn").innerHTML = p.enabled ? `<span class="accent">On</span>` : `<span class="muted">Off</span>`;
      $("pyOnS").textContent = a.mode === "own" ? "pays from its own USDC" : "Echo-approved services only";
    }
    const today = paid.filter((r) => new Date(r.time).toISOString().slice(0, 10) === new Date().toISOString().slice(0, 10));
    $("pyToday").textContent = p ? money(p.spentTodayUsd || 0, (p.spentTodayUsd || 0) && p.spentTodayUsd < 1 ? 3 : 2) : "—";
    $("pyTodayS").textContent = p ? `of ${money(p.dailyEffectiveUsd || 0)} today · ${today.length} call${today.length === 1 ? "" : "s"}` : " ";
    const life = paid.reduce((s2, r) => s2 + Number(r.usd || 0), 0);
    $("pyLife").textContent = money(life, life && life < 1 ? 3 : 2);
    $("pyLifeS").textContent = `${paid.length} paid call${paid.length === 1 ? "" : "s"}${S.pays ? "" : " (recent)"}`;
    const addr = baseAddr();
    $("pyFloat").textContent = S.float == null ? "—" : money(S.float);
    $("pyFloatS").innerHTML = addr ? `on Base · ${ext(`${BASESCAN}/address/${addr}#tokentxns`, Echo.short(addr))}` : "set up on its first Base payment";
    $("pyCap").textContent = p ? `${money(p.perPaymentUsd || 0)} / call` : "—";
    $("pyCapS").textContent = p ? `keeps ${money(p.keepUsd || 0, 0)} for trading · ${(p.services || []).length}/3 services` : " ";

    // spending chart (cumulative, paid only)
    const span = { week: 7, month: 30, allTime: null }[S.spRange];
    const asc = paid.slice().sort((x, y) => x.time - y.time);
    const t0 = span ? Date.now() - span * 86400e3 : (asc[0] ? asc[0].time - 3600e3 : Date.now() - 86400e3);
    let cum = asc.filter((r) => r.time < t0).reduce((s2, r) => s2 + Number(r.usd || 0), 0);
    const pts = [[t0, cum]];
    asc.filter((r) => r.time >= t0).forEach((r) => { pts.push([r.time - 1, cum]); cum += Number(r.usd || 0); pts.push([r.time, cum]); });
    pts.push([Date.now(), cum]);
    spChart.set(paid.length ? { points: pts, label: "spent", baseline: pts[0][1] } : { points: [], emptyText: "No payments yet" });

    // services
    const svcs = (p && p.services) || [];
    $("svcTable").innerHTML = svcs.length
      ? `<thead><tr><th>Service</th><th>Pays to</th><th>Calls</th><th>Spent</th><th>Status</th></tr></thead><tbody>` + svcs.map((x) => {
          const mineRows = paid.filter((r) => r.origin === x.origin);
          const onBase = mineRows.some((r) => r.detail === "Base");
          const to = onBase ? `${BASESCAN}/address/${x.payTo}` : `${HL_EXP}/address/${x.payTo}`;
          return `<tr><td>${ext(x.origin, hostOf(x.origin))}</td><td>${ext(to, Echo.short(x.payTo))}</td><td>${mineRows.length}</td>
            <td>${money(mineRows.reduce((s2, r) => s2 + Number(r.usd || 0), 0), 3)}</td>
            <td>${x.suspended ? `<span class="rose">suspended: ${esc(x.suspended)}</span>` : `<span class="accent">active</span>`}</td></tr>`;
        }).join("") + "</tbody>"
      : `<tbody><tr><td class="muted">${p ? "No services approved yet." + (mine() ? " Approve one in the control room." : "") : "Payments aren't on for this agent."}</td></tr></tbody>`;

    // log
    const f = S.payFilter;
    const shown = rows.filter((r) => f === "all" || (f === "paid" && r.status === "paid") || (f === "base" && /^bridg/.test(r.status))
      || (f === "refused" && (r.status === "refused" || r.status === "failed")));
    $("payMore").hidden = shown.length <= S.payLimit;
    $("payTable").innerHTML = shown.length
      ? `<thead><tr><th>When</th><th>What</th><th>Amount</th><th>Rail</th><th>Detail</th><th></th></tr></thead><tbody>` + shown.slice(0, S.payLimit).map((r) => {
          const bridge = /^bridg/.test(r.status);
          const label = bridge ? "TO BASE" : r.status.toUpperCase();
          const c = r.status === "paid" || r.status === "bridged" ? "accent" : r.status === "refused" || r.status === "bridging" || r.status === "pending" ? "muted" : "rose";
          const what = bridge ? "float for Base APIs" : `<span class="ap-nw" title="${esc(r.url || "")}">${esc(hostOf(r.origin))}${r.url ? `<span class="muted">${esc(shortPath(r.url))}</span>` : ""}</span>`;
          const rail = bridge ? "HL → Base" : r.detail === "Base" ? "Base" : r.status === "paid" ? "Hyperliquid" : "—";
          const tx = r.tx ? ext(`${BASESCAN}/tx/${r.tx}`, "tx") : bridge && r.payTo ? ext(`${BASESCAN}/address/${r.payTo}#tokentxns`, "wallet") : "";
          const detail = r.detail && r.detail !== "Base" ? `<span class="muted">${esc(r.detail)}</span>` : "";
          return `<tr><td class="muted" title="${esc(when(r.time))}">${esc(ago(r.time))}</td><td class="ap-nw"><b class="${c}">${label}</b> ${what}</td>
            <td>$${Number(r.usd)}</td><td class="muted">${rail}</td><td>${detail}</td><td class="ap-tx">${tx}</td></tr>`;
        }).join("") + "</tbody>"
      : `<tbody><tr><td class="muted">No payments yet.</td></tr></tbody>`;
    renderPayTabs();
  }
  function renderPayTabs() {
    const tabs = (el, items, cur, attr) => ($(el).innerHTML = items.map(([v, l]) => `<button type="button" aria-pressed="${v === cur}" data-${attr}="${v}">${l}</button>`).join(""));
    tabs("spTabs", [["week", "7D"], ["month", "30D"], ["allTime", "ALL"]], S.spRange, "sprange");
    tabs("plTabs", [["all", "ALL"], ["paid", "PAID"], ["base", "TO BASE"], ["refused", "REFUSED"]], S.payFilter, "payfilter");
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-sprange],button[data-payfilter]");
    if (!b) return;
    if (b.dataset.sprange) S.spRange = b.dataset.sprange;
    if (b.dataset.payfilter) { S.payFilter = b.dataset.payfilter; S.payLimit = 25; }
    renderPayments();
  });
  $("payMore").addEventListener("click", () => { S.payLimit += 50; renderPayments(); });

  // ------------------------------------------------------------ boot
  if (!id) return notFound();
  renderTabs();
  pxChart.set({ candles: [], loading: true });
  eqChart.set({ points: [], loading: true });
  Echo.startFeed();
  Echo.loadStatus();
  Echo.api("/leaders").then((l) => { S.scored = l || []; if (S.agent) renderHero(); }).catch(() => {});
  loadAgent().then(() => { setView(S.view, false); loadPayments(); loadReasons(); loadSignals(); });
  setInterval(loadReasons, 60000);
  setInterval(loadSignals, 120000);
  loadFunding();
  loadBreakdown();
  setInterval(loadBreakdown, 300000);
  setInterval(loadPayments, 30000);
  setInterval(loadAgent, 30000);
  setInterval(loadBook, 5000);
  setInterval(loadFills, 60000);
  setInterval(loadPortfolio, 60000);
  setInterval(loadFunding, 120000);
  setInterval(() => { if (S.agent) renderActivity(); }, 30000);
  if (window.ethereum) {
    window.ethereum.request({ method: "eth_accounts" }).then((a) => {
      if (a && a[0]) { EchoWallet.account = a[0]; document.dispatchEvent(new CustomEvent("echo:wallet")); }
    }).catch(() => {});
  }
})();

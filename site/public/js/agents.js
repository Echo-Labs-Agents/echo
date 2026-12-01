// Live agent cards for the app page. Each card shows:
//   - the agent's ASCII face (blinks idle, lights up when it trades)
//   - a wire per leader: a slow signal always flowing, a bright packet when that leader fills
//     (straight from Hyperliquid's websocket), arriving at the agent
//   - the agent's own fills from the keeper feed, its open positions with live PnL
//   - a plain-English line saying what it's doing, or why it's idle (e.g. too small to trade)
(function () {
  const HL_INFO = "https://api.hyperliquid.xyz/info";
  const HL_WS = "wss://api.hyperliquid.xyz/ws";
  const MIN_ORDER = 10;
  const TRACK = 22;
  const RISK = ["Conservative", "Balanced", "Degen"];
  const SPIN = ["|", "/", "-", "\\"];
  const ON_PAGE = /^\/agent\/\d+/.test(location.pathname); // already on the agent's own page

  const S = { agents: new Map(), leaders: new Map(), ws: null, wsLeaders: new Set(), mids: {} };
  const esc = (s) => Echo.esc(String(s));
  const money = (x) => (x < 0 ? "−" : "") + "$" + Math.abs(x).toLocaleString(undefined, { maximumFractionDigits: x >= 100 || x <= -100 ? 0 : 2 });

  async function info(body) {
    const r = await fetch(HL_INFO, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) throw new Error("info " + r.status);
    return r.json();
  }

  // ------------------------------------------------------------ data
  async function loadBook(a) {
    if (!a.account) return;
    try {
      const s = await info({ type: "clearinghouseState", user: a.account });
      a.av = Number(s.marginSummary.accountValue) || 0;
      a.positions = (s.assetPositions || [])
        .map((p) => p.position)
        .filter((p) => Number(p.szi))
        .map((p) => ({ coin: p.coin, szi: Number(p.szi), value: Number(p.positionValue), upnl: Number(p.unrealizedPnl), lev: p.leverage && p.leverage.value }));
    } catch (_) {}
    reorderSoon();
  }

  // how active each agent is: its fills over the last 7 days, straight from Hyperliquid
  async function loadActivity(a) {
    if (!a.account) return;
    try {
      const fills = await info({ type: "userFillsByTime", user: a.account, startTime: Date.now() - 7 * 864e5 });
      a.fills7d = fills.length;
      a.lastTradeMs = fills.reduce((m, f) => Math.max(m, Number(f.time) || 0), 0);
    } catch (_) {}
    reorderSoon();
  }

  // Cards with open positions come first, the busiest of them on top; then the rest, busiest first.
  const lastTrade = (a) => Math.max(a.lastTradeMs || 0, Echo.lastFillAt[a.id] || 0, (a.fills[0] && a.fills[0].time) || 0);
  function ranked() {
    return [...S.agents.values()].sort((x, y) =>
      (y.positions.length > 0) - (x.positions.length > 0) || (y.fills7d || 0) - (x.fills7d || 0)
      || lastTrade(y) - lastTrade(x) || y.id - x.id).map((a) => a.id);
  }
  let reorderTimer = 0;
  function reorderSoon() { clearTimeout(reorderTimer); reorderTimer = setTimeout(reorder, 400); }
  function reorder() {
    const box = S.container;
    if (!box || ON_PAGE) return;
    const want = ranked(), have = [...box.children].map((c) => Number((c.id || "").replace("acard-", "")));
    if (want.join(",") === have.join(",")) return;
    want.forEach((id) => { const el = document.getElementById("acard-" + id); if (el) box.appendChild(el); });
  }

  function connectWs() {
    if (S.ws && S.ws.readyState <= 1) return;
    const ws = (S.ws = new WebSocket(HL_WS));
    S.wsLeaders = new Set();
    ws.onopen = () => subscribeLeaders();
    ws.onmessage = (m) => {
      let msg;
      try { msg = JSON.parse(m.data); } catch (_) { return; }
      if (msg.channel !== "userFills" || !msg.data || msg.data.isSnapshot) return;
      const user = (msg.data.user || "").toLowerCase();
      (msg.data.fills || []).forEach((f) => leaderFill(user, f));
    };
    ws.onclose = () => setTimeout(connectWs, 3000);
    ws.onerror = () => ws.close();
  }
  setInterval(() => { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify({ method: "ping" })); }, 30000);

  function subscribeLeaders() {
    if (!S.ws || S.ws.readyState !== 1) return;
    for (const l of S.leaders.keys()) {
      if (S.wsLeaders.has(l)) continue;
      S.ws.send(JSON.stringify({ method: "subscribe", subscription: { type: "userFills", user: l } }));
      S.wsLeaders.add(l);
    }
  }

  function leaderFill(leader, f) {
    const now = Date.now();
    const buy = f.side === "B";
    for (const a of S.agents.values()) {
      const i = a.leaders.indexOf(leader);
      if (i < 0) continue;
      a.packets.push({ lane: i, t0: now, dur: 1300, buy, label: `${buy ? "B" : "S"} ${f.coin}` });
      a.lastLeaderMove = { leader, coin: f.coin, buy, t: now };
    }
  }

  function agentFill(ev) {
    const a = S.agents.get(ev.agentId);
    if (!a) return;
    a.hotUntil = Date.now() + 2200;
    a.fills.unshift(ev);
    a.fills = a.fills.slice(0, 4);
    const card = document.getElementById("acard-" + a.id);
    if (card) { card.classList.remove("flash"); void card.offsetWidth; card.classList.add("flash"); }
    a.fills7d = (a.fills7d || 0) + 1;
    a.lastTradeMs = Date.now();
    setTimeout(() => loadBook(a), 1500);
  }

  // ------------------------------------------------------------ what is it doing?
  function stateLine(a) {
    const now = Date.now();
    if (a.status === "Pending") return { text: `${SPIN[Math.floor(Echo.tick / 3) % 4]} Setting up its Hyperliquid account: usually a few minutes`, cls: "muted" };
    if (a.status === "Stopped") return { text: "Daily stop hit: sitting out until the next UTC day", cls: "rose" };
    if (a.status === "Retired") return { text: "Retired by its deployer", cls: "muted" };
    const c = a.controls || {};
    if (c.paused) {
      if (c.pausedReason === "drawdown stop") return { text: `Paused: agent stop hit (down ${c.maxDrawdownPct}% from its peak). Its deployer can resume it.`, cls: "rose" };
      if (c.pausedReason === "profit target") return { text: `Paused: profit target hit (up ${c.takeProfitPct}%). Its deployer can resume it.`, cls: "accent" };
      return { text: "Paused by its deployer: not copying, no open positions", cls: "muted" };
    }
    if (now < a.hotUntil && a.fills[0]) {
      const f = a.fills[0];
      return { text: `Echoing: ${f.side} ${f.coin} ${money(Number(f.notional) || 0)}`, cls: f.side === "SHORT" ? "rose" : "accent" };
    }
    const eq = a.av != null ? a.av : a.equity || 0;
    if (a.caps) {
      const frac = (a.caps.maxPositionBps / 10000) * a.caps.maxLeverage;
      const cap = eq * frac;
      if (cap < MIN_ORDER) {
        const need = Math.ceil(MIN_ORDER / frac / 5) * 5;
        return { text: `Too small to trade: max ${money(cap)} per coin, orders need $${MIN_ORDER}. Needs about $${need} to start.`
          + (a.mode === "own" ? " Use Fund to add USDC." : " It stays in the daily pool until the pool funds it."), cls: "warn" };
      }
    }
    const idle = (a.leaderInfo || []).filter((x) => x.inactive);
    if (idle.length && idle.length === a.leaders.length && !(a.positions || []).length) {
      return { text: `Its leader${idle.length > 1 ? "s haven't" : " hasn't"} traded in ${idleFor(Math.max(...idle.map((x) => x.lastFillMs || 0)))}, so it has nothing to copy. Its deployer can switch leaders.`, cls: "warn" };
    }
    if (a.lastLeaderMove && now - a.lastLeaderMove.t < 4000) {
      return { text: `${Echo.short(a.lastLeaderMove.leader)} ${a.lastLeaderMove.buy ? "bought" : "sold"} ${a.lastLeaderMove.coin}: sizing the echo`, cls: "accent" };
    }
    const spin = SPIN[Math.floor(Echo.tick / 3) % 4];
    const n = a.leaders.length;
    return { text: `${spin} Watching ${n} leader${n === 1 ? "" : "s"}${a.positions.length ? `, holding ${a.positions.length} position${a.positions.length === 1 ? "" : "s"}` : ""}`, cls: "muted" };
  }

  // ------------------------------------------------------------ render
  function wire(a, lane) {
    // slow flowing signal + packets travelling left -> right
    const now = Date.now();
    const cells = new Array(TRACK).fill(null).map((_, k) => ((k - Math.floor(Echo.tick / 2)) % 5 === 0 ? { ch: "·", c: "dim" } : { ch: "-", c: "line" }));
    let label = null;
    a.packets.forEach((p) => {
      if (p.lane !== lane) return;
      const t = (now - p.t0) / p.dur;
      if (t < 0 || t > 1) return;
      const x = Math.min(TRACK - 1, Math.floor(t * TRACK));
      const col = p.buy ? "accent" : "rose";
      cells[x] = { ch: "●", c: col };
      if (x > 0) cells[x - 1] = { ch: "•", c: col };
      if (x > 1) cells[x - 2] = { ch: "·", c: col };
      label = { text: p.label, c: col };
    });
    const leader = a.leaders[lane];
    const hot = a.packets.some((p) => p.lane === lane && now - p.t0 < p.dur);
    const li = (a.leaderInfo || []).find((x) => x.address === leader) || {};
    const out = li.benched || li.slipping;
    const shown = out && li.standIn ? li.standIn : leader;
    let html = `<span class="${hot ? "accent" : li.inactive || (out && !li.standIn) ? "rose" : "muted"}">${esc(Echo.short(shown))}</span> `;
    html += cells.map((c) => `<span class="${c.c}">${c.ch}</span>`).join("");
    html += `<span class="${hot ? "accent" : "dim"}">▸</span>`;
    if (label) html += ` <span class="${label.c}">${esc(label.text)}</span>`;
    else if (out && li.standIn) html += ` <span class="muted">stand-in for ${esc(Echo.short(leader))} (${li.benched ? "benched" : "slipping"})</span>`;
    else if (li.benched) html += ` <span class="rose">benched: copies lost money</span>`;
    else if (li.slipping) html += ` <span class="rose">slipping</span>`;
    else if (li.inactive) html += ` <span class="rose">idle ${idleFor(li.lastFillMs)}</span>`;
    return html;
  }

  function idleFor(ms) {
    if (!ms) return "7d+";
    const h = (Date.now() - ms) / 3600000;
    return h < 48 ? Math.round(h) + "h" : Math.round(h / 24) + "d";
  }

  function cardHtml(a) {
    const risk = RISK[a.risk] || "";
    return `<article class="acard" id="acard-${a.id}">
      <header>
        <b>#${a.id} ${esc(a.name)} <span class="amode" data-k="mode"></span></b>
        <span class="astatus" data-k="status"></span>
      </header>
      <div class="abody">
        <pre class="aface" data-k="face"></pre>
        <div class="ameta">
          <div><span class="k">EQUITY</span><span class="v" data-k="equity">—</span></div>
          <div><span class="k">RISK</span><span class="v">${esc(risk)}</span></div>
          <div><span class="k">ACCOUNT</span><span class="v">${a.account ? `<a href="https://app.hyperliquid.xyz/explorer/address/${a.account}" target="_blank" rel="noopener">${esc(Echo.short(a.account))}</a>` : "—"}</span></div>
        </div>
      </div>
      <div class="apool" data-k="pool"></div>
      <pre class="awires" data-k="wires"></pre>
      <div class="aline" data-k="line"></div>
      <div class="actl-sum" data-k="ctl"></div>
      <div class="apos" data-k="pos"></div>
      <div class="afills" data-k="fills"></div>
      <div class="apays" data-k="pays"></div>
      <div class="afund" data-k="fund"></div>
      ${ON_PAGE ? "" : `<a class="btn aview" data-k="view" href="/agent/${a.id}">${isMine(a) ? "Control agent →" : "View agent →"}</a>`}
    </article>`;
  }

  function paint() {
    const now = Date.now();
    for (const a of S.agents.values()) {
      const card = document.getElementById("acard-" + a.id);
      if (!card) continue;
      a.packets = a.packets.filter((p) => now - p.t0 < p.dur + 200);
      const hot = now < a.hotUntil;
      card.classList.toggle("hot", hot);
      const q = (k) => card.querySelector(`[data-k="${k}"]`);
      q("face").textContent = Echo.avatar(a.id, hot || a.packets.length > 0);
      q("wires").innerHTML = a.leaders.length ? a.leaders.map((_, i) => wire(a, i)).join("\n") : `<span class="dim">no leaders</span>`;
      const st = stateLine(a);
      q("line").className = "aline " + st.cls;
      q("line").textContent = st.text;
      if (Echo.tick % 10 === 0) {
        q("ctl").textContent = ctlSummary(a);
        const view = q("view");
        if (view) view.textContent = isMine(a) ? "Control agent →" : "View agent →";
        q("mode").textContent = a.mode === "own" ? "OWN FUNDS" : "POOL";
        q("mode").className = "amode " + (a.mode === "own" ? "own" : "pool");
        const color = { Live: "accent", Stopped: "rose", Pending: "muted", Retired: "dim" }[a.status] || "muted";
        q("status").className = "astatus " + color;
        q("status").textContent = a.status === "Live" ? "● LIVE" : a.status === "Pending" ? "○ SETTING UP" : a.status === "Stopped" ? "■ DAILY STOP" : a.status.toUpperCase();
        const eq = a.av != null ? a.av : a.equity;
        q("equity").textContent = eq != null ? money(eq) : "—";
        q("pos").innerHTML = a.positions.length
          ? a.positions.map((p) => `<span><b class="${p.szi > 0 ? "accent" : "rose"}">${p.szi > 0 ? "LONG" : "SHORT"} ${esc(p.coin)}</b> ${money(p.value)}${p.lev ? " · " + p.lev + "x" : ""} <span class="${p.upnl >= 0 ? "accent" : "rose"}">${p.upnl >= 0 ? "+" : "−"}$${Math.abs(p.upnl).toFixed(2)}</span></span>`).join("")
          : `<span class="dim">no open positions</span>`;
        q("fills").innerHTML = a.fills.length
          ? a.fills.slice(0, 3).map((f) => `<span><b class="${f.side === "SHORT" ? "rose" : f.side === "CLOSE" ? "" : "accent"}">${esc(f.side)}</b> ${esc(f.coin)} ${money(Number(f.notional) || 0)}<i>${ago(f.time)}</i></span>`).join("")
          : `<span class="dim">no trades yet</span>`;
        const pf = a.poolFunding;
        q("pool").innerHTML = pf && pf.usd > 0
          ? `<span class="k">FROM THE POOL</span> <b class="accent">+$${Number(pf.usd).toFixed(2)}</b> <span class="muted">· ${pf.count} payout${pf.count === 1 ? "" : "s"}${pf.lastMs ? " · last " + ago(pf.lastMs) + " ago" : ""}</span>`
          : "";
        const pay = a.payments;
        q("pays").innerHTML = pay && (pay.enabled || (pay.log || []).length)
          ? `<span class="k">PAYMENTS</span> <span class="muted">$${(pay.spentTodayUsd || 0).toFixed(2)} of $${(pay.dailyEffectiveUsd || 0).toFixed(2)} today</span>`
            + (pay.log || []).filter((l) => l.status === "paid").slice(0, 2).map((l) => `<span><b class="accent">PAID</b> $${l.usd} · ${esc(host(l.origin))}<i>${ago(l.time)}</i></span>`).join("")
          : "";
      }
    }
  }

  function ago(ms) {
    const s = Math.max(0, Math.floor((Date.now() - (ms || Date.now())) / 1000));
    if (s < 60) return s + "s";
    if (s < 3600) return Math.floor(s / 60) + "m";
    if (s < 86400) return Math.floor(s / 3600) + "h";
    return Math.floor(s / 86400) + "d";
  }

  // ------------------------------------------------------------ fund (deployer tops up from Hyperliquid)
  const isMine = (a) => window.EchoWallet && EchoWallet.account && a.deployer && EchoWallet.account.toLowerCase() === a.deployer;
  const canAct = (a) => isMine(a) && a.account && (a.status === "Live" || a.status === "Stopped");
  const canFund = (a) => canAct(a) && a.mode === "own";

  function needToTrade(a) {
    if (!a.caps) return null;
    const frac = (a.caps.maxPositionBps / 10000) * a.caps.maxLeverage;
    return Math.ceil(MIN_ORDER / frac / 5) * 5;
  }

  function renderFund(a) {
    const card = document.getElementById("acard-" + a.id);
    if (!card) return;
    const el = card.querySelector('[data-k="fund"]');
    const mine = isMine(a) && a.status !== "Retired";
    if (!mine) { el.innerHTML = ""; a.panel = null; return; }
    // deployed as own-funds but the signature didn't go through: let them finish it
    const chooseMode = !a.modeLocked && a.mode !== "own"
      ? `<button type="button" class="btn afund-btn" data-act="set-own" data-id="${a.id}">Use my own funds</button>` : "";
    if (!canAct(a)) {
      el.innerHTML = chooseMode ? `<div class="aact-row">${chooseMode}</div><span class="muted">Only if you deployed it to run on your own USDC. Can't be changed later.</span>` : "";
      a.panel = null;
      return;
    }
    if (a.panel === "ctl") { renderControls(a, el); return; }
    if (a.panel === "leaders") { renderLeaders(a, el); return; }
    if (a.panel === "pay" && a.payments) { renderPayments(a, el); return; }
    if (a.panel === "withdraw" && a.mode === "own") { renderWithdraw(a, el); return; }
    if (a.panel !== "fund" || !canFund(a)) {
      const paused = a.controls && a.controls.paused;
      el.innerHTML = `<div class="aact-row">
        ${a.mode === "own" ? `<button type="button" class="btn ghost afund-btn" data-act="open-fund" data-id="${a.id}">Fund</button>
        <button type="button" class="btn ghost afund-btn" data-act="open-withdraw" data-id="${a.id}">Withdraw</button>
        <button type="button" class="btn ghost afund-btn" data-act="open-pay" data-id="${a.id}">Payments</button>` : ""}
        <button type="button" class="btn ghost afund-btn" data-act="open-ctl" data-id="${a.id}">Controls</button>
        <button type="button" class="btn ghost afund-btn" data-act="open-leaders" data-id="${a.id}">Leaders</button>
        ${a.mode !== "own" && a.payments ? `<button type="button" class="btn ghost afund-btn" data-act="open-pay" data-id="${a.id}">Payments</button>` : ""}
        ${paused ? `<button type="button" class="btn afund-btn" data-act="resume" data-id="${a.id}">Resume</button>` : ""}
        ${chooseMode}
      </div>`;
      return;
    }
    const need = needToTrade(a);
    const eq = a.av != null ? a.av : a.equity || 0;
    const hint = need && eq < need ? `<span class="warn">Needs about $${need} in total to start trading (has ${money(eq)}).</span>` : "";
    const src = a.fundSrc || "hl";
    const tab = (id, label) => `<button type="button" class="afund-src" aria-pressed="${src === id}" data-act="src-${id}" data-id="${a.id}">${label}</button>`;
    el.innerHTML = `<div class="afund-panel">
      <div class="afund-srcs" role="group" aria-label="Deposit from">${tab("hl", "Hyperliquid balance")}${tab("evm", "HyperEVM wallet")}</div>
      <label for="famt-${a.id}">Amount (USDC)</label>
      <div class="afund-row">
        <input id="famt-${a.id}" type="number" min="5" step="0.01" inputmode="decimal" placeholder="${need && eq < need ? need - Math.floor(eq) : 50}">
        <button type="button" class="btn" data-act="send" data-id="${a.id}">${src === "evm" ? "Deposit from HyperEVM" : "Send from Hyperliquid"}</button>
        <button type="button" class="btn ghost" data-act="close" data-id="${a.id}" aria-label="Cancel">Cancel</button>
      </div>
      <span class="muted" data-k="avail">Checking your balance…</span>
      ${hint}
      <ul>
        ${src === "evm"
          ? `<li>Deposits USDC from your wallet on HyperEVM straight into the agent's Hyperliquid account, through Circle's official deposit contract.</li>
        <li>Two wallet steps the first time (approve USDC, then deposit), and a little HYPE on HyperEVM for gas.</li>`
          : `<li>Moves USDC from your own Hyperliquid balance to the agent's account. One signature, no gas.</li>`}
        <li>Counted as a deposit, never as profit.</li>
        <li>You keep 80% of the profit it makes; 10% goes to $ECHO buybacks and 10% to dev, taken when profit is settled or withdrawn.</li>
        <li>Withdraw any time with the Withdraw button, back to your own Hyperliquid account.</li>
      </ul>
      <div class="afund-msg" data-k="fmsg" role="status"></div>
    </div>`;
    const show = (t) => { const n = el.querySelector('[data-k="avail"]'); if (n) n.textContent = t; };
    if (src === "evm") {
      EchoWallet.evmBalances(EchoWallet.account)
        .then((b) => show(`In your wallet on HyperEVM: ${money(b.usdc)} USDC · ${b.hype.toFixed(4)} HYPE for gas`))
        .catch(() => show("Couldn't read your HyperEVM balance."));
    } else {
      EchoWallet.hlAvailable(EchoWallet.account)
        .then((usd) => show(`Available on Hyperliquid: ${money(usd)}` + (usd < 5 ? " (or switch to HyperEVM wallet)" : "")))
        .catch(() => show("Couldn't read your Hyperliquid balance."));
    }
  }

  async function sendFund(a, btn) {
    const card = document.getElementById("acard-" + a.id);
    const input = card.querySelector(`#famt-${a.id}`);
    const msg = card.querySelector('[data-k="fmsg"]');
    const amt = Math.floor(Number(input.value) * 100) / 100;
    if (!(amt >= 5)) { msg.className = "afund-msg rose"; msg.textContent = "Enter at least $5."; return; }
    btn.disabled = true;
    msg.className = "afund-msg muted";
    msg.textContent = "Confirm the transfer in your wallet…";
    try {
      if ((a.fundSrc || "hl") === "evm") {
        await EchoWallet.evmDeposit({ recipient: a.account, amount: amt, onStep: (t) => (msg.textContent = t) });
      } else {
        await EchoWallet.hlUsdSend({ destination: a.account, amount: amt });
      }
      msg.className = "afund-msg accent";
      msg.textContent = `Sent ${money(amt)} to #${a.id} ${a.name}. It shows on the card in a few seconds.`;
      input.value = "";
      setTimeout(() => loadBook(a), 2500);
    } catch (e) {
      msg.className = "afund-msg rose";
      msg.textContent = (e && e.message) || "Transfer failed.";
    } finally {
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------ withdraw (own-funds agents)
  function renderWithdraw(a, el) {
    const eq = a.av != null ? a.av : a.equity || 0;
    const basis = a.hwm != null ? a.hwm : eq;
    const profit = eq - basis;
    const fee = profit >= 5 ? Math.floor(profit * 0.2 * 100) / 100 : 0;
    el.innerHTML = `<div class="afund-panel">
      <label for="wamt-${a.id}">Withdraw (USDC)</label>
      <div class="afund-row">
        <input id="wamt-${a.id}" type="number" min="1" step="0.01" inputmode="decimal" placeholder="all">
        <button type="button" class="btn" data-act="withdraw" data-id="${a.id}">Withdraw to my Hyperliquid</button>
        <button type="button" class="btn ghost" data-act="close" data-id="${a.id}">Cancel</button>
      </div>
      <span class="muted" data-k="wfree">Checking what's free…</span>
      <span class="muted">${fee ? `Profit since your last settlement is ${money(profit)}, so ${money(fee)} (20%) is taken first: half to $ECHO buybacks, half to dev.` : "No unsettled profit, so no fee."}</span>
      <ul>
        <li>Leave the amount empty to withdraw everything that's free.</li>
        <li>Paid to your own Hyperliquid account (the deployer wallet), never anywhere else.</li>
        <li>Money in open positions isn't free: pause the agent first to close them and withdraw it all.</li>
      </ul>
      <div class="afund-msg" data-k="fmsg" role="status"></div>
    </div>`;
    EchoWallet.hlAvailable(a.account).then((usd) => {
      const n = el.querySelector('[data-k="wfree"]');
      if (n) n.textContent = `Free to withdraw now: about ${money(Math.max(usd - fee, 0))}`;
    }).catch(() => {});
  }

  async function sendWithdraw(a, btn) {
    const card = document.getElementById("acard-" + a.id);
    const input = card.querySelector(`#wamt-${a.id}`);
    const msg = card.querySelector('[data-k="fmsg"]');
    const raw = input.value.trim();
    const amount = raw === "" ? "all" : (Math.floor(Number(raw) * 100) / 100).toFixed(2);
    if (amount !== "all" && !(Number(amount) >= 1)) { msg.className = "afund-msg rose"; msg.textContent = "Enter at least $1, or leave it empty for everything."; return; }
    const what = amount === "all" ? "all available USDC" : `${amount} USDC`;
    const time = Date.now();
    btn.disabled = true;
    msg.className = "afund-msg muted";
    msg.textContent = "Sign the withdrawal in your wallet…";
    try {
      const signature = await EchoWallet.signText(`Echo Labs: withdraw ${what} from agent #${a.id} to my Hyperliquid account\n\nTime: ${time}`);
      msg.textContent = "Withdrawing…";
      const r = await fetch((Echo.cfg.keeperUrl || "").replace(/\/$/, "") + "/agents/withdraw", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agentId: a.id, amount, time, signature }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) throw new Error(j.error || "The withdrawal didn't go through");
      msg.className = "afund-msg accent";
      msg.textContent = j.dryRun ? `Dry run: would send ${money(j.amount)}.` : `Sent ${money(j.amount)} to your Hyperliquid account${j.fee ? ` (fee ${money(j.fee)})` : ""}.`;
      input.value = "";
      setTimeout(() => loadBook(a), 2500);
    } catch (e) {
      msg.className = "afund-msg rose";
      msg.textContent = (e && e.message) || "Withdrawal failed.";
    } finally {
      btn.disabled = false;
    }
  }

  async function setOwn(a, btn) {
    if (!confirm(`Set agent #${a.id} to run only on your own funds? It won't get pool money, and this can't be changed.`)) return;
    btn.disabled = true;
    try {
      await window.EchoSetMode(a.id, "own");
      a.mode = "own"; a.modeLocked = true;
      renderFund(a);
    } catch (e) {
      alert((e && e.message) || "Couldn't set it.");
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------ change leaders (one tx from the deployer)
  let scored = null; // /leaders, cached for the session
  async function scoredLeaders() {
    if (!scored) scored = Echo.api("/leaders").catch(() => { scored = null; return []; });
    return scored;
  }
  const lastTradeText = (ms) => (ms ? `last trade ${idleFor(ms)} ago` : "");

  function renderLeaders(a, el) {
    if (!a.draft) a.draft = a.leaders.slice();
    const draft = a.draft;
    const info = (addr) => (a.leaderInfo || []).find((x) => x.address === addr) || (a.scored || []).find((x) => x.address === addr) || {};
    const chip = (addr) => {
      const i = info(addr);
      const note = i.benched ? `<span class="rose">benched${i.standIn ? `, ${esc(Echo.short(i.standIn))} standing in` : ""}</span>`
        : i.inactive ? `<span class="rose">idle ${idleFor(i.lastFillMs)}</span>` : i.lastFillMs ? `<span class="muted">${lastTradeText(i.lastFillMs)}</span>` : "";
      const sc = (a.scored || []).find((x) => x.address === addr);
      return `<span class="aldr-chip">${esc(Echo.short(addr))} ${note}${sc ? Echo.marketTags(sc, true) : ""}
        <button type="button" data-act="ldr-del" data-addr="${addr}" data-id="${a.id}" aria-label="Remove ${esc(addr)}">×</button></span>`;
    };
    const changed = draft.slice().sort().join() !== a.leaders.slice().sort().join();
    el.innerHTML = `<div class="afund-panel">
      <label>Leaders it copies (1–3)</label>
      <div class="aldr-chips">${draft.length ? draft.map(chip).join("") : '<span class="muted">None picked yet.</span>'}</div>
      ${draft.length < 3 ? `<label>Trading style</label>
      <div class="aldr-styles" role="radiogroup" aria-label="Trading style">${Echo.LEADER_STYLES.map((st) =>
        `<button type="button" class="aldr-style" role="radio" aria-checked="${(a.ldrStyle || "best") === st.id}" data-act="ldr-style" data-style="${st.id}" data-id="${a.id}" title="${esc(st.hint)}">${esc(st.label)}</button>`).join("")}</div>
      <div class="muted aldr-hint">${esc(Echo.leaderStyle(a.ldrStyle).hint)}. Suggested picks are marked ★.</div>
      <div class="afund-row"><input id="lq-${a.id}" data-ldr-q="${a.id}" type="search" placeholder="search all scored leaders by address" value="${esc(a.ldrQuery || "")}" spellcheck="false" autocomplete="off"></div>
      <div class="aldr-picks" id="ldrl-${a.id}">${leaderPicks(a)}</div>
      <div class="afund-row">
        <input id="ladd-${a.id}" type="text" placeholder="or paste any Hyperliquid wallet 0x…" spellcheck="false" autocomplete="off">
        <button type="button" class="btn ghost" data-act="ldr-paste" data-id="${a.id}">Add</button>
      </div>` : ""}
      <div class="afund-row">
        <button type="button" class="btn" data-act="ldr-save" data-id="${a.id}" ${changed && draft.length ? "" : "disabled"}>Save leaders (1 tx on Elysium)</button>
        <button type="button" class="btn ghost" data-act="close" data-id="${a.id}">Cancel</button>
      </div>
      <ul>
        <li>The agent starts copying the new leaders within about a minute. Positions from a leader you drop are closed.</li>
        <li>Same account, funds and controls. Nothing is redeployed and there's no deploy fee, just gas.</li>
        <li>Only you, the deployer, can change this.</li>
      </ul>
      <div class="afund-msg" data-k="fmsg" role="status"></div>
    </div>`;
    if (a.scored == null) scoredLeaders().then((list) => { a.scored = list; if (a.panel === "leaders") renderFund(a); });
  }

  // the pick list: every scored leader that fits the chosen style (best first), filtered by the search box
  function leaderPicks(a) {
    if (a.scored == null) return '<span class="muted">Loading scored leaders…</span>';
    const st = Echo.leaderStyle(a.ldrStyle);
    const q = (a.ldrQuery || "").trim().toLowerCase();
    const ranked = Echo.rankLeaders(a.scored, st.id);
    const top = new Set(ranked.slice(0, 3).map((l) => l.address));
    let list = q ? a.scored.filter((l) => l.address.includes(q) || String(l.name || "").toLowerCase().includes(q))
      .sort((x, y) => (top.has(y.address) - top.has(x.address)) || y.score - x.score) : ranked;
    list = list.filter((l) => !a.draft.includes(l.address));
    if (!list.length) {
      return `<span class="muted">${q ? "No scored leader matches that. You can still paste any wallet below."
        : st.id === "proven" ? "No copy history yet: agents need a few closed trades with a leader first." : `No active leaders fit "${esc(st.label)}" right now.`}</span>`;
    }
    const total = list.length;
    if (!a.ldrAll) list = list.slice(0, 8);
    return list.map((l) => {
      const star = top.has(l.address) && !q;
      return `<button type="button" class="aldr-pick${star ? " sug" : ""}" data-act="ldr-add" data-addr="${l.address}" data-id="${a.id}">
        <b>${star ? '<span class="accent" title="Suggested for this style">★</span> ' : ""}${esc(Echo.short(l.address))}</b> <span class="${l.roi30d >= 0 ? "accent" : "rose"}">${l.roi30d >= 0 ? "+" : ""}${Math.round(l.roi30d * 100)}%</span>
        <span class="muted">${esc(st.why(l))}</span>
        <span class="muted">${[st.id === "best" ? "" : "score " + l.score, l.lastFillMs ? "traded " + idleFor(l.lastFillMs) + " ago" : ""].filter(Boolean).join(" · ")}</span>
        ${Echo.marketTags(l)}</button>`;
    }).join("") + (total > 8 ? `<button type="button" class="btn ghost aldr-more" data-act="ldr-more" data-id="${a.id}">${a.ldrAll ? "Show fewer" : `Show all ${total}`}</button>` : "");
  }

  function leaderEdit(a, act, b) {
    const say = (t) => { const m = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`); if (m) { m.className = "afund-msg rose"; m.textContent = t; } };
    if (act === "ldr-style") { a.ldrStyle = b.dataset.style; a.ldrAll = false; }
    else if (act === "ldr-more") a.ldrAll = !a.ldrAll;
    else if (act === "ldr-del") a.draft = a.draft.filter((x) => x !== b.dataset.addr);
    else if (act === "ldr-add" && a.draft.length < 3 && !a.draft.includes(b.dataset.addr)) a.draft.push(b.dataset.addr);
    else if (act === "ldr-paste") {
      const v = (document.getElementById("ladd-" + a.id).value || "").trim().toLowerCase();
      if (!EchoWallet.isAddress(v)) return say("That isn't a wallet address.");
      if (a.draft.includes(v)) return say("Already on the list.");
      if (a.draft.length >= 3) return say("Three leaders at most.");
      a.draft.push(v);
    }
    renderFund(a);
  }

  async function saveLeaders(a, btn) {
    const st = Echo.status;
    const msg = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`);
    const say = (t, c) => { msg.className = "afund-msg " + (c || ""); msg.textContent = t; };
    if (!st || !st.registry) return say("Can't reach the keeper right now.", "rose");
    if (st.registryPaused) return say("Changes are paused right now.", "rose");
    btn.disabled = true;
    try {
      say("Confirm in your wallet…");
      const hash = await EchoWallet.setLeaders({ registry: st.registry, chainId: st.chainId, id: a.id, leaders: a.draft });
      say("Sent. Waiting for Elysium to confirm…");
      const r = await EchoWallet.waitReceipt(hash);
      if (!r || r.status !== "0x1") throw new Error("The transaction failed on-chain.");
      a.leaders = a.draft.slice();
      a.pendingLeaders = { list: a.leaders.slice(), until: Date.now() + 3 * 60000 }; // until the keeper re-reads the chain
      a.leaders.forEach((l) => S.leaders.set(l, true));
      a.leaderInfo = a.leaders.map((addr) => (a.scored || []).find((x) => x.address === addr) || { address: addr });
      a.draft = null; a.panel = null;
      const card = document.getElementById("acard-" + a.id);
      if (card) card.outerHTML = cardHtml(a);
      renderFund(a);
      subscribeLeaders();
      const m2 = document.querySelector(`#acard-${a.id} [data-k="fund"]`);
      if (m2) m2.insertAdjacentHTML("beforeend", `<div class="afund-msg accent">Leaders updated. The agent switches over within about a minute.</div>`);
    } catch (e) {
      say((e && e.message) || "Couldn't update leaders.", "rose");
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------ payments (x402: the agent pays from its own funds)
  const host = (origin) => String(origin || "").replace(/^https?:\/\//, "");
  const KEEPER = () => (Echo.cfg.keeperUrl || "").replace(/\/$/, "");
  async function keeperPost(path, body) {
    const r = await fetch(KEEPER() + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.error) throw new Error(j.error || "The keeper rejected that");
    return j;
  }
  function payDraft(a) {
    if (!a.payDraft) {
      const p = a.payments || {};
      a.payDraft = { enabled: !!p.enabled, dailyUsd: p.dailyUsd ?? 0.5, perPaymentUsd: p.perPaymentUsd ?? 0.05,
        keepUsd: p.keepUsd ?? 10, services: (p.services || []).map((x) => ({ origin: x.origin, payTo: x.payTo, suspended: x.suspended })) };
    }
    return a.payDraft;
  }
  function readPayForm(a) {
    const f = document.getElementById("payf-" + a.id);
    if (!f) return;
    const d = payDraft(a);
    d.enabled = f.elements.enabled.checked;
    for (const k of ["dailyUsd", "perPaymentUsd", "keepUsd"]) d[k] = Number(f.elements[k].value);
  }

  function renderPayments(a, el) {
    const d = payDraft(a);
    const p = a.payments || {};
    const svc = (x) => `<span class="aldr-chip">${esc(host(x.origin))} <span class="muted">→ ${esc(Echo.short(x.payTo))}</span>
      ${x.suspended ? `<span class="rose">suspended: ${esc(x.suspended)}</span>` : ""}
      <button type="button" data-act="pay-del" data-origin="${esc(x.origin)}" data-id="${a.id}" aria-label="Remove ${esc(x.origin)}">×</button></span>`;
    const pr = a.probe;
    const log = (p.log || []).slice(0, 5);
    const caps = p.caps || { dailyUsd: 5, perPaymentUsd: 1 };
    const curated = p.curatedOnly ? (p.curated || []) : null;
    const picked = (o) => d.services.some((x) => x.origin === o);
    el.innerHTML = `<div class="afund-panel">
      <form id="payf-${a.id}" class="actl-grid" onsubmit="return false">
        <label class="apay-on"><input type="checkbox" name="enabled" ${d.enabled ? "checked" : ""}> ${a.mode === "own" ? "Let this agent pay for things from its own USDC" : "Let this agent pay Echo-approved services from its pool funding"}</label>
        <label>Daily budget <i>cap $${caps.dailyUsd}${curated ? " (pool agents)" : ", and 5% of equity"}</i><span class="actl-in">$<input name="dailyUsd" type="number" min="0.01" max="${caps.dailyUsd}" step="0.01" value="${d.dailyUsd}"></span></label>
        <label>Per payment <i>cap $${caps.perPaymentUsd}</i><span class="actl-in">$<input name="perPaymentUsd" type="number" min="0.01" max="${caps.perPaymentUsd}" step="0.01" value="${d.perPaymentUsd}"></span></label>
        <label>Keep for trading <i>never pay below this</i><span class="actl-in">$<input name="keepUsd" type="number" min="0" step="1" value="${d.keepUsd}"></span></label>
      </form>
      ${curated ? `<label>Services (Echo-approved for pool agents)</label>
      <div class="aldr-chips">${curated.length ? curated.map((c) => `<button type="button" class="aldr-pick" aria-pressed="${picked(c.origin)}" data-act="pay-cur" data-origin="${esc(c.origin)}" data-payto="${esc(c.payTo)}" data-id="${a.id}">${picked(c.origin) ? "✓ " : ""}${esc(host(c.origin))}</button>`).join("") : '<span class="muted">Echo hasn\'t approved any services for pool agents yet.</span>'}</div>
      <span class="muted">This agent runs on the daily pool, so it can only pay services Echo has approved.</span>` : `
      <label>Approved services (up to 3)</label>
      <div class="aldr-chips">${d.services.length ? d.services.map(svc).join("") : '<span class="muted">None yet. The agent can only pay services you approve.</span>'}</div>`}
      ${!curated ? recommended(a, d) : ""}
      ${!curated && d.services.length < 3 ? `<div class="afund-row">
        <input id="papr-${a.id}" type="text" placeholder="https://… an x402 URL to approve" spellcheck="false" autocomplete="off" value="${pr && pr.url ? esc(pr.url) : ""}">
        <button type="button" class="btn ghost" data-act="pay-probe" data-id="${a.id}">Check</button>
      </div>` : ""}
      ${pr && pr.service ? `<div class="apay-probe">
        <span><b>${esc(host(pr.service.origin))}</b> charges <b class="accent">$${esc(pr.price)}</b> USDC per call, paid to ${esc(Echo.short(pr.service.payTo))}</span>
        ${pr.description ? `<span class="muted">${esc(pr.description)}</span>` : ""}
        ${pr.exists ? "" : `<span class="rose">Its Hyperliquid account doesn't exist yet. Hyperliquid would charge your agent an extra $1 to create it, so payments are refused until it does.</span>`}
        <button type="button" class="btn ghost" data-act="pay-approve" data-id="${a.id}">Approve this service</button>
      </div>` : pr && pr.note ? `<span class="muted">${esc(pr.note)}</span>` : ""}
      <div class="afund-row">
        <button type="button" class="btn" data-act="pay-save" data-id="${a.id}">Save policy (sign in wallet)</button>
        <button type="button" class="btn ghost" data-act="close" data-id="${a.id}">Close</button>
      </div>
      <label for="pask-${a.id}">Ask your agent</label>
      <div class="afund-row">
        <input id="pask-${a.id}" type="text" placeholder="https://… a paid URL from an approved service" spellcheck="false" autocomplete="off">
        <button type="button" class="btn ghost" data-act="pay-fetch" data-id="${a.id}">Fetch</button>
      </div>
      <pre class="apay-out" data-k="pout" hidden></pre>
      ${log.length ? `<div class="apay-log">${log.map((l) => `<span><b class="${l.status === "paid" || l.status === "bridged" ? "accent" : l.status === "refused" || l.status === "bridging" ? "muted" : "rose"}">${esc(l.status === "bridged" || l.status === "bridging" ? "TO BASE" : l.status.toUpperCase())}</b> $${l.usd} · ${esc(l.origin === "base" ? "float" : host(l.origin))}${l.detail ? ` <span class="muted">${esc(l.detail)}</span>` : ""}${l.tx ? ` <a href="https://basescan.org/tx/${esc(l.tx)}" target="_blank" rel="noopener">tx ↗</a>` : ""}<i>${ago(l.time)}</i></span>`).join("")}</div>` : ""}
      <ul>
        <li>Paid in USDC with x402, gasless, and it can't be reversed. Services on Hyperliquid are paid directly; services on Base are paid from a small float: the agent moves $3 from its Hyperliquid balance to its own Base address when it runs low.</li>
        <li>Only approved services, each locked to the address it gets paid to; 3 failed paid calls suspend a service.</li>
        <li>Only free USDC is spent; payments never close positions. Today's spending shows on the card.</li>
      </ul>
      <div class="afund-msg" data-k="fmsg" role="status"></div>
    </div>`;
  }

  // Recommended services (js/x402catalog.js): a starting point, checked live before anything is approved
  function catalog() {
    const k = KEEPER();
    return (window.ECHO_X402_CATALOG || []).map((c) => ({ ...c, url: c.url.replace("{keeper}", k) }))
      .filter((c) => /^https:\/\//.test(c.url));
  }
  function recommended(a, d) {
    const list = catalog();
    if (!list.length) return "";
    const full = d.services.length >= 3;
    const originOf = (u) => { try { return new URL(u).origin; } catch (_) { return ""; } };
    return `<label>Recommended for trading agents <i>pay per call · no API keys or subscriptions</i></label>
      <div class="apay-cat">${list.map((c, i) => {
        const on = d.services.some((x) => x.origin === originOf(c.url));
        return `<div class="apay-svc${on ? " on" : ""}">
          <div class="apay-svc-h"><b>${esc(c.name)}</b><span class="apay-tag">${esc(c.cat)}</span></div>
          <span class="muted">${esc(c.what)}</span>
          <div class="apay-svc-f"><span>${esc(c.price)} <span class="muted">· ${esc(c.rail)}</span></span>
            ${on ? `<button type="button" class="btn ghost" data-act="pay-try" data-i="${i}" data-id="${a.id}">✓ Approved · try it</button>`
              : `<button type="button" class="btn ghost" data-act="pay-rec" data-i="${i}" data-id="${a.id}" ${full ? "disabled title=\"Up to 3 services during the beta\"" : ""}>Check price</button>`}
          </div>
        </div>`;
      }).join("")}</div>
      <span class="muted">Third-party services, listed as a starting point: Echo doesn't run them or vouch for their data. Check asks the service itself for its live price and pay-to address; nothing is approved until you approve it and sign.</span>`;
  }

  async function probeService(a, btn) {
    readPayForm(a);
    const url = (document.getElementById("papr-" + a.id).value || "").trim();
    const msg = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`);
    btn.disabled = true;
    try {
      const j = await keeperPost("/agents/probe", { url });
      if (j.status !== 402) a.probe = { url, note: j.free ? "That URL is free: nothing to approve." : `That URL answered ${j.status}, not a payment request.` };
      else a.probe = { url, price: j.price, description: j.description, exists: j.payToExists !== false, service: { origin: j.origin, payTo: j.payTo } };
      renderFund(a);
    } catch (e) {
      if (msg) { msg.className = "afund-msg rose"; msg.textContent = e.message; }
    } finally { btn.disabled = false; }
  }

  async function savePayments(a, btn) {
    readPayForm(a);
    const d = payDraft(a);
    const msg = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`);
    const say = (t, c) => { msg.className = "afund-msg " + c; msg.textContent = t; };
    const payload = JSON.stringify({ enabled: d.enabled, dailyUsd: d.dailyUsd, perPaymentUsd: d.perPaymentUsd, keepUsd: d.keepUsd,
      services: d.services.map((x) => ({ origin: x.origin, payTo: x.payTo })) });
    const time = Date.now();
    btn.disabled = true;
    say("Sign the payment policy in your wallet…", "muted");
    try {
      const signature = await EchoWallet.signText(`Echo Labs: set payments for agent #${a.id}\n\n${payload}\n\nTime: ${time}`);
      const j = await keeperPost("/agents/payments", { agentId: a.id, payload, time, signature });
      a.payments = j.payments; a.payDraft = null;
      renderFund(a);
      const m2 = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`);
      if (m2) { m2.className = "afund-msg accent"; m2.textContent = a.payments.enabled ? "Saved. Payments are on within these limits." : "Saved. Payments are off."; }
    } catch (e) {
      say((e && e.message) || "Couldn't save.", "rose");
    } finally { btn.disabled = false; }
  }

  // one signature per browser session (24h), so asking the agent doesn't need a signature every time
  async function paySession(a) {
    const key = `echo-pay-session-${a.id}-${EchoWallet.account}`;
    try {
      const s = JSON.parse(localStorage.getItem(key) || "null");
      if (s && s.expires > Date.now() + 60_000) return s.signature;
    } catch (_) {}
    const expires = Date.now() + 24 * 3600 * 1000;
    const signature = await EchoWallet.signText(`Echo Labs: let this browser ask agent #${a.id} to fetch paid URLs, within its payment policy, until ${expires}`);
    await keeperPost("/agents/payments/session", { agentId: a.id, expires, signature });
    try { localStorage.setItem(key, JSON.stringify({ expires, signature })); } catch (_) {}
    return signature;
  }

  async function askAgent(a, btn) {
    const url = (document.getElementById("pask-" + a.id).value || "").trim();
    const card = document.getElementById("acard-" + a.id);
    const msg = card.querySelector('[data-k="fmsg"]');
    const out = card.querySelector('[data-k="pout"]');
    const say = (t, c) => { msg.className = "afund-msg " + c; msg.textContent = t; };
    if (!/^https:\/\//.test(url)) return say("Paste an https:// URL.", "rose");
    btn.disabled = true;
    try {
      say("Checking it's you (one signature per day)…", "muted");
      let session = await paySession(a);
      say("Your agent is fetching it…", "muted");
      let j;
      try { j = await keeperPost("/agents/pay", { agentId: a.id, url, session }); }
      catch (e) {
        if (!/session/.test(e.message)) throw e;
        try { localStorage.removeItem(`echo-pay-session-${a.id}-${EchoWallet.account}`); } catch (_) {}
        session = await paySession(a);
        j = await keeperPost("/agents/pay", { agentId: a.id, url, session });
      }
      say(j.paidUsd ? `Paid $${j.paidUsd} and got the response.` : j.dryRun ? `Dry run: it would pay $${j.price}.` : `No payment needed (HTTP ${j.status}).`, "accent");
      out.hidden = false;
      let text = j.body || "";
      try { text = JSON.stringify(JSON.parse(text), null, 2); } catch (_) {}
      out.textContent = text.slice(0, 4000);
      setTimeout(() => window.EchoApp && EchoApp.reloadAgents && EchoApp.reloadAgents(), 800);
    } catch (e) {
      say((e && e.message) || "That didn't work.", "rose");
    } finally { btn.disabled = false; }
  }

  // ------------------------------------------------------------ controls (deployer-signed, applied by the keeper)
  function ctlSummary(a) {
    const c = a.controls || {};
    const parts = [];
    if (c.slPct) parts.push(`SL ${c.slPct}%`);
    if (c.tpPct) parts.push(`TP ${c.tpPct}%`);
    else if (a.defaultTp) parts.push(`TP ${a.defaultTp}% (pool default)`);
    if (c.maxDrawdownPct) parts.push(`agent stop −${c.maxDrawdownPct}%`);
    if (c.takeProfitPct) parts.push(`target +${c.takeProfitPct}%`);
    if (c.maxLeverage) parts.push(`max ${c.maxLeverage}x`);
    if (c.sizePct && c.sizePct < 100) parts.push(`${c.sizePct}% size`);
    if (c.coinMode === "only") parts.push(`only ${c.coins.join(", ")}`);
    if (c.coinMode === "skip") parts.push(`skips ${c.coins.join(", ")}`);
    if (c.benched && c.benched.length) parts.push(`sitting out ${c.benched.join(", ")} until its leader's next move`);
    if (c.standIns === false) parts.push("no stand-in leaders");
    if (c.dip && c.dip.on) parts.push(`dip buys ${c.dip.pct}% → ${(c.dip.assets || []).join("+")}${c.dip.mode === "hold" ? " (hold)" : ` (sell +${c.dip.target}%)`}`);
    return parts.length ? "Controls: " + parts.join(" · ") : "";
  }

  function renderControls(a, el) {
    const c = a.controls || {};
    const tierLev = (a.caps && a.caps.maxLeverage) || 1;
    const v = (x) => (x == null ? "" : x);
    const levOpts = [`<option value="">tier max (${tierLev}x)</option>`]
      .concat(Array.from({ length: tierLev }, (_, i) => tierLev - i).filter((n) => n < tierLev)
        .map((n) => `<option value="${n}"${c.maxLeverage === n ? " selected" : ""}>${n}x</option>`)).join("");
    const sizeOpts = [100, 90, 80, 70, 60, 50, 40, 30, 20, 10]
      .map((n) => `<option value="${n}"${(c.sizePct || 100) === n ? " selected" : ""}>${n}% of normal</option>`).join("");
    const mode = c.coinMode || "all";
    const radio = (m, label) => `<label class="actl-radio"><input type="radio" name="coinMode-${a.id}" value="${m}"${mode === m ? " checked" : ""}> ${label}</label>`;
    el.innerHTML = `<form class="afund-panel actl" data-id="${a.id}" onsubmit="return false">
      ${posFields(a)}
      <div class="actl-grid">
        <label>Stop loss <i>per position, % price move</i><span class="actl-in"><input name="slPct" type="number" min="0.5" max="90" step="0.5" placeholder="off" value="${v(c.slPct)}">%</span></label>
        <label>Take profit <i>per position, % price move</i><span class="actl-in"><input name="tpPct" type="number" min="0.5" max="1000" step="0.5" placeholder="${a.defaultTp ? a.defaultTp + " (pool default)" : "off"}" value="${v(c.tpPct)}">%</span></label>
        <label>Agent stop <i>pause if equity falls from its peak</i><span class="actl-in"><input name="maxDrawdownPct" type="number" min="1" max="90" step="1" placeholder="off" value="${v(c.maxDrawdownPct)}">%</span></label>
        <label>Agent target <i>pause once up this much</i><span class="actl-in"><input name="takeProfitPct" type="number" min="1" max="1000" step="1" placeholder="off" value="${v(c.takeProfitPct)}">%</span></label>
        <label>Max leverage<select name="maxLeverage">${levOpts}</select></label>
        <label>Position size<select name="sizePct">${sizeOpts}</select></label>
      </div>
      <fieldset class="actl-coins"><legend>Coins</legend>
        ${radio("all", "copy all")} ${radio("only", "only these")} ${radio("skip", "skip these")}
        <input name="coins" type="text" placeholder="e.g. BTC, ETH, SOL" value="${esc((c.coins || []).join(", "))}" aria-label="Coins">
      </fieldset>
      <label class="actl-radio"><input name="standIns" type="checkbox"${c.standIns === false ? "" : " checked"}> Stand-in leaders: while one of its leaders is benched or slipping, copy the best-scored healthy leader in its place</label>
      ${dipFields(a)}
      <div class="afund-row">
        <button type="button" class="btn" data-act="save" data-id="${a.id}">Save (sign in wallet)</button>
        <button type="button" class="btn ghost" data-act="${c.paused ? "resume" : "pause"}" data-id="${a.id}">${c.paused ? "Resume agent" : "Pause agent"}</button>
        <button type="button" class="btn ghost" data-act="close" data-id="${a.id}">Close</button>
      </div>
      <ul>
        <li>Controls can only make the agent safer than its risk tier, and apply to everything in it.</li>
        <li>Stops are checked about every 10 seconds and close at market, so the fill can land past the exact %.</li>
        <li>After a stop loss or take profit, it sits that coin out until its leader closes or flips it.</li>
        <li>A leader whose copied trades lose agents money is benched for 7 days. With stand-ins off, that slot sits flat instead.</li>
        <li>Dip buys: the share you pick of each pool payout goes to the agent's spot balance, outside its trading money and profit split. On a fresh dip it buys about a third of it (at most once a day per coin, and only again after the price bounces back), then sells each buy at your target or holds it. Spot prices move: this can lose money too.</li>
        <li>Close buttons close one position (or all of them) at market without pausing the agent; it stays out of each closed coin until its leader closes or flips it.</li>
        <li>Pausing (by you or by the agent stop/target) closes its positions. A paused agent doesn't trade, so it stops qualifying for the daily pool.</li>
      </ul>
      <div class="afund-msg" data-k="fmsg" role="status"></div>
    </form>`;
  }

  // open positions, each with its own close button (holder-signed; the keeper closes at market and keeps
  // the agent out of that coin until its leader closes or flips it)
  function posFields(a) {
    const ps = a.positions || [];
    if (!ps.length) return `<fieldset class="actl-coins actl-pos"><legend>Open positions</legend><p class="apos-note">No open positions right now.</p></fieldset>`;
    const row = (p) => `<div class="apos-row">
        <b class="${p.szi > 0 ? "accent" : "rose"}">${p.szi > 0 ? "LONG" : "SHORT"} ${esc(p.coin)}</b>
        <span class="muted">${money(p.value)}${p.lev ? " · " + p.lev + "x" : ""}</span>
        <span class="${p.upnl >= 0 ? "accent" : "rose"}">${p.upnl >= 0 ? "+" : "−"}$${Math.abs(p.upnl).toFixed(2)}</span>
        <button type="button" class="btn ghost apos-close" data-act="pos-close" data-coin="${esc(p.coin)}" data-id="${a.id}" aria-label="Close ${p.szi > 0 ? "long" : "short"} ${esc(p.coin)}">Close</button>
      </div>`;
    return `<fieldset class="actl-coins actl-pos"><legend>Open positions · ${ps.length}</legend>
      <div class="apos-list">${ps.map(row).join("")}</div>
      ${ps.length > 1 ? `<button type="button" class="btn ghost apos-all" data-act="pos-close-all" data-id="${a.id}">Close all ${ps.length} positions</button>` : ""}
      <div class="afund-msg apos-msg" data-k="posmsg" role="status" aria-live="polite"></div>
      <p class="apos-note">Closes at market right away (sign in your wallet). The agent then stays out of that coin until its leader closes or flips it.</p>
    </fieldset>`;
  }

  async function closePositions(a, btn, coins) {
    // status shows right under the positions, where the button was pressed
    const say = (t, c) => { const msg = document.querySelector(`#acard-${a.id} [data-k="posmsg"]`) || document.querySelector(`#acard-${a.id} [data-k="fmsg"]`); if (msg) { msg.className = "afund-msg apos-msg " + (c || ""); msg.textContent = t; } };
    const payload = JSON.stringify(coins ? { coins } : { all: true });
    const time = Date.now();
    btn.disabled = true;
    try {
      say("Sign in your wallet…", "muted");
      const signature = await EchoWallet.signText(`Echo Labs: close positions for agent #${a.id}\n\n${payload}\n\nTime: ${time}`);
      say("Closing at market…", "muted");
      const r = await fetch((Echo.cfg.keeperUrl || "").replace(/\/$/, "") + "/agents/close", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agentId: a.id, payload, time, signature }),
      });
      const j = await r.json().catch(() => ({}));
      if (r.status === 404) throw new Error("The keeper hasn't been updated with position closing yet. Try again after the next keeper deploy.");
      if (!r.ok || !j.closed) throw new Error(j.error || "The keeper rejected the request");
      const done = j.closed.filter((x) => x.ok).map((x) => x.coin), stuck = j.closed.filter((x) => !x.ok).map((x) => x.coin);
      await new Promise((res) => setTimeout(res, 1200));   // let Hyperliquid settle before re-reading the book
      await loadBook(a);
      renderFund(a);
      say([done.length ? `Closed ${done.join(", ")}.` : "", stuck.length ? `Couldn't close ${stuck.join(", ")} yet: the keeper keeps trying.` : ""].filter(Boolean).join(" "),
        stuck.length ? "warn" : "accent");
    } catch (e) {
      say((e && e.message) || "Couldn't close.", "rose");
      btn.disabled = false;
    }
  }

  function dipFields(a) {
    const d = (a.controls && a.controls.dip) || { on: false, pct: 10, assets: ["HYPE", "KNTQ"], trigger: 10, triggerKntq: 15, mode: "target", target: 30 };
    const own = a.mode === "own";
    const has = (x) => (d.assets || []).includes(x);
    return `<fieldset class="actl-coins actl-dip"><legend>Dip buys · HYPE &amp; KNTQ</legend>
      <label class="actl-radio"><input name="dipOn" type="checkbox"${d.on ? " checked" : ""}${own ? " disabled" : ""}> Set aside part of each daily pool payout and buy on dips</label>
      ${own ? '<span class="muted">Dip buys are funded from pool payouts, so they apply to pool agents.</span>' : ""}
      <div class="actl-grid">
        <label>Share of pool funding <i>goes to dip buys, not trading</i><span class="actl-in"><input name="dipPct" type="number" min="5" max="50" step="1" value="${d.pct}">%</span></label>
        <label>Buy HYPE when it's <i>below its 7-day high</i><span class="actl-in"><input name="dipTrigger" type="number" min="3" max="50" step="1" value="${d.trigger}">%</span></label>
        <label>Buy KNTQ when it's <i>below its 7-day high</i><span class="actl-in"><input name="dipTriggerKntq" type="number" min="3" max="50" step="1" value="${d.triggerKntq ?? 15}">%</span></label>
        <label>Then<select name="dipMode"><option value="target"${d.mode === "target" ? " selected" : ""}>sell at target</option><option value="hold"${d.mode === "hold" ? " selected" : ""}>hold long term</option></select></label>
        <label>Target <i>sell once up</i><span class="actl-in"><input name="dipTarget" type="number" min="5" max="300" step="1" value="${d.target}">%</span></label>
      </div>
      <div><label class="actl-radio"><input name="dipHYPE" type="checkbox"${has("HYPE") ? " checked" : ""}> HYPE</label>
        <label class="actl-radio"><input name="dipKNTQ" type="checkbox"${has("KNTQ") ? " checked" : ""}> KNTQ (Kinetiq)</label></div>
      ${dipBagRow(a)}
    </fieldset>`;
  }

  // what the agent holds from dip buys, with sell / claim buttons for its holder
  function dipBagRow(a) {
    const b = a.dip || {};
    const held = Object.entries(b.holdings || {}).filter(([, h]) => h.qty > 0);
    if (!held.length && !(b.bucket > 0) && !(b.claimPending > 0)) return "";
    const row = held.map(([x, h]) => `${esc(x)} ${Number(h.qty).toLocaleString(undefined, { maximumFractionDigits: 4 })} · ${money(h.value)} <span class="${h.pnl >= 0 ? "accent" : "rose"}">${h.pnl >= 0 ? "+" : ""}${money(h.pnl)}</span>`).join(" &nbsp;·&nbsp; ");
    const all = held.map(([x]) => x).join(",");
    return `<div class="dipbag">
        <div>${row || '<span class="muted">No coins held right now.</span>'}</div>
        <div class="muted">${money(b.bucket || 0)} cash waiting for the next dip${b.claimPending > 0 ? ` · ${money(b.claimPending)} claim on its way to you` : ""}</div>
        <div class="afund-row">
          ${held.length ? `<button type="button" class="btn ghost" data-act="dip-sell" data-assets="${all}" data-claim="0" data-id="${a.id}">Sell to cash</button>
          <button type="button" class="btn ghost" data-act="dip-sell" data-assets="${all}" data-claim="1" data-id="${a.id}">Sell &amp; claim all</button>`
          : `<button type="button" class="btn ghost" data-act="dip-sell" data-assets="" data-claim="1" data-id="${a.id}"${b.bucket >= 1 ? "" : " disabled"}>Claim cash</button>`}
        </div>
        <div class="muted" style="font-size:11.5px">"Sell to cash" keeps the USDC for future dips. "Claim" sends the cash to your wallet on Hyperliquid within about an hour.</div>
      </div>`;
  }

  async function dipSell(a, btn) {
    const say = (t, c) => { const msg = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`); if (msg) { msg.className = "afund-msg " + (c || ""); msg.textContent = t; } };
    const assets = (btn.dataset.assets || "").split(",").filter(Boolean);
    const claim = btn.dataset.claim === "1";
    const payload = JSON.stringify({ assets, claim });
    const time = Date.now();
    btn.disabled = true;
    try {
      say("Sign in your wallet…", "muted");
      const signature = await EchoWallet.signText(`Echo Labs: sell dip buys for agent #${a.id}\n\n${payload}\n\nTime: ${time}`);
      say(assets.length ? "Selling at market…" : "Setting the cash aside…", "muted");
      const r = await fetch((Echo.cfg.keeperUrl || "").replace(/\/$/, "") + "/agents/dip-sell", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agentId: a.id, payload, time, signature }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) throw new Error(j.error || "The keeper rejected the request");
      a.dip = j.dip;
      const sold = Object.entries(j.sold || {}).map(([x, v]) => `${x} for ${money(v.usd)}`).join(", ");
      const skipped = Object.entries(j.skipped || {}).map(([x, why]) => `${x}: ${why}`).join("; ");
      renderFund(a);
      say([sold ? `Sold ${sold}.` : "", j.claimed ? `${money(j.claimed)} is on its way to your wallet (within about an hour).` : "",
        skipped ? `Not sold: ${skipped}.` : ""].filter(Boolean).join(" ") || "Nothing to do.", skipped && !sold ? "warn" : "accent");
    } catch (e) {
      say((e && e.message) || "Couldn't sell.", "rose");
      btn.disabled = false;
    }
  }

  function readControls(a) {
    const f = document.querySelector(`form.actl[data-id="${a.id}"]`);
    const c = { ...(a.controls || {}) };
    if (!f) return c;
    const num = (n) => { const x = f.elements[n].value.trim(); return x === "" ? null : Number(x); };
    const mode = (f.querySelector(`input[name="coinMode-${a.id}"]:checked`) || {}).value || "all";
    return {
      paused: !!c.paused,
      slPct: num("slPct"), tpPct: num("tpPct"), maxDrawdownPct: num("maxDrawdownPct"), takeProfitPct: num("takeProfitPct"),
      maxLeverage: f.elements.maxLeverage.value ? Number(f.elements.maxLeverage.value) : null,
      sizePct: Number(f.elements.sizePct.value),
      coinMode: mode,
      coins: mode === "all" ? [] : f.elements.coins.value.split(/[\s,]+/).map((x) => x.trim().toUpperCase()).filter(Boolean),
      standIns: f.elements.standIns ? f.elements.standIns.checked : c.standIns !== false,
      dip: f.elements.dipPct ? {
        on: !!(f.elements.dipOn && f.elements.dipOn.checked && !f.elements.dipOn.disabled),
        pct: Number(f.elements.dipPct.value), trigger: Number(f.elements.dipTrigger.value),
        triggerKntq: Number(f.elements.dipTriggerKntq.value),
        mode: f.elements.dipMode.value, target: Number(f.elements.dipTarget.value),
        assets: ["HYPE", "KNTQ"].filter((x) => f.elements["dip" + x].checked),
      } : (c.dip || null),
    };
  }

  async function saveControls(a, btn, patch) {
    const card = document.getElementById("acard-" + a.id);
    const msg = card.querySelector('[data-k="fmsg"]');
    const say = (text, cls) => { if (msg) { msg.className = "afund-msg " + cls; msg.textContent = text; } else if (cls === "rose") alert(text); };
    const s = { ...readControls(a), ...patch };
    const keep = ["paused", "slPct", "tpPct", "maxDrawdownPct", "takeProfitPct", "maxLeverage", "sizePct", "coinMode", "coins", "standIns", "dip"];
    const payload = JSON.stringify(Object.fromEntries(keep.map((k) => [k, s[k] ?? null])));
    const time = Date.now();
    btn.disabled = true;
    say("Sign the change in your wallet…", "muted");
    try {
      const signature = await EchoWallet.signText(`Echo Labs: update agent #${a.id}\n\n${payload}\n\nTime: ${time}`);
      const r = await fetch((Echo.cfg.keeperUrl || "").replace(/\/$/, "") + "/agents/settings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ agentId: a.id, payload, time, signature }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok || !j.ok) throw new Error(j.error || "The keeper rejected the change");
      a.controls = j.controls;
      if (patch && "paused" in patch && !msg) { renderFund(a); return; }
      renderFund(a);
      const m2 = document.getElementById("acard-" + a.id).querySelector('[data-k="fmsg"]');
      if (m2) { m2.className = "afund-msg accent"; m2.textContent = patch && patch.paused ? "Paused. Closing its positions now." : "Saved. The agent applies it right away."; }
    } catch (e) {
      say((e && e.message) || "Couldn't save.", "rose");
    } finally {
      btn.disabled = false;
    }
  }

  function onClick(ev) {
    const b = ev.target.closest("button[data-act]");
    if (!b) return;
    const a = S.agents.get(Number(b.dataset.id));
    if (!a) return;
    const act = b.dataset.act;
    if (act === "open-fund" || act === "open-ctl" || act === "open-withdraw" || act === "open-leaders" || act === "open-pay") {
      a.panel = { "open-fund": "fund", "open-ctl": "ctl", "open-withdraw": "withdraw", "open-leaders": "leaders", "open-pay": "pay" }[act];
      a.draft = null; a.payDraft = null; a.probe = null; a.ldrQuery = ""; a.ldrAll = false;
      renderFund(a);
    } else if (act === "pay-probe") {
      probeService(a, b);
    } else if (act === "pay-rec" || act === "pay-try") {
      const c = catalog()[Number(b.dataset.i)];
      if (!c) return;
      if (act === "pay-rec") {
        readPayForm(a);
        const inp = document.getElementById("papr-" + a.id);
        if (inp) { inp.value = c.url; probeService(a, b); }
      } else {
        const inp = document.getElementById("pask-" + a.id);
        if (inp) { inp.value = c.url; inp.focus(); inp.scrollIntoView({ block: "center", behavior: "smooth" }); }
      }
    } else if (act === "pay-approve") {
      readPayForm(a); payDraft(a).services.push(a.probe.service); a.probe = null; renderFund(a);
      { const m = document.querySelector(`#acard-${a.id} [data-k="fmsg"]`);
        if (m) { m.className = "afund-msg warn"; m.textContent = "Approved. Press Save policy to apply it: nothing changes until you sign."; } }
    } else if (act === "pay-cur") {
      readPayForm(a); const d = payDraft(a);
      d.services = d.services.some((x) => x.origin === b.dataset.origin) ? d.services.filter((x) => x.origin !== b.dataset.origin)
        : [...d.services, { origin: b.dataset.origin, payTo: b.dataset.payto }];
      renderFund(a);
    } else if (act === "pay-del") {
      readPayForm(a); const d = payDraft(a); d.services = d.services.filter((x) => x.origin !== b.dataset.origin); renderFund(a);
    } else if (act === "pay-save") {
      savePayments(a, b);
    } else if (act === "pay-fetch") {
      askAgent(a, b);
    } else if (act === "ldr-del" || act === "ldr-add" || act === "ldr-paste" || act === "ldr-style" || act === "ldr-more") {
      leaderEdit(a, act, b);
    } else if (act === "ldr-save") {
      saveLeaders(a, b);
    } else if (act === "src-hl" || act === "src-evm") {
      a.fundSrc = act === "src-evm" ? "evm" : "hl";
      renderFund(a);
    } else if (act === "withdraw") {
      sendWithdraw(a, b);
    } else if (act === "set-own") {
      setOwn(a, b);
    } else if (act === "close") {
      a.panel = null; renderFund(a);
    } else if (act === "send") {
      sendFund(a, b);
    } else if (act === "dip-sell") {
      dipSell(a, b);
    } else if (act === "pos-close") {
      closePositions(a, b, [b.dataset.coin]);
    } else if (act === "pos-close-all") {
      closePositions(a, b, null);
    } else if (act === "save") {
      saveControls(a, b, {});
    } else if (act === "pause") {
      saveControls(a, b, { paused: true });
    } else if (act === "resume") {
      saveControls(a, b, { paused: false });
    }
  }
  document.addEventListener("echo:wallet", () => S.agents.forEach((a) => renderFund(a)));
  // leader search: redraw just the list so the box keeps focus while typing
  document.addEventListener("input", (ev) => {
    const id = ev.target && ev.target.dataset && ev.target.dataset.ldrQ;
    if (!id) return;
    const a = S.agents.get(Number(id));
    if (!a) return;
    a.ldrQuery = ev.target.value;
    const box = document.getElementById("ldrl-" + a.id);
    if (box) box.innerHTML = leaderPicks(a);
  });

  // ------------------------------------------------------------ public
  window.EchoAgents = {
    _leaderFill: leaderFill, // for testing/demo
    _agentFill: agentFill,
    // open one of a card's panels (used by the agent page's Payments tab); only deployers see panels
    openPanel(id, panel) {
      const a = S.agents.get(Number(id));
      if (!a || a.panel === panel) return;
      a.panel = panel; a.draft = null; a.payDraft = null; a.probe = null;
      renderFund(a);
    },
    // list: the keeper's /agents response
    update(list, container, emptyText) {
      if (!list.length) {
        container.innerHTML = `<div class="empty">${esc(emptyText)}</div>`;
        S.agents.clear();
        return;
      }
      const seen = new Set();
      list.sort((x, y) => y.id - x.id).forEach((src) => { // newest first
        const acct = src.account && !/^0x0{40}$/i.test(src.account) ? src.account.toLowerCase() : null;
        let a = S.agents.get(src.id);
        if (!a) {
          a = { id: src.id, packets: [], fills: [], positions: [], hotUntil: 0, av: null };
          a.fills = Echo.feed.filter((ev) => ev.type === "fill" && ev.agentId === src.id).slice(0, 4);
          S.agents.set(src.id, a);
        }
        if (!a.fills.length) a.fills = Echo.feed.filter((ev) => ev.type === "fill" && ev.agentId === src.id).slice(0, 4);
        Object.assign(a, { name: src.name, status: src.status, leaders: (src.leaders || []).map((x) => x.toLowerCase()),
          account: acct, equity: src.equity, risk: src.risk, caps: src.caps, deployer: (src.deployer || "").toLowerCase(),
          controls: src.controls || a.controls || null, mode: src.mode || "pool", modeLocked: !!src.modeLocked,
          hwm: src.hwm_usd, leaderInfo: src.leaderInfo || [], payments: src.payments || null,
          poolFunding: src.poolFunding || null, dip: src.dip || null, defaultTp: src.defaultTpPct || null });
        const pl = a.pendingLeaders;
        if (pl && Date.now() < pl.until && a.leaders.slice().sort().join() !== pl.list.slice().sort().join()) a.leaders = pl.list.slice();
        else a.pendingLeaders = null;
        a.leaders.forEach((l) => S.leaders.set(l, true));
        seen.add(src.id);
      });
      for (const id of [...S.agents.keys()]) if (!seen.has(id)) S.agents.delete(id);
      S.container = container;
      const order = ranked(); // open positions first, busiest first; reordered as books and fills come in
      const ids = [...S.agents.keys()].sort((x, y) => x - y).join(","); // re-render only when the set changes
      if (!container.dataset.bound) { container.addEventListener("click", onClick); container.dataset.bound = "1"; }
      if (container.dataset.ids !== ids) {
        container.innerHTML = order.map((id) => cardHtml(S.agents.get(id))).join("");
        container.dataset.ids = ids;
        S.agents.forEach((a) => { a.panel = null; renderFund(a); });
      } else {
        S.agents.forEach((a) => { if (!a.panel) renderFund(a); });
      }
      S.agents.forEach((a) => { loadBook(a); if (a.fills7d == null) loadActivity(a); });
      reorder();
      connectWs();
      subscribeLeaders();
      paint();
    },
  };

  Echo.onFeed((ev, live) => { if (live && ev.type === "fill") agentFill(ev); });
  document.addEventListener("echo:tick", paint);
  setInterval(() => S.agents.forEach((a) => a.status === "Live" && loadBook(a)), 15000);
  setInterval(() => S.agents.forEach((a) => a.status === "Live" && loadActivity(a)), 120000);
})();

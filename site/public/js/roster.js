// /agents: every agent minted on Elysium — its NFT and holder, funding, and what it has traded so far.
(function () {
  const $ = (id) => document.getElementById(id);
  const esc = Echo.esc;
  const cfg = Echo.cfg;
  const RISK = ["Conservative", "Balanced", "Degen"];
  const S = { agents: [], bd: {}, fills: {}, owners: {}, filter: "live", status: null, hot: {} };

  const money = (n, sign) => {
    if (n == null || isNaN(n)) return "—";
    const a = Math.abs(n), s = n < 0 ? "−" : sign && n > 0 ? "+" : "";
    return s + "$" + (a >= 1e5 ? Math.round(a).toLocaleString() : a.toLocaleString(undefined, { maximumFractionDigits: 2, minimumFractionDigits: a < 1000 ? 2 : 0 }));
  };
  const ago = (ms) => {
    if (!ms) return "—";
    const m = (Date.now() - ms) / 60000;
    return m < 60 ? Math.max(1, Math.round(m)) + "m ago" : m < 2880 ? Math.round(m / 60) + "h ago" : Math.round(m / 1440) + "d ago";
  };
  const trading = (a) => a.status === "Live" || a.status === "Stopped";

  // what each agent's account has traded, straight from Hyperliquid (its last 2000 fills)
  async function loadFills(a) {
    if (!a.account || /^0x0{40}$/i.test(a.account)) return;
    try {
      const r = await fetch("https://api.hyperliquid.xyz/info", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ type: "userFills", user: a.account }),
      });
      if (!r.ok) return;
      const fills = await r.json();
      const by = {};
      let last = 0;
      fills.forEach((f) => { by[f.coin] = (by[f.coin] || 0) + Number(f.sz) * Number(f.px); last = Math.max(last, f.time); });
      S.fills[a.id] = { coins: Object.entries(by).sort((x, y) => y[1] - x[1]).slice(0, 3).map((x) => x[0]), last, n: fills.length };
    } catch (_) {}
  }

  // who holds each agent's NFT right now (ownerOf on the registry)
  async function loadOwners(ids) {
    const rpc = cfg.elysiumRpc, reg = (S.status && S.status.registry) || cfg.registry;
    if (!rpc || !reg || !ids.length) return;
    try {
      const body = ids.map((id, i) => ({ jsonrpc: "2.0", id: i, method: "eth_call",
        params: [{ to: reg, data: "0x6352211e" + BigInt(id).toString(16).padStart(64, "0") }, "latest"] }));
      const r = await fetch(rpc, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const out = await r.json();
      (Array.isArray(out) ? out : [out]).forEach((x) => {
        if (x && x.result && x.result.length >= 66) S.owners[ids[x.id]] = "0x" + x.result.slice(-40);
      });
    } catch (_) {}
  }

  async function load() {
    const [agents, bd, st] = await Promise.all([
      Echo.api("/agents").catch(() => null), Echo.api("/breakdown").catch(() => null), Echo.loadStatus().catch(() => null)]);
    if (st) S.status = st;
    if (!agents) {
      $("roster").innerHTML = `<tr><td colspan="9" class="l muted">Can't reach the keeper right now. Try again in a minute.</td></tr>`;
      return;
    }
    S.bd = (bd && bd.agents) || {};
    // most profitable first: trading PnL, best to worst; agents with no trades yet go last, biggest first
    const pnl = (a) => { const x = S.bd[a.id] && S.bd[a.id].tradingPnl; return x == null ? null : Number(x); };
    S.agents = agents.slice().sort((a, b) => {
      const pa = pnl(a), pb = pnl(b);
      if (pa == null || pb == null) return pa == null && pb == null ? (Number(b.equity) || 0) - (Number(a.equity) || 0) : pa == null ? 1 : -1;
      return pb - pa || (Number(b.equity) || 0) - (Number(a.equity) || 0);
    });
    stats();
    render();
    await Promise.all([...S.agents.map(loadFills), loadOwners(S.agents.map((a) => a.id))]);
    render();
  }

  function stats() {
    const live = S.agents.filter(trading);
    $("aLive").textContent = live.length;
    $("aLiveS").textContent = `of ${S.agents.length} minted on Elysium`;
    $("aEq").textContent = money(live.reduce((s, a) => s + (Number(a.equity) || 0), 0));
    const bds = S.agents.map((a) => S.bd[a.id]).filter(Boolean);
    $("aFills").textContent = bds.reduce((s, b) => s + (b.fills || 0), 0).toLocaleString();
    $("aVol").textContent = "volume " + money(bds.reduce((s, b) => s + (b.volume || 0), 0));
    $("aPool").textContent = money(S.agents.reduce((s, a) => s + ((a.poolFunding && a.poolFunding.usd) || 0), 0));
  }

  function row(a) {
    const b = S.bd[a.id] || {};
    const f = S.fills[a.id];
    const reg = (S.status && S.status.registry) || cfg.registry;
    const exp = (cfg.explorer || "https://elysium.kinetiq.xyz").replace(/\/$/, "");
    const owner = S.owners[a.id];
    const held = owner
      ? `held by <a href="${exp}/address/${esc(owner)}" target="_blank" rel="noopener">${esc(Echo.short(owner))}</a>${owner.toLowerCase() === (a.deployer || "").toLowerCase() ? " · creator" : ""}`
      : "";
    const status = { Live: ["accent", "● live"], Stopped: ["rose", "■ daily stop"], Pending: ["muted", "○ setting up"], Retired: ["dim", "retired"] }[a.status] || ["muted", a.status];
    const leaders = a.leaderInfo || [];
    const activeLeaders = leaders.filter((l) => !l.inactive && !l.slipping).length;
    const last = Math.max((f && f.last) || 0, Echo.lastFillAt[a.id] || 0);
    const pnl = b.tradingPnl;
    return `<tr>
      <td class="l"><div class="agent">
        <pre class="face" data-face="${a.id}">${esc(Echo.avatar(a.id, false))}</pre>
        <div><a href="/agent/${a.id}">#${a.id} ${esc(a.name)}</a><span class="sub"><span class="${status[0]}">${esc(status[1])}</span> · ${esc(RISK[a.risk] || "")}</span></div>
      </div></td>
      <td class="l nftc">${reg ? `<a href="${exp}/token/${esc(reg)}/instance/${a.id}" target="_blank" rel="noopener">token #${a.id} ↗</a>` : `#${a.id}`}<span class="sub">${held}${a.transferLocked ? (held ? " · " : "") + "locked to holder" : ""}</span></td>
      <td class="l"><span class="pill ${a.mode === "own" ? "own" : "pool"}">${a.mode === "own" ? "OWN FUNDS" : "POOL"}</span>${a.poolFunding && a.poolFunding.usd > 0 ? `<span class="sub">+${money(a.poolFunding.usd)} from the pool</span>` : ""}</td>
      <td>${money(Number(a.equity))}</td>
      <td class="${pnl == null ? "" : pnl >= 0 ? "pos" : "neg"}">${pnl == null ? "—" : money(pnl, true)}</td>
      <td>${b.fills != null ? b.fills.toLocaleString() : f ? f.n : "—"}<span class="sub">${b.volume != null ? "$" + Math.round(b.volume).toLocaleString() + " volume" : ""}</span></td>
      <td>${f && f.coins.length ? `<span class="coins">${f.coins.map((c) => `<i>${esc(c)}</i>`).join("")}</span>` : `<span class="muted">${f ? "no trades yet" : "—"}</span>`}<span class="sub">${last ? "last " + ago(last) : ""}</span></td>
      <td>${leaders.length || (a.leaders || []).length} trader${(leaders.length || (a.leaders || []).length) === 1 ? "" : "s"}<span class="sub">${activeLeaders} active</span></td>
      <td><a class="echo-btn" href="/agent/${a.id}">Terminal →</a></td>
    </tr>`;
  }

  function render() {
    const list = S.filter === "live" ? S.agents.filter(trading) : S.agents;
    $("roster").innerHTML = list.length
      ? list.map(row).join("")
      : `<tr><td colspan="9" class="l muted">No agents ${S.filter === "live" ? "trading" : "minted"} yet. <a href="/deploy">Deploy the first one →</a></td></tr>`;
  }

  // faces blink, and light up when that agent trades
  function paint() {
    document.querySelectorAll("#roster [data-face]").forEach((el) => {
      const id = Number(el.dataset.face);
      const hot = Date.now() < (S.hot[id] || 0);
      el.textContent = Echo.avatar(id, hot);
    });
  }
  Echo.onFeed((ev, live) => { if (live && ev.type === "fill" && ev.agentId) S.hot[ev.agentId] = Date.now() + 3000; });
  document.addEventListener("echo:tick", paint);

  document.querySelectorAll(".seg button").forEach((b) => b.addEventListener("click", () => {
    S.filter = b.dataset.f;
    document.querySelectorAll(".seg button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    render();
  }));

  load();
  setInterval(load, 60000);
})();

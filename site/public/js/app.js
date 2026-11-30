(function () {
  const $ = (id) => document.getElementById(id);
  const cfg = Echo.cfg;
  const RISKS = [
    { id: 0, label: "Conservative", caps: "2x max · 5% per position · 3% daily stop" },
    { id: 1, label: "Balanced", caps: "5x max · 10% per position · 6% daily stop" },
    { id: 2, label: "Degen", caps: "10x max · 20% per position · 12% daily stop" },
  ];
  const state = { leaders: [], picked: [], risk: 1, mode: "pool", status: null };
  const MODES = [
    { id: "pool", label: "Daily pool (fees)", lines: ["Funded every day from $ECHO creator fees. Nothing else to put in.",
      "Profit: 40% stays in the agent · 20% to you · 30% buybacks · 10% dev", "Pool money can't be withdrawn"] },
    { id: "own", label: "My own funds", lines: ["Runs only on USDC you add from your Hyperliquid balance. No pool money.",
      "Profit: you keep 80% · 10% buybacks · 10% dev", "Withdraw any time to your own Hyperliquid account"] },
  ];
  const DEPLOYED_TOPIC = "0x1a53901dd4c1833b4f92463ba3ca4866a120b24f9115aa58305fd78d54426753"; // AgentDeployed

  Echo.mountTicker($("ticker"));
  Echo.startFeed();
  if (cfg.explorer && cfg.registry) $("regLink").href = cfg.explorer + "/address/" + cfg.registry;

  // ------------------------------------------------------------ side nav highlight
  const links = document.querySelectorAll(".side a[href^='#']");
  function onScroll() {
    let cur = "overview";
    ["overview", "agents", "deploy", "leaders"].forEach((id) => {
      const el = $(id);
      if (el && el.getBoundingClientRect().top < 140) cur = id;
    });
    links.forEach((a) => a.classList.toggle("on", a.getAttribute("href") === "#" + cur));
  }
  document.addEventListener("scroll", onScroll, { passive: true });

  // ------------------------------------------------------------ status + agents
  async function loadStatus() {
    const st = (state.status = await Echo.loadStatus());
    if (!st) {
      $("deployMsg").textContent = "Can't reach the keeper right now.";
      $("deployMsg").className = "msg err";
      return;
    }
    $("pausedBanner").hidden = !st.registryPaused;
    $("sPool").textContent = Echo.hype(st.poolBalanceWei, 4);
    $("sActive").textContent = st.poolActiveAgents;
    $("sPer").textContent = "share per agent: " + (st.poolActiveAgents ? Echo.hype(st.poolPerAgentWei, 4) + " HYPE" : "—");
    $("sCount").textContent = st.agentCount;
    $("sFee").textContent = Echo.hype(st.deployFeeWei, 4);
    updateButton();
  }

  async function loadAgents() {
    let list = [];
    try {
      list = await Echo.api("/agents");
    } catch (_) {}
    const empty = "No agents yet. " + (state.status && state.status.registryPaused ? "Deploys open at launch." : "Be the first.");
    EchoAgents.update(list, $("agentCards"), empty);
  }

  // ------------------------------------------------------------ leaders + risk pickers
  async function loadLeaders() {
    try {
      state.leaders = await Echo.api("/leaders");
    } catch (_) {
      state.leaders = [];
    }
    renderStyles();
    renderLeaders();
  }

  function pct(x) {
    return x == null ? "—" : (x * 100).toFixed(x < 0.1 ? 1 : 0) + "%";
  }

  function lastTrade(l) {
    if (!l.lastFillMs) return "";
    const h = (Date.now() - l.lastFillMs) / 3600000;
    const when = h < 1 ? Math.max(1, Math.round(h * 60)) + "m" : h < 48 ? Math.round(h) + "h" : Math.round(h / 24) + "d";
    return `last trade ${when} ago` + (l.fills7d != null ? ` · ${l.fills7d} trades/7d` : "");
  }

  function renderStyles() {
    const st = Echo.leaderStyle(state.style);
    $("leaderStyles").innerHTML = Echo.LEADER_STYLES.map((x) =>
      `<button type="button" class="aldr-style" role="radio" aria-checked="${st.id === x.id}" data-style="${x.id}" title="${Echo.esc(x.hint)}">${Echo.esc(x.label)}</button>`).join("");
    $("leaderStyleHint").textContent = st.hint + ". Suggested picks are marked ★.";
    $("leaderStyles").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
      state.style = b.dataset.style; state.leaderLimit = 24; renderStyles(); renderLeaders();
    }));
  }

  function renderLeaders() {
    const box = $("leaderCards");
    state.leaderLimit = state.leaderLimit || 24;
    const style = Echo.leaderStyle(state.style);
    const ranked = Echo.rankLeaders(state.leaders, style.id);
    const top = new Set(ranked.slice(0, 3).map((l) => l.address));
    // the style's fits first (best first), then everyone else by score, so any leader can still be picked
    const rest = state.leaders.filter((l) => !ranked.includes(l));
    const ordered = [...ranked, ...rest];
    const shown = ordered.slice(0, state.leaderLimit);
    const known = new Set(shown.map((l) => l.address));
    const extra = state.picked.filter((a) => !known.has(a)).map((a) =>
      state.leaders.find((l) => l.address === a) || { address: a, custom: true });
    const all = [...shown, ...extra];
    if (!all.length) {
      box.innerHTML = `<span class="muted">No scored leaders yet. Paste a wallet below.</span>`;
      return;
    }
    box.innerHTML = all
      .map((l) => {
        const on = state.picked.includes(l.address);
        const body = l.custom
          ? `<span class="m">your pick · not scored yet</span>`
          : `<span class="big">${l.roi30d != null ? "+" + pct(l.roi30d) : "—"}</span>
             <span class="m">30D · max DD ${pct(l.maxDrawdown30d)} · score ${l.score} · ${Echo.usd(l.accountValue).replace(/\.\d+$/, "")}</span>
             ${Echo.marketTags(l)}
             ${style.id !== "best" && ranked.includes(l) ? `<span class="m">${Echo.esc(style.why(l))}</span>` : ""}
             ${lastTrade(l) ? `<span class="m" style="color:var(--accent)">${lastTrade(l)}</span>` : ""}`;
        return `<button type="button" class="card" aria-pressed="${on}" data-addr="${l.address}">
          <span class="t"><span>${top.has(l.address) ? '<span style="color:var(--accent)" title="Suggested for this style">★</span> ' : ""}${Echo.short(l.address)}${l.name ? " · " + Echo.esc(l.name) : ""}</span><span style="color:var(--accent)">${on ? "● ECHOING" : ""}</span></span>
          ${body}</button>`;
      })
      .join("")
      + (ordered.length > state.leaderLimit
        ? `<button type="button" class="btn ghost" id="moreLeaders" style="flex:1 1 100%">Show more leaders (${ordered.length - state.leaderLimit} more)</button>` : "");
    box.querySelectorAll(".card").forEach((b) => b.addEventListener("click", () => toggleLeader(b.dataset.addr)));
    const more = document.getElementById("moreLeaders");
    if (more) more.addEventListener("click", () => { state.leaderLimit += 24; renderLeaders(); });
    updateButton();
  }

  function toggleLeader(addr) {
    addr = addr.toLowerCase();
    const i = state.picked.indexOf(addr);
    if (i >= 0) state.picked.splice(i, 1);
    else if (state.picked.length < 3) state.picked.push(addr);
    else return flash("You can echo up to 3 leaders.", true);
    renderLeaders();
  }

  $("addLeader").addEventListener("click", () => {
    const v = $("customLeader").value.trim();
    if (!EchoWallet.isAddress(v)) return flash("That doesn't look like a wallet address.", true);
    $("customLeader").value = "";
    if (!state.picked.includes(v.toLowerCase())) toggleLeader(v);
  });

  // Pool agents all trade at Balanced caps (the keeper applies it), so the tier is only a choice for own funds.
  const POOL_RISK = 1;
  function renderRisks() {
    const pool = state.mode === "pool";
    if (pool) state.risk = POOL_RISK;
    $("riskCards").innerHTML = RISKS.map(
      (r) => `<button type="button" class="card" aria-pressed="${state.risk === r.id}" data-r="${r.id}" style="flex:1 1 200px"${pool && r.id !== POOL_RISK ? " disabled" : ""}>
        <span class="t"><span style="letter-spacing:.06em;text-transform:uppercase">${r.label}</span>${r.id === POOL_RISK ? '<span class="m">default</span>' : ""}</span><span class="m">${r.caps}</span></button>`
    ).join("") + (pool ? `<p class="msg" style="flex:1 1 100%;margin:0">Pool agents all trade at Balanced. Choose a tier when the agent trades your own funds.</p>` : "");
    $("riskCards").querySelectorAll(".card:not([disabled])").forEach((b) =>
      b.addEventListener("click", () => {
        state.risk = Number(b.dataset.r);
        renderRisks();
        updateButton();
      })
    );
  }

  function renderModes() {
    $("fundCards").innerHTML = MODES.map(
      (m) => `<button type="button" class="card" aria-pressed="${state.mode === m.id}" data-m="${m.id}" style="flex:1 1 280px">
        <span class="t"><span style="letter-spacing:.06em;text-transform:uppercase">${m.label}</span></span>
        ${m.lines.map((l) => `<span class="m">${l}</span>`).join("")}</button>`
    ).join("");
    $("fundCards").querySelectorAll(".card").forEach((b) =>
      b.addEventListener("click", () => { state.mode = b.dataset.m; renderModes(); renderRisks(); updateButton(); })
    );
  }

  // Sign the agent's funding mode (own funds) right after deploying; the keeper locks it in.
  async function setMode(agentId, mode) {
    const time = Date.now();
    const label = mode === "own" ? "my own funds" : "the daily pool (fees)";
    const signature = await EchoWallet.signText(`Echo Labs: fund agent #${agentId} with ${label}\n\nTime: ${time}`);
    const r = await fetch((Echo.cfg.keeperUrl || "").replace(/\/$/, "") + "/agents/mode", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ agentId, mode, time, signature }),
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) throw new Error(j.error || "The keeper didn't accept the funding choice");
  }
  window.EchoSetMode = setMode;

  function deployedId(receipt) {
    const log = (receipt.logs || []).find((l) => (l.topics || [])[0] === DEPLOYED_TOPIC
      && (l.address || "").toLowerCase() === String(state.status.registry || "").toLowerCase());
    return log ? Number(BigInt(log.topics[1])) : null;
  }

  // ------------------------------------------------------------ deploy
  function flash(text, err) {
    $("deployMsg").textContent = text;
    $("deployMsg").className = "msg" + (err ? " err" : "");
  }

  function updateButton() {
    const st = state.status;
    const name = $("agentName").value.trim();
    const btn = $("deployBtn");
    const ready = st && !st.registryPaused && state.picked.length > 0 && name.length > 0;
    btn.disabled = !ready;
    if (st && st.registryPaused) btn.textContent = "Opens at launch";
    else if (!EchoWallet.account) btn.textContent = "Sign in & deploy →";
    else btn.textContent = `Deploy for ${Echo.hype(st ? st.deployFeeWei : 0, 4)} HYPE →`;
    const risk = RISKS[state.risk];
    $("summary").textContent = state.picked.length
      ? `${(name || "Your agent").toUpperCase()} will echo ${state.picked.map(Echo.short).join(", ")} · ${risk.label} (${risk.caps})`
      : "Pick at least one leader.";
  }
  $("agentName").addEventListener("input", updateButton);

  async function connect() {
    try {
      const a = await EchoWallet.connect();
      $("connect").textContent = Echo.short(a) + (EchoWallet.privy ? " ▾" : "");
      updateButton();
      return a;
    } catch (e) {
      flash(e.message || String(e), true);
      return null;
    }
  }
  // signed in through Privy: the button opens a small menu (copy address, sign out) instead of reconnecting
  function walletMenu() {
    let m = document.getElementById("walletMenu");
    if (m) { m.remove(); return; }
    const p = EchoWallet.privy || {};
    m = document.createElement("div");
    m.id = "walletMenu"; m.className = "walletmenu"; m.setAttribute("role", "menu");
    m.innerHTML = `<div class="wm-who">${Echo.esc(p.label || (p.embedded ? "Echo wallet" : "Wallet"))}<span>${Echo.esc(EchoWallet.account || "")}</span></div>
      <button type="button" role="menuitem" data-wm="copy">Copy address</button>
      <button type="button" role="menuitem" data-wm="out">Sign out</button>`;
    $("connect").after(m);
    m.addEventListener("click", async (e) => {
      const b = e.target.closest("button"); if (!b) return;
      if (b.dataset.wm === "copy") { try { await navigator.clipboard.writeText(EchoWallet.account); b.textContent = "Copied"; } catch (_) {} return; }
      if (b.dataset.wm === "out") { m.remove(); await EchoWallet.disconnect(); }
    });
    setTimeout(() => document.addEventListener("click", function off(ev) {
      if (!m.contains(ev.target) && ev.target !== $("connect")) { m.remove(); document.removeEventListener("click", off); }
    }), 0);
  }
  $("connect").addEventListener("click", () => (EchoWallet.privy && EchoWallet.account ? walletMenu() : connect()));

  // email / social sign-in makes a fresh, empty wallet: show where to send HYPE before it can deploy
  let fundTimer = 0;
  async function renderFundHint() {
    const el = $("fundHint");
    clearInterval(fundTimer);
    if (EchoWallet.kind !== "privy-embedded" || !EchoWallet.account) { el.hidden = true; return; }
    const addr = EchoWallet.account;
    const fee = BigInt((state.status && state.status.deployFeeWei) || 0);
    const draw = async () => {
      let bal = null;
      try { bal = await EchoWallet.elysiumBalance(addr); } catch (_) {}
      const enough = bal != null && bal > fee;
      el.hidden = false;
      el.className = "fundhint" + (enough ? " ok" : "");
      el.innerHTML = `<div class="fh-top"><b>${enough ? "Your wallet is funded" : "Fund your wallet to deploy"}</b>
          <span>${bal == null ? "balance unavailable" : Echo.hype(bal.toString(), 4) + " HYPE on Elysium"}</span></div>
        <div class="fh-addr"><code>${Echo.esc(addr)}</code><button type="button" class="btn ghost" data-fh="copy">Copy</button></div>
        <p>${enough ? "You have enough for the deploy fee and gas." : `Deploying costs ${Echo.hype(fee.toString(), 4)} HYPE plus a little gas. Send HYPE on <b>Elysium</b> to this address, or bridge it over from HyperEVM at <a href="https://elysium.kinetiq.xyz" target="_blank" rel="noopener">elysium.kinetiq.xyz</a>.`}</p>`;
      const c = el.querySelector('[data-fh="copy"]');
      c.addEventListener("click", async () => { try { await navigator.clipboard.writeText(addr); c.textContent = "Copied"; } catch (_) {} });
    };
    await draw();
    fundTimer = setInterval(draw, 20000);
  }

  document.addEventListener("echo:wallet", () => {
    $("connect").textContent = EchoWallet.account ? Echo.short(EchoWallet.account) + (EchoWallet.privy ? " ▾" : "") : "Sign in";
    updateButton();
    renderFundHint();
  });

  // Pop-up after a successful deploy: the new agent's details and a way into its trading terminal.
  function showDeployed(d) {
    const old = document.getElementById("deployedModal");
    if (old) old.remove();
    const risk = RISKS[d.risk] || RISKS[1];
    const exp = (Echo.cfg.explorer || "https://elysium.kinetiq.xyz").replace(/\/$/, "");
    const scored = new Map((state.leaders || []).map((l) => [String(l.address).toLowerCase(), l]));
    const leaderRows = d.leaders.map((addr) => {
      const l = scored.get(String(addr).toLowerCase());
      const score = l && l.score != null ? `<span class="muted">score ${Math.round(l.score)}</span>` : "";
      return `<li><a href="https://app.hyperliquid.xyz/explorer/address/${Echo.esc(addr)}" target="_blank" rel="noopener">${Echo.esc(Echo.short(addr))}</a> ${score}</li>`;
    }).join("");
    const funding = d.mode === "own"
      ? (d.modeOk ? "Your own USDC. Add funds from the terminal once its account is ready." : `<span class="rose">Not set yet${d.modeErr ? " (" + Echo.esc(d.modeErr) + ")" : ""}.</span> Finish it with <b>Use my own funds</b> in the terminal.`)
      : "The daily pool. Its first share arrives with the next payout after its account is ready.";
    const el = document.createElement("div");
    el.id = "deployedModal";
    el.className = "dmodal";
    el.setAttribute("role", "dialog");
    el.setAttribute("aria-modal", "true");
    el.setAttribute("aria-labelledby", "dmTitle");
    el.innerHTML = `
      <div class="dmodal-box">
        <button class="dmodal-x" type="button" aria-label="Close">×</button>
        <div class="eyebrow">Agent deployed</div>
        <div class="dmodal-head">
          <pre class="dmodal-av">${Echo.esc(Echo.avatar(d.id || 0, true))}</pre>
          <div><h2 id="dmTitle">${Echo.esc(d.name.toUpperCase())}</h2><span class="muted">${d.id ? "Agent #" + d.id + " · " : ""}live on Elysium</span></div>
        </div>
        <dl class="dmodal-list">
          <dt>Leaders</dt><dd><ul>${leaderRows}</ul></dd>
          <dt>Risk</dt><dd><b>${Echo.esc(risk.label)}</b> <span class="muted">${Echo.esc(risk.caps)}</span></dd>
          <dt>Funded by</dt><dd>${funding}</dd>
          <dt>Status</dt><dd>Setting up its Hyperliquid account, usually a few minutes. It starts flat and enters with its leaders' next trades.</dd>
          <dt>Deploy tx</dt><dd><a href="${exp}/tx/${Echo.esc(d.hash)}" target="_blank" rel="noopener">${Echo.esc(Echo.short(d.hash))} ↗</a></dd>
        </dl>
        <div class="dmodal-ctas">
          <a class="btn-blue" href="${d.id ? "/agent/" + d.id + "?new" : "/app#agents"}">${d.id ? "Open trading terminal →" : "See my agents →"}</a>
          <button class="btn ghost dmodal-stay" type="button">Stay here</button>
        </div>
        <p class="dmodal-note muted">${d.id ? "Fund it, pause it, change leaders and watch every trade live from its terminal." : "Your agent's card will appear under Agents in a moment."}</p>
      </div>`;
    const close = () => { el.remove(); document.removeEventListener("keydown", onKey); };
    const onKey = (e) => { if (e.key === "Escape") close(); };
    el.addEventListener("click", (e) => { if (e.target === el) close(); });
    el.querySelector(".dmodal-x").addEventListener("click", close);
    el.querySelector(".dmodal-stay").addEventListener("click", close);
    document.addEventListener("keydown", onKey);
    document.body.appendChild(el);
    el.querySelector(".btn-blue").focus();
  }
  window.EchoDeployed = showDeployed; // handy for testing the pop-up

  $("deployBtn").addEventListener("click", async () => {
    const st = state.status;
    if (!st || st.registryPaused) return;
    if (!EchoWallet.account && !(await connect())) return;
    const name = $("agentName").value.trim();
    try {
      flash("Confirm in your wallet…");
      const hash = await EchoWallet.deploy({
        registry: st.registry, chainId: st.chainId, feeWei: st.deployFeeWei,
        name, leaders: state.picked, risk: state.risk,
      });
      flash("Sent. Waiting for Elysium to confirm…");
      const r = await EchoWallet.waitReceipt(hash);
      if (r && r.status === "0x1") {
        const id = deployedId(r);
        const shown = { id, name, leaders: state.picked.slice(), risk: state.risk, mode: state.mode, hash, modeOk: false, modeErr: "" };
        if (state.mode === "own" && id) {
          flash(`Deployed as agent #${id}. Now sign once to set it to run on your own funds…`);
          try {
            await setMode(id, "own");
            shown.modeOk = true;
            $("deployMsg").innerHTML = `Deployed agent #${id} on your own funds. It shows as “Setting up” until its Hyperliquid account is ready; then use <b>Fund</b> on its card to add USDC. <span class="muted">tx ${Echo.esc(Echo.short(hash))}</span>`;
          } catch (e) {
            shown.modeErr = (e && e.message) || "not signed";
            $("deployMsg").innerHTML = `Deployed agent #${id}, but its funding isn't set yet (${Echo.esc(e.message || "not signed")}). Use <b>Use my own funds</b> on its card to finish. <span class="muted">tx ${Echo.esc(Echo.short(hash))}</span>`;
          }
        } else {
          $("deployMsg").innerHTML = `Deployed${id ? " agent #" + id : ""}. It shows as “Setting up” until its Hyperliquid account is created, then the daily pool starts funding it. <span class="muted">tx ${Echo.esc(Echo.short(hash))}</span>`;
        }
        $("deployMsg").className = "msg ok";
        showDeployed(shown);
        setTimeout(() => { loadStatus(); loadAgents(); }, 4000);
      } else if (r) {
        flash("The transaction reverted. Nothing was charged except gas.", true);
      } else {
        flash("Still pending. Check your wallet's activity: tx " + hash, true);
      }
    } catch (e) {
      flash(e && e.code === 4001 ? "Cancelled in wallet." : (e.message || String(e)), true);
    }
  });

  // ------------------------------------------------------------ boot
  renderRisks();
  renderModes();
  window.EchoApp = { reloadAgents: () => loadAgents() };
  loadStatus().then(loadAgents);
  loadLeaders();
  setInterval(() => { loadStatus(); loadAgents(); }, 30000);
  if (window.ethereum) {
    window.ethereum.request({ method: "eth_accounts" }).then((a) => {
      if (a && a[0]) {
        EchoWallet.account = a[0];
        document.dispatchEvent(new CustomEvent("echo:wallet"));
      }
    }).catch(() => {});
  }
})();

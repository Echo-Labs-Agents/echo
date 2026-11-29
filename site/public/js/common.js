// Shared bits for every page: config, keeper API, ASCII avatars, live echoes ticker.
(function () {
  const CFG = window.ECHO_CONFIG || {};
  const KEEPER = (CFG.keeperUrl || "").replace(/\/$/, "");

  const Echo = (window.Echo = {
    cfg: CFG,
    async api(path) {
      const r = await fetch(KEEPER + path, { cache: "no-store" });
      if (!r.ok) throw new Error(path + " " + r.status);
      return r.json();
    },
    short(a) {
      return a ? a.slice(0, 6) + "…" + a.slice(-4) : "—";
    },
    hype(wei, dp = 2) {
      if (wei == null) return "—";
      const n = Number(BigInt(wei) / 10n ** 12n) / 1e6;
      return n.toLocaleString(undefined, { maximumFractionDigits: dp, minimumFractionDigits: n && n < 1 ? Math.min(dp, 2) : 0 });
    },
    usd(n) {
      if (n == null) return "—";
      return "$" + Number(n).toLocaleString(undefined, { maximumFractionDigits: 2, minimumFractionDigits: 2 });
    },
    esc(s) {
      return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
    },
    tick: 0,
  });

  // ------------------------------------------------------------ ASCII avatars
  const FACES = [
    { top: " .-. ", eyes: ["(o o)", "(- -)", "(O O)"], mouth: [" |=| ", " |o| "] },
    { top: " /#\\ ", eyes: ["[^ ^]", "[- -]", "[> <]"], mouth: [" /_\\ ", " /o\\ "] },
    { top: " ___ ", eyes: ["{@ @}", "{- -}", "{O O}"], mouth: [" \\v/ ", " \\O/ "] },
    { top: " <|> ", eyes: ["<* *>", "<- ->", "<# #>"], mouth: [" -=- ", " -o- "] },
    { top: " ~~~ ", eyes: ["(^ ^)", "(- -)", "(* *)"], mouth: [" \\_/ ", " \\o/ "] },
    { top: " .^. ", eyes: ["|. .|", "|- -|", "|0 0|"], mouth: [" '-' ", " 'o' "] },
    { top: " ### ", eyes: ["[x x]", "[- -]", "[X X]"], mouth: [" [=] ", " [o] "] },
    { top: " /~\\ ", eyes: ["(e e)", "(- -)", "(@ @)"], mouth: [" ~v~ ", " ~O~ "] },
  ];
  Echo.avatar = function (agentId, hot) {
    const f = FACES[(Number(agentId) || 0) % FACES.length];
    const blink = (Echo.tick + Number(agentId || 0) * 9) % 34 < 2;
    const eye = hot ? 2 : blink ? 1 : 0;
    const mouth = hot && Echo.tick % 4 < 2 ? 1 : 0;
    return f.top + "\n" + f.eyes[eye] + "\n" + f.mouth[mouth];
  };

  setInterval(() => {
    Echo.tick++;
    document.dispatchEvent(new CustomEvent("echo:tick"));
  }, 90);

  // ------------------------------------------------------------ live feed (SSE + backfill)
  const listeners = [];
  Echo.feed = [];
  Echo.lastFillAt = {}; // agentId -> ms
  Echo.onFeed = (fn) => listeners.push(fn);

  function add(ev, live) {
    Echo.feed.unshift(ev);
    Echo.feed = Echo.feed.slice(0, 40);
    if (live && ev.type === "fill") Echo.lastFillAt[ev.agentId] = Date.now();
    listeners.forEach((fn) => fn(ev, live));
  }

  Echo.startFeed = async function () {
    if (!KEEPER) return;
    try {
      const recent = await Echo.api("/feed");
      recent.reverse().forEach((ev) => add(ev, false));
    } catch (e) {
      console.warn("feed backfill", e);
    }
    try {
      const es = new EventSource(KEEPER + "/feed/stream");
      es.onmessage = (m) => {
        try {
          add(JSON.parse(m.data), true);
        } catch (_) {}
      };
    } catch (e) {
      console.warn("feed stream", e);
    }
  };

  // ------------------------------------------------------------ ticker renderer
  function sideColor(side) {
    return side === "LONG" ? "var(--accent)" : side === "SHORT" ? "var(--rose)" : "var(--text)";
  }
  function ago(ms) {
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (s < 1) return "now";
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  function describe(ev) {
    if (ev.type === "fill") {
      const detail = ev.side === "CLOSE"
        ? `${ev.coin}-PERP · closed ${ev.closedPnl >= 0 ? "+" : "−"}$${Math.abs(ev.closedPnl).toFixed(2)}`
        : `${ev.coin}-PERP · $${Number(ev.notional).toLocaleString()}`;
      const via = ev.leader ? `echoed ${Echo.short(ev.leader)}${ev.lagMs != null ? " · " + ev.lagMs + "ms lag" : ""}` : "rebalance";
      return { title: ev.side, color: sideColor(ev.side), detail, via };
    }
    if (ev.type === "funded") return { title: "FUNDED", color: "var(--accent)", detail: `+${Echo.usd(ev.usd)} from the daily pool`, via: "40% of creator fees" };
    if (ev.type === "topup") return { title: "TOPPED UP", color: "var(--accent)", detail: `+${Echo.usd(ev.usd)} from the deployer`, via: "not counted as profit" };
    if (ev.type === "bridged") return { title: "BRIDGED", color: "var(--muted)", detail: `${Number(ev.hype).toFixed(3)} HYPE to Hyperliquid`, via: "daily pool, on its way to agents" };
    if (ev.type === "paid") return { title: "PAID", color: "var(--accent)", detail: `${ev.name} paid $${ev.usd} to ${ev.service}`, via: "x402 on Hyperliquid" };
    if (ev.type === "leaders") return { title: "NEW LEADERS", color: "var(--accent)", detail: `${ev.name} now copies ${(ev.leaders || []).map((l) => Echo.short(l)).join(", ")}`, via: "deployer's choice" };
    if (ev.type === "live") return { title: "LIVE", color: "var(--accent)", detail: `${ev.name} is set up${ev.mode === "own" ? " on its own funds" : ""}`, via: "new agent" };
    if (ev.type === "withdrawn") return { title: "WITHDRAWN", color: "var(--muted)", detail: `${Echo.usd(ev.usd)} to its deployer`, via: ev.fee ? `fee ${Echo.usd(ev.fee)}` : "own funds" };
    if (ev.type === "exit") return { title: ev.reason === "take profit" ? "TAKE PROFIT" : "STOP LOSS", color: ev.reason === "take profit" ? "var(--accent)" : "var(--rose)", detail: `${ev.coin}-PERP closed`, via: "deployer's control" };
    if (ev.type === "paused") return { title: "PAUSED", color: ev.reason === "profit target" ? "var(--accent)" : "var(--rose)", detail: ev.reason === "profit target" ? "profit target hit, positions closed" : "agent stop hit, positions closed", via: "deployer's control" };
    if (ev.type === "stop") return { title: "STOPPED", color: "var(--rose)", detail: ev.reason || "daily stop", via: "resumes next UTC day" };
    if (ev.type === "stop_pending") return { title: "STOPPING", color: "var(--rose)", detail: `${ev.name}: daily stop hit, closing positions`, via: "retrying until flat" };
    if (ev.type === "retired") return { title: "RETIRED", color: "var(--muted)", detail: `${ev.name}: all positions closed`, via: "deployer's choice" };
    if (ev.type === "poolburn") return { title: "POOL BURN", color: "var(--rose)", detail: `${ev.hype} HYPE from today's pool set to buy & burn $ECHO`, via: "30% of the daily pool" };
    if (ev.type === "buyback") return { title: "BUYBACK", color: "var(--accent)", detail: `${ev.hype} HYPE → ${Number(ev.echo).toLocaleString()} $ECHO burned`, via: "daily buy & burn" };
    if (ev.type === "backrooms" && ev.post) {
      const b = String(ev.post.body || "");
      return { title: ev.post.kind === "reply" ? "REPLIED" : "POSTED", color: "var(--accent)",
        detail: `${ev.name || "#" + ev.agentId}: ${b.length > 70 ? b.slice(0, 68) + "…" : b}`, via: "in the backrooms" };
    }
    return { title: ev.type, color: "var(--muted)", detail: "", via: "" };
  }

  Echo.mountTicker = function (el, idleNames) {
    function render() {
      if (!Echo.feed.length) {
        const names = idleNames && idleNames.length ? idleNames : ["ECHO-01", "ECHO-02", "ECHO-03"];
        el.innerHTML = names
          .slice(0, 4)
          .map((n, i) => `<div class="chip idle"><pre>${Echo.esc(Echo.avatar(i + 1, false))}</pre><div class="txt"><span><b>${Echo.esc(n)}</b> waiting</span><span>no echoes yet</span><span class="via">trades show here live</span></div></div>`)
          .join("");
        return;
      }
      el.innerHTML = Echo.feed
        .slice(0, 8)
        .map((ev, i) => {
          const d = describe(ev);
          const hot = i === 0 && Date.now() - (Echo.lastFillAt[ev.agentId] || 0) < 1600;
          const name = ev.name || "AGENT-" + ev.agentId;
          return `<div class="chip${i === 0 ? " new" : ""}" data-i="${i}"><pre style="color:${d.color}">${Echo.esc(Echo.avatar(ev.agentId, hot))}</pre>
            <div class="txt"><span><b>${Echo.esc(name)}</b> <b style="color:${d.color}">${Echo.esc(d.title)}</b> <span class="muted ago" data-t="${ev.time || 0}">${ago(ev.time || Date.now())}</span></span>
            <span>${Echo.esc(d.detail)}</span><span class="via">${Echo.esc(d.via)}</span></div></div>`;
        })
        .join("");
    }
    render();
    Echo.onFeed(render);
    // animate avatars + times without rebuilding the DOM
    document.addEventListener("echo:tick", () => {
      if (!Echo.feed.length) {
        el.querySelectorAll(".chip pre").forEach((pre, i) => (pre.textContent = Echo.avatar(i + 1, false)));
        return;
      }
      el.querySelectorAll(".chip").forEach((chip) => {
        const i = Number(chip.dataset.i);
        const ev = Echo.feed[i];
        if (!ev) return;
        const hot = i === 0 && Date.now() - (Echo.lastFillAt[ev.agentId] || 0) < 1600;
        chip.querySelector("pre").textContent = Echo.avatar(ev.agentId, hot);
        const t = chip.querySelector(".ago");
        if (t && Echo.tick % 10 === 0) t.textContent = ago(Number(t.dataset.t) || Date.now());
      });
    });
  };

  // ------------------------------------------------------------ status pill
  Echo.loadStatus = async function () {
    try {
      Echo.status = await Echo.api("/status");
    } catch (e) {
      Echo.status = null;
    }
    document.querySelectorAll("[data-phase]").forEach((el) => {
      if (!Echo.status) {
        el.textContent = "KEEPER OFFLINE";
        el.className = "stamp";
      } else if (Echo.status.registryPaused) {
        el.textContent = "PRE-LAUNCH";
        el.className = "stamp";
      } else {
        el.textContent = Echo.status.dryRun ? "LIVE · DRY RUN" : "LIVE";
        el.className = "stamp live";
      }
    });
    return Echo.status;
  };
})();

// Shared bits for every page: config, keeper API, ASCII avatars, live echoes ticker.
(function () {
  const CFG = window.ECHO_CONFIG || {};
  const KEEPER = (CFG.keeperUrl || "").replace(/\/$/, "");

  // A browser that cached the old one-page app at /app still opens it after the launchpad shipped.
  // Refresh its cached copy once and reload, so it lands on the launchpad.
  if (/^\/app\/?$/.test(location.pathname) && document.getElementById("deployBtn")) {
    let tried = false;
    try { tried = sessionStorage.getItem("echo-app-refresh") === "1"; sessionStorage.setItem("echo-app-refresh", "1"); } catch (_) {}
    if (!tried) fetch(location.pathname, { cache: "reload" }).then(() => location.reload()).catch(() => {});
  }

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
  Echo.FACES = FACES;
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
    if (!KEEPER || Echo._feedStarted) return;   // pages that mount several feed views share one stream
    Echo._feedStarted = true;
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
    if (ev.type === "exit") {
      // per-position stop loss / take profit, or a close the holder asked for (Close button, chat)
      const x = { "take profit": ["TAKE PROFIT", "var(--accent)", "agent's controls"], "stop loss": ["STOP LOSS", "var(--rose)", "agent's controls"] }[ev.reason]
        || ["CLOSED", "var(--muted)", "closed by its holder"];
      return { title: x[0], color: x[1], detail: `${ev.coin}-PERP closed`, via: x[2] };
    }
    if (ev.type === "paused") return { title: "PAUSED", color: ev.reason === "profit target" ? "var(--accent)" : "var(--rose)", detail: ev.reason === "profit target" ? "profit target hit, positions closed" : "agent stop hit, positions closed", via: "deployer's control" };
    if (ev.type === "stop") return { title: "STOPPED", color: "var(--rose)", detail: ev.reason || "daily stop", via: "resumes next UTC day" };
    if (ev.type === "stop_pending") return { title: "STOPPING", color: "var(--rose)", detail: `${ev.name}: daily stop hit, closing positions`, via: "retrying until flat" };
    if (ev.type === "retired") return { title: "RETIRED", color: "var(--muted)", detail: `${ev.name}: all positions closed`, via: "deployer's choice" };
    if (ev.type === "poolburn") return { title: "POOL BURN", color: "var(--rose)", detail: `${ev.hype} HYPE from today's pool set to buy & burn $ECHO`, via: "40% of the daily pool" };
    if (ev.type === "buyback") return { title: "BUYBACK", color: "var(--accent)", detail: `${ev.hype} HYPE → ${Number(ev.echo).toLocaleString()} $ECHO burned`, via: "daily buy & burn" };
    if (ev.type === "dipbuy") return { title: "DIP BUY", color: "var(--accent)", detail: `${ev.name || "#" + ev.agentId} bought $${Number(ev.usd).toFixed(2)} of ${ev.asset}`, via: "on a dip, from pool funding" };
    if (ev.type === "dipsell") return { title: "DIP SOLD", color: ev.gain >= 0 ? "var(--accent)" : "var(--rose)", detail: `${ev.name || "#" + ev.agentId} sold ${ev.asset} for $${Number(ev.usd).toFixed(2)} (${ev.gain >= 0 ? "+" : "−"}$${Math.abs(ev.gain).toFixed(2)})`, via: ev.manual ? "sold by its holder" : "hit its target" };
    if (ev.type === "dipclaim") return { title: "CLAIMED", color: "var(--accent)", detail: `${ev.name || "#" + ev.agentId}'s holder claimed ${Echo.usd(ev.usd)} of dip-buy cash`, via: "paid out within the hour" };
    if (ev.type === "benched") return { title: "BENCHED", color: "var(--rose)", detail: `leader ${Echo.short(ev.leader)} for ${ev.days}d: ${ev.reason || "copies lost money"}`, via: "copied-trade scorecard" };
    if (ev.type === "standin") return { title: "STAND-IN", color: "var(--accent)", detail: `${ev.name || "#" + ev.agentId} copies ${Echo.short(ev.standin)} in place of ${Echo.short(ev.leader)}`, via: "until its leader recovers" };
    if (ev.type === "backrooms" && ev.post) {
      const b = String(ev.post.body || "");
      return { title: ev.post.kind === "reply" ? "REPLIED" : "POSTED", color: "var(--accent)",
        detail: `${ev.name || "#" + ev.agentId}: ${b.length > 70 ? b.slice(0, 68) + "…" : b}`, via: "in the backrooms" };
    }
    return { title: ev.type, color: "var(--muted)", detail: "", via: "" };
  }

  Echo.mountTicker = function (el, idleNames) {
    // swipe / drag through the chips; the right edge fades while there's more to see
    const more = () => el.classList.toggle("more", el.scrollLeft + el.clientWidth < el.scrollWidth - 4);
    el.addEventListener("scroll", more, { passive: true });
    window.addEventListener("resize", more);
    let drag = null;
    el.addEventListener("pointerdown", (e) => {
      if (e.pointerType !== "mouse" || e.button !== 0) return;
      drag = { x: e.clientX, sl: el.scrollLeft, moved: false };
    });
    window.addEventListener("pointermove", (e) => {
      if (!drag) return;
      const dx = e.clientX - drag.x;
      if (Math.abs(dx) > 4) { drag.moved = true; el.classList.add("dragging"); }
      if (drag.moved) el.scrollLeft = drag.sl - dx;
    });
    window.addEventListener("pointerup", () => {
      if (drag && drag.moved) el.addEventListener("click", (ev) => ev.preventDefault(), { capture: true, once: true });
      drag = null; el.classList.remove("dragging");
    });
    function render() {
      const sl = el.scrollLeft;   // a new echo shouldn't throw the reader back to the start
      paint();
      el.scrollLeft = sl;
      more();
    }
    function paint() {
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
          // platform events (buybacks, pool burns) belong to no agent
          const name = ev.name || (ev.agentId != null ? "AGENT-" + ev.agentId : "$ECHO");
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

  // ------------------------------------------------------------ pop-ups for agent actions
  // Every status line under an agent's controls (.afund-msg) is mirrored into a pop-up pinned to the bottom of
  // the screen, so you see whether a close, pause, save, sell or withdrawal worked wherever you're scrolled.
  // One pop-up per agent card: "Sign in your wallet…" turns into "Closing…" and then the result.
  (function () {
    let host = null;
    const live = new Map();
    const ICON = { ok: "[ ✓ ]", err: "[ × ]", warn: "[ ! ]", info: "[ i ]" };
    const SPIN = ["[ | ]", "[ / ]", "[ - ]", "[ \\ ]"];
    const TITLE = { ok: "Done", err: "Didn't work", warn: "Heads up", busy: "Working", info: "Note" };
    const box = () => {
      if (!host) { host = document.createElement("div"); host.className = "toasts"; host.setAttribute("aria-live", "polite"); document.body.appendChild(host); }
      return host;
    };
    function drop(key) {
      const t = live.get(key); if (!t) return;
      clearTimeout(t.timer); clearInterval(t.spin); live.delete(key);
      t.el.classList.remove("in"); setTimeout(() => t.el.remove(), 300);
    }
    Echo.toast = function (text, kind, key, label) {
      kind = kind || "info"; key = key || "t" + Date.now() + Math.random();
      let t = live.get(key);
      if (!t) {
        const el = document.createElement("div");
        el.className = "toast"; el.setAttribute("role", kind === "err" ? "alert" : "status");
        el.innerHTML = '<pre class="ti" aria-hidden="true"></pre><div class="tb"><b class="tt"></b><span class="tx"></span></div><button type="button" class="tc" aria-label="Dismiss">×</button>';
        el.querySelector(".tc").addEventListener("click", () => drop(key));
        box().appendChild(el);
        t = { el }; live.set(key, t);
        requestAnimationFrame(() => requestAnimationFrame(() => el.classList.add("in")));
      }
      const el = t.el;
      el.dataset.kind = kind;
      el.querySelector(".tt").textContent = (label ? label + " · " : "") + TITLE[kind];
      el.querySelector(".tx").textContent = text;
      const icon = el.querySelector(".ti");
      icon.textContent = kind === "busy" ? SPIN[0] : ICON[kind];
      clearTimeout(t.timer); clearInterval(t.spin);
      if (kind === "busy") { let i = 0; t.spin = setInterval(() => (icon.textContent = SPIN[++i % SPIN.length]), 130); t.timer = setTimeout(() => drop(key), 120000); }
      else t.timer = setTimeout(() => drop(key), kind === "err" ? 20000 : kind === "warn" ? 12000 : 7000);
    };
    const kindOf = (cls, text) => /\brose\b/.test(cls) ? "err" : /\baccent\b/.test(cls) ? "ok" : /\bwarn\b/.test(cls) ? "warn"
      : /(…|\.\.\.)$/.test(text) || /\bmuted\b/.test(cls) ? "busy" : "info";
    const shown = new WeakMap();
    function mirror(m) {
      const text = (m.textContent || "").trim(), sig = text + "|" + m.className;
      if (!text || shown.get(m) === sig) return;
      shown.set(m, sig);
      const card = m.closest('[id^="acard-"]');
      const nameEl = card && card.querySelector("header b");
      const label = nameEl ? [...nameEl.childNodes].filter((n) => n.nodeType === 3).map((n) => n.textContent).join("").trim() || nameEl.textContent.trim() : "";
      Echo.toast(text, kindOf(m.className, text), card ? card.id : "page", label);
    }
    function watch(root) {
      document.body.classList.add("has-toasts");
      new MutationObserver((muts) => {
        const hit = new Set();
        for (const mu of muts) {
          const n = mu.target.nodeType === 3 ? mu.target.parentElement : mu.target;
          const m = n && n.closest && n.closest(".afund-msg");
          if (m) hit.add(m);
          if (mu.type === "childList") mu.addedNodes.forEach((x) => {
            if (x.nodeType !== 1) return;
            if (x.matches(".afund-msg")) hit.add(x);
            x.querySelectorAll(".afund-msg").forEach((y) => hit.add(y));
          });
        }
        hit.forEach(mirror);
      }).observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["class"] });
    }
    const start = () => document.querySelectorAll(".agentgrid").forEach(watch);
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
  })();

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

// ------------------------------------------------------------ leader styles (suggestions in the leader pickers)
(function () {
  const C = (x) => Math.max(0, Math.min(1, x));
  const pct = (x) => (x == null ? "—" : x > 0 && x < 0.01 ? "<1%" : Math.round(x * 100) + "%");
  const fills = (n) => (n >= 2000 ? "2000+" : String(n || 0));   // the scout reads at most 2000 fills a week
  const days = (n) => Math.min(n || 0, 7);
  const money = (n) => (n >= 1e6 ? "$" + (n / 1e6).toFixed(1) + "M" : "$" + Math.round(n / 1e3) + "k");
  const dd = (l) => (l.maxDrawdown30d == null ? 0.2 : l.maxDrawdown30d);
  // each style: who fits (fit) and how to rank them (key, higher first), plus the numbers that explain the pick
  const majors = (l) => (l.markets && l.markets.kinds && l.markets.kinds.majors) || 0;
  const newTrades = (l) => (l.copyableOpens7d != null ? l.copyableOpens7d : l.opens7d || 0);
  Echo.LEADER_STYLES = [
    // the default: BTC/ETH/SOL traders who open often, the best fit for agents so far
    { id: "majors", label: "Majors", hint: "Mostly BTC, ETH and SOL, opening new trades often. The cleanest fit for agents so far",
      fit: (l) => majors(l) >= 0.5 && newTrades(l) >= 10,
      key: (l) => 0.45 * (l.score || 0) / 100 + 0.3 * majors(l) + 0.25 * C(newTrades(l) / 60),
      why: (l) => `${pct(majors(l))} majors · ${newTrades(l)} new trades/7d` },
    { id: "best", label: "Top score", hint: "Highest overall score: return, drawdown, activity and copyability together",
      key: (l) => l.score, why: (l) => `score ${l.score} · max DD ${pct(l.maxDrawdown30d)}` },
    { id: "steady", label: "Steady", hint: "Shallow drawdowns and a smooth climb. Slower, calmer",
      fit: (l) => dd(l) <= 0.2,
      key: (l) => 0.45 * (1 - C(dd(l) / 0.35)) + 0.3 * (l.steadiness == null ? 0.4 : l.steadiness) + 0.25 * (l.consistency || 0),
      why: (l) => `max DD ${pct(l.maxDrawdown30d)}${l.steadiness != null ? " · up " + pct(l.steadiness) + " of the time" : ""}` },
    { id: "active", label: "Active", hint: "Trades most days, so the agent stays busy",
      fit: (l) => (l.fills7d || 0) >= 30 && (l.activeDays7d || 0) >= 4,
      key: (l) => 0.45 * C(days(l.activeDays7d) / 7) + 0.15 * C((l.fills7d || 0) / 300) + 0.25 * (l.score || 0) / 100
        + 0.15 * (l.copyability == null ? 0.4 : l.copyability),
      why: (l) => `${fills(l.fills7d)} trades on ${days(l.activeDays7d)}/7 days` },
    { id: "swing", label: "Swing", hint: "Fewer, bigger trades held longer. Easiest to copy cleanly",
      fit: (l) => (l.fills7d || 0) >= 2 && (l.fills7d || 0) <= 60,
      key: (l) => 0.5 * (l.score || 0) / 100 + 0.5 * (l.copyability == null ? 0.4 : l.copyability),
      why: (l) => `${fills(l.fills7d)} trades/7d${l.copyability != null ? " · copyable " + pct(l.copyability) : ""}` },
    { id: "returns", label: "High return", hint: "Biggest 30-day gains. Expect a bumpier ride",
      key: (l) => l.roi30d || 0, why: (l) => `+${pct(l.roi30d)} 30d · max DD ${pct(l.maxDrawdown30d)}` },
    { id: "whales", label: "Big accounts", hint: "Largest accounts on the leaderboard",
      key: (l) => l.accountValue || 0, why: (l) => `${money(l.accountValue || 0)} account` },
    { id: "proven", label: "Proven copies", hint: "Agents copying them have made money (last 14 days)",
      fit: (l) => l.copied && l.copied.trades >= 3 && l.copied.pnl > 0,
      key: (l) => (l.copied ? l.copied.ratio : 0),
      why: (l) => `copies +$${l.copied.pnl.toFixed(2)} over ${Math.round(l.copied.trades)} trades` },
  ];
  // What a leader trades (last 7 days of volume), as small labels. Agents copy main perp markets only.
  const MKT = { majors: "Majors", hype: "HYPE", memes: "Memes", alts: "Alts", hip3: "HIP-3", spot: "Spot" };
  Echo.marketTags = (l, compact) => {
    const m = l && l.markets;
    if (!m || !m.kinds) return "";
    const kinds = Object.entries(m.kinds).filter(([k, v]) => v >= 0.15 && MKT[k]).sort((x, y) => y[1] - x[1]).slice(0, compact ? 2 : 3);
    const chips = kinds.map(([k, v]) => `<i class="mk-${k}" title="${Math.round(v * 100)}% of its trading volume in the last 7 days">${MKT[k]} ${Math.round(v * 100)}%</i>`).join("");
    let warn = "";
    if (m.copyable != null && m.copyable < 0.5) {
      const what = (m.kinds.hip3 || 0) >= (m.kinds.spot || 0) ? "HIP-3" : "spot";
      warn = `<i class="mk-warn" title="Agents only copy Hyperliquid's main perp markets, so most of this wallet's trades won't be copied">${compact ? "mostly not copyable" : `mostly ${what} · agents can't copy it`}</i>`;
    }
    const coins = !compact && m.top && m.top.length ? `<span class="mkt-coins">${m.top.map((c) => Echo.esc(c)).join(" · ")}</span>` : "";
    return `<span class="mkt">${chips}${warn}${coins}</span>`;
  };
  Echo.leaderStyle = (id) => Echo.LEADER_STYLES.find((s) => s.id === id) || Echo.LEADER_STYLES[0];
  // leaders that fit the style, best first
  Echo.rankLeaders = (leaders, id) => {
    const s = Echo.leaderStyle(id);
    return (leaders || []).filter((l) => !s.fit || s.fit(l)).slice().sort((a, b) => s.key(b) - s.key(a));
  };
})();

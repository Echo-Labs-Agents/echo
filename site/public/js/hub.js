// Launchpad (/app): live numbers and little ASCII pictures on the four tiles.
(function () {
  const $ = (id) => document.getElementById(id);
  const set = (id, t) => { const el = $(id); if (el) el.textContent = t; };
  const money = (n) => (n >= 1e6 ? "$" + (n / 1e6).toFixed(1) + "M" : n >= 1e3 ? "$" + (n / 1e3).toFixed(1) + "k" : "$" + Math.round(n));
  const S = { leaders: [], agents: [], next: 1, hot: {} };

  async function load() {
    const [st, leaders, agents] = await Promise.all([
      Echo.loadStatus().catch(() => null),
      Echo.api("/leaders").catch(() => null),
      Echo.api("/agents").catch(() => null),
    ]);
    if (st) {
      set("hsPool", Echo.hype(st.poolBalanceWei, 2));
      set("hsFee", Echo.hype(st.deployFeeWei, 2));
      set("tFee", Echo.hype(st.deployFeeWei, 2));
      S.next = (Number(st.agentCount) || 0) + 1;
    }
    if (leaders) {
      S.leaders = leaders;
      set("tTraders", leaders.length);
      const top = leaders.reduce((m, l) => Math.max(m, l.score || 0), 0);
      set("tTop", top ? "top score " + Math.round(top) : "");
    }
    if (agents) {
      S.agents = agents.filter((a) => a.status === "Live");
      set("tLive", S.agents.length);
      set("hsLive", S.agents.length);
      const eq = S.agents.reduce((s, a) => s + (Number(a.equity) || 0), 0);
      set("tEquity", eq ? money(eq) + " in their accounts" : "");
    }
    drawTraders();
  }

  // 01: the top scores as a small bar chart
  function drawTraders() {
    const el = $("artTraders");
    if (!el) return;
    const xs = S.leaders.slice().sort((a, b) => (b.score || 0) - (a.score || 0)).slice(0, 12).map((l) => l.score || 0);
    if (!xs.length) { el.textContent = ""; return; }
    const max = Math.max(...xs), min = Math.min(...xs) - 6, rows = 4, part = " ▁▂▃▄▅▆▇█";
    const lines = [];
    for (let r = rows - 1; r >= 0; r--) {
      lines.push(xs.map((v) => {
        const h = ((v - min) / (max - min || 1)) * rows - r;
        return h >= 1 ? "█" : h <= 0 ? " " : part[Math.round(h * 8)];
      }).join(""));
    }
    lines.push("─".repeat(xs.length));
    el.textContent = lines.join("\n");
  }

  // 02: the face the next agent will get, waking up now and then
  // 03: the live agents' faces, lit when they trade
  function paint() {
    const d = $("artDeploy");
    if (d) d.textContent = Echo.avatar(S.next, Echo.tick % 60 < 8);
    const a = $("artAgents");
    if (!a) return;
    const shown = S.agents.slice(0, 4);
    if (!shown.length) { a.textContent = ""; return; }
    const faces = shown.map((x) => ({ id: x.id, hot: Date.now() < (S.hot[x.id] || 0), lines: Echo.avatar(x.id, Date.now() < (S.hot[x.id] || 0)).split("\n") }));
    a.innerHTML = [0, 1, 2].map((i) => faces.map((f) => f.hot ? `<span class="hot">${Echo.esc(f.lines[i])}</span>` : Echo.esc(f.lines[i])).join("  ")).join("\n");
  }

  Echo.onFeed((ev, live) => { if (live && ev.type === "fill" && ev.agentId) S.hot[ev.agentId] = Date.now() + 2500; });
  document.addEventListener("echo:tick", paint);
  load();
  setInterval(load, 60000);
})();

// /traders: the scout's database of Hyperliquid traders, sortable and searchable, each one a click from deploying.
(function () {
  const $ = (id) => document.getElementById(id);
  const esc = Echo.esc;
  const PAGE = 30;
  const S = { leaders: [], echoed: new Map(), sort: "score", dir: -1, style: null, q: "", limit: PAGE };

  const pct = (x, dp) => (x == null ? "—" : (x * 100).toFixed(dp == null ? (Math.abs(x) < 0.1 ? 1 : 0) : dp) + "%");
  const money = (n) => {
    if (n == null) return "—";
    const a = Math.abs(n), s = n < 0 ? "−" : "";
    return s + (a >= 1e6 ? "$" + (a / 1e6).toFixed(2) + "M" : a >= 1e3 ? "$" + (a / 1e3).toFixed(1) + "k" : "$" + a.toFixed(0));
  };
  const ago = (ms) => {
    if (!ms) return "—";
    const m = (Date.now() - ms) / 60000;
    return m < 60 ? Math.max(1, Math.round(m)) + "m ago" : m < 2880 ? Math.round(m / 60) + "h ago" : Math.round(m / 1440) + "d ago";
  };
  const copyable = (l) => (l.markets && l.markets.copyable != null ? l.markets.copyable : null);

  const SORTS = {
    score: (l) => l.score || 0,
    roi30d: (l) => l.roi30d ?? -1e9,
    pnl30d: (l) => l.pnl30d ?? -1e12,
    maxDrawdown30d: (l) => l.maxDrawdown30d ?? 1e9,
    accountValue: (l) => l.accountValue || 0,
    fills7d: (l) => (l.copyableOpens7d != null ? l.copyableOpens7d : l.fills7d || 0),
    lastFillMs: (l) => l.lastFillMs || 0,
    copyable: (l) => copyable(l) ?? -1,
    echo: (l) => (l.copied ? l.copied.pnl : -1e9),
  };

  async function load() {
    const [leaders, agents] = await Promise.all([Echo.api("/leaders").catch(() => null), Echo.api("/agents").catch(() => [])]);
    if (!leaders) {
      $("rows").innerHTML = `<tr><td colspan="12" class="l muted">Can't reach the scout right now. Try again in a minute.</td></tr>`;
      return;
    }
    S.leaders = leaders;
    S.echoed = new Map();
    (agents || []).filter((a) => a.status !== "Retired").forEach((a) =>
      (a.leaders || []).forEach((x) => S.echoed.set(x.toLowerCase(), (S.echoed.get(x.toLowerCase()) || 0) + 1)));
    stats();
    render();
  }

  function stats() {
    const L = S.leaders;
    $("sN").textContent = L.length;
    const rois = L.map((l) => l.roi30d).filter((x) => x != null).sort((a, b) => a - b);
    const med = rois.length ? rois[Math.floor(rois.length / 2)] : null;
    $("sRoi").textContent = med == null ? "—" : (med >= 0 ? "+" : "") + pct(med);
    const best = rois.length ? rois[rois.length - 1] : null;
    $("sRoiS").textContent = best != null ? "best: +" + pct(best) : "across the list";
    $("sAum").textContent = money(L.reduce((s, l) => s + (l.accountValue || 0), 0));
    $("sEchoed").textContent = S.echoed.size;
    const inList = L.filter((l) => S.echoed.has(l.address.toLowerCase())).length;
    $("sEchoedS").textContent = `${inList} of them in this list`;
  }

  function rows() {
    const q = S.q.trim().toLowerCase();
    let L = S.leaders.slice();
    if (S.style) L = Echo.rankLeaders(L, S.style);
    if (q) L = L.filter((l) => l.address.toLowerCase().includes(q) || (l.name || "").toLowerCase().includes(q)
      || ((l.markets && l.markets.top) || []).some((c) => c.toLowerCase().includes(q)));
    if ($("fCopyable").checked) L = L.filter((l) => (copyable(l) ?? 0) >= 0.5);
    if ($("fActive").checked) L = L.filter((l) => l.lastFillMs && Date.now() - l.lastFillMs < 864e5);
    if ($("fEchoed").checked) L = L.filter((l) => S.echoed.has(l.address.toLowerCase()));
    if (!S.style) {
      const k = SORTS[S.sort];
      L.sort((a, b) => (k(a) - k(b)) * S.dir);
    }
    return L;
  }

  function row(l, i) {
    const addr = l.address.toLowerCase();
    const n = S.echoed.get(addr);
    const flags = [
      n ? `<span class="flag ok" title="Agents echoing this trader right now">ECHOED ×${n}</span>` : "",
      l.slipping ? `<span class="flag warn" title="${esc((l.reasons || []).join(", ") || "recent results slipping")}">SLIPPING</span>` : "",
      l.inactive ? `<span class="flag warn">QUIET</span>` : "",
    ].join(" ");
    const c = copyable(l);
    const cp = l.copied;
    const fills = (l.fills7d || 0) >= 2000 ? "2000+" : String(l.fills7d || 0);
    return `<tr>
      <td class="l rank">${i + 1}</td>
      <td class="l"><div class="who">
        <span><a href="https://app.hyperliquid.xyz/explorer/address/${esc(addr)}" target="_blank" rel="noopener" title="${esc(addr)}">${esc(Echo.short(addr))}</a>${l.name ? ` <span class="nm">${esc(l.name)}</span>` : ""} ${flags}</span>
        ${Echo.marketTags(l, true)}
      </div></td>
      <td><span class="scorebar">${l.score != null ? Math.round(l.score) : "—"}<i><b style="width:${Math.max(0, Math.min(100, l.score || 0))}%"></b></i></span></td>
      <td class="${(l.roi30d || 0) >= 0 ? "pos" : "neg"}">${l.roi30d == null ? "—" : (l.roi30d >= 0 ? "+" : "") + pct(l.roi30d)}</td>
      <td class="${(l.pnl30d || 0) >= 0 ? "pos" : "neg"}">${l.pnl30d == null ? "—" : (l.pnl30d >= 0 ? "+" : "") + money(l.pnl30d)}</td>
      <td>${pct(l.maxDrawdown30d, 1)}</td>
      <td>${money(l.accountValue)}</td>
      <td>${l.copyableOpens7d != null ? l.copyableOpens7d : "—"}<span class="sub">${fills} fills · ${Math.min(l.activeDays7d || 0, 7)}/7 days</span></td>
      <td>${ago(l.lastFillMs)}</td>
      <td class="${c != null && c < 0.5 ? "neg" : ""}">${c == null ? "—" : pct(c, 0)}</td>
      <td>${cp && cp.trades ? `<span class="${cp.pnl >= 0 ? "pos" : "neg"}">${cp.pnl >= 0 ? "+" : "−"}$${Math.abs(cp.pnl).toFixed(2)}</span><span class="sub">${Math.round(cp.trades)} trade${Math.round(cp.trades) === 1 ? "" : "s"} · ${Math.round((cp.winRate || 0) * 100)}% wins</span>` : `<span class="muted">—</span>`}</td>
      <td><a class="echo-btn" href="/deploy?leader=${esc(addr)}" title="Deploy an agent that echoes this trader">Echo →</a></td>
    </tr>`;
  }

  function render() {
    const L = rows();
    const shown = L.slice(0, S.limit);
    $("rows").innerHTML = shown.length
      ? shown.map(row).join("")
      : `<tr><td colspan="12" class="l muted">No traders match. Clear the search or filters.</td></tr>`;
    $("count").textContent = `${L.length} of ${S.leaders.length} traders`;
    $("more").hidden = L.length <= S.limit;
    $("more").textContent = `Show more (${L.length - S.limit} more)`;
    document.querySelectorAll("th[data-sort]").forEach((th) => {
      const on = !S.style && th.dataset.sort === S.sort;
      th.setAttribute("aria-sort", on ? (S.dir < 0 ? "descending" : "ascending") : "none");
    });
  }

  function renderStyles() {
    $("styles").innerHTML = Echo.LEADER_STYLES.filter((x) => x.id !== "best").map((x) =>
      `<button type="button" class="aldr-style" role="radio" aria-checked="${S.style === x.id}" data-style="${x.id}" title="${esc(x.hint)}">${esc(x.label)}</button>`).join("");
    $("styles").querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
      S.style = S.style === b.dataset.style ? null : b.dataset.style; // click again to clear
      S.limit = PAGE;
      renderStyles();
      render();
    }));
  }

  document.querySelectorAll("th[data-sort]").forEach((th) => th.addEventListener("click", () => {
    const k = th.dataset.sort;
    if (!S.style && S.sort === k) S.dir = -S.dir;
    else { S.sort = k; S.dir = k === "maxDrawdown30d" ? 1 : -1; } // smallest drawdown first
    S.style = null;
    renderStyles();
    render();
  }));
  let qt = 0;
  $("q").addEventListener("input", () => { clearTimeout(qt); qt = setTimeout(() => { S.q = $("q").value; S.limit = PAGE; render(); }, 120); });
  ["fCopyable", "fActive", "fEchoed"].forEach((id) => $(id).addEventListener("change", () => { S.limit = PAGE; render(); }));
  $("more").addEventListener("click", () => { S.limit += PAGE; render(); });

  renderStyles();
  load();
  setInterval(load, 120000);
})();

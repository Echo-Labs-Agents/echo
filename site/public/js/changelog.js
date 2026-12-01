// Docs: a live list of commits to the public repo, read from GitHub's API in the browser.
// Checks every minute while the tab is open (slower if GitHub's hourly limit for this visitor runs low).
(function () {
  const REPO = "Echo-Labs-Agents/echo";
  const API = `https://api.github.com/repos/${REPO}/commits`;
  const PAGE = 30;
  const list = document.getElementById("clList"), status = document.getElementById("clStatus"), more = document.getElementById("clMore");
  if (!list) return;
  const S = { commits: [], seen: new Set(), etag: "", page: 1, checked: 0, every: 60_000, timer: 0, error: "" };
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function ago(ms) {
    const s = (Date.now() - ms) / 1000;
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }

  function item(c, fresh) {
    const when = Date.parse(c.commit.committer.date || c.commit.author.date);
    const [title, ...rest] = String(c.commit.message || "").split("\n");
    const body = rest.join("\n").trim();
    return `<li${fresh ? ' class="new"' : ""} data-sha="${esc(c.sha)}">
      <span class="cl-when" data-t="${when}" title="${esc(new Date(when).toLocaleString())}">${ago(when)}</span>
      <a class="cl-sha" href="${esc(c.html_url)}" target="_blank" rel="noopener">${esc(c.sha.slice(0, 7))}</a>
      <div class="cl-msg">${esc(title)}${body ? `<details><summary>more</summary><pre>${esc(body)}</pre></details>` : ""}</div>
    </li>`;
  }

  function render(freshShas) {
    list.innerHTML = S.commits.length
      ? S.commits.map((c) => item(c, freshShas.has(c.sha))).join("")
      : `<li><span class="cl-empty">${esc(S.error || "Loading commits…")}</span></li>`;
  }

  function showStatus() {
    if (S.error && !S.commits.length) { status.textContent = S.error; return; }
    const secs = S.checked ? Math.round((Date.now() - S.checked) / 1000) : null;
    status.textContent = (S.error ? S.error + " · " : "") + (secs == null ? "checking GitHub…" : `checked ${secs < 5 ? "just now" : secs + "s ago"}`);
  }

  async function poll() {
    clearTimeout(S.timer);
    if (document.hidden) return;
    try {
      const r = await fetch(`${API}?per_page=${PAGE}`, { headers: S.etag ? { "If-None-Match": S.etag } : {}, cache: "no-store" });
      const left = Number(r.headers.get("x-ratelimit-remaining"));
      S.every = Number.isFinite(left) && left < 10 ? 300_000 : 60_000;   // GitHub allows 60 calls an hour per visitor
      if (r.status === 304) {
        S.error = "";
      } else if (r.ok) {
        S.etag = r.headers.get("etag") || "";
        const latest = await r.json();
        const fresh = new Set(S.seen.size ? latest.filter((c) => !S.seen.has(c.sha)).map((c) => c.sha) : []);
        latest.forEach((c) => S.seen.add(c.sha));
        const older = S.commits.filter((c) => !latest.some((x) => x.sha === c.sha));
        S.commits = [...latest, ...older];
        S.error = "";
        render(fresh);
        more.hidden = latest.length < PAGE;
      } else if (r.status === 403 || r.status === 429) {
        S.error = "GitHub's hourly limit reached, trying again in a few minutes";
        S.every = 300_000;
      } else {
        S.error = "GitHub didn't answer (" + r.status + ")";
      }
    } catch (_) {
      S.error = "Can't reach GitHub right now";
    }
    S.checked = Date.now();
    if (!S.commits.length) render(new Set());
    showStatus();
    S.timer = setTimeout(poll, S.every);
  }

  more.addEventListener("click", async () => {
    more.disabled = true;
    try {
      const r = await fetch(`${API}?per_page=${PAGE}&page=${S.page + 1}`, { cache: "no-store" });
      if (r.ok) {
        const older = await r.json();
        S.page += 1;
        older.forEach((c) => { if (!S.seen.has(c.sha)) { S.seen.add(c.sha); S.commits.push(c); } });
        render(new Set());
        more.hidden = older.length < PAGE;
      }
    } catch (_) {}
    more.disabled = false;
  });

  // keep the "ago" times and the status line fresh between checks
  setInterval(() => {
    list.querySelectorAll(".cl-when").forEach((el) => { el.textContent = ago(Number(el.dataset.t)); });
    showStatus();
  }, 15_000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - S.checked > 30_000) poll(); });
  render(new Set());
  poll();
})();

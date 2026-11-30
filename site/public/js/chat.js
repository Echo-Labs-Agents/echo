// Chat with your agent, in its trading terminal (/agent/<id>).
//   The holder signs one message per day to open a chat session; the keeper keeps the history and the
//   notes the agent saves. The agent researches with tools and web search, and can PROPOSE changes.
//   A proposal is a card here: nothing happens until the holder confirms it and signs it in their wallet,
//   and then it goes through the same signed keeper endpoints (and on-chain call) the control room uses.
(function () {
  const $ = (id) => document.getElementById(id);
  const pane = $("chatPane");
  if (!pane) return;
  const id = Number((location.pathname.match(/\/agent\/(\d+)/) || [])[1] || new URLSearchParams(location.search).get("id"));
  const KEEPER = () => (Echo.cfg.keeperUrl || "").replace(/\/$/, "");
  const esc = (s) => Echo.esc(String(s ?? ""));
  const S = { agent: null, session: null, messages: [], notes: [], usage: null, job: null, steps: [], busy: false, err: "",
    tab: "chat", notesOpen: false, clearArm: 0, draft: "", starting: false, enabled: true, missing: false };

  // ------------------------------------------------------------ tabs: Chat | Control room
  function tab(name) {
    S.tab = name === "ctl" ? "ctl" : "chat";
    document.querySelectorAll("#leftTabs button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.left === S.tab)));
    $("chatPane").hidden = S.tab !== "chat";
    $("ctlPane").hidden = S.tab !== "ctl";
    try { localStorage.setItem("echo-left-tab", S.tab); } catch (_) {}
    if (S.tab === "chat") scrollDown();
  }
  document.querySelectorAll("#leftTabs button").forEach((b) => b.addEventListener("click", () => tab(b.dataset.left)));

  // ------------------------------------------------------------ keeper calls
  async function post(path, body) {
    const r = await fetch(KEEPER() + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (r.status === 404) { S.missing = true; throw new Error("Chat needs the latest keeper. It's coming with the next keeper deploy."); }
    const j = await r.json().catch(() => ({}));
    if (!r.ok || j.error) {
      const e = new Error(j.error || "The keeper didn't accept that");
      if (/session expired|sign in to chat again|new holder/.test(e.message)) { dropSession(); }
      throw e;
    }
    return j;
  }
  const who = () => (window.EchoWallet && EchoWallet.account ? EchoWallet.account.toLowerCase() : "");
  const isHolder = () => !!(S.agent && who() && S.agent.deployer === who());
  const sessKey = () => `echo-chat-session-${id}-${who()}`;
  function loadSession() {
    try {
      const s = JSON.parse(localStorage.getItem(sessKey()) || "null");
      return s && s.expires > Date.now() + 60_000 ? s : null;
    } catch (_) { return null; }
  }
  function dropSession() {
    S.session = null;
    try { localStorage.removeItem(sessKey()); } catch (_) {}
  }
  const auth = () => ({ agentId: id, session: S.session.signature });

  async function startSession() {
    S.starting = true; S.err = ""; render();
    try {
      const expires = Date.now() + 24 * 3600 * 1000;
      const text = `Echo Labs: chat with agent #${id} from this browser until ${expires}\n\n` +
        "Chatting can't move money or change the agent: every change it suggests asks you to sign separately.";
      const signature = await EchoWallet.signText(text);
      const j = await post("/agents/chat/session", { agentId: id, expires, signature });
      S.session = { expires, signature };
      try { localStorage.setItem(sessKey(), JSON.stringify(S.session)); } catch (_) {}
      take(j);
    } catch (e) {
      S.err = rejected(e) ? "" : (e && e.message) || "Couldn't start the chat.";
    } finally {
      S.starting = false; render(); focusInput();
    }
  }
  async function loadHistory() {
    try { take(await post("/agents/chat/history", auth())); }
    catch (e) { S.err = (e && e.message) || ""; }
    render();
  }
  function take(j) {
    S.messages = j.messages || []; S.notes = j.notes || []; S.usage = j.usage || S.usage;
    if (j.enabled === false) S.enabled = false;
  }
  const rejected = (e) => e && (e.code === 4001 || /reject|denied|cancel/i.test(String(e.message || "")));

  // ------------------------------------------------------------ talking
  async function send(text) {
    text = String(text || "").trim();
    if (!text || S.busy || !S.session) return;
    S.busy = true; S.err = ""; S.steps = []; S.draft = "";
    S.messages.push({ id: "local-" + Date.now(), role: "user", text, at: Date.now() });
    render(); scrollDown();
    try {
      const { jobId } = await post("/agents/chat/send", { ...auth(), text });
      const t0 = Date.now();
      for (;;) {
        await new Promise((r) => setTimeout(r, 1100));
        const p = await post("/agents/chat/poll", { ...auth(), jobId });
        if (p.steps && p.steps.length !== S.steps.length) { S.steps = p.steps; render(); scrollDown(); }
        if (p.status === "done") {
          S.messages.push(p.message); S.notes = p.notes || S.notes; S.usage = p.usage || S.usage;
          break;
        }
        if (p.status === "error") throw new Error(p.error);
        if (Date.now() - t0 > 4 * 60_000) throw new Error("That took too long. Try again.");
      }
    } catch (e) {
      S.err = (e && e.message) || "Couldn't send.";
    } finally {
      S.busy = false; S.steps = []; render(); scrollDown(); focusInput();
    }
  }

  // ------------------------------------------------------------ actions: confirm + sign, through the normal endpoints
  async function freshAgent() {
    const list = await Echo.api("/agents");
    const a = list.find((x) => x.id === id);
    if (!a) throw new Error("Couldn't load the agent right now.");
    S.agent = { ...a, deployer: (a.deployer || "").toLowerCase() };
    return S.agent;
  }
  const KEEP = ["paused", "slPct", "tpPct", "maxDrawdownPct", "takeProfitPct", "maxLeverage", "sizePct", "coinMode", "coins", "standIns", "dip"];
  async function signedSettings(patch) {
    const a = await freshAgent();
    const c = { ...(a.controls || {}), ...patch };
    const payload = JSON.stringify(Object.fromEntries(KEEP.map((k) => [k, c[k] ?? null])));
    const time = Date.now();
    const signature = await EchoWallet.signText(`Echo Labs: update agent #${id}\n\n${payload}\n\nTime: ${time}`);
    const r = await fetch(KEEPER() + "/agents/settings", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ agentId: id, payload, time, signature }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.ok) throw new Error(j.error || "The keeper rejected the change");
    return patch.paused === true ? "paused; closing its positions" : patch.paused === false ? "resumed" : "settings saved";
  }
  async function signedClose(params) {
    const payload = JSON.stringify(params.all ? { all: true } : { coins: params.coins });
    const time = Date.now();
    const signature = await EchoWallet.signText(`Echo Labs: close positions for agent #${id}\n\n${payload}\n\nTime: ${time}`);
    const r = await fetch(KEEPER() + "/agents/close", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ agentId: id, payload, time, signature }) });
    const j = await r.json().catch(() => ({}));
    if (r.status === 404) throw new Error("The keeper hasn't been updated with position closing yet.");
    if (!r.ok || !j.closed) throw new Error(j.error || "The keeper rejected the request");
    const done = j.closed.filter((x) => x.ok).map((x) => x.coin), stuck = j.closed.filter((x) => !x.ok).map((x) => x.coin);
    return [done.length ? `closed ${done.join(", ")}` : "", stuck.length ? `couldn't close ${stuck.join(", ")} yet (the keeper keeps trying)` : ""].filter(Boolean).join("; ");
  }
  async function signedLeaders(leaders) {
    if (!Echo.status) await Echo.loadStatus();
    const st = Echo.status;
    if (!st || !st.registry) throw new Error("Can't reach the keeper right now.");
    if (st.registryPaused) throw new Error("Changes are paused right now.");
    const hash = await EchoWallet.setLeaders({ registry: st.registry, chainId: st.chainId, id, leaders });
    Echo.toast("Sent. Waiting for Elysium to confirm…", "busy", "chat-act");
    const r = await EchoWallet.waitReceipt(hash);
    if (!r || r.status !== "0x1") throw new Error("The transaction failed on-chain.");
    return "leaders updated on-chain; the agent switches over within about a minute";
  }
  async function confirmAction(actId) {
    const m = S.messages.find((x) => (x.actions || []).some((y) => y.id === actId));
    const act = m && m.actions.find((y) => y.id === actId);
    if (!act || act.busy) return;
    act.busy = true; act.note = "Sign in your wallet…"; render();
    let detail;
    try {
      const p = act.params || {};
      if (act.kind === "close_positions") detail = await signedClose(p);
      else if (act.kind === "pause") detail = await signedSettings({ paused: true });
      else if (act.kind === "resume") detail = await signedSettings({ paused: false });
      else if (act.kind === "update_settings") detail = await signedSettings(p.settings || {});
      else if (act.kind === "set_leaders") detail = await signedLeaders(p.leaders || []);
      else throw new Error("Unknown action");
    } catch (e) {
      act.busy = false;
      if (rejected(e)) { act.note = "Not signed. Confirm again whenever you're ready."; render(); return; }
      act.note = ""; act.status = "failed";
      Echo.toast((e && e.message) || "That didn't go through.", "err", "chat-act");
      try { take(await post("/agents/chat/action", { ...auth(), actionId: actId, status: "failed", detail: (e && e.message) || "" })); } catch (_) {}
      render(); scrollDown();
      return;
    }
    act.busy = false;
    Echo.toast(detail.charAt(0).toUpperCase() + detail.slice(1) + ".", "ok", "chat-act");
    try { take(await post("/agents/chat/action", { ...auth(), actionId: actId, status: "done", detail })); } catch (_) { act.status = "done"; }
    render(); scrollDown();
    if (window.EchoApp) { setTimeout(() => { EchoApp.reloadAgents(); EchoApp.reloadBook && EchoApp.reloadBook(); }, 1200); }
  }
  async function declineAction(actId) {
    try { take(await post("/agents/chat/action", { ...auth(), actionId: actId, status: "declined" })); }
    catch (e) { Echo.toast((e && e.message) || "Couldn't update.", "err", "chat-act"); }
    render();
  }

  // ------------------------------------------------------------ rendering
  // Safe, small markdown: escape everything, then bold, code, links (http/https only), lists, headings.
  function md(src) {
    const inline = (t) => esc(t)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
      .replace(/(^|[^*\w])\*([^*\n]+?)\*(?![*\w])/g, "$1<i>$2</i>")
      .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, a, u) => `<a href="${u}" target="_blank" rel="noopener">${a}</a>`)
      .replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, (_, p, u) => `${p}<a href="${u}" target="_blank" rel="noopener">${u.replace(/^https?:\/\//, "").slice(0, 48)}</a>`);
    const out = [];
    let list = null;
    const flush = () => { if (list) { out.push(`<${list.t}>${list.items.map((i) => `<li>${inline(i)}</li>`).join("")}</${list.t}>`); list = null; } };
    String(src || "").split("\n").forEach((line) => {
      const ul = line.match(/^\s*[-*•]\s+(.*)/), ol = line.match(/^\s*\d+[.)]\s+(.*)/), h = line.match(/^#{1,4}\s+(.*)/);
      if (ul || ol) {
        const t = ul ? "ul" : "ol";
        if (!list || list.t !== t) { flush(); list = { t, items: [] }; }
        list.items.push((ul || ol)[1]);
      } else {
        flush();
        if (h) out.push(`<p class="ch-h">${inline(h[1])}</p>`);
        else if (line.trim()) out.push(`<p>${inline(line)}</p>`);
      }
    });
    flush();
    return out.join("");
  }
  const time = (ms) => new Date(ms).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  const KIND = { close_positions: "CLOSE", pause: "PAUSE", resume: "RESUME", update_settings: "SETTINGS", set_leaders: "LEADERS" };
  function actionCard(a) {
    const st = a.status;
    const chip = st === "done" ? `<span class="ch-st ok">done</span>` : st === "declined" ? `<span class="ch-st">declined</span>`
      : st === "failed" ? `<span class="ch-st bad">failed</span>` : `<span class="ch-st wait">needs your signature</span>`;
    const reason = a.params && a.params.reason ? `<div class="ch-why">${esc(a.params.reason)}</div>` : "";
    const btns = (st === "pending" || st === "failed")
      ? `<div class="ch-btns"><button type="button" class="btn" data-chat="confirm" data-act-id="${esc(a.id)}"${a.busy ? " disabled" : ""}>${a.busy ? "Waiting…" : st === "failed" ? "Try again" : a.kind === "set_leaders" ? "Confirm & send tx" : "Confirm & sign"}</button>`
        + (st === "pending" ? `<button type="button" class="btn ghost" data-chat="decline" data-act-id="${esc(a.id)}"${a.busy ? " disabled" : ""}>Not now</button>` : "") + `</div>`
      : "";
    return `<div class="ch-act k-${esc(a.kind)} s-${esc(st)}"><div class="ch-act-h"><b>${KIND[a.kind] || "ACTION"}</b>${chip}</div>
      <div class="ch-sum">${esc(a.summary)}</div>${reason}${a.note ? `<div class="ch-note">${esc(a.note)}</div>` : ""}${btns}</div>`;
  }
  function msgHtml(m) {
    if (m.role === "event") return `<div class="ch-ev"><span>${esc(m.text)}</span></div>`;
    if (m.role === "user") return `<div class="ch-m ch-u"><div class="ch-b">${md(m.text)}</div><span class="ch-t">${time(m.at)}</span></div>`;
    const steps = (m.steps || []).length ? `<details class="ch-steps"><summary>${m.steps.length} step${m.steps.length === 1 ? "" : "s"}</summary>${m.steps.map((s) => `<div>✓ ${esc(s)}</div>`).join("")}</details>` : "";
    const src = (m.sources || []).length ? `<div class="ch-src"><span>Sources</span>${m.sources.map((s) => `<a href="${esc(s.url)}" target="_blank" rel="noopener">${esc(s.title || s.url)}</a>`).join("")}</div>` : "";
    return `<div class="ch-m ch-a"><div class="ch-who">${esc(S.agent ? S.agent.name : "agent")} <span class="ch-t">${time(m.at)}</span></div>
      <div class="ch-b">${md(m.text)}</div>${(m.actions || []).map(actionCard).join("")}${src}${steps}</div>`;
  }
  const SUGGEST = ["How am I doing, and why?", "Analyze my leaders' trading styles", "What's moving macro this week?", "What is Elysium?", "Set a 5% stop loss on every position"];
  function render() {
    const name = S.agent ? S.agent.name : `agent #${id}`;
    $("chatUsage").textContent = S.session && S.usage ? `${S.usage.today}/${S.usage.limit} today` : "";
    if (S.missing && !S.session) {
      pane.innerHTML = `<div class="ch-gate"><p class="muted">Chat needs the latest keeper. It's coming with the next keeper deploy.</p></div>`;
      return;
    }
    if (!who()) {
      pane.innerHTML = `<div class="ch-gate"><pre class="ch-face" aria-hidden="true">${esc(Echo.avatar(id, false))}</pre>
        <p><b>Talk to ${esc(name)}.</b> Ask how it's doing, have it study its leaders or the macro picture, or tell it what to change.</p>
        <p class="muted">Only its holder can chat with it. Sign in with the wallet that holds it.</p>
        <button type="button" class="btn" data-chat="signin">Sign in</button></div>`;
      return;
    }
    if (!S.agent) { pane.innerHTML = `<div class="ch-gate"><p class="muted">Loading…</p></div>`; return; }
    if (!isHolder()) {
      pane.innerHTML = `<div class="ch-gate"><p><b>Only ${esc(name)}'s holder can chat with it.</b></p>
        <p class="muted">You're signed in as ${esc(Echo.short(who()))}. It's held by ${esc(Echo.short(S.agent.deployer))}.</p></div>`;
      return;
    }
    if (!S.session) {
      pane.innerHTML = `<div class="ch-gate"><pre class="ch-face" aria-hidden="true">${esc(Echo.avatar(id, false))}</pre>
        <p><b>Talk to ${esc(name)}.</b></p>
        <ul class="ch-can">
          <li>Remembers your chats and the preferences you give it</li>
          <li>Studies its leaders: style, history, performance</li>
          <li>Researches macro and markets on the web, with sources</li>
          <li>Answers questions about Echo Labs and Elysium</li>
          <li>Prepares changes (close positions, pause, stops, leverage, leaders) that only happen when you sign them</li>
        </ul>
        ${S.err ? `<p class="rose">${esc(S.err)}</p>` : ""}
        <button type="button" class="btn" data-chat="start"${S.starting ? " disabled" : ""}>${S.starting ? "Sign in your wallet…" : "Start chatting"}</button>
        <p class="muted ch-fine">One signature, good for 24 hours in this browser. It can't move money or change anything.</p></div>`;
      return;
    }
    const empty = !S.messages.length;
    const notes = S.notesOpen ? `<div class="ch-notes">${S.notes.length ? S.notes.map((n) => `<div class="ch-n"><span>${esc(n.note)}</span><button type="button" aria-label="Forget this" data-chat="forget-note" data-note="${n.id}">×</button></div>`).join("")
      : `<p class="muted">Nothing saved yet. Tell it your goals or what to avoid, and it'll remember.</p>`}</div>` : "";
    pane.innerHTML = `
      <div class="ch-bar">
        <span class="muted">Remembers your chats</span>
        <span class="ch-tools">
          <button type="button" class="ch-link" data-chat="notes" aria-expanded="${S.notesOpen}">Memory (${S.notes.length})</button>
          ${S.messages.length || S.notes.length ? `<button type="button" class="ch-link${S.clearArm > Date.now() ? " rose" : ""}" data-chat="clear">${S.clearArm > Date.now() ? "Sure? Clear all" : "Clear"}</button>` : ""}
        </span>
      </div>
      ${notes}
      <div class="ch-log" id="chatLog" aria-live="polite">
        ${empty ? `<div class="ch-empty"><pre class="ch-face" aria-hidden="true">${esc(Echo.avatar(id, false))}</pre><p>Hi. I'm ${esc(name)}. Ask me anything about how I'm trading, my leaders, the markets or Elysium.</p>
          <div class="ch-sugs">${SUGGEST.map((s) => `<button type="button" data-chat="suggest">${esc(s)}</button>`).join("")}</div></div>` : S.messages.map(msgHtml).join("")}
        ${S.busy ? `<div class="ch-m ch-a ch-think"><div class="ch-who">${esc(name)}</div><div class="ch-dots"><i></i><i></i><i></i></div>
          ${S.steps.map((s) => `<div class="ch-step">✓ ${esc(s)}</div>`).join("")}</div>` : ""}
        ${S.err ? `<div class="ch-err rose">${esc(S.err)}</div>` : ""}
      </div>
      <form class="ch-form" id="chatForm">
        <textarea id="chatIn" rows="2" maxlength="2000" placeholder="${S.enabled ? `Message ${esc(name)}…` : "Chat isn't switched on yet"}"${S.enabled ? "" : " disabled"}>${esc(S.draft)}</textarea>
        <button type="submit" class="btn" ${S.busy || !S.enabled ? "disabled" : ""} aria-label="Send">${S.busy ? "…" : "Send"}</button>
      </form>`;
    const f = $("chatForm"), inp = $("chatIn");
    f.addEventListener("submit", (e) => { e.preventDefault(); send(inp.value); });
    inp.addEventListener("input", () => { S.draft = inp.value; });
    inp.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(inp.value); } });
  }
  function scrollDown() { const l = $("chatLog"); if (l) l.scrollTop = l.scrollHeight; }
  function focusInput() { const i = $("chatIn"); if (i && S.tab === "chat" && window.matchMedia("(pointer: fine)").matches) i.focus(); }

  pane.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-chat]");
    if (!b) return;
    const k = b.dataset.chat;
    if (k === "signin") { try { await EchoWallet.connect(); } catch (_) {} }
    else if (k === "start") startSession();
    else if (k === "suggest") send(b.textContent);
    else if (k === "confirm") confirmAction(b.dataset.actId);
    else if (k === "decline") declineAction(b.dataset.actId);
    else if (k === "notes") { S.notesOpen = !S.notesOpen; render(); }
    else if (k === "forget-note") { try { take(await post("/agents/chat/forget", { ...auth(), what: "note", id: Number(b.dataset.note) })); } catch (err) { Echo.toast(err.message, "err"); } render(); }
    else if (k === "clear") {
      if (S.clearArm > Date.now()) {
        S.clearArm = 0;
        try { take(await post("/agents/chat/forget", { ...auth(), what: "all" })); Echo.toast("Chat and memory cleared.", "ok"); } catch (err) { Echo.toast(err.message, "err"); }
      } else { S.clearArm = Date.now() + 4000; setTimeout(render, 4100); }
      render();
    }
  });

  // ------------------------------------------------------------ boot
  async function refresh() {
    try { await freshAgent(); } catch (_) {}
    const s = loadSession();
    if (s && isHolder()) {
      if (!S.session || S.session.signature !== s.signature) { S.session = s; await loadHistory(); return; }
    } else if (!isHolder()) {
      S.session = null; S.messages = []; S.notes = [];
    } else if (S.session && !s) {
      S.session = null;
    }
    render();
  }
  document.addEventListener("echo:wallet", refresh);
  setInterval(() => { if (!S.busy) freshAgent().then(() => { if (!S.session) render(); }).catch(() => {}); }, 60_000);
  let saved = "chat";
  try { saved = localStorage.getItem("echo-left-tab") || "chat"; } catch (_) {}
  tab(saved);
  refresh();
  window.EchoChat = { tab };
})();

// "Telegram alerts": the holder signs one message with their wallet, the keeper returns a one-time
// t.me link (15 minutes), and opening it links this wallet to their Telegram chat with the Echo Labs bot.
// The button only shows once the keeper has a bot configured.
(function () {
  const KEEPER = (Echo.cfg.keeperUrl || "").replace(/\/$/, "");
  const buttons = [...document.querySelectorAll("[data-tg-link]")];
  const panel = document.getElementById("tgPanel");
  if (!buttons.length || !KEEPER) return;

  function show(html) {
    if (!panel) return;
    panel.hidden = false;
    panel.innerHTML = html;
  }

  async function link(btn) {
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = "Check your wallet…";
    try {
      const address = String(await EchoWallet.connect()).toLowerCase();
      const time = Date.now();
      const signature = await EchoWallet.signText(`Echo Labs: link Telegram alerts to ${address}\nTime: ${time}`);
      const r = await fetch(KEEPER + "/tg/link-code", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ address, time, signature }),
      });
      const j = await r.json();
      if (!r.ok) throw new Error(j.error || "couldn't make a link");
      show(`<b>Almost done.</b> Open the Echo Labs bot in Telegram and tap <b>Start</b>: it links ${Echo.esc(Echo.short(address))}
        to your chat. The link works once, for 15 minutes.
        <a class="btn" href="${Echo.esc(j.url)}" target="_blank" rel="noopener">Open Telegram →</a>
        <span class="muted">You'll get your agents' trades, who they follow, moves by those traders, majors dumping and a daily report. Change any of it with /settings in the chat.</span>`);
      window.open(j.url, "_blank", "noopener");
    } catch (e) {
      const msg = (e && e.message) || String(e);
      if (!/reject|denied|cancel/i.test(msg)) show(`<span style="color:var(--rose)">${Echo.esc(msg)}</span>`);
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  }

  Echo.api("/tg").then((info) => {
    if (!info || !info.enabled) return;
    buttons.forEach((b) => {
      b.hidden = false;
      b.title = "Get alerts from @" + info.bot;
      b.addEventListener("click", () => link(b));
    });
  }).catch(() => {});
})();

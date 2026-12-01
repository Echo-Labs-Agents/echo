"""Telegram alerts for agent holders.

Linking: on the site, the holder's wallet signs link_message(address, time). POST /tg/link-code checks the
signature and returns a one-time deep link (t.me/<bot>?start=<code>, valid 15 minutes). Opening it binds that
Telegram chat to the wallet. A chat can link several wallets; /unlink removes them all.

What a linked chat gets (each kind can be switched off with /settings):
  following  who each of the holder's agents copies: on link, and whenever it changes (leader swap, stand-in)
  copies     every trade an agent of theirs makes, plus exits, pauses and daily stops
  moves      trades by the traders their agents copy (fills merged per trader + coin, small ones skipped)
  dumps      BTC / ETH / SOL down TELEGRAM_DUMP_PCT within TELEGRAM_DUMP_MINS (sent to every linked chat)
  daily      a 24-hour report at TELEGRAM_DAILY_HOUR_UTC

Telegram is reached with plain HTTPS (getUpdates long polling, no webhook). Outgoing messages go through one
sender thread that respects Telegram's limits (about one message a second per chat). The bot never moves
money and never changes an agent: it only reads.
"""

from __future__ import annotations

import html
import json
import logging
import queue
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from datetime import datetime, timezone

log = logging.getLogger("telegram")

LINK_TTL = 15 * 60
SIG_MAX_AGE_MS = 10 * 60 * 1000
KINDS = ("following", "copies", "moves", "dumps", "daily")
KIND_LABEL = {"following": "Who my agents follow", "copies": "My agents' trades", "moves": "Moves by traders I follow",
              "dumps": "Majors dumping", "daily": "Daily report"}
MAJORS = ("BTC", "ETH", "SOL")
DUMP_COOLDOWN = 3 * 3600
MOVE_QUIET, MOVE_MAX = 20.0, 120.0      # a trader's fills are merged until 20s of quiet (2 min at most)
COPY_QUIET, COPY_MAX = 6.0, 30.0        # an agent's fills: one order often fills in several pieces

SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_links (chat_id INTEGER NOT NULL, address TEXT NOT NULL, linked_at INTEGER NOT NULL,
  PRIMARY KEY (chat_id, address));
CREATE TABLE IF NOT EXISTS tg_codes (code TEXT PRIMARY KEY, address TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tg_settings (chat_id INTEGER PRIMARY KEY, following INTEGER DEFAULT 1, copies INTEGER DEFAULT 1,
  moves INTEGER DEFAULT 1, dumps INTEGER DEFAULT 1, daily INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS tg_state (key TEXT PRIMARY KEY, value TEXT);
"""


def _recover(text: str, signature: str) -> str:
    from eth_account import Account
    from eth_account.messages import encode_defunct
    return Account.recover_message(encode_defunct(text=text), signature=signature)


def link_message(address: str, t_ms: int) -> str:
    return f"Echo Labs: link Telegram alerts to {address.lower()}\nTime: {int(t_ms)}"


class TelegramAPI:
    """Bot API over HTTPS (stdlib). call() returns the 'result', or raises TelegramError."""

    def __init__(self, token: str, timeout: float = 40.0):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.timeout = timeout

    def call(self, method: str, **params):
        req = urllib.request.Request(self.base + method, data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                body = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read() or b"{}")
            except Exception:  # noqa: BLE001
                body = {}
            raise TelegramError(e.code, body.get("description", str(e)), (body.get("parameters") or {}).get("retry_after")) from None
        if not body.get("ok"):
            raise TelegramError(0, body.get("description", "not ok"), (body.get("parameters") or {}).get("retry_after"))
        return body.get("result")


class TelegramError(Exception):
    def __init__(self, code: int, description: str, retry_after=None):
        super().__init__(f"{code} {description}")
        self.code, self.description, self.retry_after = code, description, retry_after


def short(a: str) -> str:
    return f"{a[:6]}…{a[-4:]}" if a and len(a) > 12 else (a or "?")


def usd(n: float) -> str:
    a = abs(n)
    return f"${a / 1e6:.2f}M" if a >= 1e6 else f"${a / 1e3:.1f}K" if a >= 1e4 else f"${a:,.2f}"


def signed_usd(n: float) -> str:
    return ("+" if n >= 0 else "−") + usd(n)


def price(p: float) -> str:
    return f"{p:,.0f}" if p >= 1000 else f"{p:,.2f}" if p >= 1 else f"{p:.4g}"


class TelegramAlerts:
    def __init__(self, db, copier, hl, api, *, site_url: str = "https://echolabs.app", dump_pct: float = 3.0,
                 dump_mins: int = 60, daily_hour: int = 14, move_min_usd: float = 1000.0, burned_24h=None,
                 now=time.time, recover=None):
        self.db, self.copier, self.hl, self.api = db, copier, hl, api
        self.site_url = site_url.rstrip("/")
        self.dump_pct, self.dump_mins, self.daily_hour = float(dump_pct), int(dump_mins), int(daily_hour) % 24
        self.move_min_usd = float(move_min_usd)
        self.burned_24h = burned_24h
        self.now = now
        self.recover = recover or _recover
        self.username: str | None = None
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                self.db.x(stmt)
        self._out: queue.Queue = queue.Queue()
        self._last_sent: dict[int, float] = {}
        self._lock = threading.Lock()
        self._moves: dict[tuple, dict] = {}
        self._copies: dict[tuple, dict] = {}
        self._prices: dict[str, deque] = {c: deque() for c in MAJORS}
        self._link_times: deque = deque()
        self._report_at: dict[int, float] = {}
        self.enabled = True

    # ------------------------------------------------------------ storage
    def _state(self, key: str) -> str | None:
        r = self.db.q("SELECT value FROM tg_state WHERE key=?", (key,))
        return r[0]["value"] if r else None

    def _set_state(self, key: str, value: str) -> None:
        self.db.x("INSERT INTO tg_state(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, value))

    def addresses(self, chat_id: int) -> list[str]:
        return [r["address"] for r in self.db.q("SELECT address FROM tg_links WHERE chat_id=? ORDER BY linked_at", (chat_id,))]

    def chats(self) -> list[int]:
        return [r["chat_id"] for r in self.db.q("SELECT DISTINCT chat_id FROM tg_links")]

    def chats_for(self, address: str) -> list[int]:
        return [r["chat_id"] for r in self.db.q("SELECT chat_id FROM tg_links WHERE address=?", (address.lower(),))]

    def settings(self, chat_id: int) -> dict:
        r = self.db.q("SELECT * FROM tg_settings WHERE chat_id=?", (chat_id,))
        return {k: bool(r[0][k]) if r else True for k in KINDS}

    def set_setting(self, chat_id: int, kind: str, on: bool) -> None:
        if kind not in KINDS:
            raise ValueError("unknown alert")
        self.db.x("INSERT OR IGNORE INTO tg_settings(chat_id) VALUES(?)", (chat_id,))
        self.db.x(f"UPDATE tg_settings SET {kind}=? WHERE chat_id=?", (1 if on else 0, chat_id))

    def unlink(self, chat_id: int) -> None:
        self.db.x("DELETE FROM tg_links WHERE chat_id=?", (chat_id,))

    # ------------------------------------------------------------ who's who
    def agents_of(self, address: str) -> list:
        a = address.lower()
        return sorted((x for x in self.copier.agents.values()
                       if x.deployer.lower() == a and x.status in ("Live", "Stopped")), key=lambda x: x.id)

    def holder_chats(self, agent_id: int, kind: str) -> list[int]:
        a = self.copier.agents.get(agent_id)
        if not a:
            return []
        return [c for c in self.chats_for(a.deployer) if self.settings(c)[kind]]

    def copying(self, a) -> list[str]:
        try:
            return list(self.copier.leaders_for(a))
        except Exception:  # noqa: BLE001
            return list(a.leaders)

    @staticmethod
    def label(a) -> str:
        return f"#{a.id} {html.escape(a.name or '')}".strip()

    # ------------------------------------------------------------ linking (site + bot)
    def public(self) -> dict:
        return {"enabled": bool(self.username), "bot": self.username}

    def link_code(self, body: dict) -> dict:
        """POST /tg/link-code {address, time, signature}: a one-time deep link for this wallet."""
        if not self.username:
            raise ValueError("Telegram alerts aren't set up yet")
        now = self.now()
        while self._link_times and now - self._link_times[0] > 60:
            self._link_times.popleft()
        if len(self._link_times) >= 60:
            raise ValueError("busy: try again in a minute")
        address, t_ms, sig = str(body["address"]).lower(), int(body["time"]), str(body["signature"])
        if not (address.startswith("0x") and len(address) == 42):
            raise ValueError("bad address")
        if abs(now * 1000 - t_ms) > SIG_MAX_AGE_MS:
            raise ValueError("signature expired: try again")
        signer = self.recover(link_message(address, t_ms), sig)
        if signer.lower() != address:
            raise ValueError("the signature isn't from this wallet")
        self._link_times.append(now)
        self.db.x("DELETE FROM tg_codes WHERE expires < ?", (int(now),))
        code = secrets.token_urlsafe(18).replace("-", "a").replace("_", "b")[:24]
        self.db.x("INSERT INTO tg_codes(code, address, expires) VALUES(?,?,?)", (code, address, int(now + LINK_TTL)))
        return {"url": f"https://t.me/{self.username}?start={code}", "expiresMs": int((now + LINK_TTL) * 1000)}

    def bind(self, chat_id: int, code: str) -> str | None:
        """Use a link code: returns the wallet it linked, or None if the code is unknown or expired."""
        r = self.db.q("SELECT address, expires FROM tg_codes WHERE code=?", (code,))
        self.db.x("DELETE FROM tg_codes WHERE code=?", (code,))   # single use, whatever happens next
        if not r or r[0]["expires"] < self.now():
            return None
        address = r[0]["address"]
        self.db.x("INSERT OR IGNORE INTO tg_links(chat_id, address, linked_at) VALUES(?,?,?)",
                  (chat_id, address, int(self.now())))
        self.db.x("INSERT OR IGNORE INTO tg_settings(chat_id) VALUES(?)", (chat_id,))
        return address

    # ------------------------------------------------------------ sending
    def send(self, chat_id: int, text: str, buttons: list | None = None, edit: int | None = None) -> None:
        self._out.put((chat_id, text, buttons, edit))

    def _deliver(self, chat_id: int, text: str, buttons, edit) -> None:
        params = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
        if buttons is not None:
            params["reply_markup"] = {"inline_keyboard": buttons}
        if edit:
            self.api.call("editMessageText", message_id=edit, **params)
        else:
            self.api.call("sendMessage", **params)

    def sender_loop(self) -> None:
        while True:
            chat_id, text, buttons, edit = self._out.get()
            wait = 1.05 - (time.time() - self._last_sent.get(chat_id, 0))
            if wait > 0:
                time.sleep(wait)
            for attempt in range(3):
                try:
                    self._deliver(chat_id, text, buttons, edit)
                    break
                except TelegramError as e:
                    if e.retry_after:
                        time.sleep(min(60, float(e.retry_after)) + 0.5)
                        continue
                    if e.code == 403:            # the user blocked the bot: stop writing to them
                        log.info("chat %s blocked the bot: unlinking", chat_id)
                        self.unlink(chat_id)
                    elif "message is not modified" not in e.description:
                        log.warning("telegram send to %s: %s", chat_id, e)
                    break
                except Exception as e:  # noqa: BLE001 - network: try again shortly
                    log.warning("telegram send to %s: %s", chat_id, e)
                    time.sleep(2 * (attempt + 1))
            self._last_sent[chat_id] = time.time()
            time.sleep(0.04)  # stays well under Telegram's ~30 messages a second overall

    # ------------------------------------------------------------ bot commands
    def poll_loop(self) -> None:
        offset = int(self._state("offset") or 0)
        delay = 1.0
        while True:
            try:
                updates = self.api.call("getUpdates", offset=offset, timeout=25,
                                        allowed_updates=["message", "callback_query"])
                delay = 1.0
            except TelegramError as e:
                if e.code == 401:
                    log.error("telegram token rejected: alerts off")
                    self.enabled = False
                    return
                log.warning("telegram getUpdates: %s", e)
                time.sleep(delay)
                delay = min(60, delay * 2)
                continue
            except Exception as e:  # noqa: BLE001
                log.warning("telegram getUpdates: %s", e)
                time.sleep(delay)
                delay = min(60, delay * 2)
                continue
            for u in updates or []:
                offset = max(offset, int(u["update_id"]) + 1)
                try:
                    self.handle_update(u)
                except Exception:  # noqa: BLE001
                    log.exception("telegram update %s", u.get("update_id"))
            if updates:
                self._set_state("offset", str(offset))

    def handle_update(self, u: dict) -> None:
        if "callback_query" in u:
            return self._on_button(u["callback_query"])
        m = u.get("message") or {}
        chat = (m.get("chat") or {})
        if chat.get("type") != "private":
            return   # alerts are personal: only in a direct chat with the bot
        chat_id, text = int(chat["id"]), (m.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        if cmd == "/start":
            return self._cmd_start(chat_id, arg.strip())
        if cmd == "/agents":
            return self.send(chat_id, self.agents_text(chat_id))
        if cmd == "/report":
            last = self._report_at.get(chat_id, 0)
            if self.now() - last < 300:
                return self.send(chat_id, "A report was sent a moment ago. Try again in a few minutes.")
            self._report_at[chat_id] = self.now()
            return self.send(chat_id, self.report_text(chat_id))
        if cmd == "/settings":
            return self.send(chat_id, "Choose which alerts you get:", self.settings_buttons(chat_id))
        if cmd == "/unlink":
            self.unlink(chat_id)
            return self.send(chat_id, "Unlinked. You won't get any more alerts here. Link again from "
                                      f"{self.site_url}/agents any time.")
        return self.send(chat_id, self.help_text(chat_id))

    def help_text(self, chat_id: int) -> str:
        linked = self.addresses(chat_id)
        head = (f"Linked to {', '.join(short(a) for a in linked)}." if linked else
                f"Not linked yet. Open {self.site_url}/agents, sign in and tap <b>Telegram alerts</b>.")
        return (f"<b>Echo Labs alerts</b>\n{head}\n\n"
                "/agents: your agents and who they follow\n/report: the 24h report now\n"
                "/settings: choose your alerts\n/unlink: stop all alerts here")

    def _cmd_start(self, chat_id: int, code: str) -> None:
        if not code:
            return self.send(chat_id, self.help_text(chat_id))
        address = self.bind(chat_id, code)
        if not address:
            return self.send(chat_id, f"That link has expired or was already used. Make a new one at {self.site_url}/agents.")
        n = len(self.agents_of(address))
        self.send(chat_id, f"✅ Linked to <b>{short(address)}</b>. "
                           + (f"You'll get alerts for your {n} agent{'s' if n != 1 else ''}." if n else
                              "You don't hold any agents yet: you'll still get market alerts, and agent alerts start "
                              "when you deploy or buy one.")
                           + "\nChange what you get with /settings.")
        if n:
            self.send(chat_id, self.agents_text(chat_id))

    def settings_buttons(self, chat_id: int) -> list:
        s = self.settings(chat_id)
        return [[{"text": f"{'✅' if s[k] else '⬜'} {KIND_LABEL[k]}", "callback_data": f"t:{k}"}] for k in KINDS]

    def _on_button(self, q: dict) -> None:
        chat_id = int(((q.get("message") or {}).get("chat") or {}).get("id", 0))
        data = q.get("data") or ""
        try:
            self.api.call("answerCallbackQuery", callback_query_id=q["id"])
        except Exception:  # noqa: BLE001
            pass
        if not chat_id or not data.startswith("t:") or data[2:] not in KINDS:
            return
        kind = data[2:]
        self.set_setting(chat_id, kind, not self.settings(chat_id)[kind])
        self.send(chat_id, "Choose which alerts you get:", self.settings_buttons(chat_id),
                  edit=(q.get("message") or {}).get("message_id"))

    # ------------------------------------------------------------ texts
    def agents_text(self, chat_id: int) -> str:
        lines = []
        for addr in self.addresses(chat_id):
            mine = self.agents_of(addr)
            if not mine:
                lines.append(f"{short(addr)}: no agents yet")
                continue
            for a in mine:
                eq = self.copier.equity.get(a.id)
                lines.append(f"<b>{self.label(a)}</b> · {a.status}" + (f" · {usd(eq)}" if eq is not None else ""))
                lines.append(self.following_line(a))
        return "\n".join(lines) or f"No wallet linked. Link one at {self.site_url}/agents."

    def following_line(self, a) -> str:
        eff = self.copying(a)
        named = {l.lower() for l in a.leaders}
        parts = []
        for l in eff:
            parts.append(short(l) + ("" if l.lower() in named else " (stand-in)"))
        return "   follows " + (", ".join(parts) if parts else "nobody right now")

    # ------------------------------------------------------------ events from the keeper
    def on_feed(self, ev: dict) -> None:
        """Feed listener (runs in the broadcaster's thread): buffer or queue, never block."""
        kind, agent_id = ev.get("type"), ev.get("agentId")
        if agent_id is None:
            return
        if kind == "fill":
            key = (agent_id, ev.get("coin"), ev.get("side"))
            with self._lock:
                b = self._copies.get(key)
                now = self.now()
                if b:
                    b["usd"] += float(ev.get("notional") or 0)
                    b["pnl"] += float(ev.get("closedPnl") or 0)
                    b["px"] = ev.get("px") or b["px"]
                    b["last"] = now
                else:
                    self._copies[key] = {"agent": agent_id, "coin": ev.get("coin"), "side": ev.get("side"),
                                         "usd": float(ev.get("notional") or 0), "pnl": float(ev.get("closedPnl") or 0),
                                         "px": ev.get("px"), "leader": ev.get("leader"), "lag": ev.get("lagMs"),
                                         "reason": ev.get("reason"), "first": now, "last": now}
            return
        a = self.copier.agents.get(agent_id)
        name = self.label(a) if a else f"#{agent_id}"
        if kind in ("leaders", "standin"):
            if not a:
                return
            if kind == "standin":
                text = (f"🔁 <b>{name}</b> now copies {short(ev.get('standin', ''))} in place of "
                        f"{short(ev.get('leader', ''))}, who is slipping or benched.\n" + self.following_line(a))
            else:
                text = f"🔁 <b>{name}</b> has new traders.\n" + self.following_line(a)
            for c in self.holder_chats(agent_id, "following"):
                self.send(c, text)
            return
        text = None
        if kind == "exit":
            text = f"⚪ <b>{name}</b> closed {html.escape(str(ev.get('coin', '')))}: {html.escape(str(ev.get('reason', '')))}"
        elif kind == "stop":
            text = (f"⛔ <b>{name}</b> hit its daily stop: positions closed, and it's paused until it's re-checked "
                    f"next UTC day.")
        elif kind == "stop_pending":
            text = f"⛔ <b>{name}</b> hit its daily stop. Closing its positions is being retried."
        elif kind == "paused":
            text = f"⏸ <b>{name}</b> paused: {html.escape(str(ev.get('reason', '')))}"
        elif kind == "resumed":
            text = f"▶️ <b>{name}</b> is trading again."
        if text:
            for c in self.holder_chats(agent_id, "copies"):
                self.send(c, text)

    def on_leader_fills(self, leader: str, fills: list) -> None:
        """Copier hook (websocket thread): buffer a followed trader's fills, merged per coin + direction."""
        leader = leader.lower()
        if not self.copier.by_leader.get(leader):
            return
        now = self.now()
        with self._lock:
            for f in fills:
                coin = str(f.get("coin", ""))
                if coin.startswith("@") or ":" in coin or "/" in coin:
                    continue   # spot / HIP-3: agents don't copy these
                d = str(f.get("dir", ""))
                key = (leader, coin, d)
                n = float(f["px"]) * float(f["sz"])
                start = float(f.get("startPosition") or 0)
                signed = float(f["sz"]) * (1 if f.get("side") == "B" else -1)
                b = self._moves.get(key)
                if b:
                    b["usd"] += n
                    b["n"] += 1
                    b["end"] = start + signed
                    b["px"] = float(f["px"])
                    b["last"] = now
                else:
                    self._moves[key] = {"leader": leader, "coin": coin, "dir": d, "usd": n, "n": 1, "start": start,
                                        "end": start + signed, "px": float(f["px"]), "first": now, "last": now}

    # ------------------------------------------------------------ periodic work
    def tick(self) -> None:
        now = self.now()
        self._flush_copies(now)
        self._flush_moves(now)
        self._check_dumps(now)
        self._maybe_daily(now)

    def tick_loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("telegram tick")
            time.sleep(5)

    def _ready(self, buf: dict, now: float, quiet: float, most: float) -> list[dict]:
        with self._lock:
            done = [k for k, b in buf.items() if now - b["last"] >= quiet or now - b["first"] >= most]
            return [buf.pop(k) for k in done]

    def _flush_copies(self, now: float) -> None:
        for b in self._ready(self._copies, now, COPY_QUIET, COPY_MAX):
            if b["usd"] < 1:
                continue
            a = self.copier.agents.get(b["agent"])
            name = self.label(a) if a else f"#{b['agent']}"
            coin = html.escape(str(b["coin"]))
            if b["side"] == "CLOSE":
                text = f"⚪ <b>{name}</b> closed {coin} · {usd(b['usd'])}"
                if abs(b["pnl"]) >= 0.01:
                    text += f" · PnL {signed_usd(b['pnl'])}"
                if b.get("reason"):
                    text += f"\n   {html.escape(b['reason'])}"
            else:
                dot = "🟢" if b["side"] == "LONG" else "🔴"
                text = f"{dot} <b>{name}</b> copied {b['side']} {coin} · {usd(b['usd'])}"
                if b.get("px"):
                    text += f" at {price(float(b['px']))}"
                if b.get("reason"):
                    text += f"\n   {html.escape(b['reason'])}"
                elif b.get("leader"):
                    text += f"\n   after {short(b['leader'])}" + (f", {b['lag'] / 1000:.1f}s later" if b.get("lag") else "")
            for c in self.holder_chats(b["agent"], "copies"):
                self.send(c, text)

    def _flush_moves(self, now: float) -> None:
        for b in self._ready(self._moves, now, MOVE_QUIET, MOVE_MAX):
            if b["usd"] < self.move_min_usd:
                continue
            d = b["dir"]
            if d.startswith("Open"):
                side = "LONG" if "Long" in d else "SHORT"
                verb = "opened" if abs(b["start"]) < 1e-12 else "added to"
                text = f"{'🟢' if side == 'LONG' else '🔴'} {short(b['leader'])} {verb} {side} {b['coin']}"
            elif d.startswith("Close"):
                side = "LONG" if "Long" in d else "SHORT"
                verb = "closed" if abs(b["end"]) < 1e-12 else "trimmed"
                text = f"⚪ {short(b['leader'])} {verb} their {side} {b['coin']}"
            elif ">" in d:
                text = f"🔄 {short(b['leader'])} flipped {html.escape(d)} on {b['coin']}"
            else:
                text = f"• {short(b['leader'])} traded {b['coin']}"
            text += f" · {usd(b['usd'])} at {price(b['px'])}" + (f" ({b['n']} fills)" if b["n"] > 1 else "")
            agents = [self.copier.agents.get(i) for i in self.copier.by_leader.get(b["leader"], ())]
            by_chat: dict[int, list] = defaultdict(list)
            for a in agents:
                if a:
                    for c in self.holder_chats(a.id, "moves"):
                        by_chat[c].append(a)
            for c, mine in by_chat.items():
                self.send(c, text + "\n   copied by " + ", ".join(self.label(a) for a in mine))

    def _check_dumps(self, now: float) -> None:
        last = float(self._state("dump_check") or 0)
        if now - last < 60:
            return
        self._set_state("dump_check", str(now))
        try:
            mids = self.hl.mids()
        except Exception as e:  # noqa: BLE001
            log.warning("telegram mids: %s", e)
            return
        window = self.dump_mins * 60
        hits = []
        for c in MAJORS:
            px = mids.get(c)
            if not px:
                continue
            dq = self._prices[c]
            dq.append((now, float(px)))
            while dq and now - dq[0][0] > window:
                dq.popleft()
            top = max(p for _, p in dq)
            drop = (float(px) / top - 1) * 100
            if drop <= -self.dump_pct and now - float(self._state(f"dump:{c}") or 0) > DUMP_COOLDOWN:
                hits.append((c, drop, top, float(px)))
        if not hits:
            return
        for c, *_ in hits:
            self._set_state(f"dump:{c}", str(now))
        mins = self.dump_mins
        span = f"{mins // 60} hour{'s' if mins >= 120 else ''}" if mins % 60 == 0 else f"{mins} minutes"
        rows = "\n".join(f"{c} {d:.1f}% ({price(t)} → {price(p)})".replace("-", "−") for c, d, t, p in hits)
        text = (f"⚠️ <b>Majors dumping</b> in the last {span}:\n{rows}\n\n"
                "Your agents keep following their traders; stops, take profits and the daily stop still apply. "
                "/agents to check on them.")
        for chat in self.chats():
            if self.settings(chat)["dumps"]:
                self.send(chat, text)

    def _maybe_daily(self, now: float) -> None:
        dt = datetime.fromtimestamp(now, timezone.utc)
        if dt.hour < self.daily_hour:
            return
        day = dt.strftime("%Y-%m-%d")
        if self._state("daily") == day:
            return
        self._set_state("daily", day)
        cache: dict[int, str] = {}
        for chat in self.chats():
            if self.settings(chat)["daily"]:
                self.send(chat, self.report_text(chat, cache))

    # ------------------------------------------------------------ the 24h report
    def _agent_report(self, a) -> str:
        since = int((self.now() - 86400) * 1000)
        lines = [f"<b>{self.label(a)}</b> · {a.status}"]
        try:
            book = self.hl.book(a.vault)
            mids = self.hl.mids()
            pnl = self.hl.day_pnl(a.vault)
            line = f"   equity {usd(book.account_value)}"
            if pnl:
                line += f" · 24h trading PnL {signed_usd(pnl[0])}"
            lines.append(line)
            fills = [f for f in (self.hl.info.post("/info", {"type": "userFillsByTime", "user": a.vault,
                                                               "startTime": since, "aggregateByTime": True}) or [])
                     if not str(f.get("coin", "")).startswith("@")]
            vol = sum(float(f["px"]) * float(f["sz"]) for f in fills)
            lines.append(f"   {len(fills)} trade{'s' if len(fills) != 1 else ''} in 24h" + (f" · {usd(vol)} volume" if fills else ""))
            if book.positions:
                pos = []
                for coin, sz in sorted(book.positions.items()):
                    m, e = mids.get(coin), book.entries.get(coin)
                    move = f" {((m / e - 1) * 100 * (1 if sz > 0 else -1)):+.1f}%" if m and e else ""
                    pos.append(f"{coin} {'long' if sz > 0 else 'short'} {usd(abs(sz) * (m or 0))}{move}")
                lines.append("   open: " + ", ".join(pos))
            else:
                lines.append("   no open positions")
        except Exception as e:  # noqa: BLE001
            log.warning("report for agent %s: %s", a.id, e)
            lines.append("   (couldn't read its account just now)")
        lines.append(self.following_line(a))
        return "\n".join(lines)

    def report_text(self, chat_id: int, cache: dict | None = None) -> str:
        cache = {} if cache is None else cache
        day = datetime.fromtimestamp(self.now(), timezone.utc).strftime("%b %d")
        parts = [f"📊 <b>Your Echo Labs day</b> · {day}"]
        agents = [a for addr in self.addresses(chat_id) for a in self.agents_of(addr)]
        if not agents:
            parts.append("You don't hold any agents yet. Deploy one at " + self.site_url + "/deploy")
        for a in agents:
            if a.id not in cache:
                cache[a.id] = self._agent_report(a)
            parts.append(cache[a.id])
        if self.burned_24h:
            try:
                b = self.burned_24h()
                if b:
                    parts.append(f"🔥 {b:,.0f} $ECHO bought back and burned in the last 24h")
            except Exception:  # noqa: BLE001
                pass
        parts.append(f"{self.site_url}/agents")
        return "\n\n".join(parts)

    # ------------------------------------------------------------ start
    def start(self) -> bool:
        try:
            me = self.api.call("getMe")
            self.username = me.get("username")
            self.api.call("setMyCommands", commands=[
                {"command": "agents", "description": "Your agents and who they follow"},
                {"command": "report", "description": "Your 24h report now"},
                {"command": "settings", "description": "Choose your alerts"},
                {"command": "unlink", "description": "Stop all alerts here"},
            ])
        except Exception as e:  # noqa: BLE001
            log.error("telegram bot unavailable: %s", e)
            self.enabled = False
            return False
        for target, name in ((self.poll_loop, "tg-poll"), (self.sender_loop, "tg-send"), (self.tick_loop, "tg-tick")):
            threading.Thread(target=target, name=name, daemon=True).start()
        log.info("telegram alerts on as @%s", self.username)
        return True

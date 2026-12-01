"""AI paper traders: six agents with $10,000 of paper money each, making their own perps calls.

Each agent has a personality (Macro, Sentiment, Contrarian, Momentum, Carry, Catalyst). Every AI_LAB_EVERY_MIN
minutes (staggered so they don't all think at once) it gets a snapshot of Hyperliquid's main perps (price,
1h / 4h / 24h moves, funding, open interest, volume), its own book and recent calls, and can search the web for
crypto and macro news. It answers with a market read and up to four actions: long, short, close or adjust.

The lab enforces the rules, not the model:
  - coins: Hyperliquid's main perps in UNIVERSE only
  - size: leverage on the agent's equity, at most MAX_LEV per position and GROSS_LEV across all of them
  - every long / short needs a stop on the losing side, between 0.3% and 25% from the price; targets optional
  - at most MAX_POSITIONS open; a coin can't be reopened for COOLDOWN after a stop
  - fills at the live mid plus slippage that grows with size, the 0.045% taker fee, hourly funding at the live rate
  - stops and targets are checked every 5 seconds; an agent below 5% of its start is retired

Everything is simulated: the lab only reads prices, it has no way to place an order. GET /paper/ai.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time

log = logging.getLogger("ailab")

START_USD = 10_000.0
FEE = 0.00045
SLIP_BASE, SLIP_PER_100K = 0.0002, 0.0005
MAX_LEV, GROSS_LEV, MAX_POSITIONS = 5.0, 10.0, 4
COOLDOWN = 3600
BUST = 0.05
UNIVERSE = ["BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "AVAX", "LINK", "BNB", "ENA", "AAVE"]
WEB_SEARCH = {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}

PERSONALITIES = [
    {"id": "macro", "name": "Mara", "style": "Macro",
     "brief": "You trade crypto off the wider economy: interest rates and central banks, the dollar, equities, bonds, "
              "oil, economic data releases and risk-on / risk-off moods. You mostly trade BTC and ETH and you're patient."},
    {"id": "sentiment", "name": "Senna", "style": "Sentiment",
     "brief": "You trade crypto market sentiment: news, social mood, ETF and exchange flows, fear and greed. You lean "
              "with the crowd while the mood is building and step aside when it turns."},
    {"id": "contrarian", "name": "Cass", "style": "Contrarian",
     "brief": "You fade extremes: very high or very negative funding, crowded open interest, euphoric or panicked "
              "headlines. You wait for stretched positioning before you act, and you size small."},
    {"id": "momentum", "name": "Mo", "style": "Momentum",
     "brief": "You follow trends: coins where the 1h, 4h and 24h moves agree. You ride strength, cut what stalls, "
              "and trail your stops behind the move."},
    {"id": "carry", "name": "Kai", "style": "Carry",
     "brief": "You trade funding: you prefer the side that gets paid funding, and pairs (long one coin, short another) "
              "that earn carry with little net direction. Low leverage, long holds."},
    {"id": "catalyst", "name": "Cato", "style": "Catalyst",
     "brief": "You trade events: macro data releases and Fed days, token unlocks, listings, upgrades and big "
              "announcements. You position around catalysts you can name, and you're flat when there's nothing on."},
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_agents (id TEXT PRIMARY KEY, name TEXT, style TEXT, started INTEGER, state TEXT);
CREATE TABLE IF NOT EXISTS ai_decisions (agent TEXT, ts INTEGER, view TEXT, actions TEXT, applied TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS ai_trades (agent TEXT, coin TEXT, side TEXT, opened INTEGER, closed INTEGER, entry REAL,
  exit REAL, size_usd REAL, pnl REAL, open_reason TEXT, close_reason TEXT);
CREATE TABLE IF NOT EXISTS ai_equity (agent TEXT, ts INTEGER, equity REAL);
"""


def slip(notional: float) -> float:
    return SLIP_BASE + SLIP_PER_100K * notional / 100_000


def parse_decision(text: str) -> dict:
    """The model's answer -> {"view", "actions"}: the last JSON object in the text."""
    m = re.findall(r"\{[\s\S]*\}", text or "")
    if not m:
        raise ValueError("no JSON in the answer")
    for chunk in reversed(m):
        start = chunk.find("{")
        while start != -1:
            try:
                d = json.loads(chunk[start:])
                if isinstance(d, dict) and "actions" in d:
                    return {"view": str(d.get("view", ""))[:600], "actions": list(d.get("actions") or [])[:4]}
            except json.JSONDecodeError:
                pass
            start = chunk.find("{", start + 1)
    raise ValueError("no decision object in the answer")


class AILab:
    def __init__(self, db, hl, llm, *, every_min: int = 60, web_search: bool = True, now=time.time, journal=None):
        """llm: chat.LLM (Anthropic Messages API) with .http(body) and .model. journal: the lab journal."""
        self.db, self.hl, self.llm = db, hl, llm
        self.journal = journal
        self.every = max(15, int(every_min)) * 60
        self.web_search = web_search
        self.now = now
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                self.db.x(stmt)
        self.lock = threading.Lock()
        self.agents: dict[str, dict] = {}
        self._snap: tuple[float, dict] | None = None
        self._last_funding_hour = None
        self._last_snapshot = 0.0
        self._load()

    # ------------------------------------------------------------ setup / state
    def _load(self) -> None:
        rows = {r["id"]: r for r in self.db.q("SELECT * FROM ai_agents")}
        for i, p in enumerate(PERSONALITIES):
            if p["id"] in rows:
                st = json.loads(rows[p["id"]]["state"])
            else:
                st = {"cash": START_USD, "positions": {}, "cooldown": {}, "funding": 0.0, "fees": 0.0, "busted": False,
                      "next_at": self.now() + 60 + i * (self.every / len(PERSONALITIES)), "notes": []}
                self.db.x("INSERT INTO ai_agents(id, name, style, started, state) VALUES(?,?,?,?,?)",
                          (p["id"], p["name"], p["style"], int(self.now()), json.dumps(st)))
                self.db.x("INSERT INTO ai_equity(agent, ts, equity) VALUES(?,?,?)", (p["id"], int(self.now()), START_USD))
            self.agents[p["id"]] = {**p, **st}

    def _save(self, a: dict) -> None:
        keys = ("cash", "positions", "cooldown", "funding", "fees", "busted", "next_at", "notes")
        self.db.x("UPDATE ai_agents SET state=? WHERE id=?", (json.dumps({k: a[k] for k in keys}), a["id"]))

    @staticmethod
    def equity(a: dict, mids: dict) -> float:
        return a["cash"] + sum(p["size"] * (mids.get(c, p["entry"]) - p["entry"]) for c, p in a["positions"].items())

    # ------------------------------------------------------------ market snapshot (shared, cached 5 min)
    def snapshot(self) -> dict:
        if self._snap and self.now() - self._snap[0] < 300:
            return self._snap[1]
        meta, ctxs = self.hl.info.meta_and_asset_ctxs()
        by = {u["name"]: c for u, c in zip(meta["universe"], ctxs)}
        out = {}
        for coin in UNIVERSE:
            c = by.get(coin)
            if not c:
                continue
            mid = float(c.get("midPx") or c.get("markPx") or 0)
            prev = float(c.get("prevDayPx") or 0)
            row = {"price": mid, "chg24h%": round((mid / prev - 1) * 100, 2) if prev else None,
                   "funding1h%": round(float(c.get("funding") or 0) * 100, 4),
                   "openInterestUsd": round(float(c.get("openInterest") or 0) * mid),
                   "volume24hUsd": round(float(c.get("dayNtlVlm") or 0))}
            try:
                end = int(self.now() * 1000)
                cs = self.hl.info.candles_snapshot(coin, "1h", end - 6 * 3600_000, end)
                closes = [float(k["c"]) for k in cs]
                if len(closes) >= 2:
                    row["chg1h%"] = round((mid / closes[-2] - 1) * 100, 2)
                if len(closes) >= 5:
                    row["chg4h%"] = round((mid / closes[-5] - 1) * 100, 2)
            except Exception:  # noqa: BLE001
                pass
            out[coin] = row
        self._snap = (self.now(), out)
        return out

    # ------------------------------------------------------------ deciding
    def _prompt(self, a: dict, snap: dict, mids: dict) -> tuple[str, str]:
        eq = self.equity(a, mids)
        system = f"""You are {a['name']}, an AI perps trader in the Echo Labs trading lab. Style: {a['style']}.
{a['brief']}

You trade Hyperliquid perps with $10,000 of paper money (simulated, but with real prices, fees, slippage and funding).
Look at the market data you're given, and use web_search for current crypto and macro news when it helps your style.
Then decide. Staying flat or holding is fine: only act with a clear reason.

Rules (the lab rejects anything else):
- Coins: {", ".join(UNIVERSE)}.
- size = leverage on your equity for that position (notional / equity), up to {MAX_LEV:g}; all positions together up to {GROSS_LEV:g}.
- Every long or short needs a stop price on the losing side, 0.3% to 25% from the current price. A target price is optional.
- At most {MAX_POSITIONS} positions. After a stop-out a coin is locked for an hour.
- Actions: long, short (open or add), close, adjust (change stop / target, or size of an open position).

Answer with one JSON object and nothing after it:
{{"view": "your read of crypto and macro sentiment right now, 1-2 sentences",
  "actions": [{{"action": "long|short|close|adjust", "coin": "ETH", "size": 2, "stop": 3010, "target": 3300,
               "reason": "one line: why, in plain words"}}]}}
Use "actions": [] to do nothing."""
        book = {c: {"side": "long" if p["size"] > 0 else "short", "sizeUsd": round(abs(p["size"]) * mids.get(c, p["entry"])),
                    "entry": p["entry"], "stop": p.get("stop"), "target": p.get("target"),
                    "pnlUsd": round(p["size"] * (mids.get(c, p["entry"]) - p["entry"]), 2), "why": p.get("reason")}
                for c, p in a["positions"].items()}
        user = json.dumps({"timeUtc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(self.now())),
                           "equityUsd": round(eq, 2), "positions": book,
                           "lockedCoins": [c for c, t in a["cooldown"].items() if t > self.now()],
                           "yourLastCalls": a["notes"][-3:], "market": snap})
        return system, user

    def decide(self, a: dict) -> dict:
        mids = self.hl.mids()
        snap = self.snapshot()
        system, user = self._prompt(a, snap, mids)
        body = {"model": self.llm.model, "max_tokens": 1500, "system": system,
                "messages": [{"role": "user", "content": user}]}
        if self.web_search:
            body["tools"] = [WEB_SEARCH]
        try:
            r = self.llm.http(body)
        except RuntimeError as e:
            if not self.web_search or "web_search" not in str(e):
                raise
            log.warning("ai lab: web search unavailable, deciding without it (%s)", e)
            self.web_search = False
            body.pop("tools", None)
            r = self.llm.http(body)
        content = list(r.get("content", []))
        for _ in range(3):   # a long web search can pause the turn: let it finish
            if r.get("stop_reason") != "pause_turn":
                break
            body["messages"] = [body["messages"][0], {"role": "assistant", "content": r.get("content", [])}]
            r = self.llm.http(body)
            content += r.get("content", [])
        text = "".join(b.get("text", "") for b in content if b.get("type") == "text")
        d = parse_decision(text)
        with self.lock:
            applied = self.apply(a, d["actions"], self.hl.mids())
            a["notes"] = (a["notes"] + [{"t": int(self.now()), "view": d["view"],
                                         "did": [x["summary"] for x in applied if x["ok"]]}])[-6:]
            self._save(a)
        self.db.x("INSERT INTO ai_decisions(agent, ts, view, actions, applied, error) VALUES(?,?,?,?,?,?)",
                  (a["id"], int(self.now()), d["view"], json.dumps(d["actions"]), json.dumps(applied), None))
        return {"view": d["view"], "applied": applied}

    def decide_loop(self) -> None:
        while True:
            due = sorted((a for a in self.agents.values() if not a["busted"] and a["next_at"] <= self.now()),
                         key=lambda a: a["next_at"])
            for a in due:
                a["next_at"] = self.now() + self.every
                try:
                    self.decide(a)
                except Exception as e:  # noqa: BLE001
                    log.warning("ai lab %s: %s", a["id"], e)
                    self.db.x("INSERT INTO ai_decisions(agent, ts, view, actions, applied, error) VALUES(?,?,?,?,?,?)",
                              (a["id"], int(self.now()), None, None, None, str(e)[:300]))
                with self.lock:
                    self._save(a)
            time.sleep(20)

    # ------------------------------------------------------------ rules + simulated fills
    def apply(self, a: dict, actions: list, mids: dict) -> list[dict]:
        out = []
        for act in actions[:4]:
            try:
                out.append({"ok": True, "summary": self._apply_one(a, act, mids), "action": act})
            except ValueError as e:
                out.append({"ok": False, "summary": str(e), "action": act})
        return out

    def _apply_one(self, a: dict, act: dict, mids: dict) -> str:
        kind = str(act.get("action", "")).lower()
        coin = str(act.get("coin", "")).upper()
        reason = str(act.get("reason", ""))[:300]
        if coin not in UNIVERSE or not mids.get(coin):
            raise ValueError(f"{coin or '?'}: not a coin the lab trades")
        mid = float(mids[coin])
        pos = a["positions"].get(coin)
        eq = self.equity(a, mids)
        if kind == "close":
            if not pos:
                raise ValueError(f"{coin}: nothing to close")
            self._fill(a, coin, -pos["size"], mid, reason or "closed")
            return f"closed {coin}"
        if kind == "adjust":
            if not pos:
                raise ValueError(f"{coin}: nothing to adjust")
            long = pos["size"] > 0
            if act.get("stop") is not None:
                pos["stop"] = self._check_stop(long, float(act["stop"]), mid)
            if act.get("target") is not None:
                pos["target"] = self._check_target(long, float(act["target"]), mid)
            if act.get("size") is not None:
                want = self._check_size(a, coin, float(act["size"]), eq, mids) * (1 if long else -1)
                delta = want - pos["size"]
                if abs(delta) * mid >= 10:
                    self._fill(a, coin, delta, mid, reason or "resized")
            return f"adjusted {coin}"
        if kind not in ("long", "short"):
            raise ValueError(f"{kind or '?'}: unknown action")
        long = kind == "long"
        if a["cooldown"].get(coin, 0) > self.now():
            raise ValueError(f"{coin}: locked after a stop-out")
        if pos and (pos["size"] > 0) != long:
            raise ValueError(f"{coin}: close the {'short' if long else 'long'} first")
        if not pos and len(a["positions"]) >= MAX_POSITIONS:
            raise ValueError(f"{coin}: already at {MAX_POSITIONS} positions")
        stop = self._check_stop(long, float(act.get("stop") or 0), mid)
        target = self._check_target(long, float(act["target"]), mid) if act.get("target") else None
        lev = self._check_size(a, coin, float(act.get("size") or 1), eq, mids)
        size = lev * (1 if long else -1)
        delta = size - (pos["size"] if pos else 0)
        if delta * (1 if long else -1) <= 0 or abs(delta) * mid < 10:
            raise ValueError(f"{coin}: already that size")
        self._fill(a, coin, delta, mid, reason)
        p = a["positions"][coin]
        p["stop"], p["target"] = stop, target
        if self.journal:
            self.journal.annotate("ai", a["id"], coin, {
                "stop_dist_pct": round(abs(stop / mid - 1) * 100, 3),
                **({"target_dist_pct": round(abs(target / mid - 1) * 100, 3)} if target else {})})
        if reason:
            p["reason"] = reason
        return f"{kind} {coin} {abs(size) * mid / eq:.1f}x"

    @staticmethod
    def _check_stop(long: bool, stop: float, mid: float) -> float:
        if not stop:
            raise ValueError("a stop is required")
        dist = (mid - stop) / mid if long else (stop - mid) / mid
        if not 0.003 <= dist <= 0.25:
            raise ValueError(f"stop {stop:g} must be 0.3%-25% {'below' if long else 'above'} {mid:g}")
        return stop

    @staticmethod
    def _check_target(long: bool, target: float, mid: float) -> float:
        if (long and target <= mid) or (not long and target >= mid):
            raise ValueError(f"target {target:g} is on the wrong side of {mid:g}")
        return target

    def _check_size(self, a: dict, coin: str, lev: float, eq: float, mids: dict) -> float:
        """Leverage -> signed-free coin size, capped per position and across the book."""
        lev = max(0.1, min(MAX_LEV, lev))
        others = sum(abs(p["size"]) * mids.get(c, p["entry"]) for c, p in a["positions"].items() if c != coin)
        room = max(0.0, GROSS_LEV * eq - others)
        notional = min(lev * eq, room)
        if notional < 10:
            raise ValueError(f"{coin}: no room left under the {GROSS_LEV:g}x total")
        return notional / mids[coin]

    def _fill(self, a: dict, coin: str, delta: float, mid: float, reason: str) -> None:
        notional = abs(delta) * mid
        px = mid * (1 + slip(notional)) if delta > 0 else mid * (1 - slip(notional))
        fee = notional * FEE
        a["cash"] -= fee
        a["fees"] += fee
        p = a["positions"].get(coin)
        now_ms = int(self.now() * 1000)
        if not p:
            a["positions"][coin] = {"size": delta, "entry": px, "opened": now_ms, "pnl": -fee, "reason": reason,
                                    "stop": None, "target": None}
            if self.journal:
                try:
                    snap = (self._snap[1] if self._snap else {}).get(coin) or {}
                    eq = self.equity(a, {coin: mid}) or START_USD
                    self.journal.open("ai", a["id"], a["name"], coin, delta > 0, px, notional, notional / eq, "ai call",
                                      {"style": a["style"], "chg1h_pct": snap.get("chg1h%"), "chg4h_pct": snap.get("chg4h%"),
                                       "why": (reason or "")[:300]})
                except Exception as e:  # noqa: BLE001
                    log.warning("journal open: %s", e)
            return
        if (p["size"] > 0) == (delta > 0):                     # adding
            new = p["size"] + delta
            p["entry"] = (p["size"] * p["entry"] + delta * px) / new
            p["size"] = new
            p["pnl"] -= fee
            return
        closing = min(abs(delta), abs(p["size"]))
        realized = closing * (px - p["entry"]) * (1 if p["size"] > 0 else -1)
        a["cash"] += realized
        p["pnl"] += realized - fee
        p["size"] += closing if p["size"] < 0 else -closing
        if abs(p["size"]) * mid < 1e-6:
            self.db.x("INSERT INTO ai_trades VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (a["id"], coin, "long" if delta < 0 else "short", p["opened"], now_ms, p["entry"], px,
                       round(closing * px, 2), p["pnl"], p.get("reason"), reason))
            a["positions"].pop(coin)
            if self.journal:
                self.journal.close("ai", a["id"], coin, px, p["pnl"], reason)

    # ------------------------------------------------------------ every 5 seconds
    def watch(self) -> None:
        mids = self.hl.mids()
        with self.lock:
            for a in self.agents.values():
                for coin, p in list(a["positions"].items()):
                    m = mids.get(coin)
                    if not m:
                        continue
                    if self.journal:
                        self.journal.mark("ai", a["id"], coin, m)
                    long = p["size"] > 0
                    if p.get("stop") and (m <= p["stop"] if long else m >= p["stop"]):
                        self._fill(a, coin, -p["size"], m, "stop hit")
                        a["cooldown"][coin] = self.now() + COOLDOWN
                    elif p.get("target") and (m >= p["target"] if long else m <= p["target"]):
                        self._fill(a, coin, -p["size"], m, "target hit")
                if not a["busted"] and self.equity(a, mids) < START_USD * BUST:
                    for coin, p in list(a["positions"].items()):
                        self._fill(a, coin, -p["size"], mids.get(coin, p["entry"]), "retired")
                    a["busted"] = True
                    log.info("ai lab %s retired below %d%% of its start", a["id"], int(BUST * 100))
            self._funding(mids)
            if self.now() - self._last_snapshot >= 900:
                self._last_snapshot = self.now()
                for a in self.agents.values():
                    self.db.x("INSERT INTO ai_equity(agent, ts, equity) VALUES(?,?,?)",
                              (a["id"], int(self.now()), round(self.equity(a, mids), 2)))
            for a in self.agents.values():
                self._save(a)

    def watch_loop(self) -> None:
        while True:
            try:
                self.watch()
            except Exception:  # noqa: BLE001
                log.exception("ai lab watch")
            time.sleep(5)

    def _funding(self, mids: dict) -> None:
        hour = int(self.now() // 3600)
        if self._last_funding_hour in (None, hour):
            self._last_funding_hour = hour
            return
        self._last_funding_hour = hour
        if not any(a["positions"] for a in self.agents.values()):
            return
        try:
            meta, ctxs = self.hl.info.meta_and_asset_ctxs()
            rates = {u["name"]: float(c.get("funding") or 0) for u, c in zip(meta["universe"], ctxs)}
        except Exception as e:  # noqa: BLE001
            log.warning("ai lab funding: %s", e)
            return
        for a in self.agents.values():
            for coin, p in a["positions"].items():
                pay = -p["size"] * mids.get(coin, p["entry"]) * rates.get(coin, 0.0)
                a["cash"] += pay
                a["funding"] += pay
                p["pnl"] += pay

    # ------------------------------------------------------------ results
    def public(self) -> dict:
        try:
            mids = self.hl.mids()
        except Exception:  # noqa: BLE001
            mids = {}
        started = min((r["started"] for r in self.db.q("SELECT started FROM ai_agents")), default=int(self.now()))
        agents = []
        for a in self.agents.values():
            eq = self.equity(a, mids)
            curve = [(r["ts"], r["equity"]) for r in self.db.q("SELECT ts, equity FROM ai_equity WHERE agent=? ORDER BY ts", (a["id"],))]
            curve.append((int(self.now()), round(eq, 2)))
            peak, dd = START_USD, 0.0
            for _, v in curve:
                peak = max(peak, v)
                dd = min(dd, v / peak - 1)
            trades = [dict(r) for r in self.db.q("SELECT * FROM ai_trades WHERE agent=? ORDER BY closed DESC", (a["id"],))]
            wins = sum(1 for t in trades if t["pnl"] > 0)
            last = self.db.q("SELECT ts, view, applied, error FROM ai_decisions WHERE agent=? AND view IS NOT NULL "
                             "ORDER BY ts DESC LIMIT 1", (a["id"],))
            step = max(1, len(curve) // 120)
            agents.append({
                "id": a["id"], "name": a["name"], "style": a["style"], "brief": a["brief"], "busted": a["busted"],
                "equity": round(eq, 2), "returnPct": round((eq / START_USD - 1) * 100, 2), "maxDrawdownPct": round(dd * 100, 2),
                "trades": len(trades), "winRate": round(wins / len(trades) * 100, 1) if trades else None,
                "fees": round(a["fees"], 2), "funding": round(a["funding"], 2),
                "positions": [{"coin": c, "side": "long" if p["size"] > 0 else "short",
                               "sizeUsd": round(abs(p["size"]) * mids.get(c, p["entry"]), 2), "entry": p["entry"],
                               "mark": mids.get(c), "stop": p.get("stop"), "target": p.get("target"),
                               "pnl": round(p["size"] * (mids.get(c, p["entry"]) - p["entry"]), 2), "reason": p.get("reason")}
                              for c, p in a["positions"].items()],
                "recent": [{"coin": t["coin"], "side": t["side"], "entry": t["entry"], "exit": t["exit"], "pnl": round(t["pnl"], 2),
                            "opened": t["opened"], "closed": t["closed"], "why": t["open_reason"], "exitWhy": t["close_reason"]}
                           for t in trades[:8]],
                "lastView": ({"time": last[0]["ts"] * 1000, "view": last[0]["view"],
                              "did": [x["summary"] for x in json.loads(last[0]["applied"] or "[]") if x.get("ok")]}
                             if last else None),
                "nextMs": int(a["next_at"] * 1000),
                "curve": curve[::step] + ([curve[-1]] if (len(curve) - 1) % step else []),
            })
        agents.sort(key=lambda x: -x["equity"])
        return {"startedMs": started * 1000, "startUsd": START_USD, "everyMin": self.every // 60, "agents": agents}

    def start(self) -> None:
        threading.Thread(target=self.watch_loop, name="ai-lab-watch", daemon=True).start()
        threading.Thread(target=self.decide_loop, name="ai-lab-decide", daemon=True).start()
        log.info("AI paper traders on: %d agents, a decision each every %d min", len(self.agents), self.every // 60)

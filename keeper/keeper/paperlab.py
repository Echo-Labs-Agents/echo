"""Paper-trading lab: simulated agents that copy real traders at live Hyperliquid prices.

It tests settings before they touch real money: each experiment runs several paper agents side by side,
identical except for the one setting being tested (take profit level, risk tier, ...). They follow the
same frozen set of traders and use the keeper's real copy rules:

  - sizing     sizing.target_positions: one sleeve per trader, the tier's caps
  - entries    only on a trader's fresh trade (gate_targets), never further from a stale entry than the tier allows
  - exits      trader trims / closes, the variant's stop loss / take profit (then benched until the
               trader goes flat or flips, like real agents), the tier's daily stop
  - costs      every fill at the live mid plus slippage that grows with size, a 0.045% taker fee,
               and hourly funding at Hyperliquid's live rate

Nothing here can trade: it only reads prices and trader books. Results are public at GET /paper and on the
Trading labs page.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .controls import adjust_targets, exit_hit
from .sizing import (Caps, catch_up_coins, catch_up_pct, floor_small, gate_targets, join_max_move_pct, plan_orders,
                     scale_targets, target_positions)

log = logging.getLogger("paperlab")

START_USD = 1000.0
FEE = 0.00045            # Hyperliquid taker fee (base tier)
SLIP_BASE = 0.0002       # 0.02% on every fill...
SLIP_PER_100K = 0.0005   # ...plus 0.05% per $100k of notional
FRESH_SECS = 60.0
REENTRY_SECS = 15 * 60   # as live agents: a benched coin can come back on the trader's next add after this
RECONCILE_SECS = 60.0
SNAPSHOT_SECS = 15 * 60

# risk tiers as the docs publish them: max leverage, max per position (bps of equity as margin), daily stop (bps)
TIERS = {"Conservative": Caps(2, 500, 300), "Balanced": Caps(5, 1000, 600), "Degen": Caps(10, 2000, 1200)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_experiments (id TEXT PRIMARY KEY, title TEXT, question TEXT, setting TEXT,
  leaders TEXT, started INTEGER, ended INTEGER);
CREATE TABLE IF NOT EXISTS paper_agents (id TEXT PRIMARY KEY, experiment TEXT, name TEXT, config TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS paper_fills (agent TEXT, ts INTEGER, coin TEXT, side TEXT, px REAL, size REAL,
  notional REAL, fee REAL, realized REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS paper_trades (agent TEXT, coin TEXT, side TEXT, opened INTEGER, closed INTEGER,
  entry REAL, exit REAL, pnl REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS paper_equity (agent TEXT, ts INTEGER, equity REAL);
"""


def default_experiments() -> list[dict]:
    return [
        {"id": "tp-levels", "title": "Where should agents take profit?",
         "question": "Pool agents close winners at +8%. Would +5% or +12%, or no take profit at all, do better on the same traders?",
         "setting": "take profit",
         "variants": [{"name": "TP +5%", "tier": "Balanced", "tp": 5.0}, {"name": "TP +8%", "tier": "Balanced", "tp": 8.0},
                      {"name": "TP +12%", "tier": "Balanced", "tp": 12.0}, {"name": "No TP", "tier": "Balanced", "tp": None}]},
        {"id": "risk-tiers", "title": "Conservative, Balanced or Degen?",
         "question": "The same traders, the same +8% take profit: how do the three risk tiers compare on return and drawdown?",
         "setting": "risk tier",
         "variants": [{"name": "Conservative", "tier": "Conservative", "tp": 8.0}, {"name": "Balanced", "tier": "Balanced", "tp": 8.0},
                      {"name": "Degen", "tier": "Degen", "tp": 8.0}]},
        {"id": "size-mult", "title": "Should agents copy bigger?",
         "question": "Agents copy each trader in proportion to the trader's account, so most copies are a few dollars. "
                     "What happens to return and drawdown at 3x or 5x the traders' exposure, inside the same Balanced caps?",
         "setting": "size multiplier",
         "variants": [{"name": "1x (today)", "tier": "Balanced", "tp": 8.0, "mult": 1.0},
                      {"name": "3x", "tier": "Balanced", "tp": 8.0, "mult": 3.0},
                      {"name": "5x", "tier": "Balanced", "tp": 8.0, "mult": 5.0}]},
        {"id": "join-window", "title": "How far past the trader's entry should agents join?",
         "question": "Most skipped signals were late joins: the trader added to a position whose price had already moved "
                     "past the agent's limit. Balanced agents now join within 12% of the trader's entry, up from 5.5%. "
                     "Does joining later still pay, and is 20% too far?",
         "setting": "join window",
         "variants": [{"name": "5.5% (before)", "tier": "Balanced", "tp": 8.0, "join": 5.5},
                      {"name": "12% (now)", "tier": "Balanced", "tp": 8.0, "join": 12.0},
                      {"name": "20%", "tier": "Balanced", "tp": 8.0, "join": 20.0}]},
        {"id": "catch-up", "title": "Should agents join positions their traders already hold?",
         "question": "Agents used to open only on a trader's fresh trade, so most sat flat while their traders held "
                     "positions for days. Now a flat agent also joins a position its trader already holds while the price "
                     "is within 6% of the trader's entry (Balanced). Does catching up pay, or is waiting for fresh trades better?",
         "setting": "catch-up entries",
         "variants": [{"name": "Fresh trades only (before)", "tier": "Balanced", "tp": 8.0, "catchup": False},
                      {"name": "Catch-up entries (now)", "tier": "Balanced", "tp": 8.0, "catchup": True}]},
    ]


@dataclass
class Paper:
    id: str
    experiment: str
    name: str
    leaders: list[str]
    caps: Caps
    tp: float | None = None
    sl: float | None = None
    mult: float = 1.0          # size multiplier on the traders' exposure (inside the tier's caps)
    join: float | None = None  # join window in % from the trader's entry (None = the tier's, as live agents)
    catchup: bool = True       # join positions traders already hold near their entry (as live agents)
    cash: float = START_USD
    positions: dict[str, list[float]] = field(default_factory=dict)   # coin -> [size, entry, opened_ms, pnl_so_far]
    bench: dict[str, int] = field(default_factory=dict)
    bench_at: dict[str, float] = field(default_factory=dict)
    day: str = ""
    day_start: float = START_USD
    paused_day: str = ""
    funding: float = 0.0
    fees: float = 0.0

    def equity(self, mids: dict[str, float]) -> float:
        return self.cash + sum(p[0] * (mids.get(c, p[1]) - p[1]) for c, p in self.positions.items())

    def state(self) -> dict:
        return {"cash": self.cash, "positions": self.positions, "bench": self.bench, "bench_at": self.bench_at, "day": self.day,
                "day_start": self.day_start, "paused_day": self.paused_day, "funding": self.funding, "fees": self.fees}


def slip(notional: float) -> float:
    return SLIP_BASE + SLIP_PER_100K * notional / 100_000


class PaperLab:
    def __init__(self, db, hl, leader_book, now=time.time, journal=None):
        """leader_book(address) -> Book: the copier's cached read of a trader's account. journal: lab journal
        (keeper.journal.Journal) that records every paper trade with what was known when it opened."""
        self.db, self.hl, self.leader_book, self.now = db, hl, leader_book, now
        self.journal = journal
        self._entry_ctx: dict | None = None
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                self.db.x(stmt)
        self.agents: dict[str, Paper] = {}
        self._fresh: dict[tuple[str, str], tuple[set, float, str]] = {}
        self._queue: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._last_reconcile = 0.0
        self._last_snapshot = 0.0
        self._last_funding_hour = None
        self._load()

    # ------------------------------------------------------------ setup
    def _load(self) -> None:
        exps = {r["id"]: r for r in self.db.q("SELECT * FROM paper_experiments WHERE ended IS NULL")}
        for r in self.db.q("SELECT * FROM paper_agents"):
            if r["experiment"] not in exps:
                continue
            cfg, st = json.loads(r["config"]), json.loads(r["state"] or "{}")
            p = Paper(r["id"], r["experiment"], r["name"], json.loads(exps[r["experiment"]]["leaders"]),
                      Caps(*cfg["caps"]), cfg.get("tp"), cfg.get("sl"), float(cfg.get("mult") or 1.0), cfg.get("join"),
                      bool(cfg.get("catchup", True)))
            for k, v in st.items():
                setattr(p, k, v)
            self.agents[p.id] = p

    def ensure(self, exp: dict, leaders: list[str]) -> bool:
        """Start an experiment if it isn't running yet (its traders are frozen at the start, for a fair test)."""
        if self.db.q("SELECT 1 FROM paper_experiments WHERE id=?", (exp["id"],)) or not leaders:
            return False
        leaders = [l.lower() for l in leaders]
        self.db.x("INSERT INTO paper_experiments(id, title, question, setting, leaders, started) VALUES(?,?,?,?,?,?)",
                  (exp["id"], exp["title"], exp["question"], exp.get("setting", ""), json.dumps(leaders), int(self.now())))
        for i, v in enumerate(exp["variants"]):
            caps = TIERS[v.get("tier", "Balanced")]
            p = Paper(f"{exp['id']}:{i}", exp["id"], v["name"], leaders, caps, v.get("tp"), v.get("sl"),
                      float(v.get("mult") or 1.0), v.get("join"), bool(v.get("catchup", True)))
            self.db.x("INSERT INTO paper_agents(id, experiment, name, config, state) VALUES(?,?,?,?,?)",
                      (p.id, exp["id"], v["name"], json.dumps({"caps": [caps.max_leverage, caps.max_position_bps,
                                                                       caps.daily_stop_bps], "tier": v.get("tier", "Balanced"),
                                                              "tp": p.tp, "sl": p.sl, "mult": p.mult, "join": p.join,
                                                              "catchup": p.catchup}), json.dumps(p.state())))
            self.db.x("INSERT INTO paper_equity(agent, ts, equity) VALUES(?,?,?)", (p.id, int(self.now()), START_USD))
            self.agents[p.id] = p
        log.info("paper experiment %s started with %d variants on %s", exp["id"], len(exp["variants"]), ", ".join(leaders))
        return True

    def leaders(self) -> set[str]:
        return {l for p in self.agents.values() for l in p.leaders}

    # ------------------------------------------------------------ signals (copier hook, websocket thread)
    def on_leader_fills(self, leader: str, fills: list) -> None:
        leader = leader.lower()
        with self._lock:
            for p in self.agents.values():
                if leader not in p.leaders:
                    continue
                for coin in {f["coin"] for f in fills}:
                    sides = {f["side"] for f in fills if f["coin"] == coin}
                    prev = self._fresh.get((p.id, coin))
                    keep = prev[0] if prev and self.now() - prev[1] < FRESH_SECS else set()
                    self._fresh[(p.id, coin)] = (keep | sides, self.now(), leader)
                    self._queue.add((p.id, coin))

    # ------------------------------------------------------------ the loop
    def step(self) -> None:
        now = self.now()
        mids = self.hl.mids()
        with self._lock:
            work, self._queue = self._queue, set()
        for pid, coin in work:
            p = self.agents.get(pid)
            if p:
                self._rebalance(p, mids, only=coin)
        if now - self._last_reconcile >= RECONCILE_SECS:
            self._last_reconcile = now
            for p in self.agents.values():
                self._rebalance(p, mids)
        for p in self.agents.values():
            self._exits(p, mids)
            self._daily(p, mids)
            if self.journal:
                for coin in p.positions:
                    self.journal.mark("paper", p.id, coin, mids.get(coin))
        self._funding(mids)
        if now - self._last_snapshot >= SNAPSHOT_SECS:
            self._last_snapshot = now
            for p in self.agents.values():
                self.db.x("INSERT INTO paper_equity(agent, ts, equity) VALUES(?,?,?)", (p.id, int(now), p.equity(mids)))
        for p in self.agents.values():
            self.db.x("UPDATE paper_agents SET state=? WHERE id=?", (json.dumps(p.state()), p.id))

    def loop(self) -> None:
        while True:
            try:
                self.step()
            except Exception:  # noqa: BLE001
                log.exception("paper lab step")
            time.sleep(5)

    # ------------------------------------------------------------ copying (same rules as real agents)
    def _rebalance(self, p: Paper, mids: dict, only: str | None = None) -> None:
        if p.paused_day == self._utc_day():
            return
        equity = p.equity(mids)
        if equity <= 0:
            return
        books = [self.leader_book(l) for l in p.leaders]
        cml = self.hl.coin_max_leverage()
        target = scale_targets(target_positions(equity, books, mids, p.caps, cml), p.mult, mids, p.caps, equity, cml)
        if only and only in p.bench:
            # same as live agents: a benched coin comes back on the trader's next same-side add, 15 min after the exit
            hit = self._fresh.get((p.id, only))
            if (hit and self.now() - hit[1] < FRESH_SECS and ("B" if p.bench[only] > 0 else "A") in hit[0]
                    and self.now() - p.bench_at.get(only, 0) >= REENTRY_SECS):
                p.bench.pop(only, None)
                p.bench_at.pop(only, None)
        target, release = adjust_targets(target, {}, p.bench)
        for c in release:
            p.bench.pop(c, None)
            p.bench_at.pop(c, None)
        current = {c: v[0] for c, v in p.positions.items()}
        target, _small = floor_small(current, target, mids, p.caps, equity)   # same $11 minimum as live agents
        sides: set = set()
        if only:
            target = {only: target[only]} if only in target else {}
            current = {only: current[only]} if only in current else {}
            hit = self._fresh.pop((p.id, only), None)
            if hit and self.now() - hit[1] < FRESH_SECS:
                sides = set(hit[0])
                self._entry_ctx = self._leader_ctx(hit, only, mids)
                if not current.get(only) and target.get(only) and self._late(hit[2], only, mids, p.caps, p.join):
                    sides = set()
        may_buy, may_sell = ({only} if only and "B" in sides else set()), ({only} if only and "A" in sides else set())
        caught = {}
        if not only and p.catchup:
            caught = catch_up_coins(current, target, mids, books, p.join / 2 if p.join else catch_up_pct(p.caps))
            for coin in caught:
                (may_buy if target[coin] > 0 else may_sell).add(coin)
        target = gate_targets(current, target, may_buy, may_sell)
        for plan in plan_orders(current, target, mids):
            why = "trader moved" if sides else "catch-up" if plan.coin in caught and not plan.closing else "rebalance"
            if not only:
                ctx = plan.coin in caught and not plan.closing
                self._entry_ctx = self._leader_ctx((None, self.now(), p.leaders[caught[plan.coin][0]]), plan.coin, mids) if ctx else None
            self._fill(p, plan.coin, plan.delta, mids[plan.coin], why)
        self._entry_ctx = None

    def _leader_ctx(self, hit, coin: str, mids: dict) -> dict:
        """What a live agent knows about the trader's move when it decides: who, their score, how far price is from
        their entry, how big the position is for them, and how long ago they traded."""
        leader, t = hit[2], hit[1]
        out = {"leader": leader, "lag_s": round(self.now() - t, 2)}
        try:
            b = self.leader_book(leader)
            entry, mid, size = b.entries.get(coin), mids.get(coin), b.positions.get(coin, 0)
            if entry and mid:
                out["entry_dist_pct"] = round(abs(mid / entry - 1) * 100, 3)
            if mid and b.account_value:
                out["leader_exposure"] = round(abs(size) * mid / b.account_value, 4)
            row = self.db.q("SELECT score FROM leaders WHERE address=?", (leader,))
            if row and row[0]["score"] is not None:
                out["leader_score"] = round(float(row[0]["score"]), 2)
        except Exception as e:  # noqa: BLE001
            log.warning("paper leader context: %s", e)
        return out

    def _late(self, leader: str, coin: str, mids: dict, caps: Caps, join: float | None = None) -> bool:
        entry = self.leader_book(leader).entries.get(coin)
        mid = mids.get(coin)
        return bool(entry and mid and abs(mid / entry - 1) * 100 > (join or join_max_move_pct(caps)))

    def _fill(self, p: Paper, coin: str, delta: float, mid: float, reason: str) -> None:
        notional = abs(delta) * mid
        px = mid * (1 + slip(notional)) if delta > 0 else mid * (1 - slip(notional))
        fee = notional * FEE
        p.cash -= fee
        p.fees += fee
        size, entry, opened, run = p.positions.get(coin, [0.0, 0.0, 0, 0.0])
        realized = 0.0
        if size == 0 or (size > 0) == (delta > 0):          # opening or adding
            if size == 0:
                opened, run = int(self.now() * 1000), 0.0
                self._journal_open(p, coin, delta > 0, px, notional, reason)
            new = size + delta
            entry = (size * entry + delta * px) / new
            size = new
            run -= fee
        else:                                               # trimming, closing or flipping
            closing = min(abs(delta), abs(size))
            realized = closing * (px - entry) * (1 if size > 0 else -1)
            p.cash += realized
            run += realized - fee
            rest = abs(delta) - closing
            size = size - closing if size > 0 else size + closing
            if abs(size) < 1e-12:
                size = 0.0
                self._trade_row(p, coin, delta < 0, opened, entry, px, run, reason)
                if self.journal:
                    self.journal.close("paper", p.id, coin, px, run, reason)
                if rest > 1e-12:                            # a flip: the remainder opens the other side
                    size, entry, opened, run = (rest if delta > 0 else -rest), px, int(self.now() * 1000), 0.0
                    self._journal_open(p, coin, delta > 0, px, rest * px, reason)
        if size:
            p.positions[coin] = [size, entry, opened, run]
        else:
            p.positions.pop(coin, None)
        self.db.x("INSERT INTO paper_fills VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (p.id, int(self.now() * 1000), coin, "B" if delta > 0 else "A", px, abs(delta), notional, fee, realized, reason))

    def _journal_open(self, p: Paper, coin: str, long: bool, px: float, notional: float, reason: str) -> None:
        if not self.journal:
            return
        try:
            eq = p.equity({coin: px}) or START_USD
            tier = next((k for k, v in TIERS.items() if v == p.caps), None)
            self.journal.open("paper", p.id, p.name, coin, long, px, notional, notional / eq if eq else None, reason,
                              {**(self._entry_ctx or {}), "tier": tier, "tp": p.tp, "mult": p.mult, "join": p.join, "experiment": p.experiment})
        except Exception as e:  # noqa: BLE001 - the journal must never stop the lab
            log.warning("journal open: %s", e)

    def _trade_row(self, p, coin, was_long, opened, entry, exit_px, pnl, reason) -> None:
        self.db.x("INSERT INTO paper_trades VALUES(?,?,?,?,?,?,?,?,?)",
                  (p.id, coin, "long" if was_long else "short", opened, int(self.now() * 1000), entry, exit_px, pnl, reason))

    def _close(self, p: Paper, coin: str, mid: float, reason: str) -> None:
        size = p.positions.get(coin, [0])[0]
        if size:
            self._fill(p, coin, -size, mid, reason)

    def _exits(self, p: Paper, mids: dict) -> None:
        for coin, (size, entry, *_rest) in list(p.positions.items()):
            why = exit_hit(size, entry, mids.get(coin, 0), p.sl, p.tp)
            if why:
                self._close(p, coin, mids[coin], why)
                p.bench[coin] = 1 if size > 0 else -1   # stays out until the trader flattens, flips or adds again
                p.bench_at[coin] = self.now()

    def _daily(self, p: Paper, mids: dict) -> None:
        day = self._utc_day()
        eq = p.equity(mids)
        if p.day != day:
            p.day, p.day_start = day, eq
        if p.paused_day != day and eq <= p.day_start * (1 - p.caps.daily_stop_bps / 10_000):
            for coin in list(p.positions):
                self._close(p, coin, mids.get(coin, p.positions[coin][1]), "daily stop")
            p.paused_day = day

    def _funding(self, mids: dict) -> None:
        hour = int(self.now() // 3600)
        if self._last_funding_hour is None:
            self._last_funding_hour = hour
            return
        if hour == self._last_funding_hour:
            return
        self._last_funding_hour = hour
        if not any(p.positions for p in self.agents.values()):
            return
        try:
            meta, ctxs = self.hl.info.meta_and_asset_ctxs()
            rates = {u["name"]: float(c.get("funding") or 0) for u, c in zip(meta["universe"], ctxs)}
        except Exception as e:  # noqa: BLE001
            log.warning("paper funding rates: %s", e)
            return
        for p in self.agents.values():
            for coin, (size, entry, *_r) in p.positions.items():
                pay = -size * mids.get(coin, entry) * rates.get(coin, 0.0)   # longs pay a positive rate
                p.cash += pay
                p.funding += pay
                p.positions[coin][3] += pay

    def _utc_day(self) -> str:
        return datetime.fromtimestamp(self.now(), timezone.utc).strftime("%Y-%m-%d")

    # ------------------------------------------------------------ results
    def public(self) -> list[dict]:
        mids = {}
        try:
            mids = self.hl.mids()
        except Exception:  # noqa: BLE001
            pass
        out = []
        for e in self.db.q("SELECT * FROM paper_experiments ORDER BY started"):
            variants = []
            for r in self.db.q("SELECT * FROM paper_agents WHERE experiment=? ORDER BY id", (e["id"],)):
                p = self.agents.get(r["id"])
                cfg = json.loads(r["config"])
                curve = [(x["ts"], round(x["equity"], 2)) for x in
                         self.db.q("SELECT ts, equity FROM paper_equity WHERE agent=? ORDER BY ts", (r["id"],))]
                eq = p.equity(mids) if p else (curve[-1][1] if curve else START_USD)
                if p:
                    curve.append((int(self.now()), round(eq, 2)))
                peak, dd = START_USD, 0.0
                for _, v in curve:
                    peak = max(peak, v)
                    dd = min(dd, v / peak - 1)
                trades = self.db.q("SELECT pnl FROM paper_trades WHERE agent=?", (r["id"],))
                wins = sum(1 for t in trades if t["pnl"] > 0)
                step = max(1, len(curve) // 120)
                variants.append({
                    "name": r["name"], "tier": cfg.get("tier"), "tp": cfg.get("tp"), "sl": cfg.get("sl"), "mult": cfg.get("mult", 1.0), "join": cfg.get("join"),
                    "catchup": cfg.get("catchup", True),
                    "equity": round(eq, 2), "returnPct": round((eq / START_USD - 1) * 100, 2),
                    "maxDrawdownPct": round(dd * 100, 2), "trades": len(trades),
                    "winRate": round(wins / len(trades) * 100, 1) if trades else None,
                    "fees": round(p.fees, 2) if p else None, "funding": round(p.funding, 2) if p else None,
                    "open": {c: {"size": v[0], "entry": v[1]} for c, v in (p.positions.items() if p else [])},
                    "curve": curve[::step] + ([curve[-1]] if curve and (len(curve) - 1) % step else []),
                })
            out.append({"id": e["id"], "title": e["title"], "question": e["question"], "setting": e["setting"],
                        "leaders": json.loads(e["leaders"]), "startedMs": e["started"] * 1000,
                        "endedMs": e["ended"] * 1000 if e["ended"] else None, "startUsd": START_USD,
                        "variants": variants})
        return out

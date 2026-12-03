"""SQLite state. On Railway, mount a volume at /data so this survives redeploys."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_state (
    agent_id        INTEGER PRIMARY KEY,
    hwm_usd         REAL,              -- high-water mark of the treasury's share of the vault
    day             TEXT,              -- UTC date the start equity belongs to
    day_start_equity REAL,
    stopped_day     TEXT,              -- UTC date the daily stop fired, if any
    last_fill_ms    INTEGER DEFAULT 0, -- latest qualifying fill
    reported_ms     INTEGER DEFAULT 0  -- latest fill time already sent to the registry
);
CREATE TABLE IF NOT EXISTS trade_reasons (agent_id INTEGER NOT NULL, coin TEXT NOT NULL, time_ms INTEGER NOT NULL,
  reason TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS trade_reasons_agent ON trade_reasons(agent_id, time_ms);
CREATE TABLE IF NOT EXISTS copy_signals (agent_id INTEGER NOT NULL, coin TEXT NOT NULL, leader TEXT,
  time_ms INTEGER NOT NULL, outcome TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS copy_signals_agent ON copy_signals(agent_id, time_ms);
CREATE TABLE IF NOT EXISTS feed (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms   INTEGER,
    body    TEXT
);
CREATE TABLE IF NOT EXISTS leaders (
    address   TEXT PRIMARY KEY,
    score     REAL,
    slipping  INTEGER,
    body      TEXT,
    updated   INTEGER
);
CREATE TABLE IF NOT EXISTS leader_bench (    -- leaders whose copied trades lost agents money
    address   TEXT PRIMARY KEY,
    since     INTEGER,                         -- benched at (unix s)
    until     INTEGER,                         -- benched until (unix s); past = over
    reason    TEXT,
    stats     TEXT                             -- the copy results that got it benched (json)
);                                             -- after `until`, its results count fresh from then
CREATE TABLE IF NOT EXISTS agent_standins (   -- who an agent copies in place of a benched/slipping leader
    agent_id  INTEGER,
    leader    TEXT,
    standin   TEXT,
    since     INTEGER,
    PRIMARY KEY (agent_id, leader)
);
CREATE TABLE IF NOT EXISTS dip_bucket (        -- an agent's dip-buy money: pool funding sent to its SPOT balance
    agent_id  INTEGER PRIMARY KEY,
    usd       REAL DEFAULT 0,                  -- USDC available for dip buys
    received  REAL DEFAULT 0,                  -- total ever sent in from pool funding
    updated   INTEGER
);
CREATE TABLE IF NOT EXISTS dip_lots (          -- each dip buy; target mode sells a lot once it's up enough
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id  INTEGER,
    asset     TEXT,                            -- HYPE | KNTQ
    qty       REAL,
    px        REAL,                            -- average fill price in USD
    usd       REAL,                            -- USDC spent
    bought    INTEGER,                         -- unix s
    sold      INTEGER DEFAULT 0,               -- unix s, 0 = still held
    sold_px   REAL,
    sold_usd  REAL
);
CREATE INDEX IF NOT EXISTS dip_lots_agent ON dip_lots(agent_id, asset, sold);
CREATE TABLE IF NOT EXISTS dip_claims (         -- dip money a deployer chose to take out; paid by the Mac's settle-auto
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id  INTEGER,
    recipient TEXT,                            -- the agent's holder when they asked
    usd       REAL,
    created   INTEGER,
    status    TEXT DEFAULT 'pending',          -- pending | paid | failed (failed goes back to the bucket)
    done_at   INTEGER,
    note      TEXT
);
CREATE TABLE IF NOT EXISTS dip_requests (       -- signed sell requests already used (replay guard)
    sig       TEXT PRIMARY KEY,
    at        INTEGER
);
CREATE TABLE IF NOT EXISTS funding_plan (
    epoch     INTEGER,
    agent_id  INTEGER,
    amount_wei TEXT,
    tx        TEXT,
    status    TEXT DEFAULT 'pending',   -- pending -> funded
    PRIMARY KEY (epoch, agent_id)
);
CREATE TABLE IF NOT EXISTS settlements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id   INTEGER,
    profit_usd REAL,
    withdrawn_usd REAL,
    created    INTEGER,
    status     TEXT DEFAULT 'withdrawn',  -- withdrawn -> settled
    tx         TEXT
);
"""


class DB:
    def __init__(self, path: str):
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._lock = threading.Lock()

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            self._conn.row_factory = sqlite3.Row
            return list(self._conn.execute(sql, args))

    def x(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._conn.execute(sql, args)

    # ------------------------------------------------------------ agent state

    def agent(self, agent_id: int) -> sqlite3.Row | None:
        rows = self.q("SELECT * FROM agent_state WHERE agent_id=?", (agent_id,))
        return rows[0] if rows else None

    def ensure_agent(self, agent_id: int) -> None:
        self.x("INSERT OR IGNORE INTO agent_state(agent_id) VALUES (?)", (agent_id,))

    def set_agent(self, agent_id: int, **fields: Any) -> None:
        self.ensure_agent(agent_id)
        cols = ", ".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE agent_state SET {cols} WHERE agent_id=?", (*fields.values(), agent_id))

    def add_hwm(self, agent_id: int, delta: float) -> float:
        """Move an agent's high-water mark by delta in one statement (no lost updates between threads)."""
        self.ensure_agent(agent_id)
        self.x("UPDATE agent_state SET hwm_usd=COALESCE(hwm_usd, 0)+? WHERE agent_id=?", (delta, agent_id))
        return float(self.agent(agent_id)["hwm_usd"])

    def note_fill(self, agent_id: int, ts_ms: int) -> None:
        self.ensure_agent(agent_id)
        self.x(
            "UPDATE agent_state SET last_fill_ms=MAX(last_fill_ms, ?) WHERE agent_id=?",
            (ts_ms, agent_id),
        )

    def unreported_activity(self) -> list[tuple[int, int]]:
        rows = self.q("SELECT agent_id, last_fill_ms FROM agent_state WHERE last_fill_ms > reported_ms")
        return [(r["agent_id"], r["last_fill_ms"]) for r in rows]

    def mark_reported(self, items: list[tuple[int, int]]) -> None:
        for agent_id, ts in items:
            self.x("UPDATE agent_state SET reported_ms=? WHERE agent_id=?", (ts, agent_id))

    # ------------------------------------------------------------ feed

    def push_feed(self, event: dict) -> None:
        self.x("INSERT INTO feed(ts_ms, body) VALUES (?, ?)", (int(time.time() * 1000), json.dumps(event)))
        self.x("DELETE FROM feed WHERE id <= (SELECT MAX(id) - 500 FROM feed)")

    def save_reason(self, agent_id: int, coin: str, time_ms: int, reason: str) -> None:
        """Why an agent fill happened (kept for the agent terminal and training exports; the newest 200,000)."""
        self.x("INSERT INTO trade_reasons(agent_id, coin, time_ms, reason) VALUES (?,?,?,?)",
               (agent_id, coin, int(time_ms), reason))
        if int(time_ms) % 50 == 0:
            self.x("DELETE FROM trade_reasons WHERE rowid <= (SELECT MAX(rowid) - 200000 FROM trade_reasons)")

    def reasons_for(self, agent_id: int, limit: int = 500) -> list[dict]:
        return [{"coin": r["coin"], "time": r["time_ms"], "reason": r["reason"]} for r in
                self.q("SELECT coin, time_ms, reason FROM trade_reasons WHERE agent_id=? ORDER BY time_ms DESC LIMIT ?",
                       (agent_id, limit))]

    # ------------------------------------------------------------ copy signals: what each leader trade led to
    def save_signal(self, agent_id: int, coin: str, leader: str | None, outcome: str, time_ms: int | None = None) -> None:
        t = int(time_ms if time_ms is not None else time.time() * 1000)
        self.x("INSERT INTO copy_signals(agent_id, coin, leader, time_ms, outcome) VALUES (?,?,?,?,?)",
               (agent_id, coin, leader, t, outcome))
        if t % 100 == 0:   # keep 90 days (training data: export with ./echo.sh export-training)
            self.x("DELETE FROM copy_signals WHERE time_ms < ?", (t - 90 * 86_400_000,))

    def signal_counts(self, agent_id: int | None, since_ms: int) -> dict[str, int]:
        if agent_id is None:
            rows = self.q("SELECT outcome, COUNT(*) n FROM copy_signals WHERE time_ms>=? GROUP BY outcome", (since_ms,))
        else:
            rows = self.q("SELECT outcome, COUNT(*) n FROM copy_signals WHERE agent_id=? AND time_ms>=? GROUP BY outcome",
                          (agent_id, since_ms))
        return {r["outcome"]: r["n"] for r in rows}

    def signal_counts_by_agent(self, since_ms: int) -> dict[int, dict[str, int]]:
        out: dict[int, dict[str, int]] = {}
        for r in self.q("SELECT agent_id, outcome, COUNT(*) n FROM copy_signals WHERE time_ms>=? GROUP BY agent_id, outcome",
                        (since_ms,)):
            out.setdefault(r["agent_id"], {})[r["outcome"]] = r["n"]
        return out

    def recent_signals(self, agent_id: int, limit: int = 50) -> list[dict]:
        return [{"coin": r["coin"], "leader": r["leader"], "time": r["time_ms"], "outcome": r["outcome"]} for r in
                self.q("SELECT coin, leader, time_ms, outcome FROM copy_signals WHERE agent_id=? ORDER BY time_ms DESC LIMIT ?",
                       (agent_id, limit))]

    def recent_feed_of(self, kind: str, n: int = 20) -> list[dict]:
        """The latest n feed events of one type (the feed keeps its last 500 events)."""
        out = []
        for r in self.q("SELECT body FROM feed ORDER BY id DESC LIMIT 500"):
            ev = json.loads(r["body"])
            if ev.get("type") == kind:
                out.append(ev)
                if len(out) >= n:
                    break
        return out

    def recent_feed(self, n: int = 50) -> list[dict]:
        rows = self.q("SELECT body FROM feed ORDER BY id DESC LIMIT ?", (n,))
        return [json.loads(r["body"]) for r in rows]

    # ------------------------------------------------------------ leaders

    def save_leaders(self, rows: list[dict]) -> None:
        now = int(time.time())
        for r in rows:
            self.x(
                "INSERT OR REPLACE INTO leaders(address, score, slipping, body, updated) VALUES (?,?,?,?,?)",
                (r["address"].lower(), r["score"], int(r["slipping"]), json.dumps(r), now),
            )
        if rows:  # drop wallets that weren't in this run (fell off the leaderboard / out of the deep check)
            self.x("DELETE FROM leaders WHERE updated < ?", (now,))

    def slipping(self, now: float | None = None) -> set[str]:
        """Leaders agents shouldn't copy right now: failed the scout's checks, or benched for losing
        agents money on their copied trades."""
        return {r["address"] for r in self.q("SELECT address FROM leaders WHERE slipping=1")} | self.benched(now)

    # ------------------------------------------------------------ bench + stand-ins

    # ------------------------------------------------------------ dip buys

    def dip_credit(self, agent_id: int, usd: float, received: bool = False) -> None:
        """Add (or, negative, take) USDC to an agent's dip bucket. `received`: it came from pool funding."""
        now = int(time.time())
        self.x("INSERT INTO dip_bucket(agent_id, usd, received, updated) VALUES (?,?,?,?) "
               "ON CONFLICT(agent_id) DO UPDATE SET usd=MAX(0, usd + excluded.usd), "
               "received=received + excluded.received, updated=excluded.updated",
               (agent_id, round(usd, 6), round(usd, 6) if received else 0.0, now))

    def dip_bucket(self, agent_id: int) -> dict:
        r = self.q("SELECT usd, received FROM dip_bucket WHERE agent_id=?", (agent_id,))
        return {"usd": float(r[0]["usd"] or 0), "received": float(r[0]["received"] or 0)} if r else {"usd": 0.0, "received": 0.0}

    def benched(self, now: float | None = None) -> set[str]:
        now = int(now or time.time())
        return {r["address"] for r in self.q("SELECT address FROM leader_bench WHERE until > ?", (now,))}

    def bench_rows(self) -> dict[str, dict]:
        out = {}
        for r in self.q("SELECT * FROM leader_bench"):
            out[r["address"]] = {"since": r["since"], "until": r["until"], "reason": r["reason"],
                                 "stats": json.loads(r["stats"] or "{}")}
        return out

    def bench_leader(self, address: str, until: int, reason: str, stats: dict, now: float | None = None) -> None:
        now = int(now or time.time())
        self.x("INSERT INTO leader_bench(address, since, until, reason, stats) VALUES (?,?,?,?,?) "
               "ON CONFLICT(address) DO UPDATE SET since=excluded.since, until=excluded.until, reason=excluded.reason, "
               "stats=excluded.stats", (address.lower(), now, int(until), reason, json.dumps(stats)))

    def release_leader(self, address: str, now: float | None = None) -> None:
        """End a bench early (admin)."""
        now = int(now or time.time())
        self.x("UPDATE leader_bench SET until=? WHERE address=? AND until > ?", (now, address.lower(), now))

    def standins(self) -> dict[int, dict[str, str]]:
        out: dict[int, dict[str, str]] = {}
        for r in self.q("SELECT agent_id, leader, standin FROM agent_standins"):
            out.setdefault(int(r["agent_id"]), {})[r["leader"]] = r["standin"]
        return out

    def set_standin(self, agent_id: int, leader: str, standin: str) -> None:
        self.x("INSERT OR REPLACE INTO agent_standins(agent_id, leader, standin, since) VALUES (?,?,?,?)",
               (agent_id, leader.lower(), standin.lower(), int(time.time())))

    def clear_standin(self, agent_id: int, leader: str) -> None:
        self.x("DELETE FROM agent_standins WHERE agent_id=? AND leader=?", (agent_id, leader.lower()))

    def top_leaders(self, n: int = 50, include_inactive: bool = False) -> list[dict]:
        """Best copyable wallets. Inactive ones (no recent trades) are left out unless asked for."""
        out = []
        benched = self.benched()
        for r in self.q("SELECT address, body FROM leaders WHERE slipping=0 ORDER BY score DESC"):
            if r["address"] in benched:
                continue
            b = json.loads(r["body"])
            if include_inactive or not b.get("inactive"):
                out.append(b)
                if len(out) >= n:
                    break
        return out

    def leader(self, address: str) -> dict | None:
        rows = self.q("SELECT body FROM leaders WHERE address=?", (address.lower(),))
        return json.loads(rows[0]["body"]) if rows else None

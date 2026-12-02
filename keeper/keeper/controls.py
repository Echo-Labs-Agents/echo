"""Deployer controls: stop loss / take profit per position, an agent-wide stop and target,
lower leverage and size, pause, and coin filters.

Rules:
  - Only the agent's deployer (as recorded on-chain) can change them: the site has their wallet
    sign the settings, and the keeper checks the signature here. Nothing changes on-chain.
  - They can only make an agent safer than its risk tier: leverage and size can go down, never up.
    They apply to the whole agent (its own funds and its pool funding share one account).
  - After a stop loss / take profit closes a coin, the agent sits that coin out until its leader
    closes or flips it; otherwise the next rebalance would just reopen it.
  - The agent-wide stop/target are measured from a baseline set when they're saved, moved by
    deposits and withdrawals so money in or out never trips them.

The pure functions here are unit-tested; Controls wraps the database.
"""

from __future__ import annotations

import json
import re
import time

from .db import DB
from .sizing import Caps

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS agent_controls (
        agent_id   INTEGER PRIMARY KEY,
        settings   TEXT,
        signed_ms  INTEGER DEFAULT 0,   -- time in the last accepted signed message (replay guard)
        baseline   REAL,                -- equity the agent-wide target is measured from
        peak       REAL,                -- highest equity since baseline, for the drawdown stop
        paused_reason TEXT              -- why it's paused: 'owner', 'drawdown stop', 'profit target'
    )""",
    """CREATE TABLE IF NOT EXISTS agent_bench (
        agent_id INTEGER, coin TEXT, side INTEGER, at INTEGER,
        PRIMARY KEY (agent_id, coin)
    )""",
    """CREATE TABLE IF NOT EXISTS close_requests (
        sig TEXT PRIMARY KEY,   -- sha256 of a used close signature (replay guard)
        at  INTEGER
    )""",
]

DEFAULTS = {
    "paused": False,
    "slPct": None,          # close a position when price moves this % against it
    "tpPct": None,          # close a position when price moves this % in its favour
    "maxDrawdownPct": None,  # pause + go flat when equity falls this % from its peak
    "takeProfitPct": None,  # pause + go flat when equity is up this % on the baseline
    "maxLeverage": None,    # <= the tier's max leverage
    "sizePct": 100,         # 10..100 % of normal position sizes
    "coinMode": "all",      # all | only | skip
    "coins": [],
    "standIns": True,       # copy a stand-in leader while one of the agent's leaders is slipping/benched
    "dip": dict(DIP_DEFAULTS := {   # buy HYPE/KNTQ on dips with part of each pool payout (dipbuy.py)
        "on": False,
        "pct": 10,              # % of each daily pool payout set aside (5..50)
        "assets": ["HYPE", "KNTQ"],
        "trigger": 10,          # HYPE: buy when price is this % below its 7-day high (3..50)
        "triggerKntq": 15,      # KNTQ's own trigger: it swings much more than HYPE
        "mode": "target",       # "target": sell each buy at +target% | "hold": keep for the long term
        "target": 30,           # % gain to sell at, target mode (5..300)
    }),
}
DIP_ASSETS = ("HYPE", "KNTQ")
COIN_RE = re.compile(r"^[A-Z0-9]{1,12}$")
SIGN_WINDOW_MS = 10 * 60 * 1000


def _num(v, lo: float, hi: float, name: str):
    if v in (None, "", 0):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if not lo <= x <= hi:
        raise ValueError(f"{name} must be between {lo:g} and {hi:g}")
    return round(x, 2)


def validate(raw: dict, tier_max_leverage: int) -> dict:
    """Clean a settings object from the site, or raise ValueError with a readable reason."""
    if not isinstance(raw, dict):
        raise ValueError("settings must be an object")
    s = dict(DEFAULTS)
    s["paused"] = bool(raw.get("paused", False))
    s["standIns"] = raw.get("standIns", True) is not False
    s["dip"] = validate_dip(raw.get("dip"))
    s["slPct"] = _num(raw.get("slPct"), 0.5, 90, "stop loss")
    s["tpPct"] = _num(raw.get("tpPct"), 0.5, 1000, "take profit")
    s["maxDrawdownPct"] = _num(raw.get("maxDrawdownPct"), 1, 90, "agent stop")
    s["takeProfitPct"] = _num(raw.get("takeProfitPct"), 1, 1000, "agent target")
    lev = raw.get("maxLeverage")
    if lev not in (None, "", 0):
        try:
            lev = int(lev)
        except (TypeError, ValueError):
            raise ValueError("max leverage must be a whole number") from None
        if not 1 <= lev <= tier_max_leverage:
            raise ValueError(f"max leverage must be 1 to {tier_max_leverage} (the risk tier's cap)")
        s["maxLeverage"] = lev
    size = raw.get("sizePct", 100)
    try:
        size = int(size)
    except (TypeError, ValueError):
        raise ValueError("size must be a whole number") from None
    if not 10 <= size <= 100:
        raise ValueError("size must be 10% to 100% of normal")
    s["sizePct"] = size
    mode = raw.get("coinMode", "all")
    if mode not in ("all", "only", "skip"):
        raise ValueError("coin filter must be all, only or skip")
    coins = raw.get("coins") or []
    if not isinstance(coins, list) or len(coins) > 30:
        raise ValueError("up to 30 coins")
    coins = sorted({str(c).strip().upper() for c in coins if str(c).strip()})
    bad = [c for c in coins if not COIN_RE.match(c)]
    if bad:
        raise ValueError(f"not a coin symbol: {bad[0]}")
    if mode == "only" and not coins:
        raise ValueError("pick at least one coin to trade only")
    s["coinMode"], s["coins"] = (mode, coins) if mode != "all" else ("all", [])
    return s


def validate_dip(raw) -> dict:
    """Dip-buy settings, cleaned. Missing = off with the defaults."""
    d = dict(DIP_DEFAULTS)
    if raw in (None, ""):
        return d
    if not isinstance(raw, dict):
        raise ValueError("dip buys must be an object")

    def whole(name, lo, hi, label):
        v = raw.get(name, d[name])
        try:
            v = int(float(v))
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be a whole number") from None
        if not lo <= v <= hi:
            raise ValueError(f"{label} must be {lo} to {hi}%")
        return v

    d["on"] = bool(raw.get("on", False))
    d["pct"] = whole("pct", 5, 50, "dip-buy share of pool funding")
    d["trigger"] = whole("trigger", 3, 50, "HYPE dip trigger")
    d["triggerKntq"] = whole("triggerKntq", 3, 50, "KNTQ dip trigger")
    d["target"] = whole("target", 5, 300, "take-profit target")
    mode = raw.get("mode", "target")
    if mode not in ("target", "hold"):
        raise ValueError("dip-buy mode must be target or hold")
    d["mode"] = mode
    assets = raw.get("assets", d["assets"])
    if not isinstance(assets, list):
        raise ValueError("dip-buy assets must be a list")
    assets = [a for a in DIP_ASSETS if a in {str(x).upper() for x in assets}]
    if d["on"] and not assets:
        raise ValueError("pick HYPE, KNTQ or both to buy on dips")
    d["assets"] = assets
    return d


def close_message(agent_id: int, payload: str, t_ms: int) -> str:
    """The text the holder signs to close positions now."""
    return f"Echo Labs: close positions for agent #{agent_id}\n\n{payload}\n\nTime: {t_ms}"


def validate_close(raw: dict) -> dict:
    """{"all": true} or {"coins": ["ETH", ...]}: which positions to close."""
    if not isinstance(raw, dict):
        raise ValueError("bad request")
    if raw.get("all") is True:
        return {"all": True, "coins": []}
    coins = raw.get("coins")
    if not isinstance(coins, list) or not coins or len(coins) > 50:
        raise ValueError("pick at least one position to close")
    out = []
    for c in coins:
        c = str(c).strip()
        if not c or len(c) > 24 or not all(ch.isalnum() or ch in ":-_" for ch in c):
            raise ValueError(f"bad coin: {c[:24]}")
        if c not in out:
            out.append(c)
    return {"all": False, "coins": out}


def message(agent_id: int, payload: str, t_ms: int) -> str:
    """The exact text the deployer's wallet signs (personal_sign)."""
    return f"Echo Labs: update agent #{agent_id}\n\n{payload}\n\nTime: {t_ms}"


def effective_caps(caps: Caps, s: dict) -> Caps:
    lev = caps.max_leverage
    if s.get("maxLeverage"):
        lev = max(1, min(lev, int(s["maxLeverage"])))
    return Caps(max_leverage=lev, max_position_bps=caps.max_position_bps, daily_stop_bps=caps.daily_stop_bps)


def adjust_targets(target: dict[str, float], s: dict, bench: dict[str, int]) -> tuple[dict[str, float], list[str]]:
    """Apply size scaling, coin filters and benched coins. Returns (targets, coins to unbench).
    A benched coin stays flat while the target keeps the side it was closed on; once the leader
    is flat or flips, it's released."""
    scale = (s.get("sizePct") or 100) / 100
    mode, coins = s.get("coinMode", "all"), set(s.get("coins") or [])
    out: dict[str, float] = {}
    release: list[str] = []
    for coin, size in target.items():
        if mode == "only" and coin not in coins:
            continue
        if mode == "skip" and coin in coins:
            continue
        side = 1 if size > 0 else -1
        if coin in bench:
            if bench[coin] == side:
                continue
            release.append(coin)
        out[coin] = size * scale
    for coin in bench:
        if coin not in target and coin not in release:
            release.append(coin)  # leader went flat: free again
    return out, release


def exit_hit(size: float, entry: float, mid: float, sl: float | None, tp: float | None) -> str | None:
    """'stop loss' / 'take profit' when price has moved that % from entry, else None."""
    if not size or not entry or not mid:
        return None
    move = (mid / entry - 1) * 100 * (1 if size > 0 else -1)
    if sl and move <= -sl:
        return "stop loss"
    if tp and move >= tp:
        return "take profit"
    return None


def agent_exit(equity: float, baseline: float | None, peak: float | None, s: dict) -> str | None:
    """'drawdown stop' / 'profit target' for the whole agent, else None."""
    if equity <= 0:
        return None
    if s.get("maxDrawdownPct") and peak and equity <= peak * (1 - s["maxDrawdownPct"] / 100):
        return "drawdown stop"
    if s.get("takeProfitPct") and baseline and equity >= baseline * (1 + s["takeProfitPct"] / 100):
        return "profit target"
    return None


class Controls:
    def __init__(self, db: DB):
        self.db = db
        for stmt in SCHEMA:
            self.db.x(stmt)

    # ------------------------------------------------------------ reads
    def row(self, agent_id: int):
        rows = self.db.q("SELECT * FROM agent_controls WHERE agent_id=?", (agent_id,))
        return rows[0] if rows else None

    def get(self, agent_id: int) -> dict:
        r = self.row(agent_id)
        s = dict(DEFAULTS)
        if r and r["settings"]:
            s.update(json.loads(r["settings"]))
        if r and r["paused_reason"]:
            s["paused"] = True
        return s

    def public(self, agent_id: int) -> dict:
        r = self.row(agent_id)
        s = self.get(agent_id)
        return {**s, "pausedReason": r["paused_reason"] if r else None,
                "baseline": r["baseline"] if r else None, "peak": r["peak"] if r else None,
                "benched": sorted(self.bench(agent_id))}

    def bench(self, agent_id: int) -> dict[str, int]:
        return {r["coin"]: r["side"] for r in self.db.q("SELECT coin, side FROM agent_bench WHERE agent_id=?", (agent_id,))}

    # ------------------------------------------------------------ writes
    def save(self, agent_id: int, settings: dict, signed_ms: int, equity: float | None) -> None:
        r = self.row(agent_id)
        old = json.loads(r["settings"]) if r and r["settings"] else {}
        baseline, peak = (r["baseline"], r["peak"]) if r else (None, None)
        wants_agent_level = settings.get("maxDrawdownPct") or settings.get("takeProfitPct")
        changed = (old.get("maxDrawdownPct"), old.get("takeProfitPct")) != (settings.get("maxDrawdownPct"), settings.get("takeProfitPct"))
        if wants_agent_level and (changed or baseline is None) and equity:
            baseline = peak = equity  # measured from now
        reason = "owner" if settings["paused"] else None  # resuming clears any auto-pause too
        self.db.x(
            "INSERT INTO agent_controls(agent_id, settings, signed_ms, baseline, peak, paused_reason) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(agent_id) DO UPDATE SET settings=excluded.settings, signed_ms=excluded.signed_ms, "
            "baseline=excluded.baseline, peak=excluded.peak, paused_reason=excluded.paused_reason",
            (agent_id, json.dumps(settings), signed_ms, baseline, peak, reason),
        )
        if not settings["paused"] and r and r["paused_reason"] in ("drawdown stop", "profit target") and equity:
            # resumed after an auto-pause: start measuring again from here
            self.db.x("UPDATE agent_controls SET baseline=?, peak=? WHERE agent_id=?", (equity, equity, agent_id))

    def pause(self, agent_id: int, reason: str) -> None:
        if not self.row(agent_id):
            self.db.x("INSERT INTO agent_controls(agent_id, settings) VALUES (?, ?)", (agent_id, json.dumps(DEFAULTS)))
        self.db.x("UPDATE agent_controls SET paused_reason=? WHERE agent_id=?", (reason, agent_id))

    def observe(self, agent_id: int, equity: float) -> None:
        self.db.x("UPDATE agent_controls SET peak=MAX(COALESCE(peak, 0), ?) WHERE agent_id=? AND peak IS NOT NULL",
                  (equity, agent_id))

    def flow(self, agent_id: int, usd: float) -> None:
        """Money in (+) or out (-) that isn't trading: shift baseline and peak with it."""
        self.db.x("UPDATE agent_controls SET baseline=baseline+?, peak=peak+? WHERE agent_id=? AND baseline IS NOT NULL",
                  (usd, usd, agent_id))

    def bench_coin(self, agent_id: int, coin: str, side: int) -> None:
        self.db.x("INSERT OR REPLACE INTO agent_bench(agent_id, coin, side, at) VALUES (?,?,?,?)",
                  (agent_id, coin, side, int(time.time())))

    def bench_since(self, agent_id: int, coin: str) -> int:
        """Unix time the coin was benched (0 if it isn't)."""
        r = self.db.q("SELECT at FROM agent_bench WHERE agent_id=? AND coin=?", (agent_id, coin))
        return int(r[0]["at"] or 0) if r else 0

    def release(self, agent_id: int, coins: list[str]) -> None:
        for c in coins:
            self.db.x("DELETE FROM agent_bench WHERE agent_id=? AND coin=?", (agent_id, c))

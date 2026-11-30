"""Where an agent's trading PnL came from.

    trading PnL  =  leaders' moves  -  copy gap  -  fees

  leaders' moves  what the agent's trades would have made at the prices its leaders got (funding included)
  copy gap        what it lost by filling after the leader: lag + slippage, per matched fill
  fees            Hyperliquid trading fees it paid

Each agent fill is matched to the same-coin, same-side leader fills in the 2 minutes before it. Fills with
no such leader fill are "unmatched": joining a position a leader already held, resizing after the agent's
equity changed, or closing for a stop or pause. Their share of volume is the "joined late" signal.
"""

from __future__ import annotations

import logging
import statistics
import threading
import time

log = logging.getLogger("breakdown")

MATCH_WINDOW_MS = 120_000
CACHE_SECS = 300


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def attribute(agent_fills: list[dict], leader_fills: list[dict], trading_pnl: float | None) -> dict:
    """Pure: the breakdown from raw Hyperliquid fills (coin, px, sz, side B/A, time, fee, dir)."""
    by_key: dict[tuple[str, str], list[dict]] = {}
    for f in leader_fills:
        by_key.setdefault((f["coin"], f["side"]), []).append(f)
    for v in by_key.values():
        v.sort(key=lambda f: f["time"])

    gap = fees = vol = 0.0
    matched_vol = unmatched_vol = joined_vol = 0.0
    matched_n = unmatched_n = 0
    lags: list[float] = []
    for f in agent_fills:
        px, sz, t = _f(f["px"]), _f(f["sz"]), int(f["time"])
        usd = px * sz
        vol += usd
        fees += _f(f.get("fee"))
        sign = 1 if f["side"] == "B" else -1
        prior = [l for l in by_key.get((f["coin"], f["side"]), []) if t - MATCH_WINDOW_MS <= l["time"] <= t]
        if prior:
            lsz = sum(_f(l["sz"]) for l in prior)
            lpx = sum(_f(l["px"]) * _f(l["sz"]) for l in prior) / lsz if lsz else px
            gap += (px - lpx) * sz * sign        # > 0: we paid more on a buy, or got less on a sell
            matched_vol += usd
            matched_n += 1
            lags.append((t - prior[-1]["time"]) / 1000)
        else:
            unmatched_vol += usd
            unmatched_n += 1
            if str(f.get("dir", "")).startswith("Open"):
                joined_vol += usd
    out = {
        "fills": len(agent_fills), "volume": round(vol, 2), "fees": round(fees, 4), "copyGap": round(gap, 4),
        "matched": {"count": matched_n, "volume": round(matched_vol, 2)},
        "unmatched": {"count": unmatched_n, "volume": round(unmatched_vol, 2), "opens": round(joined_vol, 2)},
        "joinedShare": round(joined_vol / vol, 4) if vol else 0.0,
        "lagMedianSec": round(statistics.median(lags), 1) if lags else None,
        "tradingPnl": None if trading_pnl is None else round(trading_pnl, 4),
        "leaderMoves": None,
    }
    if trading_pnl is not None:
        out["leaderMoves"] = round(trading_pnl + fees + gap, 4)
    return out


class Breakdowns:
    def __init__(self, hl, copier, now=time.time):
        self.hl, self.copier, self.now = hl, copier, now
        self._cache: tuple[float, dict] | None = None
        self._lock = threading.Lock()

    def _fills(self, user: str, since_ms: int, until_ms: int | None = None, pages: int = 6) -> list[dict]:
        """Perp fills from since_ms on. Hyperliquid returns at most 2000 per call, so page forward."""
        out: list[dict] = []
        start = int(since_ms)
        for _ in range(pages):
            req = {"type": "userFillsByTime", "user": user, "startTime": start, "aggregateByTime": True}
            if until_ms:
                req["endTime"] = int(until_ms)
            batch = self.hl.info.post("/info", req) or []
            out += batch
            if len(batch) < 2000:
                break
            start = max(int(f["time"]) for f in batch) + 1
        return [f for f in out if not str(f.get("coin", "")).startswith("@")]  # perps only

    def _trading_pnl(self, user: str) -> float | None:
        try:
            periods = dict(self.hl.info.post("/info", {"type": "portfolio", "user": user}))
            h = (periods.get("perpAllTime") or periods.get("allTime") or {}).get("pnlHistory") or []  # perps only
            return float(h[-1][1]) - float(h[0][1]) if h else None
        except Exception as e:  # noqa: BLE001
            log.debug("portfolio %s: %s", user, e)
            return None

    def one(self, a, since_ms: int) -> dict:
        mine = self._fills(a.vault, since_ms)
        coins = {f["coin"] for f in mine}
        leader = []
        first = min((int(f["time"]) for f in mine), default=None)
        last = max((int(f["time"]) for f in mine), default=None)
        try:
            standins = set(self.copier.db.standins().get(a.id, {}).values())
        except Exception:  # noqa: BLE001
            standins = set()
        for addr in sorted({l.lower() for l in a.leaders} | standins) if first else []:
            try:
                got = self._fills(addr, first - MATCH_WINDOW_MS, last)
                leader += [f for f in got if f["coin"] in coins]
            except Exception as e:  # noqa: BLE001
                log.debug("leader fills %s: %s", addr, e)
        return {"agentId": a.id, "since": since_ms, **attribute(mine, leader, self._trading_pnl(a.vault))}

    def all(self) -> dict:
        with self._lock:
            if self._cache and self.now() - self._cache[0] < CACHE_SECS:
                return self._cache[1]
            out = {}
            since = int((self.now() - 30 * 86400) * 1000)
            for a in list(self.copier.agents.values()):
                if a.status == "Retired" or not int(a.vault, 16):
                    continue
                try:
                    out[str(a.id)] = self.one(a, since)
                except Exception as e:  # noqa: BLE001
                    log.warning("breakdown for agent %s: %s", a.id, e)
            self._cache = (self.now(), {"updated": int(self.now() * 1000), "agents": out})
            return self._cache[1]

"""Leader scout: ranks Hyperliquid wallets worth copying.

Pulls the public leaderboard, filters out wallets that can't be copied well, then scores
the rest on return, drawdown, recent trading activity, consistency and size.

Two different flags:
  - "slipping": failed a performance/copyability test. The copier stops echoing it (sleeve flat).
  - "inactive": hasn't traded in ACTIVE_HOURS. Not offered to new deployers and not shown on the
    floor, but agents already copying it keep mirroring its (unchanged) positions.

Hyperliquid's info API is rate limited per IP and the copier needs it too, so the scout paces
itself (CALL_GAP_SECS between calls) and runs on its own thread.
"""

from __future__ import annotations

import json
import logging
import math
import time
import urllib.request

from .hl import HL

log = logging.getLogger("scout")

LEADERBOARD = "https://stats-data.hyperliquid.xyz/{net}/leaderboard"

MIN_ACCOUNT_USD = 20_000  # too small = noisy, easy to fake
MAX_MONTH_TURNOVER = 450  # monthly volume / equity above this ≈ market maker / HFT, can't be copied with lag
MAX_DRAWDOWN = 0.35
DEEP_CHECK = 150  # how many top candidates get the (slower) activity + drawdown checks
ACTIVE_HOURS = 48  # no fill in this long = inactive
CALL_GAP_SECS = 2.5  # pacing between info calls (~24/min), leaves the copier plenty of rate limit


def _windows(row: dict) -> dict[str, dict]:
    return {w: {k: float(v) for k, v in perf.items()} for w, perf in row.get("windowPerformances", [])}


def fetch_leaderboard(testnet: bool) -> list[dict]:
    url = LEADERBOARD.format(net="Testnet" if testnet else "Mainnet")
    req = urllib.request.Request(url, headers={"User-Agent": "echo-keeper"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
    return data.get("leaderboardRows", [])


MAX_ROI_30D = 5.0  # >500% in 30 days is almost always a small base or a deposit/withdraw artifact
MIN_HISTORY_POINTS = 10


def max_drawdown(hl: HL, address: str) -> float | None:
    """30-day max drawdown from the account's PnL history (ignores deposits/withdrawals).
    None when the history is too sparse to trust."""
    try:
        periods = dict(hl.info.post("/info", {"type": "portfolio", "user": address}))
        month = periods.get("month") or {}
        pnl = [float(v) for _, v in month.get("pnlHistory", [])]
        av = [float(v) for _, v in month.get("accountValueHistory", [])]
        if len(pnl) < MIN_HISTORY_POINTS or not av:
            return None
        base = max(av[0], 1.0)
        peak, worst = pnl[0], 0.0
        for p in pnl:
            peak = max(peak, p)
            worst = max(worst, (peak - p) / (base + max(peak, 0.0)))
        return worst
    except Exception as e:  # noqa: BLE001
        log.warning("portfolio %s: %s", address, e)
        return None


def activity(hl: HL, address: str, now_ms: int | None = None) -> dict:
    """Last 7 days of fills: when it last traded, how many fills, on how many distinct days."""
    now_ms = now_ms or int(time.time() * 1000)
    try:
        fills = hl.info.post("/info", {"type": "userFillsByTime", "user": address,
                                       "startTime": now_ms - 7 * 86_400_000, "aggregateByTime": True}) or []
    except Exception as e:  # noqa: BLE001
        log.warning("fills %s: %s", address, e)
        return {"lastFillMs": None, "fills7d": None, "activeDays7d": None, "checked": False}
    times = [int(f["time"]) for f in fills if f.get("time")]
    return {"lastFillMs": max(times) if times else None, "fills7d": len(times),
            "activeDays7d": len({t // 86_400_000 for t in times}), "checked": True}


def activity_term(act: dict | None, now_ms: int) -> float:
    """0..1: trades on many recent days, and recently."""
    if not act or not act.get("checked"):
        return 0.3  # unknown: neutral-ish
    last = act.get("lastFillMs")
    if not last:
        return 0.0
    hours = (now_ms - last) / 3_600_000
    recency = 1.0 if hours <= 12 else max(0.0, 1 - (hours - 12) / (ACTIVE_HOURS - 12))
    days = min((act.get("activeDays7d") or 0) / 5, 1.0)
    return 0.6 * days + 0.4 * recency


def metrics(row: dict, dd: float | None, act: dict | None = None, now_ms: int | None = None) -> dict:
    w = _windows(row)
    av = float(row.get("accountValue", 0))
    month, week, day, all_time = (w.get(k, {}) for k in ("month", "week", "day", "allTime"))
    turnover = month.get("vlm", 0) / av if av else 1e9
    roi = month.get("roi", 0)

    reasons = []
    if av < MIN_ACCOUNT_USD:
        reasons.append("small account")
    if roi <= 0:
        reasons.append("down this month")
    if roi > MAX_ROI_30D:
        reasons.append("30d return too extreme to trust")
    if all_time.get("pnl", 0) <= 0:
        reasons.append("down all-time")
    if turnover > MAX_MONTH_TURNOVER:
        reasons.append("HFT-like turnover")
    if dd is not None and dd > MAX_DRAWDOWN:
        reasons.append("drawdown too deep")

    now_ms = now_ms or int(time.time() * 1000)
    last = (act or {}).get("lastFillMs")
    inactive = bool(act and act.get("checked") and (not last or now_ms - last > ACTIVE_HOURS * 3_600_000))
    return {
        "inactive": inactive,
        "lastFillMs": last,
        "fills7d": (act or {}).get("fills7d"),
        "activeDays7d": (act or {}).get("activeDays7d"),
        "activity": round(activity_term(act, now_ms), 3),
        "weekPnl": week.get("pnl"),
        "address": row["ethAddress"].lower(),
        "name": row.get("displayName"),
        "accountValue": av,
        "roi30d": roi,
        "pnl30d": month.get("pnl"),
        "maxDrawdown30d": dd,
        "turnover30d": turnover,
        "consistency": sum(1 for p in (day, week, month, all_time) if p.get("pnl", 0) > 0) / 4,
        "slipping": bool(reasons),
        "reasons": reasons,
    }


def finalize(infos: list[dict]) -> list[dict]:
    """Score 0-100. Return counts as a percentile among healthy candidates (so a few huge
    numbers can't saturate the scale); drawdown, consistency and account size do the rest."""
    healthy = sorted(i["roi30d"] for i in infos if not i["slipping"])
    n = len(healthy)
    for i in infos:
        if i["slipping"] or not n:
            i["score"] = 0.0
            continue
        roi_pct = sum(1 for r in healthy if r <= i["roi30d"]) / n
        dd = i["maxDrawdown30d"]
        dd_term = 1 - min(dd / MAX_DRAWDOWN, 1.0) if dd is not None else 0.3
        size_term = min(max(math.log10(max(i["accountValue"], 1) / MIN_ACCOUNT_USD) / 2, 0.0), 1.0)
        act = i.get("activity", 0.3)
        i["score"] = round(100 * (0.25 * roi_pct + 0.25 * dd_term + 0.25 * act + 0.15 * i["consistency"]
                                  + 0.10 * size_term), 1)
    return infos


def refresh(hl: HL, testnet: bool, also_check: set[str] | None = None) -> list[dict]:
    """Score the leaderboard. `also_check` = leaders agents already follow, always re-scored."""
    rows = fetch_leaderboard(testnet)
    by_addr = {r["ethAddress"].lower(): r for r in rows}

    prelim = []
    for r in rows:
        m = metrics(r, None)
        if not m["slipping"]:
            # recent winners first: making money this week and today says "still active and winning"
            recent = (m["weekPnl"] or 0) > 0
            prelim.append(((recent, m["consistency"], min(m["roi30d"], MAX_ROI_30D), m["accountValue"]), r))
    prelim.sort(key=lambda x: x[0], reverse=True)

    deep = {r["ethAddress"].lower(): r for _, r in prelim[:DEEP_CHECK]}
    for addr in also_check or set():
        if addr in by_addr:
            deep[addr] = by_addr[addr]

    infos = []
    now_ms = int(time.time() * 1000)
    for addr, r in deep.items():
        act = activity(hl, addr, now_ms)
        time.sleep(CALL_GAP_SECS)
        m = metrics(r, None, act, now_ms)
        if m["inactive"] and addr not in (also_check or set()):
            infos.append(m)  # inactive: skip the drawdown call, it won't be offered anyway
            continue
        dd = max_drawdown(hl, addr)
        time.sleep(CALL_GAP_SECS)
        infos.append(metrics(r, dd, act, now_ms))
    out = finalize(infos)

    # followed leaders that fell off the leaderboard entirely are slipping
    for addr in (also_check or set()) - set(deep):
        out.append({"address": addr, "score": 0.0, "slipping": True, "reasons": ["off leaderboard"]})

    out.sort(key=lambda x: x["score"], reverse=True)
    log.info("scout: %d scored, %d slipping, %d inactive", len(out), sum(1 for o in out if o["slipping"]),
             sum(1 for o in out if o.get("inactive")))
    return out

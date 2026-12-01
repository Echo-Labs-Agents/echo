"""Leader scout: ranks Hyperliquid wallets worth copying.

Pulls the public leaderboard, filters out wallets that can't be copied well, then scores
the rest on return, drawdown, recent trading activity, consistency and size.

Two different flags:
  - "slipping": failed a performance/copyability test (including trading mostly spot or HIP-3, which agents
    can't copy). The copier stops echoing it (sleeve flat), and a stand-in takes the slot.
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
# Agents copy only Hyperliquid's main perp markets. A wallet doing most of its volume in spot or HIP-3 (or
# hedging spot with perps, which looks like ~50% spot) leaves an agent with little to copy, or with only the
# short leg of a hedge: a naked short. Below this share of copyable volume it counts as slipping.
MIN_COPYABLE = 0.55
# Agents enter only on a leader's fresh trades, so a leader is only useful if it opens positions agents can
# copy often enough: fewer new main-perp positions than this in 7 days counts as slipping.
MIN_COPYABLE_OPENS = 10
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


def curve_stats(pnl: list[float], av: list[float]) -> dict:
    """Pure: from a month of PnL history (ignores deposits/withdrawals):
      maxDrawdown  worst fall from a peak, as a share of the account at the time
      steadiness   share of steps where PnL rose (of the steps where it moved): a smooth climb scores
                   high, one lucky spike after weeks of bleeding scores low
    Both None when the history is too sparse to trust."""
    if len(pnl) < MIN_HISTORY_POINTS or not av:
        return {"maxDrawdown": None, "steadiness": None}
    base = max(av[0], 1.0)
    peak, worst = pnl[0], 0.0
    for p in pnl:
        peak = max(peak, p)
        worst = max(worst, (peak - p) / (base + max(peak, 0.0)))
    steps = [b - a for a, b in zip(pnl, pnl[1:]) if abs(b - a) > 1e-9]
    steady = sum(1 for d in steps if d > 0) / len(steps) if steps else None
    return {"maxDrawdown": worst, "steadiness": steady}


def portfolio(hl: HL, address: str) -> dict:
    try:
        periods = dict(hl.info.post("/info", {"type": "portfolio", "user": address}))
        month = periods.get("month") or {}
        pnl = [float(v) for _, v in month.get("pnlHistory", [])]
        av = [float(v) for _, v in month.get("accountValueHistory", [])]
        return curve_stats(pnl, av)
    except Exception as e:  # noqa: BLE001
        log.warning("portfolio %s: %s", address, e)
        return {"maxDrawdown": None, "steadiness": None}


def max_drawdown(hl: HL, address: str) -> float | None:
    """30-day max drawdown (see curve_stats)."""
    return portfolio(hl, address)["maxDrawdown"]


# What a leader trades, by volume. Agents copy Hyperliquid's main perp markets only:
# HIP-3 markets ("xyz:TSLA", "io:PRL") and spot ("@107", "PURR/USDC") are never copied.
MAJORS = {"BTC", "ETH", "SOL"}
MEMES = {"DOGE", "PEPE", "WIF", "BONK", "FARTCOIN", "PENGU", "POPCAT", "MEW", "TRUMP", "SPX", "PUMP", "PURR", "BRETT",
         "MOODENG", "GOAT", "PNUT", "SHIB", "FLOKI", "NEIRO", "NEIROETH", "MOG", "TURBO", "CHILLGUY", "VINE", "JELLY",
         "MELANIA", "FWOG", "BOME", "MEME", "DOOD", "LAUNCHCOIN", "USELESS", "FARTBOY"}
KINDS = ("majors", "hype", "memes", "alts", "hip3", "spot")


def market_kind(coin: str) -> str:
    c = str(coin or "")
    if c.startswith("@") or "/" in c:
        return "spot"
    if ":" in c:
        return "hip3"
    base = c[1:] if len(c) > 1 and c[0] == "k" and c[1:].isupper() else c   # kPEPE, kBONK…
    if base in MAJORS:
        return "majors"
    if base == "HYPE":
        return "hype"
    if base in MEMES:
        return "memes"
    return "alts"


def market_profile(fills: list[dict]) -> dict | None:
    """Share of volume by kind of market, plus the most-traded coins (spot left out of the coin list)."""
    by_coin: dict[str, float] = {}
    for f in fills:
        try:
            usd = float(f["px"]) * float(f["sz"])
        except (KeyError, TypeError, ValueError):
            continue
        by_coin[f.get("coin")] = by_coin.get(f.get("coin"), 0.0) + usd
    total = sum(by_coin.values())
    if total <= 0:
        return None
    kinds = dict.fromkeys(KINDS, 0.0)
    for c, v in by_coin.items():
        kinds[market_kind(c)] += v / total
    top = [c for c, _ in sorted(by_coin.items(), key=lambda kv: -kv[1]) if market_kind(c) != "spot"][:4]
    return {"kinds": {k: round(v, 3) for k, v in kinds.items() if v >= 0.005}, "top": top,
            "copyable": round(1 - kinds["hip3"] - kinds["spot"], 3)}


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
    open_fills = [f for f in fills if str(f.get("dir", "")).startswith("Open") and f.get("px") and f.get("sz")]
    opens = sorted(float(f["px"]) * float(f["sz"]) for f in open_fills)
    copyable_opens = sum(1 for f in open_fills if market_kind(f.get("coin")) not in ("spot", "hip3"))
    return {"lastFillMs": max(times) if times else None, "fills7d": len(times),
            "activeDays7d": len({t // 86_400_000 for t in times}), "checked": True,
            "opens7d": len(opens), "copyableOpens7d": copyable_opens,
            "medianOpenUsd": opens[len(opens) // 2] if opens else None,
            "markets": market_profile(fills)}


COPYABLE_FRACTION = 0.10  # a leader whose typical entry is >=10% of its account maps to real orders on small sleeves


def copyability_term(median_open_usd: float | None, account_value: float) -> float:
    """0..1: how big the leader's typical entry is next to its account. An agent's sleeve copies that
    fraction, so a leader nibbling 0.5% at a time turns into orders under Hyperliquid's $10 minimum
    (skipped) on agent-sized sleeves, while one entering with 10%+ copies cleanly."""
    if not median_open_usd or account_value <= 0:
        return 0.4  # unknown: neutral-ish
    return min(median_open_usd / account_value / COPYABLE_FRACTION, 1.0)


def copy_term(stats: dict | None) -> float:
    """0..1 from what copying this leader actually made agents (leader_perf). 0.5 = no data / break-even;
    +/-1% of copied volume moves it to the ends."""
    if not stats or stats.get("trades", 0) < 3:
        return 0.5
    return min(max(0.5 + stats.get("ratio", 0) / 0.02, 0.0), 1.0)


def turnover_factor(turnover: float) -> float:
    """1 below 150x monthly turnover, falling to 0.7 at the HFT cutoff: fast churn is the hardest to copy with lag."""
    return 1 - 0.3 * min(max(turnover - 150, 0) / (MAX_MONTH_TURNOVER - 150), 1.0)


def activity_term(act: dict | None, now_ms: int) -> float:
    """0..1: trades on many recent days, recently, and opens plenty of positions agents can copy."""
    if not act or not act.get("checked"):
        return 0.3  # unknown: neutral-ish
    last = act.get("lastFillMs")
    if not last:
        return 0.0
    hours = (now_ms - last) / 3_600_000
    recency = 1.0 if hours <= 12 else max(0.0, 1 - (hours - 12) / (ACTIVE_HOURS - 12))
    days = min((act.get("activeDays7d") or 0) / 5, 1.0)
    opens = act.get("copyableOpens7d")
    if opens is None:
        return 0.6 * days + 0.4 * recency
    return 0.35 * days + 0.25 * recency + 0.4 * min(opens / 60, 1.0)


def metrics(row: dict, dd: float | None, act: dict | None = None, now_ms: int | None = None,
            steadiness: float | None = None, copy: dict | None = None) -> dict:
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
    markets = (act or {}).get("markets")
    if markets and markets.get("copyable") is not None and markets["copyable"] < MIN_COPYABLE:
        reasons.append("mostly spot or HIP-3: agents can't copy most of it")
    copy_opens = (act or {}).get("copyableOpens7d")
    if act and act.get("checked") and copy_opens is not None and copy_opens < MIN_COPYABLE_OPENS:
        reasons.append(f"under {MIN_COPYABLE_OPENS} new trades a week that agents can copy")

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
        "steadiness": steadiness,
        "opens7d": (act or {}).get("opens7d"),
        "copyableOpens7d": (act or {}).get("copyableOpens7d"),
        "markets": (act or {}).get("markets"),
        "copyability": round(copyability_term((act or {}).get("medianOpenUsd"), av), 3),
        "copied": copy,
        "slipping": bool(reasons),
        "reasons": reasons,
    }


WEIGHTS = {"roi": 0.18, "drawdown": 0.18, "activity": 0.20, "consistency": 0.10, "steadiness": 0.10,
           "copyability": 0.10, "copied": 0.10, "size": 0.04}


def finalize(infos: list[dict]) -> list[dict]:
    """Score 0-100. Return counts as a percentile among healthy candidates (so a few huge numbers can't
    saturate the scale). The rest is about whether copying it works: shallow drawdowns, a steady climb,
    trading often, entries big enough to copy, and how agents' copies of it actually did. Very high
    turnover is marked down."""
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
        steady = i.get("steadiness")
        terms = {
            "roi": roi_pct, "drawdown": dd_term, "activity": i.get("activity", 0.3),
            "consistency": i["consistency"], "steadiness": 0.4 if steady is None else steady,
            "copyability": i.get("copyability", 0.4), "copied": copy_term(i.get("copied")), "size": size_term,
        }
        raw = sum(WEIGHTS[k] * v for k, v in terms.items()) * turnover_factor(i.get("turnover30d", 0))
        i["score"] = round(100 * raw, 1)
    return infos


def refresh(hl: HL, testnet: bool, also_check: set[str] | None = None,
            copy_stats: dict[str, dict] | None = None) -> list[dict]:
    """Score the leaderboard. `also_check` = leaders agents already follow, always re-scored.
    `copy_stats` = leader -> how agents' copies of it did (leader_perf), folded into the score."""
    copy_stats = copy_stats or {}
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
        m = metrics(r, None, act, now_ms, copy=copy_stats.get(addr))
        if m["inactive"] and addr not in (also_check or set()):
            infos.append(m)  # inactive: skip the drawdown call, it won't be offered anyway
            continue
        curve = portfolio(hl, addr)
        time.sleep(CALL_GAP_SECS)
        infos.append(metrics(r, curve["maxDrawdown"], act, now_ms, curve["steadiness"], copy_stats.get(addr)))
    out = finalize(infos)

    # followed leaders that fell off the leaderboard entirely are slipping
    for addr in (also_check or set()) - set(deep):
        out.append({"address": addr, "score": 0.0, "slipping": True, "reasons": ["off leaderboard"]})

    out.sort(key=lambda x: x["score"], reverse=True)
    log.info("scout: %d scored, %d slipping, %d inactive", len(out), sum(1 for o in out if o["slipping"]),
             sum(1 for o in out if o.get("inactive")))
    return out

"""Leader scorecard: how each leader's trades actually went once agents copied them.

A leader can look great on the leaderboard and still lose money for the agents copying it (it scalps
moves too small to survive the copy lag, or its edge is in timing agents can't match). This module
measures that directly, from the agents' own fills:

  1. Attribution. Each agent's fills are walked per coin as position "episodes" (flat -> open -> flat).
     An episode belongs to the leaders whose same-coin, same-side fills came in the 2 minutes before the
     agent's opening/adding fills. Its result is the closed PnL minus fees. Episodes with no matching
     leader fill (from before fresh-only copying, or opened on resize) go to "_unmatched" and count
     against nobody. Only closed episodes count.
  2. Bench. A leader whose copied trades lost money over enough trades (BENCH_MIN_TRADES, at least
     BENCH_MIN_LOSS_USD and BENCH_MIN_LOSS_RATIO of copied volume) is benched for BENCH_DAYS (twice
     as long if it's been benched before). Benched leaders count as slipping: agents stop copying them.
     After the bench ends, results count again from the release time, so old losses can't re-bench it.
  3. Stand-ins. An agent whose leader is slipping or benched copies a stand-in in that slot instead of
     going flat: the best-scored healthy leader it doesn't already follow, preferring ones whose copied
     trades are positive. When the original recovers, the agent goes back to it. Deployers can turn
     stand-ins off in their agent controls ("standIns").

The pure functions are unit-tested; LeaderPerf wraps Hyperliquid and the database, on its own thread.
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("leader_perf")

MATCH_WINDOW_MS = 120_000
LOOKBACK_DAYS = 14
BENCH_MIN_TRADES = 6
BENCH_MIN_LOSS_USD = 1.0
BENCH_MIN_LOSS_RATIO = 0.004     # lost at least 0.4% of copied volume (fees are ~0.05%)
BENCH_DAYS = 7
STANDIN_MIN_SCORE = 40.0
STANDIN_SPREAD = 2  # agents per trader before stand-ins move on to the next-best one (so one bad call doesn't hit every agent)
RUN_EVERY_SECS = 3600
CALL_GAP_SECS = 2.5
UNMATCHED = "_unmatched"
EPS = 1e-9


def _f(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def _sign(x: float) -> int:
    return 0 if abs(x) < EPS else (1 if x > 0 else -1)


def episodes(agent_fills: list[dict], leader_fills: dict[str, list[dict]]) -> list[dict]:
    """Pure: closed position episodes from one agent's perp fills.

    agent_fills: Hyperliquid fills (coin, px, sz, side B/A, time, startPosition, closedPnl, fee).
    leader_fills: leader address -> that leader's fills (coin, side, time).
    Returns [{coin, leaders: [addr] or ["_unmatched"], pnl, volume, opened, closed}].
    """
    idx: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for addr, fills in leader_fills.items():
        for f in fills:
            idx.setdefault((f["coin"], f["side"]), []).append((int(f["time"]), addr.lower()))

    def matched(coin: str, side: str, t: int) -> set[str]:
        return {a for lt, a in idx.get((coin, side), ()) if t - MATCH_WINDOW_MS <= lt <= t}

    out: list[dict] = []
    by_coin: dict[str, list[dict]] = {}
    for f in agent_fills:
        by_coin.setdefault(f["coin"], []).append(f)
    for coin, fills in by_coin.items():
        fills.sort(key=lambda f: (int(f["time"]), _f(f.get("tid"))))
        ep: dict | None = None
        for f in fills:
            t, px, sz = int(f["time"]), _f(f["px"]), _f(f["sz"])
            sign = 1 if f["side"] == "B" else -1
            start = _f(f.get("startPosition"))
            end = start + sign * sz
            if ep is None:
                # the first fill we see may continue a position opened before the window: still tracked,
                # but its leaders are only the ones we can see adding to it
                ep = {"coin": coin, "leaders": set(), "pnl": 0.0, "volume": 0.0, "opened": t}
            opening = _sign(start) == 0 or _sign(start) == sign  # opens or adds
            if opening:
                ep["leaders"] |= matched(coin, f["side"], t)
            ep["pnl"] += _f(f.get("closedPnl")) - _f(f.get("fee"))
            ep["volume"] += px * sz
            flipped = _sign(start) != 0 and _sign(end) not in (0, _sign(start))
            if _sign(end) == 0 or flipped:
                if _sign(start) != 0:  # a real close (not a zero-size open)
                    ep["closed"] = t
                    ep["leaders"] = sorted(ep["leaders"]) or [UNMATCHED]
                    out.append(ep)
                ep = None
                if flipped:  # the rest of the fill opens the other way
                    ep = {"coin": coin, "leaders": matched(coin, f["side"], t), "pnl": 0.0, "volume": 0.0,
                          "opened": t}
    return out


def windows(entries: list[int], gap_ms: int = 3_600_000) -> list[tuple[int, int]]:
    """Pure: [t - 2min, t] around each entry time, merged when they're within gap_ms of each other."""
    out: list[list[int]] = []
    for t in sorted(entries):
        lo = t - MATCH_WINDOW_MS
        if out and lo <= out[-1][1] + gap_ms:
            out[-1][1] = max(out[-1][1], t)
        else:
            out.append([lo, t])
    return [(lo, hi) for lo, hi in out]


def aggregate(eps: list[dict], cutoff_ms: dict[str, int] | None = None, default_cutoff_ms: int = 0) -> dict[str, dict]:
    """Pure: per-leader copied-trade stats. An episode with several leaders splits its result between them.
    cutoff_ms: leader -> only episodes closed at/after this count (e.g. since its last bench ended)."""
    cutoff_ms = cutoff_ms or {}
    out: dict[str, dict] = {}
    for e in eps:
        n = len(e["leaders"])
        for addr in e["leaders"]:
            if e["closed"] < max(default_cutoff_ms, cutoff_ms.get(addr, 0)):
                continue
            s = out.setdefault(addr, {"trades": 0.0, "wins": 0.0, "pnl": 0.0, "volume": 0.0})
            s["trades"] += 1 / n
            s["wins"] += (1 / n) if e["pnl"] > 0 else 0.0
            s["pnl"] += e["pnl"] / n
            s["volume"] += e["volume"] / n
    for s in out.values():
        s["ratio"] = s["pnl"] / s["volume"] if s["volume"] else 0.0
        s["winRate"] = s["wins"] / s["trades"] if s["trades"] else 0.0
        for k in ("trades", "wins"):
            s[k] = round(s[k], 2)
        s["pnl"], s["volume"] = round(s["pnl"], 4), round(s["volume"], 2)
        s["ratio"], s["winRate"] = round(s["ratio"], 5), round(s["winRate"], 3)
    return out


def should_bench(stats: dict | None) -> bool:
    """Pure: copied trades lost enough, over enough trades, to stop copying this leader for a while."""
    if not stats:
        return False
    return (stats["trades"] >= BENCH_MIN_TRADES and stats["pnl"] <= -BENCH_MIN_LOSS_USD
            and stats["ratio"] <= -BENCH_MIN_LOSS_RATIO)


def bench_days(prev: dict | None) -> int:
    """Twice as long for a leader that's been benched before."""
    return BENCH_DAYS * 2 if prev else BENCH_DAYS


def pick_standin(candidates: list[dict], exclude: set[str], copy_stats: dict[str, dict],
                 load: dict[str, int] | None = None) -> str | None:
    """Pure: the stand-in for one slot. candidates: healthy, active leaders best score first (scout rows).
    Leaders whose copied trades lose money go last; ones scoring under STANDIN_MIN_SCORE are skipped. load:
    how many agents already copy each trader; a trader copied by STANDIN_SPREAD or more goes behind the
    less-copied ones, so stand-ins spread across traders instead of every agent piling into the top one."""
    load = load or {}
    pool = [c for c in candidates
            if c["address"] not in exclude and (c.get("score") or 0) >= STANDIN_MIN_SCORE]
    if not pool:
        return None

    def key(c):
        s = copy_stats.get(c["address"])
        losing = bool(s and s["trades"] >= 3 and s["pnl"] < 0)
        return (losing, load.get(c["address"], 0) // STANDIN_SPREAD, -(c.get("score") or 0))
    return sorted(pool, key=key)[0]["address"]


def plan_standins(agents: list[dict], unhealthy: set[str], candidates: list[dict], current: dict[int, dict[str, str]],
                  copy_stats: dict[str, dict]) -> tuple[dict[int, dict[str, str]], list[tuple[int, str]]]:
    """Pure: which stand-ins to set and which to clear.

    agents: [{id, leaders, standIns (bool)}] for live agents. current: agent -> {leader: standin}.
    Returns (set: agent -> {leader: standin}, clear: [(agent, leader)]). A current stand-in is kept while
    it stays healthy and isn't copied by more than STANDIN_SPREAD agents; a slot goes back to its leader once
    the leader is healthy again. Agents' own healthy leaders count toward how many agents copy a trader.
    """
    healthy = {c["address"] for c in candidates}
    to_set: dict[int, dict[str, str]] = {}
    clear: list[tuple[int, str]] = []
    load: dict[str, int] = {}
    for a in agents:
        for l in {x.lower() for x in a["leaders"]} - unhealthy:
            load[l] = load.get(l, 0) + 1
    for a in sorted(agents, key=lambda x: x["id"]):
        mine = current.get(a["id"], {})
        leaders = [l.lower() for l in a["leaders"]]
        if not a.get("standIns", True):
            clear += [(a["id"], l) for l in mine]
            continue
        for l in mine:
            if l not in leaders or l not in unhealthy:
                clear.append((a["id"], l))
        taken = set(leaders)
        keep: dict[str, str] = {}
        for l in leaders:
            s = mine.get(l)
            if l in unhealthy and s and s in healthy and s not in taken and load.get(s, 0) < STANDIN_SPREAD:
                keep[l] = s
                taken.add(s)
                load[s] = load.get(s, 0) + 1
        for l in leaders:
            if l not in unhealthy or l in keep:
                continue
            s = pick_standin(candidates, taken, copy_stats, load)
            if s:
                keep[l] = s
                taken.add(s)
                load[s] = load.get(s, 0) + 1
                if mine.get(l) != s:
                    to_set.setdefault(a["id"], {})[l] = s
            elif l in mine:
                clear.append((a["id"], l))
    return to_set, sorted(set(clear))


def effective_leaders(leaders: list[str], unhealthy: set[str], standins: dict[str, str], enabled: bool = True) -> list[str]:
    """Pure: who an agent actually copies. Healthy leaders as-is; an unhealthy one is replaced by its
    stand-in (if any, healthy, and not a duplicate) or dropped."""
    out: list[str] = []
    for l in (x.lower() for x in leaders):
        if l not in unhealthy:
            if l not in out:
                out.append(l)
            continue
        s = standins.get(l) if enabled else None
        if s and s not in unhealthy and s not in out and s not in (x.lower() for x in leaders):
            out.append(s)
    return out


class LeaderPerf:
    def __init__(self, hl, copier, db, feed=None, now=time.time, sleep=time.sleep):
        self.hl, self.copier, self.db, self.feed = hl, copier, db, feed
        self.now, self.sleep = now, sleep
        self.stats: dict[str, dict] = {}       # leader -> copied-trade stats (since its cutoff)
        self.updated = 0
        self._lock = threading.Lock()
        self._plan_lock = threading.Lock()  # stand-ins get re-planned from several threads

    def _fills(self, user: str, since_ms: int, until_ms: int | None = None, pages: int = 6) -> tuple[list[dict], int | None]:
        """Perp fills from since_ms on, paging forward (2000 per call). Returns (fills, resume_ms): resume_ms
        is where it stopped when it ran out of pages before reaching until_ms, else None."""
        out: list[dict] = []
        start = int(since_ms)
        resume = None
        for i in range(pages):
            req = {"type": "userFillsByTime", "user": user, "startTime": start, "aggregateByTime": True}
            if until_ms:
                req["endTime"] = int(until_ms)
            batch = self.hl.info.post("/info", req) or []
            self.sleep(CALL_GAP_SECS)
            out += batch
            if len(batch) < 2000:
                break
            start = max(int(f["time"]) for f in batch) + 1
            if i == pages - 1:
                resume = start
        return [f for f in out if not str(f.get("coin", "")).startswith("@")], resume

    def _leader_fills(self, user: str, entries: list[int], until_ms: int) -> list[dict]:
        """A leader's fills around the agents' entries. Most leaders fit in a few pages for the whole span;
        for a very busy one, the rest is fetched only in windows around the entries."""
        got, resume = self._fills(user, min(entries) - MATCH_WINDOW_MS, until_ms, pages=4)
        if resume is None:
            return got
        for lo, hi in windows([t for t in entries if t >= resume]):
            more, _ = self._fills(user, lo, hi, pages=1)
            got += more
        return got

    def collect(self) -> list[dict]:
        """All agents' closed episodes over the lookback, with their leaders (and stand-ins) attributed."""
        now_ms = int(self.now() * 1000)
        since = now_ms - LOOKBACK_DAYS * 86_400_000
        standins = self.db.standins()
        agent_fills: dict[int, list[dict]] = {}
        wanted: dict[str, set[str]] = {}       # leader -> coins some agent of theirs traded
        entries: dict[str, list[int]] = {}     # leader -> times agents copying it opened or added
        followers: dict[int, set[str]] = {}
        for a in list(self.copier.agents.values()):
            if a.status == "Retired" or not int(a.vault, 16):
                continue
            try:
                mine, _ = self._fills(a.vault, since, pages=10)
            except Exception as e:  # noqa: BLE001
                log.warning("fills agent %s: %s", a.id, e)
                continue
            if not mine:
                continue
            agent_fills[a.id] = mine
            ls = {l.lower() for l in a.leaders} | set(standins.get(a.id, {}).values())
            followers[a.id] = ls
            opens = [int(f["time"]) for f in mine if str(f.get("dir", "")).startswith("Open")
                     or _sign(_f(f.get("startPosition"))) == 0] or [int(f["time"]) for f in mine]
            for l in ls:
                wanted.setdefault(l, set()).update(f["coin"] for f in mine)
                entries.setdefault(l, []).extend(opens)
        leader_fills: dict[str, list[dict]] = {}
        for l, coins in wanted.items():
            try:
                got = self._leader_fills(l, entries[l], now_ms)
                leader_fills[l] = [f for f in got if f["coin"] in coins]
            except Exception as e:  # noqa: BLE001
                log.warning("fills leader %s: %s", l, e)
        eps: list[dict] = []
        for agent_id, mine in agent_fills.items():
            for e in episodes(mine, {l: leader_fills.get(l, []) for l in followers[agent_id]}):
                e["agentId"] = agent_id
                eps.append(e)
        return eps

    def run(self) -> None:
        eps = self.collect()
        benches = self.db.bench_rows()
        cutoffs = {a: int(b["until"]) * 1000 for a, b in benches.items()}  # results count fresh after a bench
        stats = aggregate(eps, cutoffs)
        stats.pop(UNMATCHED, None)
        with self._lock:
            self.stats, self.updated = stats, int(self.now() * 1000)
        self.apply(stats, benches)
        log.info("leader scorecard: %d episodes, %d leaders scored, %d benched", len(eps), len(stats),
                 len(self.db.benched()))

    def apply(self, stats: dict[str, dict], benches: dict[str, dict]) -> None:
        now = self.now()
        active = self.db.benched(now)
        for addr, s in stats.items():
            if addr in active or not should_bench(s):
                continue
            days = bench_days(benches.get(addr))
            reason = f"copied trades lost ${-s['pnl']:.2f} over {s['trades']:g} trades"
            self.db.bench_leader(addr, int(now + days * 86400), reason, s, now)
            log.info("benched leader %s for %dd: %s", addr, days, reason)
            self._broadcast({"type": "benched", "leader": addr, "days": days, "reason": reason, **s})
        self.refresh_standins(stats)

    def refresh_standins(self, stats: dict[str, dict] | None = None) -> bool:
        """Re-plan stand-ins for every live agent. Returns True when anything changed."""
        with self._plan_lock:
            return self._refresh_standins(self.stats if stats is None else stats)

    def _refresh_standins(self, stats: dict[str, dict]) -> bool:
        unhealthy = self.db.slipping(self.now())
        candidates = self.db.top_leaders(100)
        agents = []
        for a in list(self.copier.agents.values()):
            if a.status not in ("Live", "Stopped"):
                continue
            ctl = self.copier.controls.get(a.id)
            agents.append({"id": a.id, "leaders": a.leaders, "standIns": ctl.get("standIns", True)})
        current = self.db.standins()
        to_set, clear = plan_standins(agents, unhealthy, candidates, current, stats)
        for agent_id, leader in clear:
            self.db.clear_standin(agent_id, leader)
        for agent_id, m in to_set.items():
            for leader, s in m.items():
                self.db.set_standin(agent_id, leader, s)
                a = self.copier.agents.get(agent_id)
                log.info("agent %s: %s stands in for %s", agent_id, s, leader)
                self._broadcast({"type": "standin", "agentId": agent_id, "name": a.name if a else None,
                                 "leader": leader, "standin": s})
        changed = bool(to_set or clear)
        if changed:
            self.copier.rewire()
        return changed

    def _broadcast(self, event: dict) -> None:
        event = {**event, "time": int(self.now() * 1000)}
        try:
            self.db.push_feed(event)
            if self.feed:
                self.feed.broadcast(event)
        except Exception:  # noqa: BLE001
            log.exception("feed event")

    def view(self) -> dict:
        with self._lock:
            return {"updated": self.updated, "leaders": dict(self.stats)}

    def loop(self, every: float = RUN_EVERY_SECS) -> None:
        self.sleep(120)  # let the copier and scout settle first
        while True:
            try:
                self.run()
            except Exception:  # noqa: BLE001
                log.exception("leader scorecard failed")
            self.sleep(every)

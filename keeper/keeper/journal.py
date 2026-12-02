"""The lab journal: every paper trade (copy experiments and AI traders) with what was known when it opened and how
it went, plus "shadows" of trades real agents skipped and what the price did afterwards.

The point is a training set for the real agents. Every feature here is one a live agent could also see at the
moment it decides (the trader's score, how far price is from the trader's entry, copy lag, funding, the day's move,
liquidity, time of day, ...), so a rule or filter learned on paper can be run live. Nothing is ever deleted.

  lab_journal  one row per paper position: features at open, MAE/MFE while open, outcome at close
  lab_shadow   a signal a live agent skipped (e.g. price already too far from the trader's entry), with the price
               1h, 4h and 24h later, to measure whether skipping it was right
"""
from __future__ import annotations

import json
import logging
import threading
import time

log = logging.getLogger("journal")

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT, agent TEXT, variant TEXT,
  coin TEXT, side TEXT, opened INTEGER, closed INTEGER, entry REAL, exit REAL, size_usd REAL, lev REAL, pnl REAL,
  pnl_pct REAL, hold_min REAL, mae_pct REAL, mfe_pct REAL, open_reason TEXT, close_reason TEXT, features TEXT,
  status TEXT);
CREATE INDEX IF NOT EXISTS lab_journal_src ON lab_journal(source, status, closed);
CREATE TABLE IF NOT EXISTS lab_shadow (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, source TEXT, agent TEXT,
  coin TEXT, side TEXT, px REAL, reason TEXT, features TEXT, px_1h REAL, px_4h REAL, px_24h REAL);
CREATE INDEX IF NOT EXISTS lab_shadow_ts ON lab_shadow(ts);
"""

# numeric features the summary ranks (bucketed into thirds); categorical ones are grouped as they are
NUMERIC = ["entry_dist_pct", "lag_s", "leader_score", "leader_exposure", "funding_1h_pct", "chg24h_pct", "chg4h_pct",
           "chg1h_pct", "vol24h_musd", "oi_musd", "premium_pct", "hour_utc", "lev", "stop_dist_pct", "target_dist_pct"]
CATEGORICAL = ["source", "coin", "side", "tier", "tp", "mult", "join", "style", "open_reason", "close_reason", "weekday"]


class Journal:
    def __init__(self, db, hl, now=time.time):
        self.db, self.hl, self.now = db, hl, now
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                self.db.x(stmt)
        self._lock = threading.Lock()
        self._open: dict[tuple, dict] = {}
        self._ctx: tuple[float, dict] | None = None
        self._last_flush = 0.0
        self._last_shadow = 0.0
        for r in self.db.q("SELECT id, source, agent, coin, side, entry, mae_pct, mfe_pct FROM lab_journal WHERE status='open'"):
            self._open[(r["source"], r["agent"], r["coin"])] = {"id": r["id"], "entry": r["entry"], "long": r["side"] == "long",
                                                               "mae": r["mae_pct"] or 0.0, "mfe": r["mfe_pct"] or 0.0}

    # ------------------------------------------------------------ market context, as a live agent would see it
    def ctx(self, coin: str) -> dict:
        try:
            if not self._ctx or self.now() - self._ctx[0] > 60:
                meta, ctxs = self.hl.info.meta_and_asset_ctxs()
                self._ctx = (self.now(), {u["name"]: c for u, c in zip(meta["universe"], ctxs)})
            c = self._ctx[1].get(coin) or {}
            mark, prev = float(c.get("markPx") or 0), float(c.get("prevDayPx") or 0)
            return {"chg24h_pct": round((mark / prev - 1) * 100, 3) if prev else None,
                    "funding_1h_pct": round(float(c.get("funding") or 0) * 100, 5),
                    "oi_musd": round(float(c.get("openInterest") or 0) * mark / 1e6, 3),
                    "vol24h_musd": round(float(c.get("dayNtlVlm") or 0) / 1e6, 3),
                    "premium_pct": round(float(c.get("premium") or 0) * 100, 4)}
        except Exception as e:  # noqa: BLE001
            log.warning("journal market context: %s", e)
            return {}

    def _time_feats(self) -> dict:
        t = time.gmtime(self.now())
        return {"hour_utc": t.tm_hour, "weekday": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][t.tm_wday]}

    # ------------------------------------------------------------ positions
    def open(self, source: str, agent: str, variant: str, coin: str, long: bool, entry: float, size_usd: float,
             lev: float | None, reason: str, feats: dict | None = None) -> None:
        f = {**self.ctx(coin), **self._time_feats(), **(feats or {})}
        if lev is not None:
            f["lev"] = round(lev, 3)
        with self._lock:
            key = (source, agent, coin)
            if key in self._open:
                return   # already journaled (an add to the same position)
            cur = self.db.x("INSERT INTO lab_journal(source, agent, variant, coin, side, opened, entry, size_usd, lev, "
                            "open_reason, features, status, mae_pct, mfe_pct) VALUES(?,?,?,?,?,?,?,?,?,?,?,'open',0,0)",
                            (source, agent, variant, coin, "long" if long else "short", int(self.now() * 1000), entry,
                             round(size_usd, 2), lev, reason, json.dumps(f)))
            rid = getattr(cur, "lastrowid", None) or self.db.q("SELECT MAX(id) id FROM lab_journal")[0]["id"]
            self._open[key] = {"id": rid, "entry": entry, "long": long, "mae": 0.0, "mfe": 0.0}

    def annotate(self, source: str, agent: str, coin: str, extra: dict) -> None:
        o = self._open.get((source, agent, coin))
        if not o:
            return
        r = self.db.q("SELECT features FROM lab_journal WHERE id=?", (o["id"],))
        if r:
            self.db.x("UPDATE lab_journal SET features=? WHERE id=?", (json.dumps({**json.loads(r[0]["features"] or "{}"), **extra}), o["id"]))

    def mark(self, source: str, agent: str, coin: str, px: float) -> None:
        """Track the worst (MAE) and best (MFE) unrealized move, in % of entry, while the position is open."""
        o = self._open.get((source, agent, coin))
        if not o or not px or not o["entry"]:
            return
        move = (px / o["entry"] - 1) * 100 * (1 if o["long"] else -1)
        o["mae"], o["mfe"] = min(o["mae"], move), max(o["mfe"], move)

    def close(self, source: str, agent: str, coin: str, exit_px: float, pnl: float, reason: str) -> None:
        with self._lock:
            o = self._open.pop((source, agent, coin), None)
        if not o:
            return
        self.mark(source, agent, coin, exit_px)
        r = self.db.q("SELECT opened, size_usd FROM lab_journal WHERE id=?", (o["id"],))
        if not r:
            return
        now_ms = int(self.now() * 1000)
        move = (exit_px / o["entry"] - 1) * 100 * (1 if o["long"] else -1) if o["entry"] else 0.0
        self.db.x("UPDATE lab_journal SET closed=?, exit=?, pnl=?, pnl_pct=?, hold_min=?, mae_pct=?, mfe_pct=?, "
                  "close_reason=?, status='closed' WHERE id=?",
                  (now_ms, exit_px, round(pnl, 4), round(move, 4), round((now_ms - r[0]["opened"]) / 60000, 2),
                   round(min(o["mae"], move), 4), round(max(o["mfe"], move), 4), reason, o["id"]))

    def flush(self) -> None:
        """Persist MAE/MFE of open positions now and then, so a restart keeps them."""
        if self.now() - self._last_flush < 300:
            return
        self._last_flush = self.now()
        for o in list(self._open.values()):
            self.db.x("UPDATE lab_journal SET mae_pct=?, mfe_pct=? WHERE id=?", (round(o["mae"], 4), round(o["mfe"], 4), o["id"]))

    # ------------------------------------------------------------ shadows: skipped live signals
    def shadow(self, source: str, agent: str, coin: str, buy: bool, px: float | None, reason: str, feats: dict | None = None) -> None:
        if not px:
            return
        f = {**self.ctx(coin), **self._time_feats(), **(feats or {})}
        self.db.x("INSERT INTO lab_shadow(ts, source, agent, coin, side, px, reason, features) VALUES(?,?,?,?,?,?,?,?)",
                  (int(self.now()), source, str(agent), coin, "long" if buy else "short", px, reason, json.dumps(f)))

    def fill_shadows(self, mids: dict) -> None:
        """Record the price 1h / 4h / 24h after each skipped signal (checked every few minutes, so ±5 min)."""
        if self.now() - self._last_shadow < 240:
            return
        self._last_shadow = now = self.now()
        for col, age in (("px_1h", 3600), ("px_4h", 14400), ("px_24h", 86400)):
            for r in self.db.q(f"SELECT id, coin FROM lab_shadow WHERE {col} IS NULL AND ts<=? AND ts>? LIMIT 500",
                               (int(now - age), int(now - age - 3 * 86400))):
                if mids.get(r["coin"]):
                    self.db.x(f"UPDATE lab_shadow SET {col}=? WHERE id=?", (mids[r["coin"]], r["id"]))

    def loop(self) -> None:
        while True:
            try:
                self.flush()
                self.fill_shadows(self.hl.mids())
            except Exception:  # noqa: BLE001
                log.exception("journal loop")
            time.sleep(60)

    def start(self) -> None:
        threading.Thread(target=self.loop, name="lab-journal", daemon=True).start()

    # ------------------------------------------------------------ reading it back
    def rows(self, source: str | None = None, limit: int = 1000, status: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM lab_journal WHERE 1=1", []
        if source:
            q += " AND source=?"; args.append(source)
        if status:
            q += " AND status=?"; args.append(status)
        q += " ORDER BY id DESC LIMIT ?"; args.append(max(1, min(5000, int(limit))))
        out = []
        for r in self.db.q(q, tuple(args)):
            d = dict(r)
            d["features"] = json.loads(d.get("features") or "{}")
            out.append(d)
        return out

    def summary(self, source: str | None = None, min_n: int = 5) -> dict:
        """Which recorded features separate winning paper trades from losing ones. For each feature: the trades split
        into thirds (numbers) or groups (categories), with count, win rate and average move, ranked by how far apart
        the best and worst bucket's average is. Small samples are flagged, not hidden."""
        rows = [r for r in self.rows(source, 5000, "closed") if r.get("pnl_pct") is not None]
        flat = [{**r["features"], **{k: r[k] for k in ("source", "coin", "side", "open_reason", "close_reason", "lev",
                                                          "hold_min", "mae_pct", "mfe_pct")}, "_y": r["pnl_pct"], "_win": (r["pnl"] or 0) > 0}
                for r in rows]

        def stats(group):
            n = len(group)
            return {"n": n, "winRatePct": round(100 * sum(g["_win"] for g in group) / n, 1) if n else None,
                    "avgMovePct": round(sum(g["_y"] for g in group) / n, 3) if n else None}

        feats = []
        for k in NUMERIC:
            vals = sorted(f[k] for f in flat if isinstance(f.get(k), (int, float)))
            if len(vals) < 3 * min_n:
                continue
            cuts = [vals[len(vals) // 3], vals[2 * len(vals) // 3]]
            buckets = {f"low (<{cuts[0]:g})": [], f"mid ({cuts[0]:g}–{cuts[1]:g})": [], f"high (≥{cuts[1]:g})": []}
            names = list(buckets)
            for f in flat:
                v = f.get(k)
                if isinstance(v, (int, float)):
                    buckets[names[0] if v < cuts[0] else names[1] if v < cuts[1] else names[2]].append(f)
            feats.append((k, "number", {b: stats(g) for b, g in buckets.items()}))
        for k in CATEGORICAL:
            groups: dict = {}
            for f in flat:
                if f.get(k) is not None:
                    groups.setdefault(str(f[k]), []).append(f)
            groups = {g: v for g, v in groups.items() if len(v) >= min_n}
            if len(groups) >= 2:
                feats.append((k, "category", {g: stats(v) for g, v in sorted(groups.items(), key=lambda x: -len(x[1]))[:12]}))
        ranked = []
        for k, kind, b in feats:
            avgs = [s["avgMovePct"] for s in b.values() if s["n"] >= min_n]
            if len(avgs) >= 2:
                ranked.append({"feature": k, "kind": kind, "spreadPct": round(max(avgs) - min(avgs), 3), "buckets": b})
        ranked.sort(key=lambda x: -x["spreadPct"])

        sh = []
        for r in self.db.q("SELECT reason, side, px, px_1h, px_4h, px_24h FROM lab_shadow WHERE px_1h IS NOT NULL"):
            sgn = 1 if r["side"] == "long" else -1
            sh.append({"reason": r["reason"], **{h: (r[c] / r["px"] - 1) * 100 * sgn if r[c] else None
                                                for h, c in (("1h", "px_1h"), ("4h", "px_4h"), ("24h", "px_24h"))}})
        shadows = {}
        for reason in sorted({s["reason"] for s in sh}):
            g = [s for s in sh if s["reason"] == reason]
            shadows[reason] = {h: ({"n": len(v), "avgMovePct": round(sum(v) / len(v), 3),
                                    "wouldHaveWonPct": round(100 * sum(x > 0 for x in v) / len(v), 1)} if v else None)
                               for h in ("1h", "4h", "24h") for v in [[s[h] for s in g if s[h] is not None]]}
        return {"trades": len(rows), "open": len(self._open), "features": ranked, "skippedSignals": shadows,
                "note": "avgMovePct = the price move in the trade's direction, entry to exit (before fees); for skipped "
                        "signals, the move in the trader's direction after the skip (positive = skipping missed a gain). "
                        "Buckets under " + str(min_n) + " trades aren't ranked; early numbers are noisy."}

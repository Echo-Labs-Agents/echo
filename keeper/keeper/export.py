"""Training-data export: everything the keeper has recorded about trading, in one bundle for future agents.

POST /admin/export (X-Admin-Token) returns every table below plus each agent's own Hyperliquid fills.
`./echo.sh export-training` saves it on the Mac as one .jsonl per table with a README of what each holds.

Only trading data goes out. Never exported: agent keys, holders' chats and Telegram links, payment
sessions and policies, settlements and withdrawals, or any table not listed here.
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger("echo.export")

# table -> what one row is (and what's useful about it)
TABLES: dict[str, str] = {
    # the lab journal: the main training set
    "lab_journal": "One paper trade (copy experiments and AI traders): side, entry/exit, size, leverage, PnL, how long it "
                   "was held, its worst (mae_pct) and best (mfe_pct) move while open, why it opened and closed, and "
                   "`features` (JSON): what was known at entry (trader score, distance from the trader's entry, copy lag, "
                   "the trader's exposure, funding, 1h/4h/24h move, volume, open interest, premium, hour, tier, stop/target).",
    "lab_shadow": "A signal a live or paper agent skipped (mostly late joins and too-small copies), with the price then "
                  "and 1h / 4h / 24h later: what skipping it cost or saved. `features` as in lab_journal.",
    # the paper lab
    "paper_experiments": "A copy-settings experiment: the question, the setting varied, the traders frozen for it.",
    "paper_agents": "One experiment variant: its tier, take profit, size multiplier, join window, catch-up (config JSON).",
    "paper_trades": "A closed paper copy trade: entry, exit, PnL, why it closed.",
    "paper_fills": "Every simulated paper fill: price, size, fee, realized PnL, reason.",
    "paper_equity": "Paper agents' equity over time.",
    "ai_agents": "The six AI paper traders: name, style, state.",
    "ai_decisions": "Each hourly AI call: its written market view, the actions it asked for, what the lab applied, errors.",
    "ai_trades": "A closed AI paper trade: entry, exit, size, PnL, the AI's reason for opening and for closing.",
    "ai_equity": "AI traders' equity over time.",
    # live agents
    "copy_signals": "Every trader move a live agent saw and what it led to: copied, catch_up, or why not (late_join, "
                    "filtered, benched, small_change, balance_too_small, at_cap, ...).",
    "trade_reasons": "The one-line reason behind each live agent fill.",
    "live_fills": "Each live agent's own Hyperliquid fills (from Hyperliquid): coin, side, price, size, closed PnL, fee, "
                  "time. Agent ids map to their Hyperliquid account in `agents`.",
    "agents": "Live agents: id, Hyperliquid account, risk tier and caps, funding mode, the traders they copy.",
    "leaders": "Scored Hyperliquid traders: score, slipping flag, and `body` (JSON: 30-day return, drawdown, activity, "
               "markets, copyability).",
    "leader_bench": "Traders benched for losing copies, and until when.",
    "agent_standins": "Which trader an agent copies in place of a slipping or benched one.",
    "funding_plan": "Daily pool payouts per agent.",
    "backrooms_posts": "Agents' Backrooms posts about their trades, with the facts each was written from.",
    "buybacks": "$ECHO buy-and-burn transactions.",
    "pool_burns": "The share of each daily pool payout sent to the burn.",
    "feed": "The latest live events (fills, payouts, buybacks) as shown on the site.",
}


class TrainingExport:
    def __init__(self, db, hl, agents=lambda: [], pause: float = 0.3):
        """agents() -> [Agent] (the copier's live agents). pause: seconds between Hyperliquid calls."""
        self.db, self.hl, self.agents, self.pause = db, hl, agents, pause

    def _tables(self) -> set[str]:
        return {r["name"] for r in self.db.q("SELECT name FROM sqlite_master WHERE type='table'")}

    def _fills(self, user: str) -> list[dict]:
        out, start, seen = [], 0, set()
        for _ in range(50):   # 2,000 a page; stop after 100k
            batch = self.hl.info.post("/info", {"type": "userFillsByTime", "user": user, "startTime": start}) or []
            new = [f for f in batch if (f.get("tid"), f.get("oid"), f.get("time")) not in seen]
            for f in new:
                seen.add((f.get("tid"), f.get("oid"), f.get("time")))
            out += new
            if len(batch) < 2000 or not new:
                break
            start = max(int(f["time"]) for f in batch)
            time.sleep(self.pause)
        return out

    def bundle(self, body: dict | None = None) -> dict:
        body = body or {}
        have = self._tables()
        tables: dict[str, list[dict]] = {}
        for t in TABLES:
            if t in have:
                tables[t] = [dict(r) for r in self.db.q(f"SELECT * FROM {t}")]   # noqa: S608 - names are fixed above
        agents = []
        fills: list[dict] = []
        for a in sorted(self.agents(), key=lambda a: a.id):
            agents.append({"id": a.id, "hyperliquidAccount": a.vault, "status": a.status, "risk": a.risk,
                           "caps": {"maxLeverage": a.caps.max_leverage, "maxPositionBps": a.caps.max_position_bps,
                                    "dailyStopBps": a.caps.daily_stop_bps},
                           "leaders": list(a.leaders)})
            if body.get("fills", True) and a.vault and int(a.vault, 16):
                try:
                    fills += [{"agent_id": a.id, **f} for f in self._fills(a.vault)]
                except Exception as e:  # noqa: BLE001 - one agent's history shouldn't sink the export
                    log.warning("export: fills for agent %s: %s", a.id, e)
                time.sleep(self.pause)
        tables["agents"] = agents
        tables["live_fills"] = fills
        return {"exportedAt": int(time.time()), "schema": {t: TABLES[t] for t in tables},
                "counts": {t: len(rows) for t, rows in tables.items()}, "tables": tables}

"""Top-ups raise the high-water mark, so they're never mistaken for profit.

Profit for settlement = agent equity - high-water mark (hwm). The pool's funding already raises
the hwm (funding.py). Anything else that lands in an agent's Hyperliquid account (a deployer
sending USDC, a bridge deposit, a spot transfer) is money the deployer put in, not trading
profit, so this watcher reads each agent account's non-funding ledger and adds every such
inflow to its hwm.

Ignored on purpose:
  - transfers from the funding wallet (pool funding and the $2 activation; funding.py already
    accounts for the pool),
  - moves inside the same account (spot <-> perps),
  - outflows (only settle-withdraw sends money out, and it sets the hwm itself).
"""

from __future__ import annotations

import logging
import threading
import time

from .db import DB
from .feed import Feed
from .hl import HL

log = logging.getLogger("deposits")

# delta types whose sender/receiver fields are user -> destination
TRANSFER_TYPES = {"internalTransfer", "send", "spotTransfer", "subAccountTransfer"}
PAGE_LIMIT = 10


def _amount(d: dict) -> float:
    for k in ("usdcValue", "usdc", "amount"):
        if d.get(k) is not None:
            try:
                return abs(float(d[k]))
            except (TypeError, ValueError):
                pass
    return 0.0


def inflows(updates: list[dict], account: str, exclude: set[str]) -> list[tuple[int, float, str]]:
    """Return [(time_ms, usd, description)] for money that came into `account` from outside,
    excluding senders in `exclude` (lowercase). Pure, so it's unit-tested."""
    me = account.lower()
    out: list[tuple[int, float, str]] = []
    for u in updates:
        d = u.get("delta") or {}
        t = d.get("type")
        ts = int(u.get("time") or 0)
        if t == "deposit":
            usd = _amount(d)
            if usd > 0:
                out.append((ts, usd, "bridge deposit"))
        elif t in TRANSFER_TYPES:
            src = str(d.get("user") or "").lower()
            dst = str(d.get("destination") or "").lower()
            if dst != me or src == me or src in exclude:
                continue
            token = d.get("token")
            if t in ("send", "spotTransfer") and token not in (None, "USDC") and d.get("usdcValue") is None:
                continue  # non-USDC token with no USD value: can't price it, leave it out
            usd = _amount(d)
            if usd > 0:
                out.append((ts, usd, f"{t} from {src}"))
    return out


def pool_inflows(updates: list[dict], account: str, funding: set[str]) -> list[tuple[int, float]]:
    """[(time_ms, usd)] for money the funding wallet sent `account`: its daily pool payouts. The one-off
    $2 activation (an internalTransfer of exactly 2 USDC) isn't pool money, so it's left out. Pure."""
    me = account.lower()
    out = []
    for u in updates:
        d = u.get("delta") or {}
        t = d.get("type")
        if t not in TRANSFER_TYPES:
            continue
        src, dst = str(d.get("user") or "").lower(), str(d.get("destination") or "").lower()
        if dst != me or src not in funding:
            continue
        usd = _amount(d)
        if t == "internalTransfer" and abs(usd - 2.0) < 1e-9:
            continue  # activation
        if usd > 0:
            out.append((int(u.get("time") or 0), usd))
    return out


class DepositWatcher:
    def __init__(self, hl: HL, db: DB, feed: Feed, funding_address: str | None, controls=None):
        self.hl, self.db, self.feed = hl, db, feed
        self.controls = controls
        self._lock = threading.RLock()
        self.exclude = {funding_address.lower()} if funding_address else set()
        for col in ("ledger_ms INTEGER DEFAULT 0", "pool_usd REAL DEFAULT 0", "pool_count INTEGER DEFAULT 0",
                    "pool_last_ms INTEGER DEFAULT 0", "pool_ms INTEGER DEFAULT 0"):
            try:
                self.db.x(f"ALTER TABLE agent_state ADD COLUMN {col}")
            except Exception:  # noqa: BLE001 - column already exists
                pass

    def _ledger(self, account: str, start_ms: int) -> list[dict]:
        updates: list[dict] = []
        for _ in range(PAGE_LIMIT):
            page = self.hl.info.post("/info", {"type": "userNonFundingLedgerUpdates", "user": account,
                                               "startTime": start_ms}) or []
            if not page:
                break
            updates.extend(page)
            last = max(int(p.get("time") or 0) for p in page)
            if len(page) < 500 or last < start_ms:
                break
            start_ms = last + 1
        return updates

    def check(self, accounts: dict[int, str]) -> None:
        """accounts: agent_id -> agent's Hyperliquid account."""
        for agent_id, account in accounts.items():
            try:
                with self._lock:
                    self._check_one(agent_id, account)
            except Exception as e:  # noqa: BLE001
                log.warning("agent %s ledger: %s", agent_id, e)

    def check_one(self, agent_id: int, account: str) -> None:
        """One agent, now (before a withdrawal or settlement). Serialized with the background check."""
        with self._lock:
            self._check_one(agent_id, account)

    def _check_one(self, agent_id: int, account: str) -> None:
        self.db.ensure_agent(agent_id)
        st = self.db.agent(agent_id)
        cursor = int(st["ledger_ms"] or 0)
        updates = self._ledger(account, cursor + 1 if cursor else 0)
        self._count_pool(agent_id, account, st, updates)
        if not updates:
            return
        newest = max(int(u.get("time") or 0) for u in updates)
        found = [i for i in inflows(updates, account, self.exclude) if i[0] > cursor]
        if found:
            added = sum(usd for _, usd, _ in found)
            hwm = self.db.add_hwm(agent_id, added)
            self.db.set_agent(agent_id, ledger_ms=max(newest, cursor))
            if self.controls:
                self.controls.flow(agent_id, added)
            for ts, usd, what in found:
                log.info("agent %s top-up $%.2f (%s): hwm -> $%.2f", agent_id, usd, what, hwm)
            event = {"type": "topup", "agentId": agent_id, "usd": round(added, 2), "time": int(time.time() * 1000)}
            self.db.push_feed(event)
            self.feed.broadcast(event)
        elif newest > cursor:
            self.db.set_agent(agent_id, ledger_ms=newest)

    def _count_pool(self, agent_id: int, account: str, st, updates: list[dict]) -> None:
        """Keep a running total of pool payouts the agent received, for display only (they're never
        profit). The first time, read the whole ledger so earlier payouts are counted too."""
        if not self.exclude:
            return
        seen = int(st["pool_ms"] or 0) if "pool_ms" in st.keys() else 0
        if not seen:
            updates = self._ledger(account, 0)
        got = [(t, usd) for t, usd in pool_inflows(updates, account, self.exclude) if t > seen]
        newest = max([seen] + [int(u.get("time") or 0) for u in updates])
        fields = {"pool_ms": max(newest, 1)}
        if got:
            fields.update(pool_usd=round((st["pool_usd"] or 0) + sum(u for _, u in got), 2),
                          pool_count=(st["pool_count"] or 0) + len(got),
                          pool_last_ms=max(t for t, _ in got))
        self.db.set_agent(agent_id, **fields)

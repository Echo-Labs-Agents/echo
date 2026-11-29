"""Automatic withdrawals for own-funds agents.

Only own-funds agents' account keys (which CAN move funds) are given to the keeper, in
HL_ACCOUNT_KEYS; pool agents' keys stay offline. A withdrawal is signed by the agent's deployer
and always pays out to that same deployer's Hyperliquid account; nothing in the request can
change the destination.

Before paying out, the 20% fee on profit since the last settlement goes to the buyback and dev
wallets (10% each), so withdrawing can't skip the fee.
"""

from __future__ import annotations

import logging
import threading
import time

from eth_account import Account
from hyperliquid.exchange import Exchange

from .controls import Controls
from .db import DB
from .feed import Feed
from .hl import HL, action_ok
from .modes import Modes
from .sizing import withdraw_plan

log = logging.getLogger("withdraw")
MIN_WITHDRAW_USD = 1.0


class Withdrawer:
    def __init__(self, hl: HL, db: DB, feed: Feed, controls: Controls, modes: Modes,
                 account_keys: dict[str, str], buyback_wallet: str, dev_wallet: str, dry_run: bool):
        self.hl, self.db, self.feed, self.controls, self.modes = hl, db, feed, controls, modes
        self.keys = {k.lower(): v for k, v in account_keys.items()}
        self.buyback, self.dev = buyback_wallet, dev_wallet
        self.dry_run = dry_run
        self._lock = threading.Lock()
        # refresh(agent_id, account): pick up top-ups the deposit watcher hasn't seen yet, so a deposit
        # made just before a withdrawal or fee settlement is never charged as profit
        self.refresh = None

    def _refresh(self, agent) -> None:
        if not self.refresh:
            return
        try:
            self.refresh(agent.id, agent.vault)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"couldn't check recent deposits, try again: {e}") from e

    def enabled(self, account: str) -> bool:
        return bool(account) and account.lower() in self.keys and bool(self.buyback) and bool(self.dev)

    def _ex(self, account: str) -> Exchange:
        return Exchange(Account.from_key(self.keys[account.lower()]), self.hl.url)

    def withdraw(self, agent, requested: float | None, signed_ms: int) -> dict:
        """agent: chain.Agent (own mode). requested None = everything that's free."""
        account = agent.vault
        if not self.enabled(account):
            raise ValueError("withdrawals aren't switched on for this agent yet; try again shortly")
        with self._lock:
            if signed_ms and self.modes and signed_ms <= self.modes.last_withdraw_ms(agent.id):
                raise ValueError("already handled a newer withdrawal")  # checked under the lock: no double pay
            self._refresh(agent)
            book = self.hl.book(account)
            free = self.hl.withdrawable(account)
            st = self.db.agent(agent.id)
            plan = withdraw_plan(book.account_value, st["hwm_usd"] if st else None, free, requested)
            if plan["amount"] < MIN_WITHDRAW_USD:
                msg = "nothing free to withdraw" if free < MIN_WITHDRAW_USD else "less than $1 left after the fee"
                if book.positions:
                    msg += ": funds are tied up in open positions (pause the agent to close them first)"
                raise ValueError(msg)
            log.info("agent %s withdraw: $%.2f to %s, fee $%.2f (free $%.2f)", agent.id, plan["amount"],
                     agent.deployer, plan["fee"], free)
            if self.dry_run:
                return {**plan, "dryRun": True}
            ex = self._ex(account)
            paid_fee = 0.0
            for to, usd in ((self.buyback, plan["buyback"]), (self.dev, plan["dev"])):
                if usd >= 0.01:
                    r = ex.usd_transfer(usd, to)
                    if not action_ok(r):
                        self._fee_only(agent, book.account_value, paid_fee, signed_ms, r)
                        raise RuntimeError(f"fee transfer failed: {r}")
                    paid_fee += usd
            r = ex.usd_transfer(plan["amount"], agent.deployer)
            if not action_ok(r):
                self._fee_only(agent, book.account_value, paid_fee, signed_ms, r)
                raise RuntimeError(f"withdrawal failed: {r}")
            self.db.set_agent(agent.id, hwm_usd=plan["new_hwm"])
            if self.controls:
                self.controls.flow(agent.id, -(paid_fee + plan["amount"]))
            self._record(agent, plan["amount"], paid_fee, signed_ms, "sent", "")
            event = {"type": "withdrawn", "agentId": agent.id, "name": agent.name, "usd": plan["amount"],
                     "fee": paid_fee, "time": int(time.time() * 1000)}
            self.db.push_feed(event)
            self.feed.broadcast(event)
            return plan

    def settle_fee(self, agent, min_profit: float) -> dict:
        """Charge the 20% fee on new profit without paying anything out (the daily settlement for
        own-funds agents). Runs under the same lock as withdrawals, so the two can never both charge."""
        account = agent.vault
        if not self.enabled(account):
            return {"handled": False, "reason": "keeper has no key for this agent"}
        with self._lock:
            self._refresh(agent)
            book = self.hl.book(account)
            st = self.db.agent(agent.id)
            hwm = st["hwm_usd"] if st else None
            if hwm is None or book.account_value - hwm < max(min_profit, 5):
                return {"handled": True, "fee": 0.0, "equity": book.account_value, "hwm": hwm}
            free = self.hl.withdrawable(account)
            plan = withdraw_plan(book.account_value, hwm, free, 0)
            if plan["fee"] > free:
                return {"handled": True, "fee": 0.0, "reason": "fee is more than the free balance; tries again later"}
            if self.dry_run:
                return {"handled": True, **plan, "dryRun": True}
            ex = self._ex(account)
            paid = 0.0
            for to, usd in ((self.buyback, plan["buyback"]), (self.dev, plan["dev"])):
                if usd >= 0.01:
                    r = ex.usd_transfer(usd, to)
                    if not action_ok(r):
                        self._fee_only(agent, book.account_value, paid, 0, r)
                        raise RuntimeError(f"fee transfer failed: {r}")
                    paid += usd
            self.db.set_agent(agent.id, hwm_usd=plan["new_hwm"])
            if self.controls:
                self.controls.flow(agent.id, -paid)
            self._record(agent, 0, paid, 0, "fee", "")
            log.info("agent %s: settled fee $%.2f on own-funds profit", agent.id, paid)
            return {"handled": True, **plan}

    def _fee_only(self, agent, equity: float, paid_fee: float, signed_ms: int, resp) -> None:
        """The payout didn't go out. If some fee did, that profit is settled: move the mark up to match.
        If none did, leave the mark alone (a loss must not be written off by a failed attempt)."""
        if paid_fee <= 0:
            return
        self.db.set_agent(agent.id, hwm_usd=equity - paid_fee)
        if self.controls:
            self.controls.flow(agent.id, -paid_fee)
        self._record(agent, 0, paid_fee, signed_ms, "failed", str(resp))

    def _record(self, agent, amount: float, fee: float, signed_ms: int, status: str, detail: str) -> None:
        self.db.x("INSERT INTO withdrawals(agent_id, amount_usd, fee_usd, to_address, signed_ms, created, status, detail) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (agent.id, amount, fee, agent.deployer.lower(), signed_ms, int(time.time()), status, detail))


class SettledReports:
    """The Mac withdrew profit and reports the agent's new mark (POST /admin/settled). With hwm_from (the
    mark it read), only the change is applied, so a pool payout or top-up that landed in between isn't
    erased. With key, a retried report is applied once."""

    def __init__(self, db: DB, controls: Controls | None):
        self.db, self.controls = db, controls
        self._lock = threading.Lock()
        self.db.x("CREATE TABLE IF NOT EXISTS settled_keys (k TEXT PRIMARY KEY, created INTEGER)")

    def apply(self, body: dict) -> dict:
        agent_id = int(body["agent_id"])
        key = str(body.get("key") or "")
        with self._lock:
            if key and self.db.q("SELECT 1 FROM settled_keys WHERE k=?", (key,)):
                return {"ok": True, "duplicate": True}
            if body.get("hwm_from") is not None:
                new = self.db.add_hwm(agent_id, float(body["hwm_usd"]) - float(body["hwm_from"]))
            else:
                new = float(body["hwm_usd"])
                self.db.set_agent(agent_id, hwm_usd=new)
            if body.get("withdrawn_usd") and self.controls:
                self.controls.flow(agent_id, -float(body["withdrawn_usd"]))
            if key:
                self.db.x("INSERT INTO settled_keys(k, created) VALUES (?, ?)", (key, int(time.time())))
        return {"ok": True, "hwm_usd": new}

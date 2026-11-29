"""30% of each daily pool payout is bought and burned instead of funding agents.

DailyPool.distribute() sends the whole day's HYPE to the funding wallet on Elysium. Right after, the
keeper owes POOL_BURN_BPS (default 30%) of it to the buyback wallet, where the buy-and-burn spends it
through the day like any other buyback money. Agents are funded from the other 70%.

The amount owed is written down per payout (epoch) before anything else happens, and the Enso bridge
always leaves it on Elysium, so a failed or delayed send can never be bridged to agents by mistake.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("poolburn")

BPS = 10_000
SCHEMA = """CREATE TABLE IF NOT EXISTS pool_burns (
    epoch   INTEGER PRIMARY KEY,
    wei     TEXT,
    status  TEXT DEFAULT 'owed',   -- owed -> sent
    tx      TEXT,
    created INTEGER,
    updated INTEGER
)"""
GAS_HEADROOM_WEI = 2 * 10**15


def split(amount_wei: int, bps: int) -> tuple[int, int]:
    """(to agents, to burn) for one payout. Pure."""
    burn = amount_wei * bps // BPS
    return amount_wei - burn, burn


class PoolBurn:
    def __init__(self, db, feed, bps: int, to_address: str | None, w3=None, chain_id: int = 0,
                 funding_key: str | None = None, dry_run: bool = False):
        self.db, self.feed = db, feed
        self.bps = max(0, min(int(bps), BPS)) if to_address else 0
        self.to = to_address
        self.w3, self.chain_id, self.dry_run = w3, chain_id, dry_run
        self.acct = None
        if funding_key:
            from eth_account import Account
            self.acct = Account.from_key(funding_key)
        self.db.x(SCHEMA)

    @property
    def enabled(self) -> bool:
        return self.bps > 0

    def record(self, epoch: int, burn_wei: int) -> None:
        if burn_wei > 0:
            now = int(time.time())
            self.db.x("INSERT OR IGNORE INTO pool_burns(epoch, wei, created, updated) VALUES (?,?,?,?)",
                      (epoch, str(burn_wei), now, now))
            log.info("daily pool epoch %s: %.4f HYPE set aside to buy and burn $ECHO", epoch, burn_wei / 1e18)

    def owed(self) -> int:
        return sum(int(r["wei"]) for r in self.db.q("SELECT wei FROM pool_burns WHERE status='owed'"))

    def pay(self) -> str | None:
        """Send everything owed to the buyback wallet in one transfer."""
        rows = self.db.q("SELECT epoch, wei FROM pool_burns WHERE status='owed' ORDER BY epoch")
        if not rows or not self.acct or not self.w3:
            return None
        value = sum(int(r["wei"]) for r in rows)
        bal = self.w3.eth.get_balance(self.acct.address)
        if bal < value + GAS_HEADROOM_WEI:
            log.warning("pool burn: funding wallet holds %.4f HYPE, owes %.4f to buybacks; waiting",
                        bal / 1e18, value / 1e18)
            return None
        if self.dry_run:
            log.info("DRY_RUN pool burn: would send %.4f HYPE to %s", value / 1e18, self.to)
            return None
        from web3 import Web3
        tx = {"from": self.acct.address, "to": Web3.to_checksum_address(self.to), "value": value,
              "nonce": self.w3.eth.get_transaction_count(self.acct.address, "pending"),
              "chainId": self.chain_id, "gasPrice": self.w3.eth.gas_price}
        tx["gas"] = int(self.w3.eth.estimate_gas(tx) * 1.2)
        signed = self.acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        h = self.w3.eth.send_raw_transaction(raw)
        rcpt = self.w3.eth.wait_for_transaction_receipt(h, timeout=120)
        txh = h.hex() if h.hex().startswith("0x") else "0x" + h.hex()
        if rcpt.status != 1:
            log.error("pool burn transfer reverted: %s", txh)
            return None
        now = int(time.time())
        for r in rows:
            self.db.x("UPDATE pool_burns SET status='sent', tx=?, updated=? WHERE epoch=?", (txh, now, r["epoch"]))
        log.info("pool burn: sent %.4f HYPE to the buyback wallet (%s)", value / 1e18, txh)
        event = {"type": "poolburn", "hype": round(value / 1e18, 4), "tx": txh, "time": now * 1000}
        self.db.push_feed(event)
        self.feed.broadcast(event)
        return txh

    def public(self) -> dict:
        rows = self.db.q("SELECT * FROM pool_burns ORDER BY epoch DESC LIMIT 60")
        return {"enabled": self.enabled, "bps": self.bps,
                "totalHype": round(sum(int(r["wei"]) for r in rows if r["status"] == "sent") / 1e18, 4),
                "owedHype": round(self.owed() / 1e18, 4),
                "payouts": [{"epoch": r["epoch"], "hype": round(int(r["wei"]) / 1e18, 4), "status": r["status"],
                             "tx": r["tx"]} for r in rows]}

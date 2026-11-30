"""$ECHO buy-and-burn, spread through the day.

The UTC day is split into BUYBACK_BUYS_PER_DAY windows (8 = every 3 hours). In each window the keeper buys
once, at a random moment, so buys are small and not predictable. Each buy spends the HYPE in the buyback
wallet on Elysium (pool settlements' 30%) divided by the windows left today, so money that arrives
mid-day is spread over the rest of the day. A little HYPE is kept for gas and dust isn't bought.

Buys go through the EchoBuyback contract, which buys $ECHO from its Uniswap v4 pool and sends every token
to the dead address in the same transaction. Each buy is simulated first; one that would revert isn't sent.
The contract caps each buy and the price move, so a bug here can't overspend.
"""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timezone

log = logging.getLogger("buyback")

WEI = 10**18
MIN_OUT_BUFFER_BPS = 200  # a buy must get at least 98% of the $ECHO it was quoted a moment before
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS buybacks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        day TEXT, created INTEGER, tx TEXT, hype_in TEXT, echo_burned TEXT
    )""",
    "CREATE TABLE IF NOT EXISTS buyback_kv (k TEXT PRIMARY KEY, v TEXT)",
]
BUYBACK_ABI = [
    {"type": "function", "name": "buyAndBurn", "stateMutability": "payable",
     "inputs": [{"name": "minOut", "type": "uint256"}], "outputs": [{"name": "burned", "type": "uint256"}]},
    {"type": "function", "name": "maxPerBuy", "stateMutability": "view", "inputs": [], "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "totalSpent", "stateMutability": "view", "inputs": [], "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "totalBurned", "stateMutability": "view", "inputs": [], "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "event", "name": "BuybackBurned", "anonymous": False, "inputs": [
        {"name": "hypeIn", "type": "uint256", "indexed": False}, {"name": "echoBurned", "type": "uint256", "indexed": False},
        {"name": "refund", "type": "uint256", "indexed": False}, {"name": "priceLimit", "type": "uint160", "indexed": False}]},
]


class ElysiumBuyer:
    """The on-chain side: balance, simulate, send. Separate so the schedule logic is testable."""

    def __init__(self, w3, chain_id: int, key: str, contract: str):
        from eth_account import Account
        from web3 import Web3
        self.w3, self.chain_id = w3, chain_id
        self.acct = Account.from_key(key)
        self.address = self.acct.address
        self.c = w3.eth.contract(address=Web3.to_checksum_address(contract), abi=BUYBACK_ABI)

    def balance(self) -> int:
        return self.w3.eth.get_balance(self.address)

    def gas_cost(self) -> int:
        return 400_000 * self.w3.eth.gas_price

    def simulate(self, value: int) -> int:
        return self.c.functions.buyAndBurn(0).call({"from": self.address, "value": value})

    def max_per_buy(self) -> int:
        """The contract's own cap (immutable). Buys above it would always revert."""
        if not hasattr(self, "_max"):
            self._max = int(self.c.functions.maxPerBuy().call())
        return self._max

    def totals(self) -> tuple[int, int]:
        """(HYPE spent, $ECHO burned) as the contract counts them: every buy, including any the keeper missed."""
        return int(self.c.functions.totalSpent().call()), int(self.c.functions.totalBurned().call())

    def send(self, value: int, min_out: int = 0) -> tuple[str, int, int]:
        fn = self.c.functions.buyAndBurn(min_out)
        tx = fn.build_transaction({"from": self.address, "value": value, "chainId": self.chain_id,
                                   "nonce": self.w3.eth.get_transaction_count(self.address, "pending")})
        tx["gas"] = int(self.w3.eth.estimate_gas(tx) * 1.25)
        signed = self.acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        h = self.w3.eth.send_raw_transaction(raw)
        rcpt = self.w3.eth.wait_for_transaction_receipt(h, timeout=120)
        if rcpt.status != 1:
            raise RuntimeError(f"buyback tx reverted: {h.hex()}")
        ev = self.c.events.BuybackBurned().process_receipt(rcpt)
        hype_in, burned = (ev[0]["args"]["hypeIn"], ev[0]["args"]["echoBurned"]) if ev else (value, 0)
        return h.hex(), hype_in, burned


class Buybacks:
    def __init__(self, db, feed, buyer, *, max_hype: float = 2.0, min_hype: float = 0.02, keep_hype: float = 0.02,
                 buys_per_day: int = 8, dry_run: bool = False, now=time.time, rng=None):
        self.db, self.feed, self.buyer = db, feed, buyer
        self.max_wei, self.min_wei, self.keep_wei = int(max_hype * WEI), int(min_hype * WEI), int(keep_hype * WEI)
        self.slots = max(1, min(48, int(buys_per_day)))
        self.dry_run, self.now = dry_run, now
        self.rng = rng or random.Random()
        self._retry_at = 0.0
        self._sent = False
        for stmt in SCHEMA:
            self.db.x(stmt)

    @property
    def enabled(self) -> bool:
        return self.buyer is not None

    def _get(self, k: str) -> str | None:
        r = self.db.q("SELECT v FROM buyback_kv WHERE k=?", (k,))
        return r[0]["v"] if r else None

    def _put(self, k: str, v: str) -> None:
        self.db.x("INSERT OR REPLACE INTO buyback_kv(k, v) VALUES (?, ?)", (k, v))

    def window(self) -> tuple[str, int, float, float]:
        """(window key, index, start, length) of the buying window we're in now."""
        t = self.now()
        day0 = datetime.fromtimestamp(t, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        length = 86400 / self.slots
        idx = min(self.slots - 1, int((t - day0) // length))
        day = datetime.fromtimestamp(day0, timezone.utc).strftime("%Y-%m-%d")
        return f"{day}#{idx}", idx, day0 + idx * length, length

    def maybe_run(self) -> dict | None:
        """Called every few minutes; buys at most once per window, at a random moment inside it."""
        if not self.enabled:
            return None
        key, idx, start, length = self.window()
        if self._get("done") == key:
            return None
        plan = self._get("plan")
        if not plan or not plan.startswith(key + "|"):
            at = start + self.rng.uniform(0, length * 0.85)   # leave the window's tail for a retry
            self._put("plan", f"{key}|{at:.0f}")
            plan = self._get("plan")
        at = float(plan.split("|")[1])
        if self.now() < at or self.now() < self._retry_at:
            return None
        self._sent = False
        try:
            res = self.run(self.slots - idx)
        except Exception as e:  # noqa: BLE001
            if self._sent:   # it went out: never retry this window
                log.exception("buyback sent but failed afterwards: %s", e)
                self._put("done", key)
                return None
            log.warning("buyback failed before sending, retrying in 15 min: %s", e)
            self._retry_at = self.now() + 900
            return None
        self._put("done", key)
        return res

    def run(self, windows_left: int = 1) -> dict | None:
        bal = self.buyer.balance()
        keep = self.keep_wei + self.buyer.gas_cost()
        cap = self.max_wei
        try:
            cap = min(cap, self.buyer.max_per_buy())
        except Exception as e:  # noqa: BLE001 - older buyer without the read: the keeper cap still applies
            log.debug("maxPerBuy: %s", e)
        avail = max(0, bal - keep)
        # spread what's there over the windows left today, but never below the minimum buy size (so a buy
        # is always worth its gas) and never above the cap: e.g. min 0.5 / max 1 HYPE -> every buy 0.5..1
        amount = min(cap, avail, max(self.min_wei, avail // max(1, windows_left)))
        if avail < self.min_wei or amount <= 0:
            log.info("buyback skipped this window: %.4f HYPE in the wallet, %d window(s) left today",
                     bal / WEI, windows_left)
            return None
        expect = self.buyer.simulate(amount)  # raises if the buy would revert
        if self.dry_run:
            log.info("DRY_RUN buyback: would spend %.4f HYPE to burn ~%.2f $ECHO", amount / WEI, expect / WEI)
            return None
        # the contract's 1% limit is measured from the price when the buy lands; this floor ties it to the
        # price we just quoted, so a price pushed up in between (front-running) makes the buy revert instead
        min_out = expect * (10_000 - MIN_OUT_BUFFER_BPS) // 10_000
        self._sent = True    # set before sending: if send raises after broadcasting, don't buy twice
        tx, hype_in, burned = self.buyer.send(amount, min_out)
        # the buy is done: from here on, nothing may raise (a retry would buy again)
        t = int(self.now())
        event = {"type": "buyback", "hype": round(hype_in / WEI, 4), "echo": round(burned / WEI, 2), "tx": tx,
                 "time": t * 1000}
        try:
            day = datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d")
            self.db.x("INSERT INTO buybacks(day, created, tx, hype_in, echo_burned) VALUES (?,?,?,?,?)",
                      (day, t, tx, str(hype_in), str(burned)))
            self.db.push_feed(event)
            self.feed.broadcast(event)
        except Exception:  # noqa: BLE001
            log.exception("buyback %s went through but couldn't be recorded", tx)
        log.info("buyback: %.4f HYPE -> %.2f $ECHO burned (%s)", hype_in / WEI, burned / WEI, tx)
        return event

    def public(self) -> dict:
        rows = self.db.q("SELECT * FROM buybacks ORDER BY id DESC LIMIT 60")
        total_h = sum(int(r["hype_in"]) for r in self.db.q("SELECT hype_in FROM buybacks"))
        total_e = sum(int(r["echo_burned"]) for r in self.db.q("SELECT echo_burned FROM buybacks"))
        if self.buyer:  # the contract's own counters are the source of truth (cached a minute)
            hit = getattr(self, "_totals", None)
            if not hit or self.now() - hit[0] > 60:
                try:
                    hit = (self.now(), self.buyer.totals())
                    self._totals = hit
                except Exception as e:  # noqa: BLE001
                    log.debug("buyback totals: %s", e)
                    hit = None
            if hit:
                total_h, total_e = max(total_h, hit[1][0]), max(total_e, hit[1][1])
        return {"enabled": self.enabled, "wallet": self.buyer.address if self.buyer else None,
                "contract": self.buyer.c.address if self.buyer else None,
                "totalHype": round(total_h / WEI, 4), "totalEchoBurned": round(total_e / WEI, 2),
                "buys": [{"time": r["created"] * 1000, "tx": r["tx"], "hype": round(int(r["hype_in"]) / WEI, 4),
                          "echo": round(int(r["echo_burned"]) / WEI, 2)} for r in rows]}

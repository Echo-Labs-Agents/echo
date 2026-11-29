"""Automatic agent funding (runs on Railway).

Each day DailyPool.distribute() sends the day's HYPE to the funding wallet on Elysium and
records every active agent's share (AgentFunded events -> funding_plan table).

    Elysium --(Enso fast bridge, automatic if AUTO_BRIDGE; see bridge.py)--> HyperEVM
    HyperEVM --(send to HYPE system address, automatic if AUTO_CORE_DEPOSIT)--> HyperCore spot
    HyperCore spot: sell HYPE -> USDC, move USDC to perps          (automatic)
    usdSend each agent its share, proportional to its HYPE amount  (automatic)

The funding wallet uses the same key on all three chains, so it's one address everywhere.
It only ever holds about one day's pool.
"""

from __future__ import annotations

import logging
import math
import time

from eth_account import Account
from hyperliquid.exchange import Exchange
from web3 import Web3

from .db import DB
from .feed import Feed
from .hl import HL, action_ok, order_ok

log = logging.getLogger("funding")

HYPE_SYSTEM_ADDRESS = "0x2222222222222222222222222222222222222222"  # HyperEVM -> HyperCore HYPE
EVM_GAS_RESERVE_HYPE = 0.01
MIN_SEND_USD = 1.0
SPOT_PAIR = "HYPE/USDC"
ARRIVED_RATIO = 0.95  # bridge fee + gas mean slightly less than the pool lands on HyperCore


def floor_to(x: float, decimals: int) -> float:
    f = 10**decimals
    return math.floor(x * f) / f


class Funder:
    def __init__(self, hl: HL, db: DB, feed: Feed, funding_key: str, slippage: float,
                 hyperevm_rpc: str | None, dry_run: bool, controls=None, modes=None):
        self.hl, self.db, self.feed = hl, db, feed
        self.controls = controls
        self.modes = modes
        self.acct = Account.from_key(funding_key)
        self.address = self.acct.address
        self.ex = Exchange(self.acct, hl.url)
        self.slippage = slippage
        self.dry_run = dry_run
        self.evm = Web3(Web3.HTTPProvider(hyperevm_rpc, request_kwargs={"timeout": 20})) if hyperevm_rpc else None

    # ------------------------------------------------------------ HyperEVM -> HyperCore

    def core_deposit_from_evm(self) -> None:
        """Move bridged HYPE from the funding wallet on HyperEVM to its HyperCore spot balance."""
        if not self.evm:
            return
        bal = self.evm.eth.get_balance(self.address)
        reserve = Web3.to_wei(EVM_GAS_RESERVE_HYPE, "ether")
        if bal <= reserve * 2:
            return
        value = bal - reserve
        log.info("HyperEVM -> HyperCore: %.4f HYPE", value / 1e18)
        if self.dry_run:
            return
        tx = {
            "from": self.address,
            "to": Web3.to_checksum_address(HYPE_SYSTEM_ADDRESS),
            "value": value,
            "nonce": self.evm.eth.get_transaction_count(self.address, "pending"),
            "chainId": self.evm.eth.chain_id,
            "gasPrice": self.evm.eth.gas_price,
        }
        tx["gas"] = int(self.evm.eth.estimate_gas(tx) * 1.2)
        tx["value"] = value - tx["gas"] * tx["gasPrice"]
        signed = self.acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        h = self.evm.eth.send_raw_transaction(raw)
        self.evm.eth.wait_for_transaction_receipt(h, timeout=60)
        log.info("core deposit tx %s", h.hex())

    # ------------------------------------------------------------ main step

    def pending(self) -> list:
        return self.db.q("SELECT * FROM funding_plan WHERE status='pending' ORDER BY epoch, agent_id")

    def _ensure_cols(self) -> None:
        if getattr(self, "_cols_ok", False):
            return
        try:
            self.db.x("ALTER TABLE funding_plan ADD COLUMN usd REAL")
        except Exception:  # noqa: BLE001 - already there
            pass
        self._cols_ok = True

    def run(self, accounts: dict[int, str], retired: set[int] | None = None) -> None:
        """accounts: agent_id -> agent's Hyperliquid account address. retired: agents retired since the
        pool recorded their share; like own-funds agents, their share is carried to the next payout.

        Each row goes pending -> sold (its USDC amount fixed, HYPE already sold) -> funded. A send that
        fails stays 'sold' and is retried from the USDC already in the wallet, so one bad send never
        stalls later payouts or gets the HYPE sold twice."""
        self._ensure_cols()
        self.core_deposit_from_evm()
        retired = retired or set()
        self._send_sold(accounts, retired)

        rows = self.pending()
        if not rows:
            return
        need_hype = sum(int(r["amount_wei"]) for r in rows) / 1e18
        have_hype = self.hl.spot_balance(self.address, "HYPE")
        if have_hype < need_hype * ARRIVED_RATIO:
            log.info("funding waiting: %.4f / %.4f HYPE on HyperCore (bridge pending?)", have_hype, need_hype)
            return

        sell = floor_to(min(have_hype, need_hype), 2)
        log.info("funding: selling %.2f HYPE for %d agents", sell, len(rows))
        if self.dry_run:
            for r in rows:
                log.info("DRY_RUN fund agent %s: %.4f HYPE share", r["agent_id"], int(r["amount_wei"]) / 1e18)
            return

        usdc_before = self.hl.spot_balance(self.address, "USDC")
        resp = self.ex.market_open(SPOT_PAIR, False, sell, None, self.slippage)
        if not order_ok(resp):
            log.error("HYPE sell failed: %s", resp)
            return
        time.sleep(2)
        usdc = floor_to(self.hl.spot_balance(self.address, "USDC") - usdc_before, 2)
        if usdc <= 0:
            log.error("sold HYPE but no USDC showed up")
            return
        resp = self.ex.usd_class_transfer(usdc, True)
        if not action_ok(resp):
            log.error("spot -> perp transfer failed: %s", resp)
            return

        own = self.modes.own_ids() if self.modes else set()
        out = own | retired
        total_wei = sum(int(r["amount_wei"]) for r in rows)
        carried_in = self.modes.carry() if self.modes else 0.0
        pool_rows = [r for r in rows if r["agent_id"] not in out and accounts.get(r["agent_id"])]
        pool_wei = sum(int(r["amount_wei"]) for r in pool_rows)
        budget = usdc * pool_wei / total_wei + carried_in if pool_wei else 0.0  # what pool agents get today
        shares = {r["agent_id"]: floor_to(budget * int(r["amount_wei"]) / pool_wei, 2) for r in pool_rows}
        # fix every row's outcome before sending anything
        paying = 0.0
        for r in rows:
            agent_id, usd = r["agent_id"], shares.get(r["agent_id"], 0.0)
            if agent_id in out:
                log.info("agent %s is %s: its pool share is carried to the next payout", agent_id,
                         "own-funds" if agent_id in own else "retired")
                status = "carried"
            elif usd < MIN_SEND_USD:
                log.warning("agent %s: skipped (account=%s, $%.2f), carried to the next payout", agent_id,
                            accounts.get(agent_id), usd)
                status, usd = "skipped", 0.0
            else:
                status = "sold"
                paying += usd
            self.db.x("UPDATE funding_plan SET status=?, usd=? WHERE epoch=? AND agent_id=?",
                      (status, usd, r["epoch"], agent_id))
        if self.modes:
            # whatever isn't paid out today stays in the funding wallet for pool agents next time
            self.modes.set_carry(usdc + carried_in - paying)
        self._send_sold(accounts, retired)

    def _send_sold(self, accounts: dict[int, str], retired: set[int]) -> None:
        for r in self.db.q("SELECT * FROM funding_plan WHERE status='sold' ORDER BY epoch, agent_id"):
            agent_id, usd = r["agent_id"], float(r["usd"] or 0)
            account = accounts.get(agent_id)
            if agent_id in retired or not account:
                # retired after its share was priced: hand the USDC back to the carry
                self.db.x("UPDATE funding_plan SET status='carried' WHERE epoch=? AND agent_id=?", (r["epoch"], agent_id))
                if self.modes:
                    self.modes.set_carry(self.modes.carry() + usd)
                continue
            if self.dry_run:
                continue
            resp = self.ex.usd_transfer(usd, account)
            if not action_ok(resp):
                log.error("send to agent %s failed (retrying next check): %s", agent_id, resp)
                continue
            self.db.x("UPDATE funding_plan SET status='funded' WHERE epoch=? AND agent_id=?", (r["epoch"], agent_id))
            self.db.add_hwm(agent_id, usd)
            if self.controls:
                self.controls.flow(agent_id, usd)
            event = {"type": "funded", "agentId": agent_id, "usd": usd, "time": int(time.time() * 1000)}
            self.db.push_feed(event)
            self.feed.broadcast(event)
            log.info("funded agent %s with $%.2f", agent_id, usd)

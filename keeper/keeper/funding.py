"""Automatic agent funding (runs on Railway).

Each day DailyPool.distribute() sends the day's HYPE to the funding wallet on Elysium and
records every active agent's share (AgentFunded events -> funding_plan table).

    Elysium --(Enso fast bridge, automatic if AUTO_BRIDGE; see bridge.py)--> HyperEVM
    HyperEVM --(send to HYPE system address, automatic if AUTO_CORE_DEPOSIT)--> HyperCore spot
    HyperCore spot: sell HYPE -> USDC, move USDC to perps          (automatic)
    usdSend each agent its share, proportional to its HYPE amount  (automatic)
    ...except the dip-buy % its deployer set aside: that part goes to the agent's SPOT balance
    (spotSend), where dipbuy.py spends it on HYPE/KNTQ dips. Spot USDC isn't trading equity on the
    classic accounts agents use, so it never feeds the copier, the high-water mark or the daily stop.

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
MIN_DIP_USD = 1.0  # smaller dip shares just go to trading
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
        for col in ("usd REAL", "dip_usd REAL DEFAULT 0", "dip_status TEXT DEFAULT ''"):
            try:
                self.db.x(f"ALTER TABLE funding_plan ADD COLUMN {col}")
            except Exception:  # noqa: BLE001 - already there
                pass
        self._cols_ok = True

    def _dip_share(self, agent_id: int, account: str | None, usd: float) -> float:
        """How much of this payout goes to the agent's dip bucket (fixed when the row is priced, so retries
        send exactly the same split). Only classic accounts: on unified ones spot USDC IS trading equity."""
        if not self.controls or not account:
            return 0.0
        d = (self.controls.get(agent_id) or {}).get("dip") or {}
        if not d.get("on") or not d.get("pct"):
            return 0.0
        dip = floor_to(usd * min(float(d["pct"]), 50.0) / 100, 2)
        if dip < MIN_DIP_USD:
            return 0.0
        try:
            if self.hl.abstraction(account) != "disabled":
                log.info("agent %s: unified account, dip share stays in trading", agent_id)
                return 0.0
        except Exception:  # noqa: BLE001 - can't tell: play safe
            return 0.0
        return dip

    def _usdc_token(self) -> str:
        if not getattr(self, "_usdc", None):
            tok = next(t for t in self.hl.info.spot_meta()["tokens"] if t["name"] == "USDC")
            self._usdc = f"USDC:{tok['tokenId']}"
        return self._usdc

    def _send_dip(self, agent_id: int, account: str, dip: float) -> bool:
        """USDC from the funding wallet to the agent's spot balance. Safe to retry: it only moves what
        spot is short of from perps, so a retry after a half-done attempt never moves it twice."""
        have = self.hl.spot_balance(self.address, "USDC")
        if have < dip:
            need = math.ceil((dip - have) * 100) / 100
            r = self.ex.usd_class_transfer(need, False)
            if not action_ok(r):
                log.error("agent %s dip share: perps -> spot refused: %s", agent_id, r)
                return False
            time.sleep(1)
        r = self.ex.spot_transfer(dip, account, self._usdc_token())
        if not action_ok(r):
            log.error("agent %s dip share: spot send failed (retrying next check): %s", agent_id, r)
            return False
        return True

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
            dip = self._dip_share(agent_id, accounts.get(agent_id), usd) if status == "sold" else 0.0
            self.db.x("UPDATE funding_plan SET status=?, usd=?, dip_usd=?, dip_status='' WHERE epoch=? AND agent_id=?",
                      (status, usd, dip, r["epoch"], agent_id))
        if self.modes:
            # whatever isn't paid out today stays in the funding wallet for pool agents next time
            self.modes.set_carry(usdc + carried_in - paying)
        self._send_sold(accounts, retired)

    def _send_sold(self, accounts: dict[int, str], retired: set[int]) -> None:
        self._ensure_cols()
        for r in self.db.q("SELECT * FROM funding_plan WHERE status='sold' ORDER BY epoch, agent_id"):
            agent_id, usd = r["agent_id"], float(r["usd"] or 0)
            dip = float(r["dip_usd"] or 0)
            dip_sent = (r["dip_status"] or "") == "sent"
            account = accounts.get(agent_id)
            if agent_id in retired or not account:
                # retired after its share was priced: hand what it hasn't received back to the carry
                self.db.x("UPDATE funding_plan SET status='carried' WHERE epoch=? AND agent_id=?", (r["epoch"], agent_id))
                if self.modes:
                    self.modes.set_carry(self.modes.carry() + usd - (dip if dip_sent else 0.0))
                continue
            if self.dry_run:
                continue
            if dip > 0 and not dip_sent:
                if not self._send_dip(agent_id, account, dip):
                    continue
                self.db.x("UPDATE funding_plan SET dip_status='sent' WHERE epoch=? AND agent_id=?", (r["epoch"], agent_id))
                self.db.dip_credit(agent_id, dip, received=True)
                log.info("agent %s: $%.2f of its pool share to its dip bucket", agent_id, dip)
            trade = round(usd - dip, 2)
            if trade >= 0.01:
                resp = self.ex.usd_transfer(trade, account)
                if not action_ok(resp):
                    log.error("send to agent %s failed (retrying next check): %s", agent_id, resp)
                    continue
            self.db.x("UPDATE funding_plan SET status='funded' WHERE epoch=? AND agent_id=?", (r["epoch"], agent_id))
            # only the trading part is trading equity: the dip part sits in spot, outside the profit split
            self.db.add_hwm(agent_id, trade)
            if self.controls:
                self.controls.flow(agent_id, trade)
            event = {"type": "funded", "agentId": agent_id, "usd": usd, "time": int(time.time() * 1000)}
            if dip > 0:
                event["dipUsd"] = dip
            self.db.push_feed(event)
            self.feed.broadcast(event)
            log.info("funded agent %s with $%.2f", agent_id, usd)

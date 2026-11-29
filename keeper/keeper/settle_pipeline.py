"""Automatic settlement, run on your Mac (./echo.sh settle-auto), never on Railway.

Pool agents' withdrawal keys stay on your Mac, so this runs there on a schedule (launchd, hourly). Each run
moves every unfinished batch forward as far as it can and saves where it got to, so a Mac that sleeps
mid-way just carries on next time. Once per UTC day it also starts new batches.

Two lanes, the same route:

  settle   pool agents' new profit (>= MIN_PROFIT_USD above the high-water mark):
           withdraw 60% to the OPERATOR wallet on Hyperliquid -> buy HYPE -> move it to HyperEVM ->
           Enso bridge to the operator on Elysium -> ProfitSplitter.settle (30% buybacks, 20% deployer,
           10% dev). Own-funds agents' 20% fee is paid on Hyperliquid as before (10% buybacks, 10% dev).
  buyback  USDC that piles up in the BUYBACK wallet on Hyperliquid (own-funds fees, x402 sales):
           same route, ending as HYPE in the buyback wallet on Elysium, where the keeper's
           buy-and-burn spends it.

The funding wallet is never used here: the keeper sweeps and sells HYPE in it for the daily pool.

Batch statuses: withdrawn -> spot -> bought -> to_evm -> on_evm -> bridging -> arrived -> settled
(the buyback lane ends at arrived -> done). Anything that waits too long becomes "stuck" and is reported.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone

log = logging.getLogger("settle")

WEI = 10**18
EVM_GAS_RESERVE_WEI = 10**16          # 0.01 HYPE kept on HyperEVM for the bridge tx
BUY_SLIPPAGE = 0.01
STUCK_AFTER_SECS = 6 * 3600
MIN_BUYBACK_USD = 5.0

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS settle_batches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        lane TEXT, created INTEGER, updated INTEGER, status TEXT,
        usdc REAL, hype_core REAL, evm_before TEXT, evm_wei TEXT,
        bridge_tx TEXT, protocol TEXT, expected_out TEXT, ely_before TEXT, arrived TEXT, note TEXT
    )""",
    "CREATE TABLE IF NOT EXISTS settle_kv (k TEXT PRIMARY KEY, v TEXT)",
]
DONE = ("settled", "done", "stuck")


class Refused(RuntimeError):
    """The service said no before anything moved: safe to retry the step."""


def floor_to(x: float, d: int) -> float:
    f = 10**d
    return math.floor(x * f) / f


class Pipeline:
    """ops: the outside world for one lane's wallet (see RealOps); every method is tested with fakes."""

    def __init__(self, db, ops: dict, finalize, execute: bool, now=time.time):
        self.db, self.ops, self.finalize, self.execute, self.now = db, ops, finalize, execute, now
        for stmt in SCHEMA:
            self.db.x(stmt)
        try:
            self.db.x("ALTER TABLE settlements ADD COLUMN batch_id INTEGER")
        except Exception:  # noqa: BLE001 - already there, or no settlements table yet
            pass

    # ---- state
    def active(self, lane: str):
        r = self.db.q("SELECT * FROM settle_batches WHERE lane=? AND status NOT IN ('settled','done','stuck') "
                      "ORDER BY id LIMIT 1", (lane,))
        return dict(r[0]) if r else None

    def _set(self, b: dict, **f) -> None:
        f["updated"] = int(self.now())
        cols = ", ".join(f"{k}=?" for k in f)
        self.db.x(f"UPDATE settle_batches SET {cols} WHERE id=?", (*f.values(), b["id"]))
        b.update(f)

    def start(self, lane: str, usdc: float) -> dict:
        t = int(self.now())
        self.db.x("INSERT INTO settle_batches(lane, created, updated, status, usdc) VALUES (?,?,?,?,?)",
                  (lane, t, t, "withdrawn", usdc))
        b = dict(self.db.q("SELECT * FROM settle_batches ORDER BY id DESC LIMIT 1")[0])
        log.info("%s batch %s started: $%.2f USDC", lane, b["id"], usdc)
        return b

    # ---- one step
    def step(self, b: dict) -> bool:
        """Move a batch one step. Returns True if it moved (so the caller can go again)."""
        o, s = self.ops[b["lane"]], b["status"]
        if self.now() - b["created"] > STUCK_AFTER_SECS and s in ("to_evm", "bridging"):
            self._set(b, status="stuck", note=f"waited over {STUCK_AFTER_SECS // 3600}h at {s}")
            log.error("%s batch %s is stuck at %s: check the wallet %s", b["lane"], b["id"], s, o.address)
            return False
        if s == "withdrawn":
            o.to_spot(b["usdc"])
            self._set(b, status="spot")
        elif s == "spot":
            if o.spot_usdc() < 1 and o.spot_hype() > 0:   # an earlier buy went through but wasn't recorded
                self._set(b, status="bought", hype_core=o.spot_hype())
                return True
            got = o.buy_hype(min(b["usdc"], o.spot_usdc()))
            if got <= 0:
                raise RuntimeError("bought no HYPE")
            self._set(b, status="bought", hype_core=o.spot_hype())
        elif s == "bought":
            hype = o.spot_hype()
            if hype <= 0:
                raise RuntimeError("no HYPE on HyperCore to move")
            # record first: if the transfer goes out but the reply is lost, we wait for it instead of sending twice
            self._set(b, status="to_evm", evm_before=str(o.evm_balance()), hype_core=hype)
            try:
                o.send_to_evm(hype)
            except Refused:
                self._set(b, status="bought")
                raise
        elif s == "to_evm":
            bal = o.evm_balance()
            if bal < int(b["evm_before"]) + int(b["hype_core"] * WEI * 0.98):
                return False  # Hyperliquid usually lands it on HyperEVM within a minute
            self._set(b, status="on_evm", evm_wei=str(bal))
        elif s == "on_evm":
            amount = o.evm_balance() - EVM_GAS_RESERVE_WEI
            if amount <= 0:
                raise RuntimeError("nothing to bridge on HyperEVM")
            route = o.quote_bridge(amount)                # checked; raises if the route looks wrong
            self._set(b, status="bridging", expected_out=str(route["out"]), protocol=route["protocol"],
                      ely_before=str(o.elysium_balance()))
            try:
                tx = o.send_bridge(route)                 # if this fails after sending, we still watch Elysium
            except Refused:
                self._set(b, status="on_evm")
                raise
            self._set(b, bridge_tx=tx)
        elif s == "bridging":
            got = o.elysium_balance() - int(b["ely_before"])
            if got < int(int(b["expected_out"]) * 0.97):
                return False
            arrived = min(int(b["expected_out"]), got)
            self._set(b, status="arrived", arrived=str(arrived))
            log.info("%s batch %s: %.4f HYPE arrived on Elysium", b["lane"], b["id"], arrived / WEI)
        elif s == "arrived":
            if b["lane"] == "settle":
                self.finalize(b)
                self._set(b, status="settled")
            else:
                self._set(b, status="done")
            log.info("%s batch %s finished", b["lane"], b["id"])
        else:
            return False
        return True

    def advance(self, b: dict, wait_s: int = 0, poll_s: int = 20) -> dict:
        """Step a batch until it finishes, or until it has to wait longer than wait_s."""
        deadline = self.now() + wait_s
        while b["status"] not in DONE:
            if self.step(b):
                continue
            if self.now() >= deadline or b["status"] in DONE:
                break
            time.sleep(poll_s)
        return b

    # ---- daily start
    def started_today(self, lane: str) -> bool:
        r = self.db.q("SELECT v FROM settle_kv WHERE k=?", (f"day:{lane}",))
        return bool(r) and r[0]["v"] == datetime.fromtimestamp(self.now(), timezone.utc).strftime("%Y-%m-%d")

    def mark_started(self, lane: str) -> None:
        self.db.x("INSERT OR REPLACE INTO settle_kv(k, v) VALUES (?, ?)",
                  (f"day:{lane}", datetime.fromtimestamp(self.now(), timezone.utc).strftime("%Y-%m-%d")))


def split_arrived(rows: list[dict], arrived_wei: int) -> list[tuple[int, int, int]]:
    """[(settlement id, agent id, HYPE wei)] in proportion to each agent's withdrawn USDC; the shares add up to
    at most what arrived. Pure, so it's unit-tested."""
    total = sum(r["withdrawn_usd"] for r in rows)
    if total <= 0:
        return []
    return [(r["id"], r["agent_id"], int(arrived_wei * r["withdrawn_usd"] / total)) for r in rows]


class RealOps:
    """One wallet across Hyperliquid (HyperCore), HyperEVM and Elysium, with the same key everywhere."""

    def __init__(self, key: str, hl, hyperevm_rpc: str, elysium_rpc: str, elysium_chain_id: int,
                 enso_api_key: str, max_fee_bps: int, receiver: str | None = None):
        import requests
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from web3 import Web3
        self.acct = Account.from_key(key)
        self.address = self.acct.address
        self.receiver = receiver or self.address
        self.hl = hl
        self.ex = Exchange(self.acct, hl.url)
        self.evm = Web3(Web3.HTTPProvider(hyperevm_rpc, request_kwargs={"timeout": 20}))
        self.ely = Web3(Web3.HTTPProvider(elysium_rpc, request_kwargs={"timeout": 20}))
        self.ely_chain = elysium_chain_id
        self.max_fee_bps = max_fee_bps
        self.http = requests.Session()
        self.http.headers.update({"Authorization": f"Bearer {enso_api_key}", "Content-Type": "application/json"})

    def perp_usdc(self) -> float:
        return self.hl.withdrawable(self.address)

    def spot_usdc(self) -> float:
        return self.hl.spot_balance(self.address, "USDC")

    def spot_hype(self) -> float:
        return floor_to(self.hl.spot_balance(self.address, "HYPE"), 2)

    def to_spot(self, usdc: float) -> None:
        from .hl import action_ok
        r = self.ex.usd_class_transfer(floor_to(usdc, 2), False)
        if not action_ok(r):
            raise Refused(f"perps -> spot refused: {r}")

    def buy_hype(self, usdc: float) -> float:
        from .funding import SPOT_PAIR
        from .hl import order_ok
        before = self.hl.spot_balance(self.address, "HYPE")
        mid = self.hl.mids().get("HYPE")
        if not mid:
            raise Refused("no HYPE price")
        size = floor_to(usdc * (1 - BUY_SLIPPAGE - 0.002) / mid, 2)
        r = self.ex.market_open(SPOT_PAIR, True, size, None, BUY_SLIPPAGE)
        if not order_ok(r):
            raise Refused(f"HYPE buy refused: {r}")
        time.sleep(2)
        return floor_to(self.hl.spot_balance(self.address, "HYPE") - before, 2)

    def send_to_evm(self, hype: float) -> None:
        from .funding import HYPE_SYSTEM_ADDRESS
        from .hl import action_ok
        meta = self.hl.info.spot_meta()
        tok = next(t for t in meta["tokens"] if t["name"] == "HYPE")
        r = self.ex.spot_transfer(floor_to(hype, 2), HYPE_SYSTEM_ADDRESS, f"HYPE:{tok['tokenId']}")
        if not action_ok(r):
            raise Refused(f"HyperCore -> HyperEVM refused: {r}")

    def evm_balance(self) -> int:
        return self.evm.eth.get_balance(self.address)

    def elysium_balance(self) -> int:
        return self.ely.eth.get_balance(self.receiver)

    def quote_bridge(self, amount: int) -> dict:
        """Enso route HyperEVM HYPE -> Elysium HYPE to the receiver, checked like the keeper's own bridge."""
        from .bridge import ENSO_API, HYPEREVM_CHAIN_ID, NATIVE, BridgeError, check_route
        amount_in = amount * (10_000 - self.max_fee_bps) // 10_000
        body = {"chainId": HYPEREVM_CHAIN_ID, "destinationChainId": self.ely_chain, "fromAddress": self.address,
                "receiver": self.receiver, "refundReceiver": self.address, "tokenIn": [NATIVE], "tokenOut": [NATIVE],
                "amountIn": [str(amount_in)], "slippage": "50", "routingStrategy": "router"}
        r = self.http.post(f"{ENSO_API}/shortcuts/route", json=body, timeout=30)
        if r.status_code != 200:
            raise Refused(f"Enso route {r.status_code}: {r.text[:300]}")
        route = r.json()
        try:
            info = check_route(route, self.address, amount_in, amount, self.max_fee_bps)
        except BridgeError as e:
            raise Refused(f"bridge route rejected: {e}") from e
        return {**info, "route": route}

    def send_bridge(self, q: dict) -> str:
        from web3 import Web3
        from .bridge import HYPEREVM_CHAIN_ID
        rtx = q["route"]["tx"]
        tx = {"from": self.address, "to": Web3.to_checksum_address(rtx["to"]), "data": rtx["data"], "value": q["value"],
              "nonce": self.evm.eth.get_transaction_count(self.address, "pending"), "chainId": HYPEREVM_CHAIN_ID,
              "gasPrice": self.evm.eth.gas_price}
        tx["gas"] = int(self.evm.eth.estimate_gas(tx) * 1.3)
        signed = self.acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        h = self.evm.eth.send_raw_transaction(raw)
        txh = h.hex() if h.hex().startswith("0x") else "0x" + h.hex()
        rcpt = self.evm.eth.wait_for_transaction_receipt(h, timeout=120)
        if rcpt.status != 1:
            raise Refused(f"bridge tx reverted, nothing moved: {txh}")
        log.info("bridge HyperEVM -> Elysium sent %s: %.4f in, %.4f out (%d bps)", txh, q["value"] / WEI,
                 q["out"] / WEI, q["fee_bps"])
        return txh

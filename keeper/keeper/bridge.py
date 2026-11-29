"""Elysium -> HyperEVM fast bridge for the funding wallet, through Enso's route API.

The canonical Elysium withdrawal waits out a ~5.5 day challenge period. Enso is Elysium's
bridge provider and can route HYPE over a liquidity bridge (Relay, Stargate, CCIP...) that
pays out on HyperEVM in minutes for a small fee.

Each check:
  1. If a bridge is in flight, poll its status and wait (one bridge at a time).
  2. Otherwise, if the funding wallet holds more than a gas reserve on Elysium, ask Enso for a
     route Elysium HYPE -> HyperEVM HYPE, sent back to the same address.
  3. Refuse the route if it is slow, uses the Arbitrum native (challenge period) bridge, costs
     more than BRIDGE_MAX_FEE_BPS, or the transaction doesn't look like what we asked for.
  4. Send it. Funder then moves the HYPE from HyperEVM to HyperCore and pays the agents.

If the fee is too high for today's amount, it simply waits: the next day's pool adds to the
balance and the fee becomes a smaller share.
"""

from __future__ import annotations

import logging
import time

import requests
from eth_account import Account
from web3 import Web3

from .db import DB
from .feed import Feed

log = logging.getLogger("bridge")

ENSO_API = "https://api.enso.build/api/v1"
NATIVE = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
HYPEREVM_CHAIN_ID = 999
ELYSIUM_GAS_RESERVE_WEI = 5 * 10**15  # 0.005 HYPE kept on Elysium for gas
MAX_ROUTE_SECONDS = 3600              # anything slower is the canonical bridge in disguise
INFLIGHT_TIMEOUT_SECS = 6 * 3600      # after this, stop waiting and alert (funds are not lost, just unconfirmed)
SLOW_PROTOCOLS = ("arbitrum-native", "arbitrum_native", "arbitrumnative", "canonical")
STATUS_ENDPOINTS = {
    "stargate": "stargate", "layerzero": "stargate", "ccip": "ccip", "cctp": "cctp",
    "mayan": "mayan", "relay": "relay",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS bridges (
    tx          TEXT PRIMARY KEY,
    amount_wei  TEXT,
    expected_out_wei TEXT,
    protocol    TEXT,
    status      TEXT DEFAULT 'inflight',   -- inflight -> delivered | failed | timeout
    created     INTEGER,
    updated     INTEGER
);
"""


class BridgeError(Exception):
    pass


def _protocols(route: dict) -> list[str]:
    """Bridge protocol names mentioned anywhere in Enso's route steps / metadata."""
    found: list[str] = []

    def walk(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k in ("protocol", "bridge", "bridgeProtocol", "protocolSlug") and isinstance(v, str):
                    found.append(v.lower())
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(route.get("route"))
    walk(route.get("metadata"))
    walk(route.get("bridgingEstimates"))
    return found


def check_route(route: dict, sender: str, amount_wei: int, spendable_wei: int, max_fee_bps: int) -> dict:
    """Validate Enso's answer. Returns a summary or raises BridgeError. Pure, so it's unit-tested."""
    tx = route.get("tx") or {}
    if not tx.get("to") or not tx.get("data"):
        raise BridgeError("no transaction in route response")
    if tx.get("from") and tx["from"].lower() != sender.lower():
        raise BridgeError(f"route tx from {tx['from']} is not the funding wallet")
    value = int(tx.get("value") or 0)
    if value < amount_wei:
        raise BridgeError(f"tx value {value} below amountIn {amount_wei}")
    if value > spendable_wei:
        raise BridgeError(f"tx value {value} exceeds spendable balance {spendable_wei} (bridge fee too high?)")

    protos = _protocols(route)
    if any(any(s in p for s in SLOW_PROTOCOLS) for p in protos):
        raise BridgeError(f"route uses the slow canonical bridge ({protos})")
    est = [int(e.get("estimatedSeconds") or 0) for e in route.get("bridgingEstimates") or [] if isinstance(e, dict)]
    if est and max(est) > MAX_ROUTE_SECONDS:
        raise BridgeError(f"route too slow ({max(est)}s)")

    out = route.get("amountOut")
    if isinstance(out, list):
        out = out[0] if out else None
    if out is None:
        raise BridgeError("route has no amountOut")
    out = int(out)
    cost = value - out  # everything we pay (extra native fee + spread) vs what lands on HyperEVM
    fee_bps = cost * 10_000 // max(value, 1)
    if fee_bps > max_fee_bps:
        raise BridgeError(f"fee {fee_bps} bps > cap {max_fee_bps} bps (in {value / 1e18:.4f}, out {out / 1e18:.4f})")

    protocol = next((STATUS_ENDPOINTS[k] for p in protos for k in STATUS_ENDPOINTS if k in p), "")
    return {"value": value, "out": out, "fee_bps": fee_bps, "protocol": protocol}


class EnsoBridge:
    def __init__(self, elysium_rpc: str, elysium_chain_id: int, funding_key: str, api_key: str,
                 db: DB, feed: Feed, max_fee_bps: int, min_wei: int, dry_run: bool):
        self.w3 = Web3(Web3.HTTPProvider(elysium_rpc, request_kwargs={"timeout": 20}))
        self.chain_id = elysium_chain_id
        self.acct = Account.from_key(funding_key)
        self.address = self.acct.address
        self.db, self.feed = db, feed
        self.max_fee_bps, self.min_wei, self.dry_run = max_fee_bps, min_wei, dry_run
        self.http = requests.Session()
        self.http.headers.update({"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        self._last_poll = 0.0
        self.reserve = None  # callable -> wei that must stay on Elysium
        for stmt in SCHEMA.strip().split(";"):
            if stmt.strip():
                self.db.x(stmt)

    # ------------------------------------------------------------ status

    def inflight(self) -> dict | None:
        rows = self.db.q("SELECT * FROM bridges WHERE status='inflight' ORDER BY created DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def _set(self, tx: str, status: str) -> None:
        self.db.x("UPDATE bridges SET status=?, updated=? WHERE tx=?", (status, int(time.time()), tx))

    def poll(self, row: dict) -> str:
        """Check an in-flight bridge. Enso asks for at most one status call per 10s."""
        if time.time() - self._last_poll < 15:
            return "inflight"
        self._last_poll = time.time()
        if time.time() - row["created"] > INFLIGHT_TIMEOUT_SECS:
            log.error("bridge %s still unconfirmed after %dh: check it on the explorer / Enso",
                      row["tx"], INFLIGHT_TIMEOUT_SECS // 3600)
            self._set(row["tx"], "timeout")
            return "timeout"
        if not row["protocol"]:
            return "inflight"  # unknown protocol: Funder notices the HYPE arriving on HyperEVM
        r = self.http.get(f"{ENSO_API}/{row['protocol']}/bridge/check",
                          params={"chainId": self.chain_id, "txHash": row["tx"]}, timeout=20)
        if r.status_code != 200:
            return "inflight"
        status = (r.json() or {}).get("status", "unknown")
        if status == "delivered":
            self._set(row["tx"], "delivered")
            log.info("bridge %s delivered on HyperEVM", row["tx"])
            event = {"type": "bridged", "hype": int(row["expected_out_wei"]) / 1e18, "time": int(time.time() * 1000)}
            self.db.push_feed(event)
            self.feed.broadcast(event)
        elif status in ("failed", "ready_for_manual_execution"):
            self._set(row["tx"], "failed")
            log.error("bridge %s %s: %s (funds recoverable via Enso / the bridge's refund)",
                      row["tx"], status, r.json().get("error"))
        return status

    # ------------------------------------------------------------ main step

    def quote(self, amount_wei: int) -> dict:
        body = {
            "chainId": self.chain_id,
            "destinationChainId": HYPEREVM_CHAIN_ID,
            "fromAddress": self.address,
            "receiver": self.address,
            "refundReceiver": self.address,
            "tokenIn": [NATIVE],
            "tokenOut": [NATIVE],
            "amountIn": [str(amount_wei)],
            "slippage": "50",
            "routingStrategy": "router",
        }
        r = self.http.post(f"{ENSO_API}/shortcuts/route", json=body, timeout=30)
        if r.status_code != 200:
            raise BridgeError(f"Enso route {r.status_code}: {r.text[:300]}")
        return r.json()

    def run(self) -> None:
        row = self.inflight()
        if row:
            self.poll(row)
            return

        bal = self.w3.eth.get_balance(self.address)
        gas_price = self.w3.eth.gas_price
        # HYPE owed to the pool buy-and-burn stays here until it's sent (pool_burn.py)
        spendable = bal - ELYSIUM_GAS_RESERVE_WEI - (self.reserve() if self.reserve else 0)
        if spendable < self.min_wei:
            return
        # amountIn leaves room for gas and any bridge fee Enso adds on top of tx.value
        amount = spendable * (10_000 - self.max_fee_bps) // 10_000
        route = self.quote(amount)
        try:
            info = check_route(route, self.address, amount, spendable, self.max_fee_bps)
        except BridgeError as e:
            log.warning("bridge skipped: %s", e)
            return
        log.info("bridge Elysium -> HyperEVM: %.4f HYPE in, %.4f out (%d bps, %s)",
                 info["value"] / 1e18, info["out"] / 1e18, info["fee_bps"], info["protocol"] or "unknown protocol")
        if self.dry_run:
            log.info("DRY_RUN bridge not sent")
            return

        rtx = route["tx"]
        tx = {
            "from": self.address,
            "to": Web3.to_checksum_address(rtx["to"]),
            "data": rtx["data"],
            "value": info["value"],
            "nonce": self.w3.eth.get_transaction_count(self.address, "pending"),
            "chainId": self.chain_id,
            "gasPrice": gas_price,
        }
        tx["gas"] = int(self.w3.eth.estimate_gas(tx) * 1.3)
        if info["value"] + tx["gas"] * gas_price > bal:
            log.warning("bridge skipped: not enough HYPE left for gas")
            return
        signed = self.acct.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        h = self.w3.eth.send_raw_transaction(raw)
        receipt = self.w3.eth.wait_for_transaction_receipt(h, timeout=120)
        txh = h.hex() if h.hex().startswith("0x") else "0x" + h.hex()
        if receipt.status != 1:
            log.error("bridge tx reverted: %s", txh)
            return
        now = int(time.time())
        self.db.x("INSERT INTO bridges(tx, amount_wei, expected_out_wei, protocol, created, updated) VALUES (?,?,?,?,?,?)",
                  (txh, str(info["value"]), str(info["out"]), info["protocol"], now, now))
        log.info("bridge sent: %s", txh)

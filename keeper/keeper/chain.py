"""Elysium contract calls (web3.py). Minimal ABIs for only what the keeper uses."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass

from eth_account import Account
from web3 import Web3

from .sizing import Caps

log = logging.getLogger("chain")
_SEND_LOCK = threading.Lock()  # one operator-key transaction broadcast at a time (see Chain._send)

STATUS = {0: "Pending", 1: "Live", 2: "Stopped", 3: "Retired"}
STATUS_ID = {v: k for k, v in STATUS.items()}

AGENT_TUPLE = {
    "type": "tuple",
    "components": [
        {"name": "deployer", "type": "address"},
        {"name": "status", "type": "uint8"},
        {"name": "risk", "type": "uint8"},
        {"name": "createdAt", "type": "uint64"},
        {"name": "lastActiveAt", "type": "uint64"},
        {"name": "vault", "type": "address"},
        {"name": "name", "type": "string"},
        {"name": "leaders", "type": "address[]"},
    ],
}
CAPS_TUPLE = {
    "type": "tuple",
    "components": [
        {"name": "maxLeverage", "type": "uint8"},
        {"name": "maxPositionBps", "type": "uint16"},
        {"name": "dailyStopBps", "type": "uint16"},
    ],
}


def _fn(name, inputs=(), outputs=(), mut="nonpayable"):
    return {"type": "function", "name": name, "stateMutability": mut,
            "inputs": [dict(i) for i in inputs], "outputs": [dict(o) for o in outputs]}


REGISTRY_ABI = [
    _fn("agentCount", outputs=[{"name": "", "type": "uint256"}], mut="view"),
    _fn("paused", outputs=[{"name": "", "type": "bool"}], mut="view"),
    _fn("deployFee", outputs=[{"name": "", "type": "uint256"}], mut="view"),
    _fn("activeWindow", outputs=[{"name": "", "type": "uint64"}], mut="view"),
    _fn("getAgent", [{"name": "id", "type": "uint256"}], [{"name": "", **AGENT_TUPLE}], "view"),
    _fn("capsOf", [{"name": "id", "type": "uint256"}], [{"name": "", **CAPS_TUPLE}], "view"),
    _fn("caps", [{"name": "", "type": "uint8"}], [{"name": "maxLeverage", "type": "uint8"},
        {"name": "maxPositionBps", "type": "uint16"}, {"name": "dailyStopBps", "type": "uint16"}], "view"),
    _fn("isActive", [{"name": "id", "type": "uint256"}], [{"name": "", "type": "bool"}], "view"),
    _fn("activate", [{"name": "id", "type": "uint256"}, {"name": "vault", "type": "address"}]),
    _fn("setStatus", [{"name": "id", "type": "uint256"}, {"name": "status", "type": "uint8"}]),
    _fn("recordActivity", [{"name": "ids", "type": "uint256[]"}, {"name": "timestamps", "type": "uint64[]"}]),
    # v1 and v2: who controls the agent (v2: the current holder of its NFT)
    _fn("deployerOf", [{"name": "id", "type": "uint256"}], [{"name": "", "type": "address"}], "view"),
    # v2 only (agents as NFTs)
    _fn("supportsInterface", [{"name": "id", "type": "bytes4"}], [{"name": "", "type": "bool"}], "view"),
    _fn("transferLocked", [{"name": "id", "type": "uint256"}], [{"name": "", "type": "bool"}], "view"),
    _fn("creatorOf", [{"name": "id", "type": "uint256"}], [{"name": "", "type": "address"}], "view"),
    _fn("setTransferLock", [{"name": "id", "type": "uint256"}, {"name": "isLocked", "type": "bool"}]),
]
POOL_ABI = [
    _fn("distribute"),
    _fn("registry", outputs=[{"name": "", "type": "address"}], mut="view"),
    _fn("paused", outputs=[{"name": "", "type": "bool"}], mut="view"),
    _fn("currentEpoch", outputs=[{"name": "", "type": "uint256"}], mut="view"),
    _fn("distributed", [{"name": "", "type": "uint256"}], [{"name": "", "type": "bool"}], "view"),
    _fn("preview", outputs=[{"name": "activeAgents", "type": "uint256"}, {"name": "perAgent", "type": "uint256"}], mut="view"),
    {"type": "event", "name": "AgentFunded", "anonymous": False, "inputs": [
        {"name": "epoch", "type": "uint256", "indexed": True},
        {"name": "agentId", "type": "uint256", "indexed": True},
        {"name": "amount", "type": "uint256", "indexed": False},
    ]},
]
ROUTER_ABI = [_fn("route")]
SPLITTER_ABI = [
    _fn("registry", outputs=[{"name": "", "type": "address"}], mut="view"),
    _fn("settle", [{"name": "agentId", "type": "uint256"}, {"name": "profit", "type": "uint256"}], mut="payable"),
    _fn("payLeaderCut", [{"name": "agentId", "type": "uint256"}], mut="payable"),
    _fn("outAmount", [{"name": "profit", "type": "uint256"}], [{"name": "", "type": "uint256"}], "pure"),
]


@dataclass
class Agent:
    id: int
    deployer: str
    status: str
    risk: int
    last_active_at: int
    vault: str
    name: str
    leaders: list[str]
    caps: Caps
    created_at: int = 0


class Chain:
    def __init__(self, rpc: str, chain_id: int, operator_key: str, registry: str, pool: str,
                 router: str, splitter: str, dry_run: bool = False):
        self.w3 = Web3(Web3.HTTPProvider(rpc, request_kwargs={"timeout": 20}))
        self.chain_id = chain_id
        self.acct = Account.from_key(operator_key)
        self.dry_run = dry_run
        cs = Web3.to_checksum_address
        self.registry = self.w3.eth.contract(address=cs(registry), abi=REGISTRY_ABI)
        self.pool = self.w3.eth.contract(address=cs(pool), abi=POOL_ABI)
        self.router = self.w3.eth.contract(address=cs(router), abi=ROUTER_ABI)
        self.splitter = self.w3.eth.contract(address=cs(splitter), abi=SPLITTER_ABI)

    # ------------------------------------------------------------ reads

    @property
    def nft(self) -> bool:
        """True when the registry is AgentRegistryV2 (each agent is an ERC-721, holder = controller)."""
        if not hasattr(self, "_nft"):
            try:
                self._nft = bool(self.registry.functions.supportsInterface(bytes.fromhex("80ac58cd")).call())
            except Exception as e:  # noqa: BLE001
                if type(e).__name__ in ("ContractLogicError", "BadFunctionCallOutput", "ContractCustomError"):
                    self._nft = False  # v1 has no supportsInterface: the call reverts
                else:
                    log.warning("couldn't read the registry version (%s): asking again next time", e)
                    return False  # an RPC hiccup: don't remember it (tokens stay locked until we know)
        return self._nft

    def owner_of(self, agent_id: int) -> str:
        """Who controls the agent right now, read fresh from the chain (v2: whoever holds its NFT)."""
        return self.registry.functions.deployerOf(agent_id).call()

    def creator_of(self, agent_id: int) -> str | None:
        """The wallet that first deployed the agent (v2 only; never changes, so it's cached)."""
        if not self.nft:
            return None
        cache = self.__dict__.setdefault("_creators", {})
        if agent_id not in cache:
            try:
                cache[agent_id] = self.registry.functions.creatorOf(agent_id).call().lower()
            except Exception:  # noqa: BLE001 - shown on the site only, so a failed read just leaves it blank
                return None
        return cache[agent_id]

    def transfer_locked(self, agent_id: int) -> bool:
        return bool(self.registry.functions.transferLocked(agent_id).call()) if self.nft else False

    def set_transfer_lock(self, agent_id: int, locked: bool) -> str | None:
        return self._send(self.registry.functions.setTransferLock(agent_id, locked))

    def tier_caps(self, risk: int) -> Caps:
        """The registry's caps for a risk tier (0 Conservative, 1 Balanced, 2 Degen)."""
        c = self.registry.functions.caps(int(risk)).call()
        return Caps(max_leverage=c[0], max_position_bps=c[1], daily_stop_bps=c[2])

    def agents(self) -> list[Agent]:
        n = self.registry.functions.agentCount().call()
        out = []
        for i in range(1, n + 1):
            a = self.registry.functions.getAgent(i).call()
            c = self.registry.functions.capsOf(i).call()
            out.append(Agent(
                id=i, deployer=a[0], status=STATUS[a[1]], risk=a[2], last_active_at=a[4],
                vault=a[5], name=a[6], leaders=[x.lower() for x in a[7]],
                caps=Caps(max_leverage=c[0], max_position_bps=c[1], daily_stop_bps=c[2]),
                created_at=a[3],
            ))
        return out

    def erc20_balance(self, token: str, holder: str) -> int:
        """Raw ERC-20 balance (balanceOf) on Elysium, e.g. $ECHO for x402 holder perks."""
        data = "0x70a08231" + holder.lower().removeprefix("0x").rjust(64, "0")
        raw = self.w3.eth.call({"to": Web3.to_checksum_address(token), "data": data})
        return int.from_bytes(bytes(raw), "big") if raw else 0

    def status(self) -> dict:
        """Public numbers for the site (so the browser never needs our RPC key)."""
        r, p = self.registry.functions, self.pool.functions
        active, per = p.preview().call()
        return {
            "chainId": self.chain_id,
            "registry": self.registry.address,
            "pool": self.pool.address,
            "router": self.router.address,
            "registryPaused": r.paused().call(),
            "poolPaused": p.paused().call(),
            "deployFeeWei": str(r.deployFee().call()),
            "activeWindowSecs": r.activeWindow().call(),
            "agentCount": r.agentCount().call(),
            "poolBalanceWei": str(self.w3.eth.get_balance(self.pool.address)),
            "poolActiveAgents": active,
            "poolPerAgentWei": str(per),
        }

    # ------------------------------------------------------------ writes

    def _send(self, fn, value: int = 0) -> str | None:
        if self.dry_run:
            log.info("DRY_RUN tx skipped: %s value=%s", fn.fn_name, value)
            return None
        # several threads send from the operator key (copy workers, jobs, transfer locks): pick the nonce
        # and broadcast one at a time so two transactions never take the same nonce
        with _SEND_LOCK:
            tx = fn.build_transaction({
                "from": self.acct.address,
                "nonce": self.w3.eth.get_transaction_count(self.acct.address, "pending"),
                "chainId": self.chain_id,
                "value": value,
            })
            # Elysium (Arbitrum Nitro) adds parent-chain data cost to gas: always estimate, plus headroom.
            tx["gas"] = int(self.w3.eth.estimate_gas(tx) * 1.25)
            signed = self.acct.sign_transaction(tx)
            raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
            h = self.w3.eth.send_raw_transaction(raw)
        self.last_tx = (fn.fn_name, h.hex())  # known even if waiting for the receipt fails
        rcpt = self.w3.eth.wait_for_transaction_receipt(h, timeout=120)
        if rcpt.status != 1:
            raise RuntimeError(f"tx reverted: {h.hex()}")
        log.info("tx ok %s %s", fn.fn_name, h.hex())
        return h.hex()

    def activate(self, agent_id: int, vault: str) -> str | None:
        return self._send(self.registry.functions.activate(agent_id, Web3.to_checksum_address(vault)))

    def set_status(self, agent_id: int, status: str) -> str | None:
        return self._send(self.registry.functions.setStatus(agent_id, STATUS_ID[status]))

    def record_activity(self, items: list[tuple[int, int]]) -> str | None:
        if not items:
            return None
        ids = [i for i, _ in items]
        ts = [int(ms // 1000) for _, ms in items]
        return self._send(self.registry.functions.recordActivity(ids, ts))

    def route_fees(self) -> str | None:
        if self.w3.eth.get_balance(self.router.address) == 0:
            return None
        return self._send(self.router.functions.route())

    def forward_fees(self, feeder_key: str, reserve_wei: int = 2 * 10**15, min_wei: int = 10**16) -> str | None:
        """Send everything the feeder wallet holds above a small gas reserve to the DailyPool."""
        feeder = Account.from_key(feeder_key)
        bal = self.w3.eth.get_balance(feeder.address)
        if bal < reserve_wei + min_wei:
            return None
        tx = {
            "from": feeder.address,
            "to": self.pool.address,
            "nonce": self.w3.eth.get_transaction_count(feeder.address, "pending"),
            "chainId": self.chain_id,
            "gasPrice": self.w3.eth.gas_price,
        }
        tx["value"] = bal - reserve_wei
        tx["gas"] = int(self.w3.eth.estimate_gas(tx) * 1.3)
        if self.dry_run:
            log.info("DRY_RUN forward %.4f HYPE feeder -> pool", tx["value"] / 1e18)
            return None
        signed = feeder.sign_transaction(tx)
        raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
        h = self.w3.eth.send_raw_transaction(raw)
        rcpt = self.w3.eth.wait_for_transaction_receipt(h, timeout=120)
        if rcpt.status != 1:
            raise RuntimeError(f"forward reverted: {h.hex()}")
        log.info("forwarded %.4f HYPE feeder -> pool: %s", tx["value"] / 1e18, h.hex())
        return h.hex()

    def claim_montra(self, feeder_key: str, fee_contract: str) -> int:
        """Pull the feeder's 40% creator-fee share out of Montra's fee contract (it doesn't push).
        Same two calls as claiming by hand: distribute(), then claim to the feeder. Each call is
        simulated first and skipped if it would revert (e.g. nothing new to distribute).
        Returns how much HYPE (wei) landed in the feeder."""
        feeder = Account.from_key(feeder_key)
        to = Web3.to_checksum_address(fee_contract)
        before = self.w3.eth.get_balance(feeder.address)
        calls = [
            ("distribute", "0xe4fc6b6d"),
            ("claim", "0x6b8357ac" + feeder.address[2:].lower().rjust(64, "0") + "0" * 64),
        ]
        for name, data in calls:
            tx = {"from": feeder.address, "to": to, "data": data, "value": 0,
                  "chainId": self.chain_id, "gasPrice": self.w3.eth.gas_price}
            try:
                gas = self.w3.eth.estimate_gas(tx)
            except Exception as e:  # noqa: BLE001 - would revert: nothing to do
                log.debug("montra %s skipped: %s", name, e)
                continue
            if self.dry_run:
                log.info("DRY_RUN montra %s", name)
                continue
            tx["gas"] = int(gas * 1.3)
            tx["nonce"] = self.w3.eth.get_transaction_count(feeder.address, "pending")
            if self.w3.eth.get_balance(feeder.address) < tx["gas"] * tx["gasPrice"]:
                log.warning("montra %s: feeder has no HYPE for gas; send it ~0.01 HYPE on Elysium", name)
                return 0
            signed = feeder.sign_transaction(tx)
            raw = getattr(signed, "raw_transaction", None) or getattr(signed, "rawTransaction")
            h = self.w3.eth.send_raw_transaction(raw)
            rcpt = self.w3.eth.wait_for_transaction_receipt(h, timeout=120)
            if rcpt.status != 1:
                log.warning("montra %s reverted: %s", name, h.hex())
        got = self.w3.eth.get_balance(feeder.address) - before
        if got > 0:
            log.info("claimed %.4f HYPE of creator fees from Montra into the feeder", got / 1e18)
        return max(got, 0)

    def current_epoch(self) -> int:
        return int(self.pool.functions.currentEpoch().call())

    def check_wiring(self) -> None:
        """The pool and the splitter must point at the registry we use, or payouts and profit shares
        would follow a different list of agents (for example the old v1 registry after the NFT switch)."""
        reg = self.registry.address.lower()
        for label, c in (("DailyPool", self.pool), ("ProfitSplitter", self.splitter)):
            got = str(c.functions.registry().call()).lower()
            if got != reg:
                raise RuntimeError(f"{label} {c.address} points at registry {got}, not {reg}: fix POOL_ADDRESS / "
                                   "SPLITTER_ADDRESS / REGISTRY_ADDRESS so they're from the same deploy")

    def distributed_today(self) -> bool:
        return bool(self.pool.functions.distributed(self.pool.functions.currentEpoch().call()).call())

    def pool_ready(self) -> tuple[int, int]:
        """(active agents right now, pool balance in wei). A payout only makes sense when both > 0:
        the pool allows one payout per UTC day, so running it empty wastes the day."""
        active, _ = self.pool.functions.preview().call()
        return int(active), int(self.w3.eth.get_balance(self.pool.address))

    def distribute(self) -> tuple[str | None, list[tuple[int, int, int]]]:
        """Run today's pool. Returns (tx, [(epoch, agent_id, amount_wei), ...])."""
        epoch = self.pool.functions.currentEpoch().call()
        if self.pool.functions.distributed(epoch).call():
            return None, []
        h = self._send(self.pool.functions.distribute())
        if not h:
            return None, []
        return h, self.funded_from_tx(h)

    def funded_from_tx(self, h: str) -> list[tuple[int, int, int]]:
        """[(epoch, agent_id, amount_wei)] from a distribute() transaction's AgentFunded events."""
        rcpt = self.w3.eth.get_transaction_receipt(h)
        if rcpt.status != 1:
            return []
        events = self.pool.events.AgentFunded().process_receipt(rcpt)
        return [(e["args"]["epoch"], e["args"]["agentId"], e["args"]["amount"]) for e in events]

    def settle(self, agent_id: int, profit_wei: int, value_wei: int) -> str | None:
        expected = self.splitter.functions.outAmount(profit_wei).call()
        if expected != value_wei:
            raise ValueError(f"value {value_wei} != outAmount {expected}")
        return self._send(self.splitter.functions.settle(agent_id, profit_wei), value=value_wei)

    def pay_leader_cut(self, agent_id: int, value_wei: int) -> str | None:
        return self._send(self.splitter.functions.payLeaderCut(agent_id), value=value_wei)

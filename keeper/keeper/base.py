"""Paying x402 services on Base from an agent's Hyperliquid balance.

Most x402 APIs settle in USDC on Base. An agent's account key controls the same address on Base,
so the agent keeps a small USDC float there:

  1. When a Base payment needs more than the float holds, the agent bridges one top-up (default $3)
     from its Hyperliquid perps balance to its own Base address with Circle CCTP: a user-signed
     `sendToEvmWithData` action on Hyperliquid (Base = CCTP domain 6, automatic forwarding). No
     Base gas is needed; CCTP's forwarding fee comes out of the amount.
  2. It pays with the standard x402 `exact` scheme on Base: an EIP-3009 transferWithAuthorization
     signed by the agent key. The service's facilitator submits it, so the agent needs no ETH.

Signing is injectable so tests run without eth_account.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request

BASE_CHAIN_ID = 8453
BASE_NETWORKS = ("eip155:8453", "base")
BASE_USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
CCTP_BASE_DOMAIN = 6
FALLBACK_RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.llamarpc.com",
                 "https://1rpc.io/base"]
RPC_HEADERS = {"Content-Type": "application/json", "Accept": "application/json",
               "User-Agent": "Mozilla/5.0 (compatible; EchoLabs-keeper/1.0; +https://echolabs.app)"}
BRIDGE_GAS_LIMIT = 200_000
SEND_TO_EVM_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "token", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "sourceDex", "type": "string"},
    {"name": "destinationRecipient", "type": "string"},
    {"name": "addressEncoding", "type": "string"},
    {"name": "destinationChainId", "type": "uint32"},
    {"name": "gasLimit", "type": "uint64"},
    {"name": "data", "type": "bytes"},
    {"name": "nonce", "type": "uint64"},
]
EIP3009_TYPES = [
    {"name": "from", "type": "address"},
    {"name": "to", "type": "address"},
    {"name": "value", "type": "uint256"},
    {"name": "validAfter", "type": "uint256"},
    {"name": "validBefore", "type": "uint256"},
    {"name": "nonce", "type": "bytes32"},
]
DOMAIN_TYPES = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]


def is_base_requirement(r: dict) -> bool:
    return r.get("scheme") == "exact" and r.get("network") in BASE_NETWORKS \
        and str(r.get("asset", "")).lower() == BASE_USDC and bool(r.get("payTo"))


def atomic_amount(r: dict) -> int:
    """x402 v2 `amount` / v1 `maxAmountRequired`, in USDC base units (6 decimals)."""
    raw = r.get("amount", r.get("maxAmountRequired"))
    v = int(str(raw))
    if v <= 0:
        raise ValueError("bad price")
    return v


def bridge_action(recipient: str, usd: float, testnet: bool, now_ms: int) -> dict:
    return {"type": "sendToEvmWithData", "hyperliquidChain": "Testnet" if testnet else "Mainnet",
            "signatureChainId": "0x66eee", "token": "USDC", "amount": f"{usd:.2f}".rstrip("0").rstrip("."),
            "sourceDex": "", "destinationRecipient": recipient, "addressEncoding": "hex",
            "destinationChainId": CCTP_BASE_DOMAIN, "gasLimit": BRIDGE_GAS_LIMIT, "data": "0x", "nonce": now_ms}


def authorization(payer: str, req: dict, now_s: int) -> dict:
    return {"from": payer, "to": req["payTo"], "value": str(atomic_amount(req)),
            "validAfter": str(now_s - 600), "validBefore": str(now_s + int(req.get("maxTimeoutSeconds") or 60)),
            "nonce": "0x" + os.urandom(32).hex()}


def eip3009_typed(auth: dict, req: dict) -> dict:
    extra = req.get("extra") or {}
    if str(req.get("asset", "")).lower() == BASE_USDC:
        # the signing domain belongs to the USDC contract itself; some services put "USDC" in extra.name,
        # and signing with that would make every payment to them fail (and count toward suspension)
        name, version = "USD Coin", "2"
    else:
        name, version = extra.get("name", "USD Coin"), extra.get("version", "2")
    return {"types": {"EIP712Domain": DOMAIN_TYPES, "TransferWithAuthorization": EIP3009_TYPES},
            "primaryType": "TransferWithAuthorization",
            "domain": {"name": name, "version": version,
                       "chainId": BASE_CHAIN_ID, "verifyingContract": req["asset"]},
            "message": {**auth, "value": int(auth["value"]), "validAfter": int(auth["validAfter"]),
                        "validBefore": int(auth["validBefore"])}}


def sdk_sign_bridge(private_key: str, action: dict) -> dict:
    from eth_account import Account
    from hyperliquid.utils.signing import sign_inner, user_signed_payload
    return sign_inner(Account.from_key(private_key),
                      user_signed_payload("HyperliquidTransaction:SendToEvmWithData", SEND_TO_EVM_TYPES, dict(action)))


def sdk_sign_3009(private_key: str, typed: dict) -> str:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    signed = Account.from_key(private_key).sign_message(encode_typed_data(full_message=typed))
    return "0x" + bytes(signed.signature).hex()


def sdk_address(private_key: str) -> str:
    from eth_account import Account
    return Account.from_key(private_key).address


class BaseRail:
    def __init__(self, hl, rpc_url: str, testnet: bool, sign_bridge=sdk_sign_bridge, sign_3009=sdk_sign_3009,
                 address_of=sdk_address, rpc=None):
        self.hl, self.rpc_url, self.testnet = hl, rpc_url, testnet
        self.sign_bridge, self.sign_3009, self.address_of = sign_bridge, sign_3009, address_of
        self._rpc = rpc or self._http_rpc
        self.wait_s, self.poll_s = 90.0, 3.0

    def _http_rpc(self, method: str, params: list):
        """Base JSON-RPC: the configured URL(s) first (comma-separated), then public fallbacks.
        Public RPCs sit behind Cloudflare, which refuses Python's default user agent (403)."""
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        urls = [u.strip() for u in self.rpc_url.split(",") if u.strip()]
        urls += [u for u in FALLBACK_RPCS if u not in urls]
        errors = []
        for url in urls:
            try:
                req = urllib.request.Request(url, data=body, headers=RPC_HEADERS)
                with urllib.request.urlopen(req, timeout=10) as r:
                    out = json.loads(r.read())
                if out.get("error"):
                    raise RuntimeError(out["error"].get("message", "RPC error"))
                return out["result"]
            except Exception as e:  # noqa: BLE001 - try the next RPC
                errors.append(f"{url.split('//')[-1]}: {e}")
        raise RuntimeError("couldn't reach Base (" + "; ".join(errors) + ")")

    def usdc_balance(self, address: str) -> float:
        data = "0x70a08231" + address.lower().removeprefix("0x").rjust(64, "0")
        raw = self._rpc("eth_call", [{"to": BASE_USDC, "data": data}, "latest"])
        return int(raw or "0x0", 16) / 1e6

    def bridge(self, private_key: str, usd: float) -> dict:
        """Hyperliquid perps -> this key's own Base address, through CCTP. Returns the exchange response."""
        action = bridge_action(self.address_of(private_key), usd, self.testnet, int(time.time() * 1000))
        signature = self.sign_bridge(private_key, action)
        return self.hl.info.post("/exchange", {"action": action, "nonce": action["nonce"], "signature": signature})

    def wait_for(self, address: str, at_least: float) -> float:
        end, every_s = time.time() + self.wait_s, self.poll_s
        bal = self.usdc_balance(address)
        while bal < at_least and time.time() < end:
            time.sleep(every_s)
            bal = self.usdc_balance(address)
        return bal

    def payment(self, private_key: str, req: dict, x402_version: int, resource_url: str) -> dict:
        """The x402 payment payload for an exact-scheme Base requirement."""
        auth = authorization(self.address_of(private_key), req, int(time.time()))
        sig = self.sign_3009(private_key, eip3009_typed(auth, req))
        inner = {"signature": sig, "authorization": auth}
        if x402_version >= 2:
            return {"x402Version": 2, "resource": {"url": resource_url}, "accepted": req, "payload": inner}
        return {"x402Version": 1, "scheme": "exact", "network": req["network"], "payload": inner}

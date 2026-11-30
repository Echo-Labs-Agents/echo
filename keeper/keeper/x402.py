"""x402 payments on Hyperliquid, both ways.

Follows the draft `exact` scheme for HyperCore: the payment is a gasless, user-signed `sendAsset`
of USDC. There's no facilitator: the server that sells the resource verifies the signature, time
and balance itself, submits the transfer to Hyperliquid's /exchange, then answers.

  - Payer: an own-funds agent fetches a URL; on "402 Payment Required" it checks its deployer's
    payment policy (payments.py), signs the transfer with its account key, and retries.
  - X402Server: Echo's paid endpoints (/x402/*). Revenue goes 100% to the buyback wallet.
    $ECHO holders (proved by a signed header, balance read on Elysium) pay less or nothing.

Signing and recovery come from the Hyperliquid SDK; they're injectable so tests run without it.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Callable

from .hl import action_ok
from .payments import Payments, check_payment, origin_of, safe_host

log = logging.getLogger("x402")

VERSION = 2
PRIMARY_TYPE = "HyperliquidTransaction:SendAsset"
MAX_TIMEOUT_S = 120
CLOCK_SKEW_MS = 5000
MAX_BODY = 256 * 1024
FETCH_TIMEOUT_S = 12
HEADER_PAY = "PAYMENT-SIGNATURE"        # x402 v2 request header (X-PAYMENT accepted too)
HEADER_REQUIRED = "PAYMENT-REQUIRED"
HEADER_RESPONSE = "PAYMENT-RESPONSE"
HEADER_HOLDER = "X-Echo-Holder"
EXPOSE = f"{HEADER_REQUIRED}, {HEADER_RESPONSE}"
ALLOW = f"Content-Type, {HEADER_PAY}, X-PAYMENT, {HEADER_HOLDER}"


def network(testnet: bool) -> str:
    return "hyperliquid:testnet" if testnet else "hyperliquid:mainnet"


def sig_chain_id(testnet: bool) -> str:
    return "0x3e6" if testnet else "0x3e7"   # HyperEVM 998 / 999, as the scheme specifies


def settlement_tx(headers: dict) -> str:
    """The transaction hash a service reports in PAYMENT-RESPONSE (v2) / X-PAYMENT-RESPONSE (v1), if any."""
    h = {str(k).upper(): v for k, v in (headers or {}).items()}
    raw = h.get(HEADER_RESPONSE) or h.get("X-" + HEADER_RESPONSE)
    if not raw:
        return ""
    try:
        tx = str((unb64(raw) or {}).get("transaction") or "")
    except Exception:  # noqa: BLE001 - not our problem if a service sends junk
        return ""
    return tx if re.fullmatch(r"0x[0-9a-fA-F]{64}", tx) else ""


def b64(obj) -> str:
    return base64.b64encode(json.dumps(obj, separators=(",", ":")).encode()).decode()


def unb64(s: str):
    return json.loads(base64.b64decode(s.strip()))


def dec(s) -> Decimal:
    try:
        d = Decimal(str(s))
    except InvalidOperation:
        raise ValueError(f"not an amount: {s!r}") from None
    if not d.is_finite() or d <= 0:
        raise ValueError(f"not an amount: {s!r}")
    return d


def full_action(a: dict, testnet: bool) -> dict:
    """The sendAsset action as signed and as sent to /exchange."""
    return {"type": "sendAsset", "hyperliquidChain": "Testnet" if testnet else "Mainnet",
            "signatureChainId": sig_chain_id(testnet), "destination": a["destination"],
            "sourceDex": a.get("sourceDex", ""), "destinationDex": a.get("destinationDex", "spot"),
            "token": a["token"], "amount": a["amount"], "fromSubAccount": "", "nonce": int(a["nonce"])}


def sdk_sign(private_key: str, action: dict) -> dict:
    from eth_account import Account
    from hyperliquid.utils.signing import SEND_ASSET_SIGN_TYPES, sign_inner, user_signed_payload
    return sign_inner(Account.from_key(private_key), user_signed_payload(PRIMARY_TYPE, SEND_ASSET_SIGN_TYPES, dict(action)))


def sdk_recover(action: dict, signature: dict) -> str:
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from hyperliquid.utils.signing import SEND_ASSET_SIGN_TYPES, user_signed_payload
    data = user_signed_payload(PRIMARY_TYPE, SEND_ASSET_SIGN_TYPES, dict(action))
    return Account.recover_message(encode_typed_data(full_message=data),
                                   vrs=[signature["v"], signature["r"], signature["s"]])


def personal_recover(text: str, signature: str) -> str:
    from eth_account import Account
    from eth_account.messages import encode_defunct
    return Account.recover_message(encode_defunct(text=text), signature=signature)


def pick_requirement(required: dict, testnet: bool) -> dict:
    """The accepts[] entry we can pay: exact scheme, our Hyperliquid network, USDC."""
    for r in (required or {}).get("accepts") or []:
        if r.get("scheme") == "exact" and r.get("network") == network(testnet) \
                and str(r.get("asset", "")).upper().startswith("USDC") and r.get("payTo"):
            dex = (r.get("extra") or {}).get("destinationDex", "spot")
            if dex in ("", "spot"):
                return r
    raise ValueError("the service doesn't accept USDC on Hyperliquid (x402 exact)")


# ------------------------------------------------------------------ HTTP (no redirects, public hosts only)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http_get(url: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    origin = origin_of(url)
    host = origin.split("//", 1)[1].split(":")[0]
    if not safe_host(host):
        raise ValueError("that address isn't reachable from the keeper")
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "EchoLabs-agent/1",
                                               **(headers or {})})
    try:
        r = _opener.open(req, timeout=FETCH_TIMEOUT_S)
        code, hdrs, body = r.status, dict(r.headers), r.read(MAX_BODY + 1)
    except urllib.error.HTTPError as e:
        code, hdrs, body = e.code, dict(e.headers or {}), e.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY]
    return code, {k.upper(): v for k, v in hdrs.items()}, body


def payment_required(code: int, hdrs: dict, body: bytes) -> dict:
    if hdrs.get(HEADER_REQUIRED):
        return unb64(hdrs[HEADER_REQUIRED])
    try:
        return json.loads(body or b"{}")
    except ValueError:
        raise ValueError("the service answered 402 without payment details") from None


def preview(body: bytes, n: int = 4000) -> str:
    return body[:n].decode("utf-8", "replace")


# ------------------------------------------------------------------ buyer: agents paying

def pick_payable(required: dict, testnet: bool, base_ok: bool) -> tuple[str, dict]:
    """("hl" | "base", requirement). Hyperliquid first (no bridging), then Base USDC."""
    try:
        return "hl", pick_requirement(required, testnet)
    except ValueError:
        pass
    if base_ok:
        from .base import is_base_requirement
        for r in (required or {}).get("accepts") or []:
            if is_base_requirement(r):
                return "base", r
    raise ValueError("the service doesn't accept USDC on Hyperliquid or Base (x402 exact)")


class Payer:
    """Pays x402 services for an agent. `account_key(agent)` returns the agent's account key or None:
    own-funds keys, plus pool agents' keys only when pool payments are on (never withdrawal keys)."""

    def __init__(self, hl, db, feed, payments: Payments, controls, modes, account_key: Callable,
                 testnet: bool, dry_run: bool, get=http_get, sign=sdk_sign, base=None, topup_usd: float = 3.0,
                 pool: dict | None = None):
        self.hl, self.db, self.feed, self.payments = hl, db, feed, payments
        self.controls, self.modes = controls, modes
        self.account_key, self.testnet, self.dry_run = account_key, testnet, dry_run
        self.get, self.sign, self.base, self.topup_usd = get, sign, base, topup_usd
        # pool: {"enabled": bool, "dailyUsd": cap, "perPaymentUsd": cap, "services": [{"origin", "payTo"}]}
        self.pool = pool or {"enabled": False}
        self._locks: dict[int, threading.Lock] = {}

    def account_exists(self, address: str) -> bool:
        """Sending to a Hyperliquid address that has never been used costs the SENDER a $1 account fee."""
        try:
            r = self.hl.info.post("/info", {"type": "userRole", "user": address}) or {}
        except Exception:  # noqa: BLE001 - can't tell: don't risk the fee
            return False
        return r.get("role") not in (None, "missing")

    def probe(self, url: str) -> dict:
        """What a URL charges, without paying: for approving a service in the policy."""
        origin = origin_of(url)
        code, hdrs, body = self.get(url)
        if code != 402:
            return {"origin": origin, "status": code, "free": code == 200}
        required = payment_required(code, hdrs, body)
        rail, req = pick_payable(required, self.testnet, self.base is not None)
        price = str(req["amount"]) if rail == "hl" else f"{self._base_usd(req):g}"
        return {"origin": origin, "status": 402, "price": price, "payTo": req["payTo"].lower(),
                "network": req["network"], "rail": rail, "asset": req["asset"],
                "payToExists": self.account_exists(req["payTo"]) if rail == "hl" else True,
                "description": req.get("description") or ((required.get("resource") or {}).get("description"))}

    @staticmethod
    def _base_usd(req: dict) -> float:
        from .base import atomic_amount
        return atomic_amount(req) / 1e6

    def _policy_for(self, agent) -> tuple[dict, bool]:
        mode = self.modes.get(agent.id)
        policy = self.payments.policy(agent.id)
        if mode == "own":
            return policy, False
        if not self.pool.get("enabled"):
            raise ValueError("pool agents can't pay for things yet")
        return {**policy, "dailyUsd": min(policy["dailyUsd"], self.pool["dailyUsd"]),
                "perPaymentUsd": min(policy["perPaymentUsd"], self.pool["perPaymentUsd"])}, True

    def pay(self, agent, url: str) -> dict:
        """Fetch `url` for this agent, paying if the policy allows. Returns status, amount paid, body preview."""
        policy, is_pool = self._policy_for(agent)
        key = self.account_key(agent)
        if not key:
            raise ValueError("payments aren't switched on for this agent's account yet")
        origin = origin_of(url)
        # the keeper only fetches for an agent what its policy could pay for: payments on, service approved
        # (otherwise "Ask your agent" would be a free proxy to any URL, and refusals would hide after a fetch)
        if not policy.get("enabled"):
            raise ValueError("payments are off for this agent")
        if (policy.get("owner") or "").lower() != str(agent.deployer).lower():
            raise ValueError("this agent's payment settings were made by a previous holder; set them again")
        if not self.payments.service(agent.id, origin):
            raise ValueError("that service isn't approved in this agent's payment policy")
        lock = self._locks.setdefault(agent.id, threading.Lock())
        with lock:
            code, hdrs, body = self.get(url)
            if code != 402:
                return {"status": code, "paidUsd": 0, "body": preview(body)}
            required = payment_required(code, hdrs, body)
            rail, req = pick_payable(required, self.testnet, self.base is not None)
            usd = float(dec(req["amount"])) if rail == "hl" else self._base_usd(req)
            pay_to = str(req["payTo"]).lower()
            service = self.payments.service(agent.id, origin)
            if service and pay_to != service["payTo"] and not service["suspended"]:
                self.payments.suspend(agent.id, origin, "pay-to address changed")
                service = self.payments.service(agent.id, origin)
            if is_pool and not any(c["origin"] == origin and c["payTo"] == pay_to for c in self.pool.get("services", [])):
                service = None  # pool agents: Echo-approved services only
            free = self.hl.withdrawable(agent.vault)
            equity = self.hl.book(agent.vault).account_value
            try:
                check_payment(policy, usd, self.payments.spent_today(agent.id),
                              free if rail == "hl" else float("inf"), equity, pay_to, service)
                if rail == "hl" and not self.account_exists(pay_to):
                    raise ValueError("the service's Hyperliquid account doesn't exist yet: Hyperliquid would charge "
                                     "this agent an extra $1 to create it, so the payment was refused")
            except ValueError as e:
                self.payments.record(agent.id, url, origin, usd, pay_to, "refused", str(e))
                raise
            if self.dry_run:
                self.payments.record(agent.id, url, origin, usd, pay_to, "refused", "dry run: not paid")
                return {"status": 402, "paidUsd": 0, "dryRun": True, "price": f"{usd:g}"}
            if rail == "base":
                self._ensure_float(agent, key, usd, policy, free, is_pool)
            pid = self.payments.record(agent.id, url, origin, usd, pay_to, "pending", "Base" if rail == "base" else "")
            if rail == "hl":
                action = {"destination": req["payTo"], "sourceDex": "",
                          "destinationDex": (req.get("extra") or {}).get("destinationDex", "spot"),
                          "token": req["asset"], "amount": str(req["amount"]), "nonce": int(time.time() * 1000)}
                payload = {"x402Version": VERSION, "resource": {"url": url}, "accepted": req,
                           "payload": {"signature": self.sign(key, full_action(action, self.testnet)), "action": action}}
            else:
                payload = self.base.payment(key, req, int(required.get("x402Version") or 2), url)
            token = b64(payload)
            nonce = action["nonce"] if rail == "hl" else None
            try:
                code2, hdrs2, body2 = self.get(url, {HEADER_PAY: token, "X-PAYMENT": token})
            except Exception as e:  # noqa: BLE001 - network error after signing: may or may not have settled
                self._failed_after_send(agent, pid, origin, usd, is_pool, nonce, f"no answer after paying: {e}")
                raise ValueError("the service didn't answer after payment was sent") from e
            if code2 != 200:
                self._failed_after_send(agent, pid, origin, usd, is_pool, nonce, f"HTTP {code2}: {preview(body2, 300)}")
                raise ValueError(f"the service answered {code2} after payment")
            self.payments.update(pid, "paid", "Base" if rail == "base" else "", settlement_tx(hdrs2))
            self.payments.succeeded(agent.id, origin)
            if rail == "hl":
                self._outflow(agent, usd, is_pool)
            self._event(agent, usd, origin, rail)
            return {"status": 200, "paidUsd": usd, "rail": rail, "body": preview(body2),
                    "contentType": hdrs2.get("CONTENT-TYPE", "")}

    def _failed_after_send(self, agent, pid: int, origin: str, usd: float, is_pool: bool, nonce, detail: str) -> None:
        """The service failed after we sent a payment. On Hyperliquid, check whether the transfer actually
        settled: if it did, the money has left the agent, so book it as an outflow (not a trading loss)."""
        self.payments.failed(agent.id, origin)
        if nonce is not None and self._hl_sent(agent.vault, nonce):
            self._outflow(agent, usd, is_pool)
            detail = "paid, but the service failed to answer: " + detail
        self.payments.update(pid, "failed", detail)

    def _hl_sent(self, account: str, nonce: int) -> bool:
        try:
            rows = self.hl.info.post("/info", {"type": "userNonFundingLedgerUpdates", "user": account,
                                               "startTime": int(nonce) - 60_000}) or []
        except Exception:  # noqa: BLE001 - can't tell: leave the books as they are
            return False
        return any(str((r.get("delta") or {}).get("type")) in ("send", "spotTransfer")
                   and int((r.get("delta") or {}).get("nonce") or 0) == int(nonce) for r in rows)

    def _ensure_float(self, agent, key: str, usd: float, policy: dict, free: float, is_pool: bool) -> None:
        """Make sure the agent's Base float covers `usd`, bridging one top-up from Hyperliquid if not."""
        addr = self.base.address_of(key)
        have = self.base.usdc_balance(addr)
        if have >= usd:
            return
        if self.payments.topups_today(agent.id) >= 2:
            raise ValueError("already moved funds to Base twice today; try again tomorrow")
        topup = self.topup_usd
        if free - topup < policy.get("keepUsd", 0):
            raise ValueError(f"not enough free USDC to move ${topup:g} to Base without dipping below "
                             f"${policy['keepUsd']:g} for trading")
        rid = self.payments.record(agent.id, "", "base", topup, addr.lower(), "bridging", "Hyperliquid -> Base")
        r = self.base.bridge(key, topup)
        if not action_ok(r):
            self.payments.update(rid, "failed", f"bridge refused: {r}")
            raise ValueError("Hyperliquid refused the move to Base")
        self._outflow(agent, topup, is_pool)  # the float has left the Hyperliquid account
        arrived = self.base.wait_for(addr, usd)
        if arrived < usd:
            self.payments.update(rid, "bridged", "on its way to Base")
            raise ValueError(f"moving ${topup:g} to Base for payments: it usually lands within a minute, try again")
        self.payments.update(rid, "bridged", f"float on Base: ${arrived:.2f}")
        log.info("agent %s moved $%s to Base (float now $%.2f)", agent.id, topup, arrived)

    def _outflow(self, agent, usd: float, is_pool: bool) -> None:
        """Money leaving the Hyperliquid account. Own funds: lower the high-water mark so it isn't a
        trading loss. Pool (treasury) money: leave the mark alone, so refilling it never counts as profit."""
        st = self.db.agent(agent.id)
        if not is_pool and st and st["hwm_usd"] is not None:
            self.db.add_hwm(agent.id, -usd)
        if self.controls:
            self.controls.flow(agent.id, -usd)

    def _event(self, agent, usd: float, origin: str, rail: str) -> None:
        event = {"type": "paid", "agentId": agent.id, "name": agent.name, "usd": round(usd, 4),
                 "service": origin.split("//", 1)[1], "rail": rail, "time": int(time.time() * 1000)}
        self.db.push_feed(event)
        self.feed.broadcast(event)
        log.info("agent %s paid $%s to %s (%s)", agent.id, usd, origin, rail)


# ------------------------------------------------------------------ seller: Echo's paid endpoints

PRICES = {"ping": Decimal("0.01"), "signals": Decimal("0.01"), "leader": Decimal("0.05")}
DESCRIPTIONS = {
    "ping": "Echo Labs test endpoint: checks your x402 payment loop",
    "signals": "Latest fills from Echo Labs' top-scored active Hyperliquid leaders, with scores",
    "leader": "Echo Labs leader report: score breakdown, 7-day fills, drawdown, active or slipping",
}
HOLDER_TIERS = [  # (minimum $ECHO, {endpoint: price multiplier})
    (5_000_000, {"signals": Decimal(0), "leader": Decimal("0.5"), "ping": Decimal(1)}),
    (1_000_000, {"signals": Decimal("0.5"), "leader": Decimal("0.5"), "ping": Decimal(1)}),
]
FREE_EVERY_S = 10


def holder_message(address: str, t_ms: int) -> str:
    return f"Echo Labs x402: I hold $ECHO at {address.lower()}\n\nTime: {t_ms}"


def price_for(kind: str, holding: float) -> Decimal:
    for minimum, mult in HOLDER_TIERS:
        if holding >= minimum:
            return (PRICES[kind] * mult[kind]).quantize(Decimal("0.0001"))
    return PRICES[kind]


def check_paid_action(action: dict, req: dict, now_ms: int) -> None:
    """MUST checks from the scheme: compare against OUR requirements, never the client's `accepted`."""
    if action.get("token") != req["asset"]:
        raise ValueError("wrong token")
    if dec(action.get("amount")) != dec(req["amount"]):
        raise ValueError("wrong amount")
    if str(action.get("destination", "")).lower() != req["payTo"].lower():
        raise ValueError("wrong recipient")
    if action.get("destinationDex", "spot") != (req.get("extra") or {}).get("destinationDex", "spot"):
        raise ValueError("wrong destination balance")
    if action.get("sourceDex", "") not in ("", "spot"):
        raise ValueError("unsupported source")
    nonce = int(action.get("nonce") or 0)
    if now_ms - nonce > req["maxTimeoutSeconds"] * 1000 or nonce - now_ms > CLOCK_SKEW_MS:
        raise ValueError("payment expired: sign again")


class X402Server:
    def __init__(self, hl, db, chain, pay_to: str, testnet: bool, echo_token: str,
                 recover=sdk_recover, recover_personal=personal_recover, settle=None, base_url: str = ""):
        self.hl, self.db, self.chain = hl, db, chain
        self.pay_to, self.testnet, self.echo_token = pay_to.lower(), testnet, echo_token
        self.recover, self.recover_personal = recover, recover_personal
        self.settle = settle or self._settle
        self.base_url = base_url.rstrip("/")
        self._asset: str | None = None
        self._holdings: dict[str, tuple[float, float]] = {}
        self._free_at: dict[str, float] = {}
        self._fills: dict[str, tuple[float, list]] = {}
        self._lock = threading.Lock()
        self.db.x("""CREATE TABLE IF NOT EXISTS x402_sales (
            payer TEXT, nonce INTEGER, endpoint TEXT, amount_usd REAL, created INTEGER,
            PRIMARY KEY (payer, nonce))""")

    @property
    def enabled(self) -> bool:
        return bool(self.pay_to)

    # ---------------- helpers
    def asset(self) -> str:
        if not self._asset:
            meta = self.hl.info.spot_meta()
            usdc = next(t for t in meta["tokens"] if t["name"] == "USDC")
            self._asset = f"USDC:{usdc['tokenId']}"
        return self._asset

    def requirement(self, kind: str, price: Decimal, url: str) -> dict:
        return {"scheme": "exact", "network": network(self.testnet), "asset": self.asset(),
                "amount": format(price.normalize(), "f"), "payTo": self.pay_to, "maxTimeoutSeconds": MAX_TIMEOUT_S,
                "resource": url, "description": DESCRIPTIONS[kind], "mimeType": "application/json",
                "extra": {"destinationDex": "", "name": "Echo Labs"}}

    def holding(self, headers: dict) -> tuple[str | None, float]:
        """($ECHO holder address, balance) from a signed X-Echo-Holder header, else (None, 0)."""
        raw = headers.get(HEADER_HOLDER.upper()) or headers.get(HEADER_HOLDER)
        if not raw or not self.echo_token:
            return None, 0.0
        try:
            h = unb64(raw)
            addr, t_ms = str(h["address"]).lower(), int(h["time"])
            if abs(time.time() * 1000 - t_ms) > 10 * 60 * 1000:
                return None, 0.0
            if self.recover_personal(holder_message(addr, t_ms), h["signature"]).lower() != addr:
                return None, 0.0
        except Exception:  # noqa: BLE001 - a bad header just means no perk
            return None, 0.0
        cached = self._holdings.get(addr)
        if cached and time.time() - cached[0] < 600:
            return addr, cached[1]
        try:
            bal = self.chain.erc20_balance(self.echo_token, addr) / 1e18
        except Exception as e:  # noqa: BLE001
            log.warning("holder balance %s: %s", addr, e)
            bal = 0.0
        self._holdings[addr] = (time.time(), bal)
        return addr, bal

    def _settle(self, action: dict, signature: dict) -> bool:
        body = {"action": action, "nonce": action["nonce"], "signature": signature}
        r = self.hl.info.post("/exchange", body)
        return isinstance(r, dict) and r.get("status") == "ok" and (r.get("response") or {}).get("type") == "default"

    def _recent_fills(self, addr: str, n: int) -> list:
        hit = self._fills.get(addr)
        if hit and time.time() - hit[0] < 30:
            return hit[1]
        fills = self.hl.info.post("/info", {"type": "userFills", "user": addr, "aggregateByTime": True}) or []
        fills = sorted(fills, key=lambda f: -int(f.get("time") or 0))[:n]
        self._fills[addr] = (time.time(), fills)
        return fills

    # ---------------- resources
    def resource(self, kind: str, arg: str | None):
        if kind == "ping":
            return {"ok": True, "service": "Echo Labs", "time": int(time.time() * 1000)}
        if kind == "signals":
            out = []
            for l in self.db.top_leaders(10):
                for f in self._recent_fills(l["address"], 15):
                    out.append({"leader": l["address"], "score": l.get("score"), "coin": f.get("coin"),
                                "dir": f.get("dir"), "side": f.get("side"), "px": f.get("px"), "sz": f.get("sz"),
                                "time": f.get("time")})
            out.sort(key=lambda x: -int(x["time"] or 0))
            return {"asOf": int(time.time() * 1000), "fills": out[:50]}
        if kind == "leader":
            row = self.db.leader(arg or "")
            fills = self.hl.info.post("/info", {"type": "userFillsByTime", "user": arg,
                                                "startTime": int(time.time() * 1000) - 7 * 86_400_000,
                                                "aggregateByTime": True}) or []
            fills = sorted(fills, key=lambda f: -int(f.get("time") or 0))[:100]
            return {"leader": row, "fills7d": fills, "asOf": int(time.time() * 1000)}
        raise KeyError(kind)

    def route(self, path: str) -> tuple[str, str | None] | None:
        parts = [p for p in path.split("/") if p]
        if len(parts) == 2 and parts[0] == "x402" and parts[1] in ("ping", "signals"):
            return parts[1], None
        if len(parts) == 3 and parts[0] == "x402" and parts[1] == "leader":
            addr = parts[2].lower()
            if len(addr) == 42 and addr.startswith("0x") and self.db.leader(addr):
                return "leader", addr
            return "missing", None
        return None

    # ---------------- HTTP entry point
    def handle(self, path: str, headers: dict) -> tuple[int, dict, bytes] | None:
        """(status, extra headers, body) for /x402/* paths, else None."""
        r = self.route(path)
        if r is None or not self.enabled:
            return None
        kind, arg = r
        if kind == "missing":
            return 404, {}, b'{"error":"unknown leader: only scored wallets have reports"}'
        headers = {k.upper(): v for k, v in headers.items()}
        url = f"{self.base_url}{path}"
        holder, held = self.holding(headers)
        price = price_for(kind, held)
        if price == 0:
            with self._lock:
                last = self._free_at.get(holder or "", 0)
                if time.time() - last < FREE_EVERY_S:
                    return 429, {}, json.dumps({"error": f"free tier: one call every {FREE_EVERY_S}s"}).encode()
                self._free_at[holder or ""] = time.time()
            return 200, {}, json.dumps(self.resource(kind, arg)).encode()
        req = self.requirement(kind, price, url)
        raw = headers.get(HEADER_PAY) or headers.get("X-PAYMENT")
        if not raw:
            return self._ask(req, kind, url, "payment required")
        try:
            pay = unb64(raw)
            if int(pay.get("x402Version", 0)) != VERSION:
                raise ValueError("unsupported x402 version")
            action, signature = pay["payload"]["action"], pay["payload"]["signature"]
            now = int(time.time() * 1000)
            check_paid_action(action, req, now)
            act = full_action(action, self.testnet)
            payer = self.recover(act, signature).lower()
            if int(payer, 16) == 0:
                raise ValueError("bad signature")
            free = self.hl.withdrawable(payer) if act["sourceDex"] == "" else self.hl.spot_balance(payer, "USDC")
            if free < float(dec(req["amount"])):
                raise ValueError("payer's balance is too low")
            data = json.dumps(self.resource(kind, arg)).encode()  # before taking the money: a failure here costs the buyer nothing
            with self._lock:
                if self.db.q("SELECT 1 FROM x402_sales WHERE payer=? AND nonce=?", (payer, act["nonce"])):
                    raise ValueError("payment already used")
                self.db.x("INSERT INTO x402_sales(payer, nonce, endpoint, amount_usd, created) VALUES (?,?,?,?,?)",
                          (payer, act["nonce"], kind, float(dec(req["amount"])), int(time.time())))
            try:
                ok = self.settle(act, signature)
            except Exception as e:  # noqa: BLE001 - network trouble: the sale didn't happen
                log.warning("x402 settle error: %s", e)
                ok = False
            if not ok:
                self.db.x("DELETE FROM x402_sales WHERE payer=? AND nonce=?", (payer, act["nonce"]))
                raise ValueError("Hyperliquid rejected the transfer")
        except (ValueError, KeyError, TypeError) as e:
            return self._ask(req, kind, url, str(e))
        log.info("x402 sale: %s paid $%s for %s", payer, req["amount"], kind)
        resp = b64({"success": True, "transaction": "", "network": req["network"], "payer": payer})
        return 200, {HEADER_RESPONSE: resp}, data

    def public(self) -> dict:
        """Echo's own x402 sales so far: count, USDC earned (all of it goes to the buyback wallet)."""
        r = self.db.q("SELECT COUNT(*) n, COALESCE(SUM(amount_usd), 0) usd FROM x402_sales")[0]
        return {"count": int(r["n"]), "usd": round(float(r["usd"]), 4)}

    def _ask(self, req: dict, kind: str, url: str, error: str) -> tuple[int, dict, bytes]:
        body = {"x402Version": VERSION, "error": error,
                "resource": {"url": url, "description": DESCRIPTIONS[kind], "mimeType": "application/json"},
                "accepts": [req]}
        return 402, {HEADER_REQUIRED: b64(body)}, json.dumps(body).encode()

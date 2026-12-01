"""Hyperliquid access through the official SDK (hyperliquid-python-sdk).

Each agent has its own plain Hyperliquid account. That account approves one API wallet,
and the keeper trades with that API wallet: it can place orders but cannot withdraw.
Agent account keys (which CAN withdraw) never leave your Mac.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time

from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants

from .sizing import Book

log = logging.getLogger("hl")


def base_url(testnet: bool) -> str:
    return constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL


class HL:
    def __init__(self, testnet: bool, agent_keys: dict[str, str] | None = None, with_ws: bool = True):
        self.url = base_url(testnet)
        self.info = Info(self.url, skip_ws=not with_ws)
        self.agent_keys = {k.lower(): v for k, v in (agent_keys or {}).items()}
        self._exchanges: dict[str, Exchange] = {}
        self._meta_lock = threading.Lock()
        self._meta: dict[str, dict] = {}
        self._meta_at = 0.0
        self._mids: dict[str, float] = {}
        self._mids_at = 0.0
        self._lev_set: set[tuple[str, str]] = set()
        self._abstraction: dict[str, tuple[float, str]] = {}
        # agents copy in parallel: one signing key never sends two actions at once (Hyperliquid nonces are
        # millisecond timestamps, so two orders from one key in the same ms would clash)
        self._sign_locks: dict[str, threading.Lock] = {}
        self._sign_locks_lock = threading.Lock()

    def _signer_lock(self, account: str) -> threading.Lock:
        secret = self.agent_keys.get(account.lower())
        key = hashlib.sha256(secret.encode()).hexdigest()[:16] if secret else account.lower()
        with self._sign_locks_lock:
            return self._sign_locks.setdefault(key, threading.Lock())

    # ------------------------------------------------------------ market data

    def meta(self) -> dict[str, dict]:
        """coin -> {szDecimals, maxLeverage}, refreshed every 10 min."""
        with self._meta_lock:
            if time.time() - self._meta_at > 600:
                m = self.info.meta()
                self._meta = {u["name"]: u for u in m["universe"] if not u.get("isDelisted")}
                self._meta_at = time.time()
            return self._meta

    def mids(self) -> dict[str, float]:
        if time.time() - self._mids_at > 1.0:
            self._mids = {k: float(v) for k, v in self.info.all_mids().items()}
            self._mids_at = time.time()
        return self._mids

    def coin_max_leverage(self) -> dict[str, int]:
        return {c: int(u["maxLeverage"]) for c, u in self.meta().items()}

    # ------------------------------------------------------------ accounts

    def abstraction(self, address: str) -> str:
        """Hyperliquid account mode: "unifiedAccount", "portfolioMargin" or "disabled" (classic).
        Cached for an hour; accounts rarely switch."""
        a = address.lower()
        hit = self._abstraction.get(a)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        mode = "disabled"
        try:
            r = self.info.post("/info", {"type": "userAbstraction", "user": address})
            if isinstance(r, str):
                mode = r
            elif isinstance(r, dict):
                mode = r.get("abstraction") or r.get("type") or mode
        except Exception as e:  # noqa: BLE001 - don't remember a guess: ask again next time
            log.warning("userAbstraction %s: %s", address, e)
            return mode
        self._abstraction[a] = (time.time(), mode)
        return mode

    def book(self, address: str) -> Book:
        s = self.info.user_state(address)
        positions, entries = {}, {}
        for ap in s.get("assetPositions", []):
            p = ap["position"]
            sz = float(p["szi"])
            if sz:
                positions[p["coin"]] = sz
                if p.get("entryPx"):
                    entries[p["coin"]] = float(p["entryPx"])
        equity = float(s["marginSummary"]["accountValue"])
        # Unified / portfolio-margin accounts keep their USDC in the shared spot balance, so the
        # perps account value alone can read ~0 while the account is actually funded and trading.
        if self.abstraction(address) != "disabled":
            equity += self.spot_balance_total(address, "USDC")
        return Book(equity, positions, entries)

    def holdings_usd(self, address: str) -> float:
        """Everything the account holds, for deciding whether its NFT may change hands: the perps
        account value plus every spot balance (USDC bridged in from HyperEVM lands in spot, whatever the
        account mode). Any non-USDC spot token counts as plenty, since we don't price it here. Raises if
        either read fails, so the caller can keep the token locked."""
        s = self.info.user_state(address)
        total = float(s["marginSummary"]["accountValue"])
        for b in self.info.spot_user_state(address).get("balances", []):
            amt = float(b.get("total") or 0)
            if amt <= 0:
                continue
            if b["coin"] in ("USDC", "USDT0", "USDH", "USDE"):
                total += amt
            else:
                return float("inf")
        return total

    def spot_balance_total(self, address: str, coin: str) -> float:
        for b in self.info.spot_user_state(address).get("balances", []):
            if b["coin"] == coin:
                return float(b["total"])
        return 0.0

    def withdrawable(self, address: str) -> float:
        return float(self.info.user_state(address).get("withdrawable", 0))

    def spot_balance(self, address: str, coin: str) -> float:
        for b in self.info.spot_user_state(address).get("balances", []):
            if b["coin"] == coin:
                return float(b["total"]) - float(b.get("hold", 0))
        return 0.0

    def day_pnl(self, address: str) -> tuple[float, float] | None:
        """(pnl over the last 24h, account value 24h ago). Transfers in and out don't count
        as PnL, so funding an agent can't distort its daily stop. Perps only ("perpDay"): coins the
        agent holds in spot from dip buys must never trip its trading stop."""
        try:
            periods = dict(self.info.post("/info", {"type": "portfolio", "user": address}))
            day = periods.get("perpDay") or periods.get("day") or {}
            pnl = [float(v) for _, v in day.get("pnlHistory", [])]
            av = [float(v) for _, v in day.get("accountValueHistory", [])]
            if not pnl or not av:
                return None
            return pnl[-1] - pnl[0], av[0]
        except Exception as e:  # noqa: BLE001
            log.warning("portfolio %s: %s", address, e)
            return None

    # ------------------------------------------------------------ trading (agent API wallets)

    def has_key(self, account: str) -> bool:
        return account.lower() in self.agent_keys

    def exchange_for(self, account: str) -> Exchange:
        a = account.lower()
        if a not in self._exchanges:
            key = self.agent_keys.get(a)
            if not key:
                raise RuntimeError(f"no API wallet key for agent account {account}")
            self._exchanges[a] = Exchange(Account.from_key(key), self.url, account_address=account)
        return self._exchanges[a]

    def ensure_leverage(self, account: str, coin: str, leverage: int) -> None:
        key = (account.lower(), coin, leverage)  # re-set when a deployer lowers the agent's leverage
        if key in self._lev_set:
            return
        with self._signer_lock(account):
            r = self.exchange_for(account).update_leverage(leverage, coin, True)
        if r.get("status") != "ok":
            log.warning("update_leverage %s %s: %s", account, coin, r)
            return  # not cached: tried again before the next order
        self._lev_set.add(key)

    def market(self, account: str, coin: str, size: float, slippage: float) -> dict:
        """size > 0 buys, size < 0 sells."""
        with self._signer_lock(account):
            return self.exchange_for(account).market_open(coin, size > 0, abs(size), None, slippage)

    def close(self, account: str, coin: str, slippage: float) -> dict:
        with self._signer_lock(account):
            return self.exchange_for(account).market_close(coin, None, None, slippage)

    # ------------------------------------------------------------ websocket

    def on_fills(self, address: str, callback) -> int:
        return self.info.subscribe({"type": "userFills", "user": address}, callback)

    def off_fills(self, address: str, sub_id: int) -> None:
        try:
            self.info.unsubscribe({"type": "userFills", "user": address}, sub_id)
        except Exception as e:  # noqa: BLE001
            log.warning("unsubscribe %s: %s", address, e)


def order_ok(resp: dict) -> bool:
    try:
        if resp.get("status") != "ok":
            return False
        statuses = resp["response"]["data"]["statuses"]
        return all("error" not in s for s in statuses)
    except (KeyError, TypeError):
        return False


def action_ok(resp: dict) -> bool:
    return isinstance(resp, dict) and resp.get("status") == "ok"


def direction(fill: dict) -> str:
    """Hyperliquid fill 'dir' -> LONG / SHORT / CLOSE for the feed."""
    d = fill.get("dir", "")
    if d.startswith("Open Long"):
        return "LONG"
    if d.startswith("Open Short"):
        return "SHORT"
    if d.startswith("Close") or d.startswith("Long >") or d.startswith("Short >"):
        return "CLOSE"
    return "LONG" if fill.get("side") == "B" else "SHORT"

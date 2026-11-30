"""Dip buys: agents put part of their daily pool funding into HYPE and KNTQ when they dip.

Money path (see funding.py): the deployer picks a % of each pool payout; that part is sent to the
agent's SPOT balance instead of its trading (perps) balance and tracked as its dip bucket. On the
classic accounts agents use, spot balances aren't trading equity, so the bucket and everything it buys
stay out of the copier's sizing, the high-water mark / profit split and the daily stop.

Every few minutes, for each Live agent with dip buys on:
  - a dip is the spot price at least `trigger`% below its 7-day high (hourly candles);
  - on a dip the agent buys one tranche (a third of its bucket, at least the $10 minimum order),
    then waits: the next buy of that asset needs 12 hours to pass or the price to fall another
    half-trigger below its last buy, so it ladders into deeper dips instead of spending it all at once;
  - both trade against USDC on Hyperliquid spot (HYPE/USDC, KNTQ/USDC; the KNTQ/USDH book is empty);
  - "target" mode sells each buy (lot) once it's up `target`% (default 30%) and puts the USDC back in
    the bucket; "hold" mode keeps everything for the long term.
Orders are spot market orders from the agent's own API wallet, inside its own account.

The pure functions are unit-tested; DipBuyer wraps Hyperliquid and the database.
"""

from __future__ import annotations

import logging
import math
import threading
import time

from .hl import order_ok

log = logging.getLogger("dipbuy")

MIN_ORDER_USD = 11.0          # Hyperliquid's spot minimum is $10; a little headroom for slippage
TRANCHES = 3                  # each dip buy spends about a third of the bucket
COOLDOWN_SECS = 12 * 3600
LOOKBACK_SECS = 7 * 86400
SPOT_SLIPPAGE = 0.02
RUN_EVERY_SECS = 300
STABLE = "USDC"
ROUTES = {"HYPE": ["HYPE/USDC"], "KNTQ": ["KNTQ/USDC"]}  # the spot pair each asset is bought on


def floor_to(x: float, decimals: int) -> float:
    f = 10 ** decimals
    return math.floor(x * f + 1e-9) / f


def is_dip(mid: float, high: float, trigger_pct: float) -> bool:
    """Pure: price at least trigger% below the recent high."""
    return high > 0 and mid > 0 and mid <= high * (1 - trigger_pct / 100)


def can_buy_again(now: float, last: dict | None, mid: float, trigger_pct: float) -> bool:
    """Pure: after a buy, wait COOLDOWN_SECS, unless the price has fallen another half-trigger below it."""
    if not last:
        return True
    if now - last["bought"] >= COOLDOWN_SECS:
        return True
    return mid <= last["px"] * (1 - trigger_pct / 200)


def tranche(bucket_usd: float, free_usdc: float, n_assets: int) -> float:
    """Pure: USDC for one dip buy. A third of this asset's part of the bucket, but at least the minimum
    order, never more than what's actually there. 0 when the bucket can't cover a minimum order."""
    avail = min(bucket_usd, free_usdc)
    if avail < MIN_ORDER_USD:
        return 0.0
    share = bucket_usd / max(n_assets, 1)
    return floor_to(min(avail, max(MIN_ORDER_USD, share / TRANCHES)), 2)


def lots_to_sell(lots: list[dict], mid: float, target_pct: float) -> list[dict]:
    """Pure: open lots that are up at least target%."""
    return [l for l in lots if not l.get("sold") and l["px"] > 0 and mid >= l["px"] * (1 + target_pct / 100)]


def bag_summary(lots: list[dict], mids: dict[str, float]) -> dict:
    """Pure: what an agent holds from dip buys, per asset: quantity, cost, value, and what target sells made."""
    out: dict[str, dict] = {}
    for l in lots:
        a = out.setdefault(l["asset"], {"qty": 0.0, "cost": 0.0, "value": 0.0, "lots": 0, "realized": 0.0})
        if l.get("sold"):
            a["realized"] += (l.get("sold_usd") or 0) - l["usd"]
            continue
        a["qty"] += l["qty"]
        a["cost"] += l["usd"]
        a["lots"] += 1
    for asset, a in out.items():
        a["value"] = a["qty"] * mids.get(asset, 0.0)
        a["pnl"] = a["value"] - a["cost"]
        for k in ("qty", "cost", "value", "realized", "pnl"):
            a[k] = round(a[k], 6 if k == "qty" else 2)
    return out


class DipBuyer:
    def __init__(self, hl, db, copier, feed=None, slippage: float = SPOT_SLIPPAGE, dry_run: bool = False,
                 now=time.time, sleep=time.sleep):
        self.hl, self.db, self.copier, self.feed = hl, db, copier, feed
        self.slippage, self.dry_run = slippage, dry_run
        self.now, self.sleep = now, sleep
        self._mids: dict[str, float] = {}       # asset -> USD price, from the last run
        self._lock = threading.Lock()

    # ------------------------------------------------------------ market data

    def _meta(self) -> dict:
        """pair name ("HYPE/USDC") -> {"coin": "@107", "szDecimals": base token decimals}."""
        m = self.hl.info.spot_meta()
        toks = {t["index"]: t for t in m["tokens"]}
        out = {}
        for u in m["universe"]:
            b, q = (toks.get(i) for i in u["tokens"])
            if b and q:
                out[f"{b['name']}/{q['name']}"] = {"coin": u["name"], "szDecimals": int(b.get("szDecimals", 2))}
        return out

    def prices(self, meta: dict) -> dict[str, float]:
        """Asset -> USD price (mid of its USDC pair)."""
        mids = {k: float(v) for k, v in self.hl.info.all_mids().items()}
        out = {}
        for asset, route in ROUTES.items():
            p = meta.get(route[-1])
            out[asset] = mids.get(p["coin"], 0.0) if p else 0.0
        return out

    def high_7d(self, meta: dict, asset: str) -> float:
        end = int(self.now() * 1000)
        candles = self.hl.info.candles_snapshot(ROUTES[asset][-1], "1h", end - LOOKBACK_SECS * 1000, end) or []
        return max((float(c["h"]) for c in candles), default=0.0)

    # ------------------------------------------------------------ orders

    def _ex(self, account: str):
        return self.hl.exchange_for(account)

    def _spot_buy(self, account: str, meta: dict, pair: str, quote_amt: float, px: float) -> tuple[float, float]:
        """Market-buy with about `quote_amt` of the pair's quote. Sized a little under it, so slippage can't
        push the cost past what's there. Returns (base received, quote spent), read from the balances."""
        p = meta[pair]
        size = floor_to(quote_amt * (1 - self.slippage - 0.005) / px, p["szDecimals"])
        if size <= 0:
            return 0.0, 0.0
        base, quote = pair.split("/")
        b0, q0 = self.hl.spot_balance(account, base), self.hl.spot_balance(account, quote)
        resp = self._ex(account).market_open(pair, True, size, None, self.slippage)
        if not order_ok(resp):
            raise RuntimeError(f"{pair} buy refused: {resp}")
        self.sleep(1.5)
        return (max(0.0, self.hl.spot_balance(account, base) - b0),
                max(0.0, q0 - self.hl.spot_balance(account, quote)))

    def _spot_sell(self, account: str, meta: dict, pair: str, qty: float) -> float:  # noqa: D401
        """Market-sell `qty` of the pair's base; returns the quote amount received."""
        p = meta[pair]
        size = floor_to(qty, p["szDecimals"])
        if size <= 0:
            return 0.0
        quote = pair.split("/")[1]
        before = self.hl.spot_balance(account, quote)
        resp = self._ex(account).market_open(pair, False, size, None, self.slippage)
        if not order_ok(resp):
            raise RuntimeError(f"{pair} sell refused: {resp}")
        self.sleep(1.5)
        return max(0.0, self.hl.spot_balance(account, quote) - before)

    def buy(self, a, meta: dict, asset: str, usd: float, prices: dict) -> dict | None:
        """One tranche of `asset` for about `usd` USDC. Returns the lot, or None."""
        qty, cost = self._spot_buy(a.vault, meta, ROUTES[asset][-1], usd, prices[asset])
        self.db.dip_credit(a.id, -cost)
        if qty <= 0 or cost <= 0:
            return None
        px = cost / qty
        self.db.x("INSERT INTO dip_lots(agent_id, asset, qty, px, usd, bought) VALUES (?,?,?,?,?,?)",
                  (a.id, asset, qty, px, cost, int(self.now())))
        usd = cost
        lot = {"asset": asset, "qty": qty, "px": px, "usd": cost}
        self._event(a, "dipbuy", asset=asset, usd=round(usd, 2), qty=qty, px=px)
        log.info("agent %s dip-bought %.6f %s for $%.2f (px %.4f)", a.id, qty, asset, usd, px)
        return lot

    def sell(self, a, meta: dict, lot: dict, prices: dict) -> float:
        """Sell one lot. The lot is marked sold as soon as the asset is sold, so a failure in a later step
        can never sell another lot's coins in its place."""
        asset = lot["asset"]
        qty = min(lot["qty"], self.hl.spot_balance(a.vault, asset))
        usd = self._spot_sell(a.vault, meta, ROUTES[asset][-1], qty)
        if usd <= 0:
            return 0.0
        self.db.x("UPDATE dip_lots SET sold=?, sold_px=?, sold_usd=? WHERE id=?",
                  (int(self.now()), usd / qty if qty else 0, usd, lot["id"]))
        self.db.dip_credit(a.id, usd)
        self._event(a, "dipsell", asset=asset, usd=round(usd, 2), gain=round(usd - lot["usd"], 2))
        log.info("agent %s sold its %s dip lot for $%.2f (cost $%.2f)", a.id, asset, usd, lot["usd"])
        return usd

    # ------------------------------------------------------------ the loop

    def _lots(self, agent_id: int, open_only: bool = True) -> list[dict]:
        sql = "SELECT * FROM dip_lots WHERE agent_id=?" + (" AND sold=0" if open_only else "") + " ORDER BY bought"
        return [dict(r) for r in self.db.q(sql, (agent_id,))]

    def run(self) -> None:
        agents = []
        for a in list(self.copier.agents.values()):
            if a.status != "Live" or not int(a.vault, 16) or not self.hl.has_key(a.vault):
                continue
            ctl = self.copier.controls.get(a.id)
            d = ctl.get("dip") or {}
            if ctl.get("paused"):
                continue
            if d.get("on") or (d.get("mode") == "target" and self._lots(a.id)):
                agents.append((a, d))
        if not agents:
            return
        meta = self._meta()
        prices = self.prices(meta)
        self._mids = prices
        highs: dict[str, float] = {}
        now = self.now()
        for a, d in agents:
            try:
                self._one(a, d, meta, prices, highs, now)
            except Exception:  # noqa: BLE001
                log.exception("dip buys for agent %s", a.id)

    def _one(self, a, d: dict, meta: dict, prices: dict, highs: dict, now: float) -> None:
        lots = self._lots(a.id)
        # target mode: take profit on lots that are up enough (also after dip buys were switched off)
        if d.get("mode", "target") == "target":
            for lot in lots:
                mid = prices.get(lot["asset"], 0.0)
                if lots_to_sell([lot], mid, float(d.get("target", 30))):
                    if self.dry_run:
                        log.info("DRY_RUN agent %s would sell %s lot %s", a.id, lot["asset"], lot["id"])
                        continue
                    self.sell(a, meta, lot, prices)
        if not d.get("on"):
            return
        assets = [x for x in d.get("assets") or [] if x in ROUTES and all(p in meta for p in ROUTES[x])]
        bucket = self.db.dip_bucket(a.id)["usd"]
        if bucket < MIN_ORDER_USD:
            return
        for asset in assets:
            mid = prices.get(asset, 0.0)
            if asset not in highs:
                highs[asset] = self.high_7d(meta, asset)
            trigger = float(d.get("trigger", 10))
            if not is_dip(mid, highs[asset], trigger):
                continue
            last = next((l for l in reversed(self._lots(a.id, open_only=False)) if l["asset"] == asset), None)
            if not can_buy_again(now, last, mid, trigger):
                continue
            free = self.hl.spot_balance(a.vault, STABLE)
            usd = tranche(self.db.dip_bucket(a.id)["usd"], free, len(assets))
            if usd <= 0:
                return
            if self.dry_run:
                log.info("DRY_RUN agent %s would dip-buy $%.2f of %s (%.4f vs 7d high %.4f)", a.id, usd, asset,
                         mid, highs[asset])
                continue
            self.buy(a, meta, asset, usd, prices)

    def _event(self, a, kind: str, **fields) -> None:
        event = {"type": kind, "agentId": a.id, "name": a.name, "time": int(self.now() * 1000), **fields}
        try:
            self.db.push_feed(event)
            if self.feed:
                self.feed.broadcast(event)
        except Exception:  # noqa: BLE001
            log.exception("feed event")

    def view(self, agent_id: int) -> dict:
        """For the site: bucket, holdings and results. Prices from the last run (no extra API calls)."""
        lots = self._lots(agent_id, open_only=False)
        b = self.db.dip_bucket(agent_id)
        return {"bucket": round(b["usd"], 2), "received": round(b["received"], 2),
                "holdings": bag_summary(lots, self._mids), "prices": dict(self._mids)}

    def loop(self, every: float = RUN_EVERY_SECS) -> None:
        self.sleep(90)
        while True:
            try:
                with self._lock:
                    self.run()
            except Exception:  # noqa: BLE001
                log.exception("dip buys failed")
            self.sleep(every)

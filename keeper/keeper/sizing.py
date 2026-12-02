"""Pure sizing and risk math. No network, no SDKs, so it can be unit-tested anywhere.

How an agent copies its leaders
-------------------------------
Each agent splits its equity into equal "sleeves", one per leader it follows.
For every coin a leader holds, the agent targets the same exposure *relative to equity*:

    leader exposure  = leader_size * price / leader_account_value   (e.g. +3.0 = 3x long)
    sleeve notional  = leader exposure * (agent_equity / n_leaders)

Sleeves are summed per coin, then the agent's caps are applied:

    per-coin cap  : |notional| <= equity * max_position_bps/10_000 * max_leverage
    coin leverage : |notional| <= equity * min(max_leverage, coin's exchange max leverage)
    gross cap     : sum |notional| <= equity * max_leverage   (scaled down proportionally)

Mirroring target positions (instead of replaying each fill) means a missed websocket
message is fixed on the next reconcile, and partial fills don't drift.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

BPS = 10_000
MIN_ORDER_USD = 10.0  # Hyperliquid's minimum order value
# A copy that comes out under the minimum is placed at this size instead (a little over the minimum, so price
# moves and size rounding don't push it back under), as long as the agent's caps allow it.
MIN_BUMP_USD = 11.0


@dataclass(frozen=True)
class Caps:
    max_leverage: int
    max_position_bps: int
    daily_stop_bps: int


@dataclass
class Book:
    """A trader's account snapshot: equity and signed sizes per coin (+long, -short)."""

    account_value: float
    positions: dict[str, float] = field(default_factory=dict)
    entries: dict[str, float] = field(default_factory=dict)  # coin -> entry price (agent books)


@dataclass(frozen=True)
class OrderPlan:
    coin: str
    delta: float  # signed size to trade: +buy, -sell
    closing: bool  # True when the target is flat and we hold a position


def target_positions(
    agent_equity: float,
    leaders: list[Book],
    mids: dict[str, float],
    caps: Caps,
    coin_max_leverage: dict[str, int] | None = None,
) -> dict[str, float]:
    """Signed target size per coin for the agent."""
    if agent_equity <= 0:
        return {}
    live = [b for b in leaders if b.account_value > 0]
    if not live:
        return {}

    sleeve = agent_equity / len(live)
    notional: dict[str, float] = defaultdict(float)
    for book in live:
        for coin, size in book.positions.items():
            px = mids.get(coin)
            if not px or size == 0:
                continue
            exposure = size * px / book.account_value
            notional[coin] += exposure * sleeve

    per_coin_cap = agent_equity * caps.max_position_bps / BPS * caps.max_leverage
    capped: dict[str, float] = {}
    for coin, n in notional.items():
        limit = per_coin_cap
        if coin_max_leverage and coin in coin_max_leverage:
            limit = min(limit, agent_equity * min(caps.max_leverage, coin_max_leverage[coin]))
        capped[coin] = max(-limit, min(limit, n))

    gross = sum(abs(n) for n in capped.values())
    gross_cap = agent_equity * caps.max_leverage
    if gross > gross_cap > 0:
        scale = gross_cap / gross
        capped = {c: n * scale for c, n in capped.items()}

    return {c: n / mids[c] for c, n in capped.items() if n != 0}


def plan_orders(
    current: dict[str, float],
    target: dict[str, float],
    mids: dict[str, float],
    min_usd: float = MIN_ORDER_USD,
    drift: float = 0.05,
) -> list[OrderPlan]:
    """Orders that move `current` to `target`.

    Skips trades under min_usd, and skips adjustments smaller than `drift` (5%) of the
    target size, so the agent doesn't churn fees on tiny rebalances. Closing a position
    whose target is flat always goes through.
    """
    plans: list[OrderPlan] = []
    for coin in sorted(set(current) | set(target)):
        px = mids.get(coin)
        if not px:
            continue
        cur = current.get(coin, 0.0)
        tgt = target.get(coin, 0.0)
        delta = tgt - cur
        if delta == 0:
            continue
        closing = tgt == 0 and cur != 0
        if not closing:
            if abs(delta) * px < min_usd:
                continue
            if tgt != 0 and abs(delta) < drift * abs(tgt):
                continue
        plans.append(OrderPlan(coin, delta, closing))
    return plans


def scale_targets(target: dict[str, float], mult: float, mids: dict[str, float], caps: Caps, equity: float,
                  coin_max_leverage: dict[str, int] | None = None) -> dict[str, float]:
    """Copy at `mult` times the traders' relative exposure, inside the same caps target_positions applies
    (per-coin cap, the coin's exchange max leverage, and the gross cap). mult 1 returns the targets unchanged."""
    if mult == 1 or equity <= 0:
        return dict(target)
    per_coin_cap = equity * caps.max_position_bps / BPS * caps.max_leverage
    out: dict[str, float] = {}
    for coin, size in target.items():
        px = mids.get(coin)
        if not px or not size:
            continue
        limit = per_coin_cap
        if coin_max_leverage and coin in coin_max_leverage:
            limit = min(limit, equity * min(caps.max_leverage, coin_max_leverage[coin]))
        n = max(-limit, min(limit, size * px * mult))
        out[coin] = n
    gross = sum(abs(n) for n in out.values())
    gross_cap = equity * caps.max_leverage
    if gross > gross_cap > 0:
        out = {c: n * gross_cap / gross for c, n in out.items()}
    return {c: n / mids[c] for c, n in out.items() if n}


def floor_small(current: dict[str, float], target: dict[str, float], mids: dict[str, float], caps: Caps,
                equity: float, min_usd: float = MIN_BUMP_USD) -> tuple[dict[str, float], set[str]]:
    """Lift copies too small to place up to the minimum order, within the agent's caps.

    A small agent copying a big trader often gets a target worth a couple of dollars, under Hyperliquid's $10
    minimum, so the trade used to be skipped. Here a target under `min_usd` becomes `min_usd` on the same side
    when that fits the per-coin cap and the gross cap. A position the agent already holds on that side is never
    cut below `min_usd` (it would be left as dust); it is trimmed to `min_usd` at most, or kept.
    Returns (targets, coins still too small to copy because the caps don't allow the minimum).
    """
    out = dict(target)
    small: set[str] = set()
    if equity <= 0:
        return out, {c for c, t in target.items() if t}
    per_coin_cap = equity * caps.max_position_bps / BPS * caps.max_leverage
    gross_cap = equity * caps.max_leverage
    for coin in sorted(target):
        tgt, px = target[coin], mids.get(coin)
        if not tgt or not px or abs(tgt) * px >= min_usd:
            continue
        side = 1.0 if tgt > 0 else -1.0
        floor = side * min_usd / px
        cur = current.get(coin, 0.0)
        if cur and (cur > 0) == (tgt > 0):
            out[coin] = cur if abs(cur) <= abs(floor) else floor
            continue
        others = sum(abs(t) * mids.get(c, 0.0) for c, t in out.items() if c != coin)
        if min_usd <= per_coin_cap and others + min_usd <= gross_cap:
            out[coin] = floor
        else:
            small.add(coin)
    return out, small


def gate_targets(current: dict[str, float], target: dict[str, float],
                 may_buy: set[str] = frozenset(), may_sell: set[str] = frozenset()) -> dict[str, float]:
    """Only enter on fresh leader trades. Moves toward flat (trims, closes) always pass. Opening, adding,
    or flipping a coin passes only in the direction a leader just traded it: buying needs a fresh leader
    buy, selling a fresh leader sell. Otherwise the coin is held where it is (or closed, for a flip)."""
    out: dict[str, float] = {}
    for coin in set(current) | set(target):
        cur, tgt = current.get(coin, 0.0), target.get(coin, 0.0)
        toward_flat = tgt == 0 or (cur != 0 and (tgt > 0) == (cur > 0) and abs(tgt) <= abs(cur))
        allowed = toward_flat or (coin in may_buy if tgt > cur else coin in may_sell)
        if allowed:
            new = tgt
        elif cur != 0 and tgt != 0 and (tgt > 0) != (cur > 0):
            new = 0.0  # a flip we may not open: just close the old side
        else:
            new = cur
        if new or coin in current:
            out[coin] = new
    return out


def join_max_move_pct(caps: Caps) -> float:
    """How far (in %) the price may have moved from a trader's entry and still be joined when the trader adds
    to that position: wider for riskier tiers. Conservative (<=2x) 5%, Balanced (<=5x) 12%, Degen 20%.
    (Was 4 / 5.5 / 7%: late joins were most skipped signals, and the skipped ones mostly kept moving the
    trader's way. The paper lab's join-window experiment keeps testing 5.5% vs 12% vs 20%.)"""
    if caps.max_leverage <= 2:
        return 5.0
    if caps.max_leverage <= 5:
        return 12.0
    return 20.0


def catch_up_pct(caps: Caps) -> float:
    """How close (in %) the price must be to a trader's entry for a flat agent to join a position that trader
    already holds, with no fresh trade: half the join window. Conservative 2.5%, Balanced 6%, Degen 10%."""
    return join_max_move_pct(caps) / 2


def catch_up_coins(current: dict[str, float], target: dict[str, float], mids: dict[str, float],
                   books: list, limit_pct: float) -> dict[str, tuple[int, float]]:
    """Coins a flat agent may open now without waiting for a fresh trade: the agent holds none of the coin,
    its target has a side, and one of its traders (books, in order) holds the coin on that same side with the
    price within limit_pct of that trader's entry. Returns {coin: (index of the closest trader, % from entry)}."""
    out: dict[str, tuple[int, float]] = {}
    for coin, tgt in target.items():
        mid = mids.get(coin)
        if not tgt or current.get(coin) or not mid:
            continue
        best = None
        for i, b in enumerate(books):
            pos, entry = b.positions.get(coin, 0.0), b.entries.get(coin)
            if not pos or not entry or (pos > 0) != (tgt > 0):
                continue
            move = abs(mid / entry - 1) * 100
            if move <= limit_pct and (best is None or move < best[1]):
                best = (i, move)
        if best:
            out[coin] = best
    return out


def min_equity_to_trade(caps: Caps) -> float:
    """Smallest equity at which the per-coin cap fits Hyperliquid's minimum order."""
    frac = caps.max_position_bps / BPS * caps.max_leverage
    return MIN_ORDER_USD / frac if frac > 0 else float("inf")


def round_size(size: float, sz_decimals: int) -> float:
    """Round toward zero to the coin's size precision."""
    factor = 10**sz_decimals
    rounded = int(abs(size) * factor) / factor
    return rounded if size >= 0 else -rounded


def daily_stop_hit(start_equity: float, equity: float, caps: Caps) -> bool:
    if start_equity <= 0:
        return False
    return equity <= start_equity * (1 - caps.daily_stop_bps / BPS)


# ---------------------------------------------------------------- profit settlement

OUT_BPS = 6_000  # deployer 20 + buybacks 30 + dev 10; the other 40 stays in the vault


def settleable_profit(leader_equity: float, high_water_mark: float, min_profit: float) -> float:
    """New profit on the treasury's share above its high-water mark, or 0."""
    profit = leader_equity - high_water_mark
    return profit if profit >= min_profit else 0.0


def withdraw_for_profit(profit: float) -> float:
    """How much leaves the vault for a given profit (60%)."""
    return profit * OUT_BPS / BPS


def hwm_after_settle(leader_equity_after_withdraw: float) -> float:
    """The retained 40% becomes part of the new high-water mark."""
    return leader_equity_after_withdraw


def settle_args_from_hype(out_hype_wei: int) -> tuple[int, int]:
    """Given HYPE (wei) that actually arrived on Elysium for settlement, return
    (profit_wei, value_wei) such that ProfitSplitter.outAmount(profit_wei) == value_wei
    and value_wei <= out_hype_wei."""
    profit = out_hype_wei * BPS // OUT_BPS
    value = profit * OUT_BPS // BPS
    while value > out_hype_wei:
        profit -= 1
        value = profit * OUT_BPS // BPS
    return profit, value


# ---------------------------------------------------------------- own-funds agents

OWN_FEE_BPS = 2_000  # 10% buybacks + 10% dev; the deployer keeps 80%


def own_fee(profit: float) -> tuple[float, float, float]:
    """(total fee, buyback part, dev part) on new profit of an own-funds agent, in whole cents."""
    if profit <= 0:
        return 0.0, 0.0, 0.0
    total = int(profit * OWN_FEE_BPS / BPS * 100) / 100
    buyback = int(total * 100 / 2) / 100
    return total, buyback, round(total - buyback, 2)


def withdraw_plan(equity: float, hwm: float | None, free: float, requested: float | None) -> dict:
    """What a withdrawal from an own-funds agent does. hwm = deposits basis (raised by top-ups).
    Charges the fee on profit since the last settlement first, then pays out up to what's free.
    Returns {fee, buyback, dev, amount, new_hwm}; amount 0 means nothing can be paid."""
    basis = equity if hwm is None else hwm
    profit = equity - basis
    fee, buyback, dev = own_fee(profit) if profit >= 5 else (0.0, 0.0, 0.0)  # ignore dust
    room = int(max(free - fee, 0.0) * 100) / 100
    amount = room if requested is None else min(int(requested * 100) / 100, room)
    # In profit the fee settles it, so the mark resets to what's left. At a loss the mark only drops by
    # what's paid out, so the loss still has to be won back before any fee is due again.
    new_hwm = max(max(equity, basis) - fee - amount, 0.0)
    return {"fee": fee, "buyback": buyback, "dev": dev, "amount": max(amount, 0.0), "new_hwm": new_hwm}

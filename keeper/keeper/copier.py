"""The copy engine.

- Subscribes to fills of every leader a Live agent follows, and to each agent account's own fills.
  (The registry's `vault` field holds the agent's plain Hyperliquid account address.)
- A leader fill queues a rebalance of that coin for every agent following the leader. Work is sharded by
  agent across several worker threads (start_workers): agents copy in parallel, while each agent's own
  rebalances stay in order on one thread.
- A periodic reconcile rebalances every agent fully (catches anything missed).
- Each rebalance: check the daily stop, compute targets from leader books, place orders.
- The vault's own fills feed the live trade bar and the "active" timestamp.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone

from .chain import Agent, Chain
from .controls import Controls, adjust_targets, agent_exit, effective_caps, exit_hit
from .db import DB
from .feed import Feed
from .hl import HL, direction, order_ok
from .leader_perf import effective_leaders
from .reasons import price, short, trade_reason
from .sizing import (MIN_ORDER_USD, Book, catch_up_coins, catch_up_pct, daily_stop_hit, floor_small, gate_targets,
                     join_max_move_pct, plan_orders,
                     round_size, target_positions)

log = logging.getLogger("copier")

LEADER_CACHE_SECS = 3.0
FRESH_SECS = 60.0  # a leader trade older than this no longer counts as a fresh entry signal
REENTRY_SECS = 15 * 60  # a coin benched after a stop / take profit can come back on the trader's next add after this
# A fresh trade can be a leader adding to a position opened long ago. Entering then would buy the whole old
# position at today's price, so an agent only opens a coin while the price is still close to that leader's
# average entry: within sizing.join_max_move_pct(caps) (5% Conservative, 12% Balanced, 20% Degen).
PNL_CACHE_SECS = 30.0


def utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class Copier:
    def __init__(self, hl: HL, chain: Chain, db: DB, feed: Feed, slippage: float, dry_run: bool,
                 controls: Controls | None = None):
        self.hl, self.chain, self.db, self.feed = hl, chain, db, feed
        self.controls = controls or Controls(db)
        self.min_bump = True   # lift copies under the $10 minimum to $11 when caps allow (config COPY_MIN_BUMP)
        self.catch_up = True   # flat agents join positions their traders already hold near entry (config COPY_CATCH_UP)
        self.slippage = slippage
        self.dry_run = dry_run
        self.agents: dict[int, Agent] = {}
        # pool agents trade at one tier's caps (config POOL_RISK) whatever tier they were deployed with: the
        # pool's money, the platform's call. Own-funds agents keep the tier their deployer chose.
        self.modes = None
        self.pool_risk: int | None = None
        self.pool_risk_until: int | None = None   # only agents up to this id get POOL_RISK (None = every pool agent)
        # pool agents whose holder set no take profit of their own get this one (config POOL_TP_PCT)
        self.pool_tp: float | None = None
        self._tier_caps: dict[int, object] = {}
        self.by_leader: dict[str, set[int]] = defaultdict(set)
        self.by_vault: dict[str, int] = {}
        self.subs: dict[str, int] = {}
        self.trigger: dict[tuple[int, str], tuple[str, int]] = {}
        self.equity: dict[int, float] = {}
        self._leader_cache: dict[str, tuple[float, Book]] = {}
        self._pnl_cache: dict[int, tuple[float, tuple[float, float] | None]] = {}
        self._no_key_warned: set[int] = set()
        self._qs: list[queue.Queue] = [queue.Queue()]   # one queue per worker; an agent always uses the same one
        self._pending: set[tuple] = set()
        self._pending_lock = threading.Lock()
        self._retired_flat: set[int] = set()  # retired agents confirmed to hold no positions
        self._stop_pending: set[int] = set()  # daily stop hit but a close failed; retrying
        # only enter on fresh leader trades: (agent, coin) -> sides ("B"/"A") leaders just traded
        self.fresh_only = True
        self.on_owner_change = None  # (agent, old_owner, new_owner) -> None
        self.owner_fresh_at: dict[int, float] = {}  # agent id -> when a signed request last read its holder
        self._fresh: dict[tuple[int, str], tuple[set[str], float]] = {}
        self._copying: dict[int, tuple[str, ...]] = {}  # agent -> leaders it actually copies (last rewire)
        self._wire_lock = threading.Lock()
        self.leader_listeners: list = []  # (leader, fills) -> None: Telegram alerts, the paper-trading lab
        self.extra_leaders: set[str] = set()  # traders to watch without any agent copying them (paper lab)
        self.missed_signals = 0      # fresh leader trades that expired before their agent got to them
        self._leader_last: dict[tuple[int, str], dict] = {}  # (agent, coin) -> the trader fill that last moved it
        self._exit_why: dict[tuple[int, str], tuple[str, float]] = {}  # (agent, coin) -> the keeper's own close

    # ------------------------------------------------------------ agents + subscriptions

    def _apply_pool_tier(self, agents: dict) -> None:
        if self.pool_risk is None or self.modes is None:
            return
        try:
            caps = self._tier_caps.get(self.pool_risk) or self.chain.tier_caps(self.pool_risk)
            self._tier_caps[self.pool_risk] = caps
        except Exception as e:  # noqa: BLE001
            log.warning("pool tier caps unavailable, keeping each agent's own: %s", e)
            return
        until = getattr(self, "pool_risk_until", None)
        for a in agents.values():
            if self.modes.get(a.id) == "pool" and (until is None or a.id <= until):
                a.risk, a.caps = self.pool_risk, caps

    def sync_agents(self) -> None:
        started = time.time()
        agents = {a.id: a for a in self.chain.agents()}
        live = {i: a for i, a in agents.items() if a.status in ("Live", "Stopped")}
        prev = self.agents
        # a signed request read the holder fresh while this (slower) list was loading: keep that newer answer
        fresh = getattr(self, "owner_fresh_at", {})
        for i, a in agents.items():
            if i in prev and fresh.get(i, 0) > started:
                a.deployer = prev[i].deployer
        self._apply_pool_tier(agents)
        self.agents = agents
        # an agent changed hands (its NFT moved): the new holder starts with clean payment settings
        for i, a in agents.items():
            if i in prev and prev[i].deployer.lower() != a.deployer.lower() and self.on_owner_change:
                try:
                    self.on_owner_change(a, prev[i].deployer, a.deployer)
                except Exception:  # noqa: BLE001
                    log.exception("owner change for agent %s", i)
        # deployer swapped leaders on-chain (setLeaders): re-aim right away instead of waiting for a fill
        swapped = [a for i, a in live.items()
                   if i in prev and sorted(prev[i].leaders) != sorted(a.leaders)]

        self.rewire()
        # retired agents: close whatever they still hold (once confirmed flat, stop checking)
        for a in agents.values():
            if a.status == "Retired" and a.id not in self._retired_flat and int(a.vault, 16):
                self._enqueue(("retire", a.id))
        for a in swapped:
            log.info("agent %s: leaders changed to %s", a.id, ", ".join(a.leaders))
            self._event(a, "leaders", leaders=a.leaders)
            if a.status == "Live":
                self._enqueue(("all", a.id))

    def leaders_for(self, a: Agent, unhealthy: set[str] | None = None,
                    standins: dict[int, dict[str, str]] | None = None) -> list[str]:
        """Who the agent actually copies: its healthy leaders, with a stand-in in any slot whose leader
        is slipping or benched (unless the deployer turned stand-ins off)."""
        unhealthy = self.db.slipping() if unhealthy is None else unhealthy
        mine = (self.db.standins() if standins is None else standins).get(a.id, {})
        on = bool(self.controls.get(a.id).get("standIns", True)) if mine else True
        return effective_leaders(a.leaders, unhealthy, mine, on)

    def followed(self) -> set[str]:
        """Every leader any agent names, plus stand-ins: the scout re-scores all of them each run (a
        leader missing from its results would otherwise read as healthy)."""
        out = {l.lower() for a in self.agents.values() if a.status in ("Live", "Stopped") for l in a.leaders}
        for m in self.db.standins().values():
            out |= set(m.values())
        return out

    def rewire(self) -> None:
        """Route leader fills to the agents copying them (stand-ins included) and keep websocket
        subscriptions in step. Agents whose set of copied leaders changed re-aim right away."""
        with self._wire_lock:
            unhealthy, standins = self.db.slipping(), self.db.standins()
            by_leader: dict[str, set[int]] = defaultdict(set)
            by_vault: dict[str, int] = {}
            copying: dict[int, tuple[str, ...]] = {}
            for a in self.agents.values():
                if a.status not in ("Live", "Stopped"):
                    continue
                eff = self.leaders_for(a, unhealthy, standins)
                copying[a.id] = tuple(sorted(eff))
                for leader in eff:
                    by_leader[leader].add(a.id)
                if int(a.vault, 16):
                    by_vault[a.vault.lower()] = a.id
            self.by_leader, self.by_vault = by_leader, by_vault
            prev, self._copying = self._copying, copying

            wanted = ({(addr, "leader") for addr in set(by_leader) | set(getattr(self, "extra_leaders", ()))}
                      | {(v, "vault") for v in by_vault})
            for key in set(self.subs) - {k for k, _ in wanted}:
                self.hl.off_fills(key, self.subs.pop(key))
            for addr, kind in wanted:
                if addr in self.subs:
                    continue
                cb = self._on_leader_fills if kind == "leader" else self._on_vault_fills
                self.subs[addr] = self.hl.on_fills(addr, cb)
                log.info("subscribed %s %s", kind, addr)
        for agent_id, eff in copying.items():
            if agent_id in prev and prev[agent_id] != eff:
                a = self.agents.get(agent_id)
                if a and a.status == "Live":
                    self._enqueue(("all", agent_id))

    # ------------------------------------------------------------ websocket callbacks (ws thread)

    def _on_leader_fills(self, msg: dict) -> None:
        data = msg.get("data") or {}
        if data.get("isSnapshot"):
            return
        user = (data.get("user") or "").lower()
        fills = data.get("fills") or []
        if not fills:
            return
        self._leader_cache.pop(user, None)
        for listener in getattr(self, "leader_listeners", ()):
            try:
                listener(user, fills)
            except Exception:  # noqa: BLE001 - alerts and the paper lab must never stop copying
                log.exception("leader fill listener")
        t = max(int(f["time"]) for f in fills)
        for coin in {f["coin"] for f in fills}:
            sides = {f["side"] for f in fills if f["coin"] == coin}
            last = max((f for f in fills if f["coin"] == coin), key=lambda f: int(f["time"]))
            for agent_id in self.by_leader.get(user, ()):
                self.__dict__.setdefault("_leader_last", {})[(agent_id, coin)] = {"address": user, "px": float(last.get("px") or 0),
                                                       "fill": last, "time": int(last["time"])}
                self.trigger[(agent_id, coin)] = (user, t)
                prev = self._fresh.get((agent_id, coin))
                keep = prev[0] if prev and time.time() - prev[1] < FRESH_SECS else set()
                self._fresh[(agent_id, coin)] = (keep | sides, time.time())
                self._enqueue(("coin", agent_id, coin))

    def _on_vault_fills(self, msg: dict) -> None:
        data = msg.get("data") or {}
        if data.get("isSnapshot"):
            return
        agent_id = self.by_vault.get((data.get("user") or "").lower())
        if agent_id is None:
            return
        a = self.agents.get(agent_id)
        for f in data.get("fills") or []:
            if str(f.get("coin", "")).startswith("@") or "/" in str(f.get("coin", "")):
                continue  # spot (dip buys): not copied trades, and not trading activity for the pool
            px, sz = float(f["px"]), float(f["sz"])
            notional = px * sz
            ts = int(f["time"])
            if notional >= MIN_ORDER_USD:
                self.db.note_fill(agent_id, ts)
            leader, leader_ts = self.trigger.get((agent_id, f["coin"]), (None, None))
            side = direction(f)
            try:
                why = trade_reason(side=side, coin=f["coin"], px=px, now_ms=ts,
                                   leader=getattr(self, "_leader_last", {}).get((agent_id, f["coin"])),
                                   exit_why=getattr(self, "_exit_why", {}).get((agent_id, f["coin"])),
                                   max_leverage=a.caps.max_leverage if a else None,
                                   entry_why=getattr(self, "_entry_why", {}).get((agent_id, f["coin"])))
            except Exception:  # noqa: BLE001 - a missing reason must never drop the fill
                log.exception("trade reason")
                why = None
            event = {
                "type": "fill",
                "agentId": agent_id,
                "name": a.name if a else f"AGENT-{agent_id}",
                "side": side,
                "coin": f["coin"],
                "size": sz,
                "px": px,
                "notional": round(notional, 2),
                "closedPnl": float(f.get("closedPnl", 0) or 0),
                "leader": leader,
                "lagMs": ts - leader_ts if leader_ts else None,
                "reason": why,
                "time": ts,
            }
            self.db.push_feed(event)
            if why and hasattr(self.db, "save_reason"):
                try:
                    self.db.save_reason(agent_id, f["coin"], ts, why)
                except Exception:  # noqa: BLE001
                    log.exception("save reason")
            self.feed.broadcast(event)

    # ------------------------------------------------------------ work queue

    @property
    def _q(self) -> queue.Queue:
        return self._qs[0]

    def _enqueue(self, item: tuple) -> None:
        with self._pending_lock:
            if item in self._pending:
                return
            self._pending.add(item)
        # every item is (kind, agent_id, ...): an agent always lands on the same worker, so its own work
        # never runs twice at once, while different agents run side by side
        self._qs[int(item[1]) % len(self._qs)].put(item)

    def start_workers(self, n: int) -> list[threading.Thread]:
        """Run n copy workers (call once, before anything is queued)."""
        n = max(1, int(n))
        self._qs = [queue.Queue() for _ in range(n)]
        threads = [threading.Thread(target=self.run_worker, args=(i,), name=f"copier-{i}", daemon=True) for i in range(n)]
        for t in threads:
            t.start()
        return threads

    def reconcile_all(self) -> None:
        for a in list(self.agents.values()):
            if a.status == "Live":
                self._enqueue(("all", a.id))

    def run_worker(self, shard: int = 0) -> None:
        q = self._qs[shard]
        while True:
            item = q.get()
            with self._pending_lock:
                self._pending.discard(item)
            try:
                if item[0] == "coin":
                    self.rebalance(item[1], only=item[2])
                elif item[0] == "retire":
                    self.wind_down(item[1])
                else:
                    self.rebalance(item[1])
            except Exception:  # noqa: BLE001
                log.exception("rebalance %s failed", item)

    # ------------------------------------------------------------ core

    def _leader_book(self, address: str) -> Book:
        hit = self._leader_cache.get(address)
        if hit and time.time() - hit[0] < LEADER_CACHE_SECS:
            return hit[1]
        b = self.hl.book(address)
        self._leader_cache[address] = (time.time(), b)
        return b

    def _signal(self, agent_id: int, coin: str | None, outcome: str) -> None:
        """Record what a leader's trade led to for this agent (copied, or why not). Only for the per-coin pass
        a leader fill triggers; the periodic full reconcile isn't a signal."""
        if not coin or getattr(self, "db", None) is None:
            return
        trig = self.trigger.get((agent_id, coin))
        try:
            self.db.save_signal(agent_id, coin, trig[0] if trig else None, outcome)
        except Exception:  # noqa: BLE001 - bookkeeping must never stop copying
            log.exception("save signal")

    def rebalance(self, agent_id: int, only: str | None = None) -> None:
        a = self.agents.get(agent_id)
        if not a or a.status != "Live" or not int(a.vault, 16):
            return
        if not self.hl.has_key(a.vault):
            if agent_id not in self._no_key_warned:
                log.warning("agent %s: no API wallet key for %s (add it to HL_AGENT_KEYS)", agent_id, a.vault)
                self._no_key_warned.add(agent_id)
            return

        vault_book = self.hl.book(a.vault)
        equity = vault_book.account_value
        self.equity[agent_id] = equity

        if self._stop_check(agent_id, a, equity):
            self._signal(agent_id, only, "daily_stop")
            self.stop(a, vault_book, reason="daily stop")
            return

        # deployer controls: pause, agent-wide stop/target, tighter caps, size, coin filters, benched coins
        ctl = self.controls.get(agent_id)
        if ctl["paused"]:
            self._signal(agent_id, only, "paused")
            if vault_book.positions:
                self.flatten(a, vault_book, "paused")
            return
        self.controls.observe(agent_id, equity)
        r = self.controls.row(agent_id)
        hit = agent_exit(equity, r["baseline"] if r else None, r["peak"] if r else None, ctl)
        if hit:
            self._signal(agent_id, only, "paused")
            self.controls.pause(agent_id, hit)
            self.flatten(a, vault_book, hit)
            self._event(a, "paused", reason=hit)
            return
        caps = effective_caps(a.caps, ctl)

        leader_addrs = list(self.leaders_for(a))
        leaders = [self._leader_book(l) for l in leader_addrs]
        mids = self.hl.mids()
        raw = target_positions(equity, leaders, mids, caps, self.hl.coin_max_leverage())
        bench = self.controls.bench(agent_id)
        if only and only in bench and self.fresh_only and self._reenter(agent_id, only, bench[only]):
            bench.pop(only)
        target, release = adjust_targets(raw, ctl, bench)
        if release:
            self.controls.release(agent_id, release)
        current = vault_book.positions
        # copies under Hyperliquid's $10 minimum are placed at the minimum when the caps allow it
        too_small: set[str] = set()
        if getattr(self, "min_bump", True):
            target, too_small = floor_small(current, target, mids, caps, equity)
        if only:
            target = {only: target[only]} if only in target else {}
            current = {only: current[only]} if only in current else {}
        outcome = None
        caught: dict[str, tuple[int, float]] = {}
        if self.fresh_only:
            # never buy into positions leaders already held: enter only with a leader's own trade
            hit = self._fresh.pop((agent_id, only), None) if only else None
            sides = hit[0] if hit and time.time() - hit[1] < FRESH_SECS else set()
            if hit and not sides:
                self.missed_signals += 1
                outcome = "expired"
                log.warning("agent %s: %s signal expired before it was handled (%.0fs)", agent_id, only, time.time() - hit[1])
            if sides and only and not current.get(only) and target.get(only) and self._late_join(agent_id, only, mids):
                self._shadow(agent_id, only, target[only] > 0, mids, "late_join")
                sides = set()
                outcome = "late_join"
            may_buy, may_sell = ({only} if "B" in sides else set()), ({only} if "A" in sides else set())
            if not only and getattr(self, "catch_up", True):
                # catch-up: a flat agent joins a position its trader already holds while the price is still close
                # to that trader's entry, instead of waiting for the trader's next trade
                caught = catch_up_coins(current, target, mids, leaders, catch_up_pct(caps))
                for coin, (i, move) in caught.items():
                    (may_buy if target[coin] > 0 else may_sell).add(coin)
                    self._catch_up_note(agent_id, coin, leader_addrs[i], leaders[i], target[coin] > 0, move)
            target = gate_targets(current, target, may_buy, may_sell)

        meta = self.hl.meta()
        max_lev = self.hl.coin_max_leverage()
        plans = plan_orders(current, target, mids)
        if only and not any(p.coin == only for p in plans):
            if outcome is None:
                if raw.get(only) and not target.get(only) and not current.get(only):
                    outcome = "benched" if only in bench else "filtered"
                elif only in too_small:
                    outcome = "balance_too_small"
                    if raw.get(only):
                        self._shadow(agent_id, only, raw[only] > 0, mids, outcome)
                elif target.get(only, 0.0) == current.get(only, 0.0):
                    px = mids.get(only) or 0.0
                    cap = equity * caps.max_position_bps / 10_000 * caps.max_leverage
                    outcome = "at_cap" if current.get(only) and abs(current[only]) * px >= 0.95 * cap else "no_change"
                else:
                    outcome = "small_change"
            self._signal(agent_id, only, outcome)
        for p in plans:
            if p.coin not in meta:
                continue
            if self.dry_run:
                log.info("DRY_RUN agent %s %s %+f%s", agent_id, p.coin, p.delta, " (close)" if p.closing else "")
                if p.coin == only:
                    self._signal(agent_id, only, "copied")
                elif p.coin in caught and not p.closing:
                    self._signal(agent_id, p.coin, "catch_up")
                continue
            if p.closing:
                resp = self.hl.close(a.vault, p.coin, self.slippage)
            else:
                dec = int(meta[p.coin]["szDecimals"])
                size = round_size(p.delta, dec)
                px = mids.get(p.coin) or 0.0
                if px and abs(size) * px < MIN_ORDER_USD:
                    # rounding toward zero took it under the minimum: one size step up instead, if the cap allows
                    size = round_size(size + (10 ** -dec if p.delta > 0 else -(10 ** -dec)), dec)
                    if abs(size + current.get(p.coin, 0.0)) * px > equity * caps.max_position_bps / 10_000 * caps.max_leverage:
                        size = 0
                if size == 0:
                    if p.coin == only:
                        self._signal(agent_id, only, "small_change")
                    continue
                self.hl.ensure_leverage(a.vault, p.coin, min(caps.max_leverage, max_lev.get(p.coin, 1)))
                resp = self.hl.market(a.vault, p.coin, size, self.slippage)
            ok = order_ok(resp)
            if p.coin == only:
                self._signal(agent_id, only, "copied" if ok else "order_failed")
            elif p.coin in caught and not p.closing:
                self._signal(agent_id, p.coin, "catch_up" if ok else "order_failed")
            if not ok:
                log.warning("order agent %s %s %+f failed: %s", agent_id, p.coin, p.delta, resp)

    def default_tp(self, agent_id: int) -> float | None:
        """The pool take profit, for a pool agent (own-funds agents only get the one their holder sets)."""
        if self.pool_tp and self.modes is not None and self.modes.get(agent_id) == "pool":
            return self.pool_tp
        return None

    def _shadow(self, agent_id: int, coin: str, buy: bool, mids: dict, reason: str) -> None:
        """Hand a skipped signal to the lab journal, which records where price goes next (was skipping right?)."""
        fn = getattr(self, "on_skip", None)
        if not fn:
            return
        try:
            trig = self.trigger.get((agent_id, coin))
            feats = {"leader": trig[0] if trig else None}
            if trig:
                b = self._leader_book(trig[0])
                entry, mid = b.entries.get(coin), mids.get(coin)
                if entry and mid:
                    feats["entry_dist_pct"] = round(abs(mid / entry - 1) * 100, 3)
            a = self.agents.get(agent_id)
            if a:
                feats["tier_lev"] = a.caps.max_leverage
            fn("live", agent_id, coin, buy, mids.get(coin), reason, feats)
        except Exception:  # noqa: BLE001 - bookkeeping must never stop copying
            log.exception("shadow")

    def _reenter(self, agent_id: int, coin: str, side: int) -> bool:
        """A coin benched after a stop loss or take profit comes back when the trader trades it again on the
        same side (a fresh add), at least REENTRY_SECS after the exit, instead of staying out until the trader
        is flat. The join window still applies to the new entry."""
        hit = self._fresh.get((agent_id, coin))
        if not hit or time.time() - hit[1] >= FRESH_SECS or ("B" if side > 0 else "A") not in hit[0]:
            return False
        since = self.controls.bench_since(agent_id, coin)
        if since and time.time() - since < REENTRY_SECS:
            return False
        self.controls.release(agent_id, [coin])
        log.info("agent %s: %s unbenched, its trader added to it again", agent_id, coin)
        return True

    def _catch_up_note(self, agent_id: int, coin: str, addr: str, book, long: bool, move: float) -> None:
        """Remember why a catch-up entry is about to happen, for its fill's one-line reason and its signal."""
        entry = book.entries.get(coin) or 0.0
        side = "long" if long else "short"
        why = f"Joined {short(addr)}'s {coin} {side} (their entry {price(entry)}), {move:.1f}% from their entry."
        self.__dict__.setdefault("_entry_why", {})[(agent_id, coin)] = (why, time.time())
        self.trigger[(agent_id, coin)] = (addr, int(time.time() * 1000))

    def _late_join(self, agent_id: int, coin: str, mids: dict) -> bool:
        """True when the leader whose trade woke the agent has held this coin since the price was further away
        than the agent's tier allows (join_max_move_pct): the trade adds to an old position, and the agent stays
        out of it."""
        trig = self.trigger.get((agent_id, coin))
        if not trig:
            return False
        entry = self._leader_book(trig[0]).entries.get(coin)
        mid = mids.get(coin)
        if not entry or not mid:
            return False
        a = self.agents.get(agent_id)
        limit = join_max_move_pct(a.caps) if a else 12.0
        move = abs(mid / entry - 1) * 100
        if move <= limit:
            return False
        log.info("agent %s: not joining %s, %s's position opened at %s and the price has moved %.1f%% (limit %.1f%%)",
                 agent_id, coin, trig[0][:10], entry, move, limit)
        return True

    def check_exits(self) -> None:
        """Per-position stop loss / take profit for agents that set them, and the pool take profit for pool
        agents that didn't (runs every few seconds)."""
        mids = None
        for a in list(self.agents.values()):
            if a.status != "Live" or not int(a.vault, 16) or not self.hl.has_key(a.vault):
                continue
            ctl = self.controls.get(a.id)
            tp = ctl["tpPct"] or self.default_tp(a.id)
            if ctl["paused"] or not (ctl["slPct"] or tp):
                continue
            book = self.hl.book(a.vault)
            if not book.positions:
                continue
            mids = mids or self.hl.mids()
            for coin, size in book.positions.items():
                why = exit_hit(size, book.entries.get(coin, 0), mids.get(coin, 0), ctl["slPct"], tp)
                if not why:
                    continue
                log.info("agent %s %s %s: closing", a.id, coin, why)
                self._note_exit(a, coin, why)
                self.controls.bench_coin(a.id, coin, 1 if size > 0 else -1)
                if not self.dry_run:
                    resp = self.hl.close(a.vault, coin, self.slippage)
                    if not order_ok(resp):
                        log.warning("close %s %s failed: %s", a.id, coin, resp)
                self._event(a, "exit", coin=coin, reason=why)

    def close_positions(self, a: Agent, coins: set[str] | None = None, why: str = "closed by deployer") -> list[dict]:
        """Close some (or all, coins=None) of an agent's positions now. Each closed coin is benched like a stop
        loss / take profit: the agent stays out of it until its leaders go flat or flip, so a leader adding to
        the same old position doesn't put it straight back in. A close that fails stays benched, so the next
        reconcile closes it."""
        if not self.hl.has_key(a.vault):
            raise ValueError("this agent can't trade right now (no trading key)")
        book = self.hl.book(a.vault)
        out = []
        for coin, size in book.positions.items():
            if coins is not None and coin not in coins:
                continue
            self.controls.bench_coin(a.id, coin, 1 if size > 0 else -1)
            self._note_exit(a, coin, why)
            ok = True
            if not self.dry_run:
                resp = self.hl.close(a.vault, coin, self.slippage)
                ok = order_ok(resp)
                if not ok:
                    log.warning("agent %s: close %s failed: %s", a.id, coin, resp)
            log.info("agent %s: %s %s", a.id, why, coin)
            out.append({"coin": coin, "side": "LONG" if size > 0 else "SHORT", "ok": ok})
            if ok:
                self._event(a, "exit", coin=coin, reason=why)
        return out

    def flatten(self, a: Agent, book: Book, why: str) -> None:
        log.info("agent %s: closing all positions (%s)", a.id, why)
        if self.dry_run:
            return
        for coin in book.positions:
            self._note_exit(a, coin, why)
            resp = self.hl.close(a.vault, coin, self.slippage)
            if not order_ok(resp):
                log.warning("close %s %s failed: %s", a.id, coin, resp)

    def _event(self, a: Agent, kind: str, **fields) -> None:
        event = {"type": kind, "agentId": a.id, "name": a.name, "time": int(time.time() * 1000), **fields}
        self.db.push_feed(event)
        self.feed.broadcast(event)

    def _stop_check(self, agent_id: int, a: Agent, equity: float) -> bool:
        """Daily stop on 24h trading PnL (flow-adjusted). Falls back to UTC-day equity
        change if the PnL history isn't available."""
        now = time.time()
        hit = self._pnl_cache.get(agent_id)
        if not hit or now - hit[0] > PNL_CACHE_SECS:
            hit = (now, self.hl.day_pnl(a.vault))
            self._pnl_cache[agent_id] = hit
        day = hit[1]
        if day is not None:
            pnl, _start = day
            # Measure the loss against the money the agent is trading now, minus today's PnL. The account
            # value 24h ago is the wrong base when the agent was funded in the last 24h: a fresh $290 pool
            # payout on top of a $2 account turned a $0.20 dip into a "10% loss" and stopped the agent.
            return daily_stop_hit(equity - pnl, equity, a.caps)

        today = utc_day()
        st = self.db.agent(agent_id)
        if st is None or st["day"] != today:
            self.db.set_agent(agent_id, day=today, day_start_equity=equity)
            return False
        return daily_stop_hit(st["day_start_equity"] or equity, equity, a.caps)

    def _note_exit(self, a: Agent, coin: str, why: str) -> None:
        """Remember why the keeper itself is closing this coin, for the fill's reason."""
        self.__dict__.setdefault("_exit_why", {})[(a.id, coin)] = (why, time.time())

    def _close_all(self, a: Agent, book: Book, why: str = "daily stop") -> bool:
        """Close every position, then re-read the account. True only when it's actually flat."""
        if not book.positions:
            return True
        for coin in book.positions:
            self._note_exit(a, coin, why)
            resp = self.hl.close(a.vault, coin, self.slippage)
            if not order_ok(resp):
                log.warning("close %s %s failed: %s", a.id, coin, resp)
        left = self.hl.book(a.vault).positions
        if left:
            log.warning("agent %s: still holding %s after closing", a.id, ", ".join(left))
        return not left

    def stop(self, a: Agent, vault_book: Book, reason: str) -> bool:
        """Close everything, then mark the agent Stopped. If anything is still open it stays Live (and
        copies nothing new, since the stop check keeps firing), so the next pass tries the close again."""
        log.warning("stopping agent %s (%s)", a.id, reason)
        if not self.dry_run:
            if not self.hl.has_key(a.vault):
                log.warning("agent %s: can't close positions without its API key; not marking it stopped", a.id)
                return False
            if not self._close_all(a, vault_book, "daily stop" if "daily" in reason else reason):
                if a.id not in self._stop_pending:
                    self._stop_pending.add(a.id)
                    self._event(a, "stop_pending", reason=reason)
                return False
        self._stop_pending.discard(a.id)
        self.chain.set_status(a.id, "Stopped")
        self.db.set_agent(a.id, stopped_day=utc_day())
        a.status = "Stopped"
        event = {"type": "stop", "agentId": a.id, "name": a.name, "reason": reason, "time": int(time.time() * 1000)}
        self.db.push_feed(event)
        self.feed.broadcast(event)
        return True

    def wind_down(self, agent_id: int) -> None:
        """A deployer retired this agent: close all its positions (retries each agent sync until flat)."""
        a = self.agents.get(agent_id)
        if not a or a.status != "Retired" or agent_id in self._retired_flat:
            return
        if not self.hl.has_key(a.vault):
            if agent_id not in self._no_key_warned:
                log.warning("agent %s retired but no API wallet key for %s: can't close its positions", agent_id, a.vault)
                self._no_key_warned.add(agent_id)
            return
        book = self.hl.book(a.vault)
        if not book.positions:
            self._retired_flat.add(agent_id)
            return
        log.info("agent %s retired: closing %s", agent_id, ", ".join(book.positions))
        if self.dry_run:
            return
        if self._close_all(a, book, "retired"):
            self._retired_flat.add(agent_id)
            self._event(a, "retired")

    def recheck_stopped(self) -> None:
        """Resume agents marked Stopped whose 24h loss isn't actually past their stop (once, at startup:
        undoes stops made by the old rule, which measured new deposits as part of the loss base)."""
        for a in list(self.agents.values()):
            if a.status != "Stopped" or not int(a.vault, 16) or not self.hl.has_key(a.vault):
                continue
            try:
                equity = self.hl.book(a.vault).account_value
                self._pnl_cache.pop(a.id, None)
                if self._stop_check(a.id, a, equity):
                    continue
                self.chain.set_status(a.id, "Live")
                a.status = "Live"
                self.db.set_agent(a.id, stopped_day=None)
                log.info("agent %s: not past its daily stop after all, resumed", a.id)
                self._event(a, "resumed", reason="daily stop re-checked")
            except Exception as e:  # noqa: BLE001
                log.warning("re-check stop for agent %s: %s", a.id, e)

    def daily_reset(self) -> None:
        """New UTC day: resume agents the daily stop paused yesterday (or earlier)."""
        today = utc_day()
        for row in self.db.q("SELECT agent_id, stopped_day FROM agent_state WHERE stopped_day IS NOT NULL"):
            if row["stopped_day"] >= today:
                continue
            a = self.agents.get(row["agent_id"])
            if a and a.status == "Stopped":
                self.chain.set_status(a.id, "Live")
                a.status = "Live"
                log.info("resumed agent %s", a.id)
            self.db.set_agent(row["agent_id"], stopped_day=None)

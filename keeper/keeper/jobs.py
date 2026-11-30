"""Scheduled jobs, run on one background thread."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

from . import scout
from .chain import Chain
from .config import Config
from .copier import Copier, utc_day
from .db import DB
from .funding import Funder
from .pool_burn import split as split_payout
from .hl import HL
from .sizing import min_equity_to_trade

log = logging.getLogger("jobs")


class Jobs:
    def __init__(self, cfg: Config, hl: HL, chain: Chain, db: DB, copier: Copier, funder: Funder | None,
                 bridge=None, deposits=None, modes=None, onboarder=None, backrooms=None, buybacks=None,
                 pool_burn=None):
        self.cfg, self.hl, self.chain, self.db, self.copier = cfg, hl, chain, db, copier
        self.funder = funder
        self.bridge = bridge
        self.deposits = deposits
        self.modes = modes
        self.onboarder = onboarder
        self.backrooms = backrooms
        self.buybacks = buybacks
        self.pool_burn = pool_burn
        self.locks = None  # TransferLocks, when agents are NFTs
        self._last: dict[str, float] = {}
        self._distributed_day: str | None = None
        self._reset_day: str | None = None
        self._claimed_day: str | None = None
        self._daily_retry_at = 0.0

    def _due(self, name: str, every: float) -> bool:
        now = time.time()
        if now - self._last.get(name, 0) >= every:
            self._last[name] = now
            return True
        return False

    def _run(self, name: str, fn) -> None:
        try:
            fn()
        except Exception:  # noqa: BLE001
            log.exception("job %s failed", name)

    def loop(self) -> None:
        while True:
            if self._due("agents", self.cfg.agent_sync_secs):
                self._run("agents", self.copier.sync_agents)
                if self.onboarder:
                    self._run("onboard", self.onboard)
            if self._due("exits", 10):
                self._run("exits", self.copier.check_exits)
            if self._due("reconcile", self.cfg.reconcile_secs):
                self._run("reconcile", self.copier.reconcile_all)
            if self._due("keepalive", 2 * 3600):
                self._run("keepalive", self.keepalive_starved)
            if self._due("activity", self.cfg.activity_flush_secs):
                self._run("activity", self.flush_activity)
            if self._due("scout", 3 * 3600):
                self.start_scout()
            if self.deposits and self._due("deposits", 120):
                self._run("deposits", lambda: self.deposits.check(self._accounts()))
            if self.pool_burn and self.pool_burn.enabled and self._due("poolburn", 120):
                self._run("poolburn", self.pool_burn.pay)   # before the bridge, which leaves what's owed alone
            if self.bridge and self._due("bridge", 60):
                self._run("bridge", self.bridge.run)
            if self.funder and self.cfg.auto_fund and self._due("fund", self.cfg.fund_check_secs):
                self._run("fund", self.fund)
            if self.cfg.feeder_key and self.cfg.montra_fee_contract and self._due("montra", self.cfg.montra_claim_secs):
                self._run("montra", self.claim_fees)
            if self._due("route", 600):
                self._run("route", self.chain.route_fees)
                if self.cfg.feeder_key:
                    self._run("forward", lambda: self.chain.forward_fees(self.cfg.feeder_key))
            if self.buybacks and self.buybacks.enabled and self._due("buyback", 60):
                self._run("buyback", self.buybacks.maybe_run)
            if self.backrooms and self.backrooms.enabled and self._due("backrooms", 120):
                self._run("backrooms", self.backrooms.scan)
            self._run("daily", self.maybe_daily)
            time.sleep(5)

    def keepalive_starved(self) -> None:
        """A pool agent too small to place even a minimum order can't trade, so it could never
        count as active, so the pool would never fund it: a deadlock. While it's in that state we
        record activity for it so it stays eligible. Once it's big enough to trade, it has to
        actually trade to stay active, as usual. Own-funds agents never take pool money."""
        own = self.modes.own_ids() if self.modes else set()
        now_ms = int(time.time() * 1000)
        items = []
        for a in list(self.copier.agents.values()):
            if a.status != "Live" or a.id in own or not int(a.vault, 16):
                continue
            eq = self.copier.equity.get(a.id)
            if eq is not None and eq < min_equity_to_trade(a.caps):
                items.append((a.id, now_ms))
        if items:
            self.chain.record_activity(items)
            log.info("kept %d unfunded pool agent(s) eligible for the daily pool: %s", len(items), [i for i, _ in items])

    def onboard(self) -> None:
        if self.onboarder.run(list(self.copier.agents.values())):
            self.copier.sync_agents()  # pick up the newly Live agents right away

    def claim_fees(self) -> None:
        if not self.cfg.montra_fee_contract:
            return
        if self.chain.claim_montra(self.cfg.feeder_key, self.cfg.montra_fee_contract):
            self.chain.forward_fees(self.cfg.feeder_key)

    def flush_activity(self) -> None:
        items = self.db.unreported_activity()
        own = self.modes.own_ids() if self.modes else set()
        items = [(i, t) for i, t in items if i not in own]
        if not items:
            return
        self.chain.record_activity(items)
        self.db.mark_reported(items)
        log.info("recorded activity for %d agents", len(items))

    def _accounts(self) -> dict[int, str]:
        return {a.id: a.vault for a in self.copier.agents.values() if int(a.vault, 16)}

    def fund(self) -> None:
        retired = {a.id for a in self.copier.agents.values() if a.status == "Retired"}
        self.funder.run(self._accounts(), retired)

    def start_scout(self) -> None:
        """The scout paces its Hyperliquid calls and takes ~10-15 min, so it gets its own thread."""
        t = getattr(self, "_scout_thread", None)
        if t and t.is_alive():
            return
        self._scout_thread = threading.Thread(target=lambda: self._run("scout", self.run_scout), name="scout", daemon=True)
        self._scout_thread.start()

    def run_scout(self) -> None:
        followed = self.copier.followed()
        perf = getattr(self, "leader_perf", None)
        stats = perf.view()["leaders"] if perf else None
        self.db.save_leaders(scout.refresh(self.hl, self.cfg.hl_testnet, followed, copy_stats=stats))
        if perf:
            self._run("standins", perf.refresh_standins)  # a leader may have started or stopped slipping
        else:
            self._run("rewire", self.copier.rewire)

    def maybe_daily(self) -> None:
        """Once per UTC day after DISTRIBUTE_HOUR_UTC: reset daily stops, top up the pool, pay out.
        The pool pays once per day, so if nobody is active (or the pool is empty) it waits and
        retries every 30 min instead of burning the day's payout on nothing."""
        now = datetime.now(timezone.utc)
        today = utc_day()
        if now.hour < self.cfg.distribute_hour_utc:
            return
        if self._reset_day != today:
            self.copier.daily_reset()
            self._reset_day = today
        pending = getattr(self, "_pending_payout_tx", None)
        if pending:
            # the payout went out but its receipt wasn't read: record it now (agents' 70% and the 30% burn),
            # before the bridge moves the HYPE on
            try:
                self._record_payout(pending, self.chain.funded_from_tx(pending))
                self._pending_payout_tx = None
            except Exception as e:  # noqa: BLE001
                log.warning("payout %s not readable yet: %s", pending, e)
        if self._distributed_day == today or time.time() < self._daily_retry_at:
            return
        self.flush_activity()
        self._run("keepalive", self.keepalive_starved)
        self.chain.route_fees()
        if self.cfg.feeder_key:
            if self._claimed_day != today:
                self._run("montra", self.claim_fees)
                self._claimed_day = today
            self.chain.forward_fees(self.cfg.feeder_key)
        if self.chain.distributed_today():
            self._distributed_day = today
            return
        if self._paid_by_other_pool():
            log.info("today's payout already came from the previous pool (registry switch): next one tomorrow")
            self._distributed_day = today
            return
        active, bal = self.chain.pool_ready()
        if active == 0 or bal < active:
            log.info("daily pool holding %.4f HYPE: %d active agents; retrying in 30 min", bal / 1e18, active)
            self._daily_retry_at = time.time() + 1800
            return
        if hasattr(self.chain, "last_tx"):
            self.chain.last_tx = None
        try:
            tx, funded = self.chain.distribute()
        except Exception:
            last = getattr(self.chain, "last_tx", None)
            sent = last[1] if last and last[0] == "distribute" else None
            if not sent:
                raise
            log.exception("payout %s sent but its receipt wasn't read; recording it on the next check", sent)
            self._pending_payout_tx = sent
            self._distributed_day = today
            return
        self._distributed_day = today
        self._record_payout(tx, funded)

    def _paid_by_other_pool(self) -> bool:
        """Switching to the v2 registry happens right after a payout from the old pool. The new pool
        then waits a day: today's funding and burn rows are keyed by epoch, so a second payout today
        would collide with them. Its balance just rolls into tomorrow's payout."""
        try:
            epoch = self.chain.current_epoch()
            return bool(self.db.q("SELECT 1 FROM funding_plan WHERE epoch=? LIMIT 1", (epoch,)))
        except Exception as e:  # noqa: BLE001 - no table yet, or the read failed: nothing recorded today
            log.debug("funding_plan check: %s", e)
            return False

    def _record_payout(self, tx, funded) -> None:
        """Agents' funding rows (70% of each share) and the 30% owed to the buy-and-burn."""
        bps = self.pool_burn.bps if self.pool_burn and self.pool_burn.enabled else 0
        burn_by_epoch: dict[int, int] = {}
        for epoch, agent_id, amount in funded:
            to_agent, burn = split_payout(int(amount), bps)
            if burn:
                burn_by_epoch[epoch] = burn_by_epoch.get(epoch, 0) + burn
            self.db.x(
                "INSERT OR IGNORE INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (?,?,?,?)",
                (epoch, agent_id, str(to_agent), tx),
            )
        for epoch, burn in burn_by_epoch.items():
            self.pool_burn.record(epoch, burn)
        if burn_by_epoch:
            self._run("poolburn", self.pool_burn.pay)
        log.info("daily pool: tx=%s, %d agents funded", tx, len(funded))

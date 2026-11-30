"""Own-funds agents can only change hands once they're empty.

With agents as NFTs (AgentRegistryV2), whoever holds an agent's token controls it. An agent trading
its holder's own USDC must not be sold while it still holds that money: the seller could withdraw it
in the moments before the sale lands. Every token is minted locked (ERC-5192). The keeper unlocks it
once it's safe to trade: daily-pool agents (treasury money, never withdrawable) and own-funds agents
holding less than LOCK_MIN_USD. It locks an own-funds agent again as soon as money lands in it.

Fail-safe throughout: if anything can't be read, the token stays (or becomes) locked. A failure on one
agent never stops the others, and this runs on its own thread so a slow transaction can't hold up
copying or payouts (or the other way round).
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("locks")

LOCK_MIN_USD = 1.0
RESYNC_SECS = 600  # re-read every lock from the chain this often, in case one was changed outside the keeper


def wants_lock(mode: str | None, has_account: bool, equity: float | None) -> bool:
    """Pure: should this agent's token be locked? Unknown equity on an own-funds agent: lock (fail safe)."""
    if mode != "own" or not has_account:
        return False
    return equity is None or equity >= LOCK_MIN_USD


class TransferLocks:
    def __init__(self, chain, hl, copier, modes):
        self.chain, self.hl, self.copier, self.modes = chain, hl, copier, modes
        self.state: dict[int, bool] = {}
        self._synced_at = 0.0

    def _holdings(self, vault: str) -> float | None:
        try:
            fn = getattr(self.hl, "holdings_usd", None)
            return fn(vault) if fn else self.hl.book(vault).account_value
        except Exception as e:  # noqa: BLE001 - can't read it: treat as holding funds
            log.warning("account %s unreadable (%s): keeping its agent locked", vault, e)
            return None

    def run(self) -> None:
        if not self.chain.nft:
            return
        resync = time.time() - self._synced_at >= RESYNC_SECS
        if resync:
            self._synced_at = time.time()
        for a in list(self.copier.agents.values()):
            try:
                self._one(a, resync)
            except Exception:  # noqa: BLE001 - one agent's failure doesn't stop the rest
                log.exception("transfer lock for agent %s", a.id)
                self.state.pop(a.id, None)  # unsure what's on-chain now: read it again next pass

    def _one(self, a, resync: bool) -> None:
        if a.status == "Retired":
            return  # the registry refuses to move retired agents anyway
        has_account = bool(int(a.vault, 16))
        mode = self.modes.get(a.id)
        equity = self._holdings(a.vault) if mode == "own" and has_account else None
        want = wants_lock(mode, has_account, equity)
        if resync or a.id not in self.state:
            self.state[a.id] = self.chain.transfer_locked(a.id)
        if self.state[a.id] == want:
            return
        self.chain.set_transfer_lock(a.id, want)
        self.state[a.id] = want
        log.info("agent %s: transfers %s (%s, holds %s)", a.id, "locked" if want else "unlocked", mode or "pool",
                 "unknown" if equity is None else f"${equity:,.2f}")

    def loop(self, every: float = 30.0) -> None:
        while True:
            try:
                self.run()
            except Exception:  # noqa: BLE001
                log.exception("transfer locks")
            time.sleep(every)

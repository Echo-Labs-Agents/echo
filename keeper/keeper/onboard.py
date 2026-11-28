"""Automatic agent setup: what `echo.sh new-agent` used to do by hand, run by the keeper.

For each agent that's deployed on-chain but still Pending:
  1. create its own Hyperliquid account (a fresh key, sealed + stored by KeyStore)
  2. activate the account with $2 USDC from the funding wallet
  3. approve a trade-only API wallet for it (the keeper trades with this)
  4. switch it to Manual (separate spot/perps balances; the sizing reads perps equity)
  5. AgentRegistry.activate(id, account) from the operator wallet -> Live
Then for pool agents the usable copy of the account key is wiped (only the sealed copy remains);
own-funds agents keep it so withdrawals can be paid.

It waits a few minutes after a deploy for the deployer's funding choice (own funds needs a
signature right after deploying) before setting a still-undecided agent up as a pool agent.
Each step is recorded, so a failure resumes where it stopped on the next pass.
"""

from __future__ import annotations

import logging
import time

from eth_account import Account
from hyperliquid.exchange import Exchange

from .chain import Chain
from .db import DB
from .feed import Feed
from .hl import HL, action_ok
from .keystore import KeyStore
from .modes import Modes

log = logging.getLogger("onboard")

ACTIVATION_USD = 2.0
MODE_GRACE_SECS = 180
LOW_FLOAT_WARN_SECS = 3600


class Onboarder:
    def __init__(self, hl: HL, chain: Chain, db: DB, feed: Feed, keys: KeyStore, modes: Modes,
                 funding_key: str, withdrawer=None, dry_run: bool = False, keep_pool_keys: bool = False):
        self.hl, self.chain, self.db, self.feed, self.keys, self.modes = hl, chain, db, feed, keys, modes
        self.funding = Account.from_key(funding_key)
        self.withdrawer = withdrawer
        self.dry_run = dry_run
        self.keep_pool_keys = keep_pool_keys  # POOL_PAYMENTS: pool agents pay from Echo-approved services
        self._warned = 0.0
        self._failures: dict[int, int] = {}

    def pending(self, agents) -> list:
        now = time.time()
        out = []
        for a in agents:
            if a.status != "Pending" or int(a.vault, 16):
                continue
            if not self.modes.is_set(a.id) and now - (a.created_at or 0) < MODE_GRACE_SECS:
                continue  # give the deployer a moment to sign "own funds"
            out.append(a)
        return out

    def run(self, agents) -> list[int]:
        done = []
        for a in self.pending(agents):
            if self._failures.get(a.id, 0) >= 5:
                continue  # stop hammering a broken one; restart clears it
            try:
                if self.onboard(a):
                    done.append(a.id)
            except Exception as e:  # noqa: BLE001
                self._failures[a.id] = self._failures.get(a.id, 0) + 1
                log.warning("agent %s setup failed (%d/5): %s", a.id, self._failures[a.id], e)
        return done

    def onboard(self, a) -> bool:
        own = self.modes.get(a.id) == "own"
        if not self.modes.is_set(a.id):
            self.modes.set_once(a.id, "pool", int(time.time() * 1000))  # no choice made: a pool agent
        if self.dry_run:
            log.info("DRY_RUN would set up agent %s (%s, %s)", a.id, a.name, "own funds" if own else "pool")
            return False

        r = self.keys.row(a.id)
        if not r:
            acct = Account.create()
            key = acct.key.hex()
            self.keys.create(a.id, acct.address, key if key.startswith("0x") else "0x" + key)
            r = self.keys.row(a.id)
            log.info("agent %s: created Hyperliquid account %s", a.id, acct.address)
        account = r["account"]

        if not r["activated"]:
            free = self.hl.withdrawable(self.funding.address)
            if free < ACTIVATION_USD:
                if time.time() - self._warned > LOW_FLOAT_WARN_SECS:
                    log.error("funding wallet has $%.2f on Hyperliquid perps; agent setup needs $%.0f each. "
                              "Send USDC to %s on Hyperliquid.", free, ACTIVATION_USD, self.funding.address)
                    self._warned = time.time()
                return False
            res = Exchange(self.funding, self.hl.url).usd_transfer(ACTIVATION_USD, account)
            if not action_ok(res):
                raise RuntimeError(f"activation transfer failed: {res}")
            self.keys.mark(a.id, activated=1)
            time.sleep(2)

        account_key = self.keys.account_key(a.id)
        if not account_key:
            raise RuntimeError("no usable account key (already wiped?)")
        acct = Account.from_key(account_key)

        r = self.keys.row(a.id)
        if not r["api_key_enc"]:
            result, api_key = Exchange(acct, self.hl.url).approve_agent(f"echo-{a.id}")
            if not action_ok(result):
                raise RuntimeError(f"API wallet approval failed: {result}")
            self.keys.set_api(a.id, Account.from_key(api_key).address, api_key)
        api_key = self.keys.api_keys()[account.lower()]

        if not r["manual"]:
            ex = Exchange(acct, self.hl.url)
            if hasattr(ex, "user_set_abstraction"):
                res = ex.user_set_abstraction(acct.address, "disabled")
            else:
                res = Exchange(Account.from_key(api_key), self.hl.url, account_address=account).agent_set_abstraction("i")
            if action_ok(res):
                self.keys.mark(a.id, manual=1)
            else:
                log.warning("agent %s: couldn't switch to Manual mode (%s); it still trades", a.id, res)

        self.hl.agent_keys[account.lower()] = api_key
        tx = self.chain.activate(a.id, account)
        self.keys.mark(a.id, done=1)
        if own and self.withdrawer:
            self.withdrawer.keys[account.lower()] = account_key
        elif not self.keep_pool_keys:
            self.keys.wipe_usable(a.id)  # pool agent: from now on only the sealed copy exists
        log.info("agent %s (%s) set up as %s: account %s, activate tx %s", a.id, a.name,
                 "own funds" if own else "pool", account, tx)
        event = {"type": "live", "agentId": a.id, "name": a.name, "mode": "own" if own else "pool",
                 "time": int(time.time() * 1000)}
        self.db.push_feed(event)
        self.feed.broadcast(event)
        self._failures.pop(a.id, None)
        return True

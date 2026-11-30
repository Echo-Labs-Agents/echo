"""Agents as NFTs: control follows the token, and nothing a seller set up survives the sale."""
from types import SimpleNamespace

import pytest

from keeper.chain import Agent
from keeper.copier import Copier
from keeper.db import DB
from keeper.locks import LOCK_MIN_USD, TransferLocks, wants_lock
from keeper.payments import Payments, validate
from keeper.sizing import Book, Caps

CAPS = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)
VAULT = "0x" + "1" * 40
SELLER, BUYER = "0x" + "a" * 40, "0x" + "b" * 40


def agent(owner=SELLER, id=1, status="Live"):
    return Agent(id=id, deployer=owner, status=status, risk=1, last_active_at=0, vault=VAULT, name="a",
                 leaders=["0x" + "c" * 40], caps=CAPS)


# ------------------------------------------------------------ transfer locks

def test_only_own_funds_agents_holding_money_are_locked():
    assert wants_lock("own", True, 50.0)
    assert wants_lock("own", True, LOCK_MIN_USD)
    assert not wants_lock("own", True, 0.4)      # emptied: can be sold
    assert not wants_lock("pool", True, 500.0)   # treasury money is never withdrawable
    assert not wants_lock("own", False, None)    # no account yet: nothing inside
    assert wants_lock("own", True, None)         # can't read the balance: stay locked


class LockChain:
    nft = True
    def __init__(self): self.locked, self.sent = {}, []
    def transfer_locked(self, i): return self.locked.get(i, False)
    def set_transfer_lock(self, i, v): self.sent.append((i, v)); self.locked[i] = v


def test_lock_follows_the_balance_and_only_sends_changes():
    chain, equity = LockChain(), {"v": 120.0}
    hl = SimpleNamespace(book=lambda v: Book(account_value=equity["v"], positions={}, entries={}))
    modes = SimpleNamespace(get=lambda i: "own")
    locks = TransferLocks(chain, hl, SimpleNamespace(agents={1: agent()}), modes)
    locks.run()
    locks.run()
    assert chain.sent == [(1, True)]
    equity["v"] = 0.2                      # the holder withdrew everything
    locks.run()
    assert chain.sent == [(1, True), (1, False)] and locks.state[1] is False


def test_v1_registry_never_touches_locks():
    chain = LockChain()
    chain.nft = False
    TransferLocks(chain, None, SimpleNamespace(agents={1: agent()}), SimpleNamespace(get=lambda i: "own")).run()
    assert chain.sent == []


# ------------------------------------------------------------ payment settings don't survive a sale

def test_new_holder_starts_with_payments_off_and_no_sessions(tmp_path):
    p = Payments(DB(str(tmp_path / "p.db")))
    pol = validate({"enabled": True, "services": [{"origin": "https://svc.example", "payTo": "0x" + "d" * 40}]})
    pol["owner"] = SELLER
    p.save_policy(1, pol, 5)
    p.add_session(1, 10**15, "0xsig")
    p.reset_for_new_owner(1)
    after = p.policy(1)
    assert after["enabled"] is False and after["services"] == [] and after["owner"] == ""
    assert p.session_expires(1, "0xsig") == 0
    assert p.signed_ms(1) == 5   # a replay of the seller's old signed policy is still refused


def test_payer_refuses_settings_made_by_a_previous_holder(tmp_path):
    from keeper import x402 as X
    from keeper.modes import Modes
    db = DB(str(tmp_path / "x.db"))
    payments, modes = Payments(db), Modes(db)
    modes.set_once(1, "own", 1)
    pol = validate({"enabled": True, "services": [{"origin": "https://svc.example", "payTo": "0x" + "d" * 40}]})
    pol["owner"] = SELLER
    payments.save_policy(1, pol, 1)
    payer = X.Payer(None, db, None, payments, None, modes, lambda a: "key", False, False,
                    get=lambda *a, **k: pytest.fail("must not fetch"))
    with pytest.raises(ValueError, match="previous holder"):
        payer.pay(agent(owner=BUYER), "https://svc.example/data")


# ------------------------------------------------------------ the keeper notices a transfer

class Chain:
    def __init__(self, a): self.list = [a]
    def agents(self): return self.list


def test_copier_reports_an_owner_change_once():
    seen = []
    chain = Chain(agent(SELLER))
    hl = SimpleNamespace(on_fills=lambda *a: 1, off_fills=lambda *a: None)
    c = Copier(hl, chain, SimpleNamespace(slipping=set, standins=dict), SimpleNamespace(), 0.01, False, controls=object())
    c.on_owner_change = lambda a, old, new: seen.append((a.id, old, new))
    c.sync_agents()
    chain.list = [agent(BUYER)]
    c.sync_agents()
    c.sync_agents()
    assert seen == [(1, SELLER, BUYER)]


def test_creator_is_read_once_and_only_on_v2():
    from keeper.chain import Chain

    calls = []

    class Fn:
        def __init__(self, v): self.v = v
        def call(self): calls.append(1); return self.v

    class Funcs:
        def creatorOf(self, i): return Fn("0xABCDEF0000000000000000000000000000000001")

    class Reg: functions = Funcs()

    c = Chain.__new__(Chain)
    c.registry = Reg()
    c._nft = True
    assert c.creator_of(3) == "0xabcdef0000000000000000000000000000000001"
    assert c.creator_of(3) == "0xabcdef0000000000000000000000000000000001"
    assert len(calls) == 1
    v1 = Chain.__new__(Chain)
    v1._nft = False
    assert v1.creator_of(3) is None


# ------------------------------------------------------------ review fixes: fail safe everywhere

def test_tokens_start_locked_and_only_safe_ones_are_unlocked():
    chain = LockChain()
    chain.locked = {1: True, 2: True, 3: True, 4: True}          # every token is minted locked
    agents = {1: agent(id=1), 2: agent(id=2), 3: agent(id=3), 4: agent(id=4, status="Retired")}
    mode = {1: "pool", 2: "own", 3: "own", 4: "pool"}
    held = {VAULT: 0.0}
    hl = SimpleNamespace(holdings_usd=lambda v: held[v])
    locks = TransferLocks(chain, hl, SimpleNamespace(agents=agents), SimpleNamespace(get=mode.get))
    held[VAULT] = 50.0
    locks.run()
    assert chain.sent == [(1, False)]               # pool: tradeable. own with money: stays locked. retired: untouched
    held[VAULT] = 0.0
    locks.run()
    assert sorted(chain.sent) == [(1, False), (2, False), (3, False)]


def test_unreadable_balance_keeps_the_lock_and_one_failure_does_not_stop_the_rest():
    chain = LockChain()
    chain.locked = {1: True, 2: True}
    agents = {1: agent(id=1), 2: agent(id=2)}
    def boom(v): raise RuntimeError("hl down")
    locks = TransferLocks(chain, SimpleNamespace(holdings_usd=boom), SimpleNamespace(agents=agents),
                          SimpleNamespace(get={1: "own", 2: "pool"}.get))
    orig = chain.transfer_locked
    chain.transfer_locked = lambda i: (_ for _ in ()).throw(RuntimeError("rpc")) if i == 1 else orig(i)
    locks.run()
    assert chain.sent == [(2, False)]               # agent 1 failed, agent 2 still handled
    assert 1 not in locks.state                     # re-read next time
    chain.transfer_locked = orig
    locks.run()
    assert chain.sent == [(2, False)]               # agent 1's balance is unreadable: it stays locked


def test_lock_state_is_re_read_from_chain_periodically():
    import keeper.locks as L
    chain = LockChain()
    locks = TransferLocks(chain, SimpleNamespace(holdings_usd=lambda v: 0.0), SimpleNamespace(agents={1: agent()}),
                          SimpleNamespace(get=lambda i: "pool"))
    locks.run()
    assert chain.sent == []
    chain.locked[1] = True                          # someone locked it outside the keeper
    locks._synced_at -= L.RESYNC_SECS + 1
    locks.run()
    assert chain.sent == [(1, False)]


def test_registry_version_is_not_guessed_after_an_rpc_error():
    from keeper.chain import Chain as RealChain

    class Timeout(Exception): pass
    class ContractLogicError(Exception): pass
    state = {"err": Timeout("read timed out")}

    class Call:
        def call(self):
            if state["err"]: raise state["err"]
            return True
    reg = SimpleNamespace(functions=SimpleNamespace(supportsInterface=lambda b: Call()))
    c = RealChain.__new__(RealChain)
    c.registry = reg
    assert c.nft is False and not hasattr(c, "_nft")   # not remembered
    state["err"] = None
    assert c.nft is True
    v1 = RealChain.__new__(RealChain)
    v1.registry = SimpleNamespace(functions=SimpleNamespace(supportsInterface=lambda b: SimpleNamespace(
        call=lambda: (_ for _ in ()).throw(ContractLogicError("execution reverted")))))
    assert v1.nft is False and v1._nft is False         # a revert means v1: remembered


def test_wiring_check_refuses_a_pool_or_splitter_from_another_registry():
    from keeper.chain import Chain as RealChain
    def c(addr, reg):
        return SimpleNamespace(address=addr, functions=SimpleNamespace(registry=lambda: SimpleNamespace(call=lambda: reg)))
    ch = RealChain.__new__(RealChain)
    ch.registry = SimpleNamespace(address="0xNEW")
    ch.pool, ch.splitter = c("0xP", "0xnew"), c("0xS", "0xnew")
    ch.check_wiring()
    ch.splitter = c("0xS", "0xOLD")
    with pytest.raises(RuntimeError, match="ProfitSplitter"):
        ch.check_wiring()


def test_holdings_count_spot_and_treat_unknown_tokens_as_funded():
    from keeper.hl import HL
    h = HL.__new__(HL)
    spot = {"balances": [{"coin": "USDC", "total": "12.5"}]}
    h.info = SimpleNamespace(user_state=lambda a: {"marginSummary": {"accountValue": "0.3"}},
                             spot_user_state=lambda a: spot)
    assert h.holdings_usd("0x1") == pytest.approx(12.8)
    spot["balances"].append({"coin": "HYPE", "total": "0.01"})
    assert h.holdings_usd("0x1") == float("inf")
    spot["balances"] = [{"coin": "HYPE", "total": "0"}]
    assert h.holdings_usd("0x1") == pytest.approx(0.3)


def test_new_pool_waits_a_day_after_the_old_pool_paid(tmp_path):
    from keeper.jobs import Jobs
    db = DB(str(tmp_path / "j.db"))
    db.x("CREATE TABLE IF NOT EXISTS funding_plan(epoch INTEGER, agent_id INTEGER, amount_wei TEXT, tx TEXT, "
         "PRIMARY KEY(epoch, agent_id))")
    j = Jobs.__new__(Jobs)
    j.db, j.chain = db, SimpleNamespace(current_epoch=lambda: 20500)
    assert j._paid_by_other_pool() is False
    db.x("INSERT INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (20500, 1, '5', '0xold')")
    assert j._paid_by_other_pool() is True


def test_old_payment_settings_get_an_owner_on_v1_and_are_reset_on_v2(tmp_path):
    p = Payments(DB(str(tmp_path / "o.db")))
    on = validate({"enabled": True, "services": [{"origin": "https://svc.example", "payTo": "0x" + "d" * 40}]})
    p.save_policy(1, dict(on), 1)                          # saved before owners were recorded
    p.save_policy(2, dict(on, owner=SELLER), 1)            # recorded for the seller, agent since sold
    p.save_policy(3, dict(on, owner=BUYER), 1)             # current: untouched
    assert p.reconcile_owners({1: SELLER, 2: BUYER, 3: BUYER}, backfill=True) == [
        (1, "recorded the deployer as their owner"), (2, "made by a previous holder: switched off")]
    assert p.policy(1)["owner"] == SELLER and p.policy(1)["enabled"] is True
    assert p.policy(2)["enabled"] is False and p.policy(3)["enabled"] is True
    p.save_policy(4, dict(on), 1)
    assert p.reconcile_owners({4: BUYER}, backfill=False) == [(4, "made by a previous holder: switched off")]


def test_payer_refuses_settings_with_no_recorded_owner(tmp_path):
    from keeper import x402 as X
    from keeper.modes import Modes
    db = DB(str(tmp_path / "x.db"))
    payments, modes = Payments(db), Modes(db)
    modes.set_once(1, "own", 1)
    payments.save_policy(1, validate({"enabled": True, "services": [{"origin": "https://svc.example",
                                                                      "payTo": "0x" + "d" * 40}]}), 1)
    payer = X.Payer(None, db, None, payments, None, modes, lambda a: "key", False, False,
                    get=lambda *a, **k: pytest.fail("must not fetch"))
    with pytest.raises(ValueError, match="previous holder"):
        payer.pay(agent(owner=BUYER), "https://svc.example/data")


def test_a_slow_sync_never_undoes_a_fresher_owner_read():
    import time as _t
    seen = []
    chain = Chain(agent(SELLER))
    hl = SimpleNamespace(on_fills=lambda *a: 1, off_fills=lambda *a: None)
    c = Copier(hl, chain, SimpleNamespace(slipping=set, standins=dict), SimpleNamespace(), 0.01, False, controls=object())
    c.on_owner_change = lambda a, old, new: seen.append((old, new))
    c.sync_agents()
    stale = agent(SELLER)                                   # read from the chain before the transfer landed

    def slow_agents():
        c.agents[1].deployer = BUYER                        # meanwhile a signed request read the new holder
        c.owner_fresh_at[1] = _t.time() + 1
        return [stale]
    chain.agents = slow_agents
    c.sync_agents()
    assert c.agents[1].deployer == BUYER and seen == []

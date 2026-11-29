import time
from types import SimpleNamespace

from keeper import jobs as jobs_mod
from keeper.jobs import Jobs


class FakeChain:
    def __init__(self, active, bal):
        self.active, self.bal = active, bal
        self.done = False
        self.calls = 0

    def route_fees(self): pass
    def forward_fees(self, key): pass
    def distributed_today(self): return self.done
    def pool_ready(self): return self.active, self.bal

    def distribute(self):
        self.calls += 1
        self.done = True
        return "0xabc", [(1, 1, self.bal)]


class FakeCopier:
    def __init__(self): self.resets = 0
    def daily_reset(self): self.resets += 1


class FakeDB:
    def __init__(self): self.rows = []
    def x(self, sql, args=()): self.rows.append(args)
    def unreported_activity(self): return []


def make(active, bal):
    cfg = SimpleNamespace(distribute_hour_utc=0, feeder_key="", montra_fee_contract="")
    j = Jobs(cfg, None, FakeChain(active, bal), FakeDB(), FakeCopier(), None)
    return j


def test_holds_when_no_active_agents_then_pays_once_someone_is():
    j = make(0, 10**18)
    j.maybe_daily()
    assert j.chain.calls == 0 and j.copier.resets == 1
    assert j._daily_retry_at > time.time()        # waits ~30 min
    j.maybe_daily()                                # still inside the wait: nothing
    assert j.chain.calls == 0
    j._daily_retry_at = 0                          # 30 min later, an agent traded
    j.chain.active = 1
    j.maybe_daily()
    assert j.chain.calls == 1 and j.db.rows        # paid, funding plan saved
    j.maybe_daily()                                # same day: never twice
    assert j.chain.calls == 1 and j.copier.resets == 1


def test_holds_when_pool_empty():
    j = make(3, 0)
    j.maybe_daily()
    assert j.chain.calls == 0


def test_already_ran_today_is_respected():
    j = make(2, 10**18)
    j.chain.done = True
    j.maybe_daily()
    assert j.chain.calls == 0 and j._distributed_day is not None


def test_keepalive_only_for_pool_agents_too_small_to_trade():
    from keeper.sizing import Caps
    cons = Caps(2, 500, 300)    # needs $100
    degen = Caps(10, 2000, 1200)  # needs $5
    A = lambda i, caps: SimpleNamespace(id=i, status="Live", vault="0x" + "1" * 40, caps=caps)
    rec = []
    chain = SimpleNamespace(record_activity=lambda items: rec.append([i for i, _ in items]))
    copier = SimpleNamespace(agents={1: A(1, cons), 2: A(2, degen), 3: A(3, cons), 4: A(4, degen)},
                             equity={1: 26.2, 2: 1.0, 3: 500.0, 4: 2.0})
    modes = SimpleNamespace(own_ids=lambda: {4})
    j = Jobs(SimpleNamespace(), None, chain, FakeDB(), copier, None, modes=modes)
    j.keepalive_starved()
    assert rec == [[1, 2]]   # 3 is big enough (must trade), 4 is own-funds


def test_thirty_percent_of_each_payout_is_set_aside_to_burn(tmp_path):
    from keeper.db import DB
    from keeper.pool_burn import PoolBurn
    db = DB(str(tmp_path / "d.db"))
    pb = PoolBurn(db, SimpleNamespace(broadcast=lambda e: None), 3000, "0xbuyback")
    cfg = SimpleNamespace(distribute_hour_utc=0, feeder_key="", montra_fee_contract="")
    chain = FakeChain(2, 10 * 10**18)
    chain.distribute = lambda: (setattr(chain, "calls", chain.calls + 1) or "0xabc",
                                [(5, 1, 5 * 10**18), (5, 2, 5 * 10**18)])
    j = Jobs(cfg, None, chain, db, FakeCopier(), None, pool_burn=pb)
    j.maybe_daily()
    plan = {r["agent_id"]: int(r["amount_wei"]) for r in db.q("SELECT * FROM funding_plan")}
    assert plan == {1: int(3.5 * 10**18), 2: int(3.5 * 10**18)}   # agents are funded from 70%
    assert pb.owed() == 3 * 10**18                                # 30% owed to the buy-and-burn
    pb.record(5, 3 * 10**18)                                      # recorded once per payout
    assert pb.owed() == 3 * 10**18


def test_bridge_never_touches_what_the_burn_is_owed():
    from keeper.bridge import EnsoBridge, ELYSIUM_GAS_RESERVE_WEI
    b = EnsoBridge.__new__(EnsoBridge)
    b.db = SimpleNamespace(q=lambda *a: [])
    b.w3 = SimpleNamespace(eth=SimpleNamespace(get_balance=lambda a: 10 * 10**18, gas_price=1))
    b.address, b.min_wei, b.max_fee_bps, b.reserve = "0xf", 10**17, 100, (lambda: 3 * 10**18)
    seen = {}
    def quote(amount):
        seen["amount"] = amount
        raise StopIteration
    b.quote = quote
    try:
        b.run()
    except StopIteration:
        pass
    assert seen["amount"] <= 7 * 10**18 - ELYSIUM_GAS_RESERVE_WEI


def test_pool_burn_waits_for_funds_then_sends_everything_owed_once(tmp_path, monkeypatch):
    import web3
    if not hasattr(web3.Web3, "to_checksum_address"):  # test stub
        monkeypatch.setattr(web3.Web3, "to_checksum_address", staticmethod(lambda a: a), raising=False)
    from keeper.db import DB
    from keeper.pool_burn import PoolBurn
    db = DB(str(tmp_path / "p.db"))
    sent = []
    eth = SimpleNamespace(balance=10**18, gas_price=1)
    eth.get_balance = lambda a: eth.balance
    eth.get_transaction_count = lambda a, b: 0
    eth.estimate_gas = lambda tx: 21000
    eth.send_raw_transaction = lambda raw: (sent.append(raw) or SimpleNamespace(hex=lambda: "0xbeef"))
    eth.wait_for_transaction_receipt = lambda h, timeout: SimpleNamespace(status=1)
    feed = SimpleNamespace(events=[], broadcast=lambda e: feed.events.append(e))
    pb = PoolBurn(db, feed, 3000, "0x" + "b" * 40, SimpleNamespace(eth=eth), 99901)
    pb.acct = SimpleNamespace(address="0xf", sign_transaction=lambda tx: SimpleNamespace(raw_transaction=tx))
    pb.record(1, 2 * 10**18)
    pb.record(2, 10**18)
    assert pb.pay() is None and not sent            # wallet holds 1 HYPE, owes 3: waits
    eth.balance = 5 * 10**18
    assert pb.pay() == "0xbeef" and sent[0]["value"] == 3 * 10**18
    assert pb.owed() == 0 and pb.pay() is None and len(sent) == 1
    assert feed.events[-1]["type"] == "poolburn" and pb.public()["totalHype"] == 3.0


def test_payout_whose_receipt_times_out_is_still_split_and_burned(tmp_path):
    from keeper.db import DB
    from keeper.pool_burn import PoolBurn
    db = DB(str(tmp_path / "r.db"))
    pb = PoolBurn(db, SimpleNamespace(broadcast=lambda e: None), 3000, "0xbuyback")
    pb.pay = lambda: None
    cfg = SimpleNamespace(distribute_hour_utc=0, feeder_key="", montra_fee_contract="")
    chain = FakeChain(1, 10 * 10**18)
    chain.last_tx = None
    def distribute():
        chain.calls += 1
        chain.done = True
        chain.last_tx = ("distribute", "0xfeed")
        raise TimeoutError("receipt not ready after 120s")
    chain.distribute = distribute
    chain.funded_from_tx = lambda h: [(9, 1, 10 * 10**18)] if h == "0xfeed" else []
    j = Jobs(cfg, None, chain, db, FakeCopier(), None, pool_burn=pb)
    j.maybe_daily()
    assert j._pending_payout_tx == "0xfeed" and pb.owed() == 0   # bridge holds off meanwhile (main.py)
    j.maybe_daily()
    assert j._pending_payout_tx is None and pb.owed() == 3 * 10**18
    assert int(db.q("SELECT amount_wei FROM funding_plan")[0]["amount_wei"]) == 7 * 10**18
    assert chain.calls == 1


def test_another_tx_timing_out_is_not_mistaken_for_the_payout(tmp_path):
    from keeper.db import DB
    db = DB(str(tmp_path / "o.db"))
    cfg = SimpleNamespace(distribute_hour_utc=0, feeder_key="", montra_fee_contract="")
    chain = FakeChain(1, 10**18)
    chain.last_tx = None
    def distribute():
        chain.last_tx = ("setStatus", "0xother")   # another thread's tx; distribute failed before sending
        raise RuntimeError("estimate gas failed")
    chain.distribute = distribute
    j = Jobs(cfg, None, chain, db, FakeCopier(), None)
    import pytest
    with pytest.raises(RuntimeError):
        j.maybe_daily()
    assert j._distributed_day is None   # will try again

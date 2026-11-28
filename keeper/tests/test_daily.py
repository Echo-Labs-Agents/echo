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

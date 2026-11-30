"""Fixes for three reported issues: fee charged while recovering a loss, daily stop marking an agent
Stopped while positions are still open, and retired agents keeping their positions."""
from keeper.chain import Agent
from keeper.copier import Copier
from keeper.sizing import Book, Caps, own_fee, withdraw_plan

CAPS = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)
VAULT = "0x" + "1" * 40


def agent(status="Live"):
    return Agent(id=7, deployer="0xd", status=status, risk=1, last_active_at=0, vault=VAULT,
                 name="a", leaders=["0xaaa"], caps=CAPS)


def book(positions):
    return Book(account_value=100.0, positions=dict(positions), entries={})


# ------------------------------------------------------------ 1. no fee on recovering a loss

def test_withdrawing_at_a_loss_keeps_the_loss_on_the_books():
    # deposited 1000, down to 800, withdraw 100: the mark drops by 100, not to 700
    p = withdraw_plan(800, 1000, 800, 100)
    assert p["fee"] == 0 and p["amount"] == 100 and p["new_hwm"] == 900
    # climbs back from 700 to 900: still no profit, so no fee
    assert withdraw_plan(900, p["new_hwm"], 900, 0)["fee"] == 0
    # only gains above the old mark are charged
    q = withdraw_plan(950, p["new_hwm"], 950, 0)
    assert q["fee"] == own_fee(50)[0]


def test_withdrawing_in_profit_still_settles_the_fee():
    p = withdraw_plan(150, 100, 150, 50)
    assert p["fee"] == 10 and p["new_hwm"] == 90


class _DB:
    def __init__(self, hwm): self.hwm = hwm; self.rows = []
    def agent(self, _): return {"hwm_usd": self.hwm}
    def set_agent(self, _, **kw): self.hwm = kw.get("hwm_usd", self.hwm)
    def x(self, *a): self.rows.append(a)


def test_failed_payout_at_a_loss_leaves_the_mark_alone(monkeypatch):
    from keeper import withdraw as w

    class HL:
        url = ""
        def book(self, _): return Book(account_value=800.0, positions={}, entries={})
        def withdrawable(self, _): return 800.0

    class Ex:
        def usd_transfer(self, usd, to): return {"status": "err"}

    db = _DB(1000.0)
    wd = w.Withdrawer.__new__(w.Withdrawer)
    wd.hl, wd.db, wd.keys, wd.buyback, wd.dev, wd.dry_run = HL(), db, {VAULT: "k"}, "0xb", "0xdev", False
    wd.controls, wd.feed, wd.refresh, wd.modes = None, None, None, None
    import threading
    wd._lock = threading.Lock()
    monkeypatch.setattr(wd, "_ex", lambda _a: Ex())
    try:
        wd.withdraw(agent(), 100, 0)
    except RuntimeError:
        pass
    assert db.hwm == 1000.0  # before the fix this became 800, writing the loss off


# ------------------------------------------------------------ 2 + 3. closing positions

class FakeHL:
    def __init__(self, positions, closes_work=True):
        self.positions, self.closes_work, self.closed = dict(positions), closes_work, []
    def has_key(self, _): return True
    def book(self, _): return book(self.positions)
    def close(self, _v, coin, _s):
        self.closed.append(coin)
        if self.closes_work:
            self.positions.pop(coin, None)
            return {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}
        return {"status": "err", "response": "rejected"}
    def on_fills(self, *a): return 1
    def off_fills(self, *a): pass


class FakeChain:
    def __init__(self, agents=()): self.list, self.statuses = list(agents), []
    def agents(self): return self.list
    def set_status(self, i, s): self.statuses.append((i, s))


class FakeDB:
    def __init__(self): self.feed, self.state = [], {}
    def push_feed(self, e): self.feed.append(e)
    def set_agent(self, i, **kw): self.state.update(kw)
    def slipping(self): return set()
    def standins(self): return {}


class FakeFeed:
    def broadcast(self, e): pass


def copier(hl, chain):
    return Copier(hl, chain, FakeDB(), FakeFeed(), 0.01, False, controls=object())


def test_daily_stop_does_not_mark_stopped_while_positions_are_open():
    hl, chain = FakeHL({"BTC": 0.1, "ETH": -2}, closes_work=False), FakeChain()
    c, a = copier(hl, chain), agent()
    assert c.stop(a, hl.book(VAULT), "daily stop") is False
    assert chain.statuses == [] and a.status == "Live"  # stays Live so the next pass retries
    assert [e["type"] for e in c.db.feed] == ["stop_pending"]
    c.stop(a, hl.book(VAULT), "daily stop")
    assert [e["type"] for e in c.db.feed] == ["stop_pending"]  # not repeated every pass

    hl.closes_work = True
    assert c.stop(a, hl.book(VAULT), "daily stop") is True
    assert chain.statuses == [(7, "Stopped")] and a.status == "Stopped" and not hl.positions


def test_close_that_reports_ok_but_leaves_a_position_is_not_flat():
    hl, chain = FakeHL({"BTC": 0.1}), FakeChain()
    hl.close = lambda _v, coin, _s: {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}
    c, a = copier(hl, chain), agent()
    assert c.stop(a, hl.book(VAULT), "daily stop") is False and chain.statuses == []


def test_retired_agent_gets_its_positions_closed():
    a = agent("Retired")
    hl, chain = FakeHL({"BTC": 0.1, "SOL": 5}, closes_work=False), FakeChain([a])
    c = copier(hl, chain)
    c.sync_agents()
    assert c._q.get_nowait() == ("retire", 7)
    c._pending.clear()  # what the worker does when it takes an item
    c.wind_down(7)
    assert set(hl.closed) == {"BTC", "SOL"} and 7 not in c._retired_flat  # failed: retry next sync

    c.sync_agents()
    assert c._q.get_nowait() == ("retire", 7)
    c._pending.clear()
    hl.closes_work = True
    c.wind_down(7)
    assert not hl.positions and 7 in c._retired_flat
    assert c.db.feed[-1]["type"] == "retired"

    c.sync_agents()  # flat now: no more checks
    assert c._q.empty()


# ------------------------------------------------------------ daily stop base

class PnlHL(FakeHL):
    def __init__(self, equity, pnl, start):
        super().__init__({})
        self.equity, self.pnl, self.start = equity, pnl, start
    def book(self, _): return Book(account_value=self.equity, positions={}, entries={})
    def day_pnl(self, _): return (self.pnl, self.start)


def test_fresh_pool_payout_does_not_turn_a_tiny_dip_into_a_daily_stop():
    # 24h ago the account held $2 (activation). Then $290 of pool money landed and it lost $0.18.
    a = agent()
    a.caps = Caps(max_leverage=10, max_position_bps=2000, daily_stop_bps=1200)
    c = copier(PnlHL(equity=290.07, pnl=-0.18, start=2.0), FakeChain())
    assert c._stop_check(7, a, 290.07) is False


def test_a_real_loss_still_stops_the_agent():
    a = agent()  # 6% stop
    c = copier(PnlHL(equity=930.0, pnl=-70.0, start=1000.0), FakeChain())
    assert c._stop_check(7, a, 930.0) is True


def test_wrongly_stopped_agents_are_resumed_at_startup():
    a = agent("Stopped")
    a.caps = Caps(max_leverage=10, max_position_bps=2000, daily_stop_bps=1200)
    chain = FakeChain([a])
    c = copier(PnlHL(equity=290.07, pnl=-0.18, start=2.0), chain)
    c.sync_agents()
    c.recheck_stopped()
    assert chain.statuses == [(7, "Live")] and c.agents[7].status == "Live"


def test_properly_stopped_agents_stay_stopped_at_startup():
    a = agent("Stopped")
    chain = FakeChain([a])
    c = copier(PnlHL(equity=930.0, pnl=-70.0, start=1000.0), chain)
    c.sync_agents()
    c.recheck_stopped()
    assert chain.statuses == []

"""Agents enter only with a leader's fresh trade; between trades they only trim and close."""
from keeper.chain import Agent
from keeper.copier import Copier
from keeper.sizing import Book, Caps, gate_targets

CAPS = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)
VAULT = "0x" + "1" * 40
LEADER = "0x" + "2" * 40


def test_sync_never_opens_or_adds():
    assert gate_targets({}, {"BTC": 0.1}) == {}                       # leader's old BTC long: not joined
    assert gate_targets({"ETH": 1.0}, {"ETH": 2.0}) == {"ETH": 1.0}   # not added to
    assert gate_targets({"ETH": 2.0}, {"ETH": 1.0}) == {"ETH": 1.0}   # trimmed
    assert gate_targets({"ETH": 2.0}, {}) == {"ETH": 0.0}             # closed when leaders are out
    assert gate_targets({"SOL": 5.0}, {"SOL": -5.0}) == {"SOL": 0.0}  # flip without a fresh sell: close only


def test_fresh_trade_allows_entry_only_in_its_direction():
    assert gate_targets({}, {"BTC": 0.1}, may_buy={"BTC"}) == {"BTC": 0.1}
    assert gate_targets({}, {"BTC": 0.1}, may_sell={"BTC"}) == {}       # leader sold: don't open a long
    assert gate_targets({}, {"BTC": -0.1}, may_sell={"BTC"}) == {"BTC": -0.1}
    assert gate_targets({"SOL": 5.0}, {"SOL": -5.0}, may_sell={"SOL"}) == {"SOL": -5.0}


class HL:
    def __init__(self):
        self.orders = []
        self.leader = Book(account_value=100_000.0, positions={"BTC": 2.0, "ETH": 20.0}, entries={})
    def has_key(self, _): return True
    def book(self, addr):
        return self.leader if addr == LEADER else Book(account_value=1000.0, positions={}, entries={})
    def mids(self): return {"BTC": 90_000.0, "ETH": 3_000.0}
    def coin_max_leverage(self): return {"BTC": 40, "ETH": 25}
    def meta(self): return {"BTC": {"szDecimals": 5}, "ETH": {"szDecimals": 4}}
    def day_pnl(self, _): return (0.0, 1000.0)
    def ensure_leverage(self, *a): pass
    def market(self, _v, coin, size, _s):
        self.orders.append((coin, size)); return {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}
    def on_fills(self, *a): return 1
    def off_fills(self, *a): pass


class Controls:
    def get(self, _): return {"paused": False, "slPct": 0, "tpPct": 0}
    def observe(self, *a): pass
    def row(self, _): return None
    def bench(self, _): return {}
    def release(self, *a): pass


class DB:
    def slipping(self): return set()
    def standins(self): return {}
    def push_feed(self, e): pass
    def agent(self, _): return None
    def set_agent(self, *a, **k): pass
    def save_signal(self, *a, **k): pass


def copier():
    a = Agent(id=1, deployer="0xd", status="Live", risk=1, last_active_at=0, vault=VAULT, name="a",
              leaders=[LEADER], caps=CAPS)
    hl = HL()
    c = Copier(hl, type("C", (), {"agents": lambda s: [a]})(), DB(), type("F", (), {"broadcast": lambda s, e: None})(),
               0.01, False, Controls())
    c.sync_agents()
    return c, hl


def test_new_agent_stays_flat_until_a_leader_trades(monkeypatch):
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "adjust_targets", lambda t, ctl, bench: (t, []))
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    c, hl = copier()
    c.rebalance(1)                     # periodic sync: leader holds BTC and ETH, agent opens nothing
    assert hl.orders == []
    c._on_leader_fills({"data": {"user": LEADER, "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    c.rebalance(1, only="ETH")         # the leader just bought ETH: now the agent enters ETH
    assert [o[0] for o in hl.orders] == ["ETH"] and hl.orders[0][1] > 0


def test_a_stale_leader_trade_does_not_count_as_fresh(monkeypatch):
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "adjust_targets", lambda t, ctl, bench: (t, []))
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    c, hl = copier()
    c._on_leader_fills({"data": {"user": LEADER, "fills": [{"coin": "BTC", "side": "B", "time": 1}]}})
    sides, _ = c._fresh[(1, "BTC")]
    c._fresh[(1, "BTC")] = (sides, 0.0)   # e.g. the agent was paused when it happened, long ago
    c.rebalance(1, only="BTC")
    assert hl.orders == []


def _fresh_eth(monkeypatch, leader_entry):
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "adjust_targets", lambda t, ctl, bench: (t, []))
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    c, hl = copier()
    hl.leader = Book(account_value=100_000.0, positions={"BTC": 2.0, "ETH": 20.0}, entries={"ETH": leader_entry})
    c._on_leader_fills({"data": {"user": LEADER, "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    c.rebalance(1, only="ETH")
    return hl


def test_a_leader_adding_to_an_old_position_far_from_its_entry_is_not_joined(monkeypatch):
    assert _fresh_eth(monkeypatch, 2_600.0).orders == []          # ETH 3000 vs the leader's 2600 entry: +15%


def test_a_fresh_position_near_the_leaders_entry_is_joined(monkeypatch):
    hl = _fresh_eth(monkeypatch, 2_985.0)                          # 0.5% from the leader's entry
    assert [o[0] for o in hl.orders] == ["ETH"] and hl.orders[0][1] > 0


def test_join_window_widens_with_the_tier():
    from keeper.sizing import join_max_move_pct
    assert join_max_move_pct(Caps(2, 500, 300)) == 5.0
    assert join_max_move_pct(Caps(5, 1000, 600)) == 12.0
    assert join_max_move_pct(Caps(10, 2000, 1200)) == 20.0


def test_a_balanced_agent_joins_within_12_percent_of_the_entry(monkeypatch):
    hl = _fresh_eth(monkeypatch, 2_700.0)                          # ETH 3000 vs 2700: +11.1%, inside 12%
    assert [o[0] for o in hl.orders] == ["ETH"]
    assert _fresh_eth(monkeypatch, 2_650.0).orders == []          # +13.2%: outside


def _catch_up(monkeypatch, entries, on=True):
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "adjust_targets", lambda t, ctl, bench: (t, []))
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    c, hl = copier()
    c.catch_up = on
    hl.leader = Book(account_value=100_000.0, positions={"BTC": 2.0, "ETH": 20.0}, entries=entries)
    seen = []
    c.db.save_signal = lambda agent, coin, leader, outcome: seen.append((coin, outcome))
    c.rebalance(1)                     # periodic sync, no fresh trade
    return c, hl, seen


def test_a_flat_agent_catches_up_on_positions_near_the_traders_entry(monkeypatch):
    c, hl, seen = _catch_up(monkeypatch, {"BTC": 88_000.0, "ETH": 2_700.0})   # BTC +2.3% (inside 6%), ETH +11%
    assert [o[0] for o in hl.orders] == ["BTC"] and hl.orders[0][1] > 0
    assert seen == [("BTC", "catch_up")]
    why = c._entry_why[(1, "BTC")][0]
    assert why.startswith("Joined 0x2222…2222's BTC long (their entry 88,000), 2.3% from their entry")


def test_catch_up_can_be_switched_off(monkeypatch):
    _, hl, _ = _catch_up(monkeypatch, {"BTC": 90_000.0, "ETH": 3_000.0}, on=False)
    assert hl.orders == []


def test_catch_up_never_adds_to_a_held_position(monkeypatch):
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "adjust_targets", lambda t, ctl, bench: (t, []))
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    c, hl = copier()
    hl.leader = Book(account_value=100_000.0, positions={"BTC": 2.0}, entries={"BTC": 90_000.0})
    held = Book(account_value=1000.0, positions={"BTC": 0.0001}, entries={"BTC": 90_000.0})
    hl.book = lambda addr: hl.leader if addr == LEADER else held
    c.rebalance(1)
    assert hl.orders == []             # it already holds BTC: adds still need a fresh trade


class BenchControls(Controls):
    def __init__(self, since):
        self.since, self.benched, self.released = since, {"ETH": 1}, []
    def get(self, _): return {"paused": False, "slPct": 0, "tpPct": 0, "sizePct": 100, "coinMode": "all"}
    def bench(self, _): return dict(self.benched)
    def bench_since(self, *_): return self.since
    def release(self, _a, coins):
        self.released += coins
        for c in coins:
            self.benched.pop(c, None)


def _benched_eth_add(monkeypatch, minutes_ago):
    import time as _t
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    c, hl = copier()
    c.controls = BenchControls(int(_t.time() - minutes_ago * 60))
    hl.leader = Book(account_value=100_000.0, positions={"ETH": 20.0}, entries={"ETH": 2_950.0})
    c._on_leader_fills({"data": {"user": LEADER, "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    c.rebalance(1, only="ETH")
    return c, hl


def test_a_benched_coin_comes_back_when_the_trader_adds_again(monkeypatch):
    c, hl = _benched_eth_add(monkeypatch, 20)
    assert c.controls.released == ["ETH"] and [o[0] for o in hl.orders] == ["ETH"]


def test_a_benched_coin_stays_out_right_after_its_exit(monkeypatch):
    c, hl = _benched_eth_add(monkeypatch, 5)
    assert c.controls.released == [] and hl.orders == []

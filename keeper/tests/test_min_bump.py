"""Copies under Hyperliquid's $10 minimum are placed at $11 when the caps allow; every leader signal is
recorded with what it led to (copied, or why not)."""
import pytest

from keeper.chain import Agent
from keeper.copier import Copier
from keeper.sizing import MIN_BUMP_USD, Book, Caps, floor_small

from tests.test_fresh_entries import HL, LEADER, VAULT, Controls, DB

BAL = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)
MIDS = {"ETH": 3_000.0, "BTC": 90_000.0}


# ------------------------------------------------------------ floor_small (pure)

def test_a_copy_under_the_minimum_is_lifted_to_it():
    out, small = floor_small({}, {"ETH": 2.0 / 3000}, MIDS, BAL, equity=700.0)   # a $2 copy
    assert out["ETH"] == pytest.approx(MIN_BUMP_USD / 3000) and not small


def test_shorts_are_lifted_on_their_own_side():
    out, _ = floor_small({}, {"ETH": -2.0 / 3000}, MIDS, BAL, equity=700.0)
    assert out["ETH"] == pytest.approx(-MIN_BUMP_USD / 3000)


def test_copies_already_over_the_minimum_are_untouched():
    t = {"ETH": 50.0 / 3000}
    assert floor_small({}, t, MIDS, BAL, equity=700.0) == (t, set())


def test_not_lifted_when_the_per_coin_cap_is_under_the_minimum():
    # $20 Balanced agent: per-coin cap = 20 * 10% * 5 = $10 < $11
    out, small = floor_small({}, {"ETH": 2.0 / 3000}, MIDS, BAL, equity=20.0)
    assert out["ETH"] == pytest.approx(2.0 / 3000) and small == {"ETH"}


def test_not_lifted_past_the_gross_cap():
    caps = Caps(max_leverage=1, max_position_bps=10_000, daily_stop_bps=600)   # $15 gross room
    t = {"BTC": 10.0 / 90_000, "ETH": 2.0 / 3000}
    out, small = floor_small({}, t, MIDS, caps, equity=15.0)
    assert small == {"ETH"}


def test_a_held_position_is_never_cut_to_dust():
    held = {"ETH": 30.0 / 3000}                                   # holding $30
    out, _ = floor_small(held, {"ETH": 2.0 / 3000}, MIDS, BAL, equity=700.0)
    assert out["ETH"] == pytest.approx(MIN_BUMP_USD / 3000)       # trimmed to $11 at most, not to $2
    small_held = {"ETH": 10.5 / 3000}
    out, _ = floor_small(small_held, {"ETH": 2.0 / 3000}, MIDS, BAL, equity=700.0)
    assert out["ETH"] == small_held["ETH"]                        # already near the minimum: kept


def test_a_flip_to_a_small_target_is_lifted_on_the_new_side():
    out, _ = floor_small({"ETH": 20.0 / 3000}, {"ETH": -2.0 / 3000}, MIDS, BAL, equity=700.0)
    assert out["ETH"] == pytest.approx(-MIN_BUMP_USD / 3000)


# ------------------------------------------------------------ in the copier

class SigDB(DB):
    def __init__(self):
        self.signals = []
    def save_signal(self, agent_id, coin, leader, outcome, time_ms=None):
        self.signals.append((agent_id, coin, leader, outcome))


def copier(equity=700.0, leader=None, monkeypatch=None):
    import keeper.copier as cp
    monkeypatch.setattr(cp, "effective_caps", lambda caps, ctl: caps)
    monkeypatch.setattr(cp, "adjust_targets", lambda t, ctl, bench: (t, []))
    monkeypatch.setattr(cp, "agent_exit", lambda *a: None)
    a = Agent(id=1, deployer="0xd", status="Live", risk=1, last_active_at=0, vault=VAULT, name="a",
              leaders=[LEADER], caps=BAL)
    hl = HL()
    # a $10M trader holding $30k of ETH: 0.3% of its account, so a $700 agent's copy is about $2
    hl.leader = leader or Book(account_value=10_000_000.0, positions={"ETH": 10.0}, entries={})
    hl.book = lambda addr: hl.leader if addr == LEADER else Book(account_value=equity, positions={}, entries={})
    db = SigDB()
    c = Copier(hl, type("C", (), {"agents": lambda s: [a]})(), db, type("F", (), {"broadcast": lambda s, e: None})(),
               0.01, False, Controls())
    c.sync_agents()
    return c, hl, db


def _buy_eth(c):
    c._on_leader_fills({"data": {"user": LEADER, "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    c.rebalance(1, only="ETH")


def test_a_small_copy_is_now_placed_at_the_minimum(monkeypatch):
    c, hl, db = copier(monkeypatch=monkeypatch)
    _buy_eth(c)
    assert len(hl.orders) == 1 and hl.orders[0][0] == "ETH"
    assert hl.orders[0][1] * 3000 >= 10.0
    assert db.signals == [(1, "ETH", LEADER, "copied")]


def test_with_the_bump_off_the_small_copy_is_skipped_and_recorded(monkeypatch):
    c, hl, db = copier(monkeypatch=monkeypatch)
    c.min_bump = False
    _buy_eth(c)
    assert hl.orders == []
    assert db.signals[-1][3] == "small_change"


def test_an_agent_too_small_for_the_minimum_records_why(monkeypatch):
    c, hl, db = copier(equity=20.0, monkeypatch=monkeypatch)
    _buy_eth(c)
    assert hl.orders == [] and db.signals[-1][3] == "balance_too_small"


def test_a_late_join_is_recorded(monkeypatch):
    lead = Book(account_value=100_000.0, positions={"ETH": 20.0}, entries={"ETH": 2_600.0})
    c, hl, db = copier(leader=lead, monkeypatch=monkeypatch)
    _buy_eth(c)
    assert hl.orders == [] and db.signals[-1][3] == "late_join"


def test_an_expired_signal_is_recorded(monkeypatch):
    c, hl, db = copier(monkeypatch=monkeypatch)
    c._on_leader_fills({"data": {"user": LEADER, "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    sides, _ = c._fresh[(1, "ETH")]
    c._fresh[(1, "ETH")] = (sides, 0.0)
    c.rebalance(1, only="ETH")
    assert hl.orders == [] and db.signals[-1][3] == "expired"


def test_the_periodic_reconcile_records_nothing(monkeypatch):
    c, hl, db = copier(monkeypatch=monkeypatch)
    c.rebalance(1)
    assert db.signals == []


def test_rounding_under_the_minimum_steps_up_one_size_unit(monkeypatch):
    c, hl, db = copier(monkeypatch=monkeypatch)
    hl.meta = lambda: {"ETH": {"szDecimals": 2}, "BTC": {"szDecimals": 5}}   # 0.01 ETH steps = $30
    hl.mids = lambda: {"ETH": 3_000.0, "BTC": 90_000.0}
    _buy_eth(c)
    assert hl.orders and hl.orders[0][1] == pytest.approx(0.01)   # $11 rounds to 0.00 ETH: one step up, $30


def test_a_late_join_is_handed_to_the_lab_journal(monkeypatch):
    lead = Book(account_value=100_000.0, positions={"ETH": 20.0}, entries={"ETH": 2_600.0})
    c, hl, db = copier(leader=lead, monkeypatch=monkeypatch)
    seen = []
    c.on_skip = lambda *a: seen.append(a)
    _buy_eth(c)
    assert seen and seen[0][0] == "live" and seen[0][2] == "ETH" and seen[0][3] is True and seen[0][5] == "late_join"
    assert seen[0][6]["entry_dist_pct"] == pytest.approx(15.38, abs=0.01)

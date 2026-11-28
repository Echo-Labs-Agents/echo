import pytest
from types import SimpleNamespace

from keeper.db import DB
from keeper.jobs import Jobs
from keeper.modes import Modes, mode_message, withdraw_message
from keeper.sizing import own_fee, withdraw_plan


def test_own_fee_is_20_percent_split_evenly():
    assert own_fee(100) == (20.0, 10.0, 10.0)
    assert own_fee(33.33) == (6.66, 3.33, 3.33)
    assert own_fee(-5) == (0.0, 0.0, 0.0)


def test_withdraw_plan_charges_fee_on_profit_then_pays_free_balance():
    # deposited 100 (hwm), now worth 150, all free: fee 10, pays 140, new basis 0
    p = withdraw_plan(150, 100, 150, None)
    assert (p["fee"], p["buyback"], p["dev"], p["amount"]) == (10.0, 5.0, 5.0, 140.0)
    assert p["new_hwm"] == 0
    # partial withdrawal: fee still settled, basis = what's left
    p = withdraw_plan(150, 100, 150, 50)
    assert p["amount"] == 50 and p["fee"] == 10 and p["new_hwm"] == 90
    # at a loss: no fee
    p = withdraw_plan(80, 100, 80, None)
    assert p["fee"] == 0 and p["amount"] == 80
    # funds tied up in positions: only the free part
    p = withdraw_plan(150, 100, 30, None)
    assert p["amount"] == 20.0
    # no basis recorded: nothing counts as profit
    assert withdraw_plan(40, None, 40, None)["fee"] == 0


def test_mode_rules(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    m = Modes(db)
    assert m.get(1) == "pool"
    m.set_once(1, "own", 1)
    assert m.get(1) == "own" and m.own_ids() == {1}
    with pytest.raises(ValueError, match="can't change"):
        m.set_once(1, "pool", 2)
    # an agent that already had a pool share can't become own-funds
    db.x("INSERT INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (1, 2, '100', '0x')")
    with pytest.raises(ValueError, match="pool funding"):
        m.set_once(2, "own", 3)
    m.set_once(2, "pool", 3)
    with pytest.raises(ValueError):
        m.set_once(3, "both", 4)


def test_messages_are_stable():
    assert mode_message(3, "own", 9) == "Echo Labs: fund agent #3 with my own funds\n\nTime: 9"
    assert withdraw_message(3, "all", 9) == "Echo Labs: withdraw all available USDC from agent #3 to my Hyperliquid account\n\nTime: 9"
    assert withdraw_message(3, "25.00", 9).startswith("Echo Labs: withdraw 25.00 USDC from agent #3")


def test_own_agents_activity_is_never_recorded(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    m = Modes(db)
    m.set_once(2, "own", 1)
    db.note_fill(1, 1000)
    db.note_fill(2, 1000)
    sent = []
    chain = SimpleNamespace(record_activity=lambda items: sent.append(items))
    j = Jobs(SimpleNamespace(), None, chain, db, None, None, modes=m)
    j.flush_activity()
    assert sent == [[(1, 1000)]]


class FakeHL:
    url = ""
    def __init__(self): self.spot = {"HYPE": 10.0, "USDC": 0.0}
    def spot_balance(self, addr, coin): return self.spot[coin]


class FakeEx:
    def __init__(self, hl): self.hl, self.sent = hl, []
    def market_open(self, *a): self.hl.spot["USDC"] += 300.0; return {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}
    def usd_class_transfer(self, *a): return {"status": "ok"}
    def usd_transfer(self, usd, to): self.sent.append((to, usd)); return {"status": "ok"}


def test_funder_carries_own_agents_share_to_next_payout(tmp_path, monkeypatch):
    from keeper import funding
    monkeypatch.setattr(funding.time, "sleep", lambda s: None)
    db = DB(str(tmp_path / "t.db"))
    m = Modes(db)
    m.set_once(2, "own", 1)
    f = funding.Funder.__new__(funding.Funder)
    f.hl, f.db, f.feed, f.controls, f.modes = FakeHL(), db, SimpleNamespace(broadcast=lambda e: None), None, m
    f.address, f.slippage, f.dry_run, f.evm = "0xfund", 0.01, False, None
    f.ex = FakeEx(f.hl)
    for aid in (1, 2, 3):
        db.x("INSERT INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (1, ?, ?, '0x')", (aid, str(10**18)))
    f.run({1: "0xa1", 2: "0xa2", 3: "0xa3"})
    # $300 for 3 equal shares: agents 1 and 3 get $100 each, agent 2's $100 is held for next time
    assert sorted(f.ex.sent) == [("0xa1", 100.0), ("0xa3", 100.0)]
    assert round(m.carry(), 2) == 100.0
    # next day: only agent 1 is due; it gets today's $300 + the $100 carried
    f.hl.spot = {"HYPE": 10.0, "USDC": 0.0}
    f.ex.sent.clear()
    db.x("INSERT INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (2, 1, ?, '0x')", (str(10**18),))
    f.run({1: "0xa1"})
    assert f.ex.sent == [("0xa1", 400.0)] and m.carry() == 0

"""Deployer close buttons: close picked positions now and keep those coins out until leaders leave them."""

import pytest

from keeper.chain import Agent
from keeper.controls import close_message, validate_close
from keeper.copier import Copier
from keeper.sizing import Book, Caps

VAULT = "0x" + "a" * 40


class HL:
    def __init__(self, positions, ok=True, key=True):
        self.positions, self.ok, self.key, self.closed = positions, ok, key, []

    def has_key(self, v):
        return self.key

    def book(self, v):
        return Book(account_value=1000.0, positions=dict(self.positions))

    def close(self, v, coin, slip):
        self.closed.append(coin)
        return {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}} if self.ok else {"status": "err"}


class Controls:
    def __init__(self):
        self.bench = {}

    def bench_coin(self, aid, coin, side):
        self.bench[(aid, coin)] = side


def make(positions, **kw):
    c = Copier.__new__(Copier)
    c.hl, c.controls, c.dry_run, c.slippage = HL(positions, **kw), Controls(), False, 0.01
    c.events = []
    c._event = lambda a, kind, **f: c.events.append((kind, f))
    a = Agent(id=1, deployer="0xd", status="Live", risk=1, last_active_at=0, vault=VAULT, name="mew",
              leaders=[], caps=Caps(5, 1000, 600))
    return c, a


def test_close_one_benches_it_on_its_side():
    c, a = make({"ETH": -0.02, "HYPE": -0.5, "BTC": 0.001})
    out = c.close_positions(a, {"HYPE"})
    assert out == [{"coin": "HYPE", "side": "SHORT", "ok": True}]
    assert c.hl.closed == ["HYPE"] and c.controls.bench == {(1, "HYPE"): -1}
    assert c.events == [("exit", {"coin": "HYPE", "reason": "closed by deployer"})]


def test_close_all():
    c, a = make({"ETH": -0.02, "BTC": 0.001})
    out = c.close_positions(a, None)
    assert sorted(o["coin"] for o in out) == ["BTC", "ETH"]
    assert c.controls.bench == {(1, "ETH"): -1, (1, "BTC"): 1}


def test_failed_close_stays_benched_and_reports():
    c, a = make({"ETH": -0.02}, ok=False)
    out = c.close_positions(a, {"ETH"})
    assert out[0]["ok"] is False and (1, "ETH") in c.controls.bench and c.events == []


def test_no_key_refuses():
    c, a = make({"ETH": 1.0}, key=False)
    with pytest.raises(ValueError):
        c.close_positions(a, None)


def test_validate_close_and_message():
    assert validate_close({"all": True}) == {"all": True, "coins": []}
    assert validate_close({"coins": ["ETH", "ETH", "xyz:TSLA"]}) == {"all": False, "coins": ["ETH", "xyz:TSLA"]}
    for bad in ({}, {"coins": []}, {"coins": ["E TH"]}, {"all": "yes"}, []):
        with pytest.raises(ValueError):
            validate_close(bad)
    assert close_message(1, '{"all":true}', 5) == 'Echo Labs: close positions for agent #1\n\n{"all":true}\n\nTime: 5'

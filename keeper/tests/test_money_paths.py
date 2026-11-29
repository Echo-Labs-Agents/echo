"""Second review pass: money paths that could charge users twice, count deposits as profit, or strand funds."""
import threading
from types import SimpleNamespace

import pytest

from keeper import cli, funding
from keeper.db import DB
from keeper.modes import Modes
from keeper.payments import safe_host
from keeper.sizing import Book
from keeper.withdraw import SettledReports, Withdrawer

OK = {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}
A = "0x" + "a" * 40


# ------------------------------------------------------------ keeper: /admin/settled

def test_settled_report_keeps_payouts_that_landed_meanwhile_and_applies_once(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    db.set_agent(1, hwm_usd=1000.0)
    r = SettledReports(db, None)
    db.add_hwm(1, 50.0)  # a pool payout lands after the Mac read the mark (1000)
    body = {"agent_id": 1, "hwm_from": 1000.0, "hwm_usd": 1060.0, "withdrawn_usd": 60, "key": "settle-7-1"}
    assert r.apply(body)["hwm_usd"] == 1110.0  # 1060 + the 50 payout, not overwritten to 1060
    assert r.apply(body)["duplicate"] and db.agent(1)["hwm_usd"] == 1110.0  # retried report: applied once


# ------------------------------------------------------------ keeper: own-funds fee vs withdrawal

class HL:
    url = ""
    def __init__(self, equity, free): self.equity, self.free = equity, free
    def book(self, _): return Book(account_value=self.equity, positions={}, entries={})
    def withdrawable(self, _): return self.free


class Ex:
    def __init__(self, hl): self.hl, self.sent = hl, []
    def usd_transfer(self, usd, to):
        self.sent.append((to, usd)); self.hl.equity -= usd; self.hl.free -= usd
        return {"status": "ok"}


def withdrawer(db, hl, refresh=None):
    w = Withdrawer(hl, db, SimpleNamespace(broadcast=lambda e: None), None, Modes(db), {A: "k"}, "0xbuy", "0xdev", False)
    ex = Ex(hl)
    w._ex = lambda _a: ex
    w.refresh = refresh
    return w, ex


def agent():
    return SimpleNamespace(id=1, vault=A, deployer="0xd", name="a")


def test_fee_settlement_and_withdrawal_charge_the_same_profit_once(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    db.set_agent(1, hwm_usd=100.0)
    w, ex = withdrawer(db, HL(200.0, 200.0))
    assert w.settle_fee(agent(), 25)["fee"] == 20.0          # 20% of $100 profit
    assert db.agent(1)["hwm_usd"] == 180.0
    plan = w.withdraw(agent(), 50, 1)                        # right after: no profit left to charge
    assert plan["fee"] == 0 and plan["amount"] == 50
    assert sum(u for to, u in ex.sent if to in ("0xbuy", "0xdev")) == 20.0


def test_withdrawal_counts_a_fresh_top_up_before_charging(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    db.set_agent(1, hwm_usd=100.0)
    hl = HL(1100.0, 1100.0)  # deployer just sent $1000; the 2-minute watcher hasn't seen it yet
    w, _ = withdrawer(db, hl, refresh=lambda aid, acct: db.add_hwm(aid, 1000.0))
    assert w.withdraw(agent(), 500, 1)["fee"] == 0


def test_signed_withdrawal_cannot_be_paid_twice(tmp_path):
    db = DB(str(tmp_path / "k.db"))
    db.set_agent(1, hwm_usd=200.0)
    w, ex = withdrawer(db, HL(200.0, 200.0))
    w.withdraw(agent(), 50, 1000)
    with pytest.raises(ValueError):
        w.withdraw(agent(), 50, 1000)
    assert [u for to, u in ex.sent if to == "0xd"] == [50]


# ------------------------------------------------------------ keeper: daily pool funding

class FHL:
    url = ""
    def __init__(self): self.spot = {"HYPE": 10.0, "USDC": 0.0}
    def spot_balance(self, addr, coin): return self.spot[coin]


class FEx:
    def __init__(self, hl): self.hl, self.sent, self.sells, self.fail = hl, [], 0, set()
    def market_open(self, *a): self.sells += 1; self.hl.spot["USDC"] += 300.0; self.hl.spot["HYPE"] = 0; return OK
    def usd_class_transfer(self, *a): return {"status": "ok"}
    def usd_transfer(self, usd, to):
        if to in self.fail:
            return {"status": "err"}
        self.sent.append((to, usd)); return {"status": "ok"}


def funder(tmp_path, monkeypatch):
    monkeypatch.setattr(funding.time, "sleep", lambda s: None)
    db = DB(str(tmp_path / "f.db"))
    f = funding.Funder.__new__(funding.Funder)
    f.hl, f.db, f.feed, f.controls, f.modes = FHL(), db, SimpleNamespace(broadcast=lambda e: None), None, Modes(db)
    f.address, f.slippage, f.dry_run, f.evm = "0xfund", 0.01, False, None
    f.ex = FEx(f.hl)
    for aid in (1, 2, 3):
        db.x("INSERT INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (1, ?, ?, '0x')", (aid, str(10**18)))
    return f, db


def test_failed_send_is_retried_without_selling_again_or_stalling(tmp_path, monkeypatch):
    f, db = funder(tmp_path, monkeypatch)
    f.ex.fail = {"0xa2"}
    f.run({1: "0xa1", 2: "0xa2", 3: "0xa3"})
    assert sorted(f.ex.sent) == [("0xa1", 100.0), ("0xa3", 100.0)]
    f.ex.fail = set()
    f.run({1: "0xa1", 2: "0xa2", 3: "0xa3"})
    assert ("0xa2", 100.0) in f.ex.sent and f.ex.sells == 1
    assert db.agent(2)["hwm_usd"] == 100.0


def test_retired_agents_share_goes_to_the_carry_not_its_account(tmp_path, monkeypatch):
    f, db = funder(tmp_path, monkeypatch)
    f.run({1: "0xa1", 2: "0xa2", 3: "0xa3"}, retired={2})
    assert sorted(f.ex.sent) == [("0xa1", 100.0), ("0xa3", 100.0)]
    assert round(f.modes.carry(), 2) == 100.0  # paid to pool agents with the next payout


def test_skipped_share_is_carried_instead_of_stranded(tmp_path, monkeypatch):
    f, db = funder(tmp_path, monkeypatch)
    f.run({1: "0xa1", 3: "0xa3"})  # agent 2 has no account yet
    assert sorted(f.ex.sent) == [("0xa1", 100.0), ("0xa3", 100.0)]
    assert round(f.modes.carry(), 2) == 100.0  # before: left in the funding wallet, never paid to anyone


# ------------------------------------------------------------ Mac: settle-auto withdrawals

class MacHL:
    url = ""
    equity = 1100.0
    def __init__(self, *a, **k): pass
    def book(self, _): return Book(account_value=MacHL.equity, positions={}, entries={})
    def withdrawable(self, _): return MacHL.equity


def test_lost_report_is_retried_and_the_profit_is_not_withdrawn_twice(tmp_path, monkeypatch):
    db = DB(str(tmp_path / "mac.db"))
    keeper = {"hwm": 1000.0, "down": True, "posts": []}
    sent = []

    def service(path, body=None):
        if path == "/agents":
            return [{"id": 1, "hwm_usd": keeper["hwm"], "mode": "pool"}]
        if path == "/admin/settled":
            if keeper["down"]:
                raise OSError("keeper restarting")
            keeper["posts"].append(body)
            keeper["hwm"] += body["hwm_usd"] - body["hwm_from"]
        return {"ok": True}

    class MacEx:
        def __init__(self, *a, **k): pass
        def usd_transfer(self, usd, to): sent.append(usd); MacHL.equity -= usd; return {"status": "ok"}

    monkeypatch.setattr(cli, "_service", service)
    monkeypatch.setattr(cli, "HL", MacHL)
    monkeypatch.setattr(cli, "Exchange", MacEx)
    monkeypatch.setattr(cli, "load_keystore", lambda: {"1": {"account": A, "account_key": "0x" + "1" * 64}})
    monkeypatch.setattr(cli.Account, "from_key", staticmethod(lambda k: None))
    cfg = SimpleNamespace(hl_testnet=True, min_profit_usd=25)

    ids, total = cli._withdraw_profits(cfg, db, "0xop", True)
    assert total == 60.0 and sent == [60.0] and len(ids) == 1   # recorded even though the report failed
    cli._withdraw_profits(cfg, db, "0xop", True)                 # keeper still down: agent skipped
    assert sent == [60.0]
    keeper["down"] = False
    cli._withdraw_profits(cfg, db, "0xop", True)                 # report goes through; mark now 1040
    assert keeper["hwm"] == 1040.0 and len(keeper["posts"]) == 1


# ------------------------------------------------------------ SSRF guard

def test_safe_host_refuses_non_public_ranges(monkeypatch):
    import socket
    for ip in ("100.64.1.1", "10.0.0.1", "169.254.169.254", "127.0.0.1"):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, ip=ip, **k: [(0, 0, 0, "", (ip, 443))])
        assert not safe_host("x.example")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("8.8.8.8", 443))])
    assert safe_host("x.example")

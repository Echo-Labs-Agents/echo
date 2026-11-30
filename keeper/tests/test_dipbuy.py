from types import SimpleNamespace

import pytest

from keeper import controls as ctl
from keeper import dipbuy as dp
from keeper import funding
from keeper.db import DB
from keeper.modes import Modes

T = 1_800_000_000
ACCT = "0x" + "a" * 40


# ------------------------------------------------------------ pure rules

def test_dip_and_fresh_dip_rules():
    assert dp.is_dip(90, 100, 10) and not dp.is_dip(91, 100, 10)
    last = {"bought": T, "px": 90.0}
    assert not dp.can_buy_again(T + 3600, last, 100, 99, 10)        # bounced, but within 24h
    assert not dp.can_buy_again(T + 30 * 3600, last, 100, 92, 10)   # 30h later but still sliding: one dip
    assert dp.can_buy_again(T + 30 * 3600, last, 100, 95.5, 10)     # bounced to within half-trigger: fresh dip
    assert dp.can_buy_again(T, None, 100, 0, 10)
    assert dp.trigger_for({"trigger": 10}, "KNTQ") == 15 and dp.trigger_for({"trigger": 8}, "HYPE") == 8


def test_tranche_sizes():
    assert dp.tranche(5, 5, 1) == 0                              # below the minimum order
    assert dp.tranche(300, 300, 2) == 50                         # a third of this asset's half
    assert dp.tranche(30, 30, 2) == 11                           # at least the minimum
    assert dp.tranche(300, 20, 1) == 20                          # never more than is really there


def test_target_lots_and_summary():
    lots = [{"asset": "HYPE", "qty": 1, "px": 40, "usd": 40, "sold": 0},
            {"asset": "HYPE", "qty": 1, "px": 30, "usd": 30, "sold": 0},
            {"asset": "KNTQ", "qty": 100, "px": .3, "usd": 30, "sold": T, "sold_usd": 39}]
    assert [l["px"] for l in dp.lots_to_sell(lots, 40, 30)] == [30]
    s = dp.bag_summary(lots, {"HYPE": 40})
    assert s["HYPE"]["qty"] == 2 and s["HYPE"]["value"] == 80 and s["HYPE"]["pnl"] == 10
    assert s["KNTQ"]["realized"] == 9 and s["KNTQ"]["lots"] == 0


def test_controls_validate_dip():
    assert ctl.validate({}, 3)["dip"]["on"] is False
    d = ctl.validate({"dip": {"on": True, "pct": 20, "assets": ["kntq"], "mode": "hold"}}, 3)["dip"]
    assert d == {"on": True, "pct": 20, "assets": ["KNTQ"], "trigger": 10, "triggerKntq": 15, "mode": "hold", "target": 30}
    for bad in ({"on": True, "pct": 80}, {"on": True, "assets": []}, {"mode": "yolo"}, {"target": 1}):
        with pytest.raises(ValueError):
            ctl.validate({"dip": bad}, 3)


# ------------------------------------------------------------ the buyer against a fake exchange

class Spot:
    """A tiny spot market: market_open fills at the mid, moving the account's balances."""
    MIDS = {"@1": 40.0, "@2": 1.0, "@3": 0.30, "@4": 0.30}       # HYPE/USDC, USDH/USDC, KNTQ/USDH (empty), KNTQ/USDC
    META = {"tokens": [{"index": 0, "name": "USDC", "tokenId": "0xu", "szDecimals": 2},
                       {"index": 1, "name": "HYPE", "szDecimals": 2},
                       {"index": 2, "name": "USDH", "szDecimals": 2},
                       {"index": 3, "name": "KNTQ", "szDecimals": 0}],
            "universe": [{"name": "@1", "tokens": [1, 0]}, {"name": "@2", "tokens": [2, 0]}, {"name": "@3", "tokens": [3, 2]},
                         {"name": "@4", "tokens": [3, 0]}]}
    PAIRS = {"HYPE/USDC": "@1", "USDH/USDC": "@2", "KNTQ/USDH": "@3", "KNTQ/USDC": "@4"}

    def __init__(self, usdc=0.0, high=50.0):
        self.bal = {"USDC": usdc, "HYPE": 0.0, "USDH": 0.0, "KNTQ": 0.0}
        self.orders, self.high = [], high
        self.info = SimpleNamespace(spot_meta=lambda: self.META, all_mids=lambda: {k: str(v) for k, v in self.MIDS.items()},
                                    candles_snapshot=lambda name, *a: [{"t": 0, "h": str(self.high if name == "HYPE/USDC" else 0.4)}])

    def has_key(self, _): return True
    def spot_balance(self, _a, coin): return self.bal[coin]
    def exchange_for(self, _a): return self

    def market_open(self, pair, is_buy, size, _px, _slip):
        base, quote = pair.split("/")
        cost = size * self.MIDS[self.PAIRS[pair]]
        if is_buy:
            if cost > self.bal[quote] + 1e-9:
                return {"status": "err", "response": "insufficient"}
            self.bal[quote] -= cost; self.bal[base] += size
        else:
            self.bal[base] -= size; self.bal[quote] += cost
        self.orders.append((pair, is_buy, size))
        return {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}


def setup(tmp_path, dip, usdc=60.0, bucket=60.0, high=50.0):
    db = DB(str(tmp_path / "d.db"))
    hl = Spot(usdc, high)
    a = SimpleNamespace(id=1, name="mew", status="Live", vault=ACCT)
    copier = SimpleNamespace(agents={1: a}, controls=SimpleNamespace(get=lambda _i: {"paused": False, "dip": dip}))
    db.dip_credit(1, bucket, received=True)
    b = dp.DipBuyer(hl, db, copier, now=lambda: T, sleep=lambda s: None)
    return b, hl, db


DIP = {"on": True, "pct": 10, "assets": ["HYPE"], "trigger": 10, "mode": "target", "target": 30}


def test_buys_hype_on_a_dip_and_debits_the_bucket(tmp_path):
    b, hl, db = setup(tmp_path, DIP)                             # mid 40 vs 7d high 50: a 20% dip
    b.run()
    assert hl.bal["HYPE"] > 0 and hl.orders[0][0] == "HYPE/USDC"
    spent = 60.0 - hl.bal["USDC"]
    assert 19 < spent <= 20 and abs(db.dip_bucket(1)["usd"] - (60 - spent)) < 1e-6
    b.run()                                                      # same dip, same hour: waits for a fresh one
    assert len(hl.orders) == 1


def test_no_dip_no_buy(tmp_path):
    b, hl, _ = setup(tmp_path, DIP, high=42.0)                   # only ~5% under the high
    b.run()
    assert hl.orders == []


def test_kntq_is_bought_with_usdc_directly(tmp_path):
    b, hl, db = setup(tmp_path, {**DIP, "assets": ["KNTQ"]})     # mid 0.30 vs high 0.40
    b.run()
    assert [o[0] for o in hl.orders] == ["KNTQ/USDC"] and hl.bal["KNTQ"] > 0 and hl.bal["USDH"] == 0
    lot = db.q("SELECT * FROM dip_lots")[0]
    assert lot["asset"] == "KNTQ" and abs(lot["px"] - 0.30) < 1e-9


def test_target_mode_sells_a_lot_up_30pct_and_refills_the_bucket(tmp_path):
    b, hl, db = setup(tmp_path, DIP)
    b.run()
    before = db.dip_bucket(1)["usd"]
    Spot.MIDS["@1"] = 53.0                                       # +32.5% on the 40 buy
    try:
        b.run()
    finally:
        Spot.MIDS["@1"] = 40.0
    lot = db.q("SELECT * FROM dip_lots")[0]
    assert lot["sold"] and hl.bal["HYPE"] < 1e-9 and db.dip_bucket(1)["usd"] > before + 20


def test_hold_mode_never_sells(tmp_path):
    b, hl, db = setup(tmp_path, {**DIP, "mode": "hold"})
    b.run()
    Spot.MIDS["@1"] = 80.0
    try:
        b.run()
    finally:
        Spot.MIDS["@1"] = 40.0
    assert not db.q("SELECT * FROM dip_lots")[0]["sold"] and hl.bal["HYPE"] > 0


def test_never_spends_trading_money_or_more_than_the_bucket(tmp_path):
    b, hl, db = setup(tmp_path, DIP, usdc=500.0, bucket=12.0)    # spot USDC that isn't the bucket's
    b.run()
    assert 500 - hl.bal["USDC"] <= 12.0


def test_paused_or_off_does_nothing(tmp_path):
    b, hl, _ = setup(tmp_path, {**DIP, "on": False})
    b.run()
    b.copier.controls = SimpleNamespace(get=lambda _i: {"paused": True, "dip": DIP})
    b.run()
    assert hl.orders == []


# ------------------------------------------------------------ the pool payout split

class FHL:
    url = ""
    def __init__(self): self.spot = {"HYPE": 10.0, "USDC": 0.0}
    def spot_balance(self, addr, coin): return self.spot[coin]
    def abstraction(self, _a): return "disabled"
    info = SimpleNamespace(spot_meta=lambda: {"tokens": [{"name": "USDC", "tokenId": "0xu"}]})


class FEx:
    def __init__(self, hl): self.hl, self.perp, self.spot_sent, self.class_moves, self.fail_spot = hl, [], [], [], False
    def market_open(self, *a): self.hl.spot["USDC"] += 300.0; self.hl.spot["HYPE"] = 0; return {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}
    def usd_class_transfer(self, usd, to_perp):
        self.class_moves.append((usd, to_perp)); self.hl.spot["USDC"] += -usd if to_perp else usd; return {"status": "ok"}
    def usd_transfer(self, usd, to): self.perp.append((to, usd)); return {"status": "ok"}
    def spot_transfer(self, usd, to, token):
        if self.fail_spot:
            return {"status": "err"}
        self.hl.spot["USDC"] -= usd; self.spot_sent.append((to, usd, token)); return {"status": "ok"}


def funder(tmp_path, monkeypatch, dip_pct):
    monkeypatch.setattr(funding.time, "sleep", lambda s: None)
    db = DB(str(tmp_path / "f.db"))
    f = funding.Funder.__new__(funding.Funder)
    settings = {1: {"dip": {"on": True, "pct": dip_pct}}, 2: {"dip": {"on": False}}}
    controls = SimpleNamespace(get=lambda i: settings.get(i, {}), flow=lambda *a: None)
    f.hl, f.db, f.feed, f.controls, f.modes = FHL(), db, SimpleNamespace(broadcast=lambda e: None), controls, Modes(db)
    f.address, f.slippage, f.dry_run, f.evm = "0xfund", 0.01, False, None
    f.ex = FEx(f.hl)
    for aid in (1, 2):
        db.x("INSERT INTO funding_plan(epoch, agent_id, amount_wei, tx) VALUES (1, ?, ?, '0x')", (aid, str(10**18)))
    return f, db


def test_payout_split_dip_part_to_spot_not_counted_as_trading(tmp_path, monkeypatch):
    f, db = funder(tmp_path, monkeypatch, 20)
    f.run({1: "0xa1", 2: "0xa2"})
    assert f.ex.spot_sent == [("0xa1", 30.0, "USDC:0xu")]        # 20% of agent 1's $150
    assert sorted(f.ex.perp) == [("0xa1", 120.0), ("0xa2", 150.0)]
    assert db.agent(1)["hwm_usd"] == 120.0 and db.agent(2)["hwm_usd"] == 150.0
    assert db.dip_bucket(1)["usd"] == 30.0 and db.dip_bucket(2)["usd"] == 0.0


def test_failed_spot_send_is_retried_once_without_double_moving(tmp_path, monkeypatch):
    f, db = funder(tmp_path, monkeypatch, 20)
    f.ex.fail_spot = True
    f.run({1: "0xa1", 2: "0xa2"})
    assert ("0xa1", 120.0) not in f.ex.perp and db.dip_bucket(1)["usd"] == 0
    f.ex.fail_spot = False
    f._send_sold({1: "0xa1", 2: "0xa2"}, set())
    f._send_sold({1: "0xa1", 2: "0xa2"}, set())
    assert f.ex.spot_sent == [("0xa1", 30.0, "USDC:0xu")] and f.ex.perp.count(("0xa1", 120.0)) == 1
    to_spot = [u for u, to_perp in f.ex.class_moves if not to_perp]
    assert sum(to_spot) == 30.0                                   # moved to spot once, reused on the retry


def test_unified_account_gets_no_dip_split(tmp_path, monkeypatch):
    f, db = funder(tmp_path, monkeypatch, 20)
    f.hl.abstraction = lambda _a: "unifiedAccount"
    f.run({1: "0xa1", 2: "0xa2"})
    assert f.ex.spot_sent == [] and ("0xa1", 150.0) in f.ex.perp


def test_spot_fills_are_not_copied_trades(tmp_path):
    from keeper.copier import Copier
    pushed = []
    db = SimpleNamespace(note_fill=lambda *a: pushed.append("activity"), push_feed=lambda e: pushed.append(e["coin"]),
                         slipping=set, standins=dict)
    c = Copier(SimpleNamespace(), SimpleNamespace(), db, SimpleNamespace(broadcast=lambda e: None), 0.01, False, controls=object())
    c.by_vault = {ACCT: 1}
    fill = {"px": "40", "sz": "1", "time": 1, "side": "B", "dir": "Buy"}
    c._on_vault_fills({"data": {"user": ACCT, "fills": [{**fill, "coin": "@107"}, {**fill, "coin": "BTC", "dir": "Open Long"}]}})
    assert pushed == ["activity", "BTC"]


# ------------------------------------------------------------ the holder's sell / claim

def test_validate_sell_and_split():
    assert dp.validate_sell({"assets": ["hype", "x"], "claim": True}) == {"assets": ["HYPE"], "claim": True}
    assert dp.validate_sell({"assets": [], "claim": True})["claim"]
    with pytest.raises(ValueError):
        dp.validate_sell({"assets": [], "claim": False})
    assert dp.split_proceeds([{"qty": 1}, {"qty": 3}], 40) == [10, 30]


def test_sell_now_to_bucket_sells_all_lots_in_one_order(tmp_path):
    b, hl, db = setup(tmp_path, DIP, usdc=200.0, bucket=200.0)
    b.run()
    b.buy(b.copier.agents[1], b._meta(), "HYPE", 30.0, b.prices(b._meta()))   # a second lot from a later dip
    assert len(db.q("SELECT * FROM dip_lots WHERE sold=0")) == 2
    orders = len(hl.orders)
    out = b.sell_now(b.copier.agents[1], ["HYPE"], False, "0xholder")
    assert len(hl.orders) == orders + 1 and hl.bal["HYPE"] < 1e-9   # one order for both lots
    assert not db.q("SELECT * FROM dip_lots WHERE sold=0") and out["claimed"] == 0
    assert abs(db.dip_bucket(1)["usd"] - hl.bal["USDC"]) < 0.01      # everything back in the bucket


def test_sell_and_claim_sets_the_cash_aside_and_settles(tmp_path):
    b, hl, db = setup(tmp_path, DIP, usdc=60.0, bucket=60.0)
    b.run()
    out = b.sell_now(b.copier.agents[1], ["HYPE"], True, "0xHolder")
    assert out["claimed"] > 59 and db.dip_bucket(1)["usd"] == 0
    [c] = b.claims()
    assert c["recipient"] == "0xholder" and c["usd"] == out["claimed"]
    b.run()                                                          # claimed cash is never spent on a dip
    assert db.dip_bucket(1)["usd"] == 0
    assert b.settle_claim(c["id"], paid=False, note="short")["status"] == "failed"
    assert db.dip_bucket(1)["usd"] == out["claimed"]                 # a failed payout goes back to the bucket
    assert b.settle_claim(c["id"], paid=True)["duplicate"]


def test_tiny_bag_is_not_sold_below_the_minimum(tmp_path):
    b, hl, db = setup(tmp_path, DIP, usdc=60.0, bucket=60.0)
    b.run()
    Spot.MIDS["@1"] = 10.0                                           # the lot is now worth ~$5
    try:
        out = b.sell_now(b.copier.agents[1], ["HYPE"], False, "0xh")
    finally:
        Spot.MIDS["@1"] = 40.0
    assert "HYPE" in out["skipped"] and db.q("SELECT * FROM dip_lots WHERE sold=0")


def test_mac_pays_claims_once_and_reports(tmp_path, monkeypatch):
    from keeper import cli
    db = DB(str(tmp_path / "cli.db"))
    reports, sent = [], []
    claims = [{"id": 7, "agent_id": 1, "usd": 25.0, "recipient": "0xholder", "account": ACCT}]
    def svc(path, body=None):
        if body and body.get("id") is not None:
            reports.append(body); return {"ok": True}
        return claims
    class FakeHL:
        url = ""
        info = SimpleNamespace(spot_meta=lambda: {"tokens": [{"name": "USDC", "tokenId": "0xu"}]})
        def __init__(self, *a, **k): pass
        def spot_balance(self, a, c): return 30.0
    class FakeEx:
        def __init__(self, *a, **k): pass
        def spot_transfer(self, usd, to, token): sent.append((usd, to, token)); return {"status": "ok"}
    monkeypatch.setattr(cli, "_service", svc)
    monkeypatch.setattr(cli, "HL", FakeHL)
    monkeypatch.setattr(cli, "Exchange", FakeEx)
    monkeypatch.setattr(cli, "Account", SimpleNamespace(from_key=lambda k: k))
    monkeypatch.setattr(cli, "load_keystore", lambda: {"1": {"account": ACCT, "account_key": "k"}})
    cli._pay_dip_claims(SimpleNamespace(hl_testnet=False), db, False)
    assert sent == [] and reports == []                              # dry run moves nothing
    cli._pay_dip_claims(SimpleNamespace(hl_testnet=False), db, True)
    cli._pay_dip_claims(SimpleNamespace(hl_testnet=False), db, True)  # keeper still lists it: not paid twice
    assert sent == [(25.0, "0xholder", "USDC:0xu")] and reports[0] == {"id": 7, "paid": True, "note": "paid"}

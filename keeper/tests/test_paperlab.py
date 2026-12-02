"""Paper-trading lab: simulated agents follow the real copy rules at live prices, and can never trade."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from keeper.db import DB
from keeper.paperlab import FEE, START_USD, PaperLab, slip
from keeper.sizing import Book

L = "0x" + "1" * 40


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 1, 12, 0, 30, tzinfo=timezone.utc).timestamp()
    def __call__(self):
        return self.t


class HL:
    """Read-only on purpose: no market() / close(). Any attempt to trade would raise."""
    def __init__(self):
        self.px = {"ETH": 3000.0, "BTC": 90000.0}
        self.rates = {"ETH": 0.0001, "BTC": 0.0}
        self.info = SimpleNamespace(meta_and_asset_ctxs=lambda: (
            {"universe": [{"name": c} for c in self.rates]}, [{"funding": str(r)} for r in self.rates.values()]))
    def mids(self): return dict(self.px)
    def coin_max_leverage(self): return {"ETH": 25, "BTC": 40}


EXP = {"id": "t", "title": "T", "question": "Q?", "setting": "take profit",
       "variants": [{"name": "TP +5%", "tier": "Balanced", "tp": 5.0}, {"name": "No TP", "tier": "Balanced", "tp": None}]}


@pytest.fixture
def lab(tmp_path):
    clock, hl = Clock(), HL()
    books = {L: Book(account_value=100_000.0, positions={}, entries={})}
    lab = PaperLab(DB(str(tmp_path / "p.db")), hl, lambda a: books[a], now=clock)
    lab.clock, lab.books = clock, books
    assert lab.ensure(EXP, [L.upper().replace("0X", "0x")])
    assert not lab.ensure(EXP, [L])           # already running: not restarted
    return lab


def leader(lab, eth, entry=3000.0):
    lab.books[L] = Book(account_value=100_000.0, positions={"ETH": eth} if eth else {}, entries={"ETH": entry} if eth else {})


def test_fresh_trade_opens_with_real_caps_slippage_and_fee(lab):
    leader(lab, 100.0, entry=2730.0)             # trader 3x long ETH from 9.9% lower (100 * 3000 / 100k)
    lab.step()                                   # no fresh trade, and too far from their entry to catch up
    assert all(not p.positions for p in lab.agents.values())
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    p = lab.agents["t:0"]
    size, entry = p.positions["ETH"][:2]
    assert size == pytest.approx(500 / 3000)     # Balanced: 10% margin x 5x = $500 cap on a $1,000 agent
    assert entry == pytest.approx(3000 * (1 + slip(500)))
    assert p.cash == pytest.approx(START_USD - 500 * FEE)


def test_take_profit_benches_until_the_trader_is_flat(lab):
    leader(lab, 100.0)
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    lab.hl.px["ETH"] = 3160.0                    # +5.3%
    lab.step()
    tp, hold = lab.agents["t:0"], lab.agents["t:1"]
    assert "ETH" not in tp.positions and tp.bench == {"ETH": 1}
    assert "ETH" in hold.positions               # the no-TP variant keeps riding
    row = lab.db.q("SELECT * FROM paper_trades WHERE agent='t:0'")[0]
    assert row["reason"] == "take profit" and row["pnl"] > 0
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])   # trader adds: still benched
    lab.step()
    assert "ETH" not in tp.positions
    leader(lab, 0)                               # trader flat: released, and the other variant closes too
    lab.clock.t += 61
    lab.step()
    assert tp.bench == {} and "ETH" not in hold.positions


def test_no_late_joins(lab):
    leader(lab, 100.0, entry=2600.0)             # their position is from 15.4% lower: past Balanced's 12%
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    assert not lab.agents["t:0"].positions


def test_the_join_window_experiment_joins_further_out_only_where_allowed(lab):
    from keeper.paperlab import default_experiments
    exp = next(e for e in default_experiments() if e["id"] == "join-window")
    assert lab.ensure(exp, [L])
    leader(lab, 100.0, entry=2600.0)             # ETH 3000 vs 2600: +15.4%
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    joined = ["ETH" in lab.agents[f"join-window:{i}"].positions for i in range(3)]
    assert joined == [False, False, True]        # only the 20% variant joins
    jw = next(e for e in lab.public() if e["id"] == "join-window")
    assert [v["join"] for v in jw["variants"]] == [5.5, 12.0, 20.0]


def test_daily_stop_closes_and_pauses_for_the_day(lab):
    leader(lab, 100.0)
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    lab.hl.px["ETH"] = 3000.0 * (1 - 0.40)       # -40% on a $500 position = -$200 on $1,000: past the 6% stop
    lab.step()
    p = lab.agents["t:1"]
    assert not p.positions and p.paused_day == "2026-12-01"
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    assert not p.positions                       # paused until the next UTC day


def test_hourly_funding_is_paid(lab):
    leader(lab, 100.0)
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    p = lab.agents["t:1"]
    cash = p.cash
    lab.clock.t += 3600
    lab.step()
    assert p.cash == pytest.approx(cash - (500 / 3000) * 3000 * 0.0001)   # a long pays a positive rate


def test_public_results(lab):
    leader(lab, 100.0)
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    lab.hl.px["ETH"] = 3160.0
    lab.step()
    out = lab.public()
    assert out[0]["leaders"] == [L] and out[0]["question"] == "Q?"
    v = {x["name"]: x for x in out[0]["variants"]}
    assert v["TP +5%"]["trades"] == 1 and v["TP +5%"]["winRate"] == 100.0
    assert v["No TP"]["returnPct"] > 0 and v["No TP"]["open"]["ETH"]["size"] > 0
    assert v["TP +5%"]["curve"][0][1] == START_USD


def test_state_survives_a_restart(lab, tmp_path):
    leader(lab, 100.0)
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    again = PaperLab(lab.db, lab.hl, lambda a: lab.books[a], now=lab.clock)
    assert again.agents["t:0"].positions["ETH"][0] == pytest.approx(500 / 3000)


def test_paper_traders_are_watched_without_any_agent_copying_them():
    from keeper.copier import Copier
    c = Copier.__new__(Copier)
    Copier.__init__(c, hl=None, chain=None, db=None, feed=None, slippage=0.01, dry_run=True, controls=object())
    subs = []
    c.hl = SimpleNamespace(on_fills=lambda addr, cb: subs.append(addr) or len(subs), off_fills=lambda *a: None)
    c.db = SimpleNamespace(slipping=lambda: set(), standins=lambda: {})
    c.agents = {}
    c.extra_leaders = {L}
    heard = []
    c.leader_listeners.append(lambda who, fills: heard.append(who))
    c.rewire()
    assert subs == [L]
    c._on_leader_fills({"data": {"user": L, "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    assert heard == [L]                          # the lab hears it; no agent work is queued


def test_size_multiplier_copies_bigger_inside_the_same_caps(tmp_path):
    from keeper.sizing import Caps, scale_targets
    caps, mids = Caps(5, 1000, 600), {"ETH": 3000.0, "BTC": 90000.0}
    small = {"ETH": 20.0 / 3000}                                       # a $20 copy
    assert scale_targets(small, 3.0, mids, caps, 1000.0)["ETH"] * 3000 == pytest.approx(60.0)
    assert scale_targets(small, 1.0, mids, caps, 1000.0) == small
    big = {"ETH": 300.0 / 3000}                                        # $300 x 3 = $900 > the $500 per-coin cap
    assert scale_targets(big, 3.0, mids, caps, 1000.0)["ETH"] * 3000 == pytest.approx(500.0)
    many = {"ETH": 600.0 / 3000, "BTC": -600.0 / 90000}
    caps2 = Caps(5, 10_000, 600)                                       # per-coin cap out of the way: the gross 5x binds
    out = scale_targets(many, 5.0, mids, caps2, 1000.0)
    assert abs(out["ETH"]) * 3000 + abs(out["BTC"]) * 90000 == pytest.approx(5000.0)


def test_the_size_experiment_runs_1x_3x_5x(tmp_path):
    from keeper.paperlab import default_experiments
    clock, hl = Clock(), HL()
    books = {L: Book(account_value=1_000_000.0, positions={"ETH": 2.0}, entries={"ETH": 3000.0})}  # 0.6% exposure
    lab = PaperLab(DB(str(tmp_path / "s.db")), hl, lambda a: books[a], now=clock)
    exp = next(e for e in default_experiments() if e["id"] == "size-mult")
    lab.ensure(exp, [L])
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    sizes = [lab.agents[f"size-mult:{i}"].positions["ETH"][0] * 3000 for i in range(3)]
    assert sizes[0] == pytest.approx(11.0, rel=0.01)                   # 1x: a $6 copy, lifted to the $11 minimum
    assert sizes[1] == pytest.approx(18.0, rel=0.01) and sizes[2] == pytest.approx(30.0, rel=0.01)
    assert [v["mult"] for v in lab.public()[0]["variants"]] == [1.0, 3.0, 5.0]


def test_catch_up_joins_a_held_position_near_the_traders_entry(lab):
    leader(lab, 100.0, entry=2900.0)             # trader long ETH from 3.4% lower: inside Balanced's 6%
    lab.clock.t += 61
    lab.step()                                   # no fresh trade: the reconcile catches up
    assert all("ETH" in p.positions for p in lab.agents.values())


def test_the_catch_up_experiment_keeps_a_fresh_trades_only_variant_flat(lab):
    from keeper.paperlab import default_experiments
    exp = next(e for e in default_experiments() if e["id"] == "catch-up")
    assert lab.ensure(exp, [L])
    leader(lab, 100.0, entry=2950.0)
    lab.clock.t += 61
    lab.step()
    assert "ETH" not in lab.agents["catch-up:0"].positions      # fresh trades only
    assert "ETH" in lab.agents["catch-up:1"].positions          # catch-up entries
    cu = next(e for e in lab.public() if e["id"] == "catch-up")
    assert [v["catchup"] for v in cu["variants"]] == [False, True]


def test_a_benched_coin_comes_back_on_the_traders_next_add_after_15_minutes(lab):
    p = lab.agents["t:0"]
    leader(lab, 100.0, entry=2700.0)             # too far to catch up, so only fresh trades move it
    p.bench["ETH"], p.bench_at["ETH"] = 1, lab.clock.t
    lab.clock.t += 5 * 60
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    assert "ETH" not in p.positions and p.bench == {"ETH": 1}    # 5 min after the exit: still out
    lab.clock.t += 11 * 60
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    lab.step()
    assert "ETH" in p.positions and p.bench == {}

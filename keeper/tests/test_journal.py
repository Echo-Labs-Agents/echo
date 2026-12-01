"""Lab journal: every paper trade with its entry features and outcome, plus skipped live signals and what followed."""
import pytest

from keeper.db import DB
from keeper.journal import Journal
from keeper.paperlab import PaperLab
from keeper.sizing import Book
from tests.test_paperlab import EXP, HL, L, Clock


class CtxHL(HL):
    def __init__(self):
        super().__init__()
        from types import SimpleNamespace
        self.info = SimpleNamespace(meta_and_asset_ctxs=lambda: (
            {"universe": [{"name": "ETH"}, {"name": "BTC"}]},
            [{"funding": "0.0001", "markPx": "3000", "prevDayPx": "2900", "openInterest": "1000", "dayNtlVlm": "5000000", "premium": "0.0002"},
             {"funding": "0", "markPx": "90000", "prevDayPx": "90000", "openInterest": "10", "dayNtlVlm": "9000000", "premium": "0"}]))


@pytest.fixture
def setup(tmp_path):
    clock, hl = Clock(), CtxHL()
    db = DB(str(tmp_path / "j.db"))
    j = Journal(db, hl, now=clock)
    books = {L: Book(account_value=100_000.0, positions={"ETH": 100.0}, entries={"ETH": 2990.0})}
    lab = PaperLab(db, hl, lambda a: books[a], now=clock, journal=j)
    lab.ensure(EXP, [L])
    return lab, j, clock, hl, db


def test_every_paper_trade_is_journaled_with_entry_features_and_outcome(setup):
    lab, j, clock, hl, db = setup
    db.x("INSERT INTO leaders(address, score, slipping, body, updated) VALUES(?,?,?,?,?)", (L, 72.5, 0, "{}", 0))
    lab.on_leader_fills(L, [{"coin": "ETH", "side": "B"}])
    clock.t += 1.5
    lab.step()
    rows = j.rows(status="open")
    assert len(rows) == 2                                    # both variants opened
    f = rows[0]["features"]
    assert f["leader"] == L and f["leader_score"] == 72.5 and f["lag_s"] == 1.5
    assert f["entry_dist_pct"] == pytest.approx(0.334, abs=0.01) and f["leader_exposure"] == 3.0
    assert f["funding_1h_pct"] == 0.01 and f["chg24h_pct"] == pytest.approx(3.448, abs=0.01) and f["tier"] == "Balanced"
    hl.px["ETH"] = 2950.0; lab.step()                        # dips first (MAE)...
    hl.px["ETH"] = 3160.0; lab.step()                        # ...then TP +5% closes variant 0
    closed = j.rows(status="closed")
    assert len(closed) == 1 and closed[0]["close_reason"] == "take profit" and closed[0]["pnl"] > 0
    assert closed[0]["mae_pct"] < -1.5 and closed[0]["mfe_pct"] > 5 and closed[0]["hold_min"] >= 0


def test_summary_ranks_features_and_flags_small_samples(setup):
    lab, j, clock, hl, db = setup
    for i in range(30):                                      # synthetic history: near entries win, far ones lose
        far = i % 2 == 0
        j.open("paper", f"a{i}", "v", "ETH", True, 100.0, 50, 1.0, "trader moved", {"entry_dist_pct": 6.0 if far else 0.5})
        j.close("paper", f"a{i}", "ETH", 97.0 if far else 103.0, -1.5 if far else 1.5, "trader closed")
    s = j.summary()
    top = s["features"][0]
    assert top["feature"] == "entry_dist_pct" and top["spreadPct"] == pytest.approx(6.0, abs=0.01)
    assert s["trades"] == 30


def test_skipped_live_signals_get_their_followup_prices(setup):
    lab, j, clock, hl, db = setup
    j.shadow("live", 2, "ETH", True, 3000.0, "late_join", {"entry_dist_pct": 6.2})
    clock.t += 3700
    j.fill_shadows({"ETH": 3090.0})
    s = j.summary()["skippedSignals"]["late_join"]
    assert s["1h"]["n"] == 1 and s["1h"]["avgMovePct"] == pytest.approx(3.0) and s["4h"] is None


def test_journal_survives_a_restart(setup, tmp_path):
    lab, j, clock, hl, db = setup
    j.open("ai", "macro", "Mara", "BTC", False, 90000.0, 2000, 2.0, "ai call", {"style": "Macro"})
    j.mark("ai", "macro", "BTC", 91000.0)
    j._last_flush = -1e9; j.flush()
    j2 = Journal(db, hl, now=clock)
    j2.close("ai", "macro", "BTC", 88000.0, 44.0, "target hit")
    r = j2.rows("ai")[0]
    assert r["status"] == "closed" and r["mae_pct"] == pytest.approx(-1.111, abs=0.01) and r["pnl_pct"] == pytest.approx(2.222, abs=0.01)

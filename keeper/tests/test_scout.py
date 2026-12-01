import pytest
import json
from types import SimpleNamespace

from keeper import scout
from keeper.db import DB

NOW = 1_800_000_000_000
H = 3_600_000


def row(addr, av=100_000, roi=0.2, week=500.0, day=50.0, allp=10_000.0, vlm=1_000_000):
    return {"ethAddress": addr, "accountValue": str(av), "windowPerformances": [
        ["day", {"pnl": str(day), "roi": "0.01", "vlm": "1"}],
        ["week", {"pnl": str(week), "roi": "0.05", "vlm": "1"}],
        ["month", {"pnl": "20000", "roi": str(roi), "vlm": str(vlm)}],
        ["allTime", {"pnl": str(allp), "roi": "1", "vlm": "1"}]]}


def test_activity_term_rewards_recent_frequent_traders():
    busy = {"checked": True, "lastFillMs": NOW - 2 * H, "activeDays7d": 6}
    quiet = {"checked": True, "lastFillMs": NOW - 40 * H, "activeDays7d": 1}
    gone = {"checked": True, "lastFillMs": None, "activeDays7d": 0}
    assert scout.activity_term(busy, NOW) == 1.0
    assert 0 < scout.activity_term(quiet, NOW) < 0.3
    assert scout.activity_term(gone, NOW) == 0.0


def test_inactive_flag_after_48h_but_not_slipping():
    m = scout.metrics(row("0xA"), 0.1, {"checked": True, "lastFillMs": NOW - 60 * H, "fills7d": 3, "activeDays7d": 1}, NOW)
    assert m["inactive"] and not m["slipping"]
    m = scout.metrics(row("0xA"), 0.1, {"checked": True, "lastFillMs": NOW - 5 * H, "fills7d": 30, "activeDays7d": 5}, NOW)
    assert not m["inactive"]


def test_active_winner_outscores_idle_winner():
    act = {"checked": True, "lastFillMs": NOW - 1 * H, "fills7d": 80, "activeDays7d": 7}
    idle = {"checked": True, "lastFillMs": NOW - 30 * H, "fills7d": 2, "activeDays7d": 1}
    a = scout.metrics(row("0xA", roi=0.20), 0.1, act, NOW)
    b = scout.metrics(row("0xB", roi=0.25), 0.1, idle, NOW)   # slightly better return, barely trades
    scout.finalize([a, b])
    assert a["score"] > b["score"]


def test_refresh_checks_more_wallets_and_skips_drawdown_for_inactive(monkeypatch):
    monkeypatch.setattr(scout.time, "sleep", lambda s: None)
    monkeypatch.setattr(scout.time, "time", lambda: NOW / 1000)
    rows = [row(f"0x{i:040x}") for i in range(200)]
    monkeypatch.setattr(scout, "fetch_leaderboard", lambda testnet: rows)
    calls = {"fills": 0, "portfolio": 0}

    def post(path, body):
        if body["type"] == "userFillsByTime":
            calls["fills"] += 1
            i = int(body["user"], 16)
            t = NOW - (2 * H if i % 2 else 100 * H)          # odd wallets active, even ones idle
            return [{"time": t}]
        calls["portfolio"] += 1
        return [["month", {"pnlHistory": [[0, str(p)] for p in range(20)], "accountValueHistory": [[0, "100000"]]}]]

    hl = SimpleNamespace(info=SimpleNamespace(post=post))
    out = scout.refresh(hl, False)
    assert calls["fills"] == scout.DEEP_CHECK == 150
    assert calls["portfolio"] == 75                         # only the active half
    assert sum(1 for o in out if o["inactive"]) == 75


def test_picker_hides_inactive_and_stale_rows_are_dropped(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    db.save_leaders([{"address": "0xold", "score": 99, "slipping": False}])
    db.x("UPDATE leaders SET updated = updated - 100")
    db.save_leaders([{"address": "0xa", "score": 80, "slipping": False, "inactive": False},
                     {"address": "0xb", "score": 90, "slipping": False, "inactive": True}])
    assert [l["address"] for l in db.top_leaders()] == ["0xa"]
    assert [l["address"] for l in db.top_leaders(include_inactive=True)] == ["0xb", "0xa"]
    assert db.leader("0xold") is None and db.leader("0xb")["inactive"]


def test_market_profile_kinds_and_copyable_share():
    from keeper.scout import market_kind, market_profile
    assert [market_kind(c) for c in ("BTC", "HYPE", "kPEPE", "FARTCOIN", "ZEC", "xyz:TSLA", "io:PRL", "@107", "PURR/USDC")] == \
        ["majors", "hype", "memes", "memes", "alts", "hip3", "hip3", "spot", "spot"]
    fills = [{"coin": "BTC", "px": "60000", "sz": "0.5"},       # 30k
             {"coin": "io:PRL", "px": "1.7", "sz": "10000"},    # 17k
             {"coin": "kPEPE", "px": "0.01", "sz": "100000"},   # 1k
             {"coin": "@272", "px": "750", "sz": "2"},          # 1.5k spot
             {"coin": "HYPE", "px": "64", "sz": "10"}]          # 0.64k
    m = market_profile(fills)
    assert m["top"] == ["BTC", "io:PRL", "kPEPE", "HYPE"]          # spot left out of the coin list
    assert m["kinds"]["majors"] == pytest.approx(0.597, abs=0.002) and m["kinds"]["hip3"] == pytest.approx(0.338, abs=0.002)
    assert m["copyable"] == pytest.approx(1 - 0.338 - 0.030, abs=0.003)
    assert market_profile([]) is None and market_profile([{"coin": "BTC", "px": "x", "sz": "1"}]) is None


def test_wallets_trading_mostly_spot_or_hip3_count_as_slipping():
    act = lambda copyable: {"checked": True, "lastFillMs": NOW - H, "fills7d": 40, "activeDays7d": 5,
                            "markets": {"kinds": {}, "top": [], "copyable": copyable}}
    hedger = scout.metrics(row("0xA"), 0.05, act(0.5), NOW)      # HYPE perp short against HYPE spot: half spot
    assert hedger["slipping"] and any("spot or HIP-3" in r for r in hedger["reasons"])
    assert scout.metrics(row("0xB"), 0.05, act(0.0), NOW)["slipping"]          # all HIP-3
    ok = scout.metrics(row("0xC"), 0.05, act(0.575), NOW)                       # mostly majors, some HIP-3
    assert not ok["slipping"] and ok["reasons"] == []
    assert not scout.metrics(row("0xD"), 0.05, {"checked": True, "lastFillMs": NOW - H, "fills7d": 0}, NOW)["slipping"]


def test_activity_counts_new_positions_agents_can_copy():
    fills = ([{"time": NOW - H, "dir": "Open Long", "coin": "BTC", "px": "90000", "sz": "0.01"}] * 12
             + [{"time": NOW - H, "dir": "Open Long", "coin": "xyz:TSLA", "px": "400", "sz": "1"}] * 5
             + [{"time": NOW - H, "dir": "Open Long", "coin": "@107", "px": "40", "sz": "1"}] * 5
             + [{"time": NOW - H, "dir": "Close Long", "coin": "ETH", "px": "3000", "sz": "0.1"}] * 4)
    hl = type("HL", (), {"info": type("I", (), {"post": lambda s, path, body: fills})()})()
    act = scout.activity(hl, "0xA", NOW)
    assert act["opens7d"] == 22 and act["copyableOpens7d"] == 12


def test_leaders_that_rarely_open_copyable_trades_count_as_slipping():
    act = lambda n: {"checked": True, "lastFillMs": NOW - H, "fills7d": 40, "activeDays7d": 5, "copyableOpens7d": n,
                     "markets": {"kinds": {}, "top": [], "copyable": 1.0}}
    quiet = scout.metrics(row("0xA"), 0.05, act(4), NOW)
    assert quiet["slipping"] and any("new trades a week" in r for r in quiet["reasons"])
    busy = scout.metrics(row("0xB"), 0.05, act(30), NOW)
    assert not busy["slipping"] and busy["copyableOpens7d"] == 30
    # busier copyable traders score higher on activity, all else equal
    assert scout.activity_term(act(60), NOW) > scout.activity_term(act(15), NOW)

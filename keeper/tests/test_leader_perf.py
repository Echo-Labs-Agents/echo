from types import SimpleNamespace

from keeper import leader_perf as lp
from keeper import scout
from keeper.db import DB

T = 1_800_000_000_000
M = 60_000


def fill(coin, side, t, px, sz, start, pnl=0.0, fee=0.01):
    return {"coin": coin, "side": side, "time": t, "px": str(px), "sz": str(sz), "startPosition": str(start),
            "closedPnl": str(pnl), "fee": str(fee)}


def lf(coin, side, t):
    return {"coin": coin, "side": side, "time": t}


# ------------------------------------------------------------ attribution

def test_episode_belongs_to_the_leader_whose_trade_it_copied():
    agent = [fill("BTC", "B", T, 100, 1, 0), fill("BTC", "A", T + 10 * M, 98, 1, 1, pnl=-2)]
    leaders = {"0xa": [lf("BTC", "B", T - 20_000)], "0xb": [lf("BTC", "B", T - 10 * M)]}  # 0xb too early
    [e] = lp.episodes(agent, leaders)
    assert e["leaders"] == ["0xa"] and round(e["pnl"], 4) == -2.02 and e["volume"] == 198


def test_unmatched_and_open_episodes():
    agent = [fill("ETH", "B", T, 10, 1, 0), fill("ETH", "A", T + M, 11, 1, 1, pnl=1),   # nobody traded: unmatched
             fill("SOL", "B", T, 5, 2, 0)]                                                 # still open: not counted
    eps = lp.episodes(agent, {"0xa": [lf("SOL", "B", T)]})
    assert [(e["coin"], e["leaders"]) for e in eps] == [("ETH", [lp.UNMATCHED])]


def test_adds_join_leaders_and_a_flip_starts_a_new_episode():
    agent = [fill("BTC", "B", T, 100, 1, 0), fill("BTC", "B", T + M, 100, 1, 1),
             fill("BTC", "A", T + 5 * M, 101, 3, 2, pnl=2),          # closes 2, opens 1 short
             fill("BTC", "B", T + 9 * M, 100, 1, -1, pnl=1)]
    leaders = {"0xa": [lf("BTC", "B", T)], "0xb": [lf("BTC", "B", T + M), lf("BTC", "A", T + 5 * M)]}
    e1, e2 = lp.episodes(agent, leaders)
    assert e1["leaders"] == ["0xa", "0xb"] and e1["closed"] == T + 5 * M
    assert e2["leaders"] == ["0xb"] and round(e2["pnl"], 2) == 0.99


def test_aggregate_splits_shared_episodes_and_honours_cutoffs():
    eps = [{"leaders": ["0xa", "0xb"], "pnl": -2.0, "volume": 200.0, "closed": T},
           {"leaders": ["0xa"], "pnl": 1.0, "volume": 100.0, "closed": T + M}]
    s = lp.aggregate(eps)
    assert s["0xa"]["trades"] == 1.5 and s["0xa"]["pnl"] == 0.0 and s["0xb"]["pnl"] == -1.0
    s = lp.aggregate(eps, {"0xa": T + 1})          # 0xa's bench ended after the first trade
    assert s["0xa"]["trades"] == 1 and s["0xa"]["pnl"] == 1.0


def test_bench_needs_enough_trades_and_a_real_loss():
    bad = {"trades": 8, "pnl": -3.0, "volume": 400.0, "ratio": -3 / 400}
    assert lp.should_bench(bad)
    assert not lp.should_bench({**bad, "trades": 4})                       # too few trades
    assert not lp.should_bench({**bad, "pnl": -0.5, "ratio": -0.5 / 400})  # pennies
    assert not lp.should_bench({**bad, "volume": 4000.0, "ratio": -3 / 4000})  # just fees on big volume
    assert lp.bench_days(None) == 7 and lp.bench_days({"until": 1}) == 14


# ------------------------------------------------------------ stand-ins

CANDS = [{"address": "0xc1", "score": 80}, {"address": "0xc2", "score": 70}, {"address": "0xc3", "score": 30}]


def test_standin_skips_followed_low_scores_and_losing_copies():
    assert lp.pick_standin(CANDS, {"0xc1"}, {}) == "0xc2"
    assert lp.pick_standin(CANDS, set(), {"0xc1": {"trades": 5, "pnl": -1}}) == "0xc2"
    assert lp.pick_standin(CANDS, {"0xc1", "0xc2"}, {}) is None              # 0xc3 scores too low


def test_plan_sets_keeps_and_clears():
    agents = [{"id": 1, "leaders": ["0xa", "0xb"], "standIns": True},
              {"id": 2, "leaders": ["0xa"], "standIns": False},
              {"id": 3, "leaders": ["0xb"], "standIns": True}]
    current = {2: {"0xa": "0xc2"}, 3: {"0xb": "0xc2"}}
    to_set, clear = lp.plan_standins(agents, {"0xa"}, CANDS, current, {})
    assert to_set == {1: {"0xa": "0xc1"}}
    assert clear == [(2, "0xa"), (3, "0xb")]       # 2 turned stand-ins off; 3's leader is healthy again
    # a healthy current stand-in is kept rather than swapped for a better-scored one
    to_set, clear = lp.plan_standins(agents[:1], {"0xa"}, CANDS, {1: {"0xa": "0xc2"}}, {})
    assert to_set == {} and clear == []


def test_stand_ins_spread_across_traders():
    cands = [{"address": f"0xc{i}", "score": 90 - i} for i in range(1, 5)]
    agents = [{"id": i, "leaders": [f"0xa{i}"], "standIns": True} for i in range(1, 7)]
    slipping = {f"0xa{i}" for i in range(1, 7)}
    to_set, _ = lp.plan_standins(agents, slipping, cands, {}, {})
    picks = [to_set[i][f"0xa{i}"] for i in range(1, 7)]
    assert picks == ["0xc1", "0xc1", "0xc2", "0xc2", "0xc3", "0xc3"]     # two agents per trader, best first
    # agents already piled onto one stand-in get spread out
    current = {i: {f"0xa{i}": "0xc1"} for i in range(1, 7)}
    to_set, _ = lp.plan_standins(agents, slipping, cands, current, {})
    assert 1 not in to_set and 2 not in to_set                           # the first two keep 0xc1
    assert [to_set[i][f"0xa{i}"] for i in range(3, 7)] == ["0xc2", "0xc2", "0xc3", "0xc3"]
    # a trader that's already some agents' own leader counts toward the spread
    agents2 = [{"id": 1, "leaders": ["0xc1"], "standIns": True}, {"id": 2, "leaders": ["0xc1"], "standIns": True},
               {"id": 3, "leaders": ["0xa3"], "standIns": True}]
    to_set, _ = lp.plan_standins(agents2, {"0xa3"}, cands, {}, {})
    assert to_set == {3: {"0xa3": "0xc2"}}


def test_effective_leaders():
    assert lp.effective_leaders(["0xA", "0xb"], {"0xa"}, {"0xa": "0xc"}) == ["0xc", "0xb"]
    assert lp.effective_leaders(["0xa", "0xb"], {"0xa"}, {"0xa": "0xc"}, enabled=False) == ["0xb"]
    assert lp.effective_leaders(["0xa", "0xb"], {"0xa"}, {"0xa": "0xb"}) == ["0xb"]        # no double sleeve
    assert lp.effective_leaders(["0xa"], {"0xa", "0xc"}, {"0xa": "0xc"}) == []              # stand-in slipping too


# ------------------------------------------------------------ db + wiring

def test_benched_leaders_count_as_slipping_and_leave_the_picker(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    db.save_leaders([{"address": "0xa", "score": 90, "slipping": False}, {"address": "0xb", "score": 80, "slipping": False}])
    db.bench_leader("0xA", until=2_000_000_000, reason="lost", stats={"pnl": -2}, now=1_000)
    assert "0xa" in db.slipping()
    assert [l["address"] for l in db.top_leaders()] == ["0xb"]
    db.release_leader("0xa")
    assert "0xa" not in db.slipping() and db.bench_rows()["0xa"]["reason"] == "lost"
    db.set_standin(1, "0xA", "0xB")
    assert db.standins() == {1: {"0xa": "0xb"}}
    db.clear_standin(1, "0xa")
    assert db.standins() == {}


class Ctl:
    def __init__(self, on=True): self.on = on
    def get(self, _): return {"standIns": self.on}


def test_run_benches_a_losing_leader_and_gives_its_agents_a_standin(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    db.save_leaders([{"address": "0xbad", "score": 90, "slipping": False},
                     {"address": "0xgood", "score": 85, "slipping": False}])
    agent = SimpleNamespace(id=1, name="a", status="Live", vault="0x" + "1" * 40, leaders=["0xbad"])
    rewired = []
    copier = SimpleNamespace(agents={1: agent}, controls=Ctl(), rewire=lambda: rewired.append(1))
    perf = lp.LeaderPerf(None, copier, db, now=lambda: T / 1000, sleep=lambda s: None)
    losing = [{"coin": "BTC", "leaders": ["0xbad"], "pnl": -0.5, "volume": 100.0, "opened": T, "closed": T + i}
              for i in range(8)]
    perf.collect = lambda: losing
    perf.run()
    assert "0xbad" in db.benched(T / 1000)
    assert db.standins() == {1: {"0xbad": "0xgood"}} and rewired
    rows = db.recent_feed(10)
    assert {r["type"] for r in rows} >= {"benched", "standin"}
    # after the bench, the old losses don't count: running again later doesn't re-bench
    perf.now = lambda: T / 1000 + 8 * 86400
    perf.run()
    assert "0xbad" not in db.benched(perf.now())
    assert db.standins() == {}                       # back to the original leader


def test_copier_copies_the_standin_and_routes_its_fills(tmp_path):
    from keeper.copier import Copier
    db = DB(str(tmp_path / "t.db"))
    db.save_leaders([{"address": "0xa", "score": 0, "slipping": True}])
    db.set_standin(1, "0xa", "0xc")
    agent = SimpleNamespace(id=1, name="a", status="Live", vault="0x" + "1" * 40, leaders=["0xa", "0xb"],
                            deployer="0xd")
    subs = []
    hl = SimpleNamespace(on_fills=lambda addr, cb: subs.append(addr) or len(subs), off_fills=lambda *a: None)
    c = Copier(hl, SimpleNamespace(agents=lambda: [agent]), db, SimpleNamespace(), 0.01, False, controls=Ctl())
    c.sync_agents()
    assert c.leaders_for(agent) == ["0xc", "0xb"]
    assert set(c.by_leader) == {"0xb", "0xc"} and "0xa" not in subs
    assert c.followed() == {"0xa", "0xb", "0xc"}       # the scout keeps re-checking the slipping one
    c.controls = Ctl(on=False)
    assert c.leaders_for(agent) == ["0xb"]


# ------------------------------------------------------------ scout terms

def test_curve_stats_and_new_scout_terms():
    smooth = scout.curve_stats([float(i) for i in range(20)], [1000.0])
    spiky = scout.curve_stats([0.0] * 5 + [-float(i) for i in range(14)] + [100.0], [1000.0])
    assert smooth["steadiness"] == 1.0 and spiky["steadiness"] < 0.2
    assert scout.curve_stats([1.0, 2.0], [1.0]) == {"maxDrawdown": None, "steadiness": None}
    assert scout.copyability_term(10_000, 100_000) == 1.0
    assert round(scout.copyability_term(500, 100_000), 6) == 0.05
    assert scout.copy_term(None) == 0.5 and scout.copy_term({"trades": 10, "ratio": -0.01}) == 0.0
    assert scout.turnover_factor(100) == 1.0 and round(scout.turnover_factor(450), 3) == 0.7


def test_copyable_steady_leader_outscores_a_nibbler():
    def row(addr):
        return {"ethAddress": addr, "accountValue": "100000", "windowPerformances": [
            ["day", {"pnl": "50", "roi": "0.01", "vlm": "1"}], ["week", {"pnl": "500", "roi": "0.05", "vlm": "1"}],
            ["month", {"pnl": "20000", "roi": "0.2", "vlm": "1000000"}], ["allTime", {"pnl": "10000", "roi": "1", "vlm": "1"}]]}
    act = {"checked": True, "lastFillMs": T - M, "fills7d": 50, "activeDays7d": 6}
    a = scout.metrics(row("0xa"), 0.1, {**act, "medianOpenUsd": 15_000}, T, steadiness=0.7)
    b = scout.metrics(row("0xb"), 0.1, {**act, "medianOpenUsd": 300}, T, steadiness=0.4,
                      copy={"trades": 10, "ratio": -0.005})
    scout.finalize([a, b])
    assert a["score"] > b["score"] + 10


def test_windows_merge_nearby_entries():
    assert lp.windows([T + 10 * M, T, T + 2 * M]) == [(T - 2 * M, T + 10 * M)]
    assert lp.windows([T, T + 5 * 60 * M]) == [(T - 2 * M, T), (T + 5 * 60 * M - 2 * M, T + 5 * 60 * M)]


def test_busy_leader_falls_back_to_windows_around_entries():
    calls = []

    def post(path, body):
        calls.append((body["user"], body["startTime"], body.get("endTime")))
        if body["user"] == "0xbusy" and body.get("endTime") == T + 30 * 86_400_000:
            return [{"coin": "BTC", "side": "B", "time": body["startTime"] + i} for i in range(2000)]
        return []
    perf = lp.LeaderPerf(SimpleNamespace(info=SimpleNamespace(post=post)), None, None, sleep=lambda s: None)
    entries = [T + 20 * 86_400_000, T + 25 * 86_400_000]
    got = perf._leader_fills("0xbusy", entries, T + 30 * 86_400_000)
    assert len(got) == 8000                                    # 4 full pages, then...
    assert calls[-2:] == [("0xbusy", entries[0] - 2 * M, entries[0]), ("0xbusy", entries[1] - 2 * M, entries[1])]

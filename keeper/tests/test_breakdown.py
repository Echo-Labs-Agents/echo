from types import SimpleNamespace

from keeper.breakdown import Breakdowns, attribute


def fill(coin, side, px, sz, t, fee=0.0, d="Open Long"):
    return {"coin": coin, "side": side, "px": str(px), "sz": str(sz), "time": t, "fee": str(fee), "dir": d}


def test_copy_gap_fees_and_leader_moves_add_up_to_trading_pnl():
    leader = [fill("ETH", "B", 3000, 5, 1_000), fill("ETH", "A", 3100, 5, 50_000, d="Close Long")]
    agent = [fill("ETH", "B", 3003, 0.1, 4_000, fee=0.14), fill("ETH", "A", 3097, 0.1, 53_000, fee=0.14, d="Close Long")]
    # trading PnL: (3097 - 3003) * 0.1 - 0.28 = 9.12
    b = attribute(agent, leader, 9.12)
    assert b["copyGap"] == 0.6            # 0.3 paid above the leader on the buy + 0.3 less on the sell
    assert b["fees"] == 0.28
    assert b["leaderMoves"] == 10.0       # (3100 - 3000) * 0.1 at the leader's prices
    assert b["matched"]["count"] == 2 and b["lagMedianSec"] == 3.0 and b["joinedShare"] == 0


def test_opening_without_a_recent_leader_fill_counts_as_joining_late():
    leader = [fill("BTC", "B", 90000, 1, 1_000)]
    agent = [fill("BTC", "B", 95000, 0.001, 10_000_000)]   # hours later: copying a position the leader already held
    b = attribute(agent, leader, None)
    assert b["unmatched"]["opens"] == 95.0 and b["joinedShare"] == 1.0 and b["leaderMoves"] is None


def test_endpoint_caches_and_skips_retired_agents():
    calls = []
    def post(_path, req):
        calls.append(req["type"])
        if req["type"] == "portfolio":
            return [["allTime", {"pnlHistory": [[0, "0"], [1, "-2.1"]]}]]
        if req["user"] == "0x" + "a" * 40:
            return [fill("SOL", "B", 190, 1, 5_000)]
        return [fill("SOL", "B", 189.5, 10, 4_000)]
    hl = SimpleNamespace(info=SimpleNamespace(post=post))
    live = SimpleNamespace(id=1, status="Live", vault="0x" + "a" * 40, leaders=["0xlead"])
    gone = SimpleNamespace(id=2, status="Retired", vault="0x" + "b" * 40, leaders=["0xlead"])
    bd = Breakdowns(hl, SimpleNamespace(agents={1: live, 2: gone}), now=lambda: 1_000_000.0)
    out = bd.all()
    assert list(out["agents"]) == ["1"] and out["agents"]["1"]["copyGap"] == 0.5
    n = len(calls)
    bd.all()
    assert len(calls) == n

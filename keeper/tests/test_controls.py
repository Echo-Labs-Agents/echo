import pytest

from keeper.controls import Controls, adjust_targets, agent_exit, effective_caps, exit_hit, message, validate
from keeper.db import DB
from keeper.sizing import Caps

TIER = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)


def test_validate_defaults_and_limits():
    s = validate({}, 5)
    assert s["sizePct"] == 100 and s["coinMode"] == "all" and not s["paused"]
    s = validate({"slPct": "8", "tpPct": 20, "maxLeverage": 2, "sizePct": 50, "coinMode": "skip", "coins": ["fartcoin", "PEPE "]}, 5)
    assert s["slPct"] == 8 and s["maxLeverage"] == 2 and s["coins"] == ["FARTCOIN", "PEPE"]
    with pytest.raises(ValueError, match="1 to 5"):
        validate({"maxLeverage": 10}, 5)          # can't go above the tier
    with pytest.raises(ValueError, match="10% to 100%"):
        validate({"sizePct": 150}, 5)             # can't size up
    with pytest.raises(ValueError, match="at least one coin"):
        validate({"coinMode": "only"}, 5)
    with pytest.raises(ValueError, match="not a coin"):
        validate({"coinMode": "skip", "coins": ["BTC; drop"]}, 5)


def test_effective_caps_only_tightens():
    assert effective_caps(TIER, {"maxLeverage": 2}).max_leverage == 2
    assert effective_caps(TIER, {"maxLeverage": 9}).max_leverage == 5
    assert effective_caps(TIER, {}).max_leverage == 5


def test_adjust_targets_size_filters_and_bench():
    t = {"BTC": 0.01, "ETH": -0.5, "PEPE": 1000.0}
    out, rel = adjust_targets(t, {"sizePct": 50, "coinMode": "skip", "coins": ["PEPE"]}, {})
    assert out == {"BTC": 0.005, "ETH": -0.25} and rel == []
    out, _ = adjust_targets(t, {"coinMode": "only", "coins": ["BTC"]}, {})
    assert list(out) == ["BTC"]
    # ETH short was stopped out: stays flat while the leader is still short
    out, rel = adjust_targets(t, {}, {"ETH": -1})
    assert "ETH" not in out and rel == []
    # leader flipped long: released and copied again
    out, rel = adjust_targets({"ETH": 0.5}, {}, {"ETH": -1})
    assert out == {"ETH": 0.5} and rel == ["ETH"]
    # leader went flat: released
    out, rel = adjust_targets({"BTC": 0.01}, {}, {"ETH": -1})
    assert rel == ["ETH"]


def test_exit_hit():
    assert exit_hit(1.0, 100, 91.9, 8, 20) == "stop loss"
    assert exit_hit(1.0, 100, 120.1, 8, 20) == "take profit"
    assert exit_hit(-1.0, 100, 108.5, 8, 20) == "stop loss"     # short, price up
    assert exit_hit(-1.0, 100, 79.0, 8, 20) == "take profit"    # short, price down
    assert exit_hit(1.0, 100, 95, 8, 20) is None
    assert exit_hit(1.0, 100, 50, None, None) is None


def test_agent_exit():
    s = {"maxDrawdownPct": 20, "takeProfitPct": 50}
    assert agent_exit(79, 100, 100, s) == "drawdown stop"
    assert agent_exit(150, 100, 150, s) == "profit target"
    assert agent_exit(110, 100, 120, s) is None


def test_message_is_stable():
    assert message(1, '{"slPct":8}', 123) == 'Echo Labs: update agent #1\n\n{"slPct":8}\n\nTime: 123'


def test_db_baseline_moves_with_deposits_and_withdrawals(tmp_path):
    c = Controls(DB(str(tmp_path / "t.db")))
    c.save(1, validate({"maxDrawdownPct": 20, "takeProfitPct": 50}, 5), 1000, equity=100.0)
    r = c.row(1)
    assert (r["baseline"], r["peak"]) == (100.0, 100.0)
    c.flow(1, 200.0)                       # deployer tops up $200: not a gain
    assert agent_exit(300, c.row(1)["baseline"], c.row(1)["peak"], c.get(1)) is None
    c.observe(1, 340.0)
    c.flow(1, -24.0)                       # settlement withdraws $24: not a loss
    r = c.row(1)
    assert agent_exit(316, r["baseline"], r["peak"], c.get(1)) is None
    c.pause(1, "drawdown stop")
    assert c.get(1)["paused"] and c.public(1)["pausedReason"] == "drawdown stop"
    c.save(1, validate({"maxDrawdownPct": 20, "takeProfitPct": 50}, 5), 2000, equity=250.0)   # resume
    r = c.row(1)
    assert not c.get(1)["paused"] and r["baseline"] == 250.0


def test_db_bench(tmp_path):
    c = Controls(DB(str(tmp_path / "t.db")))
    c.bench_coin(1, "ETH", -1)
    assert c.bench(1) == {"ETH": -1}
    c.release(1, ["ETH"])
    assert c.bench(1) == {}

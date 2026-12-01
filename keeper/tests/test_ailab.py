"""AI paper traders: the lab enforces the rules whatever the model says, fills like the real market, never trades."""
import json
from types import SimpleNamespace

import pytest

from keeper.ailab import FEE, GROSS_LEV, MAX_LEV, START_USD, AILab, parse_decision, slip
from keeper.db import DB


class Clock:
    def __init__(self):
        self.t = 1_796_000_000.0
    def __call__(self):
        return self.t


class HL:
    """Read-only: no market() / close()."""
    def __init__(self):
        self.px = {"BTC": 90_000.0, "ETH": 3_000.0, "SOL": 140.0, "HYPE": 30.0}
        self.info = SimpleNamespace(
            meta_and_asset_ctxs=lambda: ({"universe": [{"name": c} for c in self.px]},
                                         [{"midPx": str(p), "prevDayPx": str(p * 0.98), "funding": "0.0001",
                                           "openInterest": "1000", "dayNtlVlm": "5e8"} for p in self.px.values()]),
            candles_snapshot=lambda coin, iv, a, b: [{"c": str(self.px[coin] * f)} for f in (0.97, 0.98, 0.99, 0.995, 1.0, 1.0)])
    def mids(self): return dict(self.px)


class LLM:
    model = "test"
    def __init__(self):
        self.answers, self.bodies = [], []
    def http(self, body):
        self.bodies.append(body)
        return {"content": [{"type": "text", "text": self.answers.pop(0)}], "stop_reason": "end_turn"}


@pytest.fixture
def lab(tmp_path):
    clock = Clock()
    lab = AILab(DB(str(tmp_path / "a.db")), HL(), LLM(), every_min=60, now=clock)
    lab.clock = clock
    return lab


def say(lab, view, actions):
    lab.llm.answers.append("Thinking... " + json.dumps({"view": view, "actions": actions}))


def test_six_personalities_with_10k_each_staggered(lab):
    assert len(lab.agents) == 6 and {a["style"] for a in lab.agents.values()} >= {"Macro", "Sentiment", "Contrarian"}
    assert all(a["cash"] == START_USD for a in lab.agents.values())
    starts = sorted(a["next_at"] for a in lab.agents.values())
    assert starts[-1] - starts[0] >= 3000          # spread over the hour, not all at once


def test_a_valid_long_fills_like_the_market(lab):
    a = lab.agents["macro"]
    say(lab, "Risk-on after soft CPI.", [{"action": "long", "coin": "ETH", "size": 2, "stop": 2900, "target": 3300, "reason": "CPI cooled"}])
    out = lab.decide(a)
    assert out["applied"][0]["ok"], out
    p = a["positions"]["ETH"]
    assert p["size"] == pytest.approx(2 * START_USD / 3000)
    assert p["entry"] == pytest.approx(3000 * (1 + slip(20_000)))
    assert a["cash"] == pytest.approx(START_USD - 20_000 * FEE)
    assert p["stop"] == 2900 and p["target"] == 3300 and p["reason"] == "CPI cooled"
    body = lab.llm.bodies[0]
    assert body["tools"][0]["name"] == "web_search" and "Macro" in body["system"]
    assert json.loads(body["messages"][0]["content"])["market"]["ETH"]["chg4h%"] == 2.04


def test_the_lab_rejects_what_breaks_the_rules(lab):
    a = lab.agents["momentum"]
    res = lab.apply(a, [
        {"action": "long", "coin": "PEPE", "size": 1, "stop": 1},                    # not in the universe
        {"action": "long", "coin": "ETH", "size": 2},                                 # no stop
        {"action": "long", "coin": "ETH", "size": 2, "stop": 2995},                   # stop too tight
        {"action": "short", "coin": "BTC", "size": 2, "stop": 89_000},                # stop on the wrong side
    ], lab.hl.mids())
    assert [r["ok"] for r in res] == [False] * 4 and not a["positions"]
    res = lab.apply(a, [{"action": "long", "coin": "SOL", "size": 50, "stop": 130}], lab.hl.mids())
    assert res[0]["ok"] and abs(a["positions"]["SOL"]["size"]) * 140 == pytest.approx(MAX_LEV * START_USD, rel=0.01)


def test_total_exposure_is_capped(lab):
    a = lab.agents["momentum"]
    m = lab.hl.mids()
    lab.apply(a, [{"action": "long", "coin": "ETH", "size": 5, "stop": 2900},
                  {"action": "long", "coin": "BTC", "size": 5, "stop": 88_000},
                  {"action": "long", "coin": "SOL", "size": 5, "stop": 130}], m)
    gross = sum(abs(p["size"]) * m[c] for c, p in a["positions"].items())
    assert gross <= GROSS_LEV * START_USD * 1.001 and "SOL" not in a["positions"]   # capped on equity at entry


def test_stops_targets_and_cooldown(lab):
    a, b = lab.agents["contrarian"], lab.agents["carry"]
    lab.apply(a, [{"action": "short", "coin": "HYPE", "size": 1, "stop": 31, "reason": "funding stretched"}], lab.hl.mids())
    lab.apply(b, [{"action": "long", "coin": "SOL", "size": 1, "stop": 135, "target": 145}], lab.hl.mids())
    lab.hl.px.update({"HYPE": 31.2, "SOL": 146.0})
    lab.watch()
    assert not a["positions"] and not b["positions"]
    rows = {r["agent"]: r for r in lab.db.q("SELECT * FROM ai_trades")}
    assert rows["contrarian"]["close_reason"] == "stop hit" and rows["contrarian"]["pnl"] < 0
    assert rows["contrarian"]["open_reason"] == "funding stretched"
    assert rows["carry"]["close_reason"] == "target hit" and rows["carry"]["pnl"] > 0
    res = lab.apply(a, [{"action": "short", "coin": "HYPE", "size": 1, "stop": 33}], lab.hl.mids())
    assert not res[0]["ok"] and "locked" in res[0]["summary"]
    lab.clock.t += 3601
    assert lab.apply(a, [{"action": "short", "coin": "HYPE", "size": 1, "stop": 33}], lab.hl.mids())[0]["ok"]


def test_close_adjust_and_public_view(lab):
    a = lab.agents["catalyst"]
    say(lab, "FOMC tomorrow; staying light.", [{"action": "long", "coin": "BTC", "size": 1, "stop": 87_000, "reason": "pre-FOMC drift"}])
    lab.decide(a)
    assert lab.apply(a, [{"action": "adjust", "coin": "BTC", "stop": 89_000, "size": 0.5}], lab.hl.mids())[0]["ok"]
    assert a["positions"]["BTC"]["stop"] == 89_000
    assert abs(a["positions"]["BTC"]["size"]) * 90_000 == pytest.approx(0.5 * lab.equity(a, lab.hl.mids()), rel=0.02)
    lab.hl.px["BTC"] = 91_000.0
    assert lab.apply(a, [{"action": "close", "coin": "BTC", "reason": "event passed"}], lab.hl.mids())[0]["ok"]
    out = lab.public()
    me = next(x for x in out["agents"] if x["id"] == "catalyst")
    assert me["trades"] == 1 and me["recent"][0]["exitWhy"] == "event passed" and me["recent"][0]["pnl"] > 0
    assert me["lastView"]["view"] == "FOMC tomorrow; staying light." and out["startUsd"] == START_USD


def test_bad_answers_are_recorded_not_traded(lab):
    a = lab.agents["sentiment"]
    lab.llm.answers.append("I think the market is choppy.")
    lab.agents["sentiment"]["next_at"] = lab.clock.t - 1
    with pytest.raises(ValueError):
        lab.decide(a)
    assert parse_decision('blah {"view": "x", "actions": [{"action": "close", "coin": "ETH"}]} done')["view"] == "x"


def test_state_survives_a_restart(lab):
    a = lab.agents["macro"]
    lab.apply(a, [{"action": "long", "coin": "ETH", "size": 1, "stop": 2900}], lab.hl.mids())
    lab._save(a)
    again = AILab(lab.db, lab.hl, lab.llm, now=lab.clock)
    assert "ETH" in again.agents["macro"]["positions"]

import json
from types import SimpleNamespace as NS

import pytest

from keeper.chat import Chat, ChatTools, LLM, leader_style, session_message
from keeper.db import DB

HOLDER = "0x" + "d" * 40
OTHER = "0x" + "e" * 40
ACCT = "0x" + "1" * 40
L1, L2, L3 = "0x" + "a" * 40, "0x" + "b" * 40, "0x" + "c" * 40
NOW = 1_796_000_000.0


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


def controls(**kw):
    c = {"paused": False, "slPct": None, "tpPct": None, "maxDrawdownPct": None, "takeProfitPct": None, "maxLeverage": None,
         "sizePct": 100, "coinMode": "all", "coins": [], "standIns": True, "dip": None, "benched": []}
    c.update(kw)
    return c


class FakeInfo:
    def __init__(self):
        self.state = {"marginSummary": {"accountValue": "1013.59", "totalMarginUsed": "12.3"}, "withdrawable": "951.2",
                      "assetPositions": [
                          {"position": {"coin": "ZEC", "szi": "-0.04", "positionValue": "30.46", "entryPx": "768.2", "unrealizedPnl": "0.27",
                                        "returnOnEquity": "0.044", "liquidationPx": "1890.5", "leverage": {"type": "cross", "value": 5}}},
                          {"position": {"coin": "HYPE", "szi": "-0.49", "positionValue": "31.28", "entryPx": "64.41", "unrealizedPnl": "0.28",
                                        "returnOnEquity": "0.045", "liquidationPx": "172.1", "leverage": {"type": "cross", "value": 5}}}]}
        self.calls = []

    def post(self, path, body):
        self.calls.append(body)
        t = body["type"]
        if t == "clearinghouseState":
            return self.state
        if t == "portfolio":
            return [["day", {"pnlHistory": [[0, "0"], [1, "-4.54"]]}], ["allTime", {"pnlHistory": [[0, "0"], [1, "-9.34"]]}]]
        if t in ("userFills", "userFillsByTime"):
            return [{"time": int(NOW * 1000) - 3600_000, "coin": "ZEC", "dir": "Open Short", "px": "760", "sz": "0.02", "side": "A",
                     "closedPnl": "0", "fee": "0.006", "startPosition": "0"}]
        if t == "metaAndAssetCtxs":
            return [{"universe": [{"name": "BTC", "maxLeverage": 40}, {"name": "HYPE", "maxLeverage": 10}]},
                    [{"markPx": "91000", "oraclePx": "91010", "prevDayPx": "90000", "dayNtlVlm": "2e9", "openInterest": "30000", "funding": "0.0000125"},
                     {"markPx": "63.83", "oraclePx": "63.88", "prevDayPx": "64.78", "dayNtlVlm": "5.4e8", "openInterest": "1.8e7", "funding": "-0.000018"}]]
        if t == "candleSnapshot":
            return [{"o": "60", "h": "66", "l": "59", "c": str(60 + i * 0.05)} for i in range(100)]
        return []


class FakeDB(DB):
    pass


def make(tmp_path, script=None, ctl=None, owner=HOLDER, leaders=(L1, L2)):
    db = DB(str(tmp_path / "c.db"))
    info = FakeInfo()
    view = {"id": 7, "name": "sock", "status": "Live", "risk": 1, "mode": "pool", "account": ACCT, "leaders": list(leaders),
            "caps": {"maxLeverage": 5, "maxPositionBps": 1000, "dailyStopBps": 600}, "controls": ctl or controls(),
            "leaderInfo": [{"address": l} for l in leaders], "poolFunding": None, "dip": None}
    tools = ChatTools(NS(info=info), db, agents_view=lambda: [view], site_url="https://echolabs.app",
                      fetch_text=lambda url: "<h2>Daily pool</h2><p>Pool agents get an equal share of the daily payout.</p>"
                                             "<h2>Controls</h2><p>Stop loss closes a position.</p>")
    calls = []
    replies = list(script or [])

    def http(body):
        calls.append(json.loads(json.dumps(body)))
        r = replies.pop(0)
        return r(body) if callable(r) else r
    clock = Clock()
    holder = {"v": owner}
    chat = Chat(db, LLM("key", "claude-test", http=http), tools, owner_of=lambda i: holder["v"],
                recover=lambda text, sig: sig.split(":")[0], now=clock, run_async=False)
    return NS(chat=chat, db=db, info=info, calls=calls, clock=clock, holder=holder, view=view)


def session(env, who=HOLDER):
    expires = int(env.clock.t * 1000) + 3600_000
    sig = f"{who}:sig"
    env.chat.start_session({"agentId": 7, "expires": expires, "signature": sig})
    return {"agentId": 7, "session": sig}


def text(t, stop="end_turn"):
    return {"content": [{"type": "text", "text": t}], "stop_reason": stop}


def tool(name, inp, tid="t1", pre=""):
    content = ([{"type": "text", "text": pre}] if pre else []) + [{"type": "tool_use", "id": tid, "name": name, "input": inp}]
    return {"content": content, "stop_reason": "tool_use"}


# ---------------------------------------------------------------- sessions

def test_only_the_holder_gets_a_session(tmp_path):
    env = make(tmp_path)
    with pytest.raises(ValueError, match="only this agent's holder"):
        session(env, OTHER)
    s = session(env)
    assert env.chat.get_history(s)["messages"] == []


def test_session_message_is_explicit_and_bounded(tmp_path):
    env = make(tmp_path)
    m = session_message(7, 123)
    assert "agent #7" in m and "can't move money" in m
    with pytest.raises(ValueError, match="24 hours"):
        env.chat.start_session({"agentId": 7, "expires": int(env.clock.t * 1000) + 30 * 3600_000, "signature": f"{HOLDER}:x"})


def test_session_dies_when_the_nft_changes_hands(tmp_path):
    env = make(tmp_path)
    s = session(env)
    env.holder["v"] = OTHER
    env.clock.t += 31  # past the owner cache
    with pytest.raises(ValueError, match="new holder"):
        env.chat.get_history(s)


def test_session_expires(tmp_path):
    env = make(tmp_path)
    s = session(env)
    env.clock.t += 3601
    with pytest.raises(ValueError, match="expired"):
        env.chat.get_history(s)


def test_unknown_session_rejected(tmp_path):
    env = make(tmp_path)
    session(env)
    with pytest.raises(ValueError, match="sign in"):
        env.chat.send({"agentId": 7, "session": "forged", "text": "hi"})


# ---------------------------------------------------------------- talking + memory

def test_reply_with_tool_use_and_history(tmp_path):
    env = make(tmp_path, [tool("get_agent", {}), text("I'm short ZEC and HYPE, both slightly green.")])
    s = session(env)
    job = env.chat.send({**s, "text": "how are you doing?"})
    out = env.chat.poll({**s, "jobId": job["jobId"]})
    assert out["status"] == "done"
    assert "short ZEC" in out["message"]["text"]
    assert out["steps"] == ["Checked my positions and settings"]
    # the tool result went back to Claude with real numbers
    tr = env.calls[1]["messages"][-1]["content"][0]
    assert tr["type"] == "tool_result" and "1013.59" in tr["content"] and "ZEC" in tr["content"]
    # system prompt carries identity and ecosystem facts; web search is offered
    sysp = env.calls[0]["system"][0]["text"]
    assert "sock" in sysp and "99901" in sysp and "propose_action" in sysp
    assert any(t.get("name") == "web_search" for t in env.calls[0]["tools"])
    h = env.chat.get_history(s)["messages"]
    assert [m["role"] for m in h] == ["user", "assistant"]


def test_conversation_is_remembered_next_turn(tmp_path):
    env = make(tmp_path, [text("Noted, low risk it is."), text("You said you want low risk.")])
    s = session(env)
    env.chat.send({**s, "text": "I want to keep risk low"})
    env.chat.send({**s, "text": "what did I say earlier?"})
    msgs = env.calls[1]["messages"]
    assert msgs[0] == {"role": "user", "content": "I want to keep risk low"}
    assert msgs[1]["role"] == "assistant" and "low risk" in msgs[1]["content"]
    assert msgs[-1]["content"].endswith("what did I say earlier?")


def test_remember_and_forget_notes_reach_the_prompt(tmp_path):
    env = make(tmp_path, [tool("remember", {"note": "Holder avoids memecoins"}), text("Saved."),
                          lambda body: text("ok" if "Holder avoids memecoins" in body["system"][0]["text"] else "missing")])
    s = session(env)
    env.chat.send({**s, "text": "never trade memecoins for me"})
    notes = env.chat.get_history(s)["notes"]
    assert [n["note"] for n in notes] == ["Holder avoids memecoins"]
    out = env.chat.send({**s, "text": "hi"})
    assert env.chat.poll({**s, "jobId": out["jobId"]})["message"]["text"] == "ok"
    env.chat.forget({**s, "what": "note", "id": notes[0]["id"]})
    assert env.chat.get_history(s)["notes"] == []


def test_memory_is_per_holder(tmp_path):
    env = make(tmp_path, [tool("remember", {"note": "secret plan"}), text("ok")])
    s = session(env)
    env.chat.send({**s, "text": "remember my plan"})
    env.holder["v"] = OTHER
    env.clock.t += 31
    s2 = session(env, OTHER)
    h = env.chat.get_history(s2)
    assert h["messages"] == [] and h["notes"] == []


def test_forget_all_wipes_history(tmp_path):
    env = make(tmp_path, [text("hello")])
    s = session(env)
    env.chat.send({**s, "text": "hi"})
    out = env.chat.forget({**s, "what": "all"})
    assert out["messages"] == [] and out["notes"] == []


def test_daily_limit(tmp_path):
    env = make(tmp_path, [text("a"), text("b")])
    env.chat.user_daily = 2
    s = session(env)
    env.chat.send({**s, "text": "1"})
    env.chat.send({**s, "text": "2"})
    with pytest.raises(ValueError, match="2 messages today"):
        env.chat.send({**s, "text": "3"})


def test_long_text_rejected(tmp_path):
    env = make(tmp_path)
    s = session(env)
    with pytest.raises(ValueError, match="under"):
        env.chat.send({**s, "text": "x" * 2001})


def test_errors_from_tools_go_back_to_claude(tmp_path):
    env = make(tmp_path, [tool("get_leader", {"address": "nope"}), text("That address looks wrong.")])
    s = session(env)
    env.chat.send({**s, "text": "analyze nope"})
    tr = env.calls[1]["messages"][-1]["content"][0]
    assert tr["is_error"] and "isn't a Hyperliquid wallet" in tr["content"]


def test_claude_failure_becomes_a_friendly_error(tmp_path):
    def boom(body):
        raise RuntimeError("claude 500: overloaded")
    env = make(tmp_path, [boom])
    s = session(env)
    out = env.chat.send({**s, "text": "hi"})
    p = env.chat.poll({**s, "jobId": out["jobId"]})
    assert p["status"] == "error" and "couldn't answer" in p["error"]


def test_web_search_dropped_if_unsupported(tmp_path):
    def reject(body):
        raise RuntimeError("claude 400: tools.9: web_search is not supported")
    env = make(tmp_path, [reject, text("answered without search")])
    s = session(env)
    out = env.chat.send({**s, "text": "macro?"})
    assert env.chat.poll({**s, "jobId": out["jobId"]})["message"]["text"] == "answered without search"
    assert not any(t.get("name") == "web_search" for t in env.calls[-1]["tools"])


def test_web_search_steps_and_cited_sources(tmp_path):
    reply = {"content": [
        {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "fed rate decision"}},
        {"type": "web_search_tool_result", "tool_use_id": "s1", "content": [{"type": "web_search_result", "url": "https://x.test/a", "title": "A"}]},
        {"type": "text", "text": "Rates held.", "citations": [{"type": "web_search_result_location", "url": "https://x.test/a", "title": "A"}]}],
        "stop_reason": "end_turn"}
    env = make(tmp_path, [reply])
    s = session(env)
    out = env.chat.send({**s, "text": "what did the fed do"})
    m = env.chat.poll({**s, "jobId": out["jobId"]})
    assert m["steps"] == ["Searched the web: fed rate decision"]
    assert m["message"]["sources"] == [{"url": "https://x.test/a", "title": "A"}]


# ---------------------------------------------------------------- proposals: never executed, always validated

def propose(env, s, inp, reply="Confirm the card to do it."):
    env_script = [tool("propose_action", inp), text(reply)]
    env.calls.clear()
    # swap in a fresh script for this exchange
    replies = list(env_script)
    env.chat.llm.http = lambda body: (env.calls.append(json.loads(json.dumps(body))), replies.pop(0))[1]
    out = env.chat.send({**s, "text": "do it"})
    return env.chat.poll({**s, "jobId": out["jobId"]}), env.calls[1]["messages"][-1]["content"][0]


def test_close_proposal_is_a_card_not_an_order(tmp_path):
    env = make(tmp_path)
    s = session(env)
    p, tr = propose(env, s, {"kind": "close_positions", "coins": ["hype"], "reason": "you asked"})
    acts = p["message"]["actions"]
    assert len(acts) == 1 and acts[0]["kind"] == "close_positions" and acts[0]["status"] == "pending"
    assert acts[0]["params"]["coins"] == ["HYPE"] and "Close HYPE at market" in acts[0]["summary"]
    assert "Nothing happens unless they confirm" in tr["content"]
    # nothing touched the exchange
    assert all(c["type"] != "exchange" for c in env.info.calls)


def test_close_unknown_coin_refused(tmp_path):
    env = make(tmp_path)
    s = session(env)
    p, tr = propose(env, s, {"kind": "close_positions", "coins": ["BTC"]})
    assert tr["is_error"] and "no open position in BTC" in tr["content"]
    assert p["message"]["actions"] == []


def test_close_all(tmp_path):
    env = make(tmp_path)
    s = session(env)
    p, _ = propose(env, s, {"kind": "close_positions", "all": True})
    assert p["message"]["actions"][0]["params"] == {"all": True}
    assert "Close all 2 open positions" in p["message"]["actions"][0]["summary"]


def test_pause_resume_respect_current_state(tmp_path):
    env = make(tmp_path)
    s = session(env)
    _, tr = propose(env, s, {"kind": "resume"})
    assert tr["is_error"] and "isn't paused" in tr["content"]
    p, _ = propose(env, s, {"kind": "pause"})
    assert p["message"]["actions"][0]["kind"] == "pause"


def test_settings_validated_against_tier(tmp_path):
    env = make(tmp_path)
    s = session(env)
    _, tr = propose(env, s, {"kind": "update_settings", "settings": {"maxLeverage": 20}})
    assert tr["is_error"] and "1 to 5" in tr["content"]
    _, tr = propose(env, s, {"kind": "update_settings", "settings": {"dip": {"on": True}}})
    assert tr["is_error"] and "can't change dip" in tr["content"]
    p, _ = propose(env, s, {"kind": "update_settings", "settings": {"slPct": 5, "maxLeverage": 3}})
    a = p["message"]["actions"][0]
    assert a["params"]["settings"] == {"slPct": 5.0, "maxLeverage": 3}
    assert "stop loss per position: off → 5%" in a["summary"] and "max leverage: tier max (5x) → 3x" in a["summary"]


def test_settings_noop_refused(tmp_path):
    env = make(tmp_path, ctl=controls(slPct=5.0))
    s = session(env)
    _, tr = propose(env, s, {"kind": "update_settings", "settings": {"slPct": 5}})
    assert tr["is_error"] and "already in place" in tr["content"]


def test_coin_filter_proposal_carries_mode(tmp_path):
    env = make(tmp_path)
    s = session(env)
    p, _ = propose(env, s, {"kind": "update_settings", "settings": {"coinMode": "skip", "coins": ["fartcoin", "pump"]}})
    assert p["message"]["actions"][0]["params"]["settings"] == {"coinMode": "skip", "coins": ["FARTCOIN", "PUMP"]}


def test_leaders_proposal_checks_addresses(tmp_path):
    env = make(tmp_path)
    s = session(env)
    _, tr = propose(env, s, {"kind": "set_leaders", "leaders": [L1, "0x123"]})
    assert tr["is_error"]
    _, tr = propose(env, s, {"kind": "set_leaders", "leaders": [L2, L1]})
    assert tr["is_error"] and "already copies" in tr["content"]
    p, _ = propose(env, s, {"kind": "set_leaders", "leaders": [L1, L3.upper().replace("0X", "0x")]})
    a = p["message"]["actions"][0]
    assert a["params"]["leaders"] == [L1, L3] and "Elysium transaction" in a["summary"]


def test_action_results_are_remembered_and_single_use(tmp_path):
    env = make(tmp_path)
    s = session(env)
    p, _ = propose(env, s, {"kind": "close_positions", "coins": ["ZEC"]})
    aid = p["message"]["actions"][0]["id"]
    out = env.chat.action_result({**s, "actionId": aid, "status": "done", "detail": "closed ZEC"})
    assert out["messages"][-1]["role"] == "event" and out["messages"][-1]["text"].startswith("Signed and done: Close ZEC")
    assert out["messages"][-2]["actions"][0]["status"] == "done"
    with pytest.raises(ValueError, match="already handled"):
        env.chat.action_result({**s, "actionId": aid, "status": "done"})
    # the next turn tells Claude what happened, marked as an app update
    env.chat.llm.http = lambda body: (env.calls.append(json.loads(json.dumps(body))), text("Done, ZEC is closed."))[1]
    env.calls.clear()
    env.chat.send({**s, "text": "did it work?"})
    ctx = env.calls[0]["messages"]
    assert any("[app update" in (m["content"] if isinstance(m["content"], str) else "") for m in ctx)


def test_another_holders_action_cant_be_reported(tmp_path):
    env = make(tmp_path)
    s = session(env)
    p, _ = propose(env, s, {"kind": "pause"})
    aid = p["message"]["actions"][0]["id"]
    env.holder["v"] = OTHER
    env.clock.t += 31
    s2 = session(env, OTHER)
    with pytest.raises(ValueError, match="unknown action"):
        env.chat.action_result({**s2, "actionId": aid, "status": "done"})


def test_proposals_capped_per_reply(tmp_path):
    env = make(tmp_path)
    s = session(env)
    script = [{"content": [{"type": "tool_use", "id": f"t{i}", "name": "propose_action", "input": {"kind": "update_settings", "settings": {"sizePct": 50 + i}}}
                           for i in range(4)], "stop_reason": "tool_use"}, text("ok")]
    env.chat.llm.http = lambda body: (env.calls.append(json.loads(json.dumps(body))), script.pop(0))[1]
    out = env.chat.send({**s, "text": "go"})
    p = env.chat.poll({**s, "jobId": out["jobId"]})
    assert len(p["message"]["actions"]) == 3


# ---------------------------------------------------------------- research tools

def test_market_and_docs_tools(tmp_path):
    env = make(tmp_path)
    tools = env.chat.tools
    m = tools.get_market(7, "hype")
    assert m["mark"] == 63.83 and m["change24hPct"] == -1.47 and m["maxLeverage"] == 10 and m["sevenDay"]["high"] == 66.0
    with pytest.raises(ValueError, match="isn't a Hyperliquid perp"):
        tools.get_market(7, "NOPE")
    d = tools.search_docs(7, "daily pool payout")
    assert d["sections"][0]["title"] == "Daily pool"


def test_agent_tool_summarizes(tmp_path):
    env = make(tmp_path)
    a = env.chat.tools.get_agent(7)
    assert a["account"]["valueUsd"] == 1013.59 and [p["coin"] for p in a["openPositions"]] == ["ZEC", "HYPE"]
    assert a["openPositions"][0]["side"] == "short" and a["tradingPnlUsd"] == {"24h": -4.54, "allTime": -9.34}
    assert a["riskTier"] == "Balanced" and a["tierCaps"]["maxLeverage"] == 5


def test_leader_style():
    t0 = 1_700_000_000_000
    fills = [
        {"time": t0, "coin": "ETH", "dir": "Open Long", "px": "3000", "sz": "1", "side": "B", "startPosition": "0", "closedPnl": "0", "fee": "1"},
        {"time": t0 + 20 * 60000, "coin": "ETH", "dir": "Close Long", "px": "3030", "sz": "1", "side": "A", "startPosition": "1", "closedPnl": "30", "fee": "1"},
        {"time": t0 + 3600_000, "coin": "BTC", "dir": "Open Short", "px": "90000", "sz": "0.01", "side": "A", "startPosition": "0", "closedPnl": "0", "fee": "0.5"},
        {"time": t0 + 2 * 3600_000, "coin": "BTC", "dir": "Close Short", "px": "91000", "sz": "0.01", "side": "B", "startPosition": "-0.01", "closedPnl": "-10", "fee": "0.5"},
    ]
    s = leader_style(fills, t0 + 86400_000)
    assert s["completedRoundTrips"] == 2 and s["medianHoldMinutes"] == 40.0 and s["style"] == "intraday (hours)"
    assert s["winningCloses"] == 1 and s["losingCloses"] == 1 and s["hitRatePct"] == 50.0
    assert s["longShareOfOpensPct"] == pytest.approx(76.9, 0.1) and s["topCoins"][0]["coin"] == "ETH"
    assert leader_style([], 0)["fills"] == 0

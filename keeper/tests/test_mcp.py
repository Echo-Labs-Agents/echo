"""Echo's read-only MCP endpoint: JSON-RPC over POST /mcp."""
import json
import threading
import time
import urllib.request

import pytest

from keeper.db import DB
from keeper.feed import Feed, serve
from keeper.mcp import EchoMCP, label

AGENTS = [
    {"id": 2, "name": "riskrider", "status": "Live", "mode": "pool", "risk": 1, "equity": 703.9, "leaders": ["0xa", "0xb"],
     "leaderInfo": [{"address": "0xa"}, {"address": "0xb", "inactive": True}], "poolFunding": {"usd": 693.62, "count": 2},
     "nft": "0x1", "hasKey": True},
    {"id": 3, "name": "niglet", "status": "Live", "mode": "own", "risk": 2, "equity": 10.7, "leaders": [], "poolFunding": {"usd": 0, "count": 0}},
]


class Tools:
    def get_agent(self, aid):
        if aid not in (2, 3):
            raise ValueError("unknown agent")
        a = next(x for x in AGENTS if x["id"] == aid)
        return {"id": aid, "name": a["name"], "status": "Live"}
    def top_leaders(self, _aid, limit):
        return {"leaders": [{"address": "0xa", "score": 88}][:limit]}
    def get_leader(self, _aid, address):
        return {"address": address}
    def get_market(self, _aid, coin):
        return {"coin": coin, "mark": 1.0}
    def search_docs(self, _aid, q):
        return {"results": [q]}


@pytest.fixture
def mcp(tmp_path):
    db = DB(str(tmp_path / "m.db"))
    db.save_signal(2, "ETH", "0xa", "late_join")
    db.save_signal(2, "ETH", "0xa", "copied")
    db.save_reason(2, "ETH", int(time.time() * 1000), "copied 0xa")
    routes = {
        "/agents": lambda: AGENTS,
        "/status": lambda: {"chainId": 99901, "copySignals7d": {"copied": 1}},
        "/buybacks": lambda: {"totalHype": 5.0, "recent": [{"tx": "0x"}]},
        "/paper": lambda: [{"id": "tp", "variants": [{"curve": [[1, 2]] * 5}]}],
        "/paper/ai": lambda: {"agents": [{"id": "macro", "name": "Mara", "curve": [[1, 2]], "recent": list(range(9))}]},
        "/backrooms": lambda: {"enabled": True, "posts": [{"id": 1, "agentId": 3, "name": "niglet", "time": 5, "body": "x"},
                                                          {"id": 2, "agentId": 2, "time": 9, "body": "replying to Niglet: same coin"}]},
    }
    return EchoMCP(routes, Tools(), db)


def rpc(m, method, params=None, mid=1):
    code, out = m.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})
    assert code == 200
    return out


def tool(m, name, **args):
    out = rpc(m, "tools/call", {"name": name, "arguments": args})["result"]
    return out, (json.loads(out["content"][0]["text"]) if not out["isError"] else out["content"][0]["text"])


def test_initialize_and_list(mcp):
    r = rpc(mcp, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t"}})["result"]
    assert r["protocolVersion"] == "2025-03-26" and "tools" in r["capabilities"] and r["serverInfo"]["name"] == "echo-labs"
    assert rpc(mcp, "initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"] == "2025-06-18"
    tools = rpc(mcp, "tools/list")["result"]["tools"]
    assert len(tools) >= 10 and all(t["annotations"]["readOnlyHint"] for t in tools)
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


def test_notifications_get_202_and_no_body(mcp):
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)
    assert mcp.handle([{"jsonrpc": "2.0", "method": "notifications/initialized"}]) == (202, None)


def test_unknown_method(mcp):
    assert rpc(mcp, "nope")["error"]["code"] == -32601


def test_overview_sums_pool_payouts(mcp):
    _, d = tool(mcp, "echo_overview")
    assert d["poolFunding"]["airdroppedUsd"] == 693.62 and d["poolFunding"]["payouts"] == 2 and d["liveAgents"] == 2


def test_offensive_agent_names_are_masked(mcp):
    _, d = tool(mcp, "list_agents")
    assert [a["name"] for a in d["agents"]] == ["riskrider", "Agent #3"]
    _, a = tool(mcp, "get_agent", agent_id=3)
    assert a["name"] == "Agent #3"
    _, b = tool(mcp, "backrooms")
    assert "niglet" not in json.dumps(b)
    assert label(5, "foid") == "Agent #5"


def test_copy_signals_explain_skips(mcp):
    _, d = tool(mcp, "copy_signals", agent_id=2)
    assert d["total"] == 2 and {o["outcome"] for o in d["outcomes"]} == {"late_join", "copied"}
    assert all(o["meaning"] for o in d["outcomes"]) and len(d["recent"]) == 2


def test_labs_drop_curves(mcp):
    _, d = tool(mcp, "trading_labs")
    assert "curve" not in json.dumps(d) and len(d["aiTraders"]["agents"][0]["recent"]) == 5


def test_errors_come_back_as_tool_errors(mcp):
    out, msg = tool(mcp, "get_agent", agent_id=99)
    assert out["isError"] and "unknown agent" in msg
    out, _ = tool(mcp, "no_such_tool")
    assert out["isError"]


def test_over_http(mcp):
    port = 18765
    threading.Thread(target=serve, args=(port, Feed(), {"/x": lambda: 1}), kwargs={"mcp": mcp}, daemon=True).start()
    time.sleep(0.3)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", method="POST", data=json.dumps(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}).encode(), headers={"Content-Type": "application/json",
                                                                              "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req) as r:
        assert r.status == 200 and r.headers["Content-Type"] == "application/json"
        assert json.loads(r.read())["id"] == 7
    req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", method="POST", data=json.dumps(
        {"jsonrpc": "2.0", "method": "notifications/initialized"}).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        assert r.status == 202

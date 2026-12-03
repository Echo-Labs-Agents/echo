"""The training export: listed tables and agents' fills only, never keys, chats or payments."""
from keeper.chain import Agent
from keeper.db import DB
from keeper.export import TABLES, TrainingExport
from keeper.sizing import Caps


class Info:
    def __init__(self):
        self.calls = []

    def post(self, _path, req):
        self.calls.append(req)
        if req["startTime"] == 0:
            return [{"coin": "BTC", "side": "B", "px": "60000", "sz": "0.001", "time": 1000 + i, "tid": i}
                    for i in range(2000)]
        return [{"coin": "ETH", "side": "A", "px": "1600", "sz": "0.01", "time": 5000, "tid": 9999}]


def test_export_has_trading_tables_and_fills_but_no_secrets(tmp_path):
    db = DB(str(tmp_path / "e.db"))
    db.x("CREATE TABLE IF NOT EXISTS agent_keys (agent_id INTEGER, sealed TEXT)")
    db.x("INSERT INTO agent_keys VALUES (1, 'secret')")
    db.x("CREATE TABLE IF NOT EXISTS chat_messages (body TEXT)")
    db.save_signal(1, "BTC", "0xabc", "copied", 1_000)
    hl = type("HL", (), {"info": Info()})()
    a = Agent(id=1, deployer="0xd", status="Live", risk=1, last_active_at=0, vault="0x" + "1" * 40, name="a",
              leaders=["0xabc"], caps=Caps(5, 1000, 600))
    out = TrainingExport(db, hl, lambda: [a], pause=0).bundle({})
    t = out["tables"]
    assert "agent_keys" not in t and "chat_messages" not in t
    assert set(t) <= set(TABLES)
    assert t["copy_signals"][0]["outcome"] == "copied"
    assert t["agents"][0]["hyperliquidAccount"] == a.vault and t["agents"][0]["caps"]["maxLeverage"] == 5
    assert len(t["live_fills"]) == 2001 and t["live_fills"][-1]["agent_id"] == 1   # paged past 2,000
    assert out["counts"]["live_fills"] == 2001
    assert all(k in TABLES for k in out["schema"])

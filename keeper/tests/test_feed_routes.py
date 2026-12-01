"""GET routes can read ?key=value (one-argument routes); bound methods and zero-argument routes still work."""
import json
import socket
import threading
import time
import urllib.request

from keeper.feed import Feed, serve


class Book:
    def all(self):
        return {"ok": True}


def test_query_routes():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    routes = {"/plain": lambda: [1], "/bound": Book().all, "/q": lambda q: {"agent": q.get("agent")}}
    threading.Thread(target=serve, args=(port, Feed(), routes), daemon=True).start()
    get = lambda p: json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}{p}", timeout=3).read())
    for _ in range(50):
        try:
            assert get("/plain") == [1]
            break
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    assert get("/bound") == {"ok": True}
    assert get("/q?agent=7") == {"agent": "7"}
    assert get("/q") == {"agent": None}


def test_feed_can_be_filtered_by_type(tmp_path):
    from keeper.db import DB
    db = DB(str(tmp_path / "f.db"))
    for i in range(30):
        db.push_feed({"type": "buyback", "time": i})
    db.push_feed({"type": "fill", "agentId": 4, "time": 99})
    for i in range(60):
        db.push_feed({"type": "buyback", "time": 100 + i})
    assert all(e["type"] == "buyback" for e in db.recent_feed(50))          # the fill is pushed out of the latest 50
    assert [e["agentId"] for e in db.recent_feed_of("fill", 8)] == [4]       # but still found by type

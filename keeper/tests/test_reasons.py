"""Every agent fill gets a plain one-line reason built from what actually happened."""
from types import SimpleNamespace

from keeper.copier import Copier
from keeper.reasons import leader_verb, trade_reason

T = 1_796_000_000_000
LEADER = "0x5962" + "0" * 30 + "ddf8"


def lf(dir_, start, sz, side, px=3120.0, t=T):
    return {"address": LEADER, "px": px, "time": t,
            "fill": {"dir": dir_, "startPosition": str(start), "sz": str(sz), "side": side, "px": str(px)}}


def test_trader_verbs():
    assert leader_verb({"dir": "Open Long", "startPosition": "0", "sz": "1", "side": "B"}) == ("opened", "long")
    assert leader_verb({"dir": "Open Short", "startPosition": "-2", "sz": "1", "side": "A"}) == ("added to", "short")
    assert leader_verb({"dir": "Close Long", "startPosition": "3", "sz": "1", "side": "A"}) == ("trimmed", "long")
    assert leader_verb({"dir": "Close Long", "startPosition": "1", "sz": "1", "side": "A"}) == ("closed", "long")
    assert leader_verb({"dir": "Long > Short", "startPosition": "1", "sz": "2", "side": "A"}) == ("flipped", "short")


def test_copy_open_and_follow_close():
    r = trade_reason(side="LONG", coin="ETH", px=3121.4, now_ms=T + 2400, leader=lf("Open Long", 0, 1, "B"), max_leverage=5)
    assert r == "0x5962…ddf8 opened an ETH long at 3,120. Copied 2.4s later at 3,121, sized to its sleeve (max 5x)."
    r = trade_reason(side="SHORT", coin="BTC", px=90000, now_ms=T + 1000, leader=lf("Open Short", -1, 1, "A", 90010))
    assert r.startswith("0x5962…ddf8 added to their BTC short at 90,010. Copied 1.0s later")
    r = trade_reason(side="CLOSE", coin="SOL", px=141.27, now_ms=T + 2100, leader=lf("Close Long", 1, 1, "A", 141.3))
    assert r == "0x5962…ddf8 closed their SOL long. Followed 2.1s later at 141.27."


def test_own_exits_win_and_old_signals_dont_count():
    r = trade_reason(side="CLOSE", coin="HYPE", px=31.2, now_ms=T + 5000, leader=lf("Close Long", 1, 1, "A"),
                     exit_why=("take profit", (T + 4000) / 1000))
    assert r == "Closed by its take profit."
    stale = lf("Open Long", 0, 1, "B", t=T - 11 * 60_000)
    assert trade_reason(side="LONG", coin="ETH", px=3000, now_ms=T, leader=stale) == "Rebalanced ETH to match its traders' positions."
    old_exit = ("stop loss", (T - 10 * 60_000) / 1000)
    assert trade_reason(side="CLOSE", coin="ETH", px=3000, now_ms=T, exit_why=old_exit).startswith("Rebalanced")


def test_fill_events_carry_the_reason():
    c = Copier.__new__(Copier)
    events = []
    c.by_vault = {"0xvault": 2}
    c.by_leader = {LEADER: {2}}
    c.agents = {2: SimpleNamespace(name="riskrider", caps=SimpleNamespace(max_leverage=5))}
    c.trigger = {}
    c._fresh = {}
    c._leader_cache = {}
    c.leader_listeners = []
    c._enqueue = lambda *_: None
    c.db = SimpleNamespace(note_fill=lambda *a: None, push_feed=events.append)
    c.feed = SimpleNamespace(broadcast=lambda e: None)
    c._on_leader_fills({"data": {"user": LEADER, "fills": [
        {"coin": "ETH", "side": "B", "time": T, "px": "3120", "sz": "1", "dir": "Open Long", "startPosition": "0"}]}})
    c._on_vault_fills({"data": {"user": "0xvault", "fills": [
        {"coin": "ETH", "side": "B", "time": T + 2400, "px": "3121", "sz": "0.01", "dir": "Open Long"}]}})
    assert events[0]["reason"].startswith("0x5962…ddf8 opened an ETH long at 3,120. Copied 2.4s later")

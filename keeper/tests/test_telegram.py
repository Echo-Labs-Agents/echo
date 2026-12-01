"""Telegram alerts: wallet linking, who gets which alert, merging, dumps and the daily report."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from keeper.db import DB
from keeper.sizing import Book
from keeper.telegram import TelegramAlerts, TelegramError, link_message

HOLDER = "0x" + "a" * 40
OTHER = "0x" + "b" * 40
LEADER = "0x" + "c" * 40
STANDIN = "0x" + "d" * 40
VAULT = "0x" + "e" * 40


class API:
    def __init__(self):
        self.calls = []
    def call(self, method, **p):
        self.calls.append((method, p))
        return {"username": "EchoLabsBot"} if method == "getMe" else True


class Clock:
    def __init__(self, t=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp()):
        self.t = t
    def __call__(self):
        return self.t


def agent(i, holder=HOLDER, leaders=(LEADER,), status="Live", name="riskrider"):
    return SimpleNamespace(id=i, deployer=holder, status=status, name=name, leaders=list(leaders), vault=VAULT)


class Copier:
    def __init__(self):
        self.agents = {2: agent(2), 3: agent(3, holder=OTHER, name="other")}
        self.by_leader = {LEADER: {2, 3}}
        self.equity = {2: 702.61}
        self.standin = {}
    def leaders_for(self, a):
        return [self.standin.get(l, l) for l in a.leaders]


class HL:
    def __init__(self):
        self.px = {"BTC": 90_000.0, "ETH": 3_000.0, "SOL": 140.0}
        self.info = SimpleNamespace(post=lambda *_: [{"coin": "ETH", "px": "3000", "sz": "0.01"},
                                                      {"coin": "@107", "px": "1", "sz": "5"}])
    def mids(self): return dict(self.px)
    def book(self, _): return Book(account_value=702.61, positions={"ETH": 0.02}, entries={"ETH": 2_940.0})
    def day_pnl(self, _): return (1.25, 700.0)


@pytest.fixture
def tg(tmp_path):
    clock = Clock()
    t = TelegramAlerts(DB(str(tmp_path / "t.db")), Copier(), HL(), API(), now=clock,
                       recover=lambda text, sig: sig, burned_24h=lambda: 751_980.5)
    t.username = "EchoLabsBot"
    t.clock = clock
    return t


def sent(t):
    out = []
    while not t._out.empty():
        out.append(t._out.get())
    return out


def link(t, chat=111, address=HOLDER):
    ms = int(t.clock() * 1000)
    url = t.link_code({"address": address, "time": ms, "signature": address})["url"]
    code = url.split("start=")[1]
    t.handle_update({"update_id": 1, "message": {"chat": {"id": chat, "type": "private"}, "text": f"/start {code}"}})
    return code


def test_link_needs_the_wallets_own_fresh_signature(tg):
    ms = int(tg.clock() * 1000)
    with pytest.raises(ValueError, match="isn't from this wallet"):
        tg.link_code({"address": HOLDER, "time": ms, "signature": OTHER})
    with pytest.raises(ValueError, match="expired"):
        tg.link_code({"address": HOLDER, "time": ms - 11 * 60_000, "signature": HOLDER})
    out = tg.link_code({"address": HOLDER, "time": ms, "signature": HOLDER})
    assert out["url"].startswith("https://t.me/EchoLabsBot?start=")
    assert "link Telegram alerts to " + HOLDER in link_message(HOLDER, ms)


def test_link_codes_are_single_use_and_expire(tg):
    code = link(tg)
    assert tg.addresses(111) == [HOLDER]
    msgs = sent(tg)
    assert "Linked to" in msgs[0][1] and "riskrider" in msgs[1][1] and "follows" in msgs[1][1]
    assert tg.bind(222, code) is None                       # used already
    ms = int(tg.clock() * 1000)
    code2 = tg.link_code({"address": OTHER, "time": ms, "signature": OTHER})["url"].split("start=")[1]
    tg.clock.t += 16 * 60
    assert tg.bind(333, code2) is None                      # expired
    assert tg.addresses(333) == []


def test_group_chats_are_ignored(tg):
    ms = int(tg.clock() * 1000)
    code = tg.link_code({"address": HOLDER, "time": ms, "signature": HOLDER})["url"].split("start=")[1]
    tg.handle_update({"update_id": 1, "message": {"chat": {"id": -5, "type": "group"}, "text": f"/start {code}"}})
    assert tg.addresses(-5) == []


def test_copy_fills_merge_and_go_only_to_the_holder(tg):
    link(tg, 111, HOLDER)
    link(tg, 222, OTHER)
    sent(tg)
    for n in (20.0, 20.5):
        tg.on_feed({"type": "fill", "agentId": 2, "coin": "ETH", "side": "LONG", "notional": n, "px": 3001.0,
                    "leader": LEADER, "lagMs": 2400, "closedPnl": 0})
    tg.tick()
    assert sent(tg) == []                                   # still merging
    tg.clock.t += 7
    tg.tick()
    msgs = sent(tg)
    assert len(msgs) == 1 and msgs[0][0] == 111
    assert "copied LONG ETH · $40.50 at 3,001" in msgs[0][1] and "2.4s later" in msgs[0][1]


def test_followed_trader_moves_reach_every_copier_once(tg):
    link(tg, 111, HOLDER)
    link(tg, 222, OTHER)
    sent(tg)
    fills = [{"coin": "BTC", "px": "90000", "sz": "0.5", "side": "B", "dir": "Open Long", "startPosition": "0"},
             {"coin": "BTC", "px": "90010", "sz": "0.5", "side": "B", "dir": "Open Long", "startPosition": "0.5"},
             {"coin": "@1", "px": "1", "sz": "9999", "side": "B", "dir": "Buy", "startPosition": "0"},       # spot
             {"coin": "ETH", "px": "3000", "sz": "0.1", "side": "B", "dir": "Open Long", "startPosition": "0"}]  # $300: too small
    tg.on_leader_fills(LEADER.upper().replace("0X", "0x"), fills)
    tg.clock.t += 21
    tg.tick()
    msgs = sorted(sent(tg))
    assert [m[0] for m in msgs] == [111, 222]
    assert "opened LONG BTC · $90.0K at 90,010 (2 fills)" in msgs[0][1]
    assert "copied by <b>" not in msgs[0][1] and "#2 riskrider" in msgs[0][1] and "#3" not in msgs[0][1]


def test_trims_and_closes_are_told_apart(tg):
    link(tg)
    sent(tg)
    tg.on_leader_fills(LEADER, [{"coin": "SOL", "px": "140", "sz": "50", "side": "A", "dir": "Close Long", "startPosition": "100"}])
    tg.on_leader_fills(LEADER, [{"coin": "ETH", "px": "3000", "sz": "2", "side": "A", "dir": "Close Long", "startPosition": "2"}])
    tg.clock.t += 21
    tg.tick()
    text = " ".join(m[1] for m in sent(tg))
    assert "trimmed their LONG SOL" in text and "closed their LONG ETH" in text


def test_settings_turn_alerts_off(tg):
    link(tg)
    sent(tg)
    tg.handle_update({"update_id": 2, "callback_query": {"id": "q", "data": "t:copies",
                                                         "message": {"chat": {"id": 111}, "message_id": 9}}})
    assert tg.settings(111)["copies"] is False
    edit = sent(tg)[-1]
    assert edit[3] == 9 and "⬜ My agents' trades" in str(edit[2])
    tg.on_feed({"type": "fill", "agentId": 2, "coin": "ETH", "side": "LONG", "notional": 50, "px": 3000})
    tg.on_feed({"type": "stop", "agentId": 2, "reason": "daily stop"})
    tg.clock.t += 31
    tg.tick()
    assert sent(tg) == []


def test_following_changes_and_stops(tg):
    link(tg)
    sent(tg)
    tg.copier.standin = {LEADER: STANDIN}
    tg.on_feed({"type": "standin", "agentId": 2, "leader": LEADER, "standin": STANDIN})
    tg.on_feed({"type": "stop", "agentId": 2, "reason": "daily stop"})
    msgs = [m[1] for m in sent(tg)]
    assert "now copies 0xdddd…dddd in place of 0xcccc…cccc" in msgs[0] and "(stand-in)" in msgs[0]
    assert "daily stop" in msgs[1]


def test_majors_dump_alert_once_with_cooldown(tg):
    link(tg)
    link(tg, 222, OTHER)
    sent(tg)
    tg.tick()                                   # first price sample
    tg.clock.t += 60 * 20
    tg.hl.px["BTC"] = 86_500.0                  # -3.9% inside the hour
    tg.tick()
    msgs = sent(tg)
    assert len(msgs) == 2 and "Majors dumping" in msgs[0][1] and "BTC −3.9%" in msgs[0][1] and "ETH" not in msgs[0][1]
    tg.clock.t += 60 * 5
    tg.hl.px["BTC"] = 85_000.0
    tg.tick()
    assert sent(tg) == []                       # cooling down


def test_daily_report_once_a_day_at_the_hour(tg):
    link(tg)
    sent(tg)
    tg.tick()
    assert sent(tg) == []                       # 12:00 UTC, before the 14:00 report
    tg.clock.t += 2 * 3600 + 60
    tg.tick()
    msgs = sent(tg)
    assert len(msgs) == 1
    r = msgs[0][1]
    assert "#2 riskrider" in r and "equity $702.61" in r and "24h trading PnL +$1.25" in r
    assert "1 trade in 24h" in r and "ETH long" in r and "+2.0%" in r and "751,980" in r and "follows" in r
    tg.clock.t += 3600
    tg.tick()
    assert sent(tg) == []                       # once per day


def test_blocked_chats_get_unlinked(tg):
    link(tg)
    sent(tg)

    class Blocked:
        def call(self, method, **p):
            raise TelegramError(403, "Forbidden: bot was blocked by the user")
    tg.api = Blocked()
    tg._out.put((111, "hi", None, None))
    import threading
    th = threading.Thread(target=tg.sender_loop, daemon=True)
    th.start()
    import time
    for _ in range(50):
        if not tg.addresses(111):
            break
        time.sleep(0.05)
    assert tg.addresses(111) == []

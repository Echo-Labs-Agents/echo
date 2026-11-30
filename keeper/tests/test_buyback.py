import random
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from keeper.buyback import WEI, Buybacks
from keeper.db import DB

DAY0 = datetime(2026, 11, 29, tzinfo=timezone.utc).timestamp()
H = 3600


class FakeBuyer:
    address = "0xfc9D5DF10B033Ae446f62CDceFEAb145A5E63fC4"
    c = NS(address="0x0000000000000000000000000000000000000B0B")

    def __init__(self, bal):
        self.bal, self.sent, self.fail_sim = bal, [], False

    def balance(self):
        return self.bal

    def gas_cost(self):
        return 0

    def simulate(self, v):
        if self.fail_sim:
            raise RuntimeError("execution reverted: hook says no")
        return v * 5000

    def send(self, v, min_out=0):
        self.sent.append(v)
        self.min_outs = getattr(self, "min_outs", []) + [min_out]
        self.bal -= v
        return "0x" + "ab" * 32, v, v * 5000


class Clock:
    def __init__(self, s):
        self.s = s

    def __call__(self):
        return self.s


def make(tmp_path, bal, **kw):
    clock, feed = Clock(DAY0), NS(events=[])
    feed.broadcast = feed.events.append
    b = FakeBuyer(bal)
    bb = Buybacks(DB(str(tmp_path / "b.db")), feed, b, now=clock, rng=random.Random(7), keep_hype=0, **kw)
    return bb, b, clock, feed


def tick_through(bb, clock, seconds, step=60):
    end = clock.s + seconds
    while clock.s < end:
        bb.maybe_run()
        clock.s += step


def test_one_buy_per_window_at_random_times_spreading_the_balance(tmp_path):
    bb, b, clock, feed = make(tmp_path, int(1.6 * WEI))
    tick_through(bb, clock, 24 * H)
    assert len(b.sent) == 8                                   # 8 windows, one buy each
    assert all(abs(v - int(0.2 * WEI)) < WEI // 1000 for v in b.sent)   # 1.6 HYPE spread evenly
    times = [e["time"] / 1000 for e in feed.events]
    windows = [int((t - DAY0) // (3 * H)) for t in times]
    assert windows == list(range(8))                          # one in each 3-hour window
    offsets = {round((t - DAY0) % (3 * H)) for t in times}
    assert len(offsets) > 4                                   # not at the same minute every window


def test_money_arriving_midday_is_spread_over_the_rest_of_the_day(tmp_path):
    bb, b, clock, _ = make(tmp_path, 0)
    tick_through(bb, clock, 12 * H)                           # nothing to buy in the first 4 windows
    assert b.sent == []
    b.bal = 2 * WEI                                           # a settlement lands at noon
    tick_through(bb, clock, 12 * H)
    assert len(b.sent) == 4 and abs(sum(b.sent) - 2 * WEI) < WEI // 1000


def test_per_buy_cap_and_dust(tmp_path):
    bb, b, clock, _ = make(tmp_path, 100 * WEI, max_hype=2)
    tick_through(bb, clock, 3 * H)
    assert b.sent == [2 * WEI]                                # capped by the per-buy limit
    (tmp_path / "x").mkdir(exist_ok=True)
    bb2, b2, clock2, _ = make(tmp_path / "x", int(0.1 * WEI))
    tick_through(bb2, clock2, 24 * H)
    assert b2.sent == [] or all(v >= int(0.02 * WEI) for v in b2.sent)   # never buys dust


def test_reverting_simulation_never_sends_and_retries_in_the_same_window(tmp_path):
    bb, b, clock, _ = make(tmp_path, 8 * WEI, buys_per_day=1)
    b.fail_sim = True
    tick_through(bb, clock, 20 * H, step=300)
    assert b.sent == []
    b.fail_sim = False
    tick_through(bb, clock, 4 * H - 1, step=300)
    assert len(b.sent) == 1                                   # retried later in the window and bought


def test_dry_run_simulates_only(tmp_path):
    bb, b, clock, _ = make(tmp_path, 3 * WEI, dry_run=True)
    tick_through(bb, clock, 24 * H)
    assert b.sent == []


def test_off_without_buyer(tmp_path):
    bb = Buybacks(DB(str(tmp_path / "o.db")), NS(broadcast=lambda e: None), None)
    assert not bb.enabled and bb.maybe_run() is None
    assert bb.public() == {"enabled": False, "wallet": None, "contract": None, "totalHype": 0, "totalEchoBurned": 0, "buys": []}


def test_send_that_errors_after_broadcast_is_never_retried(tmp_path):
    bb, b, clock, _ = make(tmp_path, 8 * WEI, buys_per_day=1)
    calls = []

    def flaky_send(v, min_out=0):
        calls.append(v)
        raise TimeoutError("receipt not found in 120s")   # it may still have gone through
    b.send = flaky_send
    tick_through(bb, clock, 24 * H - 1, step=300)
    assert len(calls) == 1


def test_each_buy_is_floored_at_98_percent_of_its_quote(tmp_path):
    import keeper.buyback as B
    buyer = FakeBuyer(10 * B.WEI)
    bb = B.Buybacks(DB(str(tmp_path / "m.db")), NS(broadcast=lambda e: None), buyer, max_hype=2)
    bb.run(windows_left=8)
    v = buyer.sent[0]
    assert buyer.min_outs[0] == v * 5000 * 9800 // 10000


def test_never_asks_for_more_than_the_contract_allows(tmp_path):
    import keeper.buyback as B
    buyer = FakeBuyer(100 * B.WEI)
    buyer.max_per_buy = lambda: B.WEI // 2      # deployed with a 0.5 HYPE cap, keeper set to 2
    bb = B.Buybacks(DB(str(tmp_path / "c.db")), NS(broadcast=lambda e: None), buyer, max_hype=2)
    bb.run(windows_left=1)
    assert buyer.sent == [B.WEI // 2]


def test_totals_come_from_the_contract_when_it_counts_more(tmp_path):
    import keeper.buyback as B
    buyer = FakeBuyer(0)
    buyer.totals = lambda: (int(1.5 * B.WEI), 3_000_000 * B.WEI)
    bb = B.Buybacks(DB(str(tmp_path / "t.db")), NS(broadcast=lambda e: None), buyer)
    pub = bb.public()
    assert pub["totalHype"] == 1.5 and pub["totalEchoBurned"] == 3_000_000


def test_buys_stay_between_the_min_and_max_size(tmp_path):
    # 12.68 HYPE arriving right after the daily payout, buys sized 0.5..1 HYPE
    bb, b, clock, _ = make(tmp_path, int(12.68 * WEI), min_hype=0.5, max_hype=1.0)
    tick_through(bb, clock, 24 * H)
    assert len(b.sent) == 8 and all(v == WEI for v in b.sent)          # 12.68 / 8 windows > 1: capped at 1
    tick_through(bb, clock, 24 * H)                                      # next day: 4.68 left
    day2 = b.sent[8:]
    assert all(0.5 * WEI <= v <= WEI for v in day2[:-1])
    assert sum(b.sent) <= int(12.68 * WEI)
    assert b.bal < 0.5 * WEI                                             # only dust below the minimum is left
    # under the minimum: it waits for more instead of buying dust
    bb2, b2, clock2, _ = make(tmp_path / "x", int(0.4 * WEI), min_hype=0.5, max_hype=1.0)
    tick_through(bb2, clock2, 24 * H)
    assert b2.sent == []

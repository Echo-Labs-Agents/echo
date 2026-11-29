import pytest

from keeper.db import DB
from keeper.settle_pipeline import EVM_GAS_RESERVE_WEI, WEI, Pipeline, Refused, split_arrived

PX = 40.0  # USDC per HYPE


class FakeOps:
    """One wallet on HyperCore / HyperEVM / Elysium. Transfers land after `lag` balance checks."""

    def __init__(self, address="0xOP", lag=1):
        self.address = address
        self.perp, self.spot_u, self.spot_h = 0.0, 0.0, 0.0
        self.evm, self.ely = 0, 3 * 10**16
        self.lag, self.pending_evm, self.pending_ely = lag, [], []
        self.calls = []
        self.refuse = set()

    def _land(self):
        for q, attr in ((self.pending_evm, "evm"), (self.pending_ely, "ely")):
            for item in list(q):
                item[0] -= 1
                if item[0] <= 0:
                    setattr(self, attr, getattr(self, attr) + item[1])
                    q.remove(item)

    def perp_usdc(self):
        return self.perp

    def spot_usdc(self):
        return self.spot_u

    def spot_hype(self):
        return round(self.spot_h, 2)

    def to_spot(self, usdc):
        self.calls.append("to_spot")
        if "to_spot" in self.refuse:
            raise Refused("no")
        self.perp -= usdc
        self.spot_u += usdc

    def buy_hype(self, usdc):
        self.calls.append("buy")
        h = round(usdc / PX * 0.99, 2)
        self.spot_u -= usdc
        self.spot_h += h
        return h

    def send_to_evm(self, hype):
        self.calls.append("send_to_evm")
        if "send_to_evm" in self.refuse:
            raise Refused("no")
        self.spot_h -= hype
        self.pending_evm.append([self.lag, int(hype * WEI)])

    def evm_balance(self):
        self._land()
        return self.evm

    def elysium_balance(self):
        self._land()
        return self.ely

    def quote_bridge(self, amount):
        self.calls.append("quote")
        if "quote" in self.refuse:
            raise Refused("route too expensive")
        return {"value": amount, "out": amount * 995 // 1000, "fee_bps": 50, "protocol": "relay", "route": {}}

    def send_bridge(self, q):
        self.calls.append("send_bridge")
        if "send_bridge" in self.refuse:
            raise Refused("reverted")
        self.evm -= q["value"]
        self.pending_ely.append([self.lag, q["out"]])
        return "0x" + "ab" * 32


class Clock:
    def __init__(self):
        self.s = 1_800_000_000.0

    def __call__(self):
        return self.s


def make(tmp_path, ops=None, **kw):
    db = DB(str(tmp_path / "s.db"))
    finalized = []
    ops = ops or {"settle": FakeOps()}
    p = Pipeline(db, ops, finalized.append, True, now=Clock(), **kw)
    return p, db, ops, finalized


def run_until_idle(p, b, n=40):
    for _ in range(n):
        if b["status"] in ("settled", "done", "stuck"):
            break
        if not p.step(b):
            p.now.s += 30
    return b


def test_settle_lane_end_to_end(tmp_path):
    p, db, ops, fin = make(tmp_path)
    o = ops["settle"]
    o.perp = 120.0
    b = p.start("settle", 120.0)
    run_until_idle(p, b)
    assert b["status"] == "settled" and len(fin) == 1
    assert o.calls[:5] == ["to_spot", "buy", "send_to_evm", "quote", "send_bridge"]
    assert int(b["arrived"]) > 0 and o.evm == EVM_GAS_RESERVE_WEI and o.spot_h == 0
    assert int(b["arrived"]) <= int(b["expected_out"])


def test_resumes_after_an_interrupted_run(tmp_path):
    p, db, ops, fin = make(tmp_path, ops={"settle": FakeOps(lag=5)})
    b = p.start("settle", 80.0)
    for _ in range(4):
        p.step(b)                                  # stops while waiting for HyperEVM
    assert b["status"] == "to_evm"
    p2 = Pipeline(db, ops, fin.append, True, now=p.now)   # the next hourly run
    b2 = p2.active("settle")
    assert b2["id"] == b["id"] and b2["status"] == "to_evm"
    run_until_idle(p2, b2)
    assert b2["status"] == "settled" and ops["settle"].calls.count("send_to_evm") == 1


def test_a_lost_reply_never_sends_twice(tmp_path):
    p, db, ops, fin = make(tmp_path)
    o = ops["settle"]
    b = p.start("settle", 80.0)
    p.step(b); p.step(b)                           # spot, bought
    real = o.send_to_evm

    def lost(h):
        real(h)
        raise TimeoutError("no reply")             # it went out, but we didn't hear back
    o.send_to_evm = lost
    with pytest.raises(TimeoutError):
        p.step(b)
    assert b["status"] == "to_evm"                 # recorded before sending: we wait, not resend
    o.send_to_evm = real
    run_until_idle(p, b)
    assert b["status"] == "settled" and o.calls.count("send_to_evm") == 1


def test_a_clean_refusal_goes_back_a_step(tmp_path):
    p, db, ops, fin = make(tmp_path)
    o = ops["settle"]
    b = p.start("settle", 80.0)
    p.step(b); p.step(b); p.step(b)
    while b["status"] != "on_evm":
        p.step(b)
    o.refuse.add("send_bridge")
    with pytest.raises(Refused):
        p.step(b)
    assert b["status"] == "on_evm"                 # nothing moved: safe to try the bridge again
    o.refuse.clear()
    run_until_idle(p, b)
    assert b["status"] == "settled"


def test_bad_route_waits_on_hyperevm(tmp_path):
    p, db, ops, fin = make(tmp_path)
    o = ops["settle"]
    b = p.start("settle", 80.0)
    while b["status"] != "on_evm":
        p.step(b)
    o.refuse.add("quote")
    with pytest.raises(Refused):
        p.step(b)
    assert b["status"] == "on_evm" and "send_bridge" not in o.calls


def test_a_buy_that_landed_unrecorded_isnt_repeated(tmp_path):
    p, db, ops, fin = make(tmp_path)
    o = ops["settle"]
    b = p.start("settle", 80.0)
    p.step(b)                                      # spot
    o.buy_hype(80.0)                               # an earlier run bought, then crashed before saving
    o.calls.clear()
    p.step(b)
    assert b["status"] == "bought" and "buy" not in o.calls


def test_stuck_after_hours_of_waiting(tmp_path):
    p, db, ops, fin = make(tmp_path, ops={"settle": FakeOps(lag=10**6)})
    b = p.start("settle", 80.0)
    p.step(b); p.step(b); p.step(b)
    p.now.s += 7 * 3600
    assert not p.step(b) and b["status"] == "stuck" and not fin


def test_buyback_lane_ends_as_hype_on_elysium(tmp_path):
    p, db, ops, fin = make(tmp_path, ops={"buyback": FakeOps("0xBB")})
    b = p.start("buyback", 50.0)
    run_until_idle(p, b)
    assert b["status"] == "done" and not fin and int(b["arrived"]) > 0


def test_split_arrived_is_proportional_and_never_more():
    rows = [{"id": 1, "agent_id": 4, "withdrawn_usd": 30.0}, {"id": 2, "agent_id": 7, "withdrawn_usd": 10.0}]
    out = split_arrived(rows, 10**18)
    assert [(a, b) for a, b, _ in out] == [(1, 4), (2, 7)]
    assert out[0][2] == 75 * 10**16 and out[1][2] == 25 * 10**16 and sum(x[2] for x in out) <= 10**18
    assert split_arrived([], 10**18) == []


def test_once_a_day(tmp_path):
    p, *_ = make(tmp_path)
    assert not p.started_today("settle")
    p.mark_started("settle")
    assert p.started_today("settle") and not p.started_today("buyback")
    p.now.s += 86400
    assert not p.started_today("settle")

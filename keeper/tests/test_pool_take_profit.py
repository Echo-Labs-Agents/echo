"""Pool agents without a take profit of their own close a winner at the pool default (POOL_TP_PCT)."""
from keeper.chain import Agent
from keeper.copier import Copier
from keeper.sizing import Book, Caps

CAPS = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)
VAULT = "0x" + "1" * 40
OK = {"status": "ok", "response": {"data": {"statuses": [{"filled": {}}]}}}


class HL:
    def __init__(self, mid):
        self.closed, self.mid = [], mid
    def has_key(self, _): return True
    def book(self, _): return Book(account_value=700.0, positions={"ZEC": 0.15}, entries={"ZEC": 400.0})
    def mids(self): return {"ZEC": self.mid}
    def close(self, _v, coin, _s): self.closed.append(coin); return OK
    def on_fills(self, *a): return 1
    def off_fills(self, *a): pass


class Controls:
    def __init__(self, tp=None): self.tp, self.benched = tp, []
    def get(self, _): return {"paused": False, "slPct": None, "tpPct": self.tp}
    def bench_coin(self, _id, coin, side): self.benched.append(coin)


class DB:
    def slipping(self): return set()
    def standins(self): return {}
    def push_feed(self, e): pass
    def agent(self, _): return None
    def set_agent(self, *a, **k): pass


class Modes:
    def __init__(self, mode): self.mode = mode
    def get(self, _): return self.mode


def run(mid, mode="pool", tp=None, pool_tp=8.0):
    a = Agent(id=1, deployer="0xd", status="Live", risk=1, last_active_at=0, vault=VAULT, name="a",
              leaders=["0x" + "2" * 40], caps=CAPS)
    hl, ctl = HL(mid), Controls(tp)
    c = Copier(hl, type("C", (), {"agents": lambda s: [a]})(), DB(), type("F", (), {"broadcast": lambda s, e: None})(),
               0.01, False, ctl)
    c.sync_agents()
    c.modes, c.pool_tp = Modes(mode), pool_tp
    c.check_exits()
    return hl.closed, ctl.benched


def test_pool_agent_takes_profit_at_the_default():
    assert run(433.0) == (["ZEC"], ["ZEC"])        # +8.25%: closed, and it sits out ZEC until its leader moves
    assert run(430.0) == ([], [])                  # +7.5%: still open


def test_own_funds_agents_and_a_holders_own_target_are_left_alone():
    assert run(433.0, mode="own") == ([], [])      # own-funds agents only use the take profit their holder sets
    assert run(433.0, tp=12) == ([], [])           # the holder's +12% wins over the pool default
    assert run(452.0, tp=12) == (["ZEC"], ["ZEC"])
    assert run(433.0, pool_tp=None) == ([], [])    # POOL_TP_PCT=off

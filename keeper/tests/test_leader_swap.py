from keeper.chain import Agent
from keeper.copier import Copier
from keeper.sizing import Caps

CAPS = Caps(max_leverage=5, max_position_bps=1000, daily_stop_bps=600)


def agent(leaders, status="Live"):
    return Agent(id=7, deployer="0xd", status=status, risk=1, last_active_at=0, vault="0x" + "1" * 40,
                 name="a", leaders=leaders, caps=CAPS)


class FakeHL:
    def __init__(self): self.on, self.off, self.n = [], [], 0
    def on_fills(self, addr, cb): self.n += 1; self.on.append(addr); return self.n
    def off_fills(self, addr, sid): self.off.append(addr)


class FakeChain:
    def __init__(self): self.list = []
    def agents(self): return self.list


class FakeFeed:
    def __init__(self): self.events = []
    def broadcast(self, e): self.events.append(e)


class FakeDB:
    def push_feed(self, e): pass
    def slipping(self): return set()
    def standins(self): return {}


def test_leader_swap_resubscribes_and_reaims():
    hl, chain, feed = FakeHL(), FakeChain(), FakeFeed()
    c = Copier(hl, chain, FakeDB(), feed, 0.01, False, controls=object())
    chain.list = [agent(["0xaaa", "0xbbb"])]
    c.sync_agents()
    assert {"0xaaa", "0xbbb"} <= set(hl.on) and not feed.events and c._q.empty()

    c.sync_agents()  # nothing changed: no event, nothing queued
    assert not feed.events and c._q.empty()

    chain.list = [agent(["0xbbb", "0xccc"])]
    c.sync_agents()
    assert "0xaaa" in hl.off and "0xccc" in hl.on
    assert feed.events[-1]["type"] == "leaders" and feed.events[-1]["leaders"] == ["0xbbb", "0xccc"]
    assert c._q.get_nowait() == ("all", 7)  # rebalanced right away: drops the old leader's positions

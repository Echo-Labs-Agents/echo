"""Pool agents trade at the POOL_RISK tier's caps; own-funds agents keep the tier their deployer chose."""

from keeper.chain import Agent
from keeper.config import _risk
from keeper.copier import Copier
from keeper.sizing import Caps

CONS, BAL, DEGEN = Caps(2, 500, 300), Caps(5, 1000, 600), Caps(10, 2000, 1200)
TIERS = {0: CONS, 1: BAL, 2: DEGEN}


class Chain:
    def __init__(self, agents):
        self._a = agents
        self.calls = 0

    def agents(self):
        return [Agent(**{**a.__dict__}) for a in self._a]

    def tier_caps(self, r):
        self.calls += 1
        return TIERS[r]


class Modes:
    def __init__(self, m):
        self.m = m

    def get(self, i):
        return self.m.get(i, "pool")


def agent(i, risk):
    return Agent(id=i, deployer="0xd", status="Live", risk=risk, last_active_at=0, vault="0x" + "1" * 40,
                 name=f"a{i}", leaders=[], caps=TIERS[risk])


def copier(agents, modes, pool_risk):
    c = Copier.__new__(Copier)
    c.chain = Chain(agents)
    c.modes, c.pool_risk, c._tier_caps = Modes(modes), pool_risk, {}
    return c


def test_pool_agents_move_to_balanced_own_agents_keep_their_tier():
    c = copier([agent(1, 0), agent(2, 2), agent(3, 2), agent(5, 0)], {3: "own", 5: "own"}, 1)
    got = {a.id: a for a in c.chain.agents()}
    c._apply_pool_tier(got)
    assert got[1].caps == BAL and got[1].risk == 1      # pool, was Conservative
    assert got[2].caps == BAL and got[2].risk == 1      # pool, was Degen
    assert got[3].caps == DEGEN and got[3].risk == 2    # own funds: untouched
    assert got[5].caps == CONS and got[5].risk == 0


def test_tier_caps_read_once_and_off_switch():
    c = copier([agent(1, 0)], {}, 1)
    for _ in range(3):
        c._apply_pool_tier({a.id: a for a in c.chain.agents()})
    assert c.chain.calls == 1
    off = copier([agent(1, 0)], {}, None)
    got = {a.id: a for a in off.chain.agents()}
    off._apply_pool_tier(got)
    assert got[1].caps == CONS


def test_chain_failure_keeps_own_caps():
    c = copier([agent(1, 0)], {}, 1)
    c.chain.tier_caps = lambda r: (_ for _ in ()).throw(RuntimeError("rpc down"))
    got = {a.id: a for a in c.chain.agents()}
    c._apply_pool_tier(got)
    assert got[1].caps == CONS


def test_pool_risk_env_parsing():
    assert _risk("1") == 1 and _risk("0") == 0 and _risk("") is None and _risk("off") is None
    import pytest
    with pytest.raises(ValueError):
        _risk("3")


def test_pool_agents_deployed_after_the_cutoff_keep_the_tier_they_picked():
    from keeper.config import _id_or_all
    c = copier([agent(16, 0), agent(17, 2), agent(18, 0), agent(19, 2)], {19: "own"}, 1)
    c.pool_risk_until = 16
    got = {a.id: a for a in c.chain.agents()}
    c._apply_pool_tier(got)
    assert got[16].caps == BAL and got[16].risk == 1    # an old pool agent: still Balanced
    assert got[17].caps == DEGEN and got[17].risk == 2  # a new pool agent that picked Degen
    assert got[18].caps == CONS and got[18].risk == 0   # a new pool agent that picked Conservative
    assert got[19].caps == DEGEN                        # own funds: unchanged
    assert _id_or_all("16") == 16 and _id_or_all("all") is None and _id_or_all("") is None

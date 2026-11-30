import time
from types import SimpleNamespace

import pytest

from keeper.db import DB
from keeper.keystore import KeyStore, dec, enc, seal, unseal
from keeper.modes import Modes
from keeper import onboard as ob
from Crypto.PublicKey import RSA

# a throwaway RSA key made fresh for each test run, so no key material ever sits in the repo
_RSA = RSA.generate(2048)
PUB = _RSA.publickey().export_key().decode()
PRIV = _RSA.export_key().decode()
SECRET = "11" * 32
KEY = "0x" + "ab" * 32


def test_seal_and_enc_roundtrip():
    s = seal(PUB, KEY)
    assert KEY not in s and unseal(PRIV, s) == KEY
    with pytest.raises((ValueError, TypeError)):   # pycryptodome: TypeError "This is not a private key"
        unseal(PUB, s)                       # the server's public key can't open it
    assert dec(SECRET, enc(SECRET, KEY)) == KEY


def test_keystore_rejects_bad_secret(tmp_path):
    with pytest.raises(ValueError):
        KeyStore(DB(str(tmp_path / "t.db")), "abc", PUB)


class FakeEx:
    calls = []
    def __init__(self, acct, url, account_address=None): self.acct = acct
    def usd_transfer(self, usd, to): FakeEx.calls.append(("activate", to, usd)); return {"status": "ok"}
    def approve_agent(self, name): FakeEx.calls.append(("approve", name)); return {"status": "ok"}, "0x" + "cd" * 32
    def user_set_abstraction(self, addr, mode): FakeEx.calls.append(("manual", mode)); return {"status": "ok"}


class _K(str):
    def hex(self): return self[2:]   # like older HexBytes: no 0x


class FakeAcct:
    def __init__(self, key="0x" + "ab" * 32): self.key, self.address = _K(key), "0xacc" + key[-4:]
    @staticmethod
    def from_key(k): return FakeAcct(k)
    @staticmethod
    def create(): return FakeAcct()


def make(tmp_path, monkeypatch, float_usd=10.0):
    monkeypatch.setattr(ob, "Exchange", FakeEx)
    monkeypatch.setattr(ob, "Account", FakeAcct)
    monkeypatch.setattr(ob.time, "sleep", lambda s: None)
    FakeEx.calls = []
    db = DB(str(tmp_path / "t.db"))
    db.x("CREATE TABLE IF NOT EXISTS funding_plan (epoch INTEGER, agent_id INTEGER, amount_wei TEXT, tx TEXT, status TEXT)")
    keys, modes = KeyStore(db, SECRET, PUB), Modes(db)
    activated = []
    chain = SimpleNamespace(activate=lambda i, acct: activated.append((i, acct)) or "0xtx")
    hl = SimpleNamespace(url="", agent_keys={}, withdrawable=lambda a: float_usd)
    w = SimpleNamespace(keys={})
    o = ob.Onboarder(hl, chain, db, SimpleNamespace(broadcast=lambda e: None), keys, modes, "0x" + "01" * 32, w)
    return o, keys, modes, activated, hl, w


def agent(i, created=0):
    return SimpleNamespace(id=i, name=f"A{i}", status="Pending", vault="0x" + "0" * 40, created_at=created)


def test_pool_agent_set_up_and_key_wiped(tmp_path, monkeypatch):
    o, keys, modes, activated, hl, w = make(tmp_path, monkeypatch)
    assert o.run([agent(1)]) == [1]
    assert [c[0] for c in FakeEx.calls] == ["activate", "approve", "manual"]
    assert activated and modes.get(1) == "pool"
    assert not keys.has_usable(1)                       # only the sealed copy is left
    assert keys.sealed()[0]["agentId"] == 1
    assert hl.agent_keys                                 # trade key loaded for the copier
    assert not w.keys                                    # no withdrawals for pool agents


def test_own_agent_keeps_usable_key_for_withdrawals(tmp_path, monkeypatch):
    o, keys, modes, activated, hl, w = make(tmp_path, monkeypatch)
    modes.set_once(2, "own", 1)
    o.run([agent(2, created=int(time.time()))])         # mode already chosen: no need to wait
    assert keys.has_usable(2) and w.keys


def test_waits_for_funding_choice_after_deploy(tmp_path, monkeypatch):
    o, keys, modes, activated, hl, w = make(tmp_path, monkeypatch)
    assert o.run([agent(3, created=int(time.time()))]) == []
    assert not modes.is_set(3)                           # still free to pick own funds


def test_low_float_waits_and_resumes_without_repeating(tmp_path, monkeypatch):
    o, keys, modes, activated, hl, w = make(tmp_path, monkeypatch, float_usd=1.0)
    assert o.run([agent(4)]) == []                       # can't afford the $2 activation yet
    assert not activated
    hl.withdrawable = lambda a: 10.0
    o.run([agent(4)])
    assert [c[0] for c in FakeEx.calls].count("activate") == 1 and activated


def test_skips_live_agents(tmp_path, monkeypatch):
    o, *_ = make(tmp_path, monkeypatch)
    live = SimpleNamespace(id=5, name="x", status="Live", vault="0x" + "1" * 40, created_at=0)
    assert o.run([live]) == [] and not FakeEx.calls

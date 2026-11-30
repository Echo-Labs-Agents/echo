"""Paying x402 services on Base: the agent bridges a $3 float from Hyperliquid, then pays with EIP-3009.
Pool agents: Echo-approved services only, platform caps, no high-water-mark change."""

import json
import time
from types import SimpleNamespace

import pytest

from keeper import base as B
from keeper import x402 as X
from keeper.controls import Controls
from keeper.db import DB
from keeper.modes import Modes
from keeper.payments import Payments
from keeper.payments import validate as _validate

HOLDER = "0x" + "ab" * 20  # the wallet that holds agent 4 and signed its payment settings


def validate(raw, *a, **k):
    return {**_validate(raw, *a, **k), "owner": HOLDER}

ACCT = "0x" + "a1" * 20          # agent account = its address on Base too
SELLER = "0x" + "5e" * 20
URL = "https://api.basedata.test/v1/funding"
FWD_FEE = 0.2


class FakeHL:
    def __init__(self, chain, free=60.0, arrive=True):
        self.chain, self.free, self.arrive, self.bridged = chain, free, arrive, []
        self.info = SimpleNamespace(post=self._post, spot_meta=lambda: {"tokens": []})

    def _post(self, path, body):
        if path == "/exchange" and body["action"]["type"] == "sendToEvmWithData":
            a = body["action"]
            self.bridged.append(a)
            self.free -= float(a["amount"])
            if self.arrive:
                self.chain[a["destinationRecipient"].lower()] = self.chain.get(a["destinationRecipient"].lower(), 0) + float(a["amount"]) - FWD_FEE
            return {"status": "ok", "response": {"type": "default"}}
        if body.get("type") == "userRole":
            return {"role": "user"}
        return []

    def withdrawable(self, a):
        return self.free

    def book(self, a):
        return SimpleNamespace(account_value=self.free + 40, positions={})


def make(tmp_path, mode="own", free=60.0, arrive=True, policy=None, pool=None, float_usd=0.0):
    db = DB(str(tmp_path / "b.db"))
    chain = {ACCT: float_usd}
    hl = FakeHL(chain, free=free, arrive=arrive)

    def rpc(method, params):
        holder = "0x" + params[0]["data"][-40:]
        return hex(int(round(chain.get(holder, 0) * 1e6)))

    rail = B.BaseRail(hl, "https://base.test", False, sign_bridge=lambda k, a: {"r": k, "s": "x", "v": 27},
                      sign_3009=lambda k, typed: "0xsig:" + k, address_of=lambda k: k, rpc=rpc)
    rail.wait_s, rail.poll_s = 0.05, 0.01
    sales = []

    def get(url, headers=None):
        req = {"scheme": "exact", "network": "eip155:8453", "asset": B.BASE_USDC, "amount": "50000",
               "payTo": SELLER, "maxTimeoutSeconds": 60, "extra": {"name": "USD Coin", "version": "2"}}
        pay = (headers or {}).get("PAYMENT-SIGNATURE")
        if not pay:
            body = {"x402Version": 2, "accepts": [req], "resource": {"url": url, "description": "funding rates"}}
            return 402, {"PAYMENT-REQUIRED": X.b64(body)}, json.dumps(body).encode()
        p = X.unb64(pay)
        auth = p["payload"]["authorization"]
        assert p["payload"]["signature"] == "0xsig:" + ACCT and auth["to"] == SELLER and auth["value"] == "50000"
        assert chain.get(ACCT, 0) >= 0.05
        chain[ACCT] -= 0.05
        sales.append(auth)
        return 200, {}, b'{"funding":{"ETH":0.0001}}'

    payments, modes, controls = Payments(db), Modes(db), Controls(db)
    modes.set_once(4, mode, 1)
    db.ensure_agent(4)
    db.set_agent(4, hwm_usd=100.0)
    pol = policy or {"enabled": True, "dailyUsd": 0.5, "perPaymentUsd": 0.05, "keepUsd": 10,
                     "services": [{"origin": "https://api.basedata.test", "payTo": SELLER}]}
    payments.save_policy(4, validate(pol), 1)
    payer = X.Payer(hl, db, SimpleNamespace(broadcast=lambda e: None), payments, controls, modes,
                    lambda agent: ACCT, False, False, get=get, base=rail, topup_usd=3.0, pool=pool)
    return SimpleNamespace(db=db, hl=hl, chain=chain, payer=payer, payments=payments, sales=sales,
                           agent=SimpleNamespace(id=4, name="cat01", vault=ACCT, deployer=HOLDER))


def test_bridges_a_float_then_pays_on_base(tmp_path):
    t = make(tmp_path)
    out = t.payer.pay(t.agent, URL)
    assert out["status"] == 200 and out["rail"] == "base" and out["paidUsd"] == 0.05
    assert len(t.hl.bridged) == 1
    a = t.hl.bridged[0]
    assert a["destinationChainId"] == 6 and a["destinationRecipient"] == ACCT and a["amount"] == "3" and a["data"] == "0x"
    assert a["sourceDex"] == "" and a["addressEncoding"] == "hex" and a["gasLimit"] == 200000
    assert t.chain[ACCT] == pytest.approx(3 - FWD_FEE - 0.05)
    statuses = [l["status"] for l in t.payments.log(4)]
    assert statuses == ["paid", "bridged"]
    assert t.db.agent(4)["hwm_usd"] == pytest.approx(97.0)     # the $3 float left Hyperliquid; spending it doesn't double count
    assert t.payments.spent_today(4) == pytest.approx(0.05)    # moving the float isn't spending


def test_existing_float_pays_without_bridging(tmp_path):
    t = make(tmp_path, float_usd=1.0)
    t.payer.pay(t.agent, URL)
    assert t.hl.bridged == [] and t.chain[ACCT] == pytest.approx(0.95)


def test_slow_bridge_asks_to_retry_then_uses_the_float(tmp_path):
    t = make(tmp_path, arrive=False)
    with pytest.raises(ValueError, match="try again"):
        t.payer.pay(t.agent, URL)
    t.chain[ACCT] = 2.8                                          # landed meanwhile
    out = t.payer.pay(t.agent, URL)
    assert out["status"] == 200 and len(t.hl.bridged) == 1


def test_topup_limits(tmp_path):
    t = make(tmp_path, free=12.0)                                # $12 free, keep $10: a $3 top-up would dip below
    with pytest.raises(ValueError, match="for trading"):
        t.payer.pay(t.agent, URL)
    assert t.hl.bridged == []
    t2 = make(tmp_path / "x", arrive=False)
    (tmp_path / "x").mkdir(exist_ok=True)
    for _ in range(2):
        with pytest.raises(ValueError, match="try again"):
            t2.payer.pay(t2.agent, URL)
    with pytest.raises(ValueError, match="twice today"):
        t2.payer.pay(t2.agent, URL)


def test_pool_agents_need_the_flag_and_the_curated_list(tmp_path):
    t = make(tmp_path, mode="pool")
    with pytest.raises(ValueError, match="pool agents can't pay"):
        t.payer.pay(t.agent, URL)
    curated = [{"origin": "https://api.basedata.test", "payTo": SELLER}]
    t.payer.pool = {"enabled": True, "dailyUsd": 0.25, "perPaymentUsd": 0.05, "services": curated}
    out = t.payer.pay(t.agent, URL)
    assert out["status"] == 200
    assert t.db.agent(4)["hwm_usd"] == 100.0                     # treasury money: refilling it never counts as profit
    t.payer.pool["services"] = []                                # no longer approved by Echo
    with pytest.raises(ValueError, match="isn't approved"):
        t.payer.pay(t.agent, URL)


def test_pool_policy_validation():
    curated = [{"origin": "https://api.basedata.test", "payTo": SELLER}]
    ok = validate({"enabled": True, "dailyUsd": 0.25, "perPaymentUsd": 0.05,
                   "services": [{"origin": "https://api.basedata.test/x", "payTo": SELLER}]}, 0.25, 0.05, curated)
    assert ok["services"][0]["origin"] == "https://api.basedata.test"
    with pytest.raises(ValueError, match="approved list"):
        validate({"services": [{"origin": "https://me.evil", "payTo": "0x" + "66" * 20}]}, 0.25, 0.05, curated)
    with pytest.raises(ValueError, match="daily budget"):
        validate({"dailyUsd": 1}, 0.25, 0.05, curated)


def test_prefers_hyperliquid_when_offered():
    hl_req = {"scheme": "exact", "network": "hyperliquid:mainnet", "asset": "USDC:0x1", "amount": "0.01", "payTo": SELLER}
    base_req = {"scheme": "exact", "network": "eip155:8453", "asset": B.BASE_USDC, "amount": "10000", "payTo": SELLER}
    assert X.pick_payable({"accepts": [base_req, hl_req]}, False, True)[0] == "hl"
    assert X.pick_payable({"accepts": [base_req]}, False, True)[0] == "base"
    with pytest.raises(ValueError):
        X.pick_payable({"accepts": [base_req]}, False, False)


def test_eip3009_payload_shape():
    req = {"scheme": "exact", "network": "eip155:8453", "asset": B.BASE_USDC, "amount": "50000", "payTo": SELLER,
           "maxTimeoutSeconds": 60, "extra": {"name": "USD Coin", "version": "2"}}
    auth = B.authorization(ACCT, req, 1_000_000)
    typed = B.eip3009_typed(auth, req)
    assert typed["domain"] == {"name": "USD Coin", "version": "2", "chainId": 8453, "verifyingContract": B.BASE_USDC}
    assert typed["message"]["value"] == 50000 and typed["message"]["validBefore"] == 1_000_060
    assert len(auth["nonce"]) == 66 and auth["from"] == ACCT
    assert B.bridge_action(ACCT, 3.5, False, 1)["amount"] == "3.5"
    assert B.bridge_action(ACCT, 10, False, 1)["amount"] == "10"

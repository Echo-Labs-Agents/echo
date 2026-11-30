"""A full x402 loop: an Echo agent pays Echo's paid endpoint, with fake signing and a fake Hyperliquid."""

import base64
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from keeper.controls import Controls
from keeper.db import DB
from keeper.modes import Modes
from keeper.payments import Payments
from keeper.payments import validate as _validate

HOLDER = "0x" + "ab" * 20  # the wallet that holds agent 4 and signed its payment settings


def validate(raw, *a, **k):
    return {**_validate(raw, *a, **k), "owner": HOLDER}
from keeper import x402 as X

BUYBACK = "0x" + "bb" * 20
AGENT_ACCT = "0x" + "a1" * 20
USDC = "USDC:0x6d1e7cde53ba9467b783cb7c530ce054"


def fake_sign(key, action):            # "key" is the address in this fake
    return {"r": key, "s": json.dumps(action, sort_keys=True), "v": 27}


def fake_recover(action, sig):
    return sig["r"] if json.dumps(action, sort_keys=True) == sig["s"] else "0x" + "00" * 20


class FakeInfo:
    def __init__(self):
        self.posts = []

    def spot_meta(self):
        return {"tokens": [{"name": "USDC", "index": 0, "tokenId": USDC.split(":")[1]}]}

    missing: set = set()

    def post(self, path, body):
        self.posts.append((path, body))
        if body.get("type") == "userRole":
            return {"role": "missing" if body["user"].lower() in self.missing else "user"}
        return []


class FakeHL:
    def __init__(self, free=60.0, equity=120.0):
        self.info, self.free, self.equity = FakeInfo(), free, equity

    def withdrawable(self, a):
        return self.free

    def spot_balance(self, a, c):
        return 0.0

    def book(self, a):
        return SimpleNamespace(account_value=self.equity, positions={})


class FakeFeed:
    def __init__(self):
        self.events = []

    def broadcast(self, e):
        self.events.append(e)


class FakeChain:
    def __init__(self, bal=0):
        self.bal = bal

    def erc20_balance(self, token, holder):
        return int(self.bal * 1e18)


def setup(tmp_path, free=60.0, policy=None, settle_ok=True):
    db = DB(str(tmp_path / "x.db"))
    hl, feed = FakeHL(free=free), FakeFeed()
    settled = []
    server = X.X402Server(hl, db, FakeChain(), BUYBACK, False, "0xecho", recover=fake_recover,
                          recover_personal=lambda text, sig: sig,
                          settle=lambda a, s: (fake_recover(a, s) == AGENT_ACCT and settle_ok and not settled.append(a)), base_url="https://keeper.test")

    def get(url, headers=None):
        code, extra, body = server.handle(url.split("keeper.test", 1)[1], headers or {})
        return code, {k.upper(): v for k, v in extra.items()}, body

    payments, modes, controls = Payments(db), Modes(db), Controls(db)
    modes.set_once(4, "own", 1)
    db.ensure_agent(4)
    db.set_agent(4, hwm_usd=100.0)
    payments.save_policy(4, validate(policy or {"enabled": True, "dailyUsd": 0.5, "perPaymentUsd": 0.05,
                                                "services": [{"origin": "https://keeper.test", "payTo": BUYBACK}]}), 1)
    payer = X.Payer(hl, db, feed, payments, controls, modes, lambda agent: AGENT_ACCT if agent.vault == AGENT_ACCT else None,
                    False, False, get=get, sign=fake_sign)
    agent = SimpleNamespace(id=4, name="cat01", vault=AGENT_ACCT, deployer=HOLDER)
    return SimpleNamespace(db=db, hl=hl, feed=feed, server=server, get=get, payer=payer, payments=payments,
                           agent=agent, settled=settled)


def test_unpaid_request_gets_402_with_requirements(tmp_path):
    t = setup(tmp_path)
    code, hdrs, body = t.get("https://keeper.test/x402/ping")
    assert code == 402
    req = X.unb64(hdrs["PAYMENT-REQUIRED"])
    a = req["accepts"][0]
    assert req["x402Version"] == 2 and a["scheme"] == "exact" and a["network"] == "hyperliquid:mainnet"
    assert a["asset"] == USDC and a["amount"] == "0.01" and a["payTo"] == BUYBACK
    assert a["extra"]["destinationDex"] == ""


def test_agent_pays_and_gets_the_data(tmp_path):
    t = setup(tmp_path)
    out = t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert out["status"] == 200 and out["paidUsd"] == 0.01 and json.loads(out["body"])["ok"]
    assert len(t.settled) == 1
    act = t.settled[0]
    assert act["type"] == "sendAsset" and act["destination"] == BUYBACK and act["amount"] == "0.01"
    assert act["sourceDex"] == "" and act["destinationDex"] == "" and act["signatureChainId"] == "0x3e7"
    assert t.payments.spent_today(4) == pytest.approx(0.01)
    assert t.db.agent(4)["hwm_usd"] == pytest.approx(99.99)          # an outflow, not a trading loss
    assert t.feed.events[-1]["type"] == "paid" and t.feed.events[-1]["service"] == "keeper.test"
    assert t.payments.log(4)[0]["status"] == "paid"


def test_policy_refusals_never_sign(tmp_path):
    t = setup(tmp_path, policy={"enabled": True, "dailyUsd": 0.5, "perPaymentUsd": 0.01,
                                "services": [{"origin": "https://keeper.test", "payTo": BUYBACK}]})
    t.db.x("INSERT INTO leaders(address, score, slipping, body, updated) VALUES (?,?,?,?,?)",
           ("0x" + "77" * 20, 90, 0, json.dumps({"address": "0x" + "77" * 20, "score": 90}), int(time.time())))
    with pytest.raises(ValueError, match="per-payment"):
        t.payer.pay(t.agent, "https://keeper.test/x402/leader/0x" + "77" * 20)   # $0.05 > $0.01 max
    assert t.settled == [] and t.payments.log(4)[0]["status"] == "refused"


def test_unapproved_service_and_changed_payto(tmp_path):
    t = setup(tmp_path, policy={"enabled": True, "services": [{"origin": "https://keeper.test", "payTo": "0x" + "cc" * 20}]})
    with pytest.raises(ValueError, match="pay-to address changed"):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.payments.service(4, "https://keeper.test")["suspended"] == "pay-to address changed"
    assert t.settled == []


def test_keep_for_trading_floor(tmp_path):
    t = setup(tmp_path, free=10.005)
    with pytest.raises(ValueError, match="for trading"):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")


def test_pool_agent_or_missing_key_cannot_pay(tmp_path):
    t = setup(tmp_path)
    with pytest.raises(ValueError, match="pool agents can't pay"):
        t.payer.pay(SimpleNamespace(id=1, name="mew", vault="0x" + "99" * 20, deployer=HOLDER), "https://keeper.test/x402/ping")
    t.payer.modes.set_once(5, "own", 1)
    with pytest.raises(ValueError, match="switched on"):
        t.payer.pay(SimpleNamespace(id=5, name="x", vault="0x" + "98" * 20, deployer=HOLDER), "https://keeper.test/x402/ping")


def _payment(t, action_overrides=None, now_ms=None):
    code, hdrs, _ = t.get("https://keeper.test/x402/ping")
    req = X.unb64(hdrs["PAYMENT-REQUIRED"])["accepts"][0]
    action = {"destination": req["payTo"], "sourceDex": "", "destinationDex": "", "token": req["asset"],
              "amount": req["amount"], "nonce": now_ms or int(time.time() * 1000), **(action_overrides or {})}
    sig = fake_sign(AGENT_ACCT, X.full_action(action, False))
    return {"x402Version": 2, "accepted": req, "payload": {"signature": sig, "action": action}}


def test_server_rejects_tampering_expiry_and_replay(tmp_path):
    t = setup(tmp_path)
    ok = _payment(t)
    code, _, _ = t.get("https://keeper.test/x402/ping", {"PAYMENT-SIGNATURE": X.b64(ok)})
    assert code == 200
    code, hdrs, _ = t.get("https://keeper.test/x402/ping", {"PAYMENT-SIGNATURE": X.b64(ok)})
    assert code == 402 and "already used" in X.unb64(hdrs["PAYMENT-REQUIRED"])["error"]
    for change, why in (({"amount": "0.001"}, "wrong amount"), ({"destination": "0x" + "cc" * 20}, "wrong recipient"),
                        ({"token": "HYPE:0x1"}, "wrong token")):
        p = _payment(t, change)
        code, hdrs, _ = t.get("https://keeper.test/x402/ping", {"PAYMENT-SIGNATURE": X.b64(p)})
        assert code == 402 and why in X.unb64(hdrs["PAYMENT-REQUIRED"])["error"]
    old = _payment(t, now_ms=int(time.time() * 1000) - 10 * 60 * 1000)
    code, hdrs, _ = t.get("https://keeper.test/x402/ping", {"PAYMENT-SIGNATURE": X.b64(old)})
    assert code == 402 and "expired" in X.unb64(hdrs["PAYMENT-REQUIRED"])["error"]
    forged = _payment(t)
    forged["payload"]["action"]["nonce"] += 1                      # signature no longer matches
    code, _, _ = t.get("https://keeper.test/x402/ping", {"PAYMENT-SIGNATURE": X.b64(forged)})
    assert code == 402
    assert len(t.settled) == 1


def test_failed_settlement_is_not_a_sale(tmp_path):
    t = setup(tmp_path, settle_ok=False)
    with pytest.raises(ValueError, match="after payment"):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.payments.log(4)[0]["status"] == "failed"
    assert t.db.q("SELECT COUNT(*) AS n FROM x402_sales")[0]["n"] == 0


def test_holder_perks(tmp_path):
    assert X.price_for("signals", 0) == Decimal("0.01")
    assert X.price_for("leader", 1_000_000) == Decimal("0.025")
    assert X.price_for("signals", 1_000_000) == Decimal("0.005")
    assert X.price_for("signals", 5_000_000) == 0 and X.price_for("ping", 9e9) == Decimal("0.01")
    t = setup(tmp_path)
    t.server.chain = FakeChain(bal=6_000_000)
    holder = "0x" + "e1" * 20
    hdr = {"X-Echo-Holder": X.b64({"address": holder, "time": int(time.time() * 1000), "signature": holder})}
    code, _, body = t.get("https://keeper.test/x402/signals", hdr)
    assert code == 200 and "fills" in json.loads(body)             # free for 5M+ holders
    code, _, _ = t.get("https://keeper.test/x402/signals", hdr)
    assert code == 429                                              # free tier: one call per 10s
    bad = {"X-Echo-Holder": X.b64({"address": holder, "time": int(time.time() * 1000), "signature": "0xnotme"})}
    code, _, _ = t.get("https://keeper.test/x402/signals", bad)
    assert code == 402                                              # unproven holding pays full price


def test_unknown_leader_is_404_not_charged(tmp_path):
    t = setup(tmp_path)
    code, _, _ = t.get("https://keeper.test/x402/leader/0x" + "12" * 20)
    assert code == 404
    assert t.server.handle("/x402/nope", {}) is None


def test_refuses_new_hyperliquid_accounts_to_avoid_the_1_dollar_fee(tmp_path):
    t = setup(tmp_path)
    t.hl.info.missing = {BUYBACK}
    with pytest.raises(ValueError, match="extra \\$1"):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.settled == [] and t.payments.log(4)[0]["status"] == "refused"
    assert t.payer.probe("https://keeper.test/x402/ping")["payToExists"] is False


def test_settlement_tx_from_payment_response():
    from keeper.x402 import b64, settlement_tx
    tx = "0x" + "ab" * 32
    assert settlement_tx({"payment-response": b64({"success": True, "transaction": tx, "network": "eip155:8453"})}) == tx
    assert settlement_tx({"X-PAYMENT-RESPONSE": b64({"transaction": tx})}) == tx
    assert settlement_tx({"PAYMENT-RESPONSE": b64({"transaction": "not-a-hash"})}) == ""
    assert settlement_tx({"PAYMENT-RESPONSE": "%%%junk"}) == ""
    assert settlement_tx({}) == ""


def test_seller_takes_no_money_when_it_cannot_build_the_answer(tmp_path):
    t = setup(tmp_path)
    def boom(kind, arg):
        raise ValueError("Hyperliquid info is down")
    t.server.resource = boom
    with pytest.raises(ValueError):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.settled == []  # the transfer was never submitted


def test_sales_summary_counts_what_echo_sold(tmp_path):
    t = setup(tmp_path)
    assert t.server.public() == {"count": 0, "usd": 0.0}
    t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.server.public() == {"count": 1, "usd": 0.01}


def test_keeper_fetches_nothing_for_unapproved_services_or_when_payments_are_off(tmp_path):
    t = setup(tmp_path)
    fetched = []
    t.payer.get = lambda url, headers=None: (fetched.append(url) or (200, {}, b"hi"))
    with pytest.raises(ValueError, match="isn't approved"):
        t.payer.pay(t.agent, "https://example.com/anything")
    t.payments.save_policy(4, validate({"enabled": False, "services": [{"origin": "https://keeper.test", "payTo": BUYBACK}]}), 2)
    with pytest.raises(ValueError, match="payments are off"):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert fetched == []


def test_settled_payment_whose_service_then_fails_is_booked_as_money_out(tmp_path):
    t = setup(tmp_path)
    real_get = t.get
    sent = {}
    def get(url, headers=None):
        if headers:                              # the paid retry: the transfer settles, then the service errors
            sent["nonce"] = X.unb64(headers["PAYMENT-SIGNATURE"])["payload"]["action"]["nonce"]
            return 500, {}, b"boom"
        return real_get(url, headers)
    t.payer.get = get
    t.hl.info.post = lambda path, body: ([{"delta": {"type": "send", "nonce": sent["nonce"]}}]
                                         if body.get("type") == "userNonFundingLedgerUpdates" else {"role": "user"})
    with pytest.raises(ValueError, match="answered 500"):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.db.agent(4)["hwm_usd"] == pytest.approx(99.99)       # the $0.01 left the agent: not a trading loss
    assert t.payments.log(4)[0]["detail"].startswith("paid, but the service failed")


def test_unsettled_payment_whose_service_fails_changes_nothing(tmp_path):
    t = setup(tmp_path)
    real_get = t.get
    t.payer.get = lambda url, headers=None: (500, {}, b"boom") if headers else real_get(url, headers)
    with pytest.raises(ValueError):
        t.payer.pay(t.agent, "https://keeper.test/x402/ping")
    assert t.db.agent(4)["hwm_usd"] == 100.0


def test_seller_settle_error_is_not_a_sale(tmp_path):
    t = setup(tmp_path)
    def boom(a, s):
        raise ConnectionError("hyperliquid down")
    t.server.settle = boom
    code, _, _ = t.server.handle("/x402/ping", {"PAYMENT-SIGNATURE": X.b64(_payment(t))})
    assert code == 402 and t.server.public()["count"] == 0


def test_base_usdc_is_signed_with_the_token_contracts_own_domain():
    from keeper.base import BASE_USDC, eip3009_typed
    req = {"asset": BASE_USDC, "payTo": "0x" + "ab" * 20, "amount": "5000", "extra": {"name": "USDC", "version": "1"}}
    d = eip3009_typed({"from": "0x" + "cd" * 20, "to": req["payTo"], "value": "5000", "validAfter": "0",
                       "validBefore": "9", "nonce": "0x" + "00" * 32}, req)["domain"]
    assert (d["name"], d["version"], d["chainId"]) == ("USD Coin", "2", 8453)

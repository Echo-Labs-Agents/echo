import time

import pytest

from keeper.db import DB
from keeper.payments import (BETA_MAX_DAILY_USD, Payments, check_payment, origin_of, policy_message, safe_host,
                             session_message, validate)

PAY_TO = "0x" + "ab" * 20


def pol(**kw):
    p = validate({"enabled": True, "dailyUsd": 0.5, "perPaymentUsd": 0.05, "keepUsd": 10,
                  "services": [{"origin": "https://api.example.com/x", "payTo": PAY_TO}]})
    p.update(kw)
    return p


def svc(**kw):
    return {"origin": "https://api.example.com", "payTo": PAY_TO, "suspended": None, **kw}


def test_validate_defaults_and_caps():
    p = validate({})
    assert p["enabled"] is False and p["dailyUsd"] == 0.5 and p["perPaymentUsd"] == 0.05 and p["services"] == []
    with pytest.raises(ValueError, match="daily budget"):
        validate({"dailyUsd": BETA_MAX_DAILY_USD + 1})
    with pytest.raises(ValueError, match="per-payment"):
        validate({"perPaymentUsd": 2})
    with pytest.raises(ValueError, match="more than the daily"):
        validate({"dailyUsd": 0.1, "perPaymentUsd": 0.5})
    with pytest.raises(ValueError, match="up to 3"):
        validate({"services": [{"origin": f"https://s{i}.com", "payTo": PAY_TO} for i in range(4)]})


def test_origins_and_payto():
    assert origin_of("https://API.Example.com/path?q=1") == "https://api.example.com"
    assert origin_of("https://x.com:8443/a") == "https://x.com:8443"
    for bad in ("http://x.com", "ftp://x.com", "https://user:pw@x.com", "javascript:alert(1)", ""):
        with pytest.raises(ValueError):
            origin_of(bad)
    with pytest.raises(ValueError, match="pay-to"):
        validate({"services": [{"origin": "https://x.com", "payTo": "nope"}]})
    p = validate({"services": [{"url": "https://x.com/a", "payTo": PAY_TO.upper().replace("0X", "0x")},
                               {"url": "https://x.com/b", "payTo": PAY_TO}]})
    assert p["services"] == [{"origin": "https://x.com", "payTo": PAY_TO}]  # one per site, lowercase


def test_check_payment_rules():
    ok = dict(amount=0.05, spent_today=0.0, free_usd=50, equity=100, pay_to=PAY_TO, service=svc())
    check_payment(pol(), **ok)
    cases = [
        (pol(enabled=False), {}, "off"),
        (pol(), {"service": None}, "isn't approved"),
        (pol(), {"service": svc(suspended="3 paid calls failed")}, "suspended"),
        (pol(), {"pay_to": "0x" + "cd" * 20}, "different address"),
        (pol(), {"amount": 0.06}, "per-payment"),
        (pol(), {"spent_today": 0.46}, "budget"),
        (pol(), {"equity": 5.0, "free_usd": 50}, "budget"),        # 5% of $5 equity = $0.25 a day... spent 0
        (pol(), {"free_usd": 10.04}, "for trading"),
    ]
    for p, change, why in cases:
        args = {**ok, **change}
        if why == "budget" and "equity" in change:
            args["spent_today"] = 0.21
        with pytest.raises(ValueError, match=why):
            check_payment(p, **args)


def test_messages_are_stable():
    assert policy_message(7, '{"a":1}', 123) == 'Echo Labs: set payments for agent #7\n\n{"a":1}\n\nTime: 123'
    assert "agent #7" in session_message(7, 999) and "until 999" in session_message(7, 999)


def test_safe_host_blocks_private_addresses():
    for host in ("localhost", "127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1"):
        assert not safe_host(host), host


def test_store_budget_suspension_sessions(tmp_path):
    db = DB(str(tmp_path / "p.db"))
    pay = Payments(db)
    pay.save_policy(7, pol(), 1000)
    assert pay.signed_ms(7) == 1000 and pay.policy(7)["enabled"]
    s = pay.service(7, "https://api.example.com")
    assert s["payTo"] == PAY_TO and not s["suspended"]
    pid = pay.record(7, "https://api.example.com/x", "https://api.example.com", 0.05, PAY_TO, "pending")
    pay.update(pid, "paid")
    pay.record(7, "u", "https://api.example.com", 0.05, PAY_TO, "failed")
    pay.record(7, "u", "https://api.example.com", 0.40, PAY_TO, "refused")   # refused never counts
    assert pay.spent_today(7) == pytest.approx(0.10)
    assert pay.spent_today(7, now=time.time() + 86400) == 0      # new UTC day
    for _ in range(3):
        pay.failed(7, "https://api.example.com")
    assert pay.service(7, "https://api.example.com")["suspended"] == "3 paid calls failed"
    pay.save_policy(7, pol(), 2000)                                 # approving again clears it
    assert pay.service(7, "https://api.example.com")["suspended"] is None
    pay.save_policy(7, pol(services=[]), 3000)                      # dropped from the policy
    assert pay.service(7, "https://api.example.com") is None
    pay.add_session(7, int(time.time() * 1000) + 60_000, "0xsig")
    assert pay.has_session(7, "0xsig") and not pay.has_session(7, "0xother") and not pay.has_session(8, "0xsig")
    pub = pay.public(7, equity=4.0)
    assert pub["dailyEffectiveUsd"] == 0.2 and pub["spentTodayUsd"] == 0.1 and len(pub["log"]) == 3


def test_log_keeps_settlement_tx(tmp_path):
    p = Payments(DB(str(tmp_path / "t.db")))
    Payments(p.db)  # re-opening must not fail on the added column
    pid = p.record(4, "https://x.example/a", "https://x.example", 0.005, "0x" + "1" * 40, "pending", "Base")
    p.update(pid, "paid", "Base", "0x" + "cd" * 32)
    p.update(pid, "paid", "Base")  # a later update without a tx keeps it
    row = p.log(4)[0]
    assert row["status"] == "paid" and row["tx"] == "0x" + "cd" * 32 and row["payTo"] == "0x" + "1" * 40


def test_history_across_agents_newest_first(tmp_path):
    p = Payments(DB(str(tmp_path / "h.db")))
    p.record(4, "https://a.example/x", "https://a.example", 0.01, "0x" + "2" * 40, "paid")
    p.record(7, "", "base", 3, "0x" + "3" * 40, "bridged", "float on Base: $2.80")
    h = p.history()
    assert [x["agentId"] for x in h] == [7, 4] and h[0]["status"] == "bridged" and h[1]["usd"] == 0.01

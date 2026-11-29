from keeper.deposits import inflows

AGENT = "0x88e1c3d6898783ac41b5ba4b0a04a06217b74f97"
FUNDING = "0xbb6297bd6f2e25c0b4c9ffe5247c55c8ff880ff5"
DEPLOYER = "0x1b648e029ea0f71fdde7278a72c7cea2cfab6e39"


def u(t, **delta):
    return {"time": t, "hash": "0x" + "0" * 64, "delta": delta}


def test_deployer_send_counts():
    ups = [u(1, type="send", user=DEPLOYER, destination=AGENT, token="USDC", amount="25.0", usdcValue="25.0", fee="0.0")]
    assert inflows(ups, AGENT, {FUNDING}) == [(1, 25.0, f"send from {DEPLOYER}")]


def test_legacy_internal_transfer_counts():
    ups = [u(2, type="internalTransfer", usdc="40.0", user=DEPLOYER, destination=AGENT, fee="0.0")]
    assert inflows(ups, AGENT, {FUNDING})[0][1] == 40.0


def test_bridge_deposit_counts():
    assert inflows([u(3, type="deposit", usdc="100.0")], AGENT, {FUNDING})[0][1] == 100.0


def test_funding_wallet_excluded():
    ups = [u(4, type="internalTransfer", usdc="2.0", user=FUNDING, destination=AGENT, fee="1.0"),
           u(5, type="send", user=FUNDING, destination=AGENT, token="USDC", amount="12.5", usdcValue="12.5")]
    assert inflows(ups, AGENT, {FUNDING}) == []


def test_outflows_and_internal_moves_ignored():
    ups = [u(6, type="send", user=AGENT, destination=FUNDING, token="USDC", amount="10.0", usdcValue="10.0"),
           u(7, type="accountClassTransfer", usdc="5.0", toPerp=True),
           u(8, type="withdraw", usdc="3.0", fee="1.0")]
    assert inflows(ups, AGENT, {FUNDING}) == []


def test_case_insensitive_addresses():
    ups = [u(9, type="send", user=DEPLOYER.upper().replace("0X", "0x"), destination=AGENT.upper().replace("0X", "0x"),
             token="USDC", amount="7", usdcValue="7")]
    assert inflows(ups, AGENT, {FUNDING})[0][1] == 7.0


def test_unpriced_token_skipped_priced_token_counts():
    ups = [u(10, type="spotTransfer", user=DEPLOYER, destination=AGENT, token="PURR", amount="100"),
           u(11, type="spotTransfer", user=DEPLOYER, destination=AGENT, token="HYPE", amount="1", usdcValue="63.5")]
    assert [x[1] for x in inflows(ups, AGENT, {FUNDING})] == [63.5]


def test_real_hyperevm_core_deposit_wallet_record():
    # exact ledger entry from agent 1 after CoreDepositWallet.deposit on HyperEVM (Nov 28 2026)
    ups = [{"time": 1795849152607, "delta": {"type": "internalTransfer", "usdc": "2.0", "user": FUNDING,
                                              "destination": AGENT, "fee": "1.0"}},
           {"time": 1795850784438, "delta": {"type": "send", "user": "0x6b9e773128f453f5c2c60935ee2de2cbc5390a24",
                                              "destination": AGENT, "sourceDex": "spot", "destinationDex": "",
                                              "token": "USDC", "amount": "25.2", "usdcValue": "25.2", "fee": "0.0"}}]
    assert [(t, usd) for t, usd, _ in inflows(ups, AGENT, {FUNDING})] == [(1795850784438, 25.2)]


def test_pool_inflows_counts_payouts_not_activation():
    from keeper.deposits import pool_inflows
    ups = [{"time": 1, "delta": {"type": "internalTransfer", "usdc": "2.0", "user": FUNDING, "destination": AGENT, "fee": "1.0"}},
           {"time": 2, "delta": {"type": "send", "user": FUNDING, "destination": AGENT, "token": "USDC", "amount": "31.2", "usdcValue": "31.2"}},
           {"time": 3, "delta": {"type": "send", "user": DEPLOYER, "destination": AGENT, "token": "USDC", "amount": "25", "usdcValue": "25"}},
           {"time": 4, "delta": {"type": "send", "user": AGENT, "destination": FUNDING, "token": "USDC", "amount": "5", "usdcValue": "5"}}]
    assert pool_inflows(ups, AGENT, {FUNDING}) == [(2, 31.2)]


def test_watcher_totals_pool_payouts_once(tmp_path):
    from types import SimpleNamespace as NS
    from keeper.db import DB
    from keeper.deposits import DepositWatcher
    ledger = [{"time": 10, "delta": {"type": "send", "user": FUNDING, "destination": AGENT, "token": "USDC", "amount": "31.2", "usdcValue": "31.2"}}]
    hl = NS(info=NS(post=lambda path, body: [u for u in ledger if u["time"] >= body["startTime"]]))
    feed = NS(broadcast=lambda e: None)
    db = DB(str(tmp_path / "d.db"))
    w = DepositWatcher(hl, db, feed, FUNDING)
    w.check({1: AGENT}); w.check({1: AGENT})
    st = db.agent(1)
    assert st["pool_usd"] == 31.2 and st["pool_count"] == 1 and st["pool_last_ms"] == 10
    ledger.append({"time": 20, "delta": {"type": "send", "user": FUNDING, "destination": AGENT, "token": "USDC", "amount": "12.5", "usdcValue": "12.5"}})
    w.check({1: AGENT})
    st = db.agent(1)
    assert st["pool_usd"] == 43.7 and st["pool_count"] == 2 and st["hwm_usd"] is None  # never counted as a deposit

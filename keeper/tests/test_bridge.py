import pytest

from keeper.bridge import BridgeError, check_route

ME = "0x1111111111111111111111111111111111111111"
E18 = 10**18


def route(value=E18, out=int(0.995 * E18), protocol="relay", seconds=60, frm=ME, **kw):
    r = {
        "tx": {"to": "0x2222222222222222222222222222222222222222", "data": "0xabcdef", "value": str(value), "from": frm},
        "amountOut": str(out),
        "route": [{"action": "bridge", "protocol": protocol}],
        "bridgingEstimates": [{"estimatedSeconds": seconds}],
    }
    r.update(kw)
    return r


def test_good_route():
    info = check_route(route(), ME, E18, 2 * E18, 100)
    assert info["fee_bps"] == 50 and info["protocol"] == "relay"


def test_rejects_canonical_bridge():
    with pytest.raises(BridgeError, match="canonical"):
        check_route(route(protocol="arbitrum-native"), ME, E18, 2 * E18, 100)


def test_rejects_slow_route():
    with pytest.raises(BridgeError, match="too slow"):
        check_route(route(seconds=5 * 86400), ME, E18, 2 * E18, 100)


def test_rejects_high_fee():
    with pytest.raises(BridgeError, match="fee"):
        check_route(route(out=int(0.97 * E18)), ME, E18, 2 * E18, 100)


def test_extra_native_fee_counts_toward_cap():
    # Enso adds 2% on top of amountIn as tx.value: that's part of the cost
    with pytest.raises(BridgeError, match="fee"):
        check_route(route(value=int(1.02 * E18), out=E18), ME, E18, 2 * E18, 100)


def test_rejects_value_above_balance():
    with pytest.raises(BridgeError, match="spendable"):
        check_route(route(value=3 * E18), ME, E18, 2 * E18, 100)


def test_rejects_other_sender():
    with pytest.raises(BridgeError, match="not the funding wallet"):
        check_route(route(frm="0x3333333333333333333333333333333333333333"), ME, E18, 2 * E18, 100)


def test_rejects_missing_tx():
    with pytest.raises(BridgeError):
        check_route({"amountOut": "1"}, ME, E18, 2 * E18, 100)


def test_amount_out_list():
    info = check_route(route(amountOut=[str(int(0.999 * E18))]), ME, E18, 2 * E18, 100)
    assert info["fee_bps"] == 10


def test_stargate_status_endpoint():
    assert check_route(route(protocol="stargate-v2"), ME, E18, 2 * E18, 100)["protocol"] == "stargate"

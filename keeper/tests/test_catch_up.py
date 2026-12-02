"""Catch-up entries: a flat agent joins positions its traders already hold, near their entry."""
from keeper.sizing import Book, Caps, catch_up_coins, catch_up_pct


def test_catch_up_window_is_half_the_join_window():
    assert [catch_up_pct(Caps(l, 1000, 600)) for l in (2, 5, 10)] == [2.5, 6.0, 10.0]


def test_only_flat_coins_on_the_traders_side_near_their_entry():
    a = Book(account_value=1e5, positions={"BTC": 1.0, "ETH": -10.0, "SOL": 5.0}, entries={"BTC": 88_000.0, "ETH": 3_100.0, "SOL": 100.0})
    b = Book(account_value=1e5, positions={"SOL": 5.0}, entries={"SOL": 141.0})
    mids = {"BTC": 90_000.0, "ETH": 3_000.0, "SOL": 140.0, "DOGE": 0.1}
    target = {"BTC": 0.01, "ETH": 0.2, "SOL": 1.0, "DOGE": 100.0}
    out = catch_up_coins({}, target, mids, [a, b], 6.0)
    assert set(out) == {"BTC", "SOL"}               # ETH: trader is short but the target is long; DOGE: no trader holds it
    assert out["SOL"][0] == 1                        # the closest trader's entry (0.7% vs 40%)
    assert round(out["BTC"][1], 2) == 2.27
    assert catch_up_coins({"BTC": 0.01}, target, mids, [a, b], 6.0).keys() == {"SOL"}   # already held: not here

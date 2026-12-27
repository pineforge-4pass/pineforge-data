"""Coinbase discovery must never step past a possible first candle."""

import json
from datetime import UTC, datetime

import pytest

from pineforge_data.fetch import FetchError, coinbase, house
from pineforge_data.fetch._types import Market

PAIR = Market("MIST-FOG", "MISTFOG", "MIST", "FOG", "spot")
URL = "https://api.exchange.coinbase.com/products/MIST-FOG/trades?limit=1&after=2"
TIMESTAMP = "2013-06-30T17:49:59.999999Z"
TRADE = {"trade_id": 1, "time": TIMESTAMP}
EXACT = int(datetime(2013, 6, 30, 17, 49, 59, tzinfo=UTC).timestamp()) * 1000 + 999


def body(*rows):
    return json.dumps(rows).encode()


@pytest.mark.parametrize("size", coinbase.SIZES)
def test_only_trade_one_sets_the_floor_even_weeks_before_first_candle(size):
    first_candle = EXACT - EXACT % 60_000 + 45 * 86_400_000
    q = coinbase.oldest(PAIR, size, [])
    assert q["url"] == URL
    data = body(TRADE)
    assert house("COINBASE").classify(q, 200, {}, data) == {"kind": "ok"}
    assert coinbase.first_trade_ms(data) == EXACT
    opening = coinbase.oldest(PAIR, size, [(q, {}, data)], start=0, end=first_candle)
    assert opening == EXACT - EXACT % coinbase.SIZES[size]
    assert opening < first_candle


@pytest.mark.parametrize("bad", [
    body(dict(TRADE, trade_id=n)) for n in (7, 0, True, 1.0, "1", None)
] + [
    body(dict(TRADE, time=t)) for t in (
        None, 1, "2013-06-30", "2013-06-30T17:49:59", "2013-06-31T17:49:59Z",
        "2013-06-30T17:49:60Z", "2013-06-30T17:49:59Zjunk", "1969-12-31T23:59:59Z",
    )
] + [
    b"", b"{", b"[]", b"{}", b"[null]", b'{"message":"NotFound"}',
    body(TRADE, TRADE), body({"trade_id": 1}), body({"time": TIMESTAMP}),
    body(dict(TRADE, error="NotFound")),
    body(TRADE).replace(b'"trade_id":', b'"trade_id": 7, "trade_id":'),
])
def test_unusable_trade_never_trims_or_asks_again(bad):
    q = coinbase.oldest(PAIR, "1m", [])
    assert coinbase.oldest(PAIR, "1m", [(q, {}, bad)]) is None
    assert coinbase.first_trade_ms(bad) is None


def test_only_the_exact_trade_probe_gets_a_missing_endpoint_fallback():
    venue = house("COINBASE")
    q = coinbase.oldest(PAIR, "1m", [])
    missing = b'{"message":"NotFound"}'
    assert venue.classify(q, 404, {}, missing)["kind"] == "missing"
    assert venue.classify(venue.markets()[0], 404, {}, missing)["kind"] == "market"
    assert venue.classify(q, 429, {"retry-after": "7"}, b"")["seconds"] == 7
    assert venue.classify(q, 451, {}, b"")["kind"] == "region"
    assert venue.classify(q, 503, {}, b"")["kind"] == "retry"
    for other in (dict(q, url=URL + "0"), dict(q, tag="markets")):
        assert venue.classify(other, 200, {}, body(TRADE))["kind"] == "format"
        with pytest.raises(FetchError, match="another request"):
            coinbase.oldest(PAIR, "1m", [(other, {}, body(TRADE))])

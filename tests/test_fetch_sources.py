"""The public callbacks of each exchange, on answers that are made up."""

import json

import pytest

from pineforge_data.fetch import house, houses

PRICE = "0.000000000000007"


@pytest.mark.parametrize("name", houses())
@pytest.mark.parametrize("seconds", [421, 2**53 + 1, 2**64 - 1, 2**64, 10**320])
def test_wire_delay_does_not_wrap_round_down_or_restart_early(name, seconds):
    venue = house(name)
    response = venue.classify(
        venue.markets()[0], 429, {"retry-after": str(seconds)}, b"Too many requests"
    )
    if seconds < 2**64:
        assert response["kind"] == "wait"
        assert response["seconds"] == seconds
    else:
        assert response["kind"] == "format"


@pytest.mark.parametrize(("name", "part", "reply", "symbol", "unit", "columns"), [
    ("binance", "/api/v3/", {"symbols": [{
        "symbol": "DEWUSDT", "baseAsset": "DEW", "quoteAsset": "USDT",
        "status": "TRADING", "isSpotTradingAllowed": True,
        "filters": [{"filterType": "PRICE_FILTER", "tickSize": PRICE},
                    {"filterType": "LOT_SIZE", "stepSize": "0.006"}],
    }]}, "DEWUSDT", "ms", [0, 1, 2, 3, 4, 5]),
])
def test_catalogue_to_request(name, part, reply, symbol, unit, columns):
    venue = house(name)
    assert venue.describe()["name"] == name.upper()
    question, = [q for q in venue.markets() if part in q["url"]]
    data = json.dumps(reply).encode()
    assert venue.classify(question, 200, {}, data) == {"kind": "ok"}
    page = venue.read_markets(question, {}, data)
    item, = page["items"]
    assert (item["id"], item["price_step"], item["size_step"]) == (symbol, PRICE, "0.006")
    assert page["next"] is None
    start = 1_735_689_600_000
    stop = start + 120_000
    wire, = venue.questions(item, "1m", start, stop, True)
    assert (wire["a"], wire["b"]) == (start, stop)
    assert symbol in wire["url"]
    schema = venue.layout(wire)
    assert (schema["unit"], schema["columns"]) == (unit, columns)

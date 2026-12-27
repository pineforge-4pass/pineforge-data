"""A faulty category cannot hide another market in the same download."""

import json

import pytest

from pineforge_data.fetch import FetchError, house


@pytest.mark.parametrize("broken", ["spot", "perpetual"])
def test_one_faulty_category_preserves_both_names(broken):
    venue = house("binance")
    spot, perpetual = venue.markets()
    results = {}
    for kind, question, base, step in (
        ("spot", spot, "MIST", "0.045"), ("perpetual", perpetual, "FROST", "0.51"),
    ):
        filters = [{"filterType": "PRICE_FILTER", "tickSize": "0.001"}]
        if kind != broken:
            filters.append({"filterType": "LOT_SIZE", "stepSize": step})
        row = dict(symbol=base + "USD", baseAsset=base, quoteAsset="USD",
                   status="TRADING", filters=filters)
        if kind == "spot":
            row["isSpotTradingAllowed"] = True
        else:
            row.update(contractType="PERPETUAL", marginAsset="USD")
        body = json.dumps({"symbols": [row]}).encode()
        assert venue.classify(question, 200, {}, body)["kind"] == "ok"
        result, = venue.read_markets(question, {}, body)["items"]
        results[kind] = result["tv"]
        if kind == broken:
            assert "LOT_SIZE" in result["fault"]
            with pytest.raises(FetchError, match="LOT_SIZE"):
                list(venue.questions(result, "1m", 0, 60_000, True))
        else:
            assert result["size_step"] == step
            candle, = venue.questions(result, "1m", 0, 60_000, True)
            assert candle["tag"] == kind and f"symbol={base}USD" in candle["url"]
    assert results == {"spot": "MISTUSD", "perpetual": "FROSTUSD.P"}

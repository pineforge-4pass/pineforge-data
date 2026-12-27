"""Invented Binance spot listings."""

from test_fetch_callbacks import PRICE, check_catalogue_to_request

MISSING = "LOT_SIZE"


def listing(base, tick="0.007", step="0.02"):
    return {
        "symbol": base + "USDT",
        "baseAsset": base,
        "quoteAsset": "USDT",
        "status": "TRADING",
        "isSpotTradingAllowed": True,
        "filters": [
            {"filterType": "PRICE_FILTER", "tickSize": tick},
            {"filterType": "LOT_SIZE", "stepSize": step},
        ],
    }


def break_listing(row):
    row["filters"].pop()


def catalogue(rows):
    return "api/v3", {"symbols": rows}


def check_listings(page, valid, fault):
    assert valid["tv"] == "GOODUSDT"
    assert (fault["id"], fault["tv"]) == ("BADUSDT", "BADUSDT")
    assert page["next"] is None


def test_catalogue_to_request():
    reply = {"symbols": [listing("DEW", PRICE, "0.006")]}
    page = check_catalogue_to_request(
        "binance", "/api/v3/", reply, "DEWUSDT", "ms", [0, 1, 2, 3, 4, 5]
    )
    assert page["next"] is None

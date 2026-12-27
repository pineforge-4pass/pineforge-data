"""Invented Bybit linear perpetual listings."""

from test_fetch_callbacks import PRICE, check_catalogue_to_request

MISSING = "lotSizeFilter"


def listing(base, tick="0.007", step="0.02"):
    return {
        "symbol": base + "USDT",
        "baseCoin": base,
        "quoteCoin": "USDT",
        "status": "Trading",
        "contractType": "LinearPerpetual",
        "priceFilter": {"tickSize": tick},
        "lotSizeFilter": {"qtyStep": step},
    }


def break_listing(row):
    del row["lotSizeFilter"]


def catalogue(rows, cursor="second"):
    result = {"category": "linear", "list": rows, "nextPageCursor": cursor}
    return "linear", {"retCode": 0, "retMsg": "OK", "result": result}


def check_listings(page, valid, fault):
    assert valid["tv"] == "GOODUSDT.P"
    assert (fault["id"], fault["tv"]) == ("BADUSDT", "BADUSDT.P")
    assert page["next"]["url"].endswith("cursor=second")


def test_catalogue_to_request():
    _, reply = catalogue([listing("DEW", PRICE, "0.006")], cursor="more%2B")
    page = check_catalogue_to_request(
        "bybit", "category=linear", reply, "DEWUSDT", "ms", [0, 1, 2, 3, 4, 5]
    )
    assert page["next"]["url"].endswith("cursor=more%2B")

"""Invented Coinbase products."""

import json

import pytest
from test_fetch_callbacks import PRICE, check_catalogue_to_request

from pineforge_data.fetch import FetchError, house

MISSING = "base_increment"


def listing(base, tick="0.007", step="0.02"):
    return {
        "id": base + "-USDT",
        "base_currency": base,
        "quote_currency": "USDT",
        "quote_increment": tick,
        "base_increment": step,
    }


def break_listing(row):
    del row["base_increment"]


def catalogue(rows):
    return "products", rows


def check_listings(page, valid, fault):
    assert valid["tv"] == "GOODUSDT"
    assert (fault["id"], fault["tv"]) == ("BAD-USDT", "BADUSDT")
    assert page["next"] is None


def test_catalogue_to_request():
    product = listing("DEW", PRICE, "0.006")
    product["status"] = "delisted"
    page = check_catalogue_to_request(
        "coinbase", "/products", [product], "DEW-USDT", "s", [0, 3, 2, 1, 4, 5]
    )
    assert page["next"] is None


@pytest.mark.parametrize("bad", [{"id": "---"}, {"id": "-\t-"}, None, 42, "bad"])
def test_unaddressable_product_cannot_hide_a_market(bad):
    venue = house("coinbase")
    question, = venue.markets()
    for rows in ([bad, listing("WIND")], [listing("WIND"), bad]):
        data = json.dumps(rows).encode()
        assert venue.classify(question, 200, {}, data)["kind"] == "ok"
        item, = venue.read_markets(question, {}, data)["items"]
        assert item["tv"] == "WINDUSDT"
    with pytest.raises(FetchError):
        venue.read_markets(question, {}, json.dumps([bad]).encode())
    assert venue.classify({"tag": "spot"}, 200, {}, b"[null]")["kind"] == "format"
    message = json.dumps([bad, {"message": "Too many requests"}]).encode()
    assert venue.classify(question, 200, {}, message)["kind"] == "wait"

"""Invented OKX linear swaps."""

import json
from decimal import Decimal

import pytest
from test_fetch_callbacks import PRICE, check_catalogue_to_request

from pineforge_data.cli.fetch import _market_facts
from pineforge_data.fetch import house

MISSING = "lotSz"


def listing(base, tick="0.007", lot="2", value="0.01"):
    return {
        "instId": base + "-USDT-SWAP",
        "instType": "SWAP",
        "state": "live",
        "ctType": "linear",
        "ctValCcy": base,
        "uly": base + "-USDT",
        "tickSz": tick,
        "lotSz": lot,
        "ctVal": value,
    }


def break_listing(row):
    del row["lotSz"]


def catalogue(rows):
    return "SWAP", {"code": "0", "data": rows}


def check_listings(page, valid, fault):
    assert valid["tv"] == "GOODUSDT.P"
    assert (fault["id"], fault["tv"]) == ("BAD-USDT-SWAP", "BADUSDT.P")
    assert page["next"] is None


@pytest.mark.parametrize(("lot", "face", "contracts"), [("0.1", "0.03", 17), ("2", "5", 24)])
def test_perpetual_turns_contract_steps_into_coins_and_reads_coin_volume(lot, face, contracts):
    venue = house("OKX")
    question, = [q for q in venue.markets() if "instType=SWAP" in q["url"]]
    _, payload = catalogue([listing("RAIN", lot=lot, value=face)])
    item, = venue.read_markets(question, {}, json.dumps(payload).encode())["items"]
    assert item["volume_unit"] == "base"
    market = _market_facts({"market": item, **item})
    assert Decimal(str(market["mincontract"])) == Decimal(lot) * Decimal(face)
    request, = venue.questions(item, "1s", 1000, 2000, False)
    coins = Decimal(contracts) * Decimal(face)
    row = ["1000", "13", "14", "11", "12", str(contracts), str(coins), str(coins * 12), "1"]
    reply = {"code": "0", "data": [row]}
    assert venue.classify(request, 200, {}, json.dumps(reply).encode())["kind"] == "ok"
    layout = venue.layout(request)
    candle, = reply[layout["path"][0]]
    assert Decimal(candle[layout["columns"][-1]]) == coins
    closed, value = layout["closed"]
    assert candle[closed] == value


def test_catalogue_to_request():
    swap = listing("DEW", PRICE, lot="0.12", value="0.05")
    reply = {"code": "0", "msg": "", "data": [swap]}
    page = check_catalogue_to_request(
        "okx", "instType=SWAP", reply, "DEW-USDT-SWAP", "ms", [0, 1, 2, 3, 4, 6]
    )
    assert page["next"] is None

"""Invented All Tickers and Custom Bars responses for US stocks."""

import json
from decimal import Decimal

import pytest

from pineforge_data.download._stocks import bars, listings


def _stock(**fields: object) -> dict[str, object]:
    return {
        "ticker": "Zvqx.b", "name": "Cloudberry Looms", "active": True,
        "market": "stocks", "locale": "us", "type": "CS", **fields,
    }


def _bar(**fields: object) -> dict[str, object]:
    return {"t": 1_800_000_000_000, "o": 8, "h": 11, "l": 7, "c": 10, "v": 39, **fields}


def _page(*rows: object) -> dict[str, object]:
    return {
        "status": "OK", "ticker": "Zvqx.b", "adjusted": False,
        "resultsCount": len(rows), "results": list(rows),
    }


def test_listings_filter_before_returning_but_after_checking_the_count() -> None:
    rows = [
        _stock(primary_exchange="XTST", share_class_figi="invented-class"),
        _stock(market="otc"), _stock(locale="global"), _stock(active=False),
        _stock(ticker="Fqzz", name="Paper Orchard Fund", type="ETF"),
    ]
    assert listings({"status": "OK", "count": len(rows), "results": rows}) == [
        {
            "kind": "stock", "symbol": "Zvqx.b", "base": "Zvqx.b", "quote": "USD",
            "mintick": None, "first_day": None, "name": "Cloudberry Looms", "type": "CS",
            "primary_exchange": "XTST", "share_class_figi": "invented-class",
        },
        {
            "kind": "stock", "symbol": "Fqzz", "base": "Fqzz", "quote": "USD",
            "mintick": None, "first_day": None, "name": "Paper Orchard Fund", "type": "ETF",
            "primary_exchange": None, "share_class_figi": None,
        },
    ]
    with pytest.raises(ValueError):
        listings({"status": "OK", "count": 2, "results": rows})


def test_every_type_is_listed_in_massives_own_letters() -> None:
    types = ["CS", "ETF", "ADRC", "a new one"]
    found = listings({"results": [_stock(type=kind) for kind in types]})
    assert [(listing["kind"], listing["type"]) for listing in found] == [
        ("stock", kind) for kind in types]


def test_a_row_that_does_not_say_whether_it_is_traded_is_left_out() -> None:
    row = _stock()
    del row["active"]
    assert listings({"status": "OK", "results": [row]}) == []


@pytest.mark.parametrize("missing", [None, "", "  "])
def test_optional_listing_metadata(missing: str | None) -> None:
    (listing,) = listings({"results": [
        _stock(primary_exchange=missing, share_class_figi=missing, type=missing, name=missing),
    ]})
    assert listing["primary_exchange"] is None
    assert listing["share_class_figi"] is None
    assert listing["type"] is None
    assert listing["name"] == "Zvqx.b"  # The symbol has to do.


@pytest.mark.parametrize(
    "row",
    [
        None, [], {}, _stock(ticker=7), _stock(ticker=" "), _stock(name=7), _stock(name=["x"]),
        _stock(market=None), _stock(locale=False), _stock(active=1), _stock(active="true"),
        _stock(type=[]),
        _stock(primary_exchange=True), _stock(share_class_figi=["untrusted"]),
    ],
)
def test_malformed_listing_is_not_a_shorter_list(row: object) -> None:
    with pytest.raises(ValueError) as error:
        listings({"status": "OK", "results": [_stock(), row]})
    assert "untrusted" not in str(error.value)


def test_bars_keep_order_gaps_milliseconds_and_exact_fractional_shares() -> None:
    payload = json.loads(
        """{
            "status": "OK", "adjusted": true, "ticker": "Zvqx.b",
            "resultsCount": 2, "queryCount": 17,
            "results": [
                {"t": 1800000180000, "o": 8.00000000000000000012300, "h": 10.75,
                 "l": 7.2, "c": 9.45, "v": 0.00000000000000000000600, "n": 3, "vw": 8.25},
                {"t": 1800000000000, "o": 4, "h": 7, "l": 3, "c": 6, "v": 22}
            ]
        }""",
        parse_float=Decimal,
    )
    result = bars(payload, "Zvqx.b", True)
    assert result == [
        (
            1_800_000_180_000, Decimal("8.00000000000000000012300"), Decimal("10.75"),
            Decimal("7.2"), Decimal("9.45"), Decimal("0.00000000000000000000600"),
        ),
        (1_800_000_000_000, Decimal(4), Decimal(7), Decimal(3), Decimal(6), Decimal(22)),
    ]
    for stamp, *values in result:
        assert type(stamp) is int
        assert all(isinstance(value, Decimal) for value in values)
    assert result[0][1].as_tuple() == payload["results"][0]["o"].as_tuple()
    assert result[0][5].as_tuple() == payload["results"][0]["v"].as_tuple()


def test_delayed_unadjusted_bars_still_report_shares() -> None:
    payload = _page(_bar(v=Decimal("12.375"), otc=False))
    payload["status"] = "DELAYED"
    assert bars(payload, "Zvqx.b", False)[0][-1] == Decimal("12.375")


@pytest.mark.parametrize("results", [{}, {"results": []}])
def test_zero_count_can_omit_results_when_nothing_traded(results: dict[str, object]) -> None:
    payload = {"status": "OK", "ticker": "Zvqx.b", "adjusted": False, "resultsCount": 0}
    assert bars({**payload, **results}, "Zvqx.b", False) == []
    assert listings({"status": "OK", "count": 0, **results}) == []


@pytest.mark.parametrize(
    "payload",
    [
        None, [], {}, {"status": "OK"}, {"status": "OK", "results": None},
        {"status": "OK", "results": {}}, {"status": "ERROR", "message": "untrusted"},
        {"status": "ERROR", "message": "untrusted", "results": []},
        {"status": "OK", "count": 1}, {"status": "OK", "count": False},
    ],
)
def test_invalid_envelopes_are_not_empty_pages(payload: object) -> None:
    with pytest.raises(ValueError) as listing_error:
        listings(payload)
    with pytest.raises(ValueError) as bar_error:
        bars(payload, "Zvqx.b", False)
    assert "untrusted" not in str(listing_error.value)
    assert "untrusted" not in str(bar_error.value)


@pytest.mark.parametrize("count", [True, False, None, -1, 0, 2, "1", Decimal("1"), Decimal("1.5")])
def test_counts_are_exact_integers_for_the_whole_page(count: object) -> None:
    with pytest.raises(ValueError):
        listings({"status": "OK", "count": count, "results": [_stock()]})
    with pytest.raises(ValueError):
        bars({**_page(_bar()), "resultsCount": count}, "Zvqx.b", False)


@pytest.mark.parametrize("field", ["status", "ticker", "adjusted", "resultsCount", "results"])
def test_incomplete_nonempty_bar_page(field: str) -> None:
    payload = _page(_bar())
    del payload[field]
    with pytest.raises(ValueError):
        bars(payload, "Zvqx.b", False)


@pytest.mark.parametrize(
    "change",
    [
        {"status": "ERROR", "error": "untrusted"}, {"status": []}, {"ticker": "ZVQX.B"},
        {"ticker": "untrusted"}, {"adjusted": True}, {"adjusted": 0}, {"adjusted": "false"},
        {"queryCount": True}, {"queryCount": -1}, {"queryCount": Decimal("0.5")},
        {"resultsCount": False}, {"results": None}, {"results": {}},
        {"results": [None], "resultsCount": 1},
    ],
)
def test_empty_pages_need_the_right_identity_and_counts(change: dict[str, object]) -> None:
    with pytest.raises(ValueError) as error:
        bars({**_page(), **change}, "Zvqx.b", False)
    assert "untrusted" not in str(error.value)


@pytest.mark.parametrize("field", ["t", "o", "h", "l", "c", "v"])
def test_incomplete_bar_is_not_a_gap(field: str) -> None:
    row = _bar()
    del row[field]
    with pytest.raises(ValueError):
        bars(_page(_bar(), row), "Zvqx.b", False)


@pytest.mark.parametrize(
    "change",
    [
        {"t": True}, {"t": Decimal("1.5")}, {"t": Decimal("1")}, {"t": "123"},
        {"t": -1}, {"t": 2**63}, {"o": False}, {"h": "11"}, {"l": None}, {"c": 9.5},
        {"v": True}, {"v": "untrusted"}, {"v": -1}, {"l": 0}, {"h": 9}, {"l": 9},
        {"o": Decimal("NaN")}, {"h": Decimal("Infinity")}, {"l": Decimal("-Infinity")},
        {"c": Decimal("sNaN")}, {"v": float("nan")}, {"v": Decimal("Infinity")},
        {"n": False}, {"n": Decimal("2.5")}, {"n": -1}, {"vw": Decimal("NaN")},
        {"otc": True}, {"otc": 0},
    ],
)
def test_invalid_bar_values_are_not_coerced_or_disclosed(change: dict[str, object]) -> None:
    with pytest.raises(ValueError) as error:
        bars(_page(_bar(**change)), "Zvqx.b", False)
    assert "untrusted" not in str(error.value)

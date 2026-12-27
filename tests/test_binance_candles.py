"""Binance request plans and invented catalogue and error responses."""

import json
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import binance, house
from pineforge_data.fetch._types import FetchError, ListingFault, Market

SPOT = Market("RAINUSD", "RAINUSD", "RAIN", "USD", "spot")
PERP = Market("RAINUSD", "RAINUSD.P", "RAIN", "USD", "perpetual")
START = 1_704_067_200_000
MINUTE = 60_000
SPOT_URL = "https://data-api.binance.vision/api/v3/exchangeInfo"
PERP_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"


@pytest.mark.parametrize("market, endpoint", [(SPOT, SPOT_URL), (PERP, PERP_URL)])
def test_first_bar_uses_the_market_and_interval(market, endpoint):
    q = binance.oldest(market, "1m", [])
    assert q["url"] == endpoint.replace("exchangeInfo", "klines") + (
        "?symbol=RAINUSD&interval=1m&startTime=0&limit=1"
    )
    row = [START, "3", "5", "2", "4", "7", START + MINUTE - 1, "28", 1, "1", "4", "0"]
    # As BTCTUSD, ETHTUSD and TRXBNB have it: one trade, and the bar ends with it.
    early = [*row[:6], START + 35_524, *row[7:]]
    for first in (row, early):
        assert binance.oldest(market, "1m", [(q, {}, json.dumps([first]).encode())]) == START
    for bad in ([], [row, row], [row[:-1]], [[START+1, *row[1:]]], [[str(START), *row[1:]]]):
        with pytest.raises(FetchError) as err:
            binance.oldest(market, "1m", [(q, {}, json.dumps(bad).encode())])
        assert err.value.code == ("market" if not bad else "form")


@pytest.mark.parametrize(("listed", "begins"), [
    (1_569_398_400_000, True), (1_580_515_199_999, True), (1_580_515_200_000, False),
    (START, False), (None, False),
])
def test_no_perpetual_begins_before_february_2020(listed: int | None, begins: bool) -> None:
    # Until 17 January 2020 bars of every size lack trades where Binance restarted its candles.
    contract = _listing(contractType="PERPETUAL", marginAsset="USD", onboardDate=listed)
    del contract["isSpotTradingAllowed"]
    source = house("BINANCE")
    (perpetual,), (spot,) = (
        source.read_markets({"url": url}, {}, _info(row))["items"]
        for url, row in ((PERP_URL, contract), (SPOT_URL, _listing()))
    )
    assert ("1 February 2020" in perpetual.get("left_out", "")) == begins
    for size in binance.sizes_for(PERP):
        opening = source.oldest(perpetual, size, [])
        assert opening == 1_580_515_200_000 if begins else opening["tag"] == "first"
    assert spot["first_ms"] is None and "left_out" not in spot


def test_spot_seam_is_one_millisecond_past_the_first_end_time() -> None:
    pages = list(binance.pages(SPOT, "1m", START, 1_704_127_260_000))
    assert [(p.start_ms, p.stop_ms) for p in pages] == [
        (1_704_067_200_000, 1_704_127_200_000),
        (1_704_127_200_000, 1_704_127_260_000),
    ]
    first, last = (urlsplit(p.url) for p in pages)
    assert (first.scheme, first.netloc, first.path) == (
        "https", "data-api.binance.vision", "/api/v3/klines"
    )
    assert parse_qs(first.query) == {
        "symbol": ["RAINUSD"], "interval": ["1m"], "limit": ["1000"],
        "startTime": ["1704067200000"], "endTime": ["1704127199999"],
    }
    assert parse_qs(last.query) == {
        "symbol": ["RAINUSD"], "interval": ["1m"], "limit": ["1"],
        "startTime": ["1704127200000"], "endTime": ["1704127259999"],
    }
    assert list(binance.pages(SPOT, "1m", pages[1].start_ms, pages[1].stop_ms)) == pages[1:]


def test_perpetual_uses_native_symbol_on_the_linear_endpoint() -> None:
    (page,) = binance.pages(PERP, "4h", START, 1_704_096_000_000)
    url = urlsplit(page.url)
    assert (url.scheme, url.netloc, url.path) == ("https", "fapi.binance.com", "/fapi/v1/klines")
    assert parse_qs(url.query) == {
        "symbol": ["RAINUSD"], "interval": ["4h"], "limit": ["2"],
        "startTime": ["1704067200000"], "endTime": ["1704095999999"],
    }


def test_logical_error_is_not_an_empty_page() -> None:
    with pytest.raises(FetchError) as caught:
        binance.check(200, {}, b'{"code":-1121,"msg":"Unknown instrument."}')
    assert caught.value.code == "market"
    assert "Unknown instrument." in str(caught.value)
    assert binance.check(200, {}, b"[]") is None


def _listing(**overrides: object) -> dict[str, object]:
    return {
        "symbol": "RAINUSD", "baseAsset": "RAIN", "quoteAsset": "USD",
        "status": "TRADING", "isSpotTradingAllowed": True,
        "filters": [
            {"filterType": "MARKET_LOT_SIZE", "stepSize": "75"},
            {"filterType": "LOT_SIZE", "stepSize": "0.0300", "minQty": "0.12"},
            {"filterType": "PRICE_FILTER", "tickSize": "0.0000000000000000000700"},
        ],
        **overrides,
    }


def _info(*rows: object) -> bytes:
    return json.dumps({"symbols": rows}).encode()


def test_wrong_product_or_pair_never_becomes_an_empty_or_partial_listing() -> None:
    contract = _listing(contractType="PERPETUAL", marginAsset="USD", pair="RAINUSD")
    del contract["isSpotTradingAllowed"]
    for url, body in (
        (SPOT_URL, _info(contract)),
        (PERP_URL, _info(_listing())),
        (PERP_URL, _info({**contract, "pair": "OTHERUSD"})),
    ):
        with pytest.raises(FetchError) as bad:
            binance.markets(url, body)
        assert bad.value.code == "form"
    mixed = _info(contract, _listing(symbol="SUNUSD", baseAsset="SUN"))
    (good, fault), _ = binance.markets(PERP_URL, mixed)
    assert good.ticker == "RAINUSD.P" and isinstance(good, Market)
    assert isinstance(fault, ListingFault) and fault.ticker == "SUNUSD.P"
    assert "spot pair" in fault.fault


def test_candle_and_listing_envelopes_cannot_trade_places() -> None:
    venue = house("binance")
    catalogue = venue.markets()[0]
    candle = {"tag": "spot", "url": next(binance.pages(SPOT, "1m", 0, MINUTE)).url}
    assert venue.classify(candle, 200, {}, _info(_listing()))["kind"] == "format"
    assert venue.classify(catalogue, 200, {}, b"[]")["kind"] == "format"
    assert venue.classify(catalogue, 200, {}, _info(_listing()))["kind"] == "ok"
    assert venue.classify(candle, 200, {}, b"[]")["kind"] == "ok"


def test_spot_catalogue_preserves_tiny_steps_and_delisted_markets() -> None:
    assert set(binance.market_urls()) == {SPOT_URL, PERP_URL}
    body = _info(
        _listing(status="BREAK", isSpotTradingAllowed=False),
        _listing(symbol="OTHERUSD", baseAsset="OTHER", isSpotTradingAllowed=False),
    )
    assert binance.check(200, {}, body, catalogue=True) is None
    with pytest.raises(FetchError):
        swap = _listing(contractType="PERPETUAL", marginAsset="USD")
        binance.markets(SPOT_URL, _info(_listing(), swap))
    assert binance.markets(SPOT_URL, body) == (
        [Market("RAINUSD", "RAINUSD", "RAIN", "USD", "spot", "0.0000000000000000000700", "0.0300")],
        None,
    )


@pytest.mark.parametrize("kind", ["PERPETUAL", "TRADIFI_PERPETUAL"])
def test_only_quote_margined_perpetuals_and_never_precision_as_steps(kind: str) -> None:
    contract = _listing(
        contractType=kind, marginAsset="USD", onboardDate=1_651_234_567_890,
        deliveryDate=4_133_404_800_000, pricePrecision=8, quantityPrecision=4,
        filters=[
            {"filterType": "PRICE_FILTER", "tickSize": "0.00003125"},
            {"filterType": "LOT_SIZE", "stepSize": "25.000"},
        ],
    )
    del contract["isSpotTradingAllowed"]
    body = _info(
        contract, {**contract, "contractType": "NEXT_QUARTER"},
        {**contract, "marginAsset": "RAIN"}, {**contract, "contractSize": 100},
        {**contract, "symbol": "SUNUSD", "baseAsset": "SUN", "status": "DELIVERED",
         "deliveryDate": 1_698_765_432_100},
    )
    markets, cursor = binance.markets(PERP_URL, body)
    with pytest.raises(FetchError):
        binance.markets(PERP_URL, _info(_listing(), contract))
    assert cursor is None
    assert markets == [
        replace(PERP, price_step="0.00003125", size_step="25.000"),
        Market("SUNUSD", "SUNUSD.P", "SUN", "USD", "perpetual", "0.00003125", "25.000",
               None, 1_698_765_432_100, "base"),
    ]


@pytest.mark.parametrize("value", [None, "0.00", -1, 0.01, "1e-7", True, "NaN", " 0.1"])
@pytest.mark.parametrize("index", [0, 1])
def test_no_invented_steps(index: int, value: object) -> None:
    filters: list[dict[str, object]] = [
        {"filterType": "PRICE_FILTER", "tickSize": "0.02"},
        {"filterType": "LOT_SIZE", "stepSize": "0.04"},
    ]
    filters[index][("tickSize", "stepSize")[index]] = value
    with pytest.raises(FetchError) as err:
        binance.markets(SPOT_URL, _info(_listing(filters=filters)))
    assert err.value.code == "form"


@pytest.mark.parametrize("body", [
    b"", b"[]", b'{"symbols":{}}', _info(None), _info(_listing(), _listing()),
    _info(_listing(symbol="USDRAIN")), _info(_listing(isSpotTradingAllowed=1)),
    _info(_listing(filters=[])), _info(_listing(filters=[{"filterType": "LOT_SIZE"}])),
])
def test_bad_catalogue_is_not_no_such_market(body: bytes) -> None:
    with pytest.raises(FetchError) as err:
        binance.markets(SPOT_URL, body)
    assert err.value.code == "form"


def test_rest_layout_uses_base_volume_and_milliseconds_for_both_products() -> None:
    assert set(binance.HOSTS) == {
        "data-api.binance.vision", "fapi.binance.com", "data.binance.vision",
    }
    tags = set()
    for market in (SPOT, PERP):
        (page,) = binance.pages(market, "1m", START, START + MINUTE)
        tag = binance.tag(market, page)
        assert isinstance(tag, str) and tag
        tags.add(tag)
        question = {"url": page.url, "a": page.start_ms, "b": page.stop_ms, "tag": tag}
        assert binance.layout(question) == {
            "format": "json", "path": [], "columns": [0, 1, 2, 3, 4, 5], "unit": "ms", "skip": 0,
            "width": 12,
        }
        with pytest.raises(FetchError):
            binance.layout({**question, "tag": "unknown"})
    assert len(tags) == 2


def test_a_page_cannot_be_relabelled_as_another_market() -> None:
    (page,) = binance.pages(PERP, "1m", START, START + MINUTE)
    with pytest.raises(FetchError):
        binance.tag(SPOT, page)
    with pytest.raises(FetchError):
        binance.tag(PERP, replace(page, url=page.url.replace("RAINUSD", "SUNUSD")))


def test_seconds_are_spot_only() -> None:
    assert set(binance.sizes_for(SPOT)) - set(binance.sizes_for(PERP)) == {"1s"}
    (second,) = binance.pages(SPOT, "1s", START, START + 1000)
    assert parse_qs(urlsplit(second.url).query)["endTime"] == ["1704067200999"]


@pytest.mark.parametrize(("market", "size", "a", "b"), [
    (PERP, "1s", 0, 1000), (SPOT, "1M", 0, 2_592_000_000),
    (PERP, "1w", START, START + 604_800_000), (SPOT, "1m", -MINUTE, 0),
    (SPOT, "1m", False, MINUTE), (SPOT, "1m", START, START),
    (SPOT, "1m", START, START - MINUTE), (PERP, "1m", START + 1, START + MINUTE),
    (SPOT, "1m", START, START + MINUTE - 1), (replace(PERP, kind="spot"), "1m", 0, MINUTE),
    (replace(SPOT, volume="quote"), "1m", 0, MINUTE),
    (replace(PERP, symbol="USDRAIN"), "1m", 0, MINUTE),
])
def test_refuse_unsupported_products_and_partial_bars(
    market: Market, size: str, a: int, b: int,
) -> None:
    with pytest.raises(FetchError):
        list(binance.pages(market, size, a, b))


def test_native_assets_survive_catalogue_and_resumed_request() -> None:
    body = _info(_listing(symbol="雨2EUR", baseAsset="雨2", quoteAsset="EUR"))
    (market,), _ = binance.markets(SPOT_URL, body)
    assert (market.symbol, market.ticker, market.volume) == ("雨2EUR", "雨2EUR", "base")
    stop = START + 2101 * 3 * MINUTE
    pages = list(binance.pages(market, "3m", START, stop))
    assert [p.start_ms for p in pages] == [START, START + 180_000_000, START + 360_000_000]
    assert [p.stop_ms for p in pages] == [pages[1].start_ms, pages[2].start_ms, stop]
    assert parse_qs(urlsplit(pages[-1].url).query) == {
        "symbol": ["雨2EUR"], "interval": ["3m"], "startTime": [str(START + 360_000_000)],
        "endTime": [str(stop - 1)], "limit": ["101"],
    }
    assert list(binance.pages(market, "3m", pages[1].start_ms, stop)) == pages[1:]


@pytest.mark.parametrize(("status", "body", "code"), [
    (400, b'{"code":-1121,"msg":"No such listing."}', "market"),
    (200, b'{"code":-1007,"msg":"Request timed out."}', "retry"),
    (200, b'{"code":-1006,"msg":"Upstream error."}', "retry"),
    (503, b"[]", "retry"), (408, b"", "retry"),
    (403, b'{"msg":"Firewall denied the request."}', "form"),
    (200, b'{"msg":"Failure.","symbols":[]}', "form"),
    (200, b'{"code":-1,"msg":"Failure.","symbols":[]}', "form"),
    (200, b'{"code":-1,"msg":"Failure."}', "form"),
    (200, b'{"symbols":false}', "form"), (200, b" [ ", "form"),
    (200, b"<html>no reply</html>", "form"), (404, b"[]", "form"),
])
def test_failures_cannot_be_empty_pages(status: int, body: bytes, code: str) -> None:
    with pytest.raises(FetchError) as err:
        binance.check(status, {}, body)
    assert err.value.code == code


@pytest.mark.parametrize("status", [408, 502, 503])
def test_retry_names_the_http_error(status: int) -> None:
    with pytest.raises(FetchError) as err:
        binance.check(status, {}, b"")
    assert err.value.code == "retry"
    assert str(err.value) == f"Binance answered with an error (HTTP {status})."


@pytest.mark.parametrize("status", [200, 403, 451])
def test_region_failure_keeps_the_exchange_sentence(status: int) -> None:
    sentence = "This service cannot be used from a restricted location."
    with pytest.raises(FetchError) as err:
        binance.check(status, {}, json.dumps({"code": 0, "msg": sentence}).encode())
    assert err.value.code == "country"
    assert str(err.value) == (
        f'Binance doesn\'t answer from this location ("{sentence}"). What still works: '
        "https://github.com/pineforge-4pass/pineforge-data/blob/main/docs/fetch.md#binance"
    )


@pytest.mark.parametrize(("status", "headers", "words"), [
    (429, {"retry-after": "soon"}, "Binance asked us to wait, but not until when."),
    (200, {}, "Binance sent an answer that this command can't read (HTTP 200)."),
    (404, {}, "Binance sent an answer that this command can't read (HTTP 404)."),
])
def test_unreadable_reply_names_the_problem(status, headers, words) -> None:
    with pytest.raises(FetchError) as err:
        binance.check(status, headers, b"unreadable")
    assert err.value.code == "form"
    assert str(err.value) == words


@pytest.mark.parametrize("status", [200, 418, 429])
def test_throttling_honors_retry_after_in_seconds(status: int) -> None:
    with pytest.raises(FetchError) as err:
        binance.check(status, {"retry-after": "3600"}, b'{"code":-1003,"msg":"Slow down."}')
    assert err.value.code == "wait"
    assert err.value.wait == 3600


def test_catalogue_rejects_an_error_even_when_symbols_are_present() -> None:
    with pytest.raises(FetchError, match="Stopped"):
        binance.markets(SPOT_URL, b'{"msg":"Stopped.","symbols":[]}')
    with pytest.raises(FetchError, match="Missing"):
        binance.markets(PERP_URL, b'{"code":-1121,"msg":"Missing."}')
    with pytest.raises(FetchError):
        binance.markets(SPOT_URL + "/other", _info(_listing()))


@pytest.mark.parametrize("bad", [
    {"marginAsset": None}, {"contractType": 1}, {"onboardDate": True},
    {"onboardDate": "1600000000000"}, {"onboardDate": -10},
    {"status": "DELIVERED", "onboardDate": START, "deliveryDate": START - MINUTE},
    {"status": "DELIVERED", "deliveryDate": 1.25},
])
def test_damaged_contract_is_not_an_absent_market(bad: dict[str, object]) -> None:
    contract = _listing(contractType="PERPETUAL", marginAsset="USD")
    del contract["isSpotTradingAllowed"]
    with pytest.raises(FetchError) as err:
        binance.markets(PERP_URL, _info({**contract, **bad}))
    assert err.value.code == "form"


def test_ambiguous_filters_and_broken_neighbors_do_not_give_partial_success() -> None:
    price = {"filterType": "PRICE_FILTER", "tickSize": "1"}
    size = {"filterType": "LOT_SIZE", "stepSize": "0.0320"}
    for extra in (price, size, None, {}):
        broken = _listing(symbol="FOGUSD", baseAsset="FOG", filters=[price, size, extra])
        with pytest.raises(FetchError) as err:
            binance.markets(SPOT_URL, _info(broken))
        assert err.value.code == "form"
        (good, fault), _ = binance.markets(SPOT_URL, _info(_listing(), broken))
        assert isinstance(good, Market) and good.ticker == "RAINUSD"
        assert fault == ListingFault("FOGUSD", "FOGUSD", str(err.value))


def test_no_listing_or_end_guessed_from_an_empty_reply_or_a_live_delivery_field() -> None:
    assert binance.markets(SPOT_URL, _info()) == ([], None)
    contract = _listing(contractType="PERPETUAL", marginAsset="USD", deliveryDate=START)
    del contract["isSpotTradingAllowed"]
    (market,), cursor = binance.markets(PERP_URL, _info(contract))
    assert cursor is None
    assert (market.first_ms, market.stop_ms, market.volume) == (None, None, "base")


@pytest.mark.parametrize("body", [
    b'{"symbols":[null],"symbols":[]}',
    _info(_listing()).replace(b'"tickSize":', b'"tickSize": "1", "tickSize":'),
    b'{"serverTime":NaN,"symbols":[]}',
])
def test_malformed_json_cannot_silently_replace_a_catalogue_or_step(body: bytes) -> None:
    with pytest.raises(FetchError) as err:
        binance.markets(SPOT_URL, body)
    assert err.value.code == "form"


def test_plain_text_region_response_keeps_its_reason() -> None:
    sentence = "The requested service is unavailable from a restricted location."
    with pytest.raises(FetchError) as err:
        binance.check(451, {"content-type": "text/plain; charset=utf-8"}, sentence.encode())
    assert err.value.code == "country"
    assert sentence in str(err.value)

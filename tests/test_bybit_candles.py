"""Bybit V5 planning and response envelopes. All instruments and replies are invented."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import bybit, house
from pineforge_data.fetch._types import FetchError, Market

MINUTE = 60_000
SPOT = Market("INKUSDT", "INKUSDT", "INK", "USDT", "spot")
PERP = Market("INKUSDT", "INKUSDT.P", "INK", "USDT", "perpetual")


def reply(category="spot", items=(), *, code=0, message="OK", **extra):
    return json.dumps({
        "retCode": code,
        "retMsg": message,
        "result": {"category": category, "list": items, **extra},
    }).encode()


@pytest.mark.parametrize(("market", "category"), [(SPOT, "spot"), (PERP, "linear")])
def test_half_open_pages_and_restarting_at_a_seam(market, category):
    start, seam, stop = 7 * MINUTE, 1007 * MINUTE, 1008 * MINUTE
    pages = list(bybit.pages(market, "1m", start, stop))
    assert [(p.start_ms, p.stop_ms) for p in pages] == [(start, seam), (seam, stop)]
    assert list(bybit.pages(market, "1m", seam, stop)) == pages[1:]
    for page, count in zip(pages, (1000, 1), strict=True):
        url = urlsplit(page.url)
        assert (url.scheme, url.netloc, url.path) == ("https", "api.bybit.com", "/v5/market/kline")
        assert parse_qs(url.query) == {
            "category": [category], "symbol": ["INKUSDT"], "interval": ["1"],
            "start": [str(page.start_ms)], "end": [str(page.stop_ms - 1)], "limit": [str(count)],
        }


def test_empty_page_is_not_a_logical_failure():
    assert bybit.check(200, {}, reply(symbol="INKUSDT")) is None
    with pytest.raises(FetchError, match="Invalid symbol") as caught:
        bybit.check(200, {}, reply(code=170121, message="Invalid symbol."))
    assert caught.value.code == "market"


@pytest.mark.parametrize(("size", "interval", "step"), [
    ("3m", "3", 180_000), ("2h", "120", 7_200_000), ("12h", "720", 43_200_000),
    ("1d", "D", 86_400_000),
])
def test_native_sizes_and_alternate_symbol(size, interval, step):
    market = Market("DYEUSDC", "DYEUSDC", "DYE", "USDC", "spot")
    page, = bybit.pages(market, size, 0, 1000 * step)
    params = parse_qs(urlsplit(page.url).query)
    assert (params["symbol"], params["interval"], params["limit"]) == (
        ["DYEUSDC"], [interval], ["1000"],
    )
    assert bybit.SIZES[size] == step


@pytest.mark.parametrize(("size", "start", "end"), [
    ("8h", 0, 28_800_000), ("1M", 0, 2_678_400_000), ("1m", 0, 0),
    ("1w", 345_600_000, 950_400_000),  # A whole week from Monday, 5 January 1970.
    ("1m", 2 * MINUTE, MINUTE), ("1m", 1, MINUTE + 1), ("1m", 0, MINUTE - 1),
])
def test_unplannable_range(size, start, end):
    with pytest.raises(FetchError) as caught:
        list(bybit.pages(SPOT, size, start, end))
    assert caught.value.code == "form"


@pytest.mark.parametrize("wrong", [
    Market("INKUSDT", "INKUSDT.P", "INK", "USDT", "spot"),
    Market("INKUSDT", "INKUSDT", "INK", "USDT", "perpetual"),
    Market("INKUSDT", "INKUSDT", "DYE", "USDT", "spot"),
    Market("INKUSDT", "INKUSDT", "INK", "USDT", "future"),
])
def test_market_mismatch_cannot_select_a_different_product(wrong):
    with pytest.raises(FetchError) as caught:
        list(bybit.pages(wrong, "1m", 0, MINUTE))
    assert caught.value.code == "market"


def instrument(**fields):
    return {
        "symbol": "INKUSDT", "baseCoin": "INK", "quoteCoin": "USDT", "status": "Trading",
        "lotSizeFilter": {"basePrecision": "0.000000000000000001", "minOrderQty": "0.50"},
        "priceFilter": {"tickSize": "0.0100"}, **fields,
    }


@pytest.mark.parametrize("category", ["spot", "linear"])
def test_conflicting_steps_do_not_offer_two_versions_of_the_same_market(category):
    spot, linear = bybit.market_urls()
    row = instrument()
    if category == "linear":
        row.update(contractType="LinearPerpetual", lotSizeFilter={"qtyStep": "0.5"})
    quantity = "basePrecision" if category == "spot" else "qtyStep"
    for field, change in (("priceFilter", {"tickSize": "0.1"}), ("lotSizeFilter", {quantity: "2"})):
        with pytest.raises(FetchError) as error:
            bybit.markets(spot if category == "spot" else linear,
                          reply(category, [row, {**row, field: change}]))
        assert error.value.code == "form"


def test_epoch_does_not_send_the_unbounded_start_sentinel():
    first, = bybit.pages(SPOT, "1m", 0, MINUTE)
    params = parse_qs(urlsplit(first.url).query)
    assert first.start_ms == 0 and first.stop_ms == MINUTE
    assert int(params["start"][0]) > 0
    assert int(params["end"][0]) == MINUTE - 1


def test_catalogue_and_cursor_keep_contract_and_steps():
    spot, linear = bybit.market_urls()
    assert spot == "https://api.bybit.com/v5/market/instruments-info?category=spot"
    assert parse_qs(urlsplit(linear).query) == {"category": ["linear"], "limit": ["1000"]}
    assert bybit.markets(spot, reply(items=[instrument()])) == ([
        Market("INKUSDT", "INKUSDT", "INK", "USDT", "spot", "0.0100", "0.000000000000000001"),
    ], None)
    contract = instrument(contractType="LinearPerpetual", lotSizeFilter={"qtyStep": "0.25"},
                          launchTime="1777000000000", deliveryTime="0")
    future = instrument(symbol="INKUSDT-30SEP27", contractType="LinearFutures")
    pending = instrument(status="PendingOpen", contractType="LinearPerpetual")
    found, more = bybit.markets(linear, reply(
        "linear", [future, contract, pending], nextPageCursor="first%3DINK%26last%3DDYE",
    ))
    assert found == [
        Market("INKUSDT", "INKUSDT.P", "INK", "USDT", "perpetual",
               "0.0100", "0.25", 1777000000000),
    ]
    assert more == linear + "&cursor=first%3DINK%26last%3DDYE"
    other = dict(contract, symbol="DYEPERP", baseCoin="DYE", quoteCoin="USDC",
                 deliveryTime="1888000000000")
    assert bybit.markets(more, reply("linear", [other], nextPageCursor="")) == ([
        Market("DYEPERP", "DYEPERP.P", "DYE", "USDC", "perpetual",
               "0.0100", "0.25", 1777000000000, 1888000000000),
    ], None)


@pytest.mark.parametrize("body", [
    reply("linear"), reply(items=[instrument(baseCoin="DYE")]),
    reply(items=[instrument(priceFilter={"tickSize": "NaN"})]),
    reply(items=[instrument(lotSizeFilter={"basePrecision": 1})]),
    reply(items=[instrument(priceFilter={"tickSize": "0.00"})]),
    reply(items=[{}]), reply(items=["INK"]), reply(nextPageCursor="unexpected"),
])
def test_bad_catalogue_is_not_an_empty_one(body):
    spot, _ = bybit.market_urls()
    with pytest.raises(FetchError) as caught:
        bybit.markets(spot, body)
    assert caught.value.code == "form"


@pytest.mark.parametrize(("status", "body", "code", "phrase"), [
    (200, reply(code=10029, message="The requested symbol is invalid"), "market", "symbol"),
    (200, reply(code=10001, message="Symbol Is Invalid"), "market", "Symbol Is Invalid"),
    (200, reply(code=10001, message="Request parameter error"), "form", "parameter"),
    (200, reply(code=10009, message="Unavailable for your region"), "country", "your region"),
    (200, reply(code=10016, message="Server error"), "retry", "Server error"),
    (200, reply(code=10000, message="Server Timeout"), "retry", "Server Timeout"),
    (403, b"<p>Access blocked from your country.</p>", "country", "from your country"),
    (503, b"Unavailable", "retry", "503"),
])
def test_failures_keep_the_reason(status, body, code, phrase):
    with pytest.raises(FetchError, match=phrase) as caught:
        bybit.check(status, {}, body)
    assert caught.value.code == code


@pytest.mark.parametrize(("status", "body", "headers", "seconds"), [
    (429, b"", {"retry-after": "73"}, 73),
    (403, b"Access too frequent", {}, 600),
    (403, b"access too frequent", {"retry-after": "900"}, 900),
    (200, reply(code=10006, message="Too many visits"), {}, 10),
    (200, reply(code=10006, message="Too many visits"), {"retry-after": "4"}, 4),
    (200, reply(code=10006, message="Too many visits"), {"retry-after": "91"}, 91),
])
def test_waits(status, body, headers, seconds):
    with pytest.raises(FetchError) as caught:
        bybit.check(status, headers, body)
    assert (caught.value.code, caught.value.wait) == ("wait", seconds)


@pytest.mark.parametrize("status,body,kind", [
    (500, b"Server error in this region", "retry"),
    (503, b"Country lookup unavailable", "retry"),
    (502, b"Bad gateway", "retry"),
    (403, b"Access blocked from your country", "region"),
])
def test_http_status_before_location_words(status, body, kind):
    venue = house("bybit")
    assert venue.classify(venue.markets()[0], status, {}, body)["kind"] == kind


def test_candle_pace_is_below_the_observed_too_many_visits_limit():
    venue = house("BYBIT")
    limits = venue.describe()
    assert limits["per_minute"] == bybit.PER_MINUTE == 120
    assert limits["concurrency"] == bybit.CONCURRENCY == 1
    page = {"url": next(iter(bybit.pages(SPOT, "1m", MINUTE, 2 * MINUTE))).url}
    answer = venue.classify(page, 200, {}, reply(code=10006, message="Too many visits"))
    assert answer["kind"] == "wait"
    assert answer["seconds"] == 10


@pytest.mark.parametrize("delay", [4, 301, 600, 601])
def test_retry_delay_is_distinct_from_the_advice_for_a_later_run(delay):
    venue = house("BYBIT")
    request = venue.markets()[0]
    limited = reply(code=10006, message="Too many visits")
    result = venue.classify(request, 200, {"retry-after": str(delay)}, limited)
    assert result["kind"] == "wait"
    assert result["seconds"] == delay
    assert result["message"] == "Bybit asked us to wait (10006: Too many visits)"
    if delay <= 600:
        assert result["restart_seconds"] == 600
    else:
        assert "restart_seconds" not in result
    fresh = venue.classify(request, 200, {}, reply())
    assert fresh == {"kind": "ok"}


@pytest.mark.parametrize(("status", "body", "reason", "delay"), [
    (200, reply(code=10006, message="Too many visits"), "10006: Too many visits", 10),
    (403, b"Access too frequent", "HTTP 403: Access too frequent", 600),
])
def test_rate_limit_names_the_reason_without_promising_saved_pages(
    status, body, reason, delay,
):
    venue = house("bybit")
    question = venue.markets()[0]
    for headers, seconds in [({}, delay), ({"retry-after": "901"}, 901)]:
        response = venue.classify(question, status, headers, body)
        assert response["kind"] == "wait" and response["seconds"] == seconds
        assert response["message"] == f"Bybit asked us to wait ({reason})"
        assert response.get("restart_seconds") == (600 if seconds <= 600 else None)
    deadline = {"retry-after": "Thu, 01 Jan 2037 00:00:00 GMT"}
    dated = venue.classify(question, status, deadline, body)
    assert dated["kind"] == "wait"
    assert dated["message"] == f"Bybit asked us to wait ({reason})"
    assert "restart_seconds" not in dated
    blocked = venue.classify(question, 403, {}, b"This region is not served")
    assert blocked == {
        "kind": "region",
        "message": 'Bybit doesn\'t answer from this location ("This region is not served").',
    }


@pytest.mark.parametrize(("category", "ticker", "field"), [
    ("spot", "INKUSDT", "basePrecision"), ("linear", "INKUSDT.P", "qtyStep"),
])
def test_faulty_category_retains_its_name_without_a_cursor(category, ticker, field):
    venue = house("bybit")
    question, = [q for q in venue.markets() if f"category={category}" in q["url"]]
    row = instrument(lotSizeFilter={})
    if category == "linear":
        row["contractType"] = "LinearPerpetual"
    body = reply(category, [row])
    assert venue.classify(question, 200, {}, body)["kind"] == "ok"
    page = venue.read_markets(question, {}, body)
    item, = page["items"]
    assert page["next"] is None and item["tv"] == ticker and field in item["fault"]


def test_fault_only_pages_keep_the_cursor_and_market_name():
    venue = house("bybit")
    _, question = venue.markets()
    broken = instrument(contractType="LinearPerpetual", lotSizeFilter={})
    good = instrument(symbol="DYEUSDT", baseCoin="DYE", contractType="LinearPerpetual",
                      lotSizeFilter={"qtyStep": "0.1"})
    for rows, cursor in [([broken], "p2"), ([good], "p3"), ([broken], "")]:
        body = reply("linear", rows, nextPageCursor=cursor)
        assert venue.classify(question, 200, {}, body)["kind"] == "ok"
        page = venue.read_markets(question, {}, body)
        item, = page["items"]
        if rows[0] is broken:
            assert item["tv"] == "INKUSDT.P" and "qtyStep" in item["fault"]
        else:
            assert item["tv"] == "DYEUSDT.P" and item["size_step"] == "0.1"
        question = page["next"]
        if cursor:
            assert question["url"].endswith("cursor=" + cursor)
        else:
            assert question is None


@pytest.mark.parametrize("body", [
    b"{", b"[]", b"{}", b'{"retCode":0}', reply(code=False), reply(code="0"),
    reply(items=None), reply("inverse"), reply(message="Unexpected failure"),
])
def test_unknown_envelopes_fail_closed(body):
    with pytest.raises(FetchError) as caught:
        bybit.check(200, {}, body)
    assert caught.value.code == "form"


def test_delisted_linear_market_has_coin_steps_not_order_minimums():
    _, linear = bybit.market_urls()
    item = instrument(
        status="Closed", contractType="LinearPerpetual", launchTime="1600000020000",
        deliveryTime="1800000000000", priceFilter={"tickSize": "0.00000000000000000002100"},
        lotSizeFilter={"qtyStep": "0.00000120", "minOrderQty": "5", "basePrecision": "10"},
    )
    assert bybit.markets(linear, reply("linear", [item], nextPageCursor="")) == ([
        Market("INKUSDT", "INKUSDT.P", "INK", "USDT", "perpetual", "0.00000000000000000002100",
               "0.00000120", 1600000020000, 1800000000000, "base"),
    ], None)


@pytest.mark.parametrize("change", [
    {"priceFilter": {}}, {"lotSizeFilter": {"basePrecision": "0.01"}},
    {"lotSizeFilter": {"qtyStep": 0.1}}, {"lotSizeFilter": {"qtyStep": "-1"}},
    {"deliveryTime": "7"}, {"launchTime": 1}, {"contractType": "InversePerpetual"},
])
def test_do_not_guess_bad_contract_metadata(change):
    _, linear = bybit.market_urls()
    item = instrument(contractType="LinearPerpetual", launchTime="1600000020000",
                      deliveryTime="0", lotSizeFilter={"qtyStep": "1"})
    with pytest.raises(FetchError) as caught:
        bybit.markets(linear, reply("linear", [item | change], nextPageCursor=""))
    assert caught.value.code == "form"


def test_layout_is_bound_to_the_question_and_uses_base_volume():
    assert bybit.HOSTS == ["api.bybit.com"]
    questions = []
    for market in (SPOT, PERP):
        page, = bybit.pages(market, "1m", 0, MINUTE)
        tag = bybit.tag(market, page)
        assert market.kind in tag and "ms" in tag
        questions.append(dict(url=page.url, a=0, b=MINUTE, tag=tag))
    spot, perp = questions
    assert spot["tag"] != perp["tag"]
    for question, category in [(perp, "linear"), (spot, "spot")]:
        assert bybit.layout(question) == {
            "format": "json", "path": ["result", "list"], "columns": [0, 1, 2, 3, 4, 5],
            "unit": "ms", "skip": 0, "width": 7, "witness": "turnover",
        }
        bybit.check_identity(question, reply(category, symbol="INKUSDT"))
    with pytest.raises(FetchError):
        bybit.layout(dict(spot, tag=perp["tag"]))
    with pytest.raises(FetchError):
        bybit.tag(PERP, next(iter(bybit.pages(SPOT, "1m", 0, MINUTE))))


@pytest.mark.parametrize("body", [
    reply("linear", symbol="INKUSDT"), reply(symbol="DYEUSDT"), reply(),
])
def test_identity_rejects_misdirected_and_unlabelled_pages(body):
    page, = bybit.pages(SPOT, "1m", 0, MINUTE)
    question = dict(url=page.url, a=0, b=MINUTE, tag=bybit.tag(SPOT, page))
    with pytest.raises(FetchError) as caught:
        bybit.check_identity(question, body)
    assert caught.value.code == "form"


def test_catalogue_identity_only_requires_category():
    spot, _ = bybit.market_urls()
    bybit.check_identity({"url": spot}, reply())
    with pytest.raises(FetchError):
        bybit.check_identity({"url": spot}, reply("linear"))


@pytest.mark.parametrize("message", ["OK", "success", "SUCCESS", ""])
def test_success_messages_never_override_error_codes(message):
    bybit.check(200, {}, reply(message=message, symbol="INKUSDT"))
    with pytest.raises(FetchError) as caught:
        bybit.check(200, {}, reply(code=10016, message=message))
    assert caught.value.code == "retry"


@pytest.mark.parametrize("body", [
    b'{"retCode":10016,"retCode":0,"retMsg":"OK","result":{"category":"spot","list":[]}}',
    b'{"retCode":0,"retMsg":"OK","result":{"category":"linear","category":"spot","list":[]}}',
    b'{"retCode":0,"retMsg":"OK","result":{"category":"spot","list":[]},"time":NaN}',
])
def test_ambiguous_or_invalid_json_cannot_be_a_successful_empty_reply(body):
    with pytest.raises(FetchError) as caught:
        bybit.check(200, {}, body)
    assert caught.value.code == "form"


@pytest.mark.parametrize("change", [
    {"contractType": "LinearPerpetual"}, {"status": "Unknown"},
    {"symbol": "inkUSDT", "baseCoin": "ink"},
])
def test_spot_listing_rejects_contradictory_fields(change):
    spot, _ = bybit.market_urls()
    with pytest.raises(FetchError) as caught:
        bybit.markets(spot, reply(items=[instrument(**change)]))
    assert caught.value.code == "form"


def test_paginated_linear_listing_preserves_cursor_and_coin_identity():
    _, linear = bybit.market_urls()
    item = instrument(
        contractType="LinearPerpetual", symbol="PIGMENTPERP", baseCoin="PIGMENT",
        quoteCoin="USDC", settleCoin="USDC", lotSizeFilter={"qtyStep": "0.0230"},
        status="Delivering", deliveryTime="1801000000000",
    )
    cursor = "first=PIGMENTPERP&last=DYE+INK/"
    found, more = bybit.markets(linear, reply("linear", [item], nextPageCursor=cursor))
    assert found == [Market("PIGMENTPERP", "PIGMENTPERP.P", "PIGMENT", "USDC", "perpetual",
                            "0.0100", "0.0230", None, 1801000000000)]
    assert parse_qs(urlsplit(more).query) == {
        "category": ["linear"], "limit": ["1000"], "cursor": [cursor],
    }
    bybit.check_identity({"url": more}, reply("linear", nextPageCursor=""))
    assert bybit.markets(more, reply("linear", nextPageCursor="")) == ([], None)
    with pytest.raises(FetchError):
        bybit.markets(more, reply("linear", nextPageCursor=cursor))
    with pytest.raises(FetchError):
        bybit.markets(linear, reply("linear", [item | {"settleCoin": "USDT"}], nextPageCursor=""))


def test_changed_question_cannot_shift_bars():
    page, = bybit.pages(PERP, "6h", 0, 360 * MINUTE)
    question = dict(url=page.url, a=0, b=page.stop_ms, tag=bybit.tag(PERP, page))
    assert parse_qs(urlsplit(page.url).query)["interval"] == ["360"]
    for change in (
        {"a": False}, {"b": page.stop_ms * 2}, {"url": page.url + "&symbol=DYEUSDT"},
        {"url": page.url.replace("INKUSDT", "DYEUSDT")}, {"url": None},
    ):
        with pytest.raises(FetchError):
            bybit.layout(question | change)
        with pytest.raises(FetchError):
            bybit.check_identity(question | change, reply("linear", symbol="INKUSDT"))


def test_full_linear_catalogue_needs_an_explicit_continuation_or_end():
    _, linear = bybit.market_urls()
    items = [
        instrument(symbol=f"INK{i}USDT", baseCoin=f"INK{i}", contractType="LinearPerpetual",
                   lotSizeFilter={"qtyStep": "0.1"})
        for i in range(1000)
    ]
    found, end = bybit.markets(linear, reply("linear", items, nextPageCursor=""))
    assert len(found) == 1000 and end is None
    _, more = bybit.markets(linear, reply("linear", items, nextPageCursor="offset%3D1000"))
    assert more == linear + "&cursor=offset%3D1000"
    for fields in ({}, {"nextPageCursor": None}, {"nextPageCursor": " "}):
        with pytest.raises(FetchError) as caught:
            bybit.markets(linear, reply("linear", items, **fields))
        assert caught.value.code == "form"


def test_country_block_keeps_the_reason_after_a_long_html_header():
    body = b"<html><head>" + b" " * 1600 + b"</head><p>Unavailable in your country.</p></html>"
    with pytest.raises(FetchError, match="Unavailable in your country") as caught:
        bybit.check(403, {}, body)
    assert caught.value.code == "country"

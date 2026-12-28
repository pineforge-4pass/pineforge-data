"""Invented Exchange replies, independent of the transport and file writer."""

from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import coinbase, house
from pineforge_data.fetch._types import FetchError, Market, checked_pages

START = 1_704_067_200_000  # 2024-01-01 00:00 UTC
PRODUCTS = "https://api.exchange.coinbase.com/products"
LIST = b"""[{
    "id":"AB-CD","base_currency":"AB","quote_currency":"CD",
    "quote_increment":"0.000000000000000001","base_increment":"0.0500","status":"online"
}]"""


def test_half_open_page_seam_even_if_the_exchange_includes_both_ends() -> None:
    assert list(coinbase.market_urls()) == [PRODUCTS]
    [pair], cursor = coinbase.markets(PRODUCTS, LIST)
    assert cursor is None
    assert (pair.symbol, pair.ticker, pair.base, pair.quote, pair.kind) == (
        "AB-CD", "ABCD", "AB", "CD", "spot",
    )
    assert (pair.price_step, pair.size_step) == ("0.000000000000000001", "0.0500")
    assert pair.first_ms is pair.stop_ms is None
    seam = 1_704_085_140_000  # 04:59 UTC belongs to the second page.
    stop = 1_704_085_200_000
    first, second = coinbase.pages(pair, "1m", START, stop)
    assert (first.start_ms, first.stop_ms, second.start_ms, second.stop_ms) == (
        START, seam, seam, stop,
    )
    assert urlsplit(first.url)._replace(query="").geturl() == PRODUCTS + "/AB-CD/candles"
    assert parse_qs(urlsplit(first.url).query) == {
        "granularity": ["60"],
        "start": ["2024-01-01T00:00:00Z"],
        "end": ["2024-01-01T04:58:59Z"],
    }
    assert parse_qs(urlsplit(second.url).query) == {
        "granularity": ["60"],
        "start": ["2024-01-01T04:59:00Z"],
        "end": ["2024-01-01T04:59:59Z"],
    }
    assert list(coinbase.pages(pair, "1m", seam, stop)) == [second]


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("first,stop", [(292, 299), (298, 299), (0, 299), (8, 31)])
def test_inclusive_exchange_never_sends_the_next_opening(first, stop, retry):
    venue = house("coinbase")
    request, = venue.markets()
    item, = venue.read_markets(request, {}, LIST)["items"]
    start_ms, end_ms = START + first * 60_000, START + stop * 60_000
    question, = venue.questions(item, "1m", start_ms, end_ms, retry)
    assert (question["a"], question["b"]) == (start_ms, end_ms)
    assert venue.layout(question)["unit"] == "s"
    query = parse_qs(urlsplit(question["url"]).query)
    a, b = (int(datetime.fromisoformat(query[k][0]).timestamp()) for k in ("start", "end"))
    # The server filters both endpoints inclusively, before any local clipping.
    outside = end_ms // 1000
    for trades in ([outside], [outside - 60, outside], range(outside, START // 1000 - 61, -60)):
        sent = [t for t in trades if a <= t <= b]
        assert sent == [t for t in trades if start_ms <= t * 1000 < end_ms]


@pytest.mark.parametrize("size", ["1m", "5m", "15m", "1h", "6h", "1d"])
@pytest.mark.parametrize("count,retry", [(299, False), (1, True), (37, True)])
def test_fresh_pages_keep_every_opening_and_fit_the_exchange_limit(size, count, retry):
    venue = house("coinbase")
    item, = venue.read_markets(venue.markets()[0], {}, LIST)["items"]
    step = coinbase.SIZES[size]
    a = START + 299 * step
    b = a + count * step
    original, = venue.questions(item, size, a, b, retry)
    saved = original.copy()
    urls = {original["url"]}
    for attempt in (1, 2, 3):
        fresh = venue.fresh(original, attempt)
        assert original == saved and fresh is not None
        assert fresh == {**original, "url": fresh["url"]}
        assert fresh["url"] not in urls
        urls.add(fresh["url"])
        assert venue.layout(fresh) == venue.layout(original)
        url = urlsplit(fresh["url"])
        assert url._replace(query="").geturl() == PRODUCTS + "/AB-CD/candles"
        params = parse_qs(url.query, strict_parsing=True)
        assert params["granularity"] == [str(step // 1000)]
        start, end = (
            int(datetime.fromisoformat(params[key][0]).timestamp()) * 1000
            for key in ("start", "end")
        )
        assert 17_000 <= a - start <= 43_000 and end == b - 1000
        assert end // step - start // step + 1 <= 300
        # Even a server including both endpoints must keep the first and exclude the next.
        offered = range(a - step, b + step, step)
        assert [t for t in offered if start <= t <= end] == list(range(a, b, step))
        assert venue.classify(fresh, 200, {}, b"[]")["kind"] == "ok"
        assert venue.classify(fresh, 200, {}, b'{"message":"NotFound"}')["kind"] == "market"
        assert venue.classify(fresh, 503, {}, b"[]")["kind"] == "retry"
        for bad in (dict(fresh, a=a-step), dict(fresh, url=fresh["url"] + "&start=0")):
            with pytest.raises(FetchError):
                venue.layout(bad)
            assert venue.classify(bad, 200, {}, b"[]")["kind"] == "format"


def test_no_replan_for_catalogues_unsafe_routes_or_invalid_attempts():
    venue = house("coinbase")
    item, = venue.read_markets(venue.markets()[0], {}, LIST)["items"]
    original, = venue.questions(item, "1m", START, START + 60_000, False)
    for attempt in (0, -1, 4, True):
        assert venue.fresh(original, attempt) is None
    for name in ("coinbase", "okx", "bybit", "binance"):
        provider = house(name)
        assert provider.fresh(provider.markets()[0], 1) is None
    with pytest.raises(FetchError):
        venue.fresh(dict(original, url=original["url"].replace("AB-CD", "BB-CD")), 1)


def test_product_id_must_agree_with_both_currencies() -> None:
    with pytest.raises(FetchError) as bad:
        coinbase.markets(PRODUCTS, LIST.replace(b"AB-CD", b"CD-AB"))
    assert bad.value.code == "form"


def test_error_envelope_is_not_an_empty_page() -> None:
    coinbase.check(200, {}, b"[]")
    with pytest.raises(FetchError) as bad:
        coinbase.check(200, {}, b'{"message":"NotFound"}')
    assert bad.value.code == "market"


def test_exchange_facts_and_native_sizes() -> None:
    assert coinbase.NAME == "COINBASE"
    assert coinbase.PER_MINUTE == 300
    assert coinbase.CONCURRENCY == 1
    assert coinbase.QUIET is True
    assert coinbase.TERMS == "https://www.coinbase.com/legal/market_data"
    venue = house("COINBASE")
    assert venue.describe()["notes"] == []
    for size in coinbase.SIZES:
        assert venue.notes(size) == []
    assert coinbase.SIZES == {
        "1m": 60_000, "5m": 300_000, "15m": 900_000,
        "1h": 3_600_000, "6h": 21_600_000, "1d": 86_400_000,
    }


@pytest.mark.parametrize(
    ("size", "seconds"),
    [("1m", 60), ("5m", 300), ("15m", 900), ("1h", 3600), ("6h", 21600), ("1d", 86400)],
)
def test_every_page_can_be_requested_independently(size: str, seconds: int) -> None:
    step = seconds * 1000
    start, stop = START + step, START + 603 * step
    pair = Market("Z9-B", "Z9B", "Z9", "B", "spot")
    pages = list(checked_pages(coinbase.pages(pair, size, start, stop), start, stop, step))
    assert [p.stop_ms - p.start_ms for p in pages] == [299 * step, 299 * step, 4 * step]
    for page in pages:
        url = urlsplit(page.url)
        assert url.path == "/products/Z9-B/candles"
        query = parse_qs(url.query)
        assert query["granularity"] == [str(seconds)]
        begin, end = (datetime.fromisoformat(query[k][0]) for k in ("start", "end"))
        assert int(begin.timestamp()) * 1000 == page.start_ms
        assert int(end.timestamp()) * 1000 == page.stop_ms - 1000
        assert (end - begin).total_seconds() // seconds + 1 <= 300
        assert list(coinbase.pages(pair, size, page.start_ms, page.stop_ms)) == [page]


@pytest.mark.parametrize("size,offset,length", [
    ("4h", 0, 14_400_000), ("1m", 1, 60_000), ("1m", 0, 59_999), ("1m", 0, 0),
    ("1m", 0, -60_000),
])
def test_invalid_request_has_no_pages(size: str, offset: int, length: int) -> None:
    pair = Market("AB-CD", "ABCD", "AB", "CD", "spot")
    with pytest.raises(FetchError) as bad:
        list(coinbase.pages(pair, size, START + offset, START + offset + length))
    assert bad.value.code == "form"


@pytest.mark.parametrize("pair", [
    Market("AB-CD", "ABCD.P", "AB", "CD", "perpetual"),
    Market("AB-CD", "CDAB", "CD", "AB", "spot"),
    Market("AB-CD", "CDAB", "AB", "CD", "spot"),
    Market("A/B-CD", "A/BCD", "A/B", "CD", "spot"),
])
def test_wrong_market_cannot_be_used_as_an_exchange_pair(pair: Market) -> None:
    with pytest.raises(FetchError) as bad:
        list(coinbase.pages(pair, "1m", START, START + 60_000))
    assert bad.value.code == "market"


@pytest.mark.parametrize("status", [b"offline", b"delisted"])
def test_list_keeps_suspended_pair_history_without_inventing_its_end(status: bytes) -> None:
    other = LIST.replace(b"AB", b"Z9").replace(b"online", status)
    other = other.replace(b"0.0500", b"0.00000000000000000000012300")
    other = other.replace(b"0.000000000000000001", b"1.2500")
    markets, cursor = coinbase.markets(PRODUCTS, LIST[:-1] + b"," + other[1:])
    assert [(m.symbol, m.ticker, m.volume, m.stop_ms) for m in markets] == [
        ("AB-CD", "ABCD", "base", None), ("Z9-CD", "Z9CD", "base", None),
    ]
    assert (markets[1].price_step, markets[1].size_step) == (
        "1.2500", "0.00000000000000000000012300",
    )
    assert cursor is None


@pytest.mark.parametrize("body", [
    b"[]", b"[null]", b"{}", b"[{", LIST.replace(b"AB", b"CD"),
    LIST.replace(b"0.0500", b"0.0000"), LIST.replace(b"0.0500", b"-1"),
    LIST.replace(b"0.0500", b"NaN"), LIST.replace(b'"0.0500"', b"0.0500"),
    LIST.replace(b"AB", b"AB?"), LIST.replace(b"quote_increment", b"other"),
    LIST.replace(b"base_increment", b"other"), LIST.replace(b"0.0500", b"1e-6"),
    LIST[:-1] + b"," + LIST[1:],
])
def test_bad_catalogue_does_not_become_an_unknown_market(body: bytes) -> None:
    with pytest.raises(FetchError) as bad:
        coinbase.markets(PRODUCTS, body)
    assert bad.value.code == "form"


@pytest.mark.parametrize("status,message,code", [
    (400, "Invalid product ID", "market"), (404, "NotFound", "market"),
    (200, "Unknown product", "market"), (200, "Too many requests", "wait"),
    (451, "Access denied", "country"), (403, "Not available in your region", "country"),
    (403, "Forbidden", "form"), (400, "Invalid granularity", "form"),
    (404, "No such route", "form"),
    (503, "Service unavailable", "retry"), (200, "Unexpected error", "form"),
])
def test_preserve_the_provider_reason(status: int, message: str, code: str) -> None:
    with pytest.raises(FetchError) as bad:
        coinbase.check(status, {}, b'{"message":"' + message.encode() + b'"}')
    assert bad.value.code == code
    expected = {
        "market": f"Coinbase: {message}",
        "country": f'Coinbase doesn\'t answer from this location ("{message}").',
        "wait": f"Coinbase asked us to wait ({message}).",
        "retry": f"Coinbase answered with an error (HTTP {status}).",
        "form": f"Coinbase sent an answer that this command can't read ({message}).",
    }
    assert str(bad.value) == expected[code]


@pytest.mark.parametrize("status,body,kind", [
    (500, b'{"message":"Server error in this region"}', "retry"),
    (503, b"Country lookup unavailable", "retry"),
    (502, b"Bad gateway", "retry"),
    (403, b'{"message":"Access blocked from your country"}', "region"),
])
def test_http_status_before_location_words(status, body, kind):
    venue = house("coinbase")
    assert venue.classify(venue.markets()[0], status, {}, body)["kind"] == kind


def test_long_wait_is_not_shortened() -> None:
    with pytest.raises(FetchError) as limited:
        coinbase.check(429, {"retry-after": "3600"}, b"")
    assert (limited.value.code, limited.value.wait) == ("wait", 3600)


@pytest.mark.parametrize("left,right", [("9", "0.0120"), ("0.0120", "9")])
def test_escaped_duplicate_step_is_not_a_listing(left: str, right: str) -> None:
    keys = f'"quote_increment":"{left}","quote_\\u0069ncrement":"{right}"'
    data = LIST.replace(b'"quote_increment":"0.000000000000000001"', keys.encode())
    provider = house("COINBASE")
    with pytest.raises(FetchError) as error:
        provider.read_markets(provider.markets()[0], {}, data)
    assert error.value.code == "form"


@pytest.mark.parametrize("delay", ["7", "3600", "9007199254740993", "9" * 320, "3.4", "-1"])
def test_delays_are_exact_or_refused(delay: str) -> None:
    provider = house("coinbase")
    reply = provider.classify(provider.markets()[0], 429, {"retry-after": delay}, b"rate limit")
    if delay in ("7", "3600", "9007199254740993"):
        assert reply["kind"] == "wait" and reply["seconds"] == int(delay)
    else:
        assert reply["kind"] == "format"


@pytest.mark.parametrize("body", [b"", b"null", b"{", b"{}", b"<html>error</html>", b"[["])
def test_bad_or_partial_reply_is_not_silence(body: bytes) -> None:
    with pytest.raises(FetchError) as bad:
        coinbase.check(200, {}, body)
    assert bad.value.code in {"form", "retry"}


@pytest.mark.parametrize("body", [b'[[123,"83.51479",', b'{"broken":"83.51479"}'])
def test_malformed_success_never_prints_the_candle_body(body: bytes) -> None:
    for status, code in ((200, "form"), (429, "wait"), (451, "country")):
        with pytest.raises(FetchError) as caught:
            coinbase.check(status, {}, body)
        assert caught.value.code == code
        if status == 200:
            assert "83.51479" not in str(caught.value)
            assert "Coinbase" in str(caught.value)


def test_rust_layout_uses_bucket_seconds_and_low_high_open_order() -> None:
    assert coinbase.HOSTS == ["api.exchange.coinbase.com"]
    [pair], _ = coinbase.markets(PRODUCTS, LIST)
    [page] = coinbase.pages(pair, "15m", START, START + 900_000)
    label = coinbase.tag(pair, page)
    question = {"url": page.url, "a": page.start_ms, "b": page.stop_ms, "tag": label}
    assert coinbase.layout(question) == {
        "format": "json", "path": [], "columns": [0, 3, 2, 1, 4, 5],
        "unit": "s", "skip": 0, "width": 6, "witness": "exact",
    }
    with pytest.raises(FetchError) as bad:
        coinbase.layout({**question, "tag": "perpetual:ms"})
    assert bad.value.code == "form"
    with pytest.raises(FetchError):
        coinbase.tag(Market("C-D", "CD", "C", "D", "spot"), page)


@pytest.mark.parametrize("extra", [
    b'"id":"OTHER-CD"',
    b'"quote_increment":"1"',
    b'"base_increment":"0"',
    b'"product_type":"FUTURE"',
])
def test_conflicting_metadata_cannot_select_a_different_contract(extra: bytes) -> None:
    body = LIST.replace(b"{", b"{" + extra + b",")
    with pytest.raises(FetchError) as bad:
        coinbase.markets(PRODUCTS, body)
    assert bad.value.code == "form"


def test_disabled_spot_product_with_integer_size_can_still_be_requested() -> None:
    body = LIST.replace(b'"status":"online"', b'"product_type":"SPOT","trading_disabled":true')
    body = body.replace(b"0.0500", b"10").replace(b"AB", b"0XYZ")
    coinbase.check(200, {}, body)
    [pair], _ = coinbase.markets(PRODUCTS, body)
    assert (pair.ticker, pair.size_step) == ("0XYZCD", "10")
    assert pair.first_ms is pair.stop_ms is None
    [page] = coinbase.pages(pair, "6h", 0, 21_600_000)
    question = {"url": page.url, "a": 0, "b": 21_600_000, "tag": coinbase.tag(pair, page)}
    assert coinbase.layout(question)["unit"] == "s"
    with pytest.raises(FetchError):
        coinbase.layout({**question, "b": 43_200_000})
    with pytest.raises(FetchError):
        coinbase.layout({**question, "url": page.url.replace("0XYZ-CD", "AB-CD")})


def test_array_with_a_provider_error_is_not_a_successful_response() -> None:
    row = b"[0,1.0,3.00,2,1.25,0.000000000000000000001]"
    coinbase.check(200, {}, b"[" + row + b"]")
    with pytest.raises(FetchError) as bad:
        coinbase.check(200, {"retry-after": "425"}, b"[" + row + b',{"message":"Rate limited"}]')
    assert (bad.value.code, bad.value.wait) == ("wait", 425)
    assert "Rate limited" in str(bad.value)

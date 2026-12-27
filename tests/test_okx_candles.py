"""Offline checks for OKX requests and replies, using invented instruments."""

import json
from dataclasses import replace
from decimal import localcontext
from urllib.parse import parse_qsl, urlsplit

import pytest

from pineforge_data.fetch import house, okx
from pineforge_data.fetch._types import FetchError, ListingFault, Market

START = 1_800_000_000_000
MINUTE = 60_000
SPOT = Market("FEN-USDT", "FENUSDT", "FEN", "USDT", "spot")
SWAP = Market("FEN-USDT-SWAP", "FENUSDT.P", "FEN", "USDT", "perpetual")


def test_seconds_limit_is_not_a_general_history_limit() -> None:
    venue = house("OKX")
    assert venue.describe()["notes"] == []
    assert venue.notes("1m") == []
    assert venue.notes("1s") == [
        "OKX advertises three months of one-second candles. Older bars may also be available."
    ]
    assert venue.notes("1d") == []
    assert house("BINANCE").notes("1s") == []
    assert venue.notes("1m") == []
    assert venue.describe()["notes"] == []


def reply(*rows: object, code: str = "0", msg: str = "") -> bytes:
    return json.dumps({"code": code, "msg": msg, "data": rows}).encode()


def test_two_exclusive_cursors_leave_no_gap_at_the_300_bar_seam() -> None:
    stop = 1_800_018_060_000
    first, last = okx.pages(SPOT, "1m", START, stop)
    assert (first.start_ms, first.stop_ms) == (START, 1_800_018_000_000)
    assert (last.start_ms, last.stop_ms) == (1_800_018_000_000, stop)
    for page, after, before, limit in [
        (first, "1800018000000", "1799999999999", "300"),
        (last, "1800018060000", "1800017999999", "1"),
    ]:
        url = urlsplit(page.url)
        assert (url.scheme, url.netloc, url.path) == (
            "https", "openapi.okx.com", "/api/v5/market/history-candles"
        )
        assert sorted(parse_qsl(url.query)) == [
            ("after", after), ("bar", "1m"), ("before", before),
            ("instId", "FEN-USDT"), ("limit", limit),
        ]
    assert list(okx.pages(SPOT, "1m", last.start_ms, stop)) == [last]


def test_daily_perpetual_uses_utc_not_the_local_day_or_spot_pair() -> None:
    day = 1_799_971_200_000
    page, = okx.pages(SWAP, "1d", day, day + 86_400_000)
    query = dict(parse_qsl(urlsplit(page.url).query))
    assert query["bar"] == "1Dutc"
    assert query["instId"] == "FEN-USDT-SWAP"


@pytest.mark.parametrize(
    ("code", "reason"),
    [("51001", "market"), ("50051", "country"), ("50011", "wait"),
     ("50026", "retry"), ("59999", "form")],
)
def test_logical_error_is_never_empty_history(code: str, reason: str) -> None:
    okx.check(200, {}, reply())
    message = "This feature is unavailable here."
    with pytest.raises(FetchError) as failure:
        okx.check(200, {}, reply(code=code, msg=message))
    assert failure.value.code == reason
    assert message in str(failure.value)


def test_same_underlying_has_separate_spot_and_swap_listings() -> None:
    urls = {dict(parse_qsl(urlsplit(url).query))["instType"]: url for url in okx.market_urls()}
    assert set(urls) == {"SPOT", "SWAP"}
    common = {"state": "live", "tickSz": "0.00010", "lotSz": "0.20",
              "listTime": "1799000000000", "expTime": "1802000000000"}
    spot = dict(common, instType="SPOT", instId="FEN-USDT", baseCcy="FEN", quoteCcy="USDT")
    swap = dict(common, instType="SWAP", instId="FEN-USDT-SWAP", uly="FEN-USDT",
                baseCcy="", quoteCcy="", ctType="linear", ctValCcy="FEN", ctVal="0.03")
    for kind, row, expected, step in [
        ("SPOT", spot, SPOT, "0.20"), ("SWAP", swap, SWAP, "0.006")
    ]:
        markets, cursor = okx.markets(urls[kind], reply(row))
        assert cursor is None
        market, = markets
        assert (market.symbol, market.ticker, market.kind) == (
            expected.symbol, expected.ticker, expected.kind
        )
        assert (market.base, market.quote, market.volume) == ("FEN", "USDT", "base")
        assert (market.price_step, market.size_step) == ("0.00010", step)
        assert (market.first_ms, market.stop_ms) == (1_799_000_000_000, 1_802_000_000_000)
    with pytest.raises(FetchError, match="OKX"):
        okx.markets(urls["SPOT"], reply(swap))
    with pytest.raises(FetchError, match="OKX"):
        okx.markets(urls["SPOT"], reply(dict(spot, baseCcy="USDT", quoteCcy="FEN")))


def test_native_family_not_just_underlying_identifies_a_swap() -> None:
    url, = [url for url in okx.market_urls() if url.endswith("instType=SWAP")]
    row = {"instType": "SWAP", "state": "live", "uly": "FEN-USD",
           "tickSz": "0.01", "lotSz": "1", "expTime": ""}
    inverse = dict(row, instId="FEN-USD-SWAP", instFamily="FEN-USD", ctType="inverse",
                   ctValCcy="USD", ctVal="100")
    linear = dict(row, instId="FEN-USD_UM-SWAP", instFamily="FEN-USD_UM", ctType="linear",
                  ctValCcy="FEN", ctVal="10")
    listings, _ = okx.markets(url, reply(inverse, linear))
    # An inverse contract must be valued in quote, not just labeled inverse.
    wrong = dict(inverse, ctValCcy="FEN", settleCcy="USD")
    with pytest.raises(FetchError) as invalid:
        okx.markets(url, reply(wrong))
    assert invalid.value.code == "form"
    mixed, _ = okx.markets(url, reply(linear, wrong))
    assert mixed == [*listings, ListingFault("FEN-USD-SWAP", "FENUSD.P", str(invalid.value))]
    # An inverse contract has no fixed step in coins. Never route its name to the linear one.
    market, = listings
    assert market.ticker != "FENUSD.P"
    assert (market.base, market.quote, market.stop_ms) == ("FEN", "USD", None)
    assert market.size_step == "10"
    page, = okx.pages(market, "1m", START, START + MINUTE)
    assert dict(parse_qsl(urlsplit(page.url).query))["instId"] == "FEN-USD_UM-SWAP"
    with pytest.raises(FetchError):
        okx.markets(url, reply(dict(linear, uly="USD-FEN")))


def test_base_step_depends_on_lot_and_contract_value_without_rounding() -> None:
    url, = [url for url in okx.market_urls() if url.endswith("instType=SWAP")]
    row = {"instType": "SWAP", "state": "live", "uly": "AVE-USDT",
           "instId": "AVE-USDT-SWAP", "ctType": "linear", "ctValCcy": "AVE",
           "tickSz": "0.000000000000000001", "lotSz": "0.00000000000000003", "ctVal": "0.007"}
    with localcontext() as ctx:
        ctx.prec = 2
        for face, expected in [
            ("0.007", "0.00000000000000000021"),
            ("0.12345", "0.0000000000000000037035"),
            ("100", "0.000000000000003"),
        ]:
            listings, _ = okx.markets(url, reply(dict(row, ctVal=face)))
            market, = listings
            assert market.price_step == "0.000000000000000001"
            assert market.size_step == expected
    for bad in [
        dict(row, ctValCcy="USDT"), dict(row, ctVal=""), dict(row, ctVal=0.007),
        dict(row, ctVal="-1"), dict(row, ctValCcy=""), dict(row, lotSz=None),
        dict(row, tickSz="1e-7"), dict(row, ctType="undefined"),
        {key: value for key, value in row.items() if key != "ctVal"},
    ]:
        with pytest.raises(FetchError):
            okx.markets(url, reply(bad))


@pytest.mark.parametrize("market", [
    replace(SPOT, symbol=SWAP.symbol), replace(SWAP, kind="spot"),
    replace(SPOT, base="USDT", quote="FEN"), replace(SPOT, ticker=SWAP.ticker),
    replace(SPOT, symbol="FEN-USDT&after=1"),
])
def test_inconsistent_listing_cannot_request_a_different_market(market: Market) -> None:
    with pytest.raises(FetchError) as failure:
        list(okx.pages(market, "1m", START, START + MINUTE))
    assert failure.value.code == "market"


@pytest.mark.parametrize(("status", "body", "reason"), [
    (200, b'{"code":0,"data":[]}', "form"),
    (200, b'{"code":"0","data":null}', "form"),
    (200, b'{"code":"0","data":{}', "form"),
    (200, b'{"code":"51001","code":"0","data":[]}', "form"),
    (200, b'[]', "form"),
    (200, reply(code="51024"), "country"),
    (403, reply(code="50051"), "country"),
    (451, b"Access unavailable in this country.", "country"),
    (403, b"Forbidden", "form"),
    (503, b"Unavailable", "retry"),
    (400, reply(code="50004"), "retry"),
])
def test_http_and_bad_envelopes(status: int, body: bytes, reason: str) -> None:
    with pytest.raises(FetchError) as failure:
        okx.check(status, {}, body)
    assert failure.value.code == reason


@pytest.mark.parametrize(("status", "body"), [(429, b""), (200, reply(code="50040"))])
def test_long_wait_is_not_shortened(status: int, body: bytes) -> None:
    with pytest.raises(FetchError) as failure:
        okx.check(status, {"retry-after": "3600"}, body)
    assert (failure.value.code, failure.value.wait) == ("wait", 3600)


@pytest.mark.parametrize(("body", "sentence"), [
    (b"<html><head><title>Busy</title><script>secretScript()</script></head>"
     b"<body><p>Please <strong>wait</strong> &amp; try later.</p></body></html>",
     "Please wait & try later."),
    (b"<title>Just a moment...</title><style>hidden</style><script>hidden</script>",
     "Just a moment..."),
    (b"<body><script>hidden</script></body>", "OKX asked us to wait."),
    (reply(code="50011", msg="Pause for a while."), "Pause for a while."),
])
def test_challenge_is_a_wait_with_the_exchange_explanation(body: bytes, sentence: str) -> None:
    venue = house("OKX")
    headers = {"cf-mitigated": "challenge", "retry-after": "420"}
    response = venue.classify(venue.markets()[0], 429, headers, body)
    assert (response["kind"], response["seconds"]) == ("wait", 420)
    assert sentence in response["message"]
    for noise in ("invalid response", "<", "secretScript", "hidden"):
        assert noise not in response["message"]
    if body.startswith(b"<"):
        assert venue.classify(venue.markets()[0], 200, headers, body)["kind"] == "format"


def test_catalogue_checks_the_envelope_and_metadata_of_every_live_pair() -> None:
    url, = [url for url in okx.market_urls() if url.endswith("instType=SPOT")]
    assert url == "https://openapi.okx.com/api/v5/public/instruments?instType=SPOT"
    row = {"instId": "ALP-A2", "instType": "SPOT", "state": "live",
           "baseCcy": "ALP", "quoteCcy": "A2", "tickSz": "0.002", "lotSz": "3"}
    assert okx.markets(url, reply(row, dict(row, state="test"))) == (
        [Market("ALP-A2", "ALPA2", "ALP", "A2", "spot", "0.002", "3")], None
    )
    for body in [
        reply(code="50026"), reply(False), reply(row, row), reply(dict(row, tickSz="0")),
        reply(dict(row, lotSz="NaN")), reply(dict(row, listTime="soon")),
        reply(dict(row, listTime="1800000000000", expTime="1799000000000")),
        reply(dict(row, state="unknown")), reply(dict(row, instId=["ALP-A2"])),
    ]:
        with pytest.raises(FetchError):
            okx.markets(url, body)


def test_policy_and_full_native_pages() -> None:
    assert (okx.NAME, okx.PER_MINUTE, okx.CONCURRENCY, okx.QUIET) == ("OKX", 300, 1, False)
    assert okx.TERMS == "https://www.okx.com/help/terms-of-service"
    assert max(okx.SIZES, key=lambda size: okx.SIZES[size]) == "1d"
    for size, bar, step in [
        ("1s", "1s", 1000), ("3m", "3m", 180000), ("4h", "4H", 14400000),
        ("6h", "6Hutc", 21600000), ("12h", "12Hutc", 43200000), ("1d", "1Dutc", 86400000),
    ]:
        assert okx.SIZES[size] == step
        start = 1_704_067_200_000  # 2024-01-01 UTC
        pages = list(okx.pages(SPOT, size, start, start + 600 * step))
        assert len(pages) == 2
        assert pages[0].stop_ms == pages[1].start_ms == start + 300 * step
        assert dict(parse_qsl(urlsplit(pages[0].url).query))["bar"] == bar


@pytest.mark.parametrize(("size", "start", "stop"), [
    ("8h", START, START + 28_800_000), ("1m", START + 1, START + MINUTE + 1),
    ("1m", START, START + MINUTE - 1), ("1m", START, START - MINUTE),
])
def test_refuse_unsupported_or_partial_requests(size: str, start: int, stop: int) -> None:
    with pytest.raises(FetchError):
        list(okx.pages(SPOT, size, start, stop))


def test_layout_depends_only_on_the_question_and_selects_base_quantity() -> None:
    assert okx.HOSTS == ["openapi.okx.com"]
    questions: list[dict[str, object]] = []
    for market in [SPOT, SWAP]:
        page, = okx.pages(market, "1m", START, START + MINUTE)
        questions.append({
            "url": page.url, "a": page.start_ms, "b": page.stop_ms,
            "tag": okx.tag(market, page),
        })
    for question, index in [(questions[1], 6), (questions[0], 5)]:
        assert okx.layout(question) == {
            "format": "json", "path": ["data"], "columns": [0, 1, 2, 3, 4, index],
            "unit": "ms", "skip": 0, "closed": [8, "1"],
        }
    with pytest.raises(FetchError):
        okx.layout({"tag": "unknown"})
    with pytest.raises(FetchError):
        okx.tag(SPOT, page)


def test_delisted_history_retains_its_end_and_exact_steps() -> None:
    url, = [url for url in okx.market_urls() if url.endswith("instType=SPOT")]
    row = {"instId": "ALT-USD", "instType": "SPOT", "state": "suspend",
           "baseCcy": "ALT", "quoteCcy": "USD", "tickSz": "0.000000000000000013",
           "lotSz": "1", "listTime": "1700000000001", "expTime": "1710000000001"}
    listings, _ = okx.markets(url, reply(row))
    assert listings == [
        Market("ALT-USD", "ALTUSD", "ALT", "USD", "spot", "0.000000000000000013",
               "1", 1_700_000_000_001, 1_710_000_000_001)
    ]


@pytest.mark.parametrize(("listed", "first"), [
    ("1576476000000", 1_577_836_800_000),  # 16 December 2019, 06:00 UTC
    ("", 1_577_836_800_000), ("1577836800000", None), ("1605772800000", None),
])
def test_no_perpetual_begins_before_2020(listed: str, first: int | None) -> None:
    spot, swap = okx.market_urls()
    common = {"state": "live", "tickSz": "0.1", "lotSz": "1", "listTime": listed}
    (market,), _ = okx.markets(swap, reply(dict(
        common, instType="SWAP", instId="FEN-USDT-SWAP", uly="FEN-USDT", ctType="linear",
        ctValCcy="FEN", ctVal="0.01",
    )))
    assert market.first_ms == (first or int(listed))
    assert ("1 January 2020" in (market.left_out or "")) == (first is not None)
    (market,), _ = okx.markets(spot, reply(dict(
        common, instType="SPOT", instId="FEN-USDT", baseCcy="FEN", quoteCcy="USDT",
    )))
    assert (market.first_ms, market.left_out) == (int(listed) if listed else None, None)


def test_question_rejects_swapped_identifiers_and_stale_resume_bounds() -> None:
    spot, = okx.pages(SPOT, "1m", START, START + MINUTE)
    swap, = okx.pages(SWAP, "1m", START, START + MINUTE)
    question = dict(url=spot.url, a=spot.start_ms, b=spot.stop_ms, tag=okx.tag(SPOT, spot))
    for wrong in [
        dict(question, tag=okx.tag(SWAP, swap)),
        dict(question, url=spot.url.replace("FEN-USDT", "HIL-USDT")),
        dict(question, a=START - MINUTE), dict(question, b=START + 2 * MINUTE),
        dict(question, url=spot.url + "&instId=FEN-USDT-SWAP"),
    ]:
        with pytest.raises(FetchError):
            okx.layout(wrong)
    with pytest.raises(FetchError):
        okx.tag(SPOT, replace(spot, start_ms=START - MINUTE))


def test_coin_margined_family_cannot_bypass_the_linear_only_catalogue() -> None:
    inverse = Market("TAU-USD-SWAP", "TAUUSD.P", "TAU", "USD", "perpetual")
    with pytest.raises(FetchError):
        list(okx.pages(inverse, "1m", START, START + MINUTE))
    url, = [url for url in okx.market_urls() if url.endswith("instType=SWAP")]
    row = dict(instType="SWAP", instId="TAU-USD_UM-SWAP", instFamily="TAU-USD_UM",
               uly="TAU-USD", ctType="linear", ctValCcy="TAU", ctVal="0.05",
               tickSz="1.0", lotSz="30", state="post_only", settleCcy="USDⓈ")
    listings, _ = okx.markets(url, reply(row))
    market, = listings
    assert market.size_step == "1.5"
    for wrong in [
        dict(row, instId=inverse.symbol, instFamily="TAU-USD"),
        dict(row, instId="TAU-USDT_UM-SWAP", instFamily="TAU-USDT_UM", uly="TAU-USDT"),
        dict(row, settleCcy="TAU"), dict(row, quoteCcy="TAU"), dict(row, baseCcy="USD"),
    ]:
        with pytest.raises(FetchError):
            okx.markets(url, reply(wrong))


@pytest.mark.parametrize(("status", "body", "reason"), [
    (200, reply(code="50046", msg="Maintenance in progress."), "retry"),
    (200, reply(code="50001", msg="Temporarily unavailable."), "retry"),
    (200, b'{"code":"0","data":[],"other":1e99999999999999999999}', "form"),
    (200, b'{"code":"0","data":[],"other":NaN}', "form"),
    (503, b'{"code":"50026","code":"0","data":[]}', "retry"),
    (429, b'{"code":"0","data":NaN}', "wait"),
    (451, b'{"code":"0","data":[],"data":null}', "country"),
])
def test_temporary_failures_and_invalid_error_bodies(
    status: int, body: bytes, reason: str
) -> None:
    with pytest.raises(FetchError) as failure:
        okx.check(status, {"retry-after": "615"}, body)
    assert failure.value.code == reason
    if reason == "wait":
        assert failure.value.wait == 615

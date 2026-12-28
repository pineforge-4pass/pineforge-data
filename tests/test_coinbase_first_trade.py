"""Coinbase discovery must never step past a possible first candle."""

import json
from datetime import UTC, datetime

import pytest

from pineforge_data.fetch import FetchError, coinbase, house
from pineforge_data.fetch._types import Market

PAIR = Market("MIST-FOG", "MISTFOG", "MIST", "FOG", "spot")
URL = "https://api.exchange.coinbase.com/products/MIST-FOG/trades?limit=1&after=2"
TIMESTAMP = "2013-06-30T17:49:59.999999Z"
TRADE = {"trade_id": 1, "time": TIMESTAMP}
EXACT = int(datetime(2013, 6, 30, 17, 49, 59, tzinfo=UTC).timestamp()) * 1000 + 999
DAY = 86_400_000
HOUR = 3_600_000
TRADE_DAY = EXACT // DAY * DAY


def body(*rows):
    return json.dumps(rows).encode()


@pytest.mark.parametrize("size", ["1h", "6h", "1d"])
def test_hour_and_larger_never_ask_for_trade_one(size):
    assert coinbase.oldest(PAIR, size, [], TRADE_DAY - 20 * DAY, TRADE_DAY + DAY) is None


@pytest.mark.parametrize("size", ["1m", "5m", "15m"])
def test_trade_one_preserves_its_whole_utc_day_and_exact_time(size):
    q = coinbase.oldest(PAIR, size, [])
    assert q["url"] == URL
    data = body(TRADE)
    venue = house("COINBASE")
    assert venue.classify(q, 200, {}, data) == {"kind": "ok"}
    assert venue.first_trade_ms(data) == EXACT
    opening = coinbase.oldest(PAIR, size, [(q, {}, data)], start=TRADE_DAY, end=TRADE_DAY + DAY)
    assert opening == TRADE_DAY


def day_row(day):
    return [day // 1000, 1, 1, 1, 1, 0]


def before(step, cursor):
    stop = min(cursor + 300 * step, TRADE_DAY)
    return {"tag": "first-before", "a": cursor, "b": stop,
            "url": coinbase._url(PAIR.symbol, step, cursor, stop)}


def witness(start, *pages, end=TRADE_DAY + DAY, size="1m", hours=()):
    replies = []
    probe = coinbase.oldest(PAIR, size, replies, start, end)
    assert probe["url"] == URL
    replies.append((probe, {}, body(TRADE)))
    for step, answers in ((DAY, pages), (HOUR, hours)):
        cursor = start // step * step
        for page in answers:
            q = coinbase.oldest(PAIR, size, replies, start, end)
            assert q == before(step, cursor)
            assert house("COINBASE").classify(q, 200, {}, page)["kind"] in ("ok", "missing")
            replies.append((q, {}, page))
            cursor = q["b"]
    return coinbase.oldest(PAIR, size, replies, start, end)


@pytest.mark.parametrize("size", ["1m", "5m", "15m"])
@pytest.mark.parametrize("days", [1, 299, 300, 301, 600, 601, 15_000])
def test_exact_daily_coverage_before_trade_one(days, size):
    start = TRADE_DAY - days * DAY
    # Replay the entire history once, even for ranges with over a thousand pages.
    replies = [({"url": URL, "tag": "first-trade"}, {}, body(TRADE))]
    for step in (DAY, HOUR):
        for cursor in range(start, TRADE_DAY, 300 * step):
            replies.append((before(step, cursor), {}, b"[]"))
    assert coinbase.oldest(PAIR, size, replies, start, TRADE_DAY + DAY) == TRADE_DAY


@pytest.mark.parametrize("size", ["1m", "5m", "15m"])
@pytest.mark.parametrize("hours", [299, 300, 301])
@pytest.mark.parametrize("minutes", [0, 45])
def test_hours_follow_days_from_the_first_partial_hour(size, hours, minutes):
    start = TRADE_DAY - hours * HOUR + minutes * 60_000
    pages = [b"[]"] * ((hours + 299) // 300)
    assert witness(start, b"[]", size=size, hours=pages) == TRADE_DAY


@pytest.mark.parametrize("page", [b"[{}]", b"null", b"false", b"0", b"[] trailing", b"{"])
def test_a_bad_page_of_hours_cancels_the_skip_at_once(page):
    start = TRADE_DAY - 601 * HOUR
    assert witness(start, b"[]", hours=[page]) is None
    assert witness(start, b"[]", hours=[b"[]", page]) is None


@pytest.mark.parametrize("size", ["1m", "5m", "15m"])
def test_minutes_begin_at_the_first_hour_that_has_a_candle(size):
    # Most products have one at 00:00 of the month and of the Monday of trade one.
    start = TRADE_DAY - 601 * HOUR
    month, week = start + 7 * HOUR, start + 290 * HOUR
    both = body(day_row(week), day_row(month))
    assert witness(start, b"[]", size=size, hours=[both]) == month
    assert witness(start, b"[]", size=size, hours=[body(day_row(start))]) == start
    late = start + 300 * HOUR
    assert witness(start, b"[]", size=size, hours=[b"[]", body(day_row(late))]) == late
    # A first day in the middle of that hour leaves nothing out either.
    assert witness(start + 45 * 60_000, b"[]", size=size, hours=[body(day_row(start))]) == start


@pytest.mark.parametrize("rows", [
    [day_row(TRADE_DAY - 500 * HOUR), day_row(TRADE_DAY - 400 * HOUR)],
    [day_row(TRADE_DAY - 500 * HOUR)] * 2,
    [day_row(TRADE_DAY - 500 * HOUR + 1000)],
    [day_row(TRADE_DAY - 602 * HOUR)],
    [day_row(TRADE_DAY - 301 * HOUR)],
    [day_row(TRADE_DAY - 500 * HOUR)[:-1]],
    [day_row(TRADE_DAY - 400 * HOUR), None],
])
def test_hours_in_disorder_leave_nothing_out(rows):
    assert witness(TRADE_DAY - 601 * HOUR, b"[]", hours=[body(*rows)]) is None


def test_only_matching_hour_questions_may_fall_back():
    start = TRADE_DAY - 301 * HOUR
    venue = house("COINBASE")
    hour = witness(start, b"[]")
    assert hour == before(HOUR, start)
    assert venue.classify(hour, 200, {}, b"[]")["kind"] == "ok"
    assert venue.classify(hour, 200, {}, b"{")["kind"] == "missing"
    assert venue.classify(hour, 404, {}, b"{}")["kind"] == "missing"
    assert venue.classify(hour, 429, {}, b"")["kind"] == "wait"
    assert venue.classify(hour, 503, {}, b"")["kind"] == "retry"
    wrong = dict(hour, a=start - HOUR)
    assert venue.classify(wrong, 200, {}, b"[]")["kind"] == "format"
    replies = [(coinbase.oldest(PAIR, "1m", []), {}, body(TRADE)),
               (before(DAY, start // DAY * DAY), {}, b"[]")]
    with pytest.raises(FetchError, match="another request"):
        coinbase.oldest(PAIR, "1m", [*replies, (wrong, {}, b"[]")], start)


def test_any_daily_candle_keeps_the_entire_requested_range():
    a = TRADE_DAY - 602 * DAY
    partial = a + 14 * 3_600_000
    assert witness(partial, body(day_row(a))) is None
    observed = a + 302 * DAY
    rows = body(day_row(observed + DAY), day_row(observed))
    assert witness(partial, b"[]", rows) is None
    assert witness(partial, b"[]", rows, end=observed) is None


def test_only_empty_lists_confirm_the_time_before_trade_one():
    start = TRADE_DAY - 301 * DAY
    assert witness(start, b" [ ]\n", b"[]", hours=[b"[]"] * 25) == TRADE_DAY
    for page in (b"null", b"false", b"0", b'""', b"[{}]", b"[] trailing"):
        assert witness(start, b"[]", page) is None


@pytest.mark.parametrize("bad", [
    b"{}", b"[", b"[null]", body(day_row(TRADE_DAY)), body(day_row(TRADE_DAY - 2 * DAY)),
    body(day_row(TRADE_DAY - DAY), day_row(TRADE_DAY - DAY)),
    body(day_row(TRADE_DAY - DAY + 1000)), body([True, 1, 1, 1, 1, 0]),
    body([0, 1]), body([*day_row(TRADE_DAY - DAY)[:-1], False]),
])
def test_unusable_day_reverts_to_untrimmed_download(bad):
    assert witness(TRADE_DAY - DAY, bad) is None


def test_only_matching_daily_questions_may_fall_back():
    venue = house("COINBASE")
    start = TRADE_DAY - DAY
    q = witness(start)
    assert isinstance(q, dict)
    assert venue.classify(q, 200, {}, b"{")["kind"] == "missing"
    assert venue.classify(q, 404, {}, b"{}")["kind"] == "missing"
    assert venue.classify(q, 503, {}, b"{}")["kind"] == "retry"
    assert venue.classify(q, 429, {}, b"{}")["kind"] == "wait"
    assert venue.classify(q, 451, {}, b"{}")["kind"] == "region"
    wrong = dict(q, a=start - DAY)
    assert venue.classify(wrong, 200, {}, b"[]")["kind"] == "format"
    first = coinbase.oldest(PAIR, "1m", [])
    with pytest.raises(FetchError, match="another request"):
        coinbase.oldest(PAIR, "1m", [(first, {}, body(TRADE)), (wrong, {}, b"[]")], start)


def test_another_products_trade_cannot_set_the_bound():
    probe = coinbase.oldest(PAIR, "1m", [])
    other = body(dict(TRADE, product_id="FOG-MIST"))
    assert coinbase.oldest(PAIR, "1m", [(probe, {}, other)], TRADE_DAY) is None


@pytest.mark.parametrize("bad", [
    body(dict(TRADE, trade_id=n)) for n in (7, 0, True, 1.0, "1", None)
] + [
    body(dict(TRADE, time=t)) for t in (
        None, 1, "2013-06-30", "2013-06-30T17:49:59", "2013-06-31T17:49:59Z",
        "2013-06-30T17:49:60Z", "2013-06-30T17:49:59Zjunk", "1969-12-31T23:59:59Z",
    )
] + [
    b"", b"{", b"[]", b"{}", b"[null]", b'{"message":"NotFound"}',
    body(TRADE, TRADE), body({"trade_id": 1}), body({"time": TIMESTAMP}),
    body(dict(TRADE, error="NotFound")),
    body(TRADE).replace(b'"trade_id":', b'"trade_id": 7, "trade_id":'),
])
def test_unusable_trade_never_trims_or_asks_again(bad):
    q = coinbase.oldest(PAIR, "1m", [])
    assert coinbase.oldest(PAIR, "1m", [(q, {}, bad)]) is None
    assert coinbase.first_trade_ms(bad) is None


def test_only_the_exact_trade_probe_gets_a_missing_endpoint_fallback():
    venue = house("COINBASE")
    q = coinbase.oldest(PAIR, "1m", [])
    missing = b'{"message":"NotFound"}'
    assert venue.classify(q, 404, {}, missing)["kind"] == "missing"
    assert venue.classify(venue.markets()[0], 404, {}, missing)["kind"] == "market"
    assert venue.classify(q, 429, {"retry-after": "7"}, b"")["seconds"] == 7
    assert venue.classify(q, 451, {}, b"")["kind"] == "region"
    assert venue.classify(q, 503, {}, b"")["kind"] == "retry"
    for other in (dict(q, url=URL + "0"), dict(q, tag="markets")):
        assert venue.classify(other, 200, {}, body(TRADE))["kind"] == "format"
        with pytest.raises(FetchError, match="another request"):
            coinbase.oldest(PAIR, "1m", [(other, {}, body(TRADE))])

"""Synthetic histories only. Drive the same request/reply seam as first_opening."""

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import FetchError, house

DAY = 86_400_000
MINUTE = 60_000
MONTH = int(datetime(2022, 4, 1, tzinfo=UTC).timestamp()) * 1000
VENUES = ("BYBIT", "OKX")


def listing(venue, first=None):
    return {
        "id": "FOGBAR" if venue == "BYBIT" else "FOG-BAR", "tv": "FOGBAR",
        "kind": "spot", "base": "FOG", "quote": "BAR", "price_step": "1",
        "size_step": "1", "first_ms": first, "end_ms": None, "volume_unit": "base",
    }


def reply(venue, times, edit_row=None):
    def candle(t):
        tail = ["4"] if venue == "BYBIT" else ["2", "4", "1"]
        row = [str(t), *(["2"] * 5), *tail]
        return edit_row(row) if edit_row else row

    rows = [candle(t) for t in times]
    if venue == "BYBIT":
        return json.dumps({"retCode": 0, "retMsg": "OK", "result": {
            "category": "spot", "symbol": "FOGBAR",
            "list": rows,
        }}).encode()
    assert venue == "OKX"
    return json.dumps({"code": "0", "data": rows}).encode()


def run(venue, size, fine, start, end, *, listed=None, fault=None, edit_row=None):
    adapter, item = house(venue), listing(venue, listed)
    sample = next(adapter.questions(item, size, start, end, True))
    key = "interval" if venue == "BYBIT" else "bar"
    interval = parse_qs(urlsplit(sample["url"]).query)[key]
    cap = 1000 if venue == "BYBIT" else 300
    step = adapter.describe()["sizes"][size]
    replies = []
    while True:
        q = adapter.oldest(item, size, replies, start, end)
        if not isinstance(q, dict):
            return q, [entry[0] for entry in replies]
        assert len(replies) < 48
        assert q["url"] not in {old["url"] for old, _, _ in replies}
        assert house(venue).oldest(item, size, replies, start, end) == q
        params = parse_qs(urlsplit(q["url"]).query)
        assert "before" not in params and "start" not in params
        assert params[key] == interval
        limit = int(params["limit"][0])
        stop = int(params["end"][0]) + 1 if venue == "BYBIT" else int(params["after"][0])
        assert limit in (1, cap) and 0 < stop <= end and stop % step == 0
        assert q["b"] == stop and q["limit"] == limit
        times = sorted((t for t in fine if t < stop), reverse=True)[:limit]
        if fault:
            times = fault(stop, limit, times)
        body = reply(venue, times, edit_row)
        assert adapter.classify(q, 200, {}, body) == {"kind": "ok"}
        replies.append((q, {}, body))


@pytest.mark.parametrize("venue", VENUES)
def test_trailing_fields_preserve_the_first_bar_and_search_plan(venue):
    first = MONTH + 20 * MINUTE
    args = venue, "1m", [first, first + MINUTE], MONTH, MONTH + 30 * MINUTE
    opening, plan = run(*args)
    assert opening == first
    assert run(*args, edit_row=lambda row: [*row, str(MONTH)]) == (first, plan)


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("fault", ["short", "bad_stamp"])
def test_one_unusable_row_in_the_final_page_preserves_the_whole_request(venue, fault):
    first = MONTH + 20 * MINUTE

    def damage(row):
        if row[0] != str(first):
            return row
        return row[:-1] if fault == "short" else [str(first + 1), *row[1:], str(first)]

    opening, plan = run(venue, "1m", [first, first + MINUTE], MONTH, MONTH + 30 * MINUTE,
                        edit_row=damage)
    assert opening is None and plan[-1]["limit"] > 1


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("offset", [0, 6000])
def test_two_year_late_listing_and_two_empty_months(venue, offset):
    early = MONTH + 488 * MINUTE
    dense = range(MONTH + 61 * DAY, MONTH + 91 * DAY, MINUTE)
    opening, plan = run(venue, "1m", [early, *dense], MONTH - DAY, MONTH + 92 * DAY,
                        listed=early + 730 * DAY + offset)
    assert opening == early
    assert [q["b"] for q in plan[:2]] == [MONTH - DAY, MONTH + 92 * DAY]
    assert [q["limit"] for q in plan].count(1) == len(plan) - 1
    assert plan[-2]["limit"] > 1 and plan[-1]["b"] == early and plan[-1]["limit"] == 1


@pytest.mark.parametrize("venue,size", [
    (venue, size) for venue in VENUES for size in house(venue).describe()["sizes"]
])
def test_every_grid_with_quiet_days_and_no_coarse_series(venue, size):
    step = house(venue).describe()["sizes"][size]
    first = MONTH + (488 * MINUTE // step) * step
    opening, plan = run(venue, size, [first, first + 6 * DAY], MONTH - 4000 * DAY,
                        MONTH + 30 * DAY, listed=first + 6000)
    assert opening == first and len(plan) <= 25
    page, = [q for q in plan if q["limit"] > 1]
    assert page["b"] in (first + step, first + 6 * DAY + step)
    if plan[-1] != page:
        assert plan[-1]["b"] == first and plan[-1]["limit"] == 1


@pytest.mark.parametrize("venue", VENUES)
def test_already_open_costs_one_request_even_with_a_late_listing(venue):
    start = MONTH + DAY
    opening, plan = run(venue, "1m", [MONTH], start, start + DAY, listed=start + 2 * DAY)
    assert opening is None and len(plan) == 1
    assert plan[0]["b"] == start and plan[0]["limit"] == 1


@pytest.mark.parametrize("venue", VENUES)
def test_no_row_before_exclusive_end_has_no_invented_launch_date(venue):
    with pytest.raises(FetchError, match="has no bars of FOGBAR on these days") as exc:
        run(venue, "1m", [MONTH + DAY], MONTH, MONTH + DAY, listed=MONTH)
    assert exc.value.code == "option" and "first" not in str(exc.value)


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("where", ["middle", "last", "empty", "changed"])
def test_inconsistent_answers_never_trim_to_listing(venue, where):
    def contradict(stop, limit, times):
        if where == "middle" and MONTH < stop < end and limit == 1:
            return [MONTH - MINUTE]
        if limit > 1:
            if where == "last":
                return [*times, MONTH - MINUTE]
            if where == "empty":
                return []
            if where == "changed":
                return [stop - 2 * MINUTE]
        return times

    end = MONTH + 10 * DAY
    opening, _ = run(venue, "1m", [end - MINUTE], MONTH, end,
                     listed=MONTH + DAY, fault=contradict)
    assert opening is None


@pytest.mark.parametrize("venue", VENUES)
def test_bar_below_an_advanced_lower_bound_keeps_the_entire_request(venue):
    # The first midpoint is empty; the next reply then produces a row
    # inside the request but earlier than that midpoint.
    end = MONTH + 16 * DAY
    last_empty = []

    def inconsistent(stop, limit, times):
        if MONTH < stop < end and limit == 1:
            if last_empty:
                return [last_empty[0] - MINUTE]
            last_empty.append(stop)
            return []
        return times

    opening, plan = run(venue, "1m", [end - MINUTE], MONTH, end,
                        listed=MONTH + DAY, fault=inconsistent)
    assert opening is None and len(plan) == 4 and last_empty[0] > MONTH + MINUTE


@pytest.mark.parametrize("venue", VENUES)
def test_dense_last_page_and_exclusive_boundary(venue):
    cap = 1000 if venue == "BYBIT" else 300
    for count in (1, cap - 1, cap, cap + 1, 4 * cap):
        end = MONTH + count * MINUTE
        opening, plan = run(venue, "1m", range(MONTH, end + MINUTE, MINUTE), MONTH, end)
        assert opening == MONTH
        assert plan[-1]["limit"] == cap
    opening, plan = run(venue, "1m", [MONTH], 0, MONTH + MINUTE)
    assert opening == MONTH and plan[0]["b"] == MONTH + MINUTE


def test_seconds_across_years_stay_logarithmic():
    second = MONTH + 567000
    opening, plan = run("OKX", "1s", [second, second + DAY], MONTH - 3660 * DAY,
                        MONTH + 2 * DAY)
    assert opening == second and len(plan) <= 25


@pytest.mark.parametrize("venue", VENUES)
def test_capped_page_never_drops_older_rows(venue):
    # The newest 100 satisfy the upper witness, but omit 100 earlier bars.
    end = MONTH + 220 * MINUTE
    fine = range(MONTH + 20 * MINUTE, end, MINUTE)
    opening, plan = run(venue, "1m", fine, MONTH, end,
                        fault=lambda stop, limit, times: times[:100])
    assert opening is None
    assert plan[-2]["limit"] > 100
    assert (plan[-1]["limit"], plan[-1]["b"]) == (1, end - 100 * MINUTE)


@pytest.mark.parametrize("venue", VENUES)
def test_invalid_closing_probe_is_not_an_empty_answer(venue):
    first = MONTH + 20 * MINUTE

    def corrupt(stop, limit, times):
        return [first - 1] if stop == first and limit == 1 else times

    opening, _ = run(venue, "1m", [first], MONTH, MONTH + 30 * MINUTE, fault=corrupt)
    assert opening is None


@pytest.mark.parametrize("venue", VENUES)
def test_bad_openings_and_swapped_questions(venue):
    adapter, item = house(venue), listing(venue)
    q = adapter.oldest(item, "1m", [], MONTH, MONTH + DAY)
    for bad in ([MONTH - 1000], [-MINUTE], [MONTH], [MONTH - MINUTE] * 2):
        assert adapter.oldest(item, "1m", [(q, {}, reply(venue, bad))], MONTH, MONTH + DAY) is None
    for bad in ([MONTH + 1], [MONTH, MONTH], [MONTH + MINUTE] * 2):
        opening, _ = run(venue, "1m", [MONTH], MONTH, MONTH + MINUTE,
                         fault=lambda stop, limit, times, bad=bad: bad if limit > 1 else times)
        assert opening is None
    with pytest.raises(FetchError, match="another request"):
        adapter.oldest(item, "1m", [(dict(q, tag="wrong"), {}, reply(venue, []))],
                       MONTH, MONTH + DAY)


@pytest.mark.parametrize("venue", VENUES)
def test_unusable_search_envelope_does_not_weaken_data_or_network_checks(venue):
    adapter, item = house(venue), listing(venue)
    q = adapter.oldest(item, "1m", [], MONTH, MONTH + DAY)
    ordinary = next(adapter.questions(item, "1m", MONTH, MONTH + DAY, True))
    assert adapter.classify(q, 200, {}, b"{}")["kind"] == "missing"
    assert adapter.classify(ordinary, 200, {}, b"{}")["kind"] == "format"
    for status, kind in [(429, "wait"), (503, "retry"), (451, "region")]:
        assert adapter.classify(q, status, {}, b"{}")["kind"] == kind


def test_bybit_throttle_on_second_question_and_wrong_identity():
    adapter, item = house("BYBIT"), listing("BYBIT")
    q = adapter.oldest(item, "1m", [], MONTH, MONTH + DAY)
    body = reply("BYBIT", [])
    assert adapter.classify(q, 200, {}, body.replace(b"FOGBAR", b"ELSE"))["kind"] == "format"
    second = adapter.oldest(item, "1m", [(q, {}, body)], MONTH, MONTH + DAY)
    error = b'{"retCode":10006,"retMsg":"slow down"}'
    assert adapter.classify(second, 200, {}, error)["kind"] == "wait"
    assert adapter.classify(second, 403, {}, b"restricted region")["kind"] == "region"
    with pytest.raises(FetchError) as caught:
        adapter.oldest(item, "1m", [(q, {}, body), (second, {}, error)], MONTH, MONTH + DAY)
    assert caught.value.code == "wait"

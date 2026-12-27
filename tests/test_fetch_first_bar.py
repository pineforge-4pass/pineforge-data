"""Synthetic histories only. Drive the same request/reply seam as first_opening."""

import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from pineforge_data.fetch import FetchError, house

DAY = 86_400_000
MINUTE = 60_000
MONTH = int(datetime(2022, 4, 1, tzinfo=UTC).timestamp()) * 1000
VENUES = ("BYBIT", "OKX", "COINBASE")


def listing(venue, first=None):
    return {
        "id": "FOGBAR" if venue == "BYBIT" else "FOG-BAR", "tv": "FOGBAR",
        "kind": "spot", "base": "FOG", "quote": "BAR", "price_step": "1",
        "size_step": "1", "first_ms": first, "end_ms": None, "volume_unit": "base",
    }


def reply(venue, times):
    if venue == "BYBIT":
        return json.dumps({"retCode": 0, "retMsg": "OK", "result": {
            "category": "spot", "symbol": "FOGBAR",
            "list": [[str(t), *(["2"] * 6)] for t in times],
        }}).encode()
    if venue == "OKX":
        return json.dumps({"code": "0", "data": [
            [str(t), *(["2"] * 7), "1"] for t in times
        ]}).encode()
    return json.dumps([[t // 1000, 2, 2, 2, 2, 2] for t in times]).encode()


def run(venue, size, fine, days, months, first=None, budget=32, *,
        start=None, hours=(), hide_prior=False):
    adapter, item = house(venue), listing(venue, first)
    replies = []
    while True:
        args = () if start is None else (start,)
        q = adapter.oldest(item, size, replies, *args)
        if not isinstance(q, dict):
            return q, [entry[0] for entry in replies]
        assert len(replies) < budget
        assert q["url"] not in {old["url"] for old, _, _ in replies}
        # A cut between questions loses no state: replay on a fresh adapter.
        assert house(venue).oldest(item, size, replies, *args) == q
        params = parse_qs(urlsplit(q["url"]).query)
        interval = next(params[k][0] for k in ("interval", "bar", "granularity") if k in params)
        if interval in ("M", "1Mutc"):
            assert params["limit"] == ["1000" if venue == "BYBIT" else "300"]
            times = months
        elif venue != "COINBASE" and "before" not in params and "start" not in params:
            limit = int(params["limit"][0])
            stop = int(params["end"][0]) + 1 if venue == "BYBIT" else int(params["after"][0])
            assert limit in (1, 1000 if venue == "BYBIT" else 300)
            sample = next(adapter.questions(item, size, MONTH, MONTH + DAY, True))
            ref = parse_qs(urlsplit(sample["url"]).query)
            assert interval == ref["interval" if venue == "BYBIT" else "bar"][0]
            times = sorted((t for t in fine if t < stop), reverse=True)[:limit]
            if hide_prior and not replies:
                times = []
        else:
            daily = interval in ("D", "1Dutc", "86400")
            hourly = interval in ("60", "1H", "3600") and not (
                venue == "COINBASE" and interval == "60")
            expected = "1d" if daily else "1h" if hourly else size
            assert q == next(adapter.questions(item, expected, q["a"], q["b"], True))
            series = days if daily else hours if hourly and size != "1h" else fine
            times = [t for t in series if q["a"] <= t < q["b"]]
        body = reply(venue, sorted(times, reverse=True))
        assert adapter.classify(q, 200, {}, body) == {"kind": "ok"}
        replies.append((q, {}, body))


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("day", [0, 14, 29])
def test_missing_first_day_and_even_missing_first_month(venue, day):
    start = MONTH + day * DAY
    first = start + 488 * MINUTE
    month = MONTH if day != 29 else MONTH + 30 * DAY
    opening, plan = run(venue, "1m", [first, first + MINUTE, first + DAY],
                        [start + DAY], [month])
    if venue == "COINBASE":
        assert len(plan) <= 17 and opening == first
    else:
        assert opening == first and len(plan) <= 6
        params = parse_qs(urlsplit(plan[-1]["url"]).query)
        assert "start" not in params and "before" not in params
        stop = int(params["end"][0]) + 1 if venue == "BYBIT" else int(params["after"][0])
        assert stop == first


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_old_spot_launch_seconds_do_not_round_up(venue):
    first = MONTH + 488 * MINUTE
    opening, plan = run(venue, "1m", [first], [MONTH + DAY], [MONTH], first + 6000, budget=6)
    assert opening == first
    assert plan[-1]["b"] == first


@pytest.mark.parametrize("venue", VENUES)
def test_coarse_day_is_not_proof_of_a_later_opening(venue):
    opening, _ = run(venue, "1m", [MONTH + 4 * DAY], [MONTH], [MONTH])
    assert opening is None


def test_bybit_throttle_on_second_question_and_wrong_identity():
    adapter, item = house("BYBIT"), listing("BYBIT")
    q = adapter.oldest(item, "1m", [])
    assert isinstance(q, dict)
    assert q["url"] == (
        "https://api.bybit.com/v5/market/kline?category=spot&symbol=FOGBAR&interval=M&limit=1000"
    )
    body = reply("BYBIT", [MONTH])
    assert adapter.classify(q, 200, {}, body.replace(b"FOGBAR", b"ELSE"))["kind"] == "format"
    second = adapter.oldest(item, "1m", [(q, {}, body)])
    error = b'{"retCode":10006,"retMsg":"slow down"}'
    assert adapter.classify(second, 200, {}, error)["kind"] == "wait"
    assert adapter.classify(second, 403, {}, b"restricted region")["kind"] == "region"
    with pytest.raises(FetchError) as caught:
        adapter.oldest(item, "1m", [(q, {}, body), (second, {}, error)])
    assert caught.value.code == "wait"


@pytest.mark.parametrize("venue,size", [
    (venue, size) for venue in VENUES for size in house(venue).describe()["sizes"]
])
def test_first_on_every_grid_and_quiet_days(venue, size):
    step = house(venue).describe()["sizes"][size]
    first = MONTH + (488 * MINUTE // step) * step
    # At one second a day does not fit the callback budget. Use an off-grid
    # listing to narrow the search to the actual launch bucket.
    launch = first + 500 if size == "1s" else None
    opening, _ = run(venue, size, [first, first + 6 * DAY], [MONTH, MONTH + 6 * DAY],
                     [MONTH], launch, budget=22 if venue == "COINBASE" else 10)
    assert opening == first


@pytest.mark.parametrize("venue", VENUES)
def test_empty_history_differs_from_refusal(venue):
    with pytest.raises(FetchError, match="has no bars of FOGBAR yet") as caught:
        run(venue, "1d", [], [], [], budget=19)
    assert caught.value.code == "market"


@pytest.mark.parametrize("venue", VENUES)
def test_fine_only_launch_keeps_the_ordinary_download(venue):
    first = MONTH + 488 * MINUTE
    opening, plan = run(venue, "1m", [first], [], [], budget=19)
    assert opening is None
    assert plan and plan[-1]["b"] > first
    assert plan[0].get("tag") == "first-month" or venue == "COINBASE"
    assert any(q.get("a", first + 1) <= first < q["b"] for q in plan)


@pytest.mark.parametrize("venue", VENUES)
def test_aligned_listing_is_only_a_search_hint(venue):
    first = MONTH + 4 * MINUTE
    opening, plan = run(venue, "1m", [first], [MONTH], [MONTH], MONTH, budget=22)
    assert opening == first
    assert plan


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_missing_daily_history_for_a_whole_short_month(venue):
    february = int(datetime(2022, 2, 1, tzinfo=UTC).timestamp()) * 1000
    march = february + 28 * DAY
    first = february + MINUTE
    opening, plan = run(venue, "1m", [first, march], [march], [february, march])
    assert opening == first
    assert plan[-1]["b"] == first


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_multiple_absent_day_bars_do_not_hide_an_earlier_minute(venue):
    first = MONTH + 491 * MINUTE
    day = MONTH + 3 * DAY
    opening, plan = run(venue, "1m", [first, day - MINUTE, day], [day], [MONTH])
    assert opening == first
    assert plan[-1]["b"] == first


def test_midnight_does_not_rewrite_the_last_daily_request(monkeypatch):
    from pineforge_data.fetch import _oldest

    class Clock(datetime):
        day_offset = 0

        @classmethod
        def now(cls, tz=None):
            return cls(2015, 2, 1 + cls.day_offset, tzinfo=tz)

    monkeypatch.setattr(_oldest, "datetime", Clock)
    adapter, item = house("COINBASE"), listing("COINBASE")
    q = adapter.oldest(item, "1m", [])
    daily = int(datetime(2015, 1, 30, tzinfo=UTC).timestamp()) * 1000
    Clock.day_offset = 1
    next_q = adapter.oldest(item, "1m", [(q, {}, reply("COINBASE", [daily]))])
    assert next_q["a"] == daily - 12 * DAY and next_q["b"] == daily
    assert next_q["tag"].endswith(":3600")


@pytest.mark.parametrize("venue", VENUES)
def test_bad_openings_and_swapped_questions(venue):
    adapter = house(venue)
    item = listing(venue, MONTH + 6000)
    q = adapter.oldest(item, "1m", [], MONTH + DAY)
    assert isinstance(q, dict)
    for bad in (MONTH + 1000, -MINUTE, q["b"]):
        with pytest.raises(FetchError) as caught:
            adapter.oldest(item, "1m", [(q, {}, reply(venue, [bad]))], MONTH + DAY)
        assert caught.value.code == "form"
    with pytest.raises(FetchError, match="another request"):
        adapter.oldest(item, "1m", [({**q, "tag": "wrong"}, {}, reply(venue, []))], MONTH + DAY)


def test_one_second_search_at_budget_falls_back_to_ordinary_download():
    opening, plan = run("OKX", "1s", range(MONTH, MONTH + DAY, 1000), [MONTH], [MONTH])
    assert opening is None
    assert len(plan) == 32


@pytest.mark.parametrize("venue", ("OKX", "BYBIT"))
def test_broken_first_day_and_month_walk_back_to_empty(venue):
    first = MONTH + 29 * DAY + 8 * 60 * MINUTE
    day = MONTH + 30 * DAY
    fine = range(first, day + 60 * MINUTE, MINUTE)
    opening, plan = run(venue, "1m", fine, [day], [day], start=MONTH - DAY,
                        hours=[day], budget=10)
    assert opening == first
    assert plan[-1]["b"] == first
    assert [q["b"] for q in plan[4:]] == sorted(
        [q["b"] for q in plan[4:]], reverse=True)


@pytest.mark.parametrize("venue", VENUES)
def test_market_already_open_costs_one_request(venue):
    start = MONTH + 10 * DAY
    opening, plan = run(venue, "1m", [MONTH + MINUTE], [MONTH], [MONTH],
                        MONTH, start=start, budget=1)
    assert opening is None and len(plan) == 1
    params = parse_qs(urlsplit(plan[0]["url"]).query)
    if venue == "COINBASE":
        assert plan[0]["b"] == start and params["granularity"] == ["86400"]
    else:
        assert params["limit"] == ["1"] and "start" not in params and "before" not in params


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_contradictory_history_does_not_trim(venue):
    opening, _ = run(venue, "1m", [MONTH, MONTH + 2 * DAY], [MONTH + 2 * DAY], [MONTH],
                     start=MONTH + DAY, hide_prior=True)
    assert opening is None


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_no_fine_result_falls_back_to_listing(venue):
    for first in (None, MONTH + 6000):
        opening, _ = run(venue, "1m", [], [MONTH], [MONTH], first, start=MONTH - DAY)
        assert opening == (MONTH if first is not None else None)


def test_coinbase_broken_days_recovered_by_hour():
    first = MONTH + 488 * MINUTE
    opening, _ = run("COINBASE", "1m", [first], [MONTH + 8 * DAY], [],
                     hours=[MONTH + DAY], start=MONTH - 3 * DAY)
    assert opening == first


def test_coinbase_aligned_empty_probe_is_not_asked_twice():
    epoch = int(datetime(2015, 1, 1, tzinfo=UTC).timestamp()) * 1000
    start = epoch + 299 * DAY
    first = start + 4 * DAY
    opening, plan = run("COINBASE", "1m", [first], [first], [], start=start)
    assert opening == first and plan[1]["a"] == start

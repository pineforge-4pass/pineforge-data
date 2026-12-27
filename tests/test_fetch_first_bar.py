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


def run(venue, size, fine, days, months, first=None, budget=32):
    adapter, item = house(venue), listing(venue, first)
    replies = []
    while True:
        q = adapter.oldest(item, size, replies)
        if not isinstance(q, dict):
            return q, [entry[0] for entry in replies]
        assert len(replies) < budget
        assert q["url"] not in {old["url"] for old, _, _ in replies}
        # A cut between questions loses no state: replay on a fresh adapter.
        assert house(venue).oldest(item, size, replies) == q
        params = parse_qs(urlsplit(q["url"]).query)
        interval = next(params[k][0] for k in ("interval", "bar", "granularity") if k in params)
        if interval in ("M", "1Mutc"):
            assert params["limit"] == ["1000" if venue == "BYBIT" else "300"]
            times = months
        else:
            daily = interval in ("D", "1Dutc", "86400")
            expected = "1d" if daily else size
            assert q == next(adapter.questions(item, expected, q["a"], q["b"], True))
            times = [t for t in (days if daily else fine) if q["a"] <= t < q["b"]]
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
        # No listing: a missing day cannot rule out an earlier minute in this month.
        width = (1000 if venue == "BYBIT" else 300) * MINUTE
        left = min(month, start)
        needed = 2 + (first - left) // width + 1
        assert len(plan) == min(32, needed)
        assert [q["a"] for q in plan[2:]] == list(range(left, first + 1, width))[:30]
        assert opening == (first if needed <= 32 else None)


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_old_spot_launch_seconds_do_not_round_up(venue):
    first = MONTH + 488 * MINUTE
    opening, plan = run(venue, "1m", [first], [], [], first + 6000, budget=1)
    assert opening == first
    assert plan[0]["a"] == first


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
    opening, plan = run(venue, "1m", [first], [], [], MONTH, budget=1)
    assert opening == first
    assert len(plan) == 1 and plan[0]["a"] == MONTH


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_missing_daily_history_for_a_whole_short_month(venue):
    february = int(datetime(2022, 2, 1, tzinfo=UTC).timestamp()) * 1000
    march = february + 28 * DAY
    first = february + MINUTE
    opening, plan = run(venue, "1m", [first, march], [march], [february, march])
    assert opening == first
    assert plan[2]["a"] == february


@pytest.mark.parametrize("venue", ("BYBIT", "OKX"))
def test_multiple_absent_day_bars_do_not_hide_an_earlier_minute(venue):
    first = MONTH + 491 * MINUTE
    day = MONTH + 3 * DAY
    opening, plan = run(venue, "1m", [first, day - MINUTE, day], [day], [MONTH])
    assert opening == first
    assert plan[2]["a"] == MONTH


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
    assert next_q["a"] == daily - DAY
    assert next_q["tag"].endswith(":60")


@pytest.mark.parametrize("venue", VENUES)
def test_bad_openings_and_swapped_questions(venue):
    adapter = house(venue)
    item = listing(venue, MONTH + 6000)
    q = adapter.oldest(item, "1m", [])
    assert isinstance(q, dict)
    for bad in (MONTH + 1000, MONTH - MINUTE, q["b"]):
        with pytest.raises(FetchError) as caught:
            adapter.oldest(item, "1m", [(q, {}, reply(venue, [bad]))])
        assert caught.value.code == "form"
    with pytest.raises(FetchError, match="another request"):
        adapter.oldest(item, "1m", [({**q, "tag": "wrong"}, {}, reply(venue, []))])


def test_one_second_search_at_budget_falls_back_to_ordinary_download():
    opening, plan = run("OKX", "1s", [MONTH], [MONTH], [MONTH])
    assert opening is None
    assert len(plan) == 32

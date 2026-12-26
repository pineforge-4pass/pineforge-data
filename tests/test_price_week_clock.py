"""Weekly gaps follow the clock used by the surrounding bars."""

from datetime import datetime

import pytest

from pineforge_data.price_check import Facts, PriceCheck

HOURS: Facts = {"timezone": "America/New_York", "session": "0930-1600"}


def _ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).timestamp() * 1000)


def test_displaced_weekly_labels_measure_the_gap_without_a_repair() -> None:
    facts: Facts = {**HOURS, "session_holidays": [20250106, 20250120]}
    check = PriceCheck(facts=facts, bar="W")
    for line, day in enumerate(("2024-12-30", "2025-01-07", "2025-01-21", "2025-01-27"), 2):
        check.row({
            "time": _ms(day + "T00:00:00Z"), "line": line, "open": 5, "high": 9,
            "low": 4, "close": 6, "volume": 8,
        })
    report = check.end()
    missing = next(item for item in report["findings"] if item["kind"] == "missing_bars")
    assert missing.get("no_rule") is True
    assert list(check.where("missing_bars")["at"]) == [_ms("2025-01-14T00:00:00Z")]


def _weekly(facts: Facts, before: str, after: str, bar: str = "W") -> PriceCheck:
    check = PriceCheck(facts=facts, bar=bar)
    for line, stamp in enumerate((before, after), 2):
        check.row({
            "line": line, "time": _ms(stamp), "open": 20, "high": 23, "low": 18, "close": 21,
            "volume": 5,
        })
    return check


@pytest.mark.parametrize(
    ("before", "after", "opening"),
    [
        ("2025-03-03T14:30:00Z", "2025-03-17T13:30:00Z", "2025-03-10T13:30:00Z"),
        ("2025-10-27T13:30:00Z", "2025-11-10T14:30:00Z", "2025-11-03T14:30:00Z"),
    ],
)
def test_one_missing_week_has_one_opening(before: str, after: str, opening: str) -> None:
    check = _weekly(HOURS, before, after)
    gap, = check.end()["findings"]
    assert (gap["kind"], gap["count"], gap["of"]) == ("missing_bars", 1, 3)
    assert gap["places"] == [{"line": 3, "from": opening, "to": opening, "count": 1}]
    places = check.where("missing_bars")
    assert list(places["at"]) == [_ms(opening)]
    assert list(places["day"]) == [_ms(opening) // 86_400_000]


def test_each_missing_fortnight_opens_on_the_evening_before_its_trading_day() -> None:
    facts: Facts = {"timezone": "America/Chicago", "session": "1700-1600"}
    check = _weekly(facts, "2025-10-05T22:00:00Z", "2025-11-30T23:00:00Z", "2W")
    gap, = check.end()["findings"]
    places = check.where("missing_bars")
    openings = ["2025-10-19T22:00:00Z", "2025-11-02T23:00:00Z", "2025-11-16T23:00:00Z"]
    assert list(places["at"]) == [_ms(stamp) for stamp in openings]
    assert list(places["day"]) == [
        _ms(day + "T00:00:00Z") // 86_400_000 for day in ("2025-10-20", "2025-11-03", "2025-11-17")
    ]
    assert gap["places"] == [{"line": 3, "from": openings[0], "to": openings[-1], "count": 3}]


@pytest.mark.parametrize(
    ("facts", "kind", "label"),
    [
        ({"timezone": "America/New_York"}, "long_gaps", "00:00:00Z"),
        (HOURS, "missing_bars", "00:00:00Z"),
        (HOURS, "missing_bars", "14:30:00Z"),
    ],
)
def test_weekly_utc_labels_keep_their_hour(facts: Facts, kind: str, label: str) -> None:
    check = _weekly(facts, "2025-03-03T" + label, "2025-03-17T" + label)
    gap, = check.end()["findings"]
    opening = "2025-03-10T" + label
    assert gap["kind"] == kind
    assert gap["places"] == [{"line": 3, "from": opening, "to": opening, "count": 1}]
    assert list(check.where(kind)["at"]) == [_ms(opening)]


def test_a_holiday_does_not_shift_later_weekly_openings() -> None:
    facts: Facts = {**HOURS, "session_holidays": [20250310, 20250311]}
    check = _weekly(facts, "2025-03-03T14:30:00Z", "2025-03-24T13:30:00Z")
    gap, = check.end()["findings"]
    places = check.where("missing_bars")
    openings = ["2025-03-12T13:30:00Z", "2025-03-17T13:30:00Z"]
    assert list(places["at"]) == [_ms(stamp) for stamp in openings]
    assert list(places["day"]) == [_ms(stamp) // 86_400_000 for stamp in openings]
    assert gap["places"] == [{"line": 3, "from": openings[0], "to": openings[1], "count": 2}]


def test_after_an_overnight_holiday_the_opening_precedes_the_trading_date() -> None:
    facts: Facts = {
        "timezone": "America/Chicago", "session": "1700-1600", "session_holidays": [20250310],
    }
    check = _weekly(facts, "2025-03-02T23:00:00Z", "2025-03-16T22:00:00Z")
    check.end()
    places = check.where("missing_bars")
    assert list(places["at"]) == [_ms("2025-03-10T22:00:00Z")]
    assert list(places["day"]) == [_ms("2025-03-11T00:00:00Z") // 86_400_000]


@pytest.mark.parametrize("changed", [False, True])
def test_the_first_opening_of_a_week_can_be_a_tuesday(changed: bool) -> None:
    facts: Facts = {**HOURS, "session_holidays": [20250303]}
    if changed:
        facts["session_corrections"] = [(20250310, "1030-1600")]
    check = _weekly(facts, "2025-03-04T14:30:00Z", "2025-03-17T13:30:00Z")
    gap, = check.end()["findings"]
    opening = "2025-03-10T14:30:00Z" if changed else "2025-03-10T13:30:00Z"
    assert gap["places"] == [{"line": 3, "from": opening, "to": opening, "count": 1}]
    assert list(check.where("missing_bars")["at"]) == [_ms(opening)]


def test_no_guessed_opening_in_a_wholly_closed_week() -> None:
    facts: Facts = {**HOURS, "session_holidays": list(range(20250310, 20250315))}
    check = _weekly(facts, "2025-03-03T14:30:00Z", "2025-03-17T13:30:00Z")
    assert check.end()["findings"] == []
    assert not check.where("missing_bars")["at"]


def test_a_friday_start_does_not_hide_the_following_week() -> None:
    facts: Facts = {**HOURS, "session_holidays": list(range(20250303, 20250307))}
    check = _weekly(facts, "2025-03-07T14:30:00Z", "2025-03-17T13:30:00Z")
    gap, = check.end()["findings"]
    opening = "2025-03-10T13:30:00Z"
    assert gap["places"] == [{"line": 3, "from": opening, "to": opening, "count": 1}]
    assert list(check.where("missing_bars")["at"]) == [_ms(opening)]


@pytest.mark.parametrize(
    ("before", "after", "opening", "safe"),
    [
        ("2025-03-03T00:00Z", "2025-03-17T00:00Z", "2025-03-10T00:00:00Z", True),
        ("2025-03-03T21:00Z", "2025-03-17T20:00Z", "2025-03-10T21:00:00Z", False),
        ("2025-03-04T00:00Z", "2025-03-18T00:00Z", "2025-03-11T00:00:00Z", False),
        ("2025-03-03T00:00Z", "2025-03-17T01:00Z", "2025-03-10T00:00:00Z", False),
    ],
)
def test_only_regular_monday_dates_can_stand_in_for_weekly_openings(
    before: str, after: str, opening: str, safe: bool,
) -> None:
    check = _weekly(HOURS, before, after)
    gap, = check.end()["findings"]
    assert gap.get("no_rule", False) is not safe
    assert gap["places"] == [{"line": 3, "from": opening, "to": opening, "count": 1}]
    assert list(check.where("missing_bars")["at"]) == [_ms(opening)]


def test_first_session_of_each_month_follows_holidays_and_changed_hours() -> None:
    facts: Facts = {
        **HOURS, "session_holidays": [20250401], "session_corrections": [(20250402, "1030-1600")],
    }
    check = _weekly(facts, "2025-03-03T14:30Z", "2025-06-02T13:30Z", "M")
    gap, = check.end()["findings"]
    first, last = "2025-04-02T14:30:00Z", "2025-05-01T13:30:00Z"
    assert "no_rule" not in gap
    assert gap["places"] == [{"line": 3, "from": first, "to": last, "count": 2}]
    where = check.where("missing_bars")
    assert list(where["at"]) == [_ms(first), _ms(last)]
    assert list(where["day"]) == [_ms(first) // 86_400_000, _ms(last) // 86_400_000]


def test_no_opening_is_invented_in_a_wholly_closed_month() -> None:
    facts: Facts = {**HOURS, "session_holidays": list(range(20250401, 20250431))}
    check = _weekly(facts, "2025-03-03T14:30Z", "2025-05-01T13:30Z", "M")
    assert check.end()["findings"] == []
    assert not check.where("missing_bars")["at"]

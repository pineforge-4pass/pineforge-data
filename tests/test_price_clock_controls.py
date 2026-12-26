"""A break in trading can distinguish a shifted clock from a different cut of the bars."""

import pytest

from pineforge_data.price_check import Finding, check_file

SPLIT_SESSION = "0915-1215,1345-1645"
MORNING = ["2025-01-08T07:45Z", "2025-01-08T08:45Z", "2025-01-08T09:45Z"]
CLOCK_KINDS = {"other_time_zone", "no_summer_time", "closing_times"}


def findings(stamps: list[str], session: str = "0915-1745", bar: str = "120") -> list[Finding]:
    prices = "timestamp,open,high,low,close,volume\n" + "".join(
        f"{stamp},{price},{price + 2},{price - 1},{price + 1},100\n"
        for price, stamp in enumerate(stamps, 40)
    )
    report = check_file(
        prices, facts={"timezone": "Europe/Berlin", "session": session, "mintick": 1}, bar=bar,
    )
    assert report["data"]["rows"] == len(stamps)
    return report["findings"]


def two_hour_bars(day: str, first_hour: int, minute: int) -> list[str]:
    return [f"{day}T{hour:02}:{minute:02}Z" for hour in range(first_hour, first_hour + 10, 2)]


@pytest.mark.parametrize(
    ("friday", "monday", "minute"),
    [(8, 7, 15), (7, 6, 0), (8, 6, 0)],
    ids=["market-openings", "berlin-clock", "utc-clock"],
)
def test_complete_sessions_across_the_spring_change(friday: int, monday: int, minute: int) -> None:
    before = two_hour_bars("2025-03-28", friday, minute)
    after = two_hour_bars("2025-03-31", monday, minute)
    assert findings(before + after) == []


def test_one_quiet_wednesday_interval_is_not_a_clock_shift() -> None:
    stamps = [
        stamp for day in ("2025-04-01", "2025-04-02", "2025-04-03")
        for stamp in two_hour_bars(day, 6, 0)
    ]
    assert findings(stamps) == []
    gap, = findings([stamp for stamp in stamps if stamp != "2025-04-02T10:00Z"])
    assert (gap["kind"], gap["count"], gap["of"]) == ("missing_bars", 1, 15)
    missing = "2025-04-02T10:00:00Z"
    assert gap["places"] == [{"line": 9, "from": missing, "to": missing, "count": 1}]


def test_a_partial_morning_alone_cannot_prove_a_shift() -> None:
    items = findings(MORNING[:2], SPLIT_SESSION, "60")
    assert not any(item["kind"] in CLOCK_KINDS for item in items)


def test_the_lunch_break_proves_a_half_hour_shift() -> None:
    afternoon = ["2025-01-08T12:15Z", "2025-01-08T13:15Z", "2025-01-08T14:15Z"]
    items = findings(MORNING + afternoon, SPLIT_SESSION, "60")
    assert items and items[0]["kind"] == "other_time_zone", items
    clock = items[0]
    assert not any(item["kind"] in CLOCK_KINDS for item in items[1:])
    assert (clock["values"]["move_minutes"], clock["count"], clock["of"]) == (30, 6, 6)
    assert not clock.get("no_rule")


def test_only_winter_is_early_when_both_days_follow_summer_time() -> None:
    winter = two_hour_bars("2025-03-28", 7, 15)
    summer = two_hour_bars("2025-03-31", 7, 15)
    items = findings(winter + summer)
    assert [item["kind"] for item in items] == ["no_summer_time"]
    clock = items[0]
    assert (clock["count"], clock["of"]) == (5, 10)
    assert clock["places"] == [
        {"line": 2, "from": "2025-03-28T07:15:00Z", "to": "2025-03-28T15:15:00Z", "count": 5}
    ]
    assert not clock.get("no_rule")

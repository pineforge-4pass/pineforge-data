"""Clock findings describe the measured fit and the dates that would move."""

from datetime import datetime

import pytest

from pineforge_data.price_check import report


def _utc(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp + "Z").timestamp()) * 1000


@pytest.mark.parametrize(
    ("first", "last", "count", "total", "move", "places", "description"),
    [
        ("2024-11-04T13:30", "2024-11-04T13:30", 1, 6, 60, 1,
         "On 4 November 2024 the bar is an hour early"),
        ("2024-11-04T14:30", "2024-11-04T16:30", 3, 9, -60, 1,
         "On 4 November 2024 3 bars are an hour late"),
        ("2025-03-06T22:00", "2025-03-07T18:00", 6, 8, 60, 1,
         "From 6 March 2025 to 7 March 2025 they are an hour early"),
        ("2023-12-31T23:30", "2024-01-01T00:30", 18, 47, -60, 3,
         "From 31 December 2023 to 1 January 2024 (and 2 more stretches) they are an hour late"),
    ],
)
def test_seasonal_dates_and_direction(
    first: str, last: str, count: int, total: int, move: int, places: int, description: str
) -> None:
    text = report.clock_sentence(
        "no_summer_time", count, total, {"openings_now": total - count, "openings_moved": total},
        move=move, first=_utc(first), last=_utc(last), places=places, holes=0, missing=0,
    )
    assert text == (
        "The first bar of the day moves by an hour in spring and autumn: these times don't "
        f"follow the market's summer time. {description}; the rest opens with the market."
    )


@pytest.mark.parametrize(("missing", "words"), [(1, "1 is"), (3, "3 are")])
def test_alternative_counts_missing_bars_before_the_move(missing: int, words: str) -> None:
    text = report.clock_sentence(
        "other_time_zone", 6, 6,
        {"openings_now": 0, "openings_moved": 6, "either_way": True, "inside_now": 100},
        move=60, first=_utc("2025-01-10T01:00"), last=_utc("2025-01-12T21:00"),
        places=1, holes=0, missing=missing,
    )
    assert text == (
        "0 of 6 bars open when the market does. One hour later all 6 would, and nothing "
        "would be missing. Or the clock is right, the bars are cut at full hours, and only "
        f"{words} missing. If so, say that the clock is right."
    )


@pytest.mark.parametrize(
    ("winter", "summer", "moved", "holes", "result"),
    [
        (300, 240, 1764, 0,
         "5 hours later in winter and 4 in summer, all 1,764 would open when the market does."),
        (-120, -180, 1749, 15,
         "2 hours earlier in winter and 3 in summer, 1,749 of 1,764 would open when the market "
         "does. The gaps inside the trading hours stay as they are."),
        (90, 30, 1764, 0,
         "90 minutes later in winter and 30 in summer, all 1,764 would open when the market does."),
    ],
)
def test_two_clock_offsets_share_the_direction_and_report_the_fit(
    winter: int, summer: int, moved: int, holes: int, result: str
) -> None:
    text = report.clock_sentence(
        "other_time_zone", 1764, 1764,
        {"move_minutes": winter, "move_minutes_summer": summer,
         "openings_now": 610, "openings_moved": moved},
        move=winter, first=_utc("2025-01-02T09:30"), last=_utc("2025-12-31T15:30"),
        places=1, holes=holes, missing=82,
    )
    assert text == f"The clock of this file goes with the market's summer time. {result}"


def test_alternative_for_closing_stamps_is_trading_after_the_close() -> None:
    text = report.clock_sentence(
        "closing_times", 14, 14, {
            "openings_now": 12, "openings_moved": 14, "either_way": True,
            "inside_now": 85.7, "inside_moved": 100,
        },
        move=-60, first=_utc("2025-01-06T15:00"), last=_utc("2025-01-07T21:00"),
        places=1, holes=0, missing=2,
    )
    assert text == (
        "The times look like those at which the bars end: one bar earlier 100 percent "
        "of the bars would lie inside the hours, now 85.7 percent do. "
        "Or the clock is right, and the last bar of each day is from after "
        "the close. If so, say that the clock is right."
    )


@pytest.mark.parametrize(
    ("moved", "holes", "result"),
    [
        (520, 17, "all 520 would. The gaps inside the trading hours stay as they are."),
        (518, 0, "518 of 520 would."),
        (518, 1, "518 of 520 would. The gaps inside the trading hours stay as they are."),
    ],
)
def test_opening_fit_and_interior_gaps_are_independent(
    moved: int, holes: int, result: str
) -> None:
    text = report.clock_sentence(
        "other_time_zone", 520, 520, {"openings_now": 480, "openings_moved": moved},
        move=-60, first=_utc("2025-01-06T15:30"), last=_utc("2025-04-30T20:30"),
        places=1, holes=holes, missing=43,
    )
    assert text == f"480 of 520 bars open when the market does. One hour earlier {result}"


def test_closing_stamps_use_the_signed_minutes_without_a_zone_offset() -> None:
    text = report.clock_sentence(
        "closing_times", 12, 12, {"openings_now": 10, "openings_moved": 12},
        move=-30, first=_utc("2025-01-06T15:00"), last=_utc("2025-01-07T17:30"),
        places=1, holes=0, missing=2,
    )
    assert text == (
        "10 of 12 bars open when the market does. 30 minutes earlier all 12 would, "
        "and nothing would be missing."
    )


def test_percentages_alone_keep_the_original_description() -> None:
    text = report.sentence_of("closing_times", 12, 12, {"inside_now": 80, "inside_moved": 100})
    assert text == (
        "The times look like those at which the bars end: one bar earlier 100 percent "
        "of the bars would lie inside the hours, now 80 percent do."
    )

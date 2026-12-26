"""Numbers, market hours and the words of a price report."""

from __future__ import annotations

import json
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from pineforge_data.price_check.hours import Market
    from pineforge_data.price_check.report import Report


CASES = Path(__file__).with_name("price_check") / "cases"


def test_rounds_halves_up_even_below_zero() -> None:
    from pineforge_data.price_check.numbers import js_round

    assert [js_round(value) for value in (-2.5, -0.5, 0.5, 1.5, 2.5)] == [-2, 0, 1, 2, 3]
    assert js_round(0.49999999999999994) == 0
    assert js_round(4_503_599_627_370_497.0) == 4_503_599_627_370_497


def test_number_spellings() -> None:
    from pineforge_data.price_check.numbers import js_string, whole

    for number, text in (
        (15.0, "15"),
        (-0.0, "0"),
        (1e-7, "1e-7"),
        (-1e-6, "-0.000001"),
        (1e-5, "0.00001"),
        (9.123456789012345e-5, "0.00009123456789012345"),
        (1e16, "10000000000000000"),
        (1.0000000000000001e18, "1000000000000000100"),
        (1e20, "100000000000000000000"),
        (1e21, "1e+21"),
        (5e-324, "5e-324"),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (float("nan"), "NaN"),
    ):
        assert js_string(number) == text
    assert json.dumps([whole(value) for value in (10, -0.0, 15.0, 1.25)]) == "[10, 0, 15, 1.25]"


def _ms(text: str) -> int:
    return int(datetime.fromisoformat(text + "Z").timestamp() * 1000)


def _market(session: str, *holidays: int, zone: str = "UTC") -> Market:
    from pineforge_data.price_check.hours import Clock, Market, read_session

    parts = read_session(session)
    assert parts is not None
    return Market(parts, Clock(zone), holidays)


def test_clock_uses_the_first_repeated_hour_and_moves_past_a_skipped_one() -> None:
    from pineforge_data.price_check.hours import Clock

    clock = Clock("America/New_York")
    assert clock.utc(_ms("2025-11-02T01:30")) == _ms("2025-11-02T05:30")
    assert clock.local(_ms("2025-11-02T06:30")) == _ms("2025-11-02T01:30")
    assert clock.utc(_ms("2025-03-09T02:30")) == _ms("2025-03-09T07:30")
    turn = _ms("2025-03-09T07:00")
    assert clock.offset(turn - 1) == -5 * 3_600_000
    assert clock.offset(turn) == -4 * 3_600_000
    assert clock.local(turn + 123) == _ms("2025-03-09T03:00") + 123
    assert clock.offset(turn - 1) == -5 * 3_600_000


def test_clock_names_and_offsets() -> None:
    from pineforge_data.price_check.hours import HOUR, MINUTE, Clock, is_timezone

    winter = _ms("2025-01-01T00:00")
    summer = _ms("2025-07-01T00:00")
    for name in ("+05:30", "+0530", "IST"):
        assert Clock(name).offset(winter) == 330 * MINUTE
    assert Clock("-09").offset(summer) == -9 * HOUR
    assert Clock("JST").local(winter) == winter + 9 * HOUR
    assert Clock("pst").offset(winter) == -8 * HOUR
    assert Clock("PST").offset(summer) == -7 * HOUR
    for name in ("+8", "UTC+08:00", "+25", "-1760", "right/UTC", "posix/UTC", "Factory"):
        assert not is_timezone(name)


def test_clock_can_convert_dates_before_the_reader_checks_the_year() -> None:
    from pineforge_data.price_check.hours import HOUR, Clock

    last = 253_402_300_799_999
    first = -62_135_596_800_000
    assert Clock("UTC").utc(last) == last
    assert Clock("-08:00").utc(first) == first + 8 * HOUR
    for name in ("America/New_York", "Asia/Taipei"):
        clock = Clock(name)
        for shown in (first, last):
            assert clock.local(clock.utc(shown)) == shown


def test_facts_keep_what_was_given_and_explain_unusable_hours() -> None:
    from pineforge_data.price_check.hours import hours_of, read_facts, without_hours

    assert hours_of(None) is None
    assert hours_of({"timezone": "\ufeffamerica/new_york ", "session": " 24X7 "}) == {
        "timezone": "america/new_york",
        "session": "24X7",
    }
    known = read_facts({"timezone": "\t", "session": "2470-0800", "mintick": float("inf")})
    assert known.mintick is None
    assert known.timezone is None
    assert known.session == "2470-0800"
    message = without_hours(known)
    assert message["needs"] == ["timezone", "session"]
    assert message["text"].endswith(
        "the time zone (timezone) and trading hours (session) that can be read weren't given."
    )
    assert without_hours(read_facts({"timezone": "No/Such", "session": "24x7"}))["needs"] == [
        "timezone"
    ]
    known = read_facts({"mintick": 5.0, "session_holidays": [20250101, 20250102]})
    assert isinstance(known.mintick, int)
    assert known.holidays == [20250101, 20250102]
    for name in ("/UTC", "../UTC", "Etc//UTC", "UTC\x00", "No/Such", "", "localtime"):
        assert hours_of({"timezone": name, "session": "24x7"}) is None


def test_session_syntax_and_trading_at_the_edges() -> None:
    from pineforge_data.price_check.hours import WEEK_MINUTES, minute_of_week, read_session

    for bad in (
        "", "2400-0100", "0999-1745", "0930-2401", "0930-1600:8", "0930-1600:",
        "0930-1200:23456,1300-1600:23456", "0000F9-0000", "0900-1400E0860-1400",
    ):
        assert read_session(bad) is None, bad
    always = _market("24x7")
    assert not always.rests
    assert always.closed(1) == bytearray(WEEK_MINUTES)
    market = _market(" 0930-1200, 1300-1600E1300-1601 :2 | 0800-0000:3 ")
    assert market.rests
    assert len(market.parts) == 3
    closed = market.closed(30)
    opening = minute_of_week(_ms("2025-01-06T09:30"))
    assert closed[opening - 30] and not closed[opening - 29]
    assert closed[minute_of_week(_ms("2025-01-06T12:00"))]
    assert not closed[minute_of_week(_ms("2025-01-06T16:00"))]
    assert closed[minute_of_week(_ms("2025-01-06T16:01"))]
    assert not closed[minute_of_week(_ms("2025-01-07T23:59"))]


def test_overnight_hours_wrap_the_end_of_the_week() -> None:
    from pineforge_data.price_check.hours import MINUTE, WEEK_MINUTES

    market = _market("2300-0100E2200-0200:1")
    assert market.parts[0].from_ == -60
    closed = market.closed(30)
    assert len(closed) == WEEK_MINUTES
    assert closed[-150] and not closed[-149]
    assert not closed[119] and closed[120]
    assert market.day_of(_ms("2025-01-04T23:00")) == market.day_of(_ms("2025-01-05T00:00"))
    hours = next(span for span in market.spans(0) if span.opens > 0)
    assert hours.early == hours.late == 60 * MINUTE


def test_day_off_removes_the_trading_day_not_just_its_morning() -> None:
    from pineforge_data.price_check.hours import DAY

    market = _market("1700-1600", 20250310, zone="America/New_York")
    monday = _ms("2025-03-10T00:00") // DAY
    assert not market.trades(monday)
    assert market.trades(monday + 1)
    assert market.day_of(_ms("2025-03-10T00:00")) == monday
    assert market.day_of(_ms("2025-03-10T21:00")) == monday + 1
    start = _ms("2025-03-07T00:00")
    spans = (span for span in market.spans(start) if span.opens >= start)
    first = next(spans)
    assert (first.opens, first.closes) == (_ms("2025-03-10T21:00"), _ms("2025-03-11T20:00"))
    assert first.day == monday + 1 and first.begins == monday
    assert not first.unsure


def test_split_nights_around_a_holiday_and_whole_days() -> None:
    from pineforge_data.price_check.hours import DAY, MINUTE

    session = "1500F-0500,0845-1345E0800-1346:3456|1500F3-0500F2,0845-1345:2"
    start = _ms("2025-03-07T15:00")
    market = _market(session)
    spans = list(islice((span for span in market.spans(start) if span.opens >= start), 4))
    assert spans[0].opens == start and spans[0].closes == _ms("2025-03-08T05:00")
    assert spans[0].day == spans[0].begins + 3
    assert (spans[3].early, spans[3].late) == (45 * MINUTE, MINUTE)
    assert market.whole_days(spans[1:2]) == 0
    assert market.whole_days(spans[:2]) == 1
    assert market.whole_days(spans[1:3]) == 1
    holiday = _market(session, 20250310)
    near = (span for span in holiday.spans(start) if span.opens >= start)
    friday, monday, tuesday = islice(near, 3)
    assert friday.unsure and monday.unsure and not tuesday.unsure
    assert friday.opens == start and monday.opens == start + 3 * DAY


def _report(name: str) -> Report:
    report: Report = json.loads((CASES / name / "report.json").read_bytes())
    return report


@pytest.mark.parametrize("name", sorted(case.name for case in CASES.iterdir()))
def test_summary_and_sentences_in_each_report(name: str) -> None:
    from pineforge_data.price_check import check_file
    from pineforge_data.price_check.report import KINDS, sentence_of, summary_of

    report = _report(name)
    data, findings = report["data"], report["findings"]
    assert summary_of(data, data["bar"], report["verdict"], findings) == report["summary"]
    for finding in findings:
        kind, values = finding["kind"], finding["values"]
        assert set(values) - {"reason"} <= set(KINDS[kind]["values"])
        if "openings_moved" in values:
            case = CASES / name
            options = case / "options.json"
            checked = check_file(
                (case / "file.csv").read_bytes(),
                facts=json.loads((case / "facts.json").read_bytes()),
                **(json.loads(options.read_bytes()) if options.exists() else {}),
            )
            actual, = [item for item in checked["findings"] if item["kind"] == kind]
            assert actual == finding
        else:
            assert sentence_of(kind, finding["count"], finding["of"], values) == finding["text"]


def test_cut_short_and_volume_unit() -> None:
    from pineforge_data.price_check.report import KINDS, sentence_of

    order = list(KINDS)
    assert order.index("cut_short") == order.index("bar_size_unclear") - 1
    assert KINDS["cut_short"]["grade"] == "wrong"
    assert order.index("volume_unit") == order.index("splits") + 1
    assert KINDS["volume_unit"]["grade"] == "look"
    assert sentence_of("cut_short", 1, None, {"bars": 1440, "side": "end"}) == (
        "The file ends 1,440 bars before the time that was asked for."
    )
    assert sentence_of("cut_short", 1, None, {"bars": 15, "side": "beginning"}) == (
        "The file begins 15 bars after the time that was asked for."
    )
    assert sentence_of("cut_short", 2, None, {"bars": 33, "side": "both"}) == (
        "The file is short by 33 bars at the beginning and end of the time that was asked for."
    )
    assert sentence_of("volume_unit", 1, None, {"times": 1000, "larger": "behind"}) == (
        "From one day on the volume counts about 1,000 times as much as before and stays there: "
        "the file seems to be put together from two that count it in different units."
    )
    assert sentence_of("volume_unit", 1, None, {"times": 100, "larger": "before"}) == (
        "From one day on the volume counts about 100 times less than before and stays there: "
        "the file seems to be put together from two that count it in different units."
    )
    assert sentence_of("volume_unit", 3, None, {"times": 20, "larger": "before"}) == (
        "On 3 days the volume begins to count something else, the first time about 20 times "
        "less than before: the file seems to be put together from several that count it in "
        "different units."
    )


def test_only_missing_bars_empty_days_and_jumps_can_have_a_reason() -> None:
    from pineforge_data.price_check.report import KINDS, reason_of

    assert all(reason_of(kind) is None for kind in KINDS)
    reasons = {kind: reason_of(kind, "no_trade", "proven") for kind in KINDS}
    assert {kind: why for kind, why in reasons.items() if why} == {
        "missing_bars": "no_trade",
        "empty_days": "no_trade",
        "jumps": "proven",
    }
    assert reason_of("jumps", gaps="no_trade") is None
    assert reason_of("empty_days", prices="proven") is None


def test_known_kinds_in_the_order_of_the_findings() -> None:
    from typing import get_args

    from pineforge_data.price_check.report import KINDS, ORDER, Kind

    assert set(get_args(Kind)) == set(KINDS)
    assert list(ORDER) == list(KINDS)
    for case in CASES.iterdir():
        report = _report(case.name)
        for item in report["not_checked"]:
            if item["needs"] == ["readable_file"] and "off_step" in item["kinds"]:
                remaining = ORDER[ORDER.index("bar_size_unclear") :]
                assert list(remaining) == item["kinds"]


def test_time_words_and_size_units() -> None:
    from pineforge_data.price_check.report import iso_of, sentence_of, words_of

    assert iso_of(0) == "1970-01-01T00:00:00Z"
    assert iso_of(2003) == "1970-01-01T00:00:02.003Z"
    assert words_of(iso_of(2003)) == "1 January 1970 00:00:02"
    assert words_of(iso_of(59)) == "1 January 1970 00:00"
    assert sentence_of("bar_size_changes", 7, 10, {"before": "7D", "after": "1440"}) == (
        "The bars change their size: 1 week at first, 1,440 minutes later."
    )


def test_can_be_read_as_text_with_up_to_three_places_and_what_was_not_checked() -> None:
    from pineforge_data.price_check.report import report_text

    report = _report("closing-times")
    first, second, third = report["findings"]
    assert report_text(report).split("\n") == [
        report["summary"],
        "wrong: " + first["text"],
        "  line 2: 3 February 2025 16:30 to 11 February 2025 21:00 UTC, 28 bars",
        "look: " + second["text"],
        "  line 6: 4 February 2025 14:30 UTC, 1 bar",
        "  line 10: 5 February 2025 14:30 UTC, 1 bar",
        "  line 14: 6 February 2025 14:30 UTC, 1 bar, and 3 more places",
        "look: " + third["text"],
        "  line 5: 3 February 2025 21:00 UTC, 1 bar",
        "  line 9: 4 February 2025 21:00 UTC, 1 bar",
        "  line 13: 5 February 2025 21:00 UTC, 1 bar, and 4 more places",
        "If the file is right, the time zone or the trading hours that you gave are wrong: "
        "those of another market look the same.",
    ]
    assert report_text(_report("time-form")).splitlines()[-1] == "  line 8, time, and the next line"
    assert report_text(_report("dates-only-without-hours")).splitlines()[-1] == (
        "not checked: Which bars should be there, and whether the clock is right: "
        "the trading hours (session) weren't given."
    )


def test_places_without_line_numbers_and_with_percentages() -> None:
    from pineforge_data.price_check.report import report_text

    report = _report("splits")
    finding = report["findings"][0]
    finding["places"][0]["line"] = None
    finding["places"][1]["percent"] = 900.0
    finding["more_places"] = 1
    assert report_text(report).splitlines()[2:] == [
        "  22 January 2025 14:30 UTC, 1 bar, 4:1, -75.1 percent",
        "  line 23: 4 February 2025 14:30 UTC, 1 bar, 1:10, 900 percent, and 1 more place",
    ]


CANNOT_KNOW = (
    "They can't know whether a price is right, which market the file is from or, where nothing in "
    "the file shows it, whether a time is a bar's opening or its end."
)


def test_a_clean_report_says_what_it_cannot_know() -> None:
    from pineforge_data.price_check.report import report_text

    whole = _report("clean-summer-time")
    assert whole["verdict"] == "clean" and not whole["not_checked"]
    lines = report_text(whole).splitlines()
    assert lines[0] == whole["summary"]
    assert lines[-1].startswith("These checks look for holes, ")
    assert lines[-1].endswith(CANNOT_KNOW)
    assert "not checked" not in lines[-1]

    partly = _report("without-facts")
    assert partly["verdict"] == "clean" and partly["not_checked"]
    lines = report_text(partly).splitlines()
    assert lines[-2].startswith("not checked: ")
    assert ", except for what is named above as not checked. " in lines[-1]
    assert lines[-1].endswith(CANNOT_KNOW)


@pytest.mark.parametrize("name", sorted(case.name for case in CASES.iterdir()))
def test_only_a_clean_report_has_that_line(name: str) -> None:
    from pineforge_data.price_check.report import report_text

    report = _report(name)
    lines = report_text(report).splitlines()
    assert (CANNOT_KNOW in lines[-1]) == (report["verdict"] == "clean")
    assert sum(CANNOT_KNOW in line for line in lines) == (report["verdict"] == "clean")


def test_that_line_is_never_cut_off() -> None:
    from pineforge_data.price_check.report import report_text

    report = _report("no-volume")
    assert report["verdict"] == "clean"
    note = report["findings"][0]
    for count in (1, 12, 37, 38, 39, 45):
        report["findings"] = [note] * count
        lines = report_text(report).splitlines()
        assert len(lines) <= 40
        assert lines[-1].endswith(CANNOT_KNOW)


def test_never_longer_than_forty_lines_and_leaves_out_places_before_a_finding() -> None:
    from pineforge_data.price_check.report import report_text

    report = _report("closing-times")
    example = report["findings"][2]
    for count, places in ((5, 3), (9, 3), (12, 2), (19, 1), (31, 0), (45, 0)):
        report["findings"] = [example] * count
        lines = report_text(report).splitlines()
        assert len(lines) == min(40, 1 + count * (1 + places))
        assert sum(line.startswith("look: ") for line in lines) == min(count, 39)

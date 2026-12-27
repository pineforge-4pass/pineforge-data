"""Price file events, including the difference between a date and an opening time."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from pineforge_data.price_check.reader import read_into

if TYPE_CHECKING:
    from pineforge_data.price_check.report import Facts, Fault, Finding, Report, Row


class Events:
    def __init__(self) -> None:
        self.rows: list[Row] = []
        self.faults: list[Fault] = []
        self.reads: list[Row] = []
        self.order: list[str] = []

    def row(self, bar: Row) -> None:
        self.rows.append(bar)
        self.order.append("row")

    def fault(self, fault: Fault) -> None:
        self.faults.append(fault)
        self.order.append(fault["kind"])

    def read(self, bar: Row) -> None:
        self.reads.append(bar)
        self.order.append("read")


HEAD = "time,open,high,low,close\n"
FIRST = "1740960000,41,44,39,42\n"
SECOND = "1740963600,42,44,39,43\n"


def events(file: str | bytes | Iterable[str | bytes], **told: object) -> Events:
    result = Events()
    read_into(result, file, told=told)
    return result


def pieces(data: bytes, width: int) -> Iterator[bytes]:
    for start in range(0, len(data), width):
        yield data[start : start + width]


@pytest.mark.parametrize("mark", [b"\xff\xfe", b"\xfe\xff"])
@pytest.mark.parametrize("width", [None, 1])
def test_utf16_mark_alone_has_no_engine_message(mark: bytes, width: int | None) -> None:
    seen = events(mark if width is None else pieces(mark, width))
    assert seen.faults == [{"kind": "empty", "line": 1, "column": None}]


@pytest.mark.parametrize("width", [None, 1, 7])
def test_unclosed_quote_asks_for_the_clock_only_once(width: int | None) -> None:
    text = (
        "日期,開盤,最高,最低,收盤,成交量\n"
        "2025-11-01 14:30:00,41,44,39,42,7\n"
        "2025-11-08 14:30:00,42,44,\"39,43,9\n"
        "2025-11-15 14:30:00,43,45,41,44,6\n"
    )
    seen = Events()
    read_into(
        seen, text if width is None else pieces(text.encode(), width),
        facts={"timezone": "Asia/Taipei", "session": "1500-0500,0845-1345", "mintick": 1},
    )
    assert seen.order == ["question"]
    assert seen.faults == [
        {"kind": "question", "line": 2, "column": None, "values": {"ask": "clock"}}
    ]


@pytest.mark.parametrize("width", [1, 7, 4096])
def test_broken_bytes_cost_one_line_not_the_file(width: int) -> None:
    data = (HEAD + FIRST).encode() + b"1740961800,37,\xff,31,35\r\n" + SECOND.encode()
    seen = events(pieces(data, width))
    assert seen.order == ["row", "not_text", "row"]
    assert seen.faults == [{"kind": "not_text", "line": 3, "column": None}]
    assert [bar["line"] for bar in seen.rows] == [2, 4]


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-16-be", "big5", "gb18030"])
def test_character_cut_across_pieces(encoding: str) -> None:
    header = "日期,開盤價,最高價,最低價,收盤價,成交量\r\n"
    file = header + "114年3月3日,9,12,7,11,3萬\r\n"
    data = file.encode(encoding)
    if encoding == "utf-16-be":
        data = b"\xfe\xff" + data
    seen = events(pieces(data, 1))
    assert seen.order == ["dates_only", "row"]
    assert seen.rows == [
        {"line": 2, "time": 1740960000000, "open": 9, "high": 12, "low": 7,
         "close": 11, "volume": 30000}
    ]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
def test_decoder_flushes_and_rejects_an_unfinished_character(encoding: str) -> None:
    data = (HEAD + FIRST * 23 + "未").encode(encoding)[:-1]
    seen = events(pieces(data, 7))
    assert len(seen.rows) == 23
    assert seen.faults == [{"kind": "not_text", "line": 25, "column": None}]


@pytest.mark.parametrize("header", [b"PK\x03\x04", b"\x1f\x8b", b"PAR1", b"\xd0\xcf\x11\xe0"])
def test_packed_signature_split_between_pieces(header: bytes) -> None:
    assert events(pieces(header + b"\xff", 1)).faults == [
        {"kind": "packed", "line": 1, "column": None}
    ]


@pytest.mark.parametrize("sep", [",", ";", "\t", "|"])
def test_separators_quotes_and_physical_line_numbers(sep: str) -> None:
    head = sep.join(["Note", "Open Time", "O", "H", "L", "Last", "Vol"])
    row = sep.join([f"\"one{sep}\r\n\"\"two\"\"\"", "1740960000", "8", "10", "5", "7", "2K"])
    seen = events(iter(f"Title\r\n{head}\r\n{row}\r\n{head}\rfooter"))
    assert seen.rows == [
        {"line": 3, "time": 1740960000000, "open": 8, "high": 10, "low": 5,
         "close": 7, "volume": 2000}
    ]
    assert [(item["kind"], item["line"]) for item in seen.faults] == [
        ("lines_skipped", 5), ("lines_skipped", 6)
    ]


def test_fault_order_and_numbers_the_engine_reads_anyway() -> None:
    seen = events(HEAD + FIRST + SECOND + "bad,1_0,x,5,12\n1740967200,1_2,15,11,13")
    assert seen.order == ["row", "row", "number", "number", "time_form", "number", "read"]
    assert [item["column"] for item in seen.faults] == ["open", "high", "time", "open"]
    assert [item["engine"] for item in seen.faults] == [
        None, "line 4: not a number", "line 4: not a number", None
    ]
    assert seen.reads == [
        {"line": 5, "time": 1740967200000, "open": 12, "high": 15, "low": 11,
         "close": 13, "volume": None}
    ]


def test_no_read_ahead_after_a_question() -> None:
    def file() -> Iterator[str]:
        yield "time,open,high,low,close,close\n"
        yield "1740960000,11,16,9,13,14\n1740963600,13,18,10,14,15\n"
        pytest.fail("asked for data after the question")

    seen = events(file())
    assert seen.faults == [{"kind": "question", "line": 2, "column": None,
                            "values": {"ask": "column", "role": "close", "columns": ["5", "6"]}}]
    assert not seen.rows


def test_whole_or_streamed_with_mixed_pieces() -> None:
    seen = Events()

    def file() -> Iterator[str | bytes]:
        yield HEAD.encode()
        yield FIRST
        yield SECOND
        assert len(seen.rows) == 2
        yield b"1740967200,43,45,41,44"

    read_into(seen, file())
    assert seen.order == ["row"] * 3
    assert [bar["time"] for bar in seen.rows] == [1740960000000, 1740963600000, 1740967200000]


def test_numeric_grammar_and_decimal_answers() -> None:
    file = "time;open;high;low;close\n1740960000;17,200;18,000;16,300;17,500\n"
    assert events(file).faults[0]["values"] == {"ask": "decimal"}
    assert events(file, decimal=",").rows[0]["open"] == 17.2
    assert events(file, decimal=".").rows[0]["open"] == 17200
    assert events(file.replace(",", ".")).order == ["decimal_point", "row"]
    large = events(HEAD + "1740960000,1e30,1e31,1e-30,0\n1740963600,1e32,1e33,1e-31,\uff11\uff12")
    assert [bar["open"] for bar in large.rows] == [1e30]
    assert [item["column"] for item in large.faults] == ["open", "high", "low", "close"]


@pytest.mark.parametrize(("row", "thousands", "decimals"), [
    # Taiwan's index out of Excel: the prices have commas, the volume has none.
    ('"23,412","23,431","23,337","23,350",8070', (23412, 8070), (23.412, 8070)),
    ('23412,23431,23337,23350,"8,070"', (23412, 8070), (23412, 8.07)),
    ('"23,412","23,431","23,337","23,350","8,070"', (23412, 8070), (23.412, 8.07)),
])
def test_a_number_without_a_comma_does_not_say_what_the_others_mean(
    row: str, thousands: tuple[float, float], decimals: tuple[float, float]
) -> None:
    file = "time,open,high,low,close,volume\n" + "".join(
        f"{1740960000 + 3600 * hour},{row}\n" for hour in range(50)
    )
    assert events(file).faults[0]["values"] == {"ask": "decimal"}
    for sign, wanted in ((".", thousands), (",", decimals)):
        read = events(file, decimal=sign)
        assert not read.faults and len(read.rows) == 50
        assert (read.rows[0]["open"], read.rows[0]["volume"]) == wanted


@pytest.mark.parametrize(("proof", "opening"), [
    ('"1,234,567"', 23412), ('"8,070.5"', 23412), ('"12,5"', 23.412),
])
def test_one_number_that_proves_its_sign_answers_for_all(proof: str, opening: float) -> None:
    prices = '"23,412","23,431","23,337","23,350"'
    file = "time,open,high,low,close,volume\n" + "".join(
        f"{1740960000 + 3600 * hour},{prices},{8070 if hour < 30 else proof}\n"
        for hour in range(50)
    )
    read = events(file)
    assert not read.faults and {bar["open"] for bar in read.rows} == {opening}


GERMAN = """"Datum","Zuletzt","Er\u00f6ffn.","Hoch","Tief","Vol.","+/- %"
"04.03.2025","301","299","301","299","0,06K","-0,45%"
"03.03.2025","299","302","302","299","0,62K","-0,45%"
"28.02.2025","302","305","305","302","0,04K","-0,45%"
"""
BY_NUMBER = {"time": 0, "open": 2, "high": 3, "low": 4, "close": 1}
BY_NAME = {
    "time": "Datum", "open": "Er\u00f6ffn.", "high": "Hoch", "low": "Tief", "close": "Zuletzt",
}


@pytest.mark.parametrize("columns", [BY_NUMBER, BY_NAME], ids=["by number", "by name"])
def test_a_first_price_that_looks_like_a_time_does_not_lose_its_row(
    columns: Mapping[str, object]
) -> None:
    """301 could be one minute past three."""
    seen = events(GERMAN, columns=columns, day_first=True)
    read = [(bar["line"], bar["open"], bar["close"]) for bar in seen.rows]
    assert read == [(4, 305, 302), (3, 302, 299), (2, 299, 301)]  # Turned round, oldest first.
    assert [fault["kind"] for fault in seen.faults] == ["dates_only"]


@pytest.mark.parametrize("words", ["", "my prices\n"])
def test_a_first_row_that_is_no_bar_is_asked_about_and_not_dropped(words: str) -> None:
    """Without names, and with a high below its low, line 1 looks like no row of prices."""
    rows = "2025-03-04;930;925;935;931\n2025-03-05;931;935;925;930\n2025-03-06;930;936;926;935\n"
    seen = events(words + rows)
    assert not seen.rows
    assert [fault["values"] for fault in seen.faults] == [{"ask": "columns"}]
    named = {"time": 0, "open": 1, "high": 2, "low": 3, "close": 4}
    assert len(events(words + rows, columns=named).rows) == 3


def test_quoted_points_between_commas_are_named_too() -> None:
    """Investing.com's German page, whole prices above a thousand."""
    file = GERMAN.replace('"301"', '"2.301"').replace('"299"', '"2.299"').replace(
        '"302"', '"2.302"').replace('"305"', '"2.305"')
    seen = events(file, columns=BY_NUMBER, day_first=True)
    assert [fault["kind"] for fault in seen.faults] == ["decimal_point", "dates_only"]
    # The volume proves the sign, if it is read.
    for more, told in ({}, {"decimal": ","}), ({"volume": 5}, {}):
        right = events(file, columns=BY_NUMBER | more, day_first=True, **told)
        assert [bar["close"] for bar in right.rows] == [2302, 2299, 2301]
        assert [fault["kind"] for fault in right.faults] == ["dates_only"]


def test_a_point_that_may_mean_thousands_is_named_beside_a_plain_volume_too() -> None:
    """Germany's index out of Excel, whose whole points are grouped with a point."""
    file = "time;open;high;low;close;volume\n1740960000;23.412;23.431;23.337;23.350;8070\n"
    assert events(file).order == ["decimal_point", "row"]
    assert events(file, decimal=",").rows[0]["open"] == 23412


FULL = "time,open,high,low,close,volume\n"


@pytest.mark.parametrize("rows", [
    "2025-01-06T09:30:00Z,10,13,9,12,7\n2025-01-06T09:31:00Z,11,14,10,13,75,8\n",
    "2025-01-06T09:30:00Z,10,13,9,12,50,7\n2025-01-06T09:31:00Z,11,14,10,13,75,8\n",
])
def test_a_row_wider_than_its_heading_is_not_read(rows: str) -> None:
    """13,75 is one price with a decimal comma. It must not become a close and a volume."""
    seen = events(FULL + rows)
    assert not any(bar["volume"] in (50, 75) for bar in seen.rows)
    assert ("separator", 3) in [(fault["kind"], fault["line"]) for fault in seen.faults]
    empty = FULL + "2025-01-06T09:30:00Z,10,13,9,12,7,\n2025-01-06T09:31:00Z,11,14,10,13,8,  \n"
    assert len(events(empty).rows) == 2 and not events(empty).faults


def test_characters_behind_a_closing_quote_are_no_number() -> None:
    rows = "2025-01-06T09:30:00Z,10,13,9,12,\"7\"50\n2025-01-06T09:31:00Z,11,14,10,13,\"8\" \n"
    seen = events(FULL + rows)
    assert [(fault["kind"], fault["line"]) for fault in seen.faults] == [("number", 2)]
    assert [bar["volume"] for bar in seen.rows] == [8]


@pytest.mark.parametrize(("heading", "opens"), [
    ("time UTC\u221205:00", "2025-01-06T14:30"), ("time (UTC\u20135)", "2025-01-06T14:30"),
    ("time (UTC-05:00)", "2025-01-06T14:30"), ("time (GMT+8)", "2025-01-06T01:30"),
    ("time (UTC+05:45)", "2025-01-06T03:45"), ("time (UTC)", "2025-01-06T09:30"),
    ("time (GMT+08:90)", None), ("time UTC+8:30:15", None), ("time (UTC+25)", None),
    ("time (UTC+8.5)", None),
])
def test_an_offset_in_a_heading_is_read_whole_or_asked_about(
    heading: str, opens: str | None
) -> None:
    seen = events(FULL.replace("time", heading) + "2025-01-06T09:30,10,13,9,12,7\n")
    if opens is None:
        assert [fault["values"] for fault in seen.faults] == [{"ask": "clock"}]
    else:
        assert [bar["time"] for bar in seen.rows] == [utc_ms(opens)]


def test_an_answer_on_one_column_does_not_settle_another() -> None:
    file = FULL.replace("volume", "volume,close") + "2025-01-06T09:30:00Z,10,13,9,12,7,11\n"
    assert events(file).faults[0]["values"]["ask"] == "column"
    assert events(file, columns={"open": 1}).faults[0]["values"]["ask"] == "column"
    assert events(file, columns={"close": 6}).rows[0]["close"] == 11


def test_dates_with_two_readings_and_a_separate_clock() -> None:
    text = "Date;Time (UTC);Open;High;Low;Close\n03/04/2025;08:30;12;15;10;13\n"
    assert events(text).faults[0]["values"] == {"ask": "day_first"}
    april = utc_ms("2025-04-03T08:30")
    march = utc_ms("2025-03-04T08:30")
    assert events(text, day_first=True).rows[0]["time"] == april
    assert events(text, dayFirst=False).rows[0]["time"] == march
    certain = text + "14/04/2025;08:30;13;17;10;16\n"
    assert events(certain).rows[0]["time"] == april
    said = events(certain, day_first=False)  # An answer holds; the line that contradicts it stops.
    assert said.rows[0]["time"] == march and len(said.rows) == 1
    assert [(item["kind"], item["line"]) for item in said.faults] == [("time_mixed", 3)]


def test_a_date_with_a_colon_and_a_skipped_or_repeated_hour() -> None:
    def two(day: str, hour: str) -> Events:
        rows = "".join(f"{day} {stamp},15,18,10,13\n" for stamp in ["00:15", hour, hour, "03:15"])
        return events(HEAD + rows, clock="America/New_York")

    assert two("2025-03-09", "02:30").order == ["row", "time_skipped", "time_skipped", "row"]
    fall = two("2025-11-02", "01:30")
    assert [bar["time"] for bar in fall.rows[1:3]] == [
        utc_ms("2025-11-02T05:30"), utc_ms("2025-11-02T06:30")
    ]


def test_short_final_bar_opens_where_the_previous_one_ended() -> None:
    seen = events(HEAD + FIRST + SECOND + "1740965400,43,45,39,41", closing="60")
    assert seen.order == ["row", "row", "row", "closings_moved"]
    assert [bar["time"] for bar in seen.rows] == [1740956400000, 1740960000000, 1740963600000]


def utc_ms(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() * 1000)


SHARE: Facts = {"timezone": "America/New_York", "session": "0930-1600", "mintick": 0.01}
ALWAYS: Facts = {"timezone": "Etc/UTC", "session": "24x7", "mintick": 0.1}
DAYS = [f"2025-03-{day:02}" for day in (3, 4, 5, 6, 7, 10, 11, 12)]
OPENINGS = [day + ("T14:30:00Z" if day < "2025-03-09" else "T13:30:00Z") for day in DAYS]
MIDNIGHTS = [day + "T00:00:00Z" for day in DAYS]
TAIPEI = [(datetime.fromisoformat(day) - timedelta(hours=8)).isoformat() + "Z" for day in DAYS]


def daily(stamps: list[str]) -> str:
    return HEAD + "".join(
        f"{stamp},{41 + index % 3},45,39,{41 + (index + 1) % 3}\n"
        for index, stamp in enumerate(stamps)
    )


def check(
    stamps: list[str], facts: Facts | None = SHARE, **told: object
) -> tuple[list[int], Report]:
    from pineforge_data.price_check.check import PriceCheck

    sink = PriceCheck(facts=facts)
    times: list[int] = []
    read_into(sink, daily(stamps), facts=facts, told=told,
              hear=lambda row, dated: times.append(row["time"]))
    return times, sink.end()


def kinds(report: Report) -> list[str]:
    return [item["kind"] for item in report["findings"] if item["kind"] != "no_volume"]


def finding(report: Report, kind: str) -> Finding:
    return next(item for item in report["findings"] if item["kind"] == kind)


def test_hands_on_each_bar_as_the_check_gets_it_and_whether_it_has_only_a_date() -> None:
    opens = [utc_ms("2025-03-07T14:30"), utc_ms("2025-03-10T13:30")]
    inputs = [(["2025-03-07", "2025-03-10"], True), ([str(ms // 1000) for ms in opens], False)]
    heard: list[tuple[int, bool]] = []
    for stamps, dated in inputs:
        seen = Events()
        heard.clear()
        read_into(
            seen, daily(stamps), facts=SHARE,
            hear=lambda bar, date: heard.append((bar["time"], date)),
        )
        assert heard == [(ms, dated) for ms in opens]
        assert [bar["time"] for bar in seen.rows] == opens


def test_reads_files_that_belong_together_into_one_check_and_counts_their_lines_on() -> None:
    from pineforge_data.price_check.check import PriceCheck

    sink = PriceCheck(facts=ALWAYS)
    early = daily([f"2025-03-03T0{hour}:00:00Z" for hour in range(4)])
    first = read_into(sink, early, facts=ALWAYS)
    other = (
        "Another file\n\nLast;Low;High;Open;Date (UTC)\n"
        "41,5;38;43;41;03.03.2025 06:00\n41,5;bad;43;41;03.03.2025 07:00\n"
        "41,5;38;43;41;13.03.2025 07:00"
    )
    second = read_into(sink, other, facts=ALWAYS, above=first.lines)
    assert (first.fault, first.lines, second.lines) == (None, 5, 6)
    assert second.fault == {"code": "number", "line": 5, "column": "low"}
    report = sink.end()
    assert report["data"]["rows"] == 6
    assert report["data"]["first"] == "2025-03-03T00:00:00Z"
    assert report["data"]["last"] == "2025-03-13T07:00:00Z"
    assert finding(report, "number")["places"] == [
        {"line": 10, "from": None, "to": None, "count": 1, "column": "low"}
    ]
    gap = finding(report, "missing_bars")["places"][0]
    assert (gap["line"], gap["from"], gap["count"]) == (9, "2025-03-03T04:00:00Z", 2)


EPOCHS = [str(utc_ms(day) // 1000) for day in DAYS]
UTC_FORMS = pytest.mark.parametrize(
    "stamps",
    [MIDNIGHTS, EPOCHS, *[[stamp + zeros for stamp in EPOCHS] for zeros in ("000", "000000")]],
    ids=["with a zone", "in seconds", "in milliseconds", "in microseconds"],
)


def test_as_dates_alone_they_open_when_the_market_does_across_the_clock_change() -> None:
    assert check(DAYS)[0] == list(map(utc_ms, OPENINGS))


@pytest.mark.parametrize(
    ("zone", "session"),
    [
        ("Etc/UTC", "24x7"), ("America/New_York", "0930-1600"),
        ("America/Chicago", "1700-1600"), ("Europe/Berlin", "0900-1730"),
        ("Asia/Taipei", "0845-1345"), ("Australia/Sydney", "1000-1600"),
    ],
)
def test_a_year_of_days_stamped_at_either_end(zone: str, session: str) -> None:
    facts: Facts = {"timezone": zone, "session": session}
    first = datetime(2025, 1, 1, tzinfo=UTC)
    days = [first + timedelta(days=index) for index in range(365)]
    if session != "24x7":
        days = [day for day in days if day.weekday() < 5 and (day.month, day.day) != (1, 1)]
    opens, _ = check([day.date().isoformat() for day in days], facts)
    for offset, answer in [(0, "beginning"), (1, "end")]:
        stamps = [(day + timedelta(days=offset)).isoformat() for day in days]
        found, report = check(stamps, facts, dayStamp=answer)
        assert "question" not in kinds(report)
        assert found == opens


def test_local_midnight_is_a_written_date_not_an_instant_at_midnight_utc() -> None:
    stamps = [f"2025-01-{day:02} 00:00:00" for day in (22, 15, 8, 1)]
    for facts in (ALWAYS, SHARE, None):
        _, report = check(stamps, facts, clock="America/New_York")
        assert "dates_only" in kinds(report)
        assert "days_moved" not in kinds(report)
        assert "question" not in kinds(report)


def test_sparse_midnights_are_not_held_to_a_daily_weekday_pattern() -> None:
    stamps = [f"2025-03-{day:02}T00:00:00Z" for day in (1, 2, 4, 6, 8, 10, 11, 13)]
    times, report = check(stamps, ALWAYS)
    assert times == list(map(utc_ms, stamps))
    assert "question" not in kinds(report)


def test_fewer_than_five_last_minutes_do_not_prove_daily_bars() -> None:
    local = [day + "T24:00" for day in DAYS[:4]]
    assert finding(check(local)[1], "question")["values"]["ask"] == "clock"
    zoned = [stamp + "Z" for stamp in local]
    times, report = check(zoned, ALWAYS)
    assert times == [utc_ms(day) + 86_400_000 for day in DAYS[:4]]
    assert "days_moved" not in kinds(report)


@pytest.mark.parametrize("answer", ["beginning", "end", "unknown"])
def test_an_ambiguous_broker_close_uses_the_answer_not_a_guess(answer: str) -> None:
    days = [6, 7, 8, 9, 13]
    stamps = [f"2025-01-{day:02}T22:00Z" for day in days]
    facts: Facts = {"timezone": "America/Chicago", "session": "1700-1600"}
    times, report = check(stamps, facts, dayStamp=answer)
    shift = int(answer == "end")
    assert times == [utc_ms(f"2025-01-{day - shift:02}T23:00") for day in days]
    assert ("day_unclear" in kinds(report)) == (answer == "unknown")
    assert ("closings_moved" in kinds(report)) == (answer == "end")


def test_open_time_does_not_move_an_evening_to_the_previous_day() -> None:
    stamps = [f"2025-07-{day:02}T21:00Z" for day in (7, 8, 9, 10, 11)]
    facts: Facts = {"timezone": "America/Chicago", "session": "1700-1600"}
    seen = Events()
    read_into(seen, daily(stamps).replace("time,", "open_time,"), facts=facts)
    assert [row["time"] for row in seen.rows] == list(map(utc_ms, stamps))
    assert not seen.faults


def test_one_missing_monday_without_market_hours_is_not_a_reason_to_backdate() -> None:
    dates = [f"2025-03-{day:02}T00:00Z" for day in (4, 5, 6, 7, 8, 11, 12)]
    times, report = check(dates, None)
    assert not times
    assert finding(report, "question")["values"] == {"ask": "day_stamp"}
    times, _ = check(dates, None, dayStamp="beginning")
    assert times == list(map(utc_ms, dates))


def test_last_minute_on_the_market_clock_can_have_a_partial_newest_day() -> None:
    stamps = [f"2025-03-{day:02}T04:59Z" for day in (4, 5, 6, 7)] + ["2025-03-07T17:00Z"]
    times, report = check(stamps)
    assert times == [utc_ms(f"2025-03-{day:02}T14:30") for day in range(3, 8)]
    assert kinds(report) == ["last_bar", "days_moved"]
    assert finding(report, "last_bar")["places"][0]["line"] == 6


def test_a_repeated_last_minute_on_the_market_clock_names_the_written_day() -> None:
    seen = Events()
    text = daily([f"2025-03-{day:02}T23:59+08:00" for day in range(4, 12)])
    facts: Facts = {"timezone": "Asia/Taipei", "session": "1500-0500,0845-1345"}
    read_into(seen, text, facts=facts, bar="W")
    assert seen.rows[0]["time"] == utc_ms("2025-03-04T00:45")
    assert seen.faults == [{"kind": "days_moved", "line": 2, "column": None,
                            "values": {"stand": "day_end"}}]


def test_daily_stamps_after_the_last_session_are_not_silently_backdated() -> None:
    facts: Facts = {"timezone": "Asia/Taipei", "session": "1500-0500,0845-1345"}
    stamps = [f"2025-03-{day:02}T14:00+08:00" for day in range(3, 8)]
    seen = Events()
    read_into(seen, daily(stamps).replace("time,", "close_time,"), facts=facts)
    assert not seen.faults
    assert [row["time"] for row in seen.rows] == [utc_ms(stamp[:10] + "T06:00") for stamp in stamps]


def test_an_evening_stamp_can_identify_the_next_day_but_not_the_previous_one() -> None:
    text = daily(["2025-03-03T09:30+08:00", "2025-03-04T09:30+08:00"])
    facts: Facts = {"timezone": "America/Chicago", "session": "1700-1600"}
    seen = Events()
    read_into(seen, text.replace("time,", "close_time,"), facts=facts)
    assert seen.rows[0]["time"] == utc_ms("2025-03-02T23:00")
    assert seen.faults[0]["values"] == {"stand": "day_before"}


def test_a_weekly_closing_time_does_not_prove_a_daily_opening() -> None:
    text = daily([f"2025-03-{day:02}T00:00Z" for day in (1, 8, 15, 22, 29)])
    seen = Events()
    read_into(seen, text.replace("time,", "close_time,"), facts=SHARE, bar="W")
    assert not seen.rows and seen.order == ["columns"]


def test_explicit_unknown_is_reported_after_the_written_dates() -> None:
    seen = Events()
    stamps = [f"2025-03-{day:02}T00:00-05:00" for day in range(5, 13)]
    read_into(seen, daily(stamps), told={"dayStamp": "unknown"})
    assert seen.order == ["dates_only", *["row"] * len(stamps), "day_unclear"]
    assert seen.faults[-1]["line"] is None


def test_a_paired_later_close_proves_an_opening_even_at_an_offset_midnight() -> None:
    text = "timestamp,open,high,low,close,volume,close_time\n" + "".join(
        f"2025-03-{day:02}T00:00-05:00,9,11,7,10,1,2025-03-{day:02}T14:00-05:00\n"
        for day in range(4, 9)
    )
    seen = Events()
    read_into(seen, text, facts=SHARE)
    assert seen.rows[0]["time"] == utc_ms("2025-03-04T14:30")
    assert seen.order == ["dates_only", *["row"] * 5]


def test_an_answer_on_day_and_month_counts_from_the_first_row_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many rows of 01/01 say nothing about the order, so the answer may not be passed over."""
    monkeypatch.setattr("pineforge_data.price_check.reader._MAX_WAITING", 3)
    stamps = [f"01/01/2025 00:0{minute}" for minute in range(4)] + ["01/02/2025 00:00"]
    for first, last in [(True, "2025-02-01"), (False, "2025-01-02")]:
        seen = events(daily(stamps), day_first=first, clock="UTC")
        assert seen.rows[-1]["time"] == utc_ms(last) and len(seen.rows) == 5


def test_a_close_time_heading_alone_never_dates_a_day_earlier() -> None:
    stamps = [f"2025-03-{day:02}T00:00:00Z" for day in range(7, 12)]
    text = daily(stamps).replace("time,", "close_time,")
    seen = Events()
    result = read_into(seen, text, facts=ALWAYS)
    assert not seen.rows and result.question == "day_stamp"
    for answer, shift in [("beginning", 0), ("end", -86_400_000)]:
        seen = Events()
        read_into(seen, text, facts=ALWAYS, told={"dayStamp": answer})
        assert [row["time"] for row in seen.rows] == [utc_ms(stamp) + shift for stamp in stamps]
    seen = Events()
    weekdays = daily(MIDNIGHTS).replace("time,", "close_time,")
    read_into(seen, weekdays, facts=SHARE, told={"dayStamp": "end"})
    assert [row["time"] for row in seen.rows] == list(map(utc_ms, OPENINGS))


def test_a_sole_intraday_closing_column_is_not_an_opening() -> None:
    seen = events((HEAD + FIRST + SECOND).replace("time,", "close_time,"))
    assert not seen.rows
    assert seen.order == ["columns"]


@pytest.mark.parametrize("suffix", ["23:59", "23:59:59.999", "24:00"])
@pytest.mark.parametrize("zone", ["", "Z", "+08:00"])
def test_a_day_ending_in_its_last_minute_belongs_to_the_written_date(
    suffix: str, zone: str,
) -> None:
    stamps = [f"{day}T{suffix}{zone}" for day in DAYS]
    result, report = check(stamps, SHARE, dayStamp="end")
    assert result == list(map(utc_ms, OPENINGS))
    assert kinds(report) == ["days_moved"]
    assert finding(report, "days_moved")["values"] == {"stand": "day_end"}


def test_one_bar_an_hour_is_not_a_daily_bar_even_if_only_midnights_traded() -> None:
    from pineforge_data.price_check import check_file

    stamps = [f"2025-03-{day:02}T00:00:00Z" for day in range(4, 9)]
    report = check_file(daily(stamps), facts=SHARE, bar="60")
    assert report["data"]["first"] == stamps[0]
    assert report["data"]["last"] == stamps[-1]
    assert "days_moved" not in kinds(report)


def test_intraday_closes_beside_dates_do_not_count_as_openings() -> None:
    text = daily(["2025-03-03,14:31:00Z", "2025-03-03,14:32:00Z"])
    seen = events(text.replace("time,", "date,close_time,"))
    assert not seen.rows and seen.order == ["columns"]


def test_split_open_time_needs_no_answer() -> None:
    stamps = [f"2025-03-{day:02},00:00:00Z" for day in range(7, 12)]
    seen = Events()
    text = daily(stamps).replace("time,", "date,open_time,")
    result = read_into(seen, text, facts=ALWAYS)
    assert result.question is None
    assert [row["time"] for row in seen.rows] == [utc_ms(stamp[:10]) for stamp in stamps]


def test_a_weekly_series_and_four_midnights_do_not_ask_a_daily_question() -> None:
    for count, stride in [(7, 7), (4, 1)]:
        first = datetime(2025, 1, 1, tzinfo=UTC)
        stamps = [(first + timedelta(days=index * stride)).isoformat() for index in range(count)]
        result, report = check(stamps, ALWAYS)
        assert len(result) == count
        assert "question" not in kinds(report)


@UTC_FORMS
def test_days_at_midnight_utc_are_the_same_bars_and_the_report_says_so(stamps: list[str]) -> None:
    times, report = check(stamps)
    assert times == list(map(utc_ms, OPENINGS))
    assert kinds(report) == ["days_moved"]
    moved = finding(report, "days_moved")
    assert (moved["grade"], moved["count"], moved["of"]) == ("note", 8, 8)
    assert moved["values"] == {"stand": "midnight_utc"}
    assert moved["places"] == [{"line": 2, "from": OPENINGS[0], "to": OPENINGS[-1], "count": 8}]
    assert "stand at midnight UTC" in moved["text"]
    assert report["verdict"] == "clean"


@pytest.mark.parametrize("double", [False, True])
def test_by_a_clock_that_was_told_also_where_one_of_them_is_there_twice(double: bool) -> None:
    days = DAYS[:int(double)] + DAYS
    times, report = check([day + " 08:00" for day in days], clock="Asia/Taipei")
    assert times == list(map(utc_ms, OPENINGS[:int(double)] + OPENINGS))
    assert kinds(report) == (["doubles"] if double else []) + ["days_moved"]
    assert finding(report, "days_moved")["values"] == {"stand": "midnight_utc"}


@UTC_FORMS
def test_a_future_that_trades_at_midnight_utc_opens_the_evening_before(stamps: list[str]) -> None:
    facts: Facts = {"timezone": "America/Chicago", "session": "1700-1600", "mintick": 0.01}
    times, _ = check(stamps, facts)
    assert times == check(DAYS, facts)[0]
    assert times[0] == utc_ms("2025-03-02T23:00")


@UTC_FORMS
def test_where_the_day_opens_at_midnight_utc_nothing_is_said(stamps: list[str]) -> None:
    tokyo: Facts = {"timezone": "Asia/Tokyo", "session": "0900-1530", "mintick": 0.01}
    for market in (ALWAYS, tokyo):
        times, report = check(stamps, market)
        assert times == list(map(utc_ms, DAYS))
        assert "days_moved" not in kinds(report)


def test_without_the_hours_of_a_market_nobody_knows_of_another_opening() -> None:
    times, report = check(MIDNIGHTS, None)
    assert times == list(map(utc_ms, DAYS))
    assert kinds(report) == ["long_gaps"]


LATE = [*MIDNIGHTS[:-1], "2025-03-12T15:20:11Z"]


@pytest.mark.parametrize(
    "stamps", [LATE, [*EPOCHS[:-1], "1741792811"], [*MIDNIGHTS[:-1], "2025-03-13T00:40:00Z"]],
    ids=["with a zone", "in seconds", "in the evening"],
)
def test_newest_day_not_over_is_that_day_and_the_report_says_where(stamps: list[str]) -> None:
    times, report = check(stamps)
    assert times == list(map(utc_ms, OPENINGS))
    assert kinds(report) == ["last_bar", "days_moved"]
    last = finding(report, "last_bar")
    assert (last["grade"], last["count"], last["of"], last["values"]) == ("look", 1, None, {})
    assert last["places"] == [{"line": 9, "from": None, "to": None, "count": 1}]
    assert report["verdict"] == "look"


def test_in_a_file_that_begins_with_it_on_its_first_line() -> None:
    times, report = check(LATE[::-1])
    assert times == list(map(utc_ms, OPENINGS))
    assert finding(report, "last_bar")["places"][0]["line"] == 2


def test_newest_day_without_the_hours_of_a_market_is_said_too() -> None:
    assert kinds(check(LATE, None)[1]) == ["last_bar", "long_gaps"]


def test_beside_a_bar_of_the_same_day_the_day_is_there_twice() -> None:
    _, report = check([*MIDNIGHTS, LATE[-1]])
    assert kinds(report) == ["doubles", "last_bar", "days_moved"]
    double = finding(report, "doubles")
    assert (double["grade"], double["count"], double["places"][0]["line"]) == ("stop", 1, 10)
    assert finding(report, "last_bar")["places"][0]["line"] == 10


def test_newest_day_does_not_hide_the_odd_hour_of_the_others() -> None:
    assert "odd_hour" in kinds(check([*TAIPEI[:-1], LATE[-1]])[1])


def test_at_midnight_on_the_market_clock_they_are_dates() -> None:
    stamps = [day + ("T05:00:00Z" if day < "2025-03-09" else "T04:00:00Z") for day in DAYS]
    times, report = check(stamps)
    assert times == list(map(utc_ms, OPENINGS))
    moved = finding(report, "days_moved")
    assert moved["values"] == {"stand": "midnight"}
    assert moved["text"] == (
        "The days in the file stand at midnight; "
        "each bar opens when the trading hours open that day."
    )


def test_at_its_close_they_move_to_the_opening_on_the_market_clock_and_in_utc() -> None:
    close = [day + ("T21:00:00Z" if day < "2025-03-09" else "T20:00:00Z") for day in DAYS]
    local = check([day + " 16:00" for day in DAYS], clock="America/New_York")
    for times, report in (local, check(close)):
        assert times == list(map(utc_ms, OPENINGS))
        assert kinds(report) == ["days_moved"]
        moved = finding(report, "days_moved")
        assert moved["values"] == {"stand": "close"}
        assert moved["text"] == (
            "The days in the file stand at the hour at which the market closes; "
            "each bar was moved to the opening of its day."
        )


def test_at_its_opening_they_are_what_they_are() -> None:
    times, report = check(OPENINGS)
    assert times == list(map(utc_ms, OPENINGS))
    assert not kinds(report)


def test_odd_hour_dates_may_be_those_of_another_clock() -> None:
    times, report = check(TAIPEI)
    assert times[0] == utc_ms("2025-03-02T16:00")
    assert kinds(report) == ["empty_days", "outside_hours", "odd_hour"]
    odd = finding(report, "odd_hour")
    assert (odd["grade"], odd["count"], odd["of"], odd["values"]) == ("look", 8, 8, {})
    assert len(odd["places"]) == 1
    place = odd["places"][0]
    assert (place["line"], place["from"], place["count"]) == (2, "2025-03-02T16:00:00Z", 8)
    assert odd["text"].endswith("(clock).")


def test_odd_hours_are_the_right_days_once_their_clock_is_told() -> None:
    times, report = check(TAIPEI, clock="Asia/Taipei")
    assert times == list(map(utc_ms, OPENINGS))
    assert kinds(report) == ["days_moved"]


def test_dates_alone_once_their_clock_is_told_but_market_hours_are_not() -> None:
    times, report = check(TAIPEI, None, clock="Asia/Taipei")
    assert times == list(map(utc_ms, DAYS))
    assert kinds(report) == ["dates_only", "long_gaps"]
    dates = finding(report, "dates_only")
    assert (dates["grade"], dates["values"]) == ("look", {"opens": "midnight_utc"})


def test_odd_hour_shows_round_the_clock_too() -> None:
    assert "odd_hour" in kinds(check(TAIPEI, ALWAYS)[1])


def test_no_odd_hour_where_days_are_few_parted_or_bars_are_shorter() -> None:
    changed = [stamp.replace("05T16", "05T17") for stamp in TAIPEI]
    hours = [f"2025-03-03T{hour}:00:00Z" for hour in range(15, 23)]
    for stamps in [TAIPEI[:4], changed, hours]:
        assert "odd_hour" not in kinds(check(stamps)[1])

"""Check a price file without changing it."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime, timedelta
from itertools import chain
from math import isclose
from pathlib import Path
from shutil import which
from subprocess import list2cmdline
from typing import BinaryIO, TextIO

from ..price_check import Facts, Fault, Report, Row, Values, check_file, report_text
from ..price_check._bars import Size, _duration, size_named, usual
from ..price_check.hours import is_timezone, read_session
from ..price_check.names import PRICES, SPACE, Layout, cell, chosen, is_beginning, is_end, plain
from ..price_check.reader import _Reader, read_into
from ..price_check.report import _size_words as size_words
from ..price_check.times import DAY, FileClock, TimeColumn, closing_length

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MILLISECOND = timedelta(milliseconds=1)
_END = (datetime(2100, 1, 1, tzinfo=UTC) - _EPOCH) // _MILLISECOND
# What a backtest reads from the same market file and a check has no use for.
_OTHER_FACTS = frozenset((
    "basecurrency", "country", "currency", "currency_rates", "description", "extended_hours",
    "mincontract", "minmove", "pointvalue", "pricescale", "pro_name", "qty_step",
    "regular_hours", "root", "series_origin_ms", "session_kind", "ticker", "tickerid", "type",
    "variable_tick_size", "volumetype",
))
_DAYS_AT_THEIR_END = (
    "For days that stand at the midnight behind them, say --day-stamp end. For days that stand "
    "at the end of the trading, say which market it is, with --timezone and --session"
)


def _timestamp(text: str) -> int:
    if re.fullmatch(r"[0-9]+", text):
        if len(text) < 12:  # Seconds, or a date without its dashes; both would land in 1970.
            raise argparse.ArgumentTypeError(
                "milliseconds have 13 digits; for seconds add 000, or write a time such as "
                "2025-01-01T00:00:00Z"
            )
        value = int(text)
    else:
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError:
            raise argparse.ArgumentTypeError("expected a zoned time or milliseconds") from None
        if stamp.tzinfo is None:
            raise argparse.ArgumentTypeError("include Z or a UTC offset with the time")
        value = (stamp - _EPOCH) // _MILLISECOND
    if not 0 <= value <= _END:
        raise argparse.ArgumentTypeError("expected a time from 1970-01-01 to 2100-01-01 UTC")
    return value


def _mintick(text: str) -> float:
    if not re.fullmatch(r"[+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
        raise argparse.ArgumentTypeError("expected a positive price step")
    return float(text)


def _holiday(value: object) -> int:
    if not isinstance(value, int) or not 10_000_000 <= value <= 99_999_999:
        raise ValueError("expected dates as YYYYMMDD numbers")
    date.fromisoformat(str(value))
    return value


def _holidays(text: str) -> list[int]:
    if not re.fullmatch(r"[0-9]{8}(?:,[0-9]{8})*", text):
        raise argparse.ArgumentTypeError("expected YYYYMMDD dates separated by commas")
    try:
        return [_holiday(int(day)) for day in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("expected valid YYYYMMDD dates") from None


def _scaled_step(value: Mapping[str, object]) -> float | None:
    """The price step of a record that gives it as a scale, such as 25 / 100 for 0.25."""
    scale, move = value.get("pricescale"), value.get("minmove")
    if scale is None or move is None:
        return None
    for part in (scale, move):
        if isinstance(part, bool) or not isinstance(part, int | float) or not 0 < part < 1e300:
            raise ValueError("pricescale and minmove must be positive numbers")
    assert isinstance(scale, int | float) and isinstance(move, int | float)
    return move / scale


def _market(value: Mapping[str, object]) -> Facts:
    zone = value.get("timezone")
    session = value.get("session")
    tick = value.get("mintick")
    days = value.get("session_holidays")
    if zone is not None and (not isinstance(zone, str) or not is_timezone(zone.strip())):
        raise ValueError("--timezone must name a known time zone")
    if session is not None and (not isinstance(session, str) or not read_session(session)):
        if isinstance(session, str) and "U" in session:
            raise ValueError(
                "--session: write a comma in place of the U, and an F behind an opening on the "
                "evening before: 1900F-0745,0830-1320:23456 for 1900-0745U0830-1320:23456"
            )
        raise ValueError("--session must give valid trading hours")
    if tick is not None and (
        isinstance(tick, bool)
        or not isinstance(tick, int | float)
        or not 0 < tick <= sys.float_info.max
    ):
        raise ValueError("--mintick must be a positive finite number")
    scaled = _scaled_step(value)
    if tick is None:
        tick = scaled
    elif scaled is not None and not isclose(tick, scaled):
        raise ValueError(f"mintick is {tick:g}, but minmove / pricescale is {scaled:g}")
    if value.get("variable_tick_size") is not None:
        tick = None  # The step changes with the price, so one step alone would accuse right prices.
    if days is not None:
        if not isinstance(days, list):
            raise ValueError("session_holidays must be a list of YYYYMMDD dates")
        days = [_holiday(day) for day in days]
    corrections = value.get("session_corrections")
    changes: list[tuple[int, str]] = []
    if corrections is not None:
        if not isinstance(corrections, list):
            raise ValueError("session_corrections must be a list of dates and hours")
        for pair in corrections:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("each session correction needs a date and hours")
            day, replacement = pair
            if not isinstance(replacement, str) or not read_session(replacement):
                raise ValueError("each session correction needs valid hours")
            changes.append((_holiday(day), replacement))
    return {
        "timezone": zone, "session": session, "mintick": tick, "session_holidays": days,
        "session_corrections": changes,
    }


def _beside(whole: Mapping[str, object]) -> Iterator[str]:
    """What a market profile holds beside the facts, but for its name."""
    for name, part in whole.items():
        if name == "profile" and isinstance(part, Mapping):
            yield from (f"profile.{key}" for key in part if key not in ("form", "name"))
        elif name != "syminfo":
            yield name


def _facts(args: argparse.Namespace) -> tuple[Facts, list[str], bool]:
    """Market facts, the names that a check has no use for, and whether the step changes."""
    fields = {
        "timezone": args.timezone, "session": args.session, "mintick": args.mintick,
        "session_holidays": args.holidays,
    }
    if args.facts is None:
        return _market(fields), [], False
    if any(field is not None for field in fields.values()):
        raise ValueError("use --facts or individual market options, not both")
    try:
        whole = json.loads(args.facts.read_bytes())
        value = whole.get("syminfo", whole) if isinstance(whole, dict) else None
        if not isinstance(value, dict):
            raise ValueError("expected an object with market facts")
        passed_over = sorted(value.keys() - Facts.__annotations__.keys() - _OTHER_FACTS)
        if value is not whole:
            passed_over += sorted(_beside(whole))
        return _market(value), passed_over, value.get("variable_tick_size") is not None
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"--facts {args.facts}: {exc}") from None


def _answers(args: argparse.Namespace) -> dict[str, object]:
    told: dict[str, object] = {}
    if args.clock is not None:
        try:
            FileClock(args.clock)
        except ValueError:
            raise ValueError("--clock must name a known clock") from None
        told["clock"] = args.clock
    if args.closing is not None:
        try:
            length = closing_length(args.closing)
        except ValueError:
            raise ValueError("--closing must give a valid bar size") from None
        if length is None:
            raise ValueError(f"--closing {args.closing}: this option is for bars that are shorter "
                             f"than a day. {_DAYS_AT_THEIR_END}")
        told["closing"] = args.closing
    if args.day_first is not None:
        told["day_first"] = args.day_first
    if args.day_stamp is not None:
        told["dayStamp"] = args.day_stamp
    if args.decimal is not None:
        told["decimal"] = {"comma": ",", "point": "."}.get(args.decimal, args.decimal)
    columns: dict[str, str | int] = {}
    for assignment in args.column:
        role, _, name = assignment.partition("=")
        if role not in ("date", "time", *PRICES, "volume") or not name.strip():
            raise ValueError("--column expects a role and a column name or number, joined by =")
        if role in columns:
            raise ValueError(f"--column specifies {role} more than once")
        if name.lstrip("+-").isdecimal():
            if not re.fullmatch(r"[1-9][0-9]*", name):
                raise ValueError("--column numbers start at 1")
            columns[role] = int(name) - 1
        else:
            columns[role] = name
    if columns:
        told["columns"] = columns
    return told


def _answer_line(values: Values) -> str:
    match values["ask"]:
        case "clock":
            return ("Say it with --clock, for example --clock UTC or --clock America/New_York. "
                    "MetaTrader's times are often --clock America/New_York+7.")
        case "day_first":
            return "Say it with --day-first or --month-first."
        case "day_stamp":
            return "Say it with --day-stamp beginning, --day-stamp end or --day-stamp unknown."
        case "decimal":
            return "Say it with --decimal comma or --decimal point."
        case "column":
            role, choices = values["role"], values["columns"]
            if isinstance(choices, list):
                options = " or ".join(f"--column {role}={number}" for number in choices)
                return f"Say it with {options}."
    return (
        "Give the column numbers starting at 1, for example --column time=1 --column open=2 "
        "--column high=3 --column low=4 --column close=5 --column volume=6. "
        "If date and time stand in two columns, name both, as date and as time."
    )


def _time_heading(reader: _Reader) -> str:
    layout, column = reader.layout, reader.column
    if layout is None or column is None:
        return ""
    title = cell(layout.names or [], column.index if column.other is None else column.other)
    return title.strip(SPACE)


def _length_of_ends(sample: bytes | str, told: Mapping[str, object], end: str) -> str:
    """Ask how long the bars are, and say what the distances between their ends show."""
    said = f"The column {end} gives the end of each bar."
    own, clear = _distance(sample, {**told, "closing": "1"})
    if own is None or not clear:
        return f"{said} Say how long a bar is, for example --closing 60 for bars of 60 minutes."
    if own.ms >= DAY:
        return (f"{said} These bars look like days: say which market it is, with --timezone and "
                "--session, so that each gets its date.")
    return (f"{said} Say how long a bar is. Here the ends are {size_words(own.name)} apart: "
            f"--closing {own.name}.")


def _hints(
    report: Report, args: argparse.Namespace, reader: _Reader,
    sample: bytes | str, told: Mapping[str, object],
) -> Iterator[str]:
    """Name the option, or the way to write the file, that answers a finding."""
    for finding in report["findings"]:
        match finding["kind"]:
            case "question":
                yield _answer_line(finding["values"])
            case "columns" if is_end(end := _time_heading(reader)):
                yield _length_of_ends(sample, told, end)
            case "columns":
                yield _answer_line({"ask": "columns"})
            case "bar_size_unclear" if args.bar is None:
                yield ("If you know how long a bar is, name it with --bar, "
                       "for example --bar 240 for four hours.")
            case "closing_times" if args.closing is None and report["data"]["bar"]:
                yield ("If these are the times at which the bars end, read the file with "
                       f"--closing {report['data']['bar']}.")
            case "decimal_point":
                yield "If a point stands between thousands here, say --decimal comma."
            case "number" if args.decimal is not None:
                yield ("If these numbers have the other decimal sign, leave out "
                       f"--decimal {args.decimal}: the file may answer by itself.")
            case "time_form" | "time_mixed" if args.day_first is not None:
                option = "--day-first" if args.day_first else "--month-first"
                yield ("If day and month stand the other way round here, leave out "
                       f"{option}: the file may answer by itself.")
            case "time_form":
                yield ("Times can be written like 2025-03-03 09:30, 03/13/2025 09:30:00 or "
                       "20250303 093000, or as seconds or milliseconds since 1970.")
            case "not_text":
                yield 'Save the file as UTF-8. In Excel that is the file type "CSV UTF-8".'


class _Silent:
    """An observer for a look at the columns alone."""

    def row(self, bar: Row, /) -> None: ...
    def fault(self, fault: Fault, /) -> None: ...
    def read(self, bar: Row, /) -> None: ...


def _distance(sample: bytes | str, *answers: Mapping[str, object]) -> tuple[Size | None, bool]:
    """The usual distance of the first hundred bars, and whether it makes up two thirds of them."""
    times: list[int] = []
    for told in answers:
        if not times:
            read_into(_Silent(), sample, told=told,
                      hear=lambda bar, _: times.append(bar["time"]))
    ms, counts = usual(times[:101])
    return (_duration(ms) if ms else None,
            counts[ms] >= 3 and 3 * counts[ms] >= 2 * counts.total())


def _against_distances(
    sample: bytes | str, told: Mapping[str, object], args: argparse.Namespace
) -> Iterator[str]:
    """Hold a named length against the distances of the first hundred bars.

    Where one distance makes up two thirds of them, a longer bar is refused, and so is a shorter
    one behind --closing. Elsewhere the hours may cut the first or the last bar of a day short,
    so the answer is believed and named.
    """
    others = {name: answer for name, answer in told.items() if name != "closing"}
    own, clear = _distance(sample, others, told)  # Closing times alone need that answer.
    if own is None:
        return
    apart, named = size_words(own.name), size_named(args.bar)
    if args.closing is not None and own.ms >= DAY and (named is None or named.ms >= DAY) and clear:
        raise ValueError(f"--closing {args.closing}: the bars in this file begin {apart} apart. "
                         f"{_DAYS_AT_THEIR_END}. If each bar is only "
                         f"{size_words(args.closing)} long, say --bar {args.closing} as well")
    for option, name in (("--bar", args.bar), ("--closing", args.closing)):
        size = size_named(name)
        if size is None or size.ms <= own.ms:
            if size and clear and size.ms < own.ms and option == "--closing" and named is None:
                raise ValueError(
                    f"--closing {name}: the bars in this file end {apart} apart. "
                    f"Say --closing {own.name}, or --bar {name} as well if each bar is only "
                    f"{size_words(size.name)} long"
                )
            continue
        if clear:
            raise ValueError(f"{option} {name}: the bars in this file begin {apart} apart, "
                             "so they can't be that long")
        yield (f"Most bars in this file begin {apart} apart, which is less than {option} {name}. "
               "That is right if the trading hours cut the first or the last bar of a day short.")


def _openings_already(length: str, reader: _Reader) -> str:
    said = (f"--closing {length} wasn't used: the column {_time_heading(reader)} gives the "
            "beginning of each bar.")
    headings = reader.layout.names or [] if reader.layout else []
    ends = [(number, name.strip(SPACE)) for number, name in enumerate(headings, 1) if is_end(name)]
    if len(ends) != 1:
        return said
    number, name = ends[0]
    choice = name if re.fullmatch(r"\w+", name) else number
    return f"{said} For the column with the ends say --column time={choice} as well."


def _not_followed(
    args: argparse.Namespace, reader: _Reader, bar: str | None
) -> Iterator[str]:
    """Name each answer that wasn't used, because the file says it by itself."""
    column, mark = reader.column, reader.mark
    if column is None:
        return
    if (
        args.clock is not None and not column.clockless and mark is None
        and not reader.result.dated and not (column.offset == 0 and args.clock == "UTC")
    ):
        yield (f"--clock {args.clock} wasn't used: the times in this file carry their own zone, "
               "or count from 1970 in UTC.")
    if args.closing is not None and reader.closing is None:
        yield _openings_already(args.closing, reader)
    answer = args.day_stamp
    if answer in (None, "unknown") or reader.day_answer is not None:
        return
    said = f"--day-stamp {answer} wasn't"
    if bar != "D" or not (reader.midnight or (mark and mark.name != "close")):
        yield f"{said} used: it is for bars of one day that stand at a midnight."
        return
    ends = mark is not None and mark.name == "day_end"
    title = reader.layout.names[column.index] if reader.layout and reader.layout.names else ""
    if mark and mark.newest is not None:
        yield f"{said} used: the newest bar in this file doesn't stand at a midnight."
    elif ends == (answer == "end"):
        return
    elif is_beginning(title):
        yield f"{said} followed: the column is called {title.strip(SPACE)}."
    else:
        yield (f"{said} followed: by the weekdays or the other columns of this file each "
               f"midnight {'ends' if ends else 'begins'} its day.")


def _outside_the_period(report: Report, start: int | None, end: int | None) -> bool:
    first, last = report["data"]["first"], report["data"]["last"]
    if not first or not last:
        return False
    return (start is not None and _timestamp(first) < start) or (
        end is not None and _timestamp(last) >= end
    )


def _first_look(
    sample: bytes | str, facts: Facts, told: Mapping[str, object], bar: str | None,
) -> _Reader:
    """Find the columns in the beginning of a file, and refuse a choice that isn't there."""
    reader = _Reader(_Silent(), facts, told, 0, None, bar)
    reader.run(sample)
    layout, wanted = reader.layout, told.get("columns")
    if layout is not None and isinstance(wanted, Mapping):
        found = chosen(told, layout.names, layout.width)
        for role, choice in wanted.items():
            same = [str(number) for number, name in enumerate(layout.names or [], 1)
                    if isinstance(choice, str) and name.strip(SPACE) == choice.strip(SPACE)]
            if len(same) > 1:
                raise ValueError(f"--column {role}={choice}: columns {' and '.join(same)} have "
                                 "this name; say the number")
            if role in found:
                continue
            shown = choice + 1 if isinstance(choice, int) else choice
            columns = f"it has {layout.width} columns without names"
            if layout.names:
                columns = "its columns are " + ", ".join(
                    f"{number} {name.strip(SPACE)}" for number, name in enumerate(layout.names, 1)
                )
            raise ValueError(f"--column {role}={shown}: the file has no such column; {columns}")
    return reader


def _columns_line(layout: Layout, column: TimeColumn) -> str | None:
    """Show which columns were read unless their names already say so."""
    places = {"time": column.index}
    if column.other is not None:
        places = {"date": column.index, "time": column.other}
    places.update(layout.prices)
    if layout.volume >= 0:
        places["volume"] = layout.volume
    if not layout.names:
        words = ", ".join(f"{role} = {place + 1}" for role, place in places.items())
        return f"The columns have no names. They were read like this: {words}."
    titles = {role: layout.names[place].strip(SPACE) for role, place in places.items()}
    dates = {"date", "time", "timestamp", "datetime"}
    if all(plain(title) in (dates if role in dates else {role}) for role, title in titles.items()):
        return None
    words = ", ".join(f"{role} = {title}" for role, title in titles.items())
    return f"The columns were read like this: {words}."


def _started() -> str:
    """This command as it was started, or its name alone where a shell finds it by that."""
    name, path = "pineforge-check", sys.argv[0]
    if Path(path).stem != name:
        return name  # python -m, or a program of somebody's own

    def place(script: str) -> str:
        return os.path.normcase(os.path.realpath(script)).removesuffix(".exe")

    found = which(name)
    if found and place(found) == place(path):
        return name
    if os.name == "nt":  # its starter names the whole path, however it was typed
        with suppress(ValueError):  # another drive
            path = min(path, os.path.join(".", os.path.relpath(path)), key=len)
    return path


def _day_question(argv: Sequence[str], reader: _Reader) -> str:
    """What stands on top when a file of days leaves open which end of the day its times mark."""
    write = list2cmdline if os.name == "nt" else shlex.join
    end = argv.index("--") if "--" in argv else len(argv)  # behind it only the file's name counts
    said = [write([_started(), *argv[:end], "--day-stamp", answer, *argv[end:]])
            for answer in ("beginning", "end")]
    question = "Does the time on each daily bar mark the beginning or the end of that day?"
    if reader.midnight or reader.mark:
        question = ("Each daily bar in this file has a midnight as its time. "
                    "Does that midnight begin the day or end it?")
    return (f"{question} The file doesn't say. If you know, use one of these commands:\n"
            f"  {said[0]}\n  {said[1]}\nWithout an answer, the check finds this:")


def _say(text: str) -> None:
    """Print a column's name in another form where the console can't write it."""
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "backslashreplace").decode(encoding))


@contextmanager
def _source(path: str) -> Iterator[BinaryIO | TextIO]:
    if path == "-":
        yield getattr(sys.stdin, "buffer", sys.stdin)
    else:
        with Path(path).open("rb") as stream:
            yield stream


def _pieces(stream: BinaryIO | TextIO) -> Iterator[bytes | str]:
    while piece := stream.read(65_536):
        yield piece


def build_parser() -> argparse.ArgumentParser:
    """Describe the file, the market and the answers the reader can use."""
    parser = argparse.ArgumentParser(
        prog="pineforge-check", allow_abbrev=False,
        description="Check a price file without changing it.",
        epilog="Exit status: 0 for clean or look, 1 for stop or wrong, 2 for a command error.",
    )
    parser.add_argument("file", help="price file, or - for standard input")
    parser.add_argument("--json", action="store_true", help="print the price-check/1 JSON report")
    market = parser.add_argument_group("market facts")
    market.add_argument("--facts", type=Path, help="read the market facts from a JSON file "
                                                   "instead, such as a backtest's market.json")
    market.add_argument("--timezone", help="time zone of the market")
    market.add_argument("--session", help="trading hours and weekdays (1 is Sunday), such as "
                                          "0930-1600:23456, or 24x7")
    market.add_argument("--mintick", type=_mintick, help="smallest price step")
    market.add_argument("--holidays", type=_holidays, help="YYYYMMDD dates separated by commas")
    reader = parser.add_argument_group("how to read the file")
    reader.add_argument("--bar", help="bar size in minutes, or with S, D, W or M for other units")
    reader.add_argument("--clock", help="clock for times without a zone")
    order = reader.add_mutually_exclusive_group()
    order.add_argument("--day-first", action="store_true", default=None, help="day before month")
    order.add_argument("--month-first", action="store_false", dest="day_first",
                       help="month before day")
    reader.add_argument("--day-stamp", choices=("beginning", "end", "unknown"),
                        help="use beginning for the day starting at midnight, end for the previous "
                             "calendar day, or unknown if unsure")
    reader.add_argument("--decimal", choices=("comma", "point", ",", "."), metavar="SIGN",
                        help="comma or point, the sign before the decimals")
    reader.add_argument("--column", action="append", default=[], metavar="ROLE=COLUMN",
                        help="match date, time, open, high, low, close or volume to a name or "
                             "number (from 1); repeat for more columns")
    reader.add_argument("--closing", help="bar size when times mark the end of each bar")
    source = parser.add_argument_group("what is known about the download")
    source.add_argument("--gaps", choices=("no-trade",), help="only bars without trades are absent")
    source.add_argument("--prices", choices=("proven",), help="every price has been verified")
    limit = "as Unix milliseconds or an ISO time with Z or a UTC offset"
    source.add_argument("--asked-from", type=_timestamp, help=f"requested start {limit}")
    source.add_argument("--asked-to", type=_timestamp, help=f"requested end (exclusive) {limit}")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Write the report, or the help when asked, to standard output and return the exit status."""
    try:
        return _check(argv)
    except KeyboardInterrupt:
        print("stopped.", file=sys.stderr)
        # Python ends itself by the same signal, so that a loop in a shell stops with it.
        # One line has said it: only the list of calls is left out.
        others = sys.excepthook
        sys.excepthook = lambda kind, value, calls: (
            None if issubclass(kind, KeyboardInterrupt) else others(kind, value, calls)
        )
        raise


def _check(argv: list[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    start, end = args.asked_from, args.asked_to
    if start is not None and end is not None and start >= end:
        parser.error("--asked-from must be earlier than --asked-to")
    if args.bar is not None and size_named(args.bar) is None:
        parser.error("--bar must give a valid bar size")
    try:
        facts, passed_over, steps_change = _facts(args)
        told = _answers(args)
        with _source(args.file) as stream:
            pieces = _pieces(stream)
            sample = next(pieces, b"")
            reader = _first_look(sample, facts, told, args.bar)
            # A program that asks for the report gets the question. A person gets the rest, too.
            unsaid = not args.json and reader.result.question == "day_stamp"
            if unsaid:
                told["dayStamp"] = "unknown"
            if reader.closing is None:
                told.pop("closing", None)
            named = args.bar or "closing" in told
            lengths = list(_against_distances(sample, told, args)) if named else []
            report = check_file(
                chain((sample,), pieces), facts=facts, told=told, bar=args.bar,
                gaps="no_trade" if args.gaps else None, prices=args.prices,
                asked={"from": start, "to": end} if start is not None or end is not None else None,
            )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if passed_over:
        print(f"pineforge-check: passed over in {args.facts}: {', '.join(passed_over)}",
              file=sys.stderr)
    for item in report["not_checked"]:
        if steps_change and item["kinds"] == ["off_step"]:
            item["text"] = ("Whether the prices lie on the market's price steps: here the step "
                            "changes with the price (variable_tick_size).")
    asked = any(finding["kind"] == "question" for finding in report["findings"])
    passed_by = [] if asked else [
        *lengths, *_not_followed(args, reader, report["data"]["bar"])
    ]
    if _outside_the_period(report, start, end):
        passed_by.append("The file has bars outside the period that you named with --asked-from "
                         "and --asked-to.")
    if reader.day_answer == "beginning" and args.day_stamp is None:
        passed_by.append("Each time was read as the beginning of its day, as pineforge-fetch "
                         "writes it. If this file comes from elsewhere and its times mark the end "
                         "of the day, add --day-stamp end.")
    if args.json:
        print(json.dumps(report))
        for line in passed_by:
            print("pineforge-check: " + line, file=sys.stderr)
    else:
        if unsaid:
            _say(_day_question(sys.argv[1:] if argv is None else argv, reader))
        print(report_text(report, told=told))
        for hint in _hints(report, args, reader, sample, told):
            _say(hint)
        for line in passed_by:
            _say(line)
        layout, column = reader.layout, reader.column
        if layout and column and not asked and (columns := _columns_line(layout, column)):
            _say(columns)
    return int(report["verdict"] in ("stop", "wrong"))


if __name__ == "__main__":
    raise SystemExit(main())

"""What goes into a price check and how to read its report."""

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Literal, NotRequired, TypedDict

from .numbers import js_string

Grade = Literal["stop", "wrong", "look", "note"]
Verdict = Literal["stop", "wrong", "look", "clean"]
GRADES: tuple[Grade, ...] = ("stop", "wrong", "look", "note")

FaultKind = Literal[
    "not_text", "packed", "separator", "columns", "question", "empty", "quote", "line_too_long",
    "number", "time_form", "time_mixed", "time_rounded", "time_day_number", "time_zone_letters",
    "time_skipped", "time_range", "dates_only", "days_moved", "day_unclear", "last_bar",
    "closings_moved",
    "lines_skipped", "decimal_point",
]
Kind = Literal[
    FaultKind, "doubles", "times_back", "impossible_bar", "volume_negative", "cut_short",
    "bar_size_unclear", "bar_size_changes", "missing_bars", "empty_days", "long_gaps",
    "outside_hours", "odd_hour", "closing_times", "other_time_zone", "no_summer_time",
    "zero_price", "jumps", "splits", "volume_unit", "still", "off_step", "no_volume", "zero_volume",
]
Column = Literal["timestamp", "time", "date", "open", "high", "low", "close", "volume"]
Need = Literal["timezone", "session", "mintick", "bar", "readable_file"]
Values = dict[str, float | str | list[str]]


class KindInfo(TypedDict):
    """Default grade and the values used to describe a finding.

    A `columns` about a row that ends too early has `fields` and `headings` in their place.
    """

    grade: Grade
    values: tuple[str, ...]


def _kind(grade: Grade, *values: str) -> KindInfo:
    return {"grade": grade, "values": values}


KINDS: dict[Kind, KindInfo] = {
    "not_text": _kind("stop"),
    "packed": _kind("stop"),
    "separator": _kind("stop"),
    "columns": _kind("stop", "columns"),
    "question": _kind("stop", "ask", "role", "columns"),
    "empty": _kind("stop"),
    "quote": _kind("stop"),
    "line_too_long": _kind("stop"),
    "number": _kind("stop"),
    "time_form": _kind("stop"),
    "time_mixed": _kind("stop"),
    "time_rounded": _kind("stop"),
    "time_day_number": _kind("stop"),
    "time_zone_letters": _kind("stop"),
    "time_skipped": _kind("stop"),
    "time_range": _kind("stop"),
    "doubles": _kind("stop", "same", "different"),
    "times_back": _kind("stop"),
    "impossible_bar": _kind("stop"),
    "volume_negative": _kind("stop"),
    "dates_only": _kind("note", "opens"),
    "days_moved": _kind("note", "stand"),
    "day_unclear": _kind("look"),
    "last_bar": _kind("look"),
    "closings_moved": _kind("note", "bar"),
    "lines_skipped": _kind("note"),
    "decimal_point": _kind("note"),
    "cut_short": _kind("wrong", "bars", "side"),
    "bar_size_unclear": _kind("look"),
    "bar_size_changes": _kind("wrong", "before", "after"),
    "missing_bars": _kind("look", "longest"),
    "empty_days": _kind("look"),
    "long_gaps": _kind("note", "longest"),
    "outside_hours": _kind("look"),
    "odd_hour": _kind("look"),
    "closing_times": _kind(
        "wrong", "inside_now", "inside_moved", "openings_now", "openings_moved", "either_way",
    ),
    "other_time_zone": _kind(
        "wrong", "move_minutes", "move_minutes_summer", "inside_now", "inside_moved",
        "openings_now", "openings_moved", "either_way",
    ),
    "no_summer_time": _kind("wrong", "openings_now", "openings_moved"),
    "zero_price": _kind("wrong"),
    "jumps": _kind("look", "times"),
    "splits": _kind("look", "decimals"),
    "volume_unit": _kind("look", "times", "larger"),
    "still": _kind("look", "longest"),
    "off_step": _kind("wrong"),
    "no_volume": _kind("note"),
    "zero_volume": _kind("note"),
}
ORDER = tuple(KINDS)
NOTES: tuple[FaultKind, ...] = (
    "dates_only", "days_moved", "day_unclear", "last_bar", "closings_moved", "lines_skipped",
    "decimal_point",
)


def reason_of(
    kind: Kind, gaps: str | None = None, prices: str | None = None
) -> Literal["no_trade", "proven"] | None:
    """Return the assurance that turns this finding into a note, if any."""
    if kind in ("missing_bars", "empty_days") and gaps == "no_trade":
        return "no_trade"
    if kind == "jumps" and prices == "proven":
        return "proven"
    return None


class Row(TypedDict):
    """A bar with its UTC opening in milliseconds and optional source line."""

    line: int | None
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float | None


class Fault(TypedDict):
    """A problem or a note supplied by the reader of the file."""

    kind: FaultKind
    line: int | None
    column: Column | None
    values: NotRequired[Values]
    engine: NotRequired[str | None]


class Facts(TypedDict, total=False):
    """Known market details, with non-trading dates written as YYYYMMDD."""

    timezone: str | None
    session: str | None
    mintick: float | None
    session_holidays: Sequence[int] | None
    session_corrections: Sequence[tuple[int, str]] | None


Place = TypedDict(
    "Place",
    {
        "line": int | None,
        "from": str | None,
        "to": str | None,
        "count": int,
        "column": NotRequired[Column],
        "percent": NotRequired[float],
        "ratio": NotRequired[str],
        "no_rule": NotRequired[Literal[True]],
        "measured": NotRequired[int],
    },
)


class Finding(TypedDict):
    """One kind of problem, with a count and a sample of its places."""

    kind: Kind
    no_rule: NotRequired[Literal[True]]
    grade: Grade
    count: int
    of: int | None
    places: list[Place]
    more_places: int
    values: Values
    text: str
    engine: NotRequired[str]


class NotChecked(TypedDict):
    """Which checks were not possible and what would make them possible."""

    kinds: list[Kind]
    needs: list[Need]
    text: str


class Data(TypedDict):
    """Extent of the readable bars."""

    rows: int
    bar: str | None
    first: str | None
    last: str | None
    volume: bool


class ReportFacts(TypedDict):
    """Given facts, with a count in place of the list of holidays."""

    timezone: str | None
    session: str | None
    mintick: float | None
    session_holidays: int | None


class Report(TypedDict):
    """A price check ready for JSON or for report_text."""

    report: Literal["price-check/1"]
    verdict: Verdict
    summary: str
    data: Data
    facts: ReportFacts
    findings: list[Finding]
    not_checked: list[NotChecked]


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_UNITS = {"S": "second", "": "minute", "D": "day", "W": "week", "M": "month"}


def iso_of(ms: float) -> str:
    """Write a UTC instant, omitting a zero millisecond part."""
    at = _EPOCH + timedelta(milliseconds=int(ms))
    precision = "milliseconds" if at.microsecond else "seconds"
    return at.isoformat(timespec=precision).removesuffix("+00:00") + "Z"


def _date_words(at: datetime) -> str:
    return f"{at.day} {_MONTHS[at.month - 1]} {at.year}"


def words_of(iso: str) -> str:
    """Write an opening in English, independently of the local calendar settings."""
    at = datetime.fromisoformat(iso)
    clock = iso[11:19] if at.second else iso[11:16]
    return f"{_date_words(at)} {clock}"


def _say(count: float, one: str, many: str) -> str:
    return one if count == 1 else many


def _many(count: float) -> str:
    text = js_string(count)
    return f"{int(text):,}" if text.isdigit() else text


def _size_words(size: str) -> str:
    name = size.strip()
    letter = name[-1] if name[-1].isalpha() else ""
    count = int(name.removesuffix(letter) or "1")
    if letter == "S" and count % 60 == 0:
        count, letter = count // 60, ""
    if letter == "D" and count % 7 == 0:
        count, letter = count // 7, "W"
    unit = _UNITS[letter]
    return f"{_many(count)} {unit}" + _say(count, "", "s")


def _number(values: Values, key: str) -> float:
    value = values.get(key)
    if value is None or isinstance(value, list):
        return float("nan")
    return float(value)


def _columns(values: Values) -> list[str]:
    columns = values.get("columns", [])
    return columns if isinstance(columns, list) else [str(columns)]


def _question(values: Values) -> str:
    match values.get("ask"):
        case "clock":
            return (
                "The times don't say which clock they follow: the market's own, UTC or another "
                "one (clock)."
            )
        case "day_stamp":
            return (
                "Does the time on each daily bar mark the beginning or the end of that day "
                "(day_stamp)?"
            )
        case "day_first":
            return "The dates don't show whether the day or the month comes first (day_first)."
        case "decimal":
            return "The comma in the numbers can mean thousands or decimals (decimal)."
        case "column":
            role = values["role"]
            choices = ", ".join(f"number {column}" for column in _columns(values))
            return f"More than one column could be the {role}: {choices} (columns)."
        case _:
            return (
                "The columns have no names that are known, and their order alone doesn't tell "
                "what they hold (columns)."
            )


def _duplicates(count: int, values: Values) -> str:
    same = _number(values, "same")
    if count == 1:
        which = _say(same, "the same bar once more", "another bar at the same time")
        return f"1 bar has a time that was there before: it is {which}."
    different = _number(values, "different")
    repeated = _say(same, "is", "are")
    others = _say(different, "is another bar", "are other bars")
    return (
        f"{_many(count)} bars have a time that was there before: {_many(same)} of them "
        f"{repeated} the same bar once more, {_many(different)} {others} at the same time."
    )


def _shortfall(values: Values) -> str:
    bars = _number(values, "bars")
    missing = _many(bars) + _say(bars, " bar", " bars")
    if values["side"] == "both":
        return (f"The file is short by {missing} at the beginning and end of the time "
                "that was asked for.")
    if values["side"] == "beginning":
        return f"The file begins {missing} after the time that was asked for."
    return f"The file ends {missing} before the time that was asked for."


def _volume_change(count: int, values: Values) -> str:
    times = _many(_number(values, "times"))
    direction = "less than" if values["larger"] == "before" else "as much as"
    if count > 1:
        return (
            f"On {_many(count)} days the volume begins to count something else, "
            f"the first time about {times} times {direction} before: the file seems to be "
            "put together from several that count it in different units."
        )
    return (
        f"From one day on the volume counts about {times} times {direction} before and stays "
        "there: the file seems to be put together from two that count it in different units."
    )


def sentence_of(kind: Kind, count: int, of: int | None, values: Values) -> str:
    """Describe a finding using only the quantities retained in the report."""
    number = _many(count)
    total = _many(of or 0)

    def say(one: str, many: str) -> str:
        return _say(count, one, many)

    match kind:
        case "not_text":
            return "This file isn't readable text (UTF-8)."
        case "packed":
            return "This is a packed file or a workbook, not text. Unpack it, or save it as CSV."
        case "separator":
            return (
                "The columns can't be told apart: a comma, a semicolon, a tab or a vertical "
                "bar has to stand between them."
            )
        case "columns" if "fields" in values:
            return (
                f"A row has {values['fields']} fields, the heading {values['headings']}: "
                "a field or a separator may be missing."
            )
        case "columns":
            columns = _columns(values)
            lacks = _say(len(columns), "is no column", "are no columns")
            return f"There {lacks} named " + ", ".join(columns) + "."
        case "question":
            return _question(values)
        case "empty":
            return "There is no bar in this file."
        case "quote":
            return "A quotation mark is opened and never closed."
        case "line_too_long":
            return "A line is far longer than any line of prices."
        case "number":
            return say(
                "1 cell that should hold a number doesn't.",
                f"{number} cells that should hold a number don't.",
            )
        case "time_form":
            return say("1 time can't be read.", f"{number} times can't be read.")
        case "time_mixed":
            subject = say("time is", "times are")
            return f"{number} {subject} written in another form than the first one."
        case "time_rounded":
            subject = say("time was", "times were")
            lost = say("one is", "ones are")
            return (
                f"{number} {subject} rounded by a spreadsheet, so the real {lost} lost. "
                "Take the file as it was downloaded."
            )
        case "time_day_number":
            subject = say(
                "time is a spreadsheet's day number", "times are a spreadsheet's day numbers"
            )
            what = say("it", "them")
            return f"{number} {subject}, like 45292.5. Write {what} as a date and a time."
        case "time_zone_letters":
            subject = say("time names its", "times name their")
            return (
                f"{number} {subject} zone by letters that mean more than one zone. "
                "Write UTC, or an offset from it."
            )
        case "time_skipped":
            subject = say("time doesn't", "times don't")
            return (
                f"{number} {subject} exist on the clock that was given, because it skips "
                "an hour there: the file most likely follows another clock."
            )
        case "time_range":
            subject = say("time lies", "times lie")
            return f"{number} {subject} before 1970 or behind 2099."
        case "doubles":
            return _duplicates(count, values)
        case "times_back":
            return say(
                "1 bar stands behind a bar that is later than it is.",
                f"{number} bars stand behind a bar that is later than they are.",
            )
        case "impossible_bar":
            return say(
                "1 bar can't be: its high or low doesn't hold its open and close.",
                f"{number} bars can't be: their high or low doesn't hold their open and close.",
            )
        case "volume_negative":
            subject = say("bar has", "bars have")
            return f"{number} {subject} a volume below zero."
        case "dates_only":
            opens = (
                "opens when the trading hours open that day"
                if values.get("opens") == "session"
                else "is taken to open at midnight UTC"
            )
            return f"The file has dates without a time; each bar {opens}."
        case "days_moved":
            if values.get("stand") == "day_end":
                return (
                    "The days in the file stand at their end. "
                    "Each bar was moved to the opening of its day."
                )
            if values.get("stand") == "day_before":
                return (
                    "The days in the file stand on the day before the one they describe. "
                    "Each bar was moved to the opening of its day."
                )
            if values.get("stand") == "close":
                return (
                    "The days in the file stand at the hour at which the market closes; "
                    "each bar was moved to the opening of its day."
                )
            if values.get("stand") == "midnight":
                return (
                    "The days in the file stand at midnight; each bar opens when the trading "
                    "hours open that day."
                )
            return (
                "The days in the file stand at midnight UTC, and this market's day begins at "
                "another hour; each bar opens when the trading hours open on the day that it "
                "names."
            )
        case "day_unclear":
            return (
                "The file does not tell whether each day stands at its beginning or at its end. "
                "If it is the end, every bar here comes one day late."
            )
        case "last_bar":
            return (
                "The newest bar stands at another hour than the others: its day may not have "
                "been over when the file was made."
            )
        case "closings_moved":
            size = _size_words(str(values["bar"]))
            return (
                "The times were said to be those at which the bars end: each bar was moved "
                f"to its opening, {size} earlier."
            )
        case "lines_skipped":
            subject = say("line gives", "lines give")
            where = say("it", "them")
            return f"{number} {subject} no bar, because there is no price in {where}."
        case "decimal_point":
            return (
                "The numbers are read with a point before the decimals: 17.200 is 17.2. "
                "If 17200 is meant, say that the decimal sign is a comma."
            )
        case "cut_short":
            return _shortfall(values)
        case "bar_size_unclear":
            return "The distances between the bars don't tell how long a bar is."
        case "bar_size_changes":
            before = _size_words(str(values["before"]))
            after = _size_words(str(values["after"]))
            return f"The bars change their size: {before} at first, {after} later."
        case "missing_bars":
            verb = say("isn't", "aren't")
            why = (
                ", because nobody traded."
                if values.get("reason") == "no_trade"
                else ". Either nobody traded or the file has a hole."
            )
            return f"Inside the trading hours {number} of {total} bars {verb} there{why}"
        case "empty_days":
            days = say("day", "days")
            why = (
                ", because nobody traded."
                if values.get("reason") == "no_trade"
                else ": a day off or a hole."
            )
            return f"On {number} trading {days} there is no bar at all{why}"
        case "long_gaps":
            places = say("place", "places")
            longest = _many(_number(values, "longest"))
            return (
                f"In {number} {places} bars are missing between two others, {longest} in a row "
                "at most. Without the trading hours the check can't tell a hole from a closed "
                "market."
            )
        case "outside_hours":
            verb = say("opens", "open")
            return f"{number} of {total} bars {verb} outside the trading hours."
        case "odd_hour":
            return (
                "The days in the file all stand at one hour, at which this market's day neither "
                "begins nor ends: their dates may be those of another clock (clock)."
            )
        case "closing_times" | "other_time_zone":
            if kind == "closing_times":
                move = "those at which the bars end: one bar earlier"
            else:
                minutes = _number(values, "move_minutes")
                direction = "later" if minutes > 0 else "earlier"
                move = f"those of another time zone: {_many(abs(minutes))} minutes {direction}"
            moved = js_string(_number(values, "inside_moved"))
            now = js_string(_number(values, "inside_now"))
            return (
                f"The times look like {move} {moved} percent of the bars would lie inside the "
                f"hours, now {now} percent do."
            )
        case "no_summer_time":
            return (
                "The first bar of the day moves by an hour in spring and autumn: these times "
                "don't follow the market's summer time."
            )
        case "zero_price":
            verb = say("has", "have")
            return (
                f"{number} of {total} bars {verb} a price of zero. A run would take it for a "
                "real price."
            )
        case "jumps":
            subject = say("bar moves", "bars move")
            times = js_string(_number(values, "times"))
            next_bar = say("one takes", "ones take")
            text = (
                f"{number} {subject} more than {times} times as far as usual and the next "
                f"{next_bar} it back."
            )
            if values.get("reason") == "proven":
                text += " The market really did that: every price is proven."
            return text
        case "splits":
            places = say("place", "places")
            return (
                f"In {number} {places} the price changes by a whole ratio from one bar to the "
                "next and stays there, as after a split."
            )
        case "volume_unit":
            return _volume_change(count, values)
        case "still":
            stretches = say("stretch", "stretches")
            longest = _many(_number(values, "longest"))
            return (
                f"In {number} {stretches} the price doesn't move at all, {longest} bars at most."
            )
        case "off_step":
            verb = say("is", "are")
            return (
                f"{number} of {total} prices {verb} not a whole multiple of the market's "
                "smallest price step."
            )
        case "no_volume":
            if count == of:
                return "The file has no volume; a script that asks for it reads na."
            verb = say("has", "have")
            return (
                f"{number} of {total} bars {verb} no volume; a script that asks for it reads "
                "na there."
            )
        case "zero_volume":
            verb = say("has", "have")
            return f"{number} of {total} bars {verb} a volume of zero."


def _clock_dates(first: int, last: int, places: int, count: int) -> str:
    start = _date_words(_EPOCH + timedelta(milliseconds=first))
    end = _date_words(_EPOCH + timedelta(milliseconds=last))
    if start == end and places == 1:
        subject = _say(count, "the bar is", f"{_many(count)} bars are")
        return f"On {start} {subject}"
    when = f"On {start}" if start == end else f"From {start} to {end}"
    if places > 1:
        more = places - 1
        unit = _say(more, "stretch", "stretches")
        when += f" (and {_many(more)} more {unit})"
    return f"{when} they are"


def clock_sentence(
    kind: Kind, count: int, total: int, values: Values, *,
    move: int, first: int, last: int, places: int, holes: int, missing: int,
) -> str:
    """Describe a proposed clock change using the opening counts and the first affected run."""
    if "openings_now" not in values or "openings_moved" not in values:
        return sentence_of(kind, count, total, values)

    moved = _number(values, "openings_moved")
    fit = f"all {_many(total)}" if moved == total else f"{_many(moved)} of {_many(total)}"
    if kind == "closing_times" and "inside_now" in values:
        message = sentence_of(kind, count, total, values)
    elif kind == "no_summer_time":
        message = sentence_of(kind, count, total, values)
        direction = "early" if move > 0 else "late"
        message += f" {_clock_dates(first, last, places, count)} an hour {direction}"
        if moved == total:
            message += "; the rest opens with the market."
        else:
            message += f". After the change {_many(moved)} of {_many(total)} bars would fit."
    elif (
        kind == "other_time_zone"
        and "move_minutes" in values
        and "move_minutes_summer" in values
        and values["move_minutes_summer"] != values["move_minutes"]
    ):
        winter = _number(values, "move_minutes")
        summer = _number(values, "move_minutes_summer")
        if winter % 60 == 0 and summer % 60 == 0:
            winter, summer = winter / 60, summer / 60
            unit = _say(abs(winter), "hour", "hours")
        else:
            unit = _say(abs(winter), "minute", "minutes")
        direction = "later" if winter > 0 else "earlier"
        second = _many(abs(summer))
        if (summer > 0) != (winter > 0):
            second += " later" if summer > 0 else " earlier"
        message = (
            "The clock of this file goes with the market's summer time. "
            f"{_many(abs(winter))} {unit} {direction} in winter and {second} in summer, "
            f"{fit} would open when the market does."
        )
    else:
        now = _number(values, "openings_now")
        verb = _say(now, "opens", "open")
        if abs(move) == 60:
            amount = "One hour"
        elif move % 60 == 0:
            amount = f"{_many(abs(move) // 60)} hours"
        else:
            amount = _size_words(str(abs(move)))
        direction = "later" if move > 0 else "earlier"
        message = (
            f"{_many(now)} of {_many(total)} bars {verb} when the market does. "
            f"{amount} {direction} {fit} would"
        )
        if moved == total and not holes:
            message += ", and nothing would be missing"
        message += "."
    if holes and kind != "closing_times":
        message += " The gaps inside the trading hours stay as they are."
    if values.get("either_way"):
        if kind == "closing_times":
            alternative = "and the last bar of each day is from after the close"
        elif _number(values, "inside_now") < 100 and move < 0:
            alternative = "and the last bar before each break is from after the close"
        else:
            verb = _say(missing, "is", "are")
            alternative = (
                f"the bars are cut at full hours, and only {_many(missing)} {verb} missing"
            )
        message += f" Or the clock is right, {alternative}. If so, say that the clock is right."
    return message


def summary_of(
    data: Data, size: str | None, verdict: Verdict, findings: Sequence[Finding]
) -> str:
    """Describe the data and count the findings that determined the verdict."""
    grade = "note" if verdict == "clean" else verdict
    count = sum(finding["grade"] == grade for finding in findings)
    if count == 1 and any(finding["kind"] == "question" for finding in findings):
        return "The file leaves a question open. It can be read once that is answered."

    rows, first, last = data["rows"], data["first"], data["last"]
    length = "" if size is None else " of " + _size_words(size)
    if first is None or last is None:
        extent = "No bar could be read."
    elif rows == 1:
        extent = f"1 bar{length}, {words_of(first)} UTC."
    else:
        extent = f"{_many(rows)} bars{length}, from {words_of(first)} to {words_of(last)} UTC."

    things = _many(count) + _say(count, " thing", " things")
    if verdict == "stop":
        verb = _say(count, "has", "have")
        result = f"The file can't be run as it is: {things} {verb} to be repaired first."
    elif verdict == "wrong":
        verb = _say(count, "is", "are")
        result = (
            "The file can be run, but its results would most likely be false: "
            f"{things} {verb} wrong."
        )
    elif verdict == "look":
        result = f"The file can be run; {things} to look at."
    elif count:
        notes = _many(count) + _say(count, " note", " notes")
        result = f"Nothing was found that needs a look; {notes}."
    else:
        result = "Nothing was found."
    return f"{extent} {result}"


def _place_words(kind: Kind, place: Place) -> str:
    line, count = place["line"], place["count"]
    fields = [] if line is None else [f"line {line}"]
    if "column" in place:
        fields.append(place["column"])
    where = ", ".join(fields)
    first, last = place["from"], place["to"]
    if first is None or last is None:
        if count == 1:
            return where
        following = _say(count - 1, "line", f"{_many(count - 1)} lines")
        return f"{where}, and the next {following}"

    when = words_of(first)
    if last != first:
        when += " to " + words_of(last)
    unit = "day" if kind == "empty_days" else "bar"
    amount = _many(count) + " " + unit + _say(count, "", "s")
    text = (where + ": " if where else "") + f"{when} UTC, {amount}"
    if "ratio" in place:
        text += ", " + place["ratio"]
    if "percent" in place:
        text += ", " + js_string(place["percent"]) + " percent"
    return text


_MOST_LINES = 40


def _never_closes(session: str | None) -> bool:
    from .hours import WEEK_MINUTES, read_session

    parts = read_session(session) if session else None
    return bool(parts) and sum(part.to - part.from_ for part in parts or ()) >= WEEK_MINUTES


def _what_clean_means(report: Report) -> str:
    """Keep a report without findings from being read as proof that the file is right."""
    clock = never = exception = ""
    if _never_closes(report["facts"]["session"]):
        never = " This market never closes, so they can't see a clock that runs hours off."
    else:
        clock = "times that run hours off, "
    if report["not_checked"]:
        exception = ", except for what is named above as not checked"
    return (
        f"These checks look for holes, {clock}bars twice or out of order, impossible prices, "
        "splits, single prices far from their neighbours and a volume that changes its unit"
        f"{exception}.{never} They can't know whether a price is right, which market the file is "
        "from or, where nothing in the file shows it, whether a time is a bar's opening or its end."
    )


def _doubt_of_clock(clock: object, closing: object, market: str | None) -> str:
    """A wrong word about the file looks like a wrong file. Start with the likeliest one."""
    if closing is not None:  # Doubt this first: other hours would only hide bars that open early.
        return (
            "If the file is right, look first at the closing times that you named, "
            f"{_size_words(str(closing))} behind each opening: the times in the file may be "
            "openings already. Another clock, time zone or trading hours look the same."
        )
    if clock is None:
        return (
            "If the file is right, the time zone or the trading hours that you gave are wrong: "
            "those of another market look the same."
        )
    own = "" if clock == market else (
        f"Times without a zone are often on the market's own, {market}. "
    )
    return (
        f"If the file is right, look first at the clock that you named for its times, {clock}. "
        f"{own}A time zone or trading hours of another market look the same."
    )


def _doubts(report: Report, told: Mapping[str, object]) -> list[str]:
    """Say what else can lie behind a finding, or behind a report without any."""
    if report["verdict"] == "clean":
        return [_what_clean_means(report)]
    facts = report["facts"]
    doubts = []
    wrong = {finding["kind"] for finding in report["findings"] if finding["grade"] == "wrong"}
    if wrong & {"other_time_zone", "no_summer_time"}:
        doubts.append(
            _doubt_of_clock(told.get("clock"), told.get("closing"), facts["timezone"])
        )
    kinds = {finding["kind"] for finding in report["findings"]}
    if kinds & {"outside_hours", "empty_days"} and (facts["session"] or "").endswith(":12345"):
        doubts.append("In trading hours 1 is Sunday: Monday to Friday is :23456, not :12345.")
    if "off_step" in wrong:
        doubts.append(
            "Prices that were adjusted for dividends or splits lie between the steps, too. "
            "If yours are, leave out the price step (mintick)."
        )
    if report["verdict"] != "stop" and facts["timezone"] and _never_closes(facts["session"]):
        doubts.append(
            "This market never closes, so these checks can't see a clock that runs hours off."
        )
    return doubts


def report_text(report: Report, *, told: Mapping[str, object] | None = None) -> str:
    """Show up to three places per finding, keeping the report within forty lines.

    Pass on what check_file was told, and a doubt can name the clock that was given.
    """
    findings = report["findings"]
    unchecked = report["not_checked"]
    last = _doubts(report, told or {})
    room = _MOST_LINES - 1 - len(findings) - len(unchecked) - len(last)
    limit = 3
    while limit and sum(min(limit, len(item["places"])) for item in findings) > room:
        limit -= 1

    lines = [report["summary"]]
    for finding in findings:
        # A program that mends the file can be told so. Here nothing has to be said.
        text = finding["text"].removesuffix(" If so, say that the clock is right.")
        lines.append(finding["grade"] + ": " + text)
        places = finding["places"]
        shown = places[:limit]
        lines.extend("  " + _place_words(finding["kind"], place) for place in shown)
        more = len(places) - len(shown) + finding["more_places"]
        if shown and more > 0:
            lines[-1] += f", and {_many(more)} more " + _say(more, "place", "places")
    lines.extend("not checked: " + item["text"] for item in unchecked)
    return "\n".join(lines[:_MOST_LINES - len(last)] + last)

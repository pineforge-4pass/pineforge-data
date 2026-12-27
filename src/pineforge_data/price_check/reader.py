"""Stream a price file into row, fault and engine-read events."""

from __future__ import annotations

import codecs
import math
import re
import zlib
from array import array
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, NotRequired, Protocol, TypedDict, cast

from . import names, times
from ._native import implementation
from .names import PRICES, SEPARATORS, SPACE, Layout, cell, split_cells
from .times import DAY, END, Dates, DayMark, Evidence, FileClock, Openings, TimeColumn

if TYPE_CHECKING:
    from .report import Column, Facts, Fault, FaultKind, Row, Values

File = str | bytes | Iterable[str | bytes]
_MAX_LINE = 65_536
_MAX_WAITING = 100_000
_BLOCK_ROWS = 4096
_MAX_KEPT = 4096
_EXCELS_ROWS = 16
_PACKED = (
    b"PK\x03\x04", b"\x1f\x8b", b"\xd0\xcf\x11\xe0", b"7z\xbc\xaf", b"Rar!",
    b"\x28\xb5\x2f\xfd", b"\xfd7zX", b"PAR1",
)


class Observer(Protocol):
    def row(self, bar: Row, /) -> None: ...
    def fault(self, fault: Fault, /) -> None: ...
    def read(self, bar: Row, /) -> None: ...


class FileFault(TypedDict):
    code: str
    line: int
    column: str | None
    missing: NotRequired[list[str]]


@dataclass(slots=True)
class Reading:
    """File-local coordinates, independent of any offset given to the check."""

    lines: int = 0
    fault: FileFault | None = None
    question: str | None = None
    example: dict[str, object] | None = None
    dated: bool = False


def _encoding(sample: bytes) -> str:
    if sample.startswith(codecs.BOM_UTF16_LE):
        return "utf-16-le"
    if sample.startswith(codecs.BOM_UTF16_BE):
        return "utf-16-be"
    if len(sample) >= 4:
        if sample[0] and sample[2] and not (sample[1] or sample[3]):
            return "utf-16-le"
        if sample[1] and sample[3] and not (sample[0] or sample[2]):
            return "utf-16-be"
    try:
        codecs.getincrementaldecoder("utf-8")().decode(sample)
    except UnicodeDecodeError:
        for encoding in ("big5", "gb18030"):
            text = sample[:_MAX_LINE].decode(encoding, "replace")
            for line in re.split(r"\r\n?|\n", text, maxsplit=6)[:6]:
                if not line.isascii() and (found := names.best_header(line)) and found.score == 4:
                    return encoding
    return "utf-8"


def _pieces(file: File) -> Iterator[str | bytes]:
    for piece in (file,) if isinstance(file, str | bytes) else file:
        if not isinstance(piece, str | bytes):
            raise TypeError("A price file must contain text or bytes")
        for start in range(0, len(piece), 4096):
            yield piece[start:start + 4096]


class _Source:
    """Decode a bounded sample, then continue at the same character boundary."""

    def __init__(self) -> None:
        self.marked = False
        self.utf8 = True
        self.broken = False
        self.packed = False
        self.decoder: codecs.IncrementalDecoder | None = None

    def _decode(self, data: bytes, final: bool = False) -> str:
        decoder = self.decoder
        assert decoder is not None
        state = decoder.getstate()
        try:
            return decoder.decode(data, final)
        except UnicodeDecodeError:
            self.broken = True
            decoder.setstate(state)
            decoder.errors = "replace"
            return decoder.decode(data, final)

    def _begin(self, sample: bytes) -> str:
        self.packed = sample.startswith(_PACKED)
        if self.packed:
            return ""
        encoding = _encoding(sample)
        self.utf8 = encoding == "utf-8"
        self.marked = sample.startswith(codecs.BOM_UTF8)
        self.decoder = codecs.getincrementaldecoder(encoding)()
        return self._decode(sample).removeprefix("\ufeff")

    def _text(self, file: File) -> Iterator[str]:
        sample = bytearray()
        ends = 0
        started = False
        for piece in _pieces(file):
            if isinstance(piece, str):
                if sample:
                    yield self._begin(bytes(sample))
                    if self.packed:
                        return
                    sample.clear()
                if self.decoder is not None:
                    yield self._decode(b"", final=True)
                    self.decoder = None
                yield piece
                started = True
            elif self.decoder is not None:
                yield self._decode(piece)
            elif started:
                self.decoder = codecs.getincrementaldecoder("utf-8")()
                yield self._decode(piece)
            else:
                sample.extend(piece)
                ends += piece.count(b"\n") + piece.count(b"\r")
                if ends > 18 or len(sample) >= _MAX_LINE:
                    yield self._begin(bytes(sample))
                    if self.packed:
                        return
                    sample.clear()
                    started = True
        if sample:
            yield self._begin(bytes(sample))
        if self.decoder is not None:
            yield self._decode(b"", final=True)

    def lines(self, file: File) -> Iterator[tuple[str, str | None]]:
        beginning = True
        carry = ""
        skipping = False
        cr = False
        for piece in self._text(file):
            if self.packed:
                yield "", "packed"
                return
            if not piece:
                continue
            if beginning:
                beginning = False
                if piece.startswith("\ufeff"):
                    self.marked = True
                    piece = piece[1:]
            if cr:
                piece = "\r" + piece
            cr = piece.endswith("\r")
            if cr:
                piece = piece[:-1]
            if "\r" in piece:
                piece = piece.replace("\r\n", "\n").replace("\r", "\n")
            lines = piece.split("\n")
            lines[0] = carry + lines[0]
            carry = lines.pop()
            for line in lines:
                if not skipping:
                    yield line, self._error(line)
                skipping = False
            if not skipping and len(carry) > _MAX_LINE:
                skipping = True
                yield "", "line_too_long"
            if skipping:
                carry = ""
        if not skipping and (carry or cr):
            yield carry, self._error(carry)

    def _error(self, line: str) -> str | None:
        if self.broken and "\ufffd" in line:
            return "not_text"
        return "line_too_long" if _too_long(line) else None


def _too_long(text: str) -> bool:
    if len(text) <= _MAX_LINE // 2:
        return False
    return len(text) > _MAX_LINE or len(text.encode("utf-16-le", "surrogatepass")) > 2 * _MAX_LINE


_NUMBER = re.compile(r"([+-]?)([0-9]*)(?:\.([0-9]*))?(?:[eE]([+-]?[0-9]+))?")
_PLAIN = re.compile(r"-?(?:[1-9][0-9]*|0)(?:\.[0-9]*[1-9])?")
_EMPTY = re.compile(r"[+-]?nan|null|none|n/a|-*", re.I | re.ASCII)
_MONEY = re.compile(rf"^([+-]?)(?:us|nt|hk)?[$€£¥][{SPACE}]*", re.I | re.ASCII)
_THOUSANDS = re.compile(rf"[+-]?[0-9]{{1,3}}(?:[{SPACE}\x27\u2019][0-9]{{3}})+(?:[.,][0-9]*)?")
_BLANKS = str.maketrans("", "", SPACE + "\x27\u2019")
_GROUPS = {
    ".": re.compile(r"[+-]?[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]*)?"),
    ",": re.compile(r"[+-]?[0-9]{1,3}(?:\.[0-9]{3})+(?:,[0-9]*)?"),
}
_MAGNITUDE = {"k": 3, "m": 6, "b": 9, "千": 3, "万": 4, "萬": 4, "亿": 8, "億": 8}
_SIGN = re.compile(r"[0-9.,]+")


def _digits(text: str) -> str | None:
    """Check the 32-character limit after normalization, before any float rounding."""
    match = _NUMBER.fullmatch(text)
    if not match or not (match[2] or match[3]):
        return None
    raw = match[2] + (match[3] or "")
    significant = raw.strip("0")
    if not significant:
        return "0"
    power = match[4] or "0"
    amount = power.lstrip("+-").lstrip("0") or "0"
    if len(amount) > 5:
        return None
    exponent = int(amount) * (-1 if power[0] == "-" else 1)
    point = len(match[2]) - (len(raw) - len(raw.lstrip("0"))) + exponent
    if abs(point) > 32 or len(significant) > 32:
        return None
    if point <= 0:
        result = "0." + "0" * -point + significant
    elif point >= len(significant):
        result = significant.ljust(point, "0")
    else:
        result = significant[:point] + "." + significant[point:]
    if match[1] == "-":
        result = "-" + result
    return result if len(result) <= 32 else None


def _bare(text: str) -> str:
    text = _MONEY.sub(r"\1", text.strip(SPACE))
    return text.translate(_BLANKS) if _THOUSANDS.fullmatch(text) else text


def _number(text: str, sign: str | None) -> str | None:
    if sign != "," and len(text) <= 32 and _PLAIN.fullmatch(text):
        return "0" if text == "-0" else text
    text = _bare(text)
    if _GROUPS[sign or "."].fullmatch(text):
        text = text.replace("." if sign == "," else ",", "")
    if sign == ",":
        if "." in text:
            return None
        text = text.replace(",", ".", 1)
    return _digits(text)


def _volume(text: str, sign: str | None) -> str | None:
    if not text:
        return ""
    number = _number(text, sign)
    if number is not None:
        return number
    text = text.strip(SPACE)
    if _EMPTY.fullmatch(text):
        return ""
    exponent = _MAGNITUDE.get(text[-1].lower())
    if exponent is not None:
        value = _number(text[:-1], sign)
        if value is not None:
            return _digits(f"{value}e{exponent}")
    return None


def _sign(text: str) -> str:
    """The sign before the decimals. In front of exactly three digits it may group thousands."""
    text = _bare(text)
    if text.startswith(("+", "-")):
        text = text[1:]
    if text and text[-1].lower() in _MAGNITUDE:
        text = text[:-1].rstrip(SPACE)
    if not _SIGN.fullmatch(text):
        return ""
    commas, points = text.count(","), text.count(".")
    if not commas and not points:
        return ""  # 8070 as a volume says nothing on prices such as 23,412.
    if commas and points:
        return "," if text.rfind(",") > text.rfind(".") else "."
    if commas + points > 1:
        return "." if commas else ","
    sign = "," if commas else "."
    whole, fraction = text.split(sign)
    if len(fraction) == 3 and 0 < len(whole) <= 3 and whole[0] != "0":
        return "?" + sign
    return sign


def _numeric(text: str) -> bool:
    return _number(text, ".") is not None or _number(text, ",") is not None


def _bar(cells: list[str], first: int) -> bool:
    values: list[float] = []
    for pos in range(first, first + 4):
        text = cell(cells, pos)
        number = _number(text, ".") or _number(text, ",")
        if number is None:
            return False
        values.append(float(number))
    opening, high, low, close = values
    return low <= opening <= high and low <= close <= high


_WHOLE = re.compile(r"[+-]?[0-9]+")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ISO = re.compile(_DATE.pattern + r"T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:Z|[+-][0-9]{2}:[0-9]{2})")
_UNDERSCORE = re.compile(r"(?<=[0-9])_(?=[0-9])")
_SPECIAL = re.compile(r"[+-]?(?:nan|inf(?:inity)?)", re.I | re.ASCII)
_UNKNOWN = ""
# What pineforge-fetch writes: this time, in milliseconds, is the opening of each bar.
_OPENINGS = ["timestamp", "open", "high", "low", "close", "volume"]


def _can_quote(name: str, text: str) -> bool:
    if name == "time" and _ISO.fullmatch(text):
        return True
    if not _WHOLE.fullmatch(text):
        return False
    number = float(text)
    ms = times.count(text, allow_serial=True)
    if name == "timestamp":
        return number < 0 or ms == number
    return name == "time" and ms == number * 1000


def _raw_number(value: str) -> float | None:
    text = _UNDERSCORE.sub("", value.strip(SPACE))
    match = _NUMBER.fullmatch(text)
    if (match and (match[2] or match[3])) or _SPECIAL.fullmatch(text):
        return float(text)
    return None


def _number_words(value: str) -> str | None:
    if _raw_number(value) is not None:
        return None
    return "not a number" if value.strip(SPACE).isascii() else _UNKNOWN


def _time_words(column: TimeColumn, text: str) -> str | None:
    is_time = column.name == "time"
    is_date = is_time and bool(_DATE.match(text))
    if is_date and len(text) == 10:
        return (
            "time is a date without a time, which does not say when the bar opened; "
            "export the file with UNIX timestamp"
        )
    expected = "time is not a date with a time and an offset"
    if is_time and column.form and column.moment != is_date:
        return ("time is not whole seconds" if is_date else expected) + ", as in the first row"
    if is_date:
        return expected + ", such as 2024-01-02T09:30:00-05:00"
    whole = _UNDERSCORE.sub("", text)
    if not _WHOLE.fullmatch(whole):
        return "not a number" if whole.isascii() else _UNKNOWN
    if is_time and abs(float(whole)) >= 1e11:
        return "a column named time holds seconds; milliseconds belong in a column named timestamp"
    return None


def _raw_time(name: str, value: str) -> int:
    text = _UNDERSCORE.sub("", value.strip(SPACE))
    if _WHOLE.fullmatch(text):
        size = float(text) * (1000 if name == "time" else 1)
        if math.isfinite(size):
            return int(size)
        return -10**15 if size < 0 else 10**15
    if _ISO.fullmatch(text):
        parsed = Dates().parse(text)
        if parsed and parsed.day is not None:
            return parsed.day + (parsed.clock or 0) - (parsed.offset or 0)
    return 0


class _Record(NamedTuple):
    cells: list[str]
    start: int
    end: int
    quotable: bool


class _Problem(NamedTuple):
    kind: str
    line: int
    column: str | None = None
    engine: str | None = _UNKNOWN
    missing: list[str] | None = None
    fields: tuple[int, int] | None = None


@dataclass(slots=True)
class _Stretch:
    """Rows one behind another that end before the volume, all with as many cells."""

    start: int
    width: int
    count: int = 0

    def excels(self) -> bool:
        """Excel leaves the last separator out where the last column is empty in sixteen rows."""
        return self.start > _EXCELS_ROWS and self.count >= _EXCELS_ROWS


def _dated(cells: list[str], place: int, prices: Iterable[int], dates: Dates) -> bool:
    """Whether a line has a time here and numbers there, so that it is a row of the file."""
    stamp = cell(cells, place).strip(SPACE)
    return (
        dates.parse(stamp) is not None
        or (len(stamp) >= 9 and times.count(stamp, allow_serial=True) is not None)
    ) and all(_numeric(cell(cells, pos)) for pos in prices)


def _unnamed(
    text: str, line: int, previous: str, dates: Dates, told: Mapping[str, object]
) -> tuple[Layout, list[str], bool] | None:
    """Take the columns that were named, or look for a date and four consecutive prices."""
    for separator in SEPARATORS:
        cells = split_cells(text, separator) or []
        above = split_cells(previous, separator) or []
        titles = above if len(above) == len(cells) and not any(map(_numeric, above)) else None
        selected = names.chosen(told, titles, len(cells))
        places = [selected[role] for role in ("date", "time") if selected.get(role, -1) >= 0]
        prices = {role: selected[role] for role in PRICES if selected.get(role, -1) >= 0}
        if places and len(prices) == len(PRICES):
            if _dated(cells, places[0], prices.values(), dates):
                layout = Layout(separator, titles, line, prices, selected.get("volume", -1),
                                places, width=len(cells))
                return layout, cells, False
            continue
        filled = len(cells)
        while filled and not cells[filled - 1].strip(SPACE):
            filled -= 1
        for index in range(min(3, filled - 4)):
            stamp = cells[index].strip(SPACE)
            parsed = dates.parse(stamp)
            if not parsed and (len(stamp) < 9 or times.count(stamp, allow_serial=True) is None):
                continue
            both = None
            if parsed and parsed.clock is None:
                both = dates.parse(stamp, cells[index + 1].strip(SPACE))
            colon = both is not None and both.form.rstrip("z").endswith(("c", "h"))
            later = both is not None and _bar(cells, index + 2)
            earlier = both is not None and _bar(cells, index + 1)
            split = both is not None and (colon or later or not earlier)
            first = index + (2 if split else 1)
            if not all(_numeric(cell(cells, pos)) for pos in range(first, first + 4)):
                continue
            end = cell(cells, first + 5).strip(SPACE)
            kline = False
            if (
                parsed is None and len(end) == len(stamp)
                and _NUMBER.fullmatch(end) and _raw_number(end) is not None
            ):
                difference = float(end) - float(stamp)
                kline = difference > 0 and (difference + 1) % 1000 == 0
            guessed = not all(role in selected for role in PRICES)
            prices = {role: selected.get(role, first + pos) for pos, role in enumerate(PRICES)}
            volume = selected.get("volume", first + 4 if guessed and filled > first + 4 else -1)
            columns = [index, index + 1] if split else [index]
            layout = Layout(separator, titles, line, prices, volume, columns, guessed,
                            width=len(cells))
            unclear = (
                titles is not None or (filled > first + 5 and not kline)
                or (not colon and earlier and later)
            )
            return layout, cells, guessed and unclear
    return None


class _Reader:
    def __init__(
        self, check: Observer, facts: Facts | None, told: Mapping[str, object],
        above: int, hear: Callable[[Row, bool], None] | None, bar: str | None,
    ) -> None:
        from ._bars import size_named
        from .check import PriceCheck

        size = check._size if bar is None and isinstance(check, PriceCheck) else size_named(bar)
        self.intraday = size is not None and size.unit not in ("D", "W", "M")
        self.may_be_daily = size is None or size.name == "D"
        self.written_end = False
        self.require_last_minute = False
        self.check = check
        self.above = above
        self.hear = hear
        self.told = told
        self.result = Reading()
        self.source = _Source()
        self.done = False
        self.quotable = True
        self.before: list[str] = []
        self.nearest: _Problem | None = None
        self.headers: list[str] = []
        self.layout: Layout | None = None
        self.column: TimeColumn | None = None
        self.dates = Dates()
        self.market: Openings | None = None
        if facts:
            from .hours import hours_of

            hours = hours_of(facts)
            if hours:
                self.market = Openings(hours, facts.get("session_corrections"))
        self.labels = self.market
        market = told.get("market")
        if isinstance(market, Mapping):
            self.labels = Openings(market)
        self.corrected_daily = bool(
            size and size.name == "D" and self.labels and self.labels.changed
        )
        clock = told.get("clock")
        self.clock = FileClock(str(clock)) if clock is not None else None
        self.closing = times.closing_length(str(told["closing"])) if "closing" in told else None
        self.waiting: list[_Record | _Problem] | None = []
        self.known = False
        self.evidence = Evidence()
        self.month_first = False
        self.midnight = False
        self.mark: DayMark | None = None
        self.day_answer: str | None = None
        self.late: int | None = None
        self.noted = False
        sign = told.get("decimal")
        self.decimal: str | None = str(sign) if sign in (",", ".") else None
        self.unsure: dict[str, _Record] = {}
        # The first line with a number such as 23.412 that was read with a decimal point,
        # until a later number proves the sign. Zero once a point is proven.
        self.pointed: int | None = None
        self.active: list[int] = []
        self.last: int | None = None
        self.ended: int | None = None
        self.descending = False
        # A file with its newest bar first is kept until its end, in packed blocks.
        self.turned = array("d")
        self.blocks: deque[bytes] = deque()
        self.stepped: int | None = None
        self.rising = 0  # steps up in time less steps down, in such a file
        # Rows that end before the volume, until it is known whether they have lost something.
        self.kept: deque[tuple[_Record, _Stretch | None]] = deque()
        self.stretch: _Stretch | None = None
        self.folded = 0  # line breaks within cells so far: Excel counts rows, not lines
        self.filled = False  # some row has a volume, or no column is named so
        self.whole = False  # some row is as wide as the heading
        self.misnamed = False  # no row has a cell for one of the names
        self.tired = False  # too many rows were kept: those that went on are no longer here
        self.passed: _Problem | None = None  # the first of them
        self.rows = 0

    def _line(self, line: int) -> int:
        self.result.lines = max(self.result.lines, line)
        return self.above + line

    def _note(self, problem: _Problem) -> None:
        if self.result.fault is None:
            self.result.fault = {
                "code": problem.kind, "line": problem.line, "column": problem.column,
            }
            if problem.missing is not None:
                self.result.fault["missing"] = problem.missing

    def _fault(self, problem: _Problem, *, cell_error: bool = False) -> None:
        self._note(problem)
        fault: Fault = {
            "kind": cast("FaultKind", problem.kind), "line": self._line(problem.line),
            "column": cast("Column | None", problem.column),
        }
        if problem.missing is not None:
            fault["values"] = {"columns": problem.missing}
        elif problem.fields is not None:
            fault["values"] = {"fields": problem.fields[0], "headings": problem.fields[1]}
        if self.source.utf8 and self.quotable and problem.engine != _UNKNOWN:
            words = problem.engine
            if cell_error and words:
                words = f"line {problem.line}: {words}"
            fault["engine"] = words
        self.check.fault(fault)

    def _ask(
        self, ask: str, line: int, role: str | None = None, places: list[int] | None = None,
    ) -> None:
        values: Values = {"ask": ask}
        if role:
            values["role"] = role
            values["columns"] = [str(pos + 1) for pos in places or ()]
        self.check.fault({"kind": "question", "column": None, "line": self._line(line),
                          "values": values})
        self.done = True
        self.result.question = ask

    def _missing(self, problem: _Problem, cells: list[str]) -> None:
        if problem.line == 1:
            missing = names.missing(cells, self.source.marked)
            problem = problem._replace(engine="no column " + (missing or "null"))
        self._fault(problem)
        self.done = True

    def _lack_names(self) -> None:
        problem = self.nearest or _Problem("columns", 1, missing=["time", *PRICES])
        for line, text in enumerate(self.before, 1):
            header = names.header(re.split(rf"[{SPACE}]+", text.strip(SPACE)), " ")
            if header.score == 4:
                problem = _Problem("separator", line)
                break
        self._missing(problem, split_cells(self.before[0], ",") or [])

    def _head(self, text: str, line: int) -> None:
        if text.strip(SPACE):
            found = names.best_header(text)
            if found:
                layout = names.named_layout(found, line, self.told)
                absent = [role for role in PRICES if layout.prices[role] < 0]
                if not absent:
                    self.layout = layout
                    self.headers.append(text)
                    self.quotable = (
                        self.quotable and line == 1 and found.separator == ","
                        and names.missing(found.names, self.source.marked) is None
                    )
                    return
                if not found.times:
                    absent.insert(0, "time")
                problem = _Problem("columns", line, missing=absent)
                if found.score >= 2:
                    self._missing(problem, split_cells(text, ",") or [])
                    return
                self.nearest = self.nearest or problem
            previous = self.before[-1] if self.before else ""
            ordered = _unnamed(text, line, previous, self.dates, self.told)
            if ordered:
                self.layout, cells, unclear = ordered
                self.quotable = False
                if unclear:
                    self._ask("columns", line)
                    return
                for number, passed in enumerate(self.before, 1):  # No row is dropped unseen.
                    row = split_cells(passed, self.layout.separator) or []
                    if len(row) == len(cells) and _dated(
                        row, self.layout.times[0], self.layout.prices.values(), self.dates
                    ):
                        self._cells(row, passed, number, number)
                self._cells(cells, text, line, line)
                return
        self.before.append(text)
        if len(self.before) > 5:
            self._lack_names()

    def _find(self, cells: list[str], text: str, layout: Layout) -> TimeColumn | None:
        found = times.find_time(cells, layout, self.told, self.dates)
        if found:
            self.quotable &= _can_quote(found.name, cell(cells, found.index).strip(SPACE))
            return found
        if (
            layout.names is not None and len(self.headers) < 3
            and not any(_numeric(cell(cells, pos)) for pos in layout.prices.values())
        ):
            self.headers.append(text)
            self.quotable = False
            return None
        selected = names.chosen(self.told, layout.names, len(cells))
        pos = selected.get("date", selected.get("time"))
        if pos is None:
            if not layout.times:
                problem = _Problem("columns", layout.line, missing=["time"])
                self._missing(problem, layout.names or [])
                return None
            pos = layout.times[0]
        name = cell(layout.names or [], pos).strip(SPACE).lower()
        return TimeColumn(pos, name if name in ("date", "timestamp") else "time", None)

    def _priceless(self, cells: list[str], layout: Layout) -> bool:
        opening = cell(cells, layout.prices["open"])
        if opening and "0" <= opening[0] <= "9":
            return False
        if all(0 <= pos < len(cells) and _EMPTY.fullmatch(cells[pos].strip(SPACE))
               for pos in layout.prices.values()):
            return True
        return not any(self.dates.parse(text.strip(SPACE)) or _numeric(text) for text in cells)

    def _skip(self, line: int) -> None:
        self.check.fault({"kind": "lines_skipped", "line": self._line(line), "column": None})

    def _cells(self, cells: list[str], text: str, start: int, line: int) -> None:
        layout = self.layout
        assert layout is not None
        if not text or (not cells[0].strip(SPACE) and not any(s.strip(SPACE) for s in cells)):
            return
        if not "0" <= text[0] <= "9" and text in self.headers:
            self._skip(start)
            return
        column = self.column
        if column is None:
            column = self._find(cells, text, layout)
            if column is None:
                return
            if column.form is not None:
                self.column = column
        row = _Record(cells, start, line, self.quotable)
        if column.form is None:
            self._row(row, layout, column)
            return
        if self._priceless(cells, layout):
            self._skip(start)
            return
        if self.waiting is None:
            # Most files are of this form, and few of them ever group thousands: don't hold them up.
            bare = layout.separator == "," and "\"" not in text
            if self.decimal is not None or bare or not any(
                "," in cell(cells, pos) or "." in cell(cells, pos) for pos in layout.numeric()
            ):
                if bare and self.pointed != 0 and self.decimal is None and "." in text:
                    signs = {_sign(cell(cells, pos)) for pos in layout.numeric()}
                    if "." in signs:
                        self.pointed = 0
                    elif self.pointed is None and "?." in signs:
                        self.pointed = line
                self._row(row, layout, column)
                return
            self.waiting = []
        self.waiting.append(row)
        if not self.known:
            self.evidence.add(cells, column, self.dates)
        if self.decimal is None:
            self._look_at_numbers(row, layout)
            if self.decimal == "," and self.pointed:
                self._ask("decimal", self.pointed)
                return
        if len(self.waiting) < _MAX_WAITING:
            if self.decimal is None and self.unsure:
                return
            if not self.known and self.evidence.wait(
                column, bool(self.clock), bool(self.labels), corrected_daily=self.corrected_daily,
            ):
                return
        self._settle(layout, column, complete=False)

    def _look_at_numbers(self, row: _Record, layout: Layout) -> None:
        joined = len(row.cells) - 1 if self._joined(row.cells, layout) else -1
        for pos in layout.numeric():
            if pos == joined:
                continue
            sign = _sign(cell(row.cells, pos))
            if sign in (".", ","):
                self.decimal = sign
                return
            if sign:
                self.unsure.setdefault(sign[1], row)

    def _resolve_time(
        self, pending: list[_Record | _Problem], column: TimeColumn, complete: bool,
    ) -> None:
        first = next(item for item in pending if isinstance(item, _Record))
        evidence = self.evidence
        assert self.layout is not None
        clock_column = column.other if column.other is not None else column.index
        title = cell(self.layout.names or [], clock_column)
        if names.is_beginning(title):
            self.closing = None  # These are openings already: moved, they'd come too early.
        month_first = evidence.month_first(self.told, column)
        if month_first is None:
            self._ask("day_first", first.end)
            return
        self.month_first = month_first
        order = evidence.month if month_first else evidence.day
        self.descending = order.direction < 0
        labels = not self.intraday and self.closing is None
        self.midnight = labels and column.moment and evidence.midnights and evidence.odd > 0
        if labels and self.may_be_daily and column.moment and evidence.ends_day:
            written: list[int] = []
            for item in pending:
                if isinstance(item, _Record) and (stamp := column.written(item.cells, self.dates)):
                    day = stamp.month_first if month_first else stamp.day
                    if day is not None:
                        written.append(day)
            self.written_end = len(times.daily_dates(written)) >= 5
        if column.clockless and not self.midnight and not self.written_end and not self.clock:
            self._ask("clock", first.end)
            return
        self.known = True
        self.result.dated = self.midnight or (not column.moment and column.form != "count")
        closing_only = names.is_end(title)
        date_only = self.result.dated and not self.midnight
        if (date_only and not closing_only) or self.closing is not None:
            return
        moments: list[int] = []
        records: list[_Record] = []
        for item in pending:
            if isinstance(item, _Record):
                ms = self._moment(item.cells, column)
                if ms is not None and 0 <= ms < END:
                    moments.append(ms)
                    records.append(item)
        if self.written_end:
            self.mark = DayMark("day_end", int)
        elif labels and not self.midnight and not date_only and not evidence.has_2400:
            self.mark = times.day_mark(
                moments, self.descending, complete, self.clock, self.labels,
                corrected_daily=self.corrected_daily,
            )
            self.require_last_minute = not complete and bool(
                self.mark and self.mark.name == "day_end"
            )
        mark = self.mark
        dates: list[int] = []
        if self.may_be_daily and (mark or self.midnight or date_only or evidence.has_2400):
            dates = times.daily_dates([mark.date(ms) for ms in moments] if mark else moments)
        elif self.may_be_daily and self.labels:
            dates = times.session_dates(moments, self.labels)
        if not dates and mark and mark.name == "close":
            if names.is_beginning(title):
                self.mark = mark = None
            elif self.may_be_daily and mark.newest is None:
                sparse = sorted({mark.date(ms) for ms in moments})
                self.mark = mark = self._broker_close(mark, sparse, moments, records, column, title)
        if dates and self.labels and not (self.midnight or date_only or evidence.has_2400):
            if mark and mark.name == "close":
                self.mark = mark = self._broker_close(mark, dates, moments, records, column, title)
            elif (not mark and not names.is_beginning(title)
                  and times.day_position(dates, self.labels) == 1):
                self.mark = mark = DayMark("day_before", self.labels.clock.local, shift=1)
        if closing_only and not dates:
            self._missing(_Problem("columns", self.layout.line, missing=["time"]),
                          self.layout.names or [])
            return
        if mark:
            self.result.dated = True
            if mark.newest is not None:
                self.late = records[0 if self.descending else -1].start
        if dates and (self.midnight or (
            mark and mark.newest is None and mark.name in ("midnight", "midnight_utc")
        )):
            self._day_stamp(dates, moments, records, column, title)

    def _broker_close(
        self, mark: DayMark, dates: list[int], moments: list[int], records: list[_Record],
        column: TimeColumn, title: str,
    ) -> DayMark | None:
        """A close at five in New York can also begin the next broker day."""
        eastern = FileClock("America/New_York")
        if any(eastern.local(ms) % DAY != 17 * times.HOUR for ms in moments if ms != mark.newest):
            return mark
        weekdays = {(day // DAY + 4) % 7 for day in dates}
        following = mark._replace(name="day_before", shift=1)
        if 0 in weekdays and 5 not in weekdays:
            return following
        if mark.newest is not None:
            return mark
        if names.is_beginning(title) or self._paired_close(records, moments, column):
            return None
        if 5 in weekdays and 0 not in weekdays:
            return mark
        answer = self._day_told(records, column)
        if answer is None:
            if len(dates) >= 5:
                self._ask_day(records, column, following.date(moments[0]))
            return None
        self.day_answer = answer
        return mark if answer == "end" else following

    def _paired_close(
        self, records: list[_Record], moments: list[int], column: TimeColumn,
    ) -> bool:
        assert self.layout is not None
        for index, name in enumerate(self.layout.names or []):
            if (index in (column.index, column.other) or not names.is_end(name)
                    or names.plain(name).startswith("last")):
                continue
            for record, start in zip(records, moments, strict=True):
                original = column.written(record.cells, self.dates) if self.midnight else None
                offset = original.offset if original else None
                if offset is None:
                    offset = column.offset
                if self.midnight:
                    start = self._instant(start, offset)
                text = cell(record.cells, index).strip(SPACE)
                close = times.count(text)
                if stamp := self.dates.parse(text):
                    day = stamp.month_first if self.month_first else stamp.day
                    if day is None or stamp.clock is None:
                        break
                    zone = stamp.offset if stamp.offset is not None else names.zone(name)
                    close = self._instant(day + stamp.clock, offset if zone is None else zone)
                if close is None or not start < close <= start + DAY + times.HOUR:
                    break
            else:
                return True
        return False

    def _instant(self, shown: int, offset: int | None) -> int:
        if offset is not None:
            return shown - offset
        if self.clock and (instant := self.clock.utc(shown, None, False)) is not None:
            return instant
        return shown

    def _ask_day(self, records: list[_Record], column: TimeColumn, day: int) -> None:
        assert self.layout is not None
        first, second = records[:2]
        self.result.example = {
            "ask": "day_stamp", "role": None, "line": first.start,
            "at": [pos for pos in (column.index, column.other) if pos is not None],
            "names": self.layout.names, "cells": first.cells,
            "next": {"line": second.start, "cells": second.cells},
            "times": [day, day - DAY],
        }
        self._ask("day_stamp", first.start)

    def _day_told(self, records: list[_Record], column: TimeColumn) -> str | None:
        """What somebody said about the midnights, or else what the downloader's own form says."""
        if (answer := self.told.get("dayStamp")) is not None:
            return str(answer)
        assert self.layout is not None
        if self.layout.names != _OPENINGS:
            return None
        written = (cell(record.cells, column.index).strip(SPACE) for record in records)
        return "beginning" if all(text == str(times.count(text)) for text in written) else None

    def _day_stamp(
        self, dates: list[int], moments: list[int], records: list[_Record],
        column: TimeColumn, title: str,
    ) -> None:
        mark = self.mark or DayMark("midnight", int)
        if names.is_beginning(title) or self._paired_close(records, moments, column):
            return
        shift = times.day_position(dates, self.labels)
        if shift is None:
            answer = self._day_told(records, column)
            if answer is None:
                weekend = any((day // DAY + 4) % 7 in (0, 6) for day in dates)
                if len(dates) < 5 or not (self.labels or weekend or names.is_end(title)):
                    return
                self._ask_day(records, column, mark.date(moments[0]))
                return
            self.day_answer = answer
            shift = -1 if answer == "end" else 0
        if shift:
            stand = "day_end" if shift < 0 else "day_before"
            self.mark = mark._replace(name=stand, shift=shift)

    def _settle(self, layout: Layout, column: TimeColumn, *, complete: bool) -> None:
        pending = self.waiting
        if not pending:
            return
        if not self.known:
            self._resolve_time(pending, column, complete)
            if self.done:
                return
        if not self.decimal and self.unsure:
            if "," in self.unsure:
                self._ask("decimal", self.unsure[","].end)
                return
            self.check.fault({"kind": "decimal_point", "column": None,
                              "line": self._line(self.unsure["."].start)})
            self.decimal = "."
        self.waiting = None
        current = self.quotable
        for item in pending:
            if isinstance(item, _Problem):
                self._fault(item)
            else:
                self.quotable = item.quotable
                self._row(item, layout, column)
                if self.done:
                    return
        self.quotable = current

    def _moment(self, cells: list[str], column: TimeColumn) -> int | None:
        if column.form == "count":
            return times.count(cell(cells, column.index).strip(SPACE))
        if column.form is None:
            return None
        stamp = column.written(cells, self.dates)
        if not stamp or stamp.form != column.form or (self.midnight and stamp.clock != 0):
            return None
        day = stamp.month_first if self.month_first else stamp.day
        if self.written_end:
            return day if stamp.clock is not None and stamp.clock >= DAY - times.MINUTE else None
        if day is None or self.midnight or stamp.clock is None:
            return day
        shown = day + stamp.clock
        offset = column.offset if stamp.offset is None else stamp.offset
        if offset is not None:
            return shown - offset
        assert self.clock is not None
        if shown < -2 * DAY or shown > END + 2 * DAY:
            return shown
        return self.clock.utc(shown, self.last, self.descending)

    def _time_error(self, row: _Record, column: TimeColumn) -> _Problem:
        text = cell(row.cells, column.index).strip(SPACE)
        whole = text
        if column.other is not None:
            whole = (text + " " + cell(row.cells, column.other).strip(SPACE)).strip(SPACE)
        stamp = column.written(row.cells, self.dates)
        skipped = (
            stamp is not None and stamp.form == column.form and column.clockless
            and not self.midnight and (stamp.month_first if self.month_first else stamp.day)
            is not None
        )
        other = column.form is not None and (stamp is not None or times.count(text) is not None)
        code = "time_skipped" if skipped else times.damage(whole)
        code = code or ("time_mixed" if other else "time_form")
        return _Problem(code, row.end, column.name, _time_words(column, text))

    def _lost(
        self, row: _Record, layout: Layout, column: TimeColumn, problems: list[_Problem],
    ) -> None:
        for problem in problems:
            self._fault(problem, cell_error=True)
        if not self.source.utf8 or not self.quotable:
            return
        if any(problem.engine is not None for problem in problems):
            return

        def price(role: str) -> float:
            number = _raw_number(cell(row.cells, layout.prices[role]))
            return math.nan if number is None else number

        volume = _raw_number(cell(row.cells, layout.volume))
        self.check.read({
            "line": self._line(row.start),
            "time": _raw_time(column.name, cell(row.cells, column.index)),
            "open": price("open"), "high": price("high"), "low": price("low"),
            "close": price("close"),
            "volume": None if volume is None or math.isnan(volume) else volume,
        })

    def _choose_volume(self, row: _Record, layout: Layout) -> None:
        values = {
            pos: float(_volume(cell(row.cells, pos), self.decimal) or 0) for pos in layout.volumes
        }
        for pos, value in values.items():
            if value and pos not in self.active:
                self.active.append(pos)
        if self.active:
            layout.volume = self.active[0]
            if len({values[pos] for pos in self.active}) > 1:
                choices = [pos for pos in layout.volumes if pos in self.active]
                self._ask("column", row.end, "volume", choices)

    @staticmethod
    def _joined(cells: list[str], layout: Layout) -> bool:
        """Whether a comma in the last cell may stand between it and the volume."""
        return len(cells) <= layout.volume and layout.separator != "," and "," in cells[-1]

    def _cut(self, row: _Record, layout: Layout, column: TimeColumn) -> None:
        fields = (len(row.cells), layout.width)
        self._lost(row, layout, column, [_Problem("columns", row.start, fields=fields)])

    def _row(self, row: _Record, layout: Layout, column: TimeColumn) -> None:
        """Read a row. One that ends before the volume may have to wait for the rows behind it."""
        cells, volume = row.cells, layout.volume
        number = row.start - self.folded
        self.folded += row.end - row.start
        if self.filled and not self.kept and len(cells) > volume:
            self.stretch = None
            self._read(row, layout, column)
            return
        if volume < 0:
            self.filled = True
            self._read(row, layout, column)
            return
        self.whole |= len(cells) >= layout.width
        needed = max(column.index, *layout.prices.values())
        if len(cells) > volume or len(cells) <= needed:
            self.stretch = None
            if cell(cells, volume).strip(SPACE) and not self.filled:
                self.filled = True
                if self.passed:
                    self._fault(self.passed)
        elif self.misnamed or (self.decimal != "," and self._joined(cells, layout)):
            self._cut(row, layout, column)
            return
        else:
            if self.stretch is None or self.stretch.width != len(cells):
                self.stretch = _Stretch(number, len(cells))
            self.stretch.count += 1
        self.kept.append((row, self.stretch))
        self._judge(layout, column)

    def _judge(self, layout: Layout, column: TimeColumn, *, complete: bool = False) -> None:
        """Pass kept rows on, in their order, as soon as it is known what each of them is."""
        end = complete or (not self.filled and (self.tired or len(self.kept) >= _MAX_KEPT))
        if end and not (self.tired or self.filled or self.whole) and self.kept:
            self.misnamed = 2 * sum(self._impossible(row, layout) for row, _ in self.kept) > len(
                self.kept)
        current = self.quotable
        while self.kept and not self.done:
            row, stretch = self.kept[0]
            lost = False
            if stretch is not None and not stretch.excels():
                growing = stretch is self.stretch and stretch.start > _EXCELS_ROWS
                if not end and (growing or not self.filled):
                    break
                lost = self.filled or self.misnamed
                if not lost and not complete and self.passed is None:
                    self.passed = _Problem("columns", row.start,
                                           fields=(stretch.width, layout.width))
            self.kept.popleft()
            self.quotable = row.quotable
            (self._cut if lost else self._read)(row, layout, column)
        self.quotable = current
        self.tired |= end

    def _impossible(self, row: _Record, layout: Layout) -> bool:
        prices = [_number(cell(row.cells, pos), self.decimal) for pos in layout.prices.values()]
        if any(price is None for price in prices):
            return True
        opening, high, low, close = (float(price or 0) for price in prices)
        return high < max(opening, close) or low > min(opening, close)

    def _read(self, row: _Record, layout: Layout, column: TimeColumn) -> None:
        cells, start, line, _ = row
        ms = self._moment(cells, column)
        bad_time = None
        if ms is None:
            bad_time = self._time_error(row, column)
        elif (self.require_last_minute and self.mark
              and self.mark.local(ms) % DAY < DAY - times.MINUTE):
            text = cell(cells, column.index).strip(SPACE)
            bad_time = _Problem("time_mixed", line, column.name, _time_words(column, text))
            ms = None
        else:
            if self.mark and 0 <= ms < END:
                ms = self.mark.date(ms)
            if not 0 <= ms < END or (self.result.dated and not self.mark and ms < DAY):
                bad_time = _Problem("time_range", line, column.name, None)
                ms = None
        if bad_time:
            self._note(bad_time)
        if ms is not None and self.last is not None and (
            ms >= self.last if self.descending else ms <= self.last
        ):
            self._note(_Problem("time_order", line, column.name))

        problems: list[_Problem] = []
        if any(text.strip(SPACE) for text in cells[layout.width:]):
            problems.append(_Problem("separator", line))  # A decimal comma may have split a cell.
        prices: list[float] = []
        for role, pos in layout.prices.items():
            text = cell(cells, pos)
            number = _number(text, self.decimal)
            if number is None:
                problem = _Problem("number", line, role, _number_words(text))
                self._note(problem)
                problems.append(problem)
            else:
                prices.append(float(number))
        if not problems:
            for role, places in layout.alternatives.items():
                if len({_number(cell(cells, pos), self.decimal) for pos in places}) > 1:
                    self._ask("column", line, role, places)
                    return
        if layout.volumes:
            self._choose_volume(row, layout)
            if self.done:
                return
        raw = cell(cells, layout.volume)
        amount = _volume(raw, self.decimal)
        if amount is None:
            problems.append(_Problem("number", line, "volume", _number_words(raw)))
        if bad_time:
            problems.append(bad_time)
        if problems:
            self._lost(row, layout, column, problems)
            return
        assert ms is not None
        volume = float(amount) if amount else None
        opening, high, low, close = prices
        above = low > min(opening, close)
        below = high < max(opening, close)
        if layout.guessed and (above or below):
            self._ask("columns", line)
            return
        if volume is not None and volume < 0:
            self._note(_Problem("volume_negative", line, "volume"))
        if above:
            self._note(_Problem("low_above", line, "low"))
        if below:
            self._note(_Problem("high_below", line, "high"))
        if self.descending:
            self.last = ms if self.last is None else min(self.last, ms)
            if self.stepped is not None:
                self.rising += 1 if ms > self.stepped else -1
            self.stepped = ms
            self.turned.extend((start, ms, opening, high, low, close,
                                math.nan if volume is None else volume))
            if len(self.turned) >= 7 * _BLOCK_ROWS:
                self.blocks.append(zlib.compress(self.turned.tobytes(), 1))
                del self.turned[:]
        else:
            self.last = ms if self.last is None else max(self.last, ms)
            self._send(start, ms, opening, high, low, close, volume)

    def _send(
        self, start: int, ms: int, opening: float, high: float, low: float,
        close: float, volume: float | None,
    ) -> None:
        line = self._line(start)
        dated = self.result.dated
        time = ms
        if dated:
            if self.market:
                time = self.market.open(ms)
            unchanged = self.mark and self.mark.name == "midnight_utc" and time == ms
            if not self.noted and not unchanged and self.day_answer != "end":
                if self.mark and (self.market or self.mark.name in ("day_end", "day_before")):
                    self.check.fault({"kind": "days_moved", "line": line, "column": None,
                                      "values": {"stand": self.mark.name}})
                else:
                    self.check.fault({"kind": "dates_only", "line": line, "column": "date"})
                self.noted = True
            if start == self.late:
                self.check.fault({"kind": "last_bar", "line": line, "column": None})
        elif self.closing is not None:
            end = times.whole_end(ms, self.closing)
            time = end - self.closing
            if self.ended is not None and time < self.ended < end:
                time = self.ended
            self.ended = end
        bar: Row = {
            "line": line, "time": time, "open": opening, "high": high,
            "low": low, "close": close, "volume": volume,
        }
        self.check.row(bar)
        if self.hear:
            self.hear(bar, dated)
        self.rows += 1

    def _flush(self) -> None:
        """Passes the kept bars on from the file's end; as they stand if most of them go up."""
        turned = self.rising <= 0
        if turned:
            self._pass(self.turned, turned)
        while self.blocks:
            block = self.blocks.pop() if turned else self.blocks.popleft()
            self._pass(array("d", zlib.decompress(block)), turned)
        if not turned:
            self._pass(self.turned, turned)
        del self.turned[:]

    def _pass(self, rows: array[float], turned: bool) -> None:
        positions = range(len(rows) - 7, -1, -7) if turned else range(0, len(rows), 7)
        for index in positions:
            start, ms, opening, high, low, close, volume = rows[index:index + 7]
            self._send(int(start), int(ms), opening, high, low, close,
                       None if math.isnan(volume) else volume)

    def _lose(self, problem: _Problem) -> None:
        if self.waiting:
            self.waiting.append(problem)
        else:
            self._fault(problem)

    def _unclosed(self, text: str, start: int, end: int) -> None:
        self._lose(_Problem("quote", start, engine=None if self.layout else _UNKNOWN))
        self.quotable = False
        if self.layout:
            cells = split_cells(text + "\"", self.layout.separator)
            if cells:
                self._cells(cells, text, start, end)

    def run(self, file: File) -> Reading:
        pending = ""
        start = end = 0
        for end, (text, error) in enumerate(self.source.lines(file), 1):
            if error:
                self._lose(_Problem(error, end))
                pending = ""
                if self.layout is None:
                    return self.result
                continue
            if pending:
                whole = pending + "\n" + text
                if _too_long(whole):
                    self._unclosed(pending, start, end)
                    return self.result
                text = whole
            else:
                start = end
            separator = self.layout.separator if self.layout else ","
            cells = split_cells(text, separator)
            if cells is None:
                pending = text
                continue
            pending = ""
            if self.layout is None:
                self._head(text, end)
            else:
                self._cells(cells, text, start, end)
            if self.done:
                return self.result
        if pending:
            self._unclosed(pending, start, end)
            if self.done:
                return self.result
        if not self.layout and any(line.strip(SPACE) for line in self.before):
            self._lack_names()
        if self.layout and self.column and self.waiting:
            self._settle(self.layout, self.column, complete=True)
        if self.layout and self.column and self.kept and not self.done:
            self._judge(self.layout, self.column, complete=True)
        if self.done:
            return self.result
        self._flush()
        if self.pointed and self.decimal is None:
            self.check.fault({"kind": "decimal_point", "column": None,
                              "line": self._line(self.pointed)})
        if self.day_answer == "unknown":
            self.check.fault({"kind": "day_unclear", "line": None, "column": None})
        elif self.day_answer == "end":
            self.check.fault({"kind": "closings_moved", "line": None, "column": None,
                              "values": {"bar": "D"}})
        if not self.rows and not self.result.fault:
            self._fault(_Problem("empty", 1, engine="no bars"))
        if self.closing and not self.result.dated and not self.result.fault:
            self.check.fault({"kind": "closings_moved", "line": None, "column": None,
                              "values": {"bar": str(self.told["closing"])}})
        return self.result


def read_into(
    check: Observer,
    file: File,
    *,
    facts: Facts | None = None,
    told: Mapping[str, object] | None = None,
    bar: str | None = None,
    above: int = 0,
    hear: Callable[[Row, bool], None] | None = None,
) -> Reading:
    """Read one file into an open check. Pass its line count on when joining files.

    If bar is omitted, use the size supplied to PriceCheck, if any.
    The listener receives each bar after adjustment to its opening, and a flag
    indicating whether the timestamp represents a trading date.
    """
    read = implementation("read_into", _read_into)
    return read(check, file, facts=facts, told=told, bar=bar, above=above, hear=hear)


def _read_into(
    check: Observer,
    file: File,
    *,
    facts: Facts | None = None,
    told: Mapping[str, object] | None = None,
    bar: str | None = None,
    above: int = 0,
    hear: Callable[[Row, bool], None] | None = None,
) -> Reading:
    """Read directly with the Python reader, including when called from the core."""
    return _Reader(check, facts, told or {}, above, hear, bar).run(file)

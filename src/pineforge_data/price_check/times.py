"""Interpret price file timestamps independently of the local clock."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise
from typing import NamedTuple

from .names import SPACE, Layout, cell, chosen, is_clock, is_end, zone

MINUTE = 60_000
HOUR = 60 * MINUTE
DAY = 24 * HOUR
END = 4_102_444_800_000
_EPOCH = date(1970, 1, 1).toordinal()
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_YEAR = re.compile(r"([0-9]{3,4})([-./]?)([0-9]{1,2})\2([0-9]{1,2})(?![0-9])")
_PAIR = re.compile(r"([0-9]{1,2})([-./])([0-9]{1,2})\2([0-9]{4})(?![0-9])")
_IDEOGRAMS = re.compile(r"([0-9]{3,4}) ?年 ?([0-9]{1,2}) ?月 ?([0-9]{1,2}) ?日?(?![0-9])")
_DAY_NAME = re.compile(r"([0-9]{1,2})[ -]([a-zA-Z]{3,9})\.?[ ,\-]+([0-9]{4})(?![0-9])")
_NAME_DAY = re.compile(r"([a-zA-Z]{3,9})\.?[ -]([0-9]{1,2}),?[ -]+([0-9]{4})(?![0-9])")
_AM_PM = r"([ap]\.?m\.?|上午|下午)"
_COLONS = re.compile(
    rf"(?:{_AM_PM} ?)?" r"([0-9]{1,2}):([0-9]{2})(?::([0-9]{2})(?:[.,]([0-9]{1,9}))?)?"
    rf"(?: ?{_AM_PM})? ?(.*)",
    re.I | re.ASCII,
)
_DIGITS = re.compile(
    r"([0-9]{1,2})([0-9]{2})([0-9]{2})?(?:\.([0-9]{1,9}))?(?: ?([^0-9.].*))?"
)
_OFFSET = re.compile(
    r"(?:Z|(?:UTC|GMT)? ?(?:([+-])([0-9]{1,2})(?::?([0-9]{2}))?)?)(?: ?\(.*\))?",
    re.I | re.ASCII,
)
_MIDNIGHT = re.compile(r"[ Tt]0?0:00(?::00(?:\.0+)?)?")
_BETWEEN = re.compile(rf"(?:[tT]|,? +)(?=[^{SPACE}])")
_COUNT = re.compile(r"([+-]?[0-9]+)(?:\.([0-9]+))?")
_SERIAL = re.compile(r"[0-9]{5}(?:\.[0-9]+)?")
_SCIENTIFIC = re.compile(r"[0-9](?:\.[0-9]+)?[Ee]\+?[0-9]{1,2}")
_LETTERS = re.compile(r" ?[a-zA-Z]{2,5}\Z")


class Written(NamedTuple):
    form: str
    day: int | None
    month_first: int | None
    clock: int | None = None
    offset: int | None = None


def _date(year: str, month: int, day: int) -> int | None:
    number = int(year)
    if len(year) == 3:
        number += 1911
    elif number < 100:
        number += 1900
    try:
        return (date(number, month, day).toordinal() - _EPOCH) * DAY
    except ValueError:
        return None


def _prefix(text: str) -> tuple[Written, int] | None:
    if (match := _YEAR.match(text)) and (match[2] or match.end() == 8):
        form, length = "y" + match[2], match.end()
        value = _date(match[1], int(match[3]), int(match[4]))
    elif match := _PAIR.match(text):
        one, two = int(match[1]), int(match[3])
        first = _date(match[4], two, one)
        other = _date(match[4], one, two)
        if first is None and other is None:
            return None
        return Written("d" + match[2], first, other), match.end()
    elif match := _IDEOGRAMS.match(text):
        form, length = "年", match.end()
        value = _date(match[1], int(match[2]), int(match[3]))
    elif len(text) in (12, 14) and text.isascii() and text.isdigit():
        form, length = "y", 8
        value = _date(text[:4], int(text[4:6]), int(text[6:8]))
    else:
        if match := _DAY_NAME.match(text):
            day, name = match[1], match[2]
        elif match := _NAME_DAY.match(text):
            name, day = match[1], match[2]
        else:
            return None
        month = name[:3].lower()
        if month not in _MONTHS:
            return None
        form, length = "n", match.end()
        value = _date(match[3], _MONTHS.index(month) + 1, int(day))
    return None if value is None else (Written(form, value, value), length)


def _offset(text: str) -> int | None:
    if not text or text[0] not in "ZzUuGg+-" or not (match := _OFFSET.fullmatch(text)):
        return None
    hours, minutes = int(match[2] or 0), int(match[3] or 0)
    if hours > 23 or minutes > 59:
        return None
    return (-1 if match[1] == "-" else 1) * (hours * HOUR + minutes * MINUTE)


def _with_time(day: Written, text: str) -> Written | None:
    if match := _COLONS.fullmatch(text):
        half = match[1] or match[6]
        hour, minute, second = int(match[2]), int(match[3]), int(match[4] or 0)
        fraction, suffix = match[5], match[7]
        form = "h" if half else "c"
        if half:
            if hour > 12:
                return None
            hour = hour % 12 + (12 if half[0] in "pP下" else 0)
    elif match := _DIGITS.fullmatch(text):
        hour, minute, second = int(match[1]), int(match[2]), int(match[3] or 0)
        fraction, suffix = match[4], match[5]
        form = "6" if match[3] else "4"
    else:
        return None
    ms = hour * HOUR + minute * MINUTE + second * 1000
    if fraction:
        ms += int(fraction[:3].ljust(3, "0"))
    if ms > DAY or minute >= 60 or second >= 60:
        return None
    offset = None
    if suffix:
        offset = _offset(suffix)
        if offset is None:
            return None
        form += "z"
    return Written(day.form + form, day.day, day.month_first, ms, offset)


class Dates:
    """Cache only the date prefix shared by successive bars of a day."""

    def __init__(self) -> None:
        self.prefix = ""
        self.day = Written("", None, None)

    def parse(self, text: str, clock: str | None = None) -> Written | None:
        length = len(self.prefix)
        if (
            not length or not text.startswith(self.prefix)
            or (len(text) > length and "0" <= text[length] <= "9")
        ):
            found = _prefix(text)
            if found is None:
                return None
            self.day, length = found
            self.prefix = text[:length]
        rest = text[length:]
        if clock is not None:
            if rest and not _MIDNIGHT.fullmatch(rest):
                return None
            rest = clock
        elif not rest:
            return self.day
        elif self.day.form not in ("y", "年") or not "0" <= rest[0] <= "9":
            between = _BETWEEN.match(rest)
            if between is None:
                return None
            rest = rest[between.end():]
        return _with_time(self.day, rest)


def count(text: str, *, allow_serial: bool = False) -> int | None:
    """Scale epoch counts to milliseconds, truncating finer units before conversion."""
    if not (match := _COUNT.fullmatch(text)):
        return None
    whole = match[1]
    if not allow_serial and _SERIAL.fullmatch(text) and 25_569 <= float(text) < 73_051:
        return None
    digits = whole.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 19:
        return -1 if whole[0] == "-" else END
    size = int(digits) * (-1 if whole[0] == "-" else 1)
    if size < END // 1000:
        fraction = match[2]
        return size * 1000 + (int(fraction[:3].ljust(3, "0")) if fraction else 0)
    if size < END:
        return size
    reduced = size // (1000 if float(size) < END * 1000 else 1_000_000)
    return reduced if 94_694_400_000 <= reduced < END else size


def damage(text: str) -> str | None:
    if _SCIENTIFIC.fullmatch(text):
        return "time_rounded"
    if _SERIAL.fullmatch(text) and 25_569 <= float(text) < 73_051:
        return "time_day_number"
    bare = _LETTERS.sub("", text)
    if bare != text and Dates().parse(text) is None:
        stamp = Dates().parse(bare)
        if stamp and stamp.clock is not None:
            return "time_zone_letters"
    return None


@dataclass(slots=True)
class TimeColumn:
    index: int
    name: str
    form: str | None
    moment: bool = False
    other: int | None = None
    offset: int | None = None

    def written(self, cells: list[str], dates: Dates) -> Written | None:
        extra = None if self.other is None else cell(cells, self.other).strip(SPACE)
        return dates.parse(cell(cells, self.index).strip(SPACE), extra)

    @property
    def clockless(self) -> bool:
        return self.moment and not (self.form or "").endswith("z") and self.offset is None


def find_time(
    cells: list[str], layout: Layout, told: Mapping[str, object], dates: Dates
) -> TimeColumn | None:
    """Prefer an epoch count or a timestamp with a zone to a local time or a date."""
    names, named = layout.names or [], layout.times
    taken = set(layout.numeric())
    selected = chosen(told, layout.names, len(cells))
    position = selected.get("date", selected.get("time"))
    candidates = named + [
        pos for pos in range(len(cells))
        if pos not in named and pos not in taken and not is_end(cell(names, pos))
    ]
    ranked: list[tuple[int, TimeColumn]] = []
    for pos in candidates if position is None else [position]:
        title = cell(names, pos)
        raw_name = title.strip(SPACE).lower()
        name = raw_name if raw_name in ("time", "timestamp", "date") else "time"
        text = cell(cells, pos).strip(SPACE)
        value = dates.parse(text)
        if value is None:
            long = len(text) >= 9
            eligible = pos in named or (long and (position is not None or not raw_name))
            if eligible and count(text) is not None:
                ranked.append((0 if long else 5, TimeColumn(pos, name, "count", offset=0)))
            continue
        offset = zone(title)
        clocks: list[int] = []
        if value.clock is None or (value.clock == 0 and value.offset is None):
            if "time" in selected and "date" in selected:
                clocks = [selected["time"]]
            else:
                clocks = [alt for alt in (*named, pos + 1) if alt != pos and alt not in taken]
        for alt in clocks:
            both = dates.parse(text, cell(cells, alt).strip(SPACE))
            if both and (alt in named or both.form.rstrip("z").endswith(("c", "h"))):
                if offset is None:
                    offset = zone(cell(names, alt))
                rank = 3 if both.offset is None and offset is None else 1
                ranked.append((rank, TimeColumn(pos, "time", both.form, True, alt, offset)))
                break
        else:
            if value.clock is not None:
                rank = 2 if value.offset is None and offset is None else 1
                ranked.append((rank, TimeColumn(pos, name, value.form, True, offset=offset)))
            elif not any(is_clock(cell(names, alt)) and cell(cells, alt).strip(SPACE)
                         for alt in clocks):
                if raw_name not in ("time", "timestamp"):
                    name = "date"
                ranked.append((4, TimeColumn(pos, name, value.form)))
    return min(ranked, key=lambda pair: pair[0])[1] if ranked else None


class FileClock:
    """A named zone, optionally shifted; repeated hours follow the order of the file."""

    def __init__(self, name: str) -> None:
        from .hours import Clock

        self.extra = 0
        text = name.strip(SPACE)
        try:
            self.zone = Clock(text)
        except (ValueError, KeyError, OSError):
            match = re.fullmatch(r"(.*?) ?([+-][0-9]{1,2}(?::?[0-9]{2})?)", text)
            if not match or (offset := _offset(match[2])) is None:
                raise ValueError("Unknown clock") from None
            self.extra = offset
            try:
                self.zone = Clock(match[1] or "UTC")
            except (ValueError, KeyError, OSError):
                raise ValueError("Unknown clock") from None
        self.day: int | None = None
        self.before = self.after = 0

    def local(self, ms: int) -> int:
        return self.zone.local(ms) + self.extra

    def utc(self, shown: int, last: int | None, descending: bool) -> int | None:
        local = shown - self.extra
        today = local // DAY
        if today != self.day:
            self.day = today
            self.before = self.zone.offset((today - 1) * DAY)
            self.after = self.zone.offset((today + 2) * DAY)
        first, second = local - self.before, local - self.after
        if first == second:
            return first
        if self.zone.local(first) != local:
            return second if self.zone.local(second) == local else None
        if self.zone.local(second) != local:
            return first
        if descending:
            return second if last is None or second < last else first
        return first if last is None or first > last else second


def closing_length(size: str) -> int | None:
    """Length in milliseconds for closes that can be moved without a calendar."""
    match = re.fullmatch(r"([1-9][0-9]{0,3})?([SDWM]?)", size)
    if match:
        digits, unit = match.groups()
        amount = int(digits or 1)
        if digits and unit == "S" and amount <= 59:
            return amount * 1000
        if digits and not unit and amount <= 1440:
            return amount * MINUTE if amount < 1440 else None
        if (
            digits != "1" and amount <= {"D": 365, "W": 52, "M": 12}.get(unit, 0)
            and (unit != "D" or amount % 7)
        ):
            return None
    raise ValueError("Invalid closing bar size")


def whole_end(ms: int, length: int) -> int:
    """The end of a bar that was written as its last millisecond, or as its last second."""
    if ms % 1000 == 999:
        return ms + 1
    if length % MINUTE == 0 and ms % MINUTE == MINUTE - 1000:
        return ms + 1000
    return ms


class _Part(NamedTuple):
    start: int
    end: int
    before: int
    days: str

    @property
    def overnight(self) -> bool:
        return 0 < self.end <= self.start


def _parts(session: str) -> list[_Part]:
    result: list[_Part] = []
    text = session.translate(str.maketrans("", "", SPACE))
    if text.lower() == "24x7":
        return [_Part(0, DAY, 0, "")]
    for group in text.split("|"):
        hours, _, days = group.partition(":")
        for interval in hours.split(","):
            start, end = interval.split("-", 1)
            digits, marker, earlier = start.partition("F")
            begins = int(digits[:2]) * HOUR + int(digits[2:4]) * MINUTE
            ends = int(end[:2]) * HOUR + int(end[2:4]) * MINUTE
            result.append(_Part(begins, ends, int(earlier or 1) if marker else 0, days))
    return result


class Openings:
    """Translate a date label to the first opening of its trading day."""

    def __init__(
        self, hours: Mapping[str, str], corrections: Sequence[tuple[int, str]] | None = None,
    ) -> None:
        from .hours import Clock, Market, read_session

        self.clock = Clock(hours["timezone"])
        self.changed: dict[int, tuple[int, int]] = {}
        self.calendar: Market | None = None
        if corrections and (sessions := read_session(hours["session"])):
            self.calendar = Market(sessions, self.clock, None, corrections)
            self.changed = self.calendar.corrected_hours()
        parts = _parts(hours["session"])
        self.weekdays = {int(day) - 1 for part in parts for day in part.days or "23456"}
        if hours["session"].lower() == "24x7":
            self.weekdays = set(range(7))
        self.starts_at_midnight = any(part.start == 0 for part in parts)
        self.starts: list[int] = []
        self.trading: list[bool] = []
        for weekday in range(1, 8):
            today = [part for part in parts if not part.days or str(weekday) in part.days]
            self.trading.append(bool(today))
            active = today or parts
            starts = [
                part.start - (part.before or int(len(active) == 1 and part.overnight)) * DAY
                for part in active
            ]
            self.starts.append(min((ms for ms in starts if ms >= 0), default=min(starts)))
        last: dict[str, int] = {}
        for part in parts:
            if (not part.overnight or part.before
                    or sum(other.days == part.days for other in parts) == 1):
                last[part.days] = max(part.end, last.get(part.days, 0))
        self.closes = {ms for ms in last.values() if 0 < ms < DAY} - {p.start for p in parts}

    def open(self, day: int) -> int:
        if (hours := self.changed.get(day // DAY)) is not None:
            return hours[0]
        return self.clock.utc(day + self.starts[(day // DAY + 4) % 7])

    def corrected_closes(self, first: int, second: int) -> bool:
        """A short gap needs two exact daily closes and a change on one of those days."""
        if not self.calendar:
            return False
        first_day = self.clock.local(first) // DAY
        second_day = self.clock.local(second) // DAY
        if abs(first_day - second_day) != 1:
            return False
        if first_day not in self.changed and second_day not in self.changed:
            return False
        for day, stamp in ((first_day, first), (second_day, second)):
            closes = (span.closes for span in self.calendar.sessions_on(day))
            if max(closes, default=None) != stamp:
                return False
        return True

    def trading_day(self, ms: int) -> int:
        day = (self.clock.local(ms) // DAY + 1) * DAY
        for _ in range(8):
            if self.trading[(day // DAY + 4) % 7] and self.open(day) <= ms:
                break
            day -= DAY
        return day


def near(one: int, other: int) -> bool:
    return 0 < abs(one - other) <= DAY // 2


@dataclass(slots=True)
class _Order:
    last: int | None = None
    direction: int = 0
    broken: bool = False
    intraday: bool = False

    def add(self, day: int | None, time: int = 0) -> None:
        if day is None:
            self.broken = True
            return
        ms = day + time
        if self.last is not None and self.last != ms:
            direction = 1 if ms > self.last else -1
            self.intraday |= near(self.last, ms)
            if not self.direction:
                self.direction = direction
            elif self.direction != direction and abs(ms - self.last) >= HOUR:
                self.broken = True
        self.last = ms


@dataclass(slots=True)
class Evidence:
    """Track both possible orders until the dates distinguish them."""

    day: _Order = field(default_factory=_Order)
    month: _Order = field(default_factory=_Order)
    rows: int = 0
    ambiguous: bool = False
    midnights: bool = True
    ends_day: bool = True
    has_2400: bool = False
    odd: int = 0
    last_odd: int = 0

    def add(self, cells: list[str], column: TimeColumn, dates: Dates) -> None:
        self.rows += 1
        if column.form == "count":
            ms = count(cell(cells, column.index).strip(SPACE))
            if ms is None:
                return
            self.ends_day &= ms % DAY >= DAY - MINUTE
            self.day.add(ms)
            odd = ms % DAY != 0
        else:
            stamp = column.written(cells, dates)
            if stamp is None or stamp.form != column.form:
                return
            time = stamp.clock or 0
            offset = column.offset if stamp.offset is None else stamp.offset
            self.day.add(stamp.day, time)
            self.month.add(stamp.month_first, time)
            self.ambiguous |= stamp.day != stamp.month_first
            self.midnights &= time == 0
            self.ends_day &= time >= DAY - MINUTE
            self.has_2400 |= time == DAY
            odd = offset is None or (time - offset) % DAY != 0
        if odd:
            self.odd += 1
            self.last_odd = self.rows

    def wait(
        self, column: TimeColumn, clock: bool, market: bool, *, corrected_daily: bool = False,
    ) -> bool:
        either = (column.form or "").startswith("d")
        if either and not (self.day.broken or self.month.broken):
            return True
        order = self.month if either and self.day.broken else self.day
        if not order.direction or not self.odd:
            return True
        if self.odd == 1 and (
            (self.last_odd == 1 and order.direction < 0)
            or (self.rows > 2 and self.last_odd == self.rows)
        ):
            return True
        if column.moment and self.midnights:
            return self.rows < 50
        moment = column.moment or column.form == "count"
        if moment and self.ends_day and not order.intraday:
            return True
        known = clock or (market and not column.clockless)
        return moment and known and (
            not order.intraday or corrected_daily
        )

    def month_first(self, told: Mapping[str, object], column: TimeColumn) -> bool | None:
        if not (column.form or "").startswith("d"):
            return False
        first = told.get("day_first", told.get("dayFirst"))
        if first is not None:  # Dates that contradict the answer are reported with their lines.
            return not first
        if not self.ambiguous:
            return False
        if self.day.broken != self.month.broken:
            return self.day.broken
        return False if self.day.broken else None


class DayMark(NamedTuple):
    name: str
    local: Callable[[int], int]
    newest: int | None = None
    substitute: int | None = None
    shift: int = 0

    def date(self, ms: int) -> int:
        if self.substitute is not None and self.newest == ms:
            return self.substitute
        return self.local(ms) // DAY * DAY + self.shift * DAY


def daily_dates(moments: Sequence[int]) -> list[int]:
    """Only label daily bars when a day is the usual distance, ignoring duplicates."""
    from ._bars import usual

    dates = sorted(set(moments))
    return dates if usual(dates[:101])[0] == DAY else []


def day_position(dates: Sequence[int], market: Openings | None) -> int | None:
    """Find a consistent calendar shift, allowing for occasional exceptional sessions."""
    weekdays = [(date // DAY + 4) % 7 for date in dates]
    if market and len(market.weekdays) < 7:
        def closed(shift: int) -> int:
            return sum((weekday + shift) % 7 not in market.weekdays for weekday in weekdays)

        before, same, after = map(closed, (-1, 0, 1))
        fewest = min(before, after)
        if not same or 4 * same < fewest:
            return 0
        if 4 * fewest < same:
            if after < before:
                return 1
            evidence = [
                day for day, weekday in zip(dates, weekdays, strict=True)
                if weekday not in market.weekdays and (weekday - 1) % 7 in market.weekdays
            ]
            return -1 if evidence and evidence[-1] - evidence[0] >= 7 * DAY else None

    def absent(weekday: int, minimum: int = 1) -> bool:
        first = dates[0] + (weekday - weekdays[0]) % 7 * DAY
        possible = 1 + (dates[-1] - first) // (7 * DAY)
        return possible >= minimum and 4 * weekdays.count(weekday) < possible

    if absent(6) and absent(0):
        return 0
    if absent(0) and absent(1, 2):
        return -1 if weekdays.count(6) >= 2 else None
    if absent(6, 2):
        return 0
    return None


def day_mark(
    times: Sequence[int], descending: bool, complete: bool,
    clock: FileClock | None, market: Openings | None, *, corrected_daily: bool = False,
) -> DayMark | None:
    """Recognize a series of day labels, allowing for an unfinished newest bar."""
    if len(times) < 2:
        return None
    newest = times[0 if descending else -1]
    if corrected_daily and market:
        short = [(left, right) for left, right in pairwise(times) if near(left, right)]
        if short and all(market.corrected_closes(left, right) for left, right in short):
            return _close_mark(times, newest, market)
    others = times[1:] if descending else times[:-1]
    previous = others[0 if descending else -1]
    if any(near(others[pos - 1], others[pos]) for pos in range(1, len(others))):
        return None
    candidates = [DayMark("midnight_utc", int)]
    if clock:
        candidates.append(DayMark("midnight", clock.local))
    if market and not market.starts_at_midnight:
        candidates.append(DayMark("midnight", market.clock.local))
    for mark in candidates:
        if any(mark.local(ms) % DAY for ms in others):
            continue
        hour = mark.local(newest) % DAY
        if not hour:
            return mark
        if not complete or len(others) < 2:
            continue
        before = mark.date(previous)
        if market:
            day = market.trading_day(newest)
            if market.open(day) == newest and market.open(before) == previous:
                continue
            if day <= before and market.clock.local(previous) // DAY * DAY == before:
                continue
        else:
            day = mark.date(newest)
            if hour in (HOUR, DAY - HOUR) or day <= before:
                continue
        return DayMark(mark.name, mark.local, newest, max(day, before))
    if len(others) >= 4:
        if market and market.starts_at_midnight:
            candidates.append(DayMark("midnight", market.clock.local))
        for mark in candidates:
            if any(mark.local(ms) % DAY < DAY - MINUTE for ms in others):
                continue
            if daily_dates([mark.date(ms) for ms in times]):
                partial = complete and mark.local(newest) % DAY < DAY - MINUTE
                return DayMark("day_end", mark.local, newest if partial else None)
    if not market or near(newest, previous):
        return None
    return _close_mark(times, newest, market)


def _close_mark(times: Sequence[int], newest: int, market: Openings) -> DayMark | None:
    if not market.closes:
        return None
    latest = max(market.closes)
    matched = 0
    late = False
    for ms in times:
        day, hour = divmod(market.clock.local(ms), DAY)
        changed = market.changed.get(day)
        if hour == 0 or (ms > changed[1] if changed else hour > latest):
            return None
        closed = ms == changed[1] if changed else hour in market.closes
        matched += int(closed)
        if ms == newest:
            late = not closed
    if 2 * matched <= len(times):
        return None
    return DayMark("close", market.clock.local, newest if late else None)


def session_dates(moments: Sequence[int], market: Openings) -> list[int]:
    """Recognize actual openings or a regular evening stamp, not arbitrary daytime hours."""
    if not daily_dates(moments):
        return []
    local = [market.clock.local(ms) for ms in moments]
    dates = [shown // DAY * DAY for shown in local]
    openings = []
    for ms, day in zip(moments, dates, strict=True):
        if market.open(day) == ms:
            openings.append(day)
        elif market.open(day + DAY) == ms:
            openings.append(day + DAY)
        else:
            break
    else:
        return daily_dates(openings)
    hour = local[0] % DAY
    if market.closes and hour > max(market.closes) and all(ms % DAY == hour for ms in local):
        return daily_dates(dates)
    return []

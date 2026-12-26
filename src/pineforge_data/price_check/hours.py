"""Market clocks, weekly sessions and days without trading."""

import re
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from .numbers import whole
from .report import Facts, Kind, Need, NotChecked

SECOND = 1_000
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE
DAY = 24 * HOUR
WEEK = 7 * DAY
DAY_MINUTES = DAY // MINUTE
WEEK_MINUTES = WEEK // MINUTE
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_FIRST_SAFE_DAY = (date.min - _EPOCH.date()).days + 1
_LAST_SAFE_DAY = (date.max - _EPOCH.date()).days
_SPACES = (
    "\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009"
    "\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_REMOVE_SPACES = str.maketrans("", "", _SPACES)


def weekday_of(day: int) -> int:
    """Weekday of a day counted from Thursday 1 January 1970, Sunday first."""
    return (day + 4) % 7


def minute_of_week(local: int) -> int:
    """Minutes from Sunday midnight on the market clock."""
    return (local // MINUTE + 4 * DAY_MINUTES) % WEEK_MINUTES


_FIXED = re.compile(r"([+-])([01][0-9]|2[0-3])(?::?([0-5][0-9]))?")
_ZONE_NAME = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")
_ALIASES = {
    "act": "Australia/Darwin",
    "aet": "Australia/Sydney",
    "agt": "America/Argentina/Buenos_Aires",
    "art": "Africa/Cairo",
    "ast": "America/Anchorage",
    "bet": "America/Sao_Paulo",
    "bst": "Asia/Dhaka",
    "cat": "Africa/Maputo",
    "cet": "Europe/Brussels",
    "cnt": "America/St_Johns",
    "cst": "America/Chicago",
    "ctt": "Asia/Shanghai",
    "eat": "Africa/Nairobi",
    "ect": "Europe/Paris",
    "eet": "Europe/Athens",
    "est": "America/Panama",
    "hst": "Pacific/Honolulu",
    "iet": "America/Indiana/Indianapolis",
    "ist": "Asia/Kolkata",
    "jst": "Asia/Tokyo",
    "met": "Europe/Brussels",
    "mit": "Pacific/Apia",
    "mst": "America/Phoenix",
    "net": "Asia/Yerevan",
    "nst": "Pacific/Auckland",
    "plt": "Asia/Karachi",
    "pnt": "America/Phoenix",
    "prt": "America/Puerto_Rico",
    "pst": "America/Los_Angeles",
    "sst": "Pacific/Guadalcanal",
    "vst": "Asia/Ho_Chi_Minh",
    "wet": "Europe/Lisbon",
}


@lru_cache(maxsize=1)
def _zone_names() -> dict[str, str]:
    return {name.lower(): name for name in sorted(available_timezones())}


@lru_cache(maxsize=64)
def _zone(name: str) -> tzinfo:
    key = name.lower()
    if key in {"utc", "etc/utc", "gmt", "etc/gmt"}:
        return UTC
    fixed = _FIXED.fullmatch(name)
    if fixed:
        minutes = 60 * int(fixed[2]) + int(fixed[3] or 0)
        return timezone(timedelta(minutes=-minutes if fixed[1] == "-" else minutes))
    if (
        not _ZONE_NAME.fullmatch(name)
        or key in {"localtime", "factory", "posixrules"}
        or key.startswith(("posix/", "right/"))
    ):
        raise ValueError("Unknown time zone")
    try:
        return ZoneInfo(_ALIASES.get(key, name))
    except ZoneInfoNotFoundError:
        canonical = _zone_names().get(key)
        if canonical is None:
            raise ValueError("Unknown time zone") from None
        return ZoneInfo(canonical)


def is_timezone(name: str) -> bool:
    """Whether a zone name or a fixed offset can be used as a market clock."""
    try:
        _zone(name)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        return False
    return True


def _offset_at(zone: tzinfo, ms: int) -> int:
    """Keep a day of space for local offsets even at the ends of the calendar."""
    sample = max(_FIRST_SAFE_DAY * DAY, min(ms, _LAST_SAFE_DAY * DAY))
    moment = _EPOCH + timedelta(milliseconds=sample)
    offset = moment.astimezone(zone).utcoffset()
    return 0 if offset is None else int(offset.total_seconds()) * SECOND


@lru_cache(maxsize=512)
def _week(zone: tzinfo, start: int) -> tuple[int, int, int]:
    """Find the minute of a clock change, if any, between two weekly readings."""
    low, high = start, start + WEEK
    before, after = _offset_at(zone, low), _offset_at(zone, high)
    if before != after:
        while high - low > MINUTE:
            middle = low + (high - low) // (2 * MINUTE) * MINUTE
            if _offset_at(zone, middle) == before:
                low = middle
            else:
                high = middle
    return high, before, after


class Clock:
    """Convert between UTC milliseconds and local readings without a lookup per bar."""

    def __init__(self, name: str) -> None:
        self._zone = _zone(name)
        self._start = self._end = self._turn = 0
        self._before = self._after = 0

    def offset(self, ms: int) -> int:
        """Milliseconds ahead of UTC at this instant."""
        if not self._start <= ms < self._end:
            self._start = ms // WEEK * WEEK
            self._end = self._start + WEEK
            self._turn, self._before, self._after = _week(self._zone, self._start)
        return self._before if ms < self._turn else self._after

    def local(self, ms: int) -> int:
        """The local reading, expressed as if it were UTC."""
        return ms + self.offset(ms)

    def utc(self, local_ms: int) -> int:
        """Use the first occurrence of a repeated time and shift skipped times forward."""
        first = local_ms - self.offset(local_ms - DAY)
        second = local_ms - self.offset(local_ms + DAY)
        if first == second or self.local(second) != local_ms:
            return first
        if self.local(first) == local_ms:
            return min(first, second)
        return second


class Part(NamedTuple):
    """Recurring local hours in minutes from Sunday, with a trading weekday."""

    from_: int
    to: int
    early: int
    late: int
    day: int


class Span(NamedTuple):
    """A session in milliseconds, with its trading day and opening date in days."""

    opens: int
    closes: int
    early: int
    late: int
    day: int
    begins: int
    unsure: bool


class _Hours(NamedTuple):
    start: int
    end: int
    start_days_back: int
    end_days_back: int
    early: int
    late: int


_TIME = r"([0-9]{2}[0-5][0-9])"
_DAYS_BACK = r"(?:F([0-9]?))?"
_PART = re.compile(rf"{_TIME}{_DAYS_BACK}-{_TIME}{_DAYS_BACK}(?:E{_TIME}-{_TIME})?")


def _minutes(text: str) -> int:
    return int(text[:2]) * 60 + int(text[2:])


def _days_back(digit: str | None) -> int:
    return 0 if digit is None else int(digit or "1")


def _hours(text: str) -> _Hours | None:
    match = _PART.fullmatch(text)
    if match is None:
        return None
    start, end = _minutes(match[1]), _minutes(match[3])
    if start >= DAY_MINUTES or end > DAY_MINUTES:
        return None
    early = (start - _minutes(match[5])) % DAY_MINUTES if match[5] else 0
    late = (_minutes(match[6]) - end) % DAY_MINUTES if match[6] else 0
    return _Hours(start, end, _days_back(match[2]), _days_back(match[4]), early, late)


def read_session(session: str) -> list[Part] | None:
    """Expand groups of trading hours, defaulting to Monday through Friday."""
    text = session.translate(_REMOVE_SPACES)
    if text.lower() == "24x7":
        text = "0000-2400:1234567"
    days: list[list[_Hours]] = [[] for _ in range(7)]
    for group in text.split("|"):
        times, colon, weekdays = group.partition(":")
        if not colon:
            weekdays = "23456"
        if not re.fullmatch("[1-7]+", weekdays):
            return None
        for item in times.split(","):
            hours = _hours(item)
            if hours is None:
                return None
            for day in range(7):
                if str(day + 1) in weekdays:
                    days[day].append(hours)

    week: list[Part] = []
    for day, periods in enumerate(days):
        for period in periods:
            overnight = 0 < period.end <= period.start
            before = period.start_days_back or int(overnight and len(periods) == 1)
            until = period.end_days_back if period.start_days_back else before - int(overnight)
            start = (day - before) * DAY_MINUTES + period.start
            end = (day - until) * DAY_MINUTES + period.end
            if period.end == 0 and not period.start_days_back:
                end += DAY_MINUTES
            if not 0 < end - start <= WEEK_MINUTES:
                return None
            week.append(Part(start, end, period.early, period.late, day))
    return sorted(week, key=lambda part: part.from_)


def _day_of_date(value: int) -> int | None:
    if not isinstance(value, (int, float)) or not 10_000_000 <= value <= 99_999_999:
        return None
    if int(value) != value:
        return None
    year, rest = divmod(int(value), 10_000)
    month, day = divmod(rest, 100)
    try:
        actual = date(year, month, day)
    except ValueError:
        return None
    return (actual - _EPOCH.date()).days


class Market:
    """Trading hours on a market clock with a list of days off."""

    def __init__(
        self, parts: Sequence[Part], clock: Clock, holidays: Sequence[int] | None,
        corrections: Sequence[tuple[int, str]] | None = None,
    ) -> None:
        if not parts:
            raise ValueError("A market needs trading hours")
        self.parts = tuple(parts)
        self.clock = clock
        self._off = {day for value in holidays or () if (day := _day_of_date(value)) is not None}
        self._sessions = Counter(part.day for part in parts)
        self.holidays_unknown = holidays is None and len(self._sessions) < 7
        self._openings = Counter(part.from_ // DAY_MINUTES % 7 for part in parts)
        self._changes: dict[int, dict[int, list[Part]]] = {}
        self._session_counts: dict[int, int] = {}
        self._opening_counts: Counter[int] = Counter()
        for value, replacement in corrections or ():
            date_key = _day_of_date(value)
            if date_key is None:
                continue
            weekday = weekday_of(date_key)
            label = str(weekday + 1)
            groups = [part.split(":")[0] + ":" + label for part in replacement.split("|")]
            changed = read_session("|".join(groups))
            if changed:
                self._changes.setdefault(date_key - weekday, {})[weekday] = changed
                self._session_counts[date_key] = len(changed)
                self._off.discard(date_key)
        for sunday, changes in self._changes.items():
            for part in parts:
                if part.day in changes:
                    self._opening_counts[sunday + part.from_ // DAY_MINUTES] -= 1
            for group in changes.values():
                for part in group:
                    self._opening_counts[sunday + part.from_ // DAY_MINUTES] += 1
        self.rests = 1 in self.closed(1)

    def _parts_for(self, sunday: int) -> Sequence[Part]:
        changes = self._changes.get(sunday)
        if not changes:
            return self.parts
        parts = [part for part in self.parts if part.day not in changes]
        for group in changes.values():
            parts.extend(group)
        return sorted(parts, key=lambda part: part.from_)

    def _span(self, sunday: int, part: Part) -> Span | None:
        day = sunday + part.day
        begins = sunday + part.from_ // DAY_MINUTES
        ends = sunday + (part.to - 1) // DAY_MINUTES
        unsure = (
            begins != ends
            and self._session_counts.get(day, self._sessions[part.day]) > 1
            and not self._off.isdisjoint((day, begins, ends))
        )
        if day in self._off and not unsure:
            return None
        opens = self.clock.utc(sunday * DAY + part.from_ * MINUTE)
        closes = self.clock.utc(sunday * DAY + part.to * MINUTE)
        if closes <= opens:
            return None
        return Span(opens, closes, part.early * MINUTE, part.late * MINUTE, day, begins, unsure)

    def spans(self, moment: int) -> Iterator[Span]:
        """Yield sessions in order, starting far enough back to cover a nine-day lead."""
        today = self.clock.local(moment) // DAY
        sunday = today - weekday_of(today) - 14
        while True:
            for part in self._parts_for(sunday):
                span = self._span(sunday, part)
                if span is not None:
                    yield span
            sunday += 7

    def _expected(self, day: int, *, by_opening: bool) -> int:
        """Recount a split day when a clock change can have removed one session."""
        total = 0
        week = day - weekday_of(day)
        for sunday in range(week, week + (15 if by_opening else 1), 7):
            for part in self._parts_for(sunday):
                relative = part.from_ // DAY_MINUTES if by_opening else part.day
                if sunday + relative == day:
                    span = self._span(sunday, part)
                    if span is not None and not span.unsure:
                        total += 1
        return total

    def whole_days(self, empty: Sequence[Span]) -> int:
        """Count whole gaps by trading day and opening date, keeping the larger count."""
        return max(map(len, self._whole_dates(empty)))

    def _whole_dates(self, empty: Sequence[Span]) -> tuple[set[int], set[int]]:
        days = Counter(span.day for span in empty)
        starts = Counter(span.begins for span in empty)
        return (
            {day for day, count in days.items()
             if count >= self._session_counts.get(day, self._sessions[weekday_of(day)])
             or count >= self._expected(day, by_opening=False)},
            {day for day, count in starts.items()
             if count >= self._openings[weekday_of(day)] + self._opening_counts[day]
             or count >= self._expected(day, by_opening=True)},
        )

    def empty_sessions(self, empty: Sequence[Span]) -> dict[Span, int]:
        """Label sessions by the same whole dates that were counted in the report."""
        days, starts = self._whole_dates(empty)
        if len(days) >= len(starts):
            return {span: span.day for span in empty if span.day in days}
        return {span: span.begins for span in empty if span.begins in starts}

    def sessions_on(self, day: int) -> Iterator[Span]:
        """Actual sessions of this trading day, including any replacement hours."""
        weekday = weekday_of(day)
        sunday = day - weekday
        for part in self._parts_for(sunday):
            if part.day == weekday and (span := self._span(sunday, part)) is not None:
                yield span

    def corrected_hours(self) -> dict[int, tuple[int, int]]:
        """First opening and final close in UTC for each changed trading day."""
        result = {}
        for day in self._session_counts:
            spans = list(self.sessions_on(day))
            if spans:
                result[day] = min(span.opens for span in spans), max(span.closes for span in spans)
        return result

    def trades(self, day: int) -> bool:
        """A clock change can leave a scheduled day with no actual trading time."""
        if day in self._off:
            return False
        weekday = weekday_of(day)
        sunday = day - weekday
        for part in self._parts_for(sunday):
            if part.day == weekday:
                start = self.clock.utc(sunday * DAY + part.from_ * MINUTE)
                end = self.clock.utc(sunday * DAY + part.to * MINUTE)
                if start < end:
                    return True
        return False

    def opens_at(self, time: int) -> bool:
        """Distinguish a real opening at UTC midnight from an unadjusted date label."""
        local = self.clock.local(time)
        minute = minute_of_week(local)
        return any(part.from_ % WEEK_MINUTES == minute for part in self.parts)

    def closes_at(self, time: int) -> bool:
        """A closing print ends a real session without trading continuing then.

        A session can end in the next week or open up to nine days before its trading day.
        """
        local = self.clock.local(time)
        if local % MINUTE:
            return False
        day = local // DAY
        week = day - weekday_of(day)
        closing = False
        for sunday in range(week - 7, week + 15, 7):
            for part in self._parts_for(sunday):
                if not part.from_ // DAY_MINUTES <= day - sunday <= part.to // DAY_MINUTES:
                    continue
                span = self._span(sunday, part)
                if span is None:
                    continue
                if span.opens <= time < span.closes:
                    return False
                if span.closes == time:
                    closing = True
        return closing

    def day_of(self, time: int) -> int:
        """Only a midnight that is not a market opening names a UTC date."""
        if time % DAY == 0 and not self.opens_at(time):
            return time // DAY
        return self.trading_day(time)

    def trading_day(self, time: int) -> int:
        """Return the session date, or the local date outside the hours."""
        local = self.clock.local(time)
        minute = local // MINUTE
        position = minute_of_week(local)
        for part in self.parts:
            since = (position - part.from_) % WEEK_MINUTES
            if since < part.to - part.from_:
                begins = (minute - since) // DAY_MINUTES
                return begins + part.day - part.from_ // DAY_MINUTES
        return minute // DAY_MINUTES

    def closed(self, minutes: int) -> bytearray:
        """Mark starts of bars lying entirely outside regular and extended hours."""
        result = bytearray([1]) * WEEK_MINUTES
        for part in self.parts:
            first = part.from_ - part.early - minutes + 1
            length = part.to + part.late - first
            if length >= WEEK_MINUTES:
                return bytearray(WEEK_MINUTES)
            start = first % WEEK_MINUTES
            stop = min(start + length, WEEK_MINUTES)
            result[start:stop] = bytes(stop - start)
            if start + length > WEEK_MINUTES:
                remaining = start + length - WEEK_MINUTES
                result[:remaining] = bytes(remaining)
        return result


class Known(NamedTuple):
    """Facts kept separately from the decision whether the hours can be used."""

    timezone: str | None
    session: str | None
    mintick: float | None
    holidays: Sequence[int] | None


def _text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip(_SPACES) or None


def read_facts(facts: Facts | None) -> Known:
    """Keep nonempty names, positive finite steps and any given list of holidays."""
    if facts is None:
        return Known(None, None, None, None)
    step = facts.get("mintick")
    holidays = facts.get("session_holidays")
    return Known(
        _text(facts.get("timezone")),
        _text(facts.get("session")),
        whole(step)
        if isinstance(step, (float, int))
        and not isinstance(step, bool)
        and 0 < step <= sys.float_info.max
        else None,
        holidays if isinstance(holidays, (list, tuple)) else None,
    )


def hours_of(facts: Facts | None) -> dict[str, str] | None:
    """Give the reader a clock and a session only when both are usable."""
    zone, session, _, _ = read_facts(facts)
    if zone is None or session is None or not is_timezone(zone) or read_session(session) is None:
        return None
    return {"timezone": zone, "session": session}


BY_HOURS: tuple[Kind, ...] = (
    "missing_bars",
    "empty_days",
    "outside_hours",
    "odd_hour",
    "closing_times",
    "other_time_zone",
    "no_summer_time",
)


def without_hours(facts: Known) -> NotChecked:
    """Distinguish a missing market fact from one that cannot be understood."""
    needs: list[Need] = []
    lacks: list[str] = []
    if facts.timezone is None or not is_timezone(facts.timezone):
        needs.append("timezone")
        lacks.append(
            "the time zone (timezone)"
            if facts.timezone is None
            else "a time zone (timezone) that is known"
        )
    if facts.session is None or read_session(facts.session) is None:
        needs.append("session")
        lacks.append(
            "the trading hours (session)"
            if facts.session is None
            else "trading hours (session) that can be read"
        )
    verb = "weren't" if "session" in needs else "wasn't"
    return {
        "kinds": list(BY_HOURS),
        "needs": needs,
        "text": (
            "Which bars should be there, and whether the clock is right: "
            + " and ".join(lacks)
            + f" {verb} given."
        ),
    }

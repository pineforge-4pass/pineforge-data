"""Replay a bounded search for an actual opening in the requested interval."""

from calendar import monthrange
from datetime import UTC, datetime
from types import ModuleType
from typing import Any

from ._types import FetchError, Market

Question = dict[str, Any]
Replies = list[tuple[Question, dict[str, str], bytes]]
_DAY = 86_400_000
_HOUR = 3_600_000
_START = 1_420_070_400_000  # Coinbase Exchange began in January 2015.


class _Budget(Exception):
    """Continue with the ordinary download if discovery cannot finish."""


def _opening(rows: list[Any], width: int, step: int, question: Question) -> int | None:
    bad = FetchError("form", "Invalid candle in the first bar search.")
    if "limit" in question and len(rows) > question["limit"]:
        raise bad
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != width:
            raise bad
        value = row[0]
        if width == 6:
            if type(value) is not int:
                raise bad
            ms = value * 1000
        else:
            if (not isinstance(value, str) or len(value) > 15
                    or not value.isascii() or not value.isdigit()):
                raise bad
            ms = int(value)
        if ms in seen or not 0 <= ms < 253402300800000 or ms % step:
            raise bad
        if "b" in question:
            if not question.get("a", 0) <= ms < question["b"]:
                raise bad
        elif datetime.fromtimestamp(ms // 1000, UTC).day != 1:
            raise bad
        seen.add(ms)
    return min(seen, default=None)


def discover(
    source: ModuleType, market: Market, size: str, replies: Replies, width: int,
    start: int, month: Question | None = None,
) -> int | Question | None:
    """Coarse pages locate the search window; only a requested-size row can open it."""
    if size not in source.SIZES:
        raise FetchError("size", f"{source.TITLE} has no bars of {size}.")
    index = 0

    def ask(q: Question, step: int) -> int | Question | None:
        nonlocal index
        if index >= 32:
            raise _Budget
        if index == len(replies):
            return q
        actual, headers, body = replies[index]
        index += 1
        if actual != q:
            raise FetchError("form", "First bar reply belongs to another request.")
        rows = source._opening_rows(q, headers, body)
        return _opening(rows, width, step, q)

    def scan(interval: str, left: int, stop: int) -> int | Question | None:
        for page in source.pages(market, interval, left, stop):
            # Replay the exact last daily request if UTC midnight passed in flight.
            if (interval == "1d" and stop == tomorrow and index < len(replies)
                    and page.stop_ms == stop
                    and page.start_ms < stop - _DAY and replies[index][0].get("b") == stop - _DAY):
                page = next(source.pages(market, interval, page.start_ms, stop - _DAY))
            q = {"url": page.url, "tag": source.tag(market, page),
                 "a": page.start_ms, "b": page.stop_ms}
            # The empty prior-day probe can coincide with a forward page.
            if index and q == replies[0][0]:
                continue
            found = ask(q, source.SIZES[interval])
            if found is not None:
                return found
        return None

    step: int = source.SIZES[size]
    listed = market.first_ms // step * step if market.first_ms is not None else None
    tomorrow = (int(datetime.now(UTC).timestamp()) // 86400 + 1) * _DAY

    def backwards(month_query: Question) -> int | Question | None:
        if start:
            earlier = ask(source._before(market, size, start, True), step)
            if earlier is not None:
                return earlier if isinstance(earlier, dict) else None
        first_month = ask(month_query, _DAY)
        if isinstance(first_month, dict):
            return first_month
        if first_month is None:
            day = scan("1d", _START, tomorrow)
        else:
            right = first_month
            for _ in range(2):
                date = datetime.fromtimestamp(right // 1000, UTC)
                right += monthrange(date.year, date.month)[1] * _DAY
            day = scan("1d", first_month, right)
        if isinstance(day, dict):
            return day
        if day is None:
            if size == "1d" and first_month is None:
                raise FetchError("market", f"{source.TITLE} has no bars of {market.ticker} yet.")
            day = first_month if first_month is not None else listed
            if day is None:
                return None
            day = day // _DAY * _DAY
        stop = day + _DAY
        if step < 300_000:
            hour = scan("1h", day, stop)
            if isinstance(hour, dict):
                return hour
            if hour is not None:
                stop = hour + _HOUR
        candidate = None
        while stop:
            row = ask(source._before(market, size, stop, False), step)
            if isinstance(row, dict):
                return row
            if row is None:
                if candidate is not None:
                    return candidate
                # No requested-size row before this bound. Advance at most
                # one day; only a requested-size page can supply the opening.
                row = scan(size, stop, stop + _DAY)
                if isinstance(row, dict):
                    return row
                if row is None:
                    return listed
                return row if row >= start else None
            if row < start:
                return None
            candidate = stop = row
        return candidate

    def forward() -> int | Question | None:
        midnight = start // _DAY * _DAY
        if midnight:
            previous = scan("1d", max(0, midnight - 299 * _DAY), midnight)
            if previous is not None:
                return previous if isinstance(previous, dict) else None
        day = scan("1d", _START, tomorrow)
        if isinstance(day, dict):
            return day
        if day is None:
            if size == "1d":
                raise FetchError("market", f"{source.TITLE} has no bars of {market.ticker} yet.")
            return listed
        if size == "1d":
            return day
        hour = scan("1h", day - 12 * _DAY, day)
        if isinstance(hour, dict):
            return hour
        left = (hour // step * step if hour is not None else day) - _DAY
        return scan(size, left, day + _DAY)

    try:
        result = backwards(month) if month is not None else forward()
    except _Budget:
        result = listed
    if index != len(replies):
        raise FetchError("form", "Unexpected reply after the first bar.")
    return result

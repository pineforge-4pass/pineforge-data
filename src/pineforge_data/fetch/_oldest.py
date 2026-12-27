"""Replay a bounded search for an actual opening in the requested interval."""

from datetime import UTC, datetime
from types import ModuleType
from typing import Any

from ._types import FetchError, Market

Question = dict[str, Any]
Replies = list[tuple[Question, dict[str, str], bytes]]
_DAY = 86_400_000
_START = 1_420_070_400_000  # Coinbase Exchange began in January 2015.


def _opening(rows: list[Any], width: int, step: int, question: Question) -> int | None:
    bad = FetchError("form", "Invalid candle in the first bar search.")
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
        if "a" in question:
            if not question["a"] <= ms < question["b"]:
                raise bad
        elif datetime.fromtimestamp(ms // 1000, UTC).day != 1:
            raise bad
        seen.add(ms)
    return min(seen, default=None)


def discover(
    source: ModuleType, market: Market, size: str, replies: Replies, width: int,
    month: Question | None = None,
) -> int | Question | None:
    """Coarse pages locate the search window; only a requested-size row can open it."""
    if size not in source.SIZES:
        raise FetchError("size", f"{source.TITLE} has no bars of {size}.")
    index = 0

    def ask(q: Question, step: int) -> int | Question | None:
        nonlocal index
        if index == len(replies):
            return q
        actual, headers, body = replies[index]
        index += 1
        if actual != q:
            raise FetchError("form", "First bar reply belongs to another request.")
        rows = source._opening_rows(q, headers, body)
        return _opening(rows, width, step, q)

    def scan(interval: str, start: int, stop: int) -> int | Question | None:
        for page in source.pages(market, interval, start, stop):
            if index >= 32:
                return None
            # Replay the exact last daily request if UTC midnight passed in flight.
            if (interval == "1d" and index < len(replies) and page.stop_ms == stop
                    and page.start_ms < stop - _DAY and replies[index][0].get("b") == stop - _DAY):
                page = next(source.pages(market, interval, page.start_ms, stop - _DAY))
            q = {"url": page.url, "tag": source.tag(market, page),
                 "a": page.start_ms, "b": page.stop_ms}
            found = ask(q, source.SIZES[interval])
            if found is not None:
                return found
        return None

    step = source.SIZES[size]
    if market.first_ms is not None:
        start = market.first_ms // step * step
        result = scan(size, start, (start // _DAY + 1) * _DAY)
    else:
        first_month = ask(month, _DAY) if month else None
        if isinstance(first_month, dict):
            return first_month
        # Include a preceding missing partial month as well as a broken first day.
        start = max(0, first_month - 31 * _DAY) if first_month is not None else _START
        tomorrow = (int(datetime.now(UTC).timestamp()) // 86400 + 1) * _DAY
        day = scan("1d", start, tomorrow)
        if isinstance(day, dict):
            return day
        if day is None:
            # Empty days only establish the absence of *daily* bars. Other
            # intervals may have rows; leave their full requested span intact.
            if size == "1d" and first_month is None and index < 32:
                raise FetchError("market", f"{source.TITLE} has no bars of {market.ticker} yet.")
            return None
        if size == "1d":
            result = day
        else:
            # Several daily rows can be absent even inside an observed month.
            # At the question cap scan() leaves the ordinary download untrimmed.
            start = max(0, day - _DAY)
            if first_month is not None:
                start = min(start, first_month)
            result = scan(size, start, day + _DAY)
    if index != len(replies):
        raise FetchError("form", "Unexpected reply after the first bar.")
    return result

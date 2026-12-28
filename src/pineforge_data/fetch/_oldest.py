"""Locate the oldest available candle using only the requested interval."""

from types import ModuleType
from typing import Any

from ._types import FetchError, Market

Question = dict[str, Any]
Replies = list[tuple[Question, dict[str, str], bytes]]


class _UnusableCandle(Exception):
    """An invalid predecessor cannot prove that an interval is empty."""


def _stamps(rows: list[Any], width: int, step: int, question: Question) -> set[int]:
    if len(rows) > question["limit"]:
        raise _UnusableCandle
    seen: set[int] = set()
    for row in rows:
        if not isinstance(row, list) or len(row) != width:
            raise _UnusableCandle
        value = row[0]
        if (not isinstance(value, str) or len(value) > 15
                or not value.isascii() or not value.isdigit()):
            raise _UnusableCandle
        ms = int(value)
        if ms in seen or ms >= question["b"] or ms % step:
            raise _UnusableCandle
        seen.add(ms)
    return seen


def discover(
    source: ModuleType, market: Market, size: str, replies: Replies, width: int,
    start: int, end: int, exchange_ms: int | None,
) -> int | Question | None:
    """Replay predecessor questions. No row before lo; a known row at hi - step."""
    if size not in source.SIZES:
        raise FetchError("size", f"{source.TITLE} has no bars of {size}.")
    step: int = source.SIZES[size]
    if (type(start) is not int or type(end) is not int or not 0 <= start < end
            or end >= 253402300800000 or start % step or end % step):
        raise FetchError("form", "Expected whole bars in increasing UTC order.")
    index = 0

    def ask(stop: int, single: bool = True) -> set[int] | Question:
        nonlocal index
        q: Question = source._before(market, size, stop, single)
        if index == len(replies):
            return q
        actual, headers, body = replies[index]
        index += 1
        if actual != q:
            raise FetchError("form", "First bar reply belongs to another request.")
        return _stamps(source._opening_rows(q, headers, body), width, step, q)

    def search() -> int | Question | None:
        if start:
            earlier = ask(start)
            if isinstance(earlier, dict):
                return earlier
            if earlier:
                return None
        lo = start
        rows = ask(end)
        if isinstance(rows, dict):
            return rows
        if not rows:
            # A later candle can date the refusal, never extend the requested file.
            lo = end
            if exchange_ms is not None and exchange_ms // step * step > end:
                rows = ask(exchange_ms // step * step)
                if isinstance(rows, dict):
                    return rows
            if not rows:
                raise FetchError(
                    "option", f"{source.TITLE} has no bars of {market.ticker} on these days.",
                )
        latest = max(rows)
        if latest < lo:
            return None
        hi = latest + step
        limit: int = source._before(market, size, hi, False)["limit"]
        while hi - lo > limit * step:
            middle = lo + (hi - lo) // (2 * step) * step
            rows = ask(middle)
            if isinstance(rows, dict):
                return rows
            if not rows:
                lo = middle
            elif min(rows) < lo:
                return None
            else:
                hi = max(rows) + step

        page = ask(hi, False)
        if isinstance(page, dict):
            return page
        # A changed answer invalidates the proof, including the known upper row.
        if hi - step not in page or min(page) < lo:
            return None
        first = min(page)
        if first > lo:
            # A venue can silently cap the page and return only its newest rows.
            earlier = ask(first)
            if isinstance(earlier, dict):
                return earlier
            if earlier:
                return None
        return first

    try:
        result = search()
    except _UnusableCandle:
        result = None
    if index != len(replies):
        raise FetchError("form", "Unexpected reply after the first bar.")
    return result

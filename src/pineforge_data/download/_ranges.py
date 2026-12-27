"""Split a half-open interval of UTC milliseconds at month boundaries."""

from collections.abc import Iterator
from datetime import date, timedelta

DAY = 86_400_000
CALENDAR = ("1w", "1M")
_EPOCH = date(1970, 1, 1)
_END = ((date.max - _EPOCH).days + 1) * DAY


def period_ms(frame: str, start: int, stop: int) -> int:
    """Within one package, a month is one actual calendar month."""
    return 7 * DAY if frame == "1w" else stop - start


def months(start: int, stop: int, step: int, frame: str = "") -> Iterator[tuple[int, int]]:
    """Require a whole number of aligned bars, even in partial months."""
    if type(start) is not int or type(stop) is not int or not 0 <= start < stop < _END:
        raise ValueError("Expected an increasing range of UTC milliseconds from 1970 onward.")
    if start % step or stop % step:
        raise ValueError("Both ends of the range must fall on bar openings.")
    current = _EPOCH + timedelta(days=start // DAY)
    last = _EPOCH + timedelta(days=(stop - 1) // DAY)
    if frame in CALENDAR:
        end = _EPOCH + timedelta(days=stop // DAY)
        if start % DAY or stop % DAY:
            raise ValueError("Calendar bars must start at UTC midnight.")
        if frame == "1w" and (current.weekday() or end.weekday()):
            raise ValueError("Weeks must start on Monday.")
        if frame == "1M" and (current.day != 1 or end.day != 1):
            raise ValueError("Months must start on their first day.")
    while (current.year, current.month) != (last.year, last.month):
        if current.month == 12:
            current = date(current.year + 1, 1, 1)
        else:
            current = date(current.year, current.month + 1, 1)
        boundary = (current - _EPOCH).days * DAY
        if frame == "1w":
            # Keep a whole week with the month of its opening Monday.
            boundary += (-current.weekday() % 7) * DAY
            if boundary >= stop:
                break
        yield start, boundary
        start = boundary
    yield start, stop

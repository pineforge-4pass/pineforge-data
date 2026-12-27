"""Market identifiers and half-open UTC ranges for public data requests."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from email.utils import parsedate_to_datetime


@dataclass(frozen=True, slots=True)
class Market:
    """A listing with its native name and its chart name without the venue."""

    symbol: str
    ticker: str
    base: str
    quote: str
    kind: str
    price_step: str | None = None
    size_step: str | None = None
    first_ms: int | None = None
    stop_ms: int | None = None
    volume: str = "base"
    # Why the exchange's bars from before first_ms aren't used, where it has some.
    left_out: str | None = None


@dataclass(frozen=True, slots=True)
class Page:
    """One request and the part of its answer that the caller needs."""

    url: str
    start_ms: int
    stop_ms: int
    checksum_url: str | None = None


class FetchError(Exception):
    """A failure of a request, optionally with a minimum wait in seconds."""

    def __init__(
        self, code: str, message: str, *, wait: float | None = None,
        restart_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.wait = wait
        self.restart_seconds = restart_seconds


@dataclass(frozen=True, slots=True)
class ListingFault:
    symbol: str
    ticker: str
    fault: str


def catalogue(
    rows: Iterable[object], key: str, ticker: Callable[[str], str],
    read: Callable[[dict[str, object]], Market | None],
    *, partial: bool = False,
) -> list[Market | ListingFault]:
    """Keep faults local to named instruments. No duplicate can win by order."""
    items: dict[str, Market | ListingFault] = {}
    failure: FetchError | None = None
    for row in rows:
        item: Market | ListingFault | None
        try:
            if not isinstance(row, dict):
                raise FetchError("form", "Expected a market record.")
            item = read(row)
        except FetchError as error:
            failure = error
            symbol = row.get(key) if isinstance(row, dict) else None
            if not isinstance(symbol, str) or not symbol.strip():
                continue
            chart = ticker(symbol)
            if not chart.strip():
                continue
            item = ListingFault(symbol, chart, str(error))
        if item is None:
            continue
        if item.ticker in items:
            failure = FetchError("form", f"Duplicate market: {item.ticker}.")
            item = ListingFault(item.symbol, item.ticker, str(failure))
        items[item.ticker] = item
    # For a part of a catalogue the caller checks usability across all of it.
    if failure and not partial and not any(isinstance(entry, Market) for entry in items.values()):
        raise failure
    return list(items.values())


def retry_after(headers: dict[str, str], venue: str) -> int | None:
    """Keep all native delay seconds exact. The queue handles HTTP dates."""
    if "retry-after" not in headers:
        return None
    delay = headers["retry-after"].strip()
    if delay.isascii() and delay.isdigit():
        digits = delay.lstrip("0") or "0"
        if len(digits) <= 20:
            seconds = int(digits)
            if seconds < 2**64:
                return seconds
    else:
        try:
            parsedate_to_datetime(delay)
        except (ValueError, OverflowError, TypeError):
            pass
        else:
            return None
    raise FetchError("form", f"{venue} asked us to wait, but not until when.")


def checked_pages(
    pages: Iterable[Page], start_ms: int, stop_ms: int, step_ms: int
) -> Iterator[Page]:
    """Reject missing or repeated requests before treating any silence as missing bars."""
    if step_ms <= 0 or start_ms >= stop_ms or (stop_ms - start_ms) % step_ms:
        raise FetchError("form", "The requested range must contain whole bars.")
    cursor = start_ms
    for page in pages:
        if (
            type(page.start_ms) is not int
            or type(page.stop_ms) is not int
            or page.start_ms != cursor
            or not cursor < page.stop_ms <= stop_ms
            or (page.stop_ms - cursor) % step_ms
        ):
            raise FetchError("form", "A page does not match the requested range of bars.")
        yield page
        cursor = page.stop_ms
    if cursor != stop_ms:
        raise FetchError("form", "The requests do not cover the whole range of bars.")

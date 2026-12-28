"""Completed bars for US shares and continuously traded coin pairs."""

import re
import time
from collections.abc import AsyncIterator, Iterator
from decimal import localcontext
from itertools import groupby
from urllib.parse import urlencode

from ._coins import TICKER, Coin, coin_name, coins
from ._month import Month
from ._ranges import CALENDAR, DAY, months, period_ms
from ._request import Refusal, Request, get
from ._stocks import Listing, _Bar, bars, listings

_ROOT = "https://api.massive.com"
_TICKERS = _ROOT + "/v3/reference/tickers"
_TICKER = re.compile(r"[A-Za-z0-9][A-Za-z0-9.\-]{0,31}")
_CURSOR = re.compile(r"cursor=(?:[A-Za-z0-9_+=/\-]|%[0-9A-Fa-f]{2})+")
_STEPS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}
_PER_MINUTE = 5
_LIMIT = 50_000
_WINDOW = 28 * DAY
# Massive adds late trades to a share's minute for a quarter of an hour after its end.
# It names no such time for coins, so their bars wait just as long.
_LATE = 15 * 60_000
# It takes cancelled and corrected trades out by the morning after the session. Behind a
# weekend with a holiday that morning is days away, so a whole week can still change.
_OPEN = 7 * DAY
# A wall clock set to the wrong zone can be more than a day ahead.
_RECENT = 2 * DAY
# While a computer sleeps its running clock stands still, and the one on its wall goes on.
# When they have parted by more than this, Massive is asked for the time again.
_SLEPT = 60_000


def _clocks() -> tuple[int, int]:
    """Read the computer's running clock and the one on its wall, in milliseconds."""
    return time.monotonic_ns() // 1_000_000, time.time_ns() // 1_000_000


def _server_time(value: object, now: int) -> int | None:
    """Read a zoned RFC 3339 time. Use the wall clock only to reject distant dates."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    match = re.fullmatch(
        r"(\d{4})-(\d\d)-(\d\d)[Tt]([01]\d|2[0-3]):([0-5]\d):([0-5]\d)"
        r"(?:\.(\d+))?(?:[Zz]|([+-])([01]\d|2[0-3]):([0-5]\d))", value, re.ASCII,
    )
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, sign, zh, zm = match.groups("0")
    offset = (int(zh) * 60 + int(zm)) * 60_000 * (-1 if sign == "-" else 1)
    within_day = ((int(hour) * 60 + int(minute)) * 60 + int(second)) * 1000
    within_day += int((fraction + "000")[:3])
    # Match the stated date in its own zone, independent of the machine's zone.
    today = (now + offset) // DAY
    for date in range(today - 2, today + 3):
        if time.gmtime(date * 86400)[:3] == (int(year), int(month), int(day)):
            stamp = date * DAY + within_day - offset
            return stamp if abs(stamp - now) <= _RECENT else None
    return None


def _step(kind: str, symbol: str, timeframe: str) -> int:
    pattern = TICKER if kind == "spot" else _TICKER
    if (kind not in ("stock", "spot") or not isinstance(symbol, str)
            or not pattern.fullmatch(symbol)):
        raise Refusal("invalid_request")
    if kind == "spot" and timeframe in ("1d", *CALENDAR):
        return DAY
    if not isinstance(timeframe, str) or timeframe not in _STEPS:
        raise Refusal("invalid_request")
    return _STEPS[timeframe]


def _months(start: int, stop: int, step: int, frame: str) -> Iterator[tuple[int, int]]:
    try:
        yield from months(start, stop, step, frame)
    except ValueError:
        raise Refusal("invalid_request") from None


def _combine(days: list[_Bar], start: int, step: int, result: Month) -> None:
    """Fold daily trades only after every page arrived; never emit an empty period."""
    for opening, group in groupby(days, key=lambda row: start + (row[0] - start) // step * step):
        rows = list(group)
        with localcontext() as context:
            # Keep even the least significant fractional volume alongside the largest.
            context.prec = (max(row[5].adjusted() for row in rows)
                            - min(int(row[5].as_tuple().exponent) for row in rows) + 4)
            volume = sum((row[5] for row in rows[1:]), rows[0][5])
        result.add(opening, rows[0][1], max(row[2] for row in rows),
                   min(row[3] for row in rows), rows[-1][4], volume)


def _continuation(value: object, url: str, seen: set[str]) -> str:
    if not isinstance(value, str) or len(value) > 8192:
        raise Refusal("bad_response")
    path, _, query = value.partition("?")
    if not _CURSOR.fullmatch(query) or value in seen:
        raise Refusal("bad_response")
    current = url.partition("?")[0]
    if current == _TICKERS:
        if path != current:
            raise Refusal("bad_response")
    else:
        prefix, start, last = current.rsplit("/", 2)
        parts = path.rsplit("/", 2)
        if (len(parts) != 3 or parts[0] != prefix or parts[2] != last
                or not re.fullmatch(r"[0-9]{1,15}", parts[1])
                or not int(start) <= int(parts[1]) <= int(last)):
            raise Refusal("bad_response")
    seen.add(value)
    return value


class Massive:
    """Read shares and coins. The caller supplies authentication and pacing."""

    def __init__(self, request: Request) -> None:
        self._request = request
        self._tried_clock = False
        # The time that Massive told, and the computer's two clocks at that moment.
        self._told: tuple[int, int, int] | None = None

    async def _clock(self, sent: tuple[int, int], now: int, stop: int) -> int | None:
        """Return the time at Massive when a question for prices went out."""
        if self._told is not None:
            running, wall = _clocks()
            if abs((running - self._told[1]) - (wall - self._told[2])) > _SLEPT:
                self._tried_clock, self._told = False, None
        if not self._tried_clock and stop > now - _RECENT:
            self._tried_clock = True
            try:
                reply, _ = await get(self._request, _ROOT + "/v1/marketstatus/now", _PER_MINUTE)
            except Refusal as error:
                if error.code == "rate_limit":
                    self._tried_clock = False
                    raise
                return None
            if isinstance(reply, dict):
                running, wall = _clocks()
                stamp = _server_time(reply.get("serverTime"), wall)
                if stamp is not None:
                    self._told = stamp, running, wall
        if self._told is None:
            return None
        stamp, running, wall = self._told
        # Prices are as old as the question for them, even if the computer slept
        # over the answer. So the clock counts that says the earlier time.
        return stamp + min(sent[0] - running, sent[1] - wall)

    async def _pages(
        self, url: str, *, now: int = 0, stop: int = 0, most: int | None = None,
    ) -> AsyncIterator[tuple[str, dict[str, object], int | None]]:
        seen: set[str] = set()  # one for each page that came before this one
        while most is None or len(seen) < most:
            sent = _clocks()
            reply, source_time = await get(self._request, url, _PER_MINUTE, decimal=True)
            if not isinstance(reply, dict):
                raise Refusal("bad_response")
            if stop and source_time is None:
                source_time = await self._clock(sent, now, stop)
            yield url, reply, source_time
            if "next_url" not in reply:
                return
            url = _continuation(reply["next_url"], url, seen)

    async def markets(
        self, search: str, *, exact: bool = False, pages: int | None = None,
    ) -> list[Listing]:
        """Find what is traded on US exchanges, by ticker or name: shares, funds, receipts.

        A page has up to 1,000 of them and is one question; `pages` ends behind so many.
        """
        if not isinstance(search, str) or (
                pages is not None and (type(pages) is not int or pages < 1)):
            raise Refusal("invalid_request")
        params = {
            "market": "stocks", "active": "true", "limit": "1000",
            "order": "asc", "sort": "ticker",
        }
        if search:
            params["ticker" if exact else "search"] = search
        stocks: list[Listing] = []
        async for _, reply, _ in self._pages(_TICKERS + "?" + urlencode(params), most=pages):
            try:
                stocks.extend(listings(reply))
            except ValueError:
                raise Refusal("bad_response") from None
        return stocks

    async def coin(self, name: str, *, historical: bool = False) -> Coin:
        """Resolve one exact pair without guessing where the quote currency begins."""
        ticker, base = coin_name(name)
        params = {"ticker": ticker, "market": "crypto", "active": "true", "limit": "1000"}
        matches: list[Coin] = []
        for active in (True, False):
            params["active"] = str(active).lower()
            empty = True
            async for _, reply, _ in self._pages(_TICKERS + "?" + urlencode(params)):
                try:
                    matches.extend(coins(reply, ticker, active=active))
                except ValueError:
                    raise Refusal("bad_response") from None
                if reply.get("results"):
                    empty = False
            # A conflicting row is not evidence that this ticker is inactive.
            if not historical or not empty:
                break
        if len(matches) > 1:
            raise Refusal("ambiguous_market")
        if not matches or (base and base != matches[0]["base"]):
            raise Refusal("unknown_market")
        return matches[0]

    @staticmethod
    async def reckon(
        kind: str, symbol: str, timeframe: str, from_ms: int, to_ms: int
    ) -> dict[str, int | None]:
        """Estimate the scans before any requests. A continuation can add a request."""
        step = _step(kind, symbol, timeframe)
        questions = count = 0
        for start, stop in _months(from_ms, to_ms, step, timeframe):
            count += 1
            questions += (stop - start + _WINDOW - 1) // _WINDOW
        if to_ms > time.time_ns() // 1_000_000 - _RECENT:
            questions += 1
        maximum = (to_ms - from_ms) // step
        return {
            "first_day": None, "months": count, "questions": questions,
            "seconds": 60 * questions // _PER_MINUTE, "per_minute": _PER_MINUTE,
            "concurrency": 1, "bytes": maximum * 128 + questions * 256,
            "csv_bytes": maximum * 80 + count * 37,
        }

    async def month(
        self, kind: str, symbol: str, timeframe: str, from_ms: int, to_ms: int
    ) -> tuple[bytes, dict[str, object]]:
        """Read completed bars in one UTC month or part of one. Never fill quiet periods."""
        step = _step(kind, symbol, timeframe)
        if next(_months(from_ms, to_ms, step, timeframe))[1] != to_ms:
            raise Refusal("invalid_request")
        now = time.time_ns() // 1_000_000
        end = to_ms
        local_end = now // step * step
        calendar = timeframe in CALENDAR
        if local_end + _RECENT <= from_ms or (calendar and local_end < to_ms):
            raise Refusal("invalid_request")
        span = {3_600_000: "1/hour", DAY: "1/day"}.get(step, f"{step // 60_000}/minute")
        adjusted = kind == "stock"
        query = f"adjusted={str(adjusted).lower()}&sort=asc&limit={_LIMIT}"
        base = f"{_ROOT}/v2/aggs/ticker/{symbol}/range/{span}"
        width = period_ms(timeframe, from_ms, end) if calendar else step
        result = Month(from_ms, width, None)

        def boundary(moment: int) -> int:
            # Weeks start on Monday, not at a multiple of seven epoch days.
            return from_ms + (moment - from_ms) // width * width

        # A later page can give an earlier cutoff. Keep at most a month of
        # original rows until the final boundary is known, even for empty pages.
        rows: list[_Bar] = []
        settled = end
        uncertain: int | None = None
        start = from_ms
        while start < end:
            stop = min(start + _WINDOW, end)
            # Ask only to the apparent present. If the machine is slow, the
            # source can prove a further stretch; read it before claiming it.
            if start < local_end:
                stop = min(stop, local_end)
            elif start == from_ms:
                # Even the first bar may look future-dated on a slow machine.
                stop = min(stop, local_end + _RECENT)
            url = f"{base}/{start}/{stop - 1}?{query}"
            async for page_url, reply, source_time in self._pages(url, now=now, stop=stop):
                try:
                    page = bars(reply, symbol, adjusted)
                except ValueError:
                    raise Refusal("bad_response") from None
                queries = reply.get("queryCount")
                if type(queries) is not int or (queries >= _LIMIT and "next_url" not in reply):
                    raise Refusal("bad_response")
                clock = now if source_time is None else source_time
                if clock - _OPEN < stop:
                    # Corrections can still come, so the caller reads these again.
                    settled = min(settled, boundary(clock - _OPEN))
                if source_time is None:
                    if stop >= local_end:
                        end = min(end, local_end)
                elif source_time - _LATE < stop or stop == local_end:
                    end = min(end, boundary(source_time - _LATE))
                if source_time is None or reply["status"] == "DELAYED":
                    # Massive's clock takes the place of the computer's, which can be a day ahead.
                    proven = now - DAY if source_time is None else source_time - 3_600_000
                    if stop > proven:
                        uncertain = proven if uncertain is None else min(uncertain, proven)
                page_start = int(page_url.partition("?")[0].rsplit("/", 2)[1])
                for bar in page:
                    if bar[0] % step or not page_start - step <= bar[0] <= stop:
                        raise Refusal("quality")
                    if not start <= bar[0] < stop:
                        continue
                    if rows and bar[0] <= rows[-1][0]:
                        raise Refusal("quality")
                    rows.append(bar)
            start = stop
        if uncertain is not None:
            # A later trade can prove more even if the final page is quiet.
            witness = max(uncertain, rows[-1][0] - _LATE if rows else from_ms)
            end = min(end, boundary(witness))
        if end <= from_ms:
            raise Refusal("delayed")
        while rows and rows[-1][0] >= end:
            rows.pop()
        facts: dict[str, object] = {
            "source": "massive", "kind": kind, "symbol": symbol, "timeframe": timeframe,
            "from_ms": from_ms, "to_ms": to_ms, "adjusted": adjusted,
        }
        if calendar:
            _combine(rows, from_ms, width, result)
            facts.update(first_trade_day_ms=rows[0][0] if rows else None,
                         last_trade_day_ms=rows[-1][0] if rows else None)
        else:
            for bar in rows:
                result.add(*bar)
        if kind == "spot":
            facts.update(
                volume_unit="coins", gaps_reason="no_trade",
                market={"timezone": "UTC", "session": "24x7", "mintick": None},
            )
        else:
            facts.update(
                volume_unit="shares",
                market={"timezone": "America/New_York", "session": None, "mintick": None},
            )
        return result.finish(end, settled, facts)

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

    async def _pages(self, url: str) -> AsyncIterator[tuple[str, dict[str, object], int | None]]:
        seen: set[str] = set()
        while True:
            reply, source_time = await get(self._request, url, _PER_MINUTE, decimal=True)
            if not isinstance(reply, dict):
                raise Refusal("bad_response")
            yield url, reply, source_time
            if "next_url" not in reply:
                return
            url = _continuation(reply["next_url"], url, seen)

    async def markets(self, search: str, *, exact: bool = False) -> list[Listing]:
        """Find active US common stocks by ticker or company name."""
        if not isinstance(search, str):
            raise Refusal("invalid_request")
        params = {
            "market": "stocks", "type": "CS", "active": "true", "limit": "1000",
            "order": "asc", "sort": "ticker",
        }
        if search:
            params["ticker" if exact else "search"] = search
        stocks: list[Listing] = []
        async for _, reply, _ in self._pages(_TICKERS + "?" + urlencode(params)):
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
        end = min(to_ms, now // step * step)
        calendar = timeframe in CALENDAR
        if end <= from_ms or (calendar and end < to_ms):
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
        uncertain = False
        for start in range(from_ms, end, _WINDOW):
            if start >= end:
                break
            stop = min(start + _WINDOW, end)
            url = f"{base}/{start}/{stop - 1}?{query}"
            async for page_url, reply, source_time in self._pages(url):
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
                if source_time is not None and source_time - _LATE < stop:
                    end = min(end, boundary(source_time - _LATE))
                if (source_time is None or reply["status"] == "DELAYED") and stop > now - DAY:
                    uncertain = True
                page_start = int(page_url.partition("?")[0].rsplit("/", 2)[1])
                for bar in page:
                    if bar[0] % step or not page_start - step <= bar[0] <= stop:
                        raise Refusal("quality")
                    if not start <= bar[0] < stop:
                        continue
                    if rows and bar[0] <= rows[-1][0]:
                        raise Refusal("quality")
                    rows.append(bar)
        if uncertain:
            # Only an actual later opening proves the preceding bars are over.
            # A quiet tail, even on a separate page, proves nothing by itself.
            witness = max(now - DAY, rows[-1][0] - _LATE if rows else from_ms)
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

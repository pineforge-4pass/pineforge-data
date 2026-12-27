"""Write an ordered month one page at a time without filling pauses."""

from decimal import Decimal, InvalidOperation
from io import BytesIO
from math import isfinite

from ..coverage import _coverage
from ._request import Refusal


class Month:
    """A private buffer, returned to the caller only after all pages have arrived."""

    def __init__(self, start: int, step: int, tick: str | None) -> None:
        self.start = start
        self.step = step
        self.tick = Decimal(tick) if tick is not None else None
        if self.tick is not None and not (0 < float(self.tick) < float("inf")):
            raise Refusal("bad_response")
        self.cursor = start
        self.gaps: list[list[int]] = []
        self.first: int | None = None
        self.last: int | None = None
        self.rows = 0
        self._gap_ms = 0
        self._second_ms = 0
        self._after_ms: int | None = None
        self.csv = BytesIO()
        self.csv.write(b"timestamp,open,high,low,close,volume\n")

    def _gap(self, until: int) -> None:
        if self.cursor < until:
            self.gaps.append([self.cursor, until])

    def add(
        self, at: int, opening: Decimal, high: Decimal, low: Decimal, close: Decimal,
        volume: Decimal,
    ) -> None:
        """Check original decimals before writing them in ordinary decimal notation."""
        if at < self.cursor or low > min(opening, close) or high < max(opening, close):
            raise Refusal("quality")
        if not isfinite(float(high)) or float(low) <= 0 or not isfinite(float(volume)):
            raise Refusal("quality")
        if self.tick is not None:
            try:
                if any(price % self.tick for price in (opening, high, low, close)):
                    raise Refusal("quality")
            except InvalidOperation:
                raise Refusal("quality") from None
        self._gap(at)
        if self.first is None:
            self.first = at
        elif at - self.cursor > self._gap_ms:
            self._second_ms = self._gap_ms
            self._gap_ms, self._after_ms = at - self.cursor, self.last
        elif at - self.cursor > self._second_ms:
            self._second_ms = at - self.cursor
        self.rows += 1
        self.last = at
        self.cursor = at + self.step
        line = f"{at},{opening:f},{high:f},{low:f},{close:f},{volume:f}\n"
        self.csv.write(line.encode("ascii"))

    def finish(
        self, stop: int, settled: int, facts: dict[str, object]
    ) -> tuple[bytes, dict[str, object]]:
        """End the month at ``stop``. Bars from ``settled`` on can still change.

        ``settled`` may lie before the month: in its first week, nothing in it has settled.
        """
        self._gap(stop)
        coverage = _coverage(
            rows=self.rows, first_ms=self.first, last_ms=self.last,
            gap_ms=self._gap_ms, after_ms=self._after_ms, timeframe_ms=self.step,
            second_ms=self._second_ms,
            start_ms=self.start, end_ms=stop, closes=facts.get("kind") == "stock",
        )
        return self.csv.getvalue(), {
            **facts,
            "rows": self.rows,
            "first_ms": self.first,
            "last_ms": self.last,
            "longest_gap_bars": coverage.longest_gap_bars,
            "longest_gap_after_ms": coverage.longest_gap_after_ms,
            "warning": coverage.warning,
            "covered_through_ms": stop,
            "settled_through_ms": min(settled, stop),
            "gaps": self.gaps,
        }

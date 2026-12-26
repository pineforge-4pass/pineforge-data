"""Compare each move with nearby moves, and daily volumes with their neighbours."""

from __future__ import annotations

import math
import sys
from bisect import bisect_left, bisect_right
from collections import deque
from functools import cmp_to_key
from typing import NamedTuple

from ._bars import DAY, LIMIT, Bars, Rows, Size, Spot, Spots, impossible, usual
from ._ticks import Grid
from .numbers import js_round
from .report import Values


def unsafe_splits(rows: Rows, splits: Spots, grid: Grid) -> set[int]:
    """Test each cut on this file, including duplicate rows and prices below zero.

    Rounding a positive ratio is monotone on either side of zero. Only the
    nearest price on each side can establish that a nonzero price would vanish.
    """
    cuts: list[int] = []
    for spot in splits.listed:
        assert spot.start is not None
        cuts.append(spot.start)
    positive = [math.inf] * len(cuts)
    negative = [-math.inf] * len(cuts)
    for row, time in enumerate(rows.times):
        position = bisect_right(cuts, time)
        if position == len(cuts):
            continue
        for price in rows.prices[4 * row : 4 * row + 4]:
            if 0 < price < positive[position]:
                positive[position] = price
            elif negative[position] < price < 0:
                negative[position] = price
    blocked = set()
    above, below = math.inf, -math.inf
    for index, spot in enumerate(splits.listed):
        above = min(above, positive[index])
        below = max(below, negative[index])
        assert spot.ratio is not None
        by, times = map(int, spot.ratio.split(":"))
        if any(math.isfinite(value) and grid.price(value, times, by) == 0
               for value in (above, below)):
            blocked.add(index)
    return blocked


def _distance(price: float, basis: float) -> float:
    if price == basis:
        return 0.0
    if price <= 0 or basis <= 0 or price / basis == 0:
        return math.inf
    return abs(math.log(price / basis))


def _percent(price: float, basis: float) -> float | None:
    if not basis:
        return None
    change = (price / basis - 1) * 1000
    return js_round(change) / 10 if math.isfinite(change) else None


def _middle(numbers: list[float]) -> float:
    return sorted(numbers)[len(numbers) // 2]


class _Measure:
    """Judge the first hundred moves together, then use recent groups of a hundred."""

    def __init__(self) -> None:
        self.moves: list[float] = []
        self.absolute: list[float] = []
        self.recent: list[float] = []
        self.steps: list[float] = []
        self.typical = self.floor = 0.0
        self.pending: list[tuple[float, float, int, Spots, Spot]] = []

    def add(self, move: float, difference: float) -> None:
        if not difference:
            return
        self.moves.append(move)
        self.absolute.append(difference)
        if len(self.moves) == 100:
            self._update()

    def _update(self) -> None:
        self.recent = [*self.recent[-49:], _middle(self.moves)]
        self.steps = [*self.steps[-4:], _middle(self.absolute)]
        self.moves.clear()
        self.absolute.clear()
        self.typical = max(_middle(self.recent), _middle(self.recent[-5:]))
        self.floor = _middle(self.steps)
        for pending in self.pending:
            self.judge(*pending)
        self.pending.clear()

    def unusual(self, move: float, price: float, times: int) -> bool:
        return not self.recent or move > times * max(self.typical, self.floor / price / 2)

    def judge(self, move: float, price: float, times: int, target: Spots, spot: Spot) -> None:
        if not self.recent:
            self.pending.append((move, price, times, target, spot))
        elif self.unusual(move, price, times):
            target.add(spot)

    def finish(self) -> None:
        if not self.recent and len(self.moves) >= 5:
            self._update()


class _Bar(NamedTuple):
    line: int | None
    time: int
    opening: float
    high: float
    low: float
    close: float
    volume: float

    def move(self, price: float) -> float:
        return max(_distance(self.high, price), _distance(self.low, price))


class Course:
    """A rolling seven-bar window distinguishes a reversal from a lasting change."""

    def __init__(self, bars: Bars) -> None:
        self.jumps, self.splits, self.still = Spots(), Spots(), Spots()
        self._ordinary, self._overnight = _Measure(), _Measure()
        self._reversed = bars.descending
        self._flat: Spot | None = None
        self._stretches: list[Spot] = []
        self._short = self._negative = 0
        self._dips = Spots()
        self._dip: Spot | None = None
        self._low = self._basis = 0.0
        self._window: list[_Bar] = []
        self._pause = math.inf
        if not bars.ordered:
            return
        rows = bars.rows
        start: list[_Bar] = []
        count = 0
        indices = range(len(bars.times))
        for index in reversed(indices) if self._reversed else iter(indices):
            row = bars.row(index)
            offset = row * 4
            opening, high, low, close = rows.prices[offset : offset + 4]
            if not rows.below and 0 in (opening, high, low, close):
                continue
            if impossible(opening, high, low, close):
                continue
            bar = _Bar(
                bars.line(index), bars.times[index], opening, high, low, close, rows.volumes[row]
            )
            count += 1
            if count <= 101:
                start.append(bar)
                if count == 101:
                    self._begin(start)
            else:
                self._push(bar)
        if count < 101:
            self._begin(start)
        for remaining in (3, 2, 1):
            self._look(remaining - 1 if self._reversed else len(self._window) - remaining)
        self._end_stretch()
        self._ordinary.finish()
        self._overnight.finish()
        if not self._overnight.recent and self._ordinary.recent:
            for move, price, times, target, spot in self._overnight.pending:
                if target is self.splits:
                    assert spot.start is not None
                    row = bars.row(bisect_left(bars.times, spot.start))
                    opening = rows.prices[4 * row]
                    self._ordinary.judge(move, max(price, opening), times, target, spot)
        if self._negative < 3:
            self.jumps.count += self._dips.count
            self.jumps.places += self._dips.places
            self.jumps.listed.extend(self._dips.listed)
        for places in (self.jumps, self.splits):
            places.listed.sort(key=lambda spot: spot.start or 0)
            places.listed = places.listed[-LIMIT:] if self._reversed else places.listed[:LIMIT]
        long = sum(spot.count for spot in self._stretches)
        often = self._short / max(1, count - long)
        least = 10.0
        if 0 < often < 1:
            least = max(least, -3 * math.log(100 * count) / math.log(often))
        for spot in sorted(self._stretches, key=lambda item: item.start or 0):
            if spot.count >= least:
                self.still.add(spot)

    def _begin(self, bars: list[_Bar]) -> None:
        self._pause = 1.5 * usual([bar.time for bar in bars])[0]
        for bar in bars:
            self._push(bar)
        bars.clear()

    def _push(self, bar: _Bar) -> None:
        window = self._window
        if self._reversed:
            window.insert(0, bar)
            self._look(3)
            if len(window) > 6:
                window.pop()
        else:
            window.append(bar)
            self._look(len(window) - 4)
            if len(window) > 6:
                window.pop(0)

    def _look(self, index: int) -> None:
        window = self._window
        if not 0 < index < len(window):
            return
        before, bar = window[index - 1], window[index]
        self._follow(before, bar)
        if self._reversed:
            self._sink(bar, before)
        else:
            self._sink(before, bar)
        basis = before.close
        move = bar.move(basis)
        measure = self._overnight if bar.time - before.time > self._pause else self._ordinary
        measure.add(move, max(bar.high - basis, basis - bar.low))
        if basis <= 0 or bar.low <= 0 or not measure.unusual(move, basis, 10):
            return
        tail = window[index + 1 :]
        away = 0
        if tail and tail[0].move(basis) * 4 <= move:
            away = 1
        elif (
            len(tail) >= 2 and tail[1].move(basis) * 4 <= move
            and _distance(tail[0].close, basis) * 2 >= move
        ):
            away = 2
        if away and all(tail[pos].move(tail[pos - 1].close) * 4 <= move
                        for pos in range(away, len(tail))):
            far = bar.high if _distance(bar.high, basis) >= _distance(bar.low, basis) else bar.low
            spot = Spot(bar.line, bar.time, window[index + away - 1].time, away,
                        percent=_percent(far, basis))
            times = 10 if _distance(bar.close, basis) * 2 >= move else 20
            measure.judge(move, basis, times, self.jumps, spot)
        change = bar.opening / basis
        if change <= 0 or index < 3 or len(window) < index + 3:
            return
        factor = max(change, 1 / change)
        if not math.isfinite(factor):
            return
        ratio = js_round(factor)
        step = math.log(ratio)
        if ratio < 2 or abs(_distance(bar.opening, basis) - step) > 0.03:
            return
        for pos in range(index - 3, index + 3):
            if _distance(window[pos].close, basis if pos < index else bar.opening) * 4 > step:
                return
        split = Spot(bar.line, bar.time, bar.time, percent=_percent(bar.opening, basis),
                     ratio=f"{ratio}:1" if change < 1 else f"1:{ratio}")
        measure.judge(step, basis, 10, self.splits, split)

    def _sink(self, last: _Bar, bar: _Bar) -> None:
        if bar.close < 0 and bar.low < bar.high:
            self._negative += 1
        if bar.low > 0:
            if self._dip:
                basis = bar.close if self._reversed else self._basis
                self._dip.percent = _percent(self._low, basis)
                self._dips.add(self._dip)
                self._dip = None
        elif self._dip:
            self._low = min(self._low, bar.low)
            self._dip.count += 1
            if self._reversed:
                self._dip.line, self._dip.start = bar.line, bar.time
            else:
                self._dip.end = bar.time
        elif last.low > 0:
            self._dip = Spot(bar.line, bar.time, bar.time)
            self._low, self._basis = bar.low, last.close

    def _follow(self, before: _Bar, bar: _Bar) -> None:
        if not (
            bar.high == bar.low == before.high == before.low
            and (math.isnan(bar.volume) or not bar.volume or bar.volume == before.volume)
        ):
            self._end_stretch()
            return
        if self._flat is None:
            self._flat = Spot(before.line, before.time, bar.time)
        self._flat.count += 1
        if self._reversed:
            self._flat.line, self._flat.start = before.line, before.time
        else:
            self._flat.end = bar.time

    def _end_stretch(self) -> None:
        if self._flat:
            if self._flat.count >= 10:
                self._stretches.append(self._flat)
            else:
                self._short += self._flat.count - 1
            self._flat = None


_TOLERANCE = 4 * sys.float_info.epsilon
_Change = tuple[int, int, float, str]


def _strongest(left: _Change, right: _Change) -> int:
    """Choose the earlier change when rounding alone can account for the difference."""
    if abs(left[2] - right[2]) <= _TOLERANCE * max(left[2], right[2]):
        return left[0] - right[0]
    return -1 if left[2] > right[2] else 1


def _measured(factor: float) -> int:
    unit: int = 10 ** (math.floor(math.log10(factor)) - 1)
    return js_round(factor / unit) * unit


def _volume_factor(factor: float) -> int:
    power: int = 10 ** js_round(math.log10(factor))
    margin = _TOLERANCE * factor
    if power / 2 + margin < factor and factor + margin < 2 * power:
        return power
    return _measured(factor)


def volume_changes(bars: Bars, size: Size | None) -> tuple[Spots, Values]:
    """A single busy day is not a change in what volume counts."""
    groups: deque[tuple[int, float]] = deque(maxlen=20)
    candidates: list[_Change] = []
    separate = size is not None and size.unit in ("W", "M")
    times = bars.times
    volumes = bars.rows.volumes
    traded_days = 0

    end = 0
    while end < len(times):
        first = end
        end += 1
        if not separate:
            tomorrow = (times[first] // DAY + 1) * DAY
            while end < len(times) and times[end] < tomorrow:
                end += 1
        total = correction = 0.0
        positions = range(end - 1, first - 1, -1) if bars.descending else range(first, end)
        for pos in positions:
            amount = volumes[bars.row(pos)]
            add = (0.0 if math.isnan(amount) else amount) - correction
            combined = total + add
            correction = (combined - total) - add
            total = combined
        if total <= 0 or not math.isfinite(total):
            continue
        traded_days += 1
        groups.append((first, total))
        if len(groups) < 20:
            continue
        values = [entry[1] for entry in groups]
        low, high = values[:10], values[10:]
        larger = "behind"
        if low[0] > high[0]:
            low, high, larger = high, low, "before"
        if min(high) < 20 * (1 - _TOLERANCE) * max(low):
            continue
        factor = sorted(high)[5] / sorted(low)[5]
        if not math.isfinite(factor):
            continue
        index = groups[10][0]
        candidates.append((traded_days, index, factor, larger))
    spots = Spots()
    if not candidates:
        return spots, {}
    excluded: set[int] = set()
    changes = []
    for candidate in sorted(candidates, key=cmp_to_key(_strongest)):
        day = candidate[0]
        if day not in excluded:
            changes.append(candidate)
            excluded.update(range(day - 9, day + 10))
    changes.sort()
    for number, (_, index, change, direction) in enumerate(changes):
        end = changes[number + 1][1] if number + 1 < len(changes) else len(times)
        amount = _volume_factor(change)
        ratio = f"{amount}:1" if direction == "behind" else f"1:{amount}"
        spots.add(Spot(
            bars.line(index), times[index], times[end - 1], end - index,
            ratio=ratio, measured=_measured(change),
        ))
    _, _, factor, larger = changes[0]
    return spots, {"times": _volume_factor(factor), "larger": larger}

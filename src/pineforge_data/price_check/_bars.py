"""Bar lengths, compact columns and the places shown in a report."""

from __future__ import annotations

import math
import re
from array import array
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from struct import pack, unpack
from typing import NamedTuple

from .numbers import js_round, whole
from .report import Column, Place, Row, iso_of

MINUTE = 60_000
DAY = 1440 * MINUTE
WEEK = 7 * DAY
MONTH = 2_629_800_000
LIMIT = 20
PRICES: tuple[Column, ...] = ("open", "high", "low", "close")
UNITS = {"S": (1000, 59), "": (MINUTE, 1440), "D": (DAY, 365), "W": (WEEK, 52), "M": (MONTH, 12)}


class Size(NamedTuple):
    name: str
    unit: str
    multiple: int
    ms: int


def _size(unit: str, count: int) -> Size | None:
    length, maximum = UNITS[unit]
    if not 1 <= count <= maximum:
        return None
    name = unit if length >= DAY and count == 1 else f"{count}{unit}"
    return Size(name, unit, count, length * count)


def _duration(ms: int) -> Size | None:
    unit = "S" if ms < MINUTE else "" if ms % DAY else "D" if ms % WEEK else "W"
    count, remainder = divmod(ms, UNITS[unit][0])
    return None if remainder else _size(unit, count)


def size_named(name: str | None) -> Size | None:
    if not isinstance(name, str):
        return None
    match = re.fullmatch(r"([1-9][0-9]{0,3})?([SDWM]?)", name.strip())
    if not match or not match[0]:
        return None
    unit, count = match[2], int(match[1] or 1)
    if unit in ("S", "D"):
        return _duration(count * UNITS[unit][0])
    return _size(unit, count)


def usual(times: Sequence[int]) -> tuple[int, Counter[int]]:
    counts = Counter(abs(right - left) for left, right in pairwise(times))
    return min(counts, key=lambda ms: (-counts[ms], ms), default=0), counts


def size_from(times: Sequence[int]) -> Size | None:
    ms, counts = usual(times)
    most = counts[ms]
    rest = counts[DAY - ms]
    if not most or (ms < DAY // 2 and rest and rest + 1 >= most):
        return None
    if 0 < ms < DAY and any(
        ms < gap < DAY and gap % ms and frequency * 2 >= most
        for gap, frequency in counts.items()
    ):
        return None
    if ms <= DAY // 2 or ms == DAY:
        return _duration(ms)
    days, remainder = divmod(ms, DAY)
    if remainder:
        return None
    if (most >= 6 and most * 10 >= 9 * (len(times) - 1)) or (days % 7 == 0 and days < 28):
        return _duration(ms)
    months = js_round(ms / MONTH)
    if days > 28 and abs(ms - months * MONTH) <= 2 * DAY:
        return _size("M", months)
    return None


@dataclass(slots=True)
class Spot:
    line: int | None
    start: int | None
    end: int | None
    count: int = 1
    column: Column | None = None
    percent: float | None = None
    ratio: str | None = None
    measured: int | None = None

    def place(self) -> Place:
        result: Place = {
            "line": self.line,
            "from": iso_of(self.start) if self.start is not None else None,
            "to": iso_of(self.end) if self.end is not None else None,
            "count": self.count,
        }
        if self.column is not None:
            result["column"] = self.column
        if self.percent is not None:
            result["percent"] = whole(self.percent)
        if self.ratio is not None:
            result["ratio"] = self.ratio
        if self.measured is not None:
            result["measured"] = self.measured
        return result


class Spots:
    """Keep totals for every occurrence but examples only for the first twenty runs."""

    def __init__(self) -> None:
        self.count = self.places = self.longest = 0
        self.listed: list[Spot] = []
        self._last: dict[str | None, tuple[int, Spot]] = {}

    def add(self, spot: Spot) -> None:
        self.count += spot.count
        self.places += 1
        self.longest = max(self.longest, spot.count)
        if self.places <= LIMIT:
            self.listed.append(spot)

    def next(
        self, index: int | None, line: int | None, time: int | None, column: Column | None = None,
    ) -> None:
        previous = self._last.get(column)
        if previous and index == previous[0] + 1:
            spot = previous[1]
            spot.end = time
            spot.count += 1
            self.count += 1
            self.longest = max(self.longest, spot.count)
        else:
            spot = Spot(line, time, time, column=column)
            self.add(spot)
        if index is not None:
            self._last[column] = index, spot


def impossible(opening: float, high: float, low: float, close: float) -> bool:
    return low > min(opening, close) or high < max(opening, close)


def _on_step(price: float, step: float) -> bool:
    units = price / step
    if not math.isfinite(units):
        return False
    nearest = js_round(units)
    if abs(units - nearest) <= 1e-6 + abs(units) * 1e-15:
        return True
    try:
        rounded = unpack("f", pack("f", nearest * step))[0]
        return bool(unpack("f", pack("f", price))[0] == price == rounded)
    except OverflowError:
        return False


class Rows:
    """Retain the inputs needed for another market, not the row dictionaries."""

    def __init__(self) -> None:
        self.times = array("q")
        self.lines = array("q")
        self.prices = array("d")
        self.volumes = array("d")
        self.impossible = Spots()
        self.negative = Spots()
        self.no_volume = Spots()
        self.zero_volume = Spots()
        self.zero_price = Spots()
        self.below = False
        self.latest = -1
        self.rising = True

    def line(self, index: int) -> int | None:
        value = self.lines[index]
        return None if value < 0 else value

    def push(self, bar: Row) -> None:
        line, time, volume = bar["line"], bar["time"], bar["volume"]
        index = len(self.times)
        self.times.append(time)
        self.lines.append(-1 if line is None else line)
        prices = bar["open"], bar["high"], bar["low"], bar["close"]
        self.prices.extend(prices)
        self.volumes.append(math.nan if volume is None else volume)
        if volume is None:
            self.no_volume.next(index, line, time, "volume")
        elif volume == 0:
            self.zero_volume.next(index, line, time, "volume")
        elif volume < 0:
            self.negative.next(index, line, time, "volume")
        if impossible(*prices):
            self.impossible.next(index, line, time)
        if 0 in prices:
            self.zero_price.next(index, line, time)
        if time <= self.latest:
            self.rising = False
        self.latest = max(time, self.latest)
        self.below |= min(prices) < 0

    def same(self, index: int, first: int) -> bool:
        one, other = self.volumes[index], self.volumes[first]
        return (one == other or (math.isnan(one) and math.isnan(other))) and (
            self.prices[index * 4 : index * 4 + 4] == self.prices[first * 4 : first * 4 + 4]
        )

    def beside_step(self, step: float) -> tuple[Spots, int, bool]:
        spots = Spots()
        groups = bytearray((len(self.times) + 19) // 20)
        skip = not self.below and self.zero_price.count > 0
        bars = 0
        for row, time in enumerate(self.times):
            start = 4 * row
            if skip and 0 in self.prices[start : start + 4]:
                continue
            for column, name in enumerate(PRICES):
                if not _on_step(self.prices[start + column], step):
                    spots.next(row, self.line(row), time, name)
                    groups[bars // 20] += 1
            bars += 1
        last = max(0, (bars + 19) // 20 - 2)
        fits = bool(bars and (groups[0] < min(20, bars) or sum(groups[last:]) < bars - 20 * last))
        return spots, 4 * bars, fits


def _duplicate_places(rows: Rows, duplicates: bytearray) -> Spots:
    """Merge intersecting time ranges before sampling the first places in file order.

    Each run of extra rows starts in its own slot. Sweep by opening time but keep
    each union in its earliest file slot, even if that run starts later in time.
    """
    firsts = array("I")
    starts = array("q")
    ends = array("q")
    counts = array("I")
    for row, duplicate in enumerate(duplicates):
        if not duplicate:
            continue
        time = rows.times[row]
        if row and duplicates[row - 1]:
            starts[-1] = min(starts[-1], time)
            ends[-1] = max(ends[-1], time)
            counts[-1] += 1
        else:
            firsts.append(row)
            starts.append(time)
            ends.append(time)
            counts.append(1)

    active: int | None = None
    for run in sorted(range(len(starts)), key=starts.__getitem__):
        if active is None or starts[run] > ends[active]:
            active = run
            continue
        keep, drop = min(active, run), max(active, run)
        starts[keep] = starts[active]
        ends[keep] = max(ends[active], ends[run])
        counts[keep] += counts[drop]
        counts[drop] = 0
        active = keep

    places = Spots()
    for run, count in enumerate(counts):
        if count:
            places.add(Spot(rows.line(firsts[run]), starts[run], ends[run], count))
    return places


class Bars:
    """Chronological index, with the first occurrence of each timestamp."""

    def __init__(self, rows: Rows) -> None:
        self.rows = rows
        self.times = rows.times
        self.back = Spots()
        self.doubles = Spots()
        self.same = 0
        self.ordered = True
        self.descending = False
        self.duplicates = bytearray()
        self.order: array[int] | None = None
        if rows.rising:
            return
        self.order = array("I")
        self.times = array("q")
        self.duplicates = bytearray(len(rows.times))
        for row in sorted(range(len(rows.times)), key=rows.times.__getitem__):
            time = rows.times[row]
            if self.times and time == self.times[-1]:
                self.duplicates[row] = 1
                self.same += rows.same(row, self.order[-1])
            else:
                self.times.append(time)
                self.order.append(row)
        if len(self.times) < len(rows.times):
            self.doubles = _duplicate_places(rows, self.duplicates)
        last = -1
        for row, time in enumerate(rows.times):
            if not self.duplicates[row] and time < last:
                self.back.next(row, rows.line(row), time)
            last = max(last, time)
        self.descending = bool(self.back.count) and all(
            left > right for left, right in pairwise(self.order)
        )
        self.ordered = not self.back.count or self.descending

    def row(self, index: int) -> int:
        return index if self.order is None else self.order[index]

    def line(self, index: int) -> int | None:
        return self.rows.line(self.row(index))

    def behind(self, index: int) -> int | None:
        line = self.line(index)
        before = self.line(index - 1) if index else None
        return line if line is None or before is None else max(line, before)

    def all(self, column: Column | None = None) -> Spots:
        spots = Spots()
        if self.times:
            spots.add(Spot(self.line(0), self.times[0], self.times[-1], len(self.times), column))
        return spots


def changes(bars: Bars) -> tuple[Size, Size, Spots] | None:
    """Look at overlapping intervals so a short change cannot fall between samples."""
    times = bars.times
    distances = len(times) - 1
    length = max(20, min(100, distances // 4))
    if distances < length * 2:
        return None
    spots = Spots()
    before = current = after = None
    first = seen = 0
    strays = length // 50
    for position in range(0, distances, length // 2):
        start = min(position, distances - length)
        sample = times[start : start + length + 1]
        size = size_from(sample)
        if size is None:
            continue
        short = own = 0
        for left, right in pairwise(sample):
            if right - left < 0.9 * size.ms:
                short += 1
            elif right - left < 1.1 * size.ms:
                own += 1
        if own * 2 < length or short > strays:
            continue
        if current is None:
            before = current = size
        if size != current:
            if size.ms < current.ms:
                turn = seen
                while turn < distances and times[turn + 1] - times[turn] >= 0.9 * current.ms:
                    turn += 1
            else:
                turn = start + strays + 1
                while turn > 0 and times[turn] - times[turn - 1] >= 0.9 * size.ms:
                    turn -= 1
            if current != before:
                spots.add(Spot(bars.line(first), times[first], times[turn - 1], turn - first))
                after = after or current
            first, current = turn, size
        seen = start
    if current and current != before:
        spots.add(Spot(bars.line(first), times[first], times[-1], len(times) - first))
        after = after or current
    return (before, after, spots) if before and after else None

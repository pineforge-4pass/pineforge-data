"""Index dense stretches of openings without allocating a row for each one."""

from __future__ import annotations

from array import array
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from itertools import repeat
from typing import NotRequired, TypedDict, overload

from ._bars import DAY


class Where(TypedDict):
    at: Sequence[int]
    day: Sequence[int]
    count: int
    kept: int
    decimals: NotRequired[int]


def size(seq: Sequence[int]) -> int:
    """Read the Python count directly: len() must fit in a native signed index."""
    return seq.__len__()


@dataclass
class Column(Sequence[int]):
    """Keep scattered values in arrays and long progressions as (first, step)."""

    _code: str
    _ends: list[int] = field(default_factory=list)
    _parts: list[array[int] | tuple[int, int]] = field(default_factory=list)

    def __len__(self) -> int:
        return self._ends[-1] if self._ends else 0

    def __bool__(self) -> bool:
        return size(self) != 0

    def extend(self, first: int, step: int, count: int) -> None:
        if count >= 64:
            self._parts.append((first, step))
            self._ends.append(size(self) + count)
            return
        if not self._parts or not isinstance(self._parts[-1], array):
            self._parts.append(array(self._code))
            self._ends.append(size(self))
        part = self._parts[-1]
        assert isinstance(part, array)
        if count == 1:
            part.append(first)
        elif step:
            part.extend(range(first, first + count * step, step))
        else:
            part.extend(repeat(first, count))
        self._ends[-1] += count

    def values(self) -> Sequence[int]:
        if len(self._parts) == 1 and isinstance(self._parts[0], array):
            return self._parts[0]
        return self if self._parts else array(self._code)

    @overload
    def __getitem__(self, index: int) -> int: ...

    @overload
    def __getitem__(self, index: slice) -> array[int]: ...

    def __getitem__(self, index: int | slice) -> int | array[int]:
        total = size(self)
        if isinstance(index, slice):
            return array(self._code, (self[pos] for pos in range(*index.indices(total))))
        if index < 0:
            index += total
        if not 0 <= index < total:
            raise IndexError(index)
        number = bisect_right(self._ends, index)
        offset = index - (self._ends[number - 1] if number else 0)
        part = self._parts[number]
        return part[offset] if isinstance(part, array) else part[0] + part[1] * offset

    def __reversed__(self) -> Iterator[int]:
        return (self[index] for index in range(size(self) - 1, -1, -1))

    def __iter__(self) -> Iterator[int]:
        start = 0
        for stop, part in zip(self._ends, self._parts, strict=True):
            if isinstance(part, array):
                yield from part
            else:
                first, step = part
                if step:
                    yield from range(first, first + (stop - start) * step, step)
                else:
                    yield from repeat(first, stop - start)
            start = stop


class Locations:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self._at = Column("q")
        self._day = Column("i")
        self._kept = 0

    @property
    def result(self) -> Where:
        return {
            "at": self._at.values(), "day": self._day.values(),
            "count": size(self._at), "kept": self._kept,
        }

    def add(self, kind: str, time: int, day: int, keep: bool = False) -> None:
        if self.kind == kind:
            if keep:
                self._kept += 1
            else:
                self.run(time, 1, 0, day)

    def run(self, first: int, count: int, step: int, day: int) -> None:
        self._at.extend(first, step, count)
        self._day.extend(day, 0, count)

    def utc(self, first: int, count: int, step: int) -> None:
        """Without market hours the day changes at midnight, even mid-gap."""
        self._at.extend(first, step, count)
        while count:
            day = first // DAY
            length = min(count, ((day + 1) * DAY - first + step - 1) // step)
            self._day.extend(day, 0, length)
            first += length * step
            count -= length

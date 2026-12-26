"""Check bars in file order, then assess them against one or more markets."""

from __future__ import annotations

import math
from collections.abc import Mapping
from enum import Enum
from typing import NamedTuple

from ._bars import DAY, MINUTE, Bars, Rows, Size, Spots, changes, size_from, size_named
from ._clock import explain
from ._moves import Course, unsafe_splits, volume_changes
from ._openings import Locations, Where
from ._ticks import Grid, file_decimals
from ._walk import (
    cut_short,
    gaps,
    odd_hour,
    shifted,
    summer,
    walk_days,
    walk_hours,
)
from .hours import BY_HOURS, Clock, Known, Market, hours_of, read_facts, read_session, without_hours
from .report import (
    GRADES,
    KINDS,
    NOTES,
    ORDER,
    Column,
    Data,
    Facts,
    Fault,
    Finding,
    Grade,
    Kind,
    NotChecked,
    Report,
    Row,
    Values,
    Verdict,
    clock_sentence,
    iso_of,
    reason_of,
    sentence_of,
    summary_of,
)

_END = 4_102_444_800_000


class _Default(Enum):
    INITIAL = 0


class _Refusal(NamedTuple):
    kind: Kind
    text: str | None


def _nonfinite(bar: Row) -> Column | None:
    if math.isfinite(bar["open"] + bar["high"] + bar["low"] + bar["close"]):
        return None
    if not math.isfinite(bar["open"]):
        return "open"
    if not math.isfinite(bar["high"]):
        return "high"
    if not math.isfinite(bar["low"]):
        return "low"
    return None if math.isfinite(bar["close"]) else "close"


def _refusal(bar: Row, last: float) -> _Refusal | None:
    price = _nonfinite(bar)
    if price:
        return _Refusal("number", f"{price} must be finite")
    volume = bar["volume"]
    if volume is not None and (volume < 0 or volume == math.inf):
        return _Refusal(
            "volume_negative", "volume must be non-negative finite or NaN (unavailable)"
        )
    if bar["low"] > min(bar["open"], bar["close"]):
        return _Refusal("impossible_bar", "low must not exceed open or close")
    if bar["high"] < max(bar["open"], bar["close"]):
        return _Refusal("impossible_bar", "high must not be below open or close")
    if not bar["time"] > last:
        return _Refusal("times_back", "timestamp must be strictly increasing")
    return None


class _Engine:
    """Remember the first rejection, including lines only the backtest reader accepts."""

    def __init__(self) -> None:
        self.failure: _Refusal | None = None
        self.index = -1
        self.count = 0
        self.first = math.nan
        self.last = -math.inf
        self.lost: list[Kind] = []

    def accept(self, bar: Row, index: int, later: bool, lost: list[Kind]) -> None:
        if self.failure:
            return
        found = _refusal(bar, self.last)
        if found:
            backward = found.kind == "times_back"
            faults = self.lost if backward and later else lost
            kind = next((item for item in faults if (item == "number") != backward),
                        faults[0] if faults else found.kind)
            self.failure = _Refusal(kind, f"bar[{self.count}].{found.text}")
            self.index = index
            return
        if not self.count:
            self.first = bar["time"]
        self.count += 1
        self.last = bar["time"]
        self.lost = lost

    def end(self, bars: Bars) -> _Refusal | None:
        if self.failure:
            if (self.failure.kind == "times_back" and self.index >= 0 and bars.duplicates
                    and bars.duplicates[self.index]):
                return _Refusal("doubles", self.failure.text)
            return self.failure
        if self.first < -62_135_596_800_000 or self.last >= 253_402_300_800_000:
            return _Refusal("time_range", None)
        return None


class _Results:
    def __init__(self, refusal: _Refusal | None, gaps: str | None, prices: str | None) -> None:
        self.findings: list[Finding] = []
        self.unchecked: list[NotChecked] = []
        self.refusal = refusal
        self.gaps, self.prices = gaps, prices

    def tell(
        self, kind: Kind, spots: Spots, of: int | None = None, values: Values | None = None,
        grade: Grade | None = None, *, no_rule: bool = False, blocked: set[int] | None = None,
    ) -> None:
        if not spots.count:
            return
        own = dict(values or {})
        if reason := reason_of(kind, self.gaps, self.prices):
            grade, own["reason"] = "note", reason
        stretches = kind in ("long_gaps", "still", "volume_unit")
        count = spots.places if stretches else spots.count
        finding: Finding = {
            "kind": kind,
            "no_rule": True,
            "grade": grade or KINDS[kind]["grade"],
            "count": count,
            "of": of,
            "places": [spot.place() for spot in spots.listed],
            "more_places": spots.places - len(spots.listed),
            "values": own,
            "text": sentence_of(kind, count, of, own),
        }
        if blocked and len(blocked) < len(spots.listed):
            for index in blocked:
                finding["places"][index]["no_rule"] = True
        elif blocked:
            no_rule = True
        if not no_rule:
            del finding["no_rule"]
        if self.refusal and self.refusal.kind == kind and self.refusal.text is not None:
            finding["engine"] = self.refusal.text
        self.findings.append(finding)

    def skip(self, kinds: list[Kind], text: str) -> None:
        self.unchecked.append({"kinds": kinds, "needs": ["readable_file"], "text": text})

    def report(self, data: Data, facts: Known) -> Report:
        self.findings.sort(
            key=lambda item: (GRADES.index(item["grade"]), ORDER.index(item["kind"]))
        )
        grade = self.findings[0]["grade"] if self.findings else "note"
        verdict: Verdict = "clean" if grade == "note" else grade
        return {
            "report": "price-check/1",
            "verdict": verdict,
            "summary": summary_of(data, data["bar"], verdict, self.findings),
            "data": data,
            "facts": {
                "timezone": facts.timezone[:64] if facts.timezone else None,
                "session": facts.session[:200] if facts.session else None,
                "mintick": facts.mintick,
                "session_holidays": len(facts.holidays) if facts.holidays is not None else None,
            },
            "findings": self.findings,
            "not_checked": self.unchecked,
        }


def _compare(
    result: _Results, bars: Bars, size: Size | None, market: Market, where: Locations | None
) -> None:
    count = len(bars.times)
    if size and size.ms >= DAY and odd_hour(bars, market):
        result.tell("odd_hour", bars.all(), count)
    if size and size.unit in ("W", "M"):
        if bars.ordered:
            missing = gaps(bars, size, "missing_bars", where, market)
            result.tell(
                "missing_bars", missing, count + missing.count, {"longest": missing.longest},
                no_rule=missing.no_rule,
            )
        return
    if not bars.ordered and where and where.kind != "outside_hours":
        where = None
    daily = size is not None and size.unit == "D"
    step = size.ms if size and not daily else 0
    grid, correction, decisive = explain(bars, market, step)
    walk = (walk_days(bars, size.multiple, market, where) if size and daily
            else walk_hours(bars, step, market, where, grid))
    if bars.ordered:
        result.tell("missing_bars", walk.missing, walk.inside + walk.missing.count,
                    {"longest": walk.missing.longest})
        result.tell("empty_days", walk.empty, walk.days)
    result.tell("outside_hours", walk.outside, count)
    if daily or step >= DAY:
        return
    if correction:
        kind: Kind = "no_summer_time" if correction.seasonal else (
            "closing_times" if correction.closing else "other_time_zone"
        )
        evidence: Values = {
            "openings_now": correction.original.matches, "openings_moved": correction.proof.matches,
        }
        if not correction.seasonal:
            for key, outside in (("inside_now", walk.outside.count),
                                 ("inside_moved", correction.proof.outside)):
                tenths = (count - outside) * 1000 // count
                evidence[key] = tenths / 10 if tenths % 10 else tenths // 10
        if kind == "other_time_zone":
            evidence["move_minutes"] = correction.move // MINUTE
            if correction.summer is not None:
                evidence["move_minutes_summer"] = correction.summer // MINUTE
        if correction.either or 0 < walk.at_close == walk.outside.count:
            evidence["either_way"] = True
        affected = correction.affected
        short = correction.closing and correction.proof.short
        if short:
            details: Values = {key: evidence[key] for key in ("inside_now", "inside_moved")}
            regular = all((part.to - part.from_) * MINUTE % step == 0 for part in market.parts)
            result.tell(kind, affected, count, details, no_rule=regular)
            return
        result.tell(kind, affected, count, evidence)
        first = affected.listed[0]
        assert first.start is not None and first.end is not None
        result.findings[-1]["text"] = clock_sentence(
            kind, affected.count, count, evidence,
            move=(correction.move or correction.summer or 0) // MINUTE,
            first=first.start, last=first.end, places=affected.places,
            holes=correction.proof.holes + correction.proof.missing, missing=walk.missing.count,
        )
        return
    if decisive:
        return
    unset, _ = summer(bars, market)
    result.tell("no_summer_time", unset, count, no_rule=True)
    shift = shifted(bars, market, step, walk, bool(unset.count))
    if shift:
        result.tell(shift[0], bars.all(), count, shift[1], no_rule=True)


class PriceCheck:
    """Feed rows and reader faults in file order. Ask for a report once or for several markets."""

    def __init__(
        self, *, facts: Facts | None = None, bar: str | None = None, gaps: str | None = None,
        prices: str | None = None, asked: Mapping[str, int | None] | None = None,
    ) -> None:
        self._facts = facts
        self._last_facts = facts
        self._size = size_named(bar)
        self._gaps, self._prices = gaps, prices
        self._asked = dict(asked) if asked else {}
        start, end = self._asked.get("from"), self._asked.get("to")
        for edge in (start, end):
            if edge is not None and (
                isinstance(edge, bool) or not isinstance(edge, int) or not 0 <= edge <= _END
            ):
                raise ValueError("asked needs whole milliseconds from 1970 to 2100 UTC")
        if start is not None and end is not None and start >= end:
            raise ValueError("The start of the asked period must be earlier than its end")
        self._rows = Rows()
        self._bars: Bars | None = None
        self._changes: tuple[Size, Size, Spots] | None = None
        self._course: Course | None = None
        self._decimals: int | None = None
        self._volume: tuple[Spots, Values] | None = None
        self._faults: dict[Kind, tuple[Spots, Values]] = {}
        self._unfinished: int | None = None
        self._said: _Refusal | None = None
        self._lost: list[Kind] = []
        self._line: int | None = None
        self._engine = _Engine()

    def _accepting(self) -> None:
        if self._bars is not None:
            raise ValueError("The check has ended. Start a new check to add more rows.")

    def fault(self, fault: Fault) -> None:
        """Record a problem or a note from the reader."""
        self._accepting()
        kind, line = fault["kind"], fault["line"]
        if kind not in self._faults:
            self._faults[kind] = Spots(), fault.get("values", {})
        self._faults[kind][0].next(line, line, None, fault["column"])
        if kind == "last_bar":
            self._unfinished = len(self._rows.times)
        if kind in NOTES:
            return
        if "engine" in fault and fault["engine"] is None:
            if self._line != line:
                self._line, self._lost = line, []
            self._lost.append(kind)
        elif self._said is None:
            self._said = _Refusal(kind, fault.get("engine"))

    def read(self, bar: Row) -> None:
        """Supply the numbers the backtest reader accepted on a faulty line."""
        self._accepting()
        self._engine.accept(bar, -1, False, self._lost)
        self._line, self._lost = None, []

    def row(self, bar: Row) -> None:
        """Accept a single opening time, four prices and an optional volume."""
        self._accepting()
        volume = bar["volume"]
        column = _nonfinite(bar)
        if column is None and volume is not None and math.isinf(volume):
            column = "volume"
        valid = 0 <= bar["time"] < _END
        if column or not valid:
            if column:
                self.fault(
                    {"kind": "number", "line": bar["line"], "column": column, "engine": None}
                )
            if not valid:
                self.fault(
                    {"kind": "time_range", "line": bar["line"], "column": None, "engine": None}
                )
            self.read(bar)
            return
        if volume is not None and math.isnan(volume):
            bar = {**bar, "volume": None}
        rows = self._rows
        self._engine.accept(bar, len(rows.times), bar["time"] > rows.latest, [])
        rows.push(bar)

    def end(self, facts: Facts | _Default | None = _Default.INITIAL) -> Report:
        """Return the report. Passing None explicitly clears the original facts."""
        report = self._assess(facts, None)
        self._last_facts = self._facts if isinstance(facts, _Default) else facts
        return report

    def where(self, kind: str, facts: Facts | _Default | None = _Default.INITIAL) -> Where:
        """Return all affected openings, including those beyond the report examples.

        Use result["count"] for the number of entries in each of "at" and "day".
        It excludes "kept" and can exceed the platform limit for len().
        """
        if self._bars is None:
            raise ValueError("Ask for a report before its locations.")
        if kind not in ("missing_bars", "empty_days", "outside_hours", "long_gaps"):
            raise ValueError("This finding does not describe openings.")
        locations = Locations(kind)
        report = self._assess(self._last_facts if isinstance(facts, _Default) else facts, locations)
        result = locations.result
        if kind != "outside_hours" and report["facts"]["mintick"] is None:
            result["decimals"] = self._precision()
        return result

    def _precision(self) -> int:
        if self._decimals is None:
            self._decimals = file_decimals(self._rows.prices)
        return self._decimals

    def _assess(self, by: Facts | _Default | None, where: Locations | None) -> Report:
        given = self._facts if isinstance(by, _Default) else by
        facts = read_facts(given or {})
        hours = hours_of(given)
        rows = self._rows
        if self._bars is None:
            self._bars = Bars(rows)
            self._size = self._size or size_from(self._bars.times[:101])
            if self._bars.ordered:
                self._changes = changes(self._bars)
        bars = self._bars
        count, total = len(bars.times), len(rows.times)
        result = _Results(self._said or self._engine.end(bars), self._gaps, self._prices)
        for kind, (spots, values) in self._faults.items():
            if kind == "dates_only":
                result.tell(kind, bars.all(spots.listed[0].column), count,
                            {"opens": "session" if hours else "midnight_utc"},
                            "note" if hours else "look")
            elif kind in ("days_moved", "closings_moved", "day_unclear"):
                result.tell(kind, bars.all(), count, values)
            elif kind == "last_bar" and self._unfinished is not None:
                stale = spots.count > 1 or (
                    self._unfinished < total and rows.times[self._unfinished] != rows.latest
                )
                result.tell(kind, spots, values=values, no_rule=stale)
            else:
                result.tell(kind, spots, values=values)
        result.tell("doubles", bars.doubles, total,
                    {"same": bars.same, "different": bars.doubles.count - bars.same})
        result.tell("times_back", bars.back, total)
        result.tell("impossible_bar", rows.impossible, total)
        result.tell("volume_negative", rows.negative, total)
        if not count or "question" in self._faults:
            why = ("none of them could be read" if not count else
                   "the file isn't read any further than its question")
            remaining = list(ORDER[ORDER.index("bar_size_unclear") :])
            result.skip(remaining, f"The bars themselves: {why}.")
        else:
            market = None
            if hours:
                parts = read_session(hours["session"])
                if parts:
                    corrections = given.get("session_corrections") if given else None
                    market = Market(parts, Clock(hours["timezone"]), facts.holidays, corrections)
            self._calendar(result, bars, facts, market, where)
            self._prices_and_volume(result, bars, facts)
        data: Data = {
            "rows": total,
            "bar": self._size.name if self._size else None,
            "first": iso_of(bars.times[0]) if count else None,
            "last": iso_of(bars.times[-1]) if count else None,
            "volume": rows.no_volume.count < total,
        }
        return result.report(data, facts)

    def _calendar(
        self, result: _Results, bars: Bars, facts: Known,
        market: Market | None, where: Locations | None,
    ) -> None:
        count = len(bars.times)
        size = self._size
        if size is None:
            result.tell("bar_size_unclear", bars.all(), count)
        mixed = False
        if self._changes:
            before, after, spots = self._changes
            sizes: Values = {"before": before.name, "after": after.name}
            result.tell("bar_size_changes", spots, count, sizes)
            mixed = max(before.ms, after.ms) >= DAY
            size = None
        if self._asked and size:
            cuts, details = cut_short(bars, size, market, self._asked)
            result.tell("cut_short", cuts, values=details)
        if market is None:
            result.unchecked.append(without_hours(facts))
            if size and bars.ordered:
                holes = gaps(bars, size, "long_gaps", where)
                result.tell("long_gaps", holes, values={"longest": holes.longest})
        elif not mixed:
            _compare(result, bars, size, market, where)
        missing: list[Kind] = ["missing_bars", "closing_times"] if market else ["long_gaps"]
        if not bars.ordered:
            skipped: list[Kind] = ["missing_bars", "empty_days"] if market else ["long_gaps"]
            result.skip(["bar_size_changes", *skipped, "jumps", "splits", "volume_unit", "still"],
                        "Which bars are missing, and how the price goes from bar to bar: "
                        "that shows only once the bars stand in the order of their times.")
        elif market and mixed:
            result.skip(list(BY_HOURS), "Which bars should be there, and whether the clock is "
                        "right: that shows only once all bars have one size.")
        elif self._changes:
            result.skip(
                missing, "Which bars are missing: that shows only once all bars have one size."
            )
        elif size is None:
            result.unchecked.append({
                "kinds": missing, "needs": ["bar"],
                "text": "Which bars are missing: the file doesn't show how long a bar is, "
                        "and it wasn't given (bar).",
            })

    def _prices_and_volume(self, result: _Results, bars: Bars, facts: Known) -> None:
        rows = self._rows
        total = len(rows.times)
        if bars.ordered:
            if self._course is None:
                self._course = Course(bars)
                self._volume = volume_changes(bars, self._size)
            course = self._course
            result.tell("jumps", course.jumps, total, {"times": 10})
            if course.splits.listed:
                decimals = self._precision() if facts.mintick is None else 0
                grid = Grid(facts.mintick, decimals)
                result.tell(
                    "splits", course.splits,
                    values={"decimals": decimals} if facts.mintick is None else {},
                    blocked=unsafe_splits(rows, course.splits, grid),
                )
            if self._volume:
                result.tell("volume_unit", self._volume[0], values=self._volume[1])
            result.tell("still", course.still, values={"longest": course.still.longest})
        if facts.mintick is None:
            result.unchecked.append({
                "kinds": ["off_step"], "needs": ["mintick"],
                "text": "Whether the prices lie on the market's price step: "
                        "the price step (mintick) wasn't given.",
            })
        else:
            off, prices, fits = rows.beside_step(facts.mintick)
            result.tell("off_step", off, prices, grade="note" if fits else "wrong")
        if not rows.below:
            result.tell("zero_price", rows.zero_price, total)
        if rows.no_volume.count < total:
            result.tell("no_volume", rows.no_volume, total)
        else:
            result.tell("no_volume", bars.all(), len(bars.times))
        result.tell("zero_volume", rows.zero_volume, total)

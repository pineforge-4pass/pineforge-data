"""Match opening times to trading sessions, with optional detail for a preview."""

from __future__ import annotations

import math
from calendar import monthrange
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from itertools import pairwise

from ._bars import DAY, MINUTE, Bars, Size, Spot, Spots, usual
from ._clock import SESSION, Grid
from ._openings import Locations
from .hours import WEEK_MINUTES, Market, Span, minute_of_week, weekday_of
from .numbers import js_round, whole
from .report import Kind, Values


@dataclass(slots=True)
class Edges:
    nights: int = 0
    struck: int = 0
    openings: int = 0
    punctual: int = 0
    late: int = 0
    behind: int = 0

    def include(self, other: Edges) -> None:
        self.nights += other.nights
        self.struck += other.struck
        self.openings += other.openings
        self.punctual += other.punctual
        self.late += other.late
        self.behind += other.behind


@dataclass(slots=True)
class Walk:
    missing: Spots = field(default_factory=Spots)
    empty: Spots = field(default_factory=Spots)
    outside: Spots = field(default_factory=Spots)
    at_close: int = 0
    edges: dict[tuple[int, int], Edges] = field(default_factory=dict)
    inside: int = 0
    days: int = 0
    short_close: bool = False


def walk_hours(
    bars: Bars, step: int, market: Market, where: Locations | None, grid: Grid = SESSION,
) -> Walk:
    result = Walk()
    times = bars.times
    index = 0
    day: int | None = None
    blank: list[Span] = []
    gap: list[tuple[int, int, int]] = []

    def length(span: Span) -> int:
        return math.ceil((span.closes - span.opens) / step) if step else 0

    def advance() -> None:
        nonlocal index
        if blank:
            days = market.whole_days(blank)
            if days:
                last = blank[-1]
                end = last.opens + (length(last) - 1) * step
                result.empty.add(Spot(bars.behind(index), blank[0].opens, end, days))
                if where and where.kind == "empty_days" and step:
                    for empty, date_of_gap in market.empty_sessions(blank).items():
                        if empty.closes > empty.opens:
                            where.run(empty.opens, length(empty), step, date_of_gap)
            elif step:
                gap.extend((empty.opens, length(empty), empty.day) for empty in blank
                           if empty.closes > empty.opens)
            blank.clear()
        if gap:
            gap.sort()
            end = max(at + (count - 1) * step for at, count, _ in gap)
            total = sum(count for _, count, _ in gap)
            result.missing.add(Spot(bars.behind(index), gap[0][0], end, total))
            if where and where.kind == "missing_bars":
                for start, count, trading_day in gap:
                    where.run(start, count, step, trading_day)
            gap.clear()
        index += 1

    previous_end, late, traded = times[0] - 21 * DAY, 0, False
    previous_slot: int | None = None
    for span in market.spans(times[0]):
        opens, closes = span.opens, span.closes
        anchor = grid.start(span, market, step) if step else opens
        if closes == times[0] and step and (closes - opens) % step:
            result.short_close = True
        if closes <= times[0]:
            previous_end, late = closes, span.late
            continue
        offset = market.clock.offset(previous_end)
        key = ((previous_end + offset) // MINUTE % 1440, offset)
        edge = result.edges.setdefault(key, Edges())
        begun, known = index > 0, result.outside.count
        while index < len(times) and times[index] < opens and times[index] + step <= opens:
            time = times[index]
            if time >= previous_end + late and time + step <= opens - span.early:
                result.outside.next(index, bars.line(index), time)
                result.at_close += time == previous_end
                if where:
                    where.add("outside_hours", time, market.trading_day(time), time == previous_end)
                edge.behind += time - step < previous_end
            advance()
        first = index
        shared = anchor == previous_slot
        carried = shared and index > 0 and times[index - 1] >= anchor
        next_slot = anchor + step if shared else anchor
        while index < len(times) and times[index] < closes:
            time = times[index]
            if not span.unsure:
                result.inside += 1
                if step and index:
                    if index > first:
                        count = js_round((time - times[index - 1]) / step) - 1
                        if grid.clip and times[index - 1] == opens:
                            count = (time - anchor) // step - 1
                    elif previous_end == opens and not shared:
                        count = (time - opens) // step
                    else:
                        count = (time - next_slot) // step
                    if count > 0:
                        start = time - count * step
                        if grid.clip and index == first and anchor != opens and not shared:
                            gap.append((opens, 1, span.day))
                            count -= 1
                            start += step
                        if count:
                            gap.append((start, count, span.day))
            advance()
        met = carried or index > first
        struck = result.outside.count > known
        if previous_end + late < opens - span.early:
            edge.nights += struck or (begun and (met or traded))
            edge.struck += struck
            if met and not span.unsure:
                edge.openings += 1
                opening = times[first - 1 if carried else first]
                edge.punctual += opening <= opens
                edge.late += opens < opening <= opens + step
        if not span.unsure and span.day != day and (met or index < len(times)):
            result.days += 1
            day = span.day
        if index >= len(times):
            break
        if step and times[index] == closes and (closes - opens) % step:
            result.short_close = True
        previous_slot = None
        if step and grid != SESSION and not span.unsure:
            previous_slot = anchor + (closes - anchor - 1) // step * step
        if not span.unsure and not met:
            start = opens if grid.clip and not shared else next_slot
            blank.append(span if start == opens else span._replace(opens=start))
        elif not span.unsure and step:
            last = times[index - 1]
            if (grid.clip and last == opens) or index == first:
                last = anchor
            count = math.ceil((closes - last) / step) - 1
            if count > 0:
                gap.append((last + step, count, span.day))
        previous_end, late, traded = closes, span.late, met
    return result


def _daily(stamp: int, days: int, market: Market) -> int:
    if stamp % DAY == 0 and not market.opens_at(stamp):
        return stamp + days * DAY
    return market.clock.utc(market.clock.local(stamp) + days * DAY)


def walk_days(bars: Bars, length: int, market: Market, where: Locations | None) -> Walk:
    result = Walk()
    previous: int | None = None
    stamp = 0
    for index, time in enumerate(bars.times):
        day = market.day_of(time)
        closing = market.closes_at(time)
        if closing or not market.trades(day):
            result.outside.next(index, bars.line(index), time)
            if where:
                where.add("outside_hours", time, day, closing)
        else:
            result.inside += 1
            result.days += previous is None or day > previous
        if previous is not None and day > previous + 1:
            between = [other for other in range(previous + 1, day) if market.trades(other)]
            count = len(between) if length == 1 else (len(between) + 1) // length - 1
            if count > 0:
                first = _daily(stamp, between[length - 1] - previous, market)
                end = _daily(stamp, between[count * length - 1] - previous, market)
                target = result.empty if length == 1 else result.missing
                target.add(Spot(bars.behind(index), first, end, count))
                if where:
                    for offset in range(1, count + 1):
                        other = between[offset * length - 1]
                        where.add("empty_days" if length == 1 else "missing_bars",
                                  _daily(stamp, other - previous, market), other)
            result.days += len(between)
        if previous is None or day > previous:
            previous, stamp = day, time
    return result


EPOCH = date(1970, 1, 1).toordinal()


def _away(time: int, size: Size, count: int) -> int:
    if size.unit != "M":
        return time + size.ms * count
    start = date.fromordinal(EPOCH + time // DAY)
    years, month = divmod(start.month - 1 + size.multiple * count, 12)
    year = start.year + years
    day = min(start.day, monthrange(year, month + 1)[1])
    return (date(year, month + 1, day).toordinal() - EPOCH) * DAY + time % DAY


def _first_session(market: Market, start: int, step: int) -> tuple[int, int] | None:
    for day in range(start, start + step):
        span = next(market.sessions_on(day), None)
        if span is not None:
            return span.opens, day
    return None


def _is_opening(market: Market, stamp: int) -> bool:
    day = market.day_of(stamp)
    return _first_session(market, day, 1) == (stamp, day)


def _periods(
    before: int, after: int, size: Size, market: Market,
) -> list[tuple[int, int]] | None:
    """Follow the first trading session only when both neighbours use that convention."""
    def beginning(day: int) -> int:
        if size.unit == "W":
            return day - (weekday_of(day) - 1) % 7
        return day - date.fromordinal(EPOCH + day).day + 1

    def following(day: int) -> int:
        return _away(day * DAY, size, 1) // DAY

    left, right = market.day_of(before), market.day_of(after)
    start, stop = beginning(left), beginning(right)
    current = following(start)
    if (_first_session(market, start, current - start) != (before, left)
            or _first_session(market, stop, following(stop) - stop) != (after, right)):
        return None
    missing = []
    while current < stop:
        end = following(current)
        if end > stop:
            break
        session = _first_session(market, current, end - current)
        if session is not None:
            missing.append(session)
        current = end
    return missing


class Gaps(Spots):
    """A distance between labels need not identify a safe opening to add."""

    no_rule = False


def gaps(
    bars: Bars, size: Size, kind: str, where: Locations | None, market: Market | None = None,
) -> Gaps:
    spots = Gaps()
    for index, (before, time) in enumerate(pairwise(bars.times), 1):
        count = js_round((time - before) / size.ms) - 1
        if market and size.unit in ("W", "M"):
            periods = _periods(before, time, size, market)
            if periods is None:
                if count <= 0:
                    continue
                local = _is_opening(market, before) and _is_opening(market, time)
                if not local and size.unit == "W" and (
                    before % DAY or time % DAY or weekday_of(before // DAY) != 1
                    or weekday_of(time // DAY) != 1
                ):
                    spots.no_rule = True
                base = market.clock.local(before) if local else before
                periods = []
                for number in range(1, count + 1):
                    opening = _away(base, size, number)
                    if local:
                        opening = market.clock.utc(opening)
                    day = market.day_of(opening)
                    if not market.trades(day) or (
                        opening % DAY and _first_session(market, day, 1) != (opening, day)
                    ):
                        spots.no_rule = True
                    periods.append((opening, day))
            if periods:
                spots.add(Spot(bars.behind(index), periods[0][0], periods[-1][0], len(periods)))
                if where and where.kind == kind:
                    for opening, day in periods:
                        where.add(kind, opening, day)
            continue
        if count > 0:
            first = _away(before, size, 1)
            last = _away(before, size, count)
            spots.add(Spot(bars.behind(index), first, last, count))
            if where and where.kind == kind:
                if size.unit != "M":
                    where.utc(first, count, size.ms)
                    continue
                for number in range(1, count + 1):
                    opening = _away(before, size, number)
                    where.add(kind, opening, opening // DAY)
    return spots


def odd_hour(bars: Bars, market: Market) -> bool:
    edges = {0}
    for part in market.parts:
        edges.update((part.from_ % 1440 * MINUTE, part.to % 1440 * MINUTE))
    times = bars.times
    utc = local = True
    first = market.clock.local(times[0]) % DAY
    for index, time in enumerate(times):
        hour = market.clock.local(time) % DAY
        utc &= time % DAY == times[0] % DAY
        local &= hour == first
        if time % DAY == 0 or hour in edges or not (utc or local):
            return index >= max(5, len(times) - 1)
    return len(times) >= 5


def summer(bars: Bars, market: Market) -> tuple[Spots, bool]:
    times = bars.times
    spots = Spots()
    step = usual(times[:101])[0]
    if not market.rests or step >= DAY:
        return spots, False
    counts: dict[int, Counter[int]] = defaultdict(Counter)
    for before, after in pairwise(times):
        if after - before >= step + 30 * MINUTE:
            for time, base in ((after, 0), (before, 1440)):
                offset = market.clock.offset(time)
                counts[offset][base + (time + offset) // MINUTE % 1440] += 1
    start = market.clock.offset(times[0])
    first = counts[start]
    total = first.total()
    if total < 10:
        return spots, False
    off = set()
    for offset, other in counts.items():
        length = other.total()
        if length < 10 or abs(offset - start) != 60 * MINUTE:
            continue
        scores = []
        for move in (0, 60, -60):
            score = 0.0
            for minute, hits in sorted(first.items()):
                shifted = minute // 1440 * 1440 + (minute + move) % 1440
                score += min(hits / total, other[shifted] / length)
            scores.append(score)
        best = max(scores[1:])
        if best >= 0.5 and best >= 3 * scores[0]:
            off.add(offset)
    collision = False
    if off:
        previous = times[0] - 1
        for index, time in enumerate(times):
            offset = market.clock.offset(time)
            moved = time + start - offset
            if moved <= previous:
                collision = True
            previous = moved
            if offset in off:
                spots.next(index, bars.line(index), time)
    return spots, collision


def shifted(
    bars: Bars, market: Market, step: int, walk: Walk, unset: bool
) -> tuple[Kind, Values] | None:
    by_start: dict[int, Edges] = defaultdict(Edges)
    by_zone: dict[int, Edges] = defaultdict(Edges)
    total = Edges()
    for (begins, offset), edge in walk.edges.items():
        by_start[begins].include(edge)
        by_zone[offset].include(edge)
        total.include(edge)
    if not any(edge.nights >= 5 and edge.struck * 2 >= edge.nights for edge in by_start.values()):
        return None
    if unset and any(edge.nights >= 5 and edge.struck * 10 <= edge.nights
                     for edge in by_zone.values()):
        return None
    times = bars.times
    count = len(times)
    outside = walk.outside.count

    def percent(inside: int) -> float:
        return whole(math.floor(inside / count * 1000) / 10)

    values: Values = {"inside_now": percent(count - outside)}
    out = outside - total.behind + total.punctual
    if step and total.late * 2 >= total.openings and out * 10 <= outside:
        values["inside_moved"] = percent(count - out)
        return "closing_times", values
    opened = Counter(minute_of_week(market.clock.local(time)) for time in times)
    length = max(1, math.ceil(step / MINUTE))
    closed = market.closed(length)
    own = {abs(market.clock.offset(time)) / MINUTE for time in (times[0], times[-1])}

    def misses(move: int) -> int:
        return sum(num for at, num in opened.items() if closed[(at + move) % WEEK_MINUTES])

    def opens(move: int, before: int) -> bool:
        hits = sum(opened[(minute - move) % WEEK_MINUTES] for part in market.parts
                   for minute in range(part.from_ - before, part.from_ + 1))
        return hits * 2 >= total.nights

    def rank(move: int) -> tuple[int, int, int]:
        doubt = 0 if abs(move) in own else 1 + 2 * bool(move % 60) + (not opens(move, 0))
        return misses(move), doubt, abs(move)

    move = min((minute for minute in range(-840, 841, 30) if minute), key=rank)
    now, out = misses(0), misses(move)
    if out * 4 > now or out * 10 > count:
        return None
    if not opens(move, length - 1) and (now - out) * 4 < count:
        return None
    values.update(move_minutes=move, inside_moved=percent(count - out))
    return "other_time_zone", values


def _allowance(size: Size, market: Market | None) -> int:
    """Allow for long holidays when the calendar is incomplete."""
    if market is None:
        return 14 * DAY // size.ms
    if size.ms >= DAY:
        if not market.holidays_unknown:
            return 1
        return 10 // size.multiple if size.unit == "D" else 10 * DAY // size.ms
    per_day: Counter[int] = Counter()
    for part in market.parts:
        per_day[part.day] += math.ceil((part.to - part.from_) * MINUTE / size.ms)
    ordinary = max(per_day.values())
    return 10 * ordinary if market.holidays_unknown else min(10, ordinary)


def _requested_side(
    start: int, end: int, anchor: int, size: Size, market: Market | None
) -> Spot | None:
    """Count expected openings in [start, end), not elapsed time during closures."""
    if start >= end:
        return None
    first, last, count = end, start, 0
    threshold = _allowance(size, market)
    if market and size.ms < DAY:
        for span in market.spans(start):
            if span.opens >= end:
                break
            if span.closes <= start or span.unsure:
                continue
            opening = span.opens + max(0, math.ceil((start - span.opens) / size.ms)) * size.ms
            amount = math.ceil((min(end, span.closes) - opening) / size.ms)
            if amount > 0:
                first = min(first, opening)
                last = max(last, opening + (amount - 1) * size.ms)
                count += amount
    elif market and size.unit == "D":
        origin = market.day_of(anchor)
        direction = -1 if end <= anchor else 1
        traded = 0
        for offset in range(1, (end - start) // DAY + 4):
            day = origin + direction * offset
            if not market.trades(day):
                continue
            traded += 1
            if traded % size.multiple:
                continue
            opening = _daily(anchor, day - origin, market)
            if start <= opening < end:
                first, last = min(first, opening), max(last, opening)
                count += 1
    elif size.unit == "M":
        direction = -1 if end <= anchor else 1
        for offset in range(1, (end - start) // (28 * DAY) + 3):
            opening = _away(anchor, size, direction * offset)
            if start <= opening < end:
                first, last = min(first, opening), max(last, opening)
                count += 1
    else:
        first = start + (anchor - start) % size.ms
        count = max(0, math.ceil((end - first) / size.ms))
        last = first + (count - 1) * size.ms
    return Spot(None, first, last, count) if count > threshold else None


def cut_short(
    bars: Bars, size: Size, market: Market | None, asked: Mapping[str, int | None]
) -> tuple[Spots, Values]:
    start, end = asked.get("from"), asked.get("to")
    first, last = bars.times[0], bars.times[-1]
    spots = Spots()
    side = "beginning"
    if start is not None:
        early = _requested_side(start, first, first, size, market)
        if early:
            early.line = bars.line(0)
            spots.add(early)
    if end is not None:
        late = _requested_side(last + 1, end, last, size, market)
        if late:
            side = "both" if spots.count else "end"
            spots.add(late)
    return spots, {"bars": spots.count, "side": side}

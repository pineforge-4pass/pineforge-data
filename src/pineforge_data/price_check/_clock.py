"""Check possible clock readings against consecutive real session openings."""

from bisect import bisect_left, bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from ._bars import DAY, MINUTE, Bars, Spots
from .hours import HOUR, Market, Span

MIN_FIT_DIVISOR = 5
BREAK_TOLERANCE = 20


@dataclass(frozen=True)
class Grid:
    clock: str = "session"
    clip: bool = False

    def start(self, span: Span, market: Market, step: int) -> int:
        if self.clock == "session":
            return span.opens
        offset = market.clock.offset(span.opens) if self.clock == "local" else 0
        return span.opens - (span.opens + offset) % DAY % step


SESSION = Grid()
GRIDS = (SESSION, Grid("utc"), Grid("local"), Grid("utc", True), Grid("local", True))


def _print(bars: Bars, index: int) -> bool:
    start = bars.row(index) * 4
    prices = bars.rows.prices
    return prices[start] == prices[start + 1] == prices[start + 2] == prices[start + 3]


@dataclass
class Evidence:
    matches: int = 0
    missing: int = 0
    holes: int = 0
    pairs: dict[tuple[int, int], bool] = field(default_factory=dict)
    outside: int = 0
    flat: int = 0
    varied: int = 0
    wrong: int = 0
    bad_edges: int = 0
    short: bool = False
    invisible: set[tuple[int, int]] = field(default_factory=set)

    @property
    def breaks(self) -> int:
        return len(self.pairs)

    @property
    def fit(self) -> int:
        return sum(self.pairs.values())

    def eligible(self, count: int) -> bool:
        return (
            self.matches > 0 and self.matches * 100 >= (count - self.flat) * 99
            and self.bad_edges * BREAK_TOLERANCE <= self.breaks
        )

    @property
    def misfit(self) -> int:
        return self.outside + self.wrong + self.missing


def _evidence(
    bars: Bars, market: Market, step: int, grid: Grid, move: int = 0,
    reference: int | None = None, summer: int | None = None, closing: bool = False,
) -> Evidence | None:
    result = Evidence()
    spans = market.spans(bars.times[0] - DAY)
    span = next(spans)
    previous: int | None = None
    last_slot: int | None = None
    boundary = False
    left_fits = False
    previous_fit = False
    last_index = -1
    bad_edge = False
    last_open = 0
    start = grid.start(span, market, step)
    for index, stamp in enumerate(bars.times):
        time = stamp + (move if reference is None or market.clock.offset(stamp) != reference
                        else summer or 0)
        if closing:
            time = stamp - 1
        close = False
        while time >= span.closes:
            end = span.closes
            final = (end - start - 1) // step
            span = next(spans)
            start = grid.start(span, market, step)
            if (grid != SESSION and not grid.clip and previous is not None
                    and previous_fit and previous == start and last_slot == final):
                if end < span.opens:
                    result.pairs[last_index, last_index] = True
                    result.invisible.add((last_index, last_index))
                last_slot = 0
                last_open = start + (span.closes - start - 1) // step * step
                continue
            if end < span.opens and previous is not None:
                if not boundary:
                    left_fits = last_slot == final and previous_fit
                    bad_edge = not previous_fit
                boundary = True
                if last_slot is not None:
                    result.missing += final - last_slot
            close = time == end and end < span.opens
            last_slot = None
        first = span.opens if grid.clip else start
        if closing:
            if time < first or (stamp != span.closes and (stamp - start) % step):
                return None
            time = max(first, start + (time - start) // step * step)
            result.short |= stamp - time != step
        if previous is not None and time <= previous:
            return None
        previous = time
        if not closing and close and time != first:
            if _print(bars, index):
                result.flat += 1
            else:
                result.varied += 1
                left_fits = False
                bad_edge = True
            continue
        if time < first:
            result.outside += 1
            left_fits = False
            bad_edge = True
            continue
        slot, remainder = divmod(time - start, step)
        previous_fit = time == first if grid.clip and not slot else remainder == 0
        if not previous_fit:
            result.wrong += 1
        else:
            result.matches += 1
        if boundary:
            if last_index >= 0:
                result.pairs[last_index, index] = left_fits and time == first
                if first - last_open <= step:
                    result.invisible.add((last_index, index))
                result.bad_edges += bad_edge or not previous_fit
            result.missing += slot
            boundary = False
        elif last_slot is not None:
            result.holes += max(0, slot - last_slot - 1)
        last_slot = slot
        last_index = index
        last_open = start + (span.closes - start - 1) // step * step
    if result.varied > result.flat:
        result.outside += result.varied
    return result


def _candidates(times: Sequence[int], first: int, limit: int) -> Iterator[tuple[int, int]]:
    """Search the allowed offsets rather than scanning every second of a dense session."""
    left = bisect_left(times, first - limit, 1)
    right = bisect_right(times, first + limit, left)
    interval = 15 * MINUTE
    if right - left <= (2 * limit // interval + 1) * (right - left).bit_length():
        for index in range(left, right):
            move = first - times[index]
            if move and move % interval == 0:
                yield index, move
        return
    for move in range(limit, -limit - 1, -interval):
        if not move:
            continue
        stamp = first - move
        left = bisect_left(times, stamp, left, right)
        if left == right:
            break
        if times[left] == stamp:
            yield left, move


def _moves(bars: Bars, market: Market, step: int, grid: Grid) -> set[int]:
    """Fit neighbouring file bars even if entire sessions between them have no rows."""
    times = bars.times
    limit = 14 * HOUR
    choices: set[int] = set()
    ends: dict[int, int] = {}
    spans = market.spans(times[0] - limit - step)
    before = next(spans)
    for after in spans:
        if after.opens > times[-1] + limit + step:
            break
        if before.closes < after.opens and not (before.unsure or after.unsure):
            start = grid.start(before, market, step)
            last = start + (before.closes - start - 1) // step * step
            if grid.clip:
                last = max(before.opens, last)
            ends[last] = before.closes
            first = after.opens if grid.clip else grid.start(after, market, step)
            for index, move in _candidates(times, first, limit):
                if move in choices:
                    continue
                prior = index - 1
                if (prior and _print(bars, prior)
                        and ends.get(times[prior - 1] + move) == times[prior] + move):
                    prior -= 1
                if times[index] - times[prior] <= step:
                    continue
                if times[prior] + move in ends:
                    choices.add(move)
        before = after
    return choices


@dataclass
class Correction:
    move: int
    affected: Spots
    seasonal: bool
    original: Evidence
    proof: Evidence
    grid: Grid
    either: bool
    summer: int | None = None
    closing: bool = False


def explain(bars: Bars, market: Market, step: int) -> tuple[Grid, Correction | None, bool]:
    """Use one grid for the file. Interior holes are not evidence of a clock shift."""
    times = bars.times
    count = len(times)
    if not market.rests or not bars.ordered or count < 2 or not 0 < step < DAY:
        return SESSION, None, False
    readings: dict[Grid, Evidence] = {}
    for grid in GRIDS:
        reading = _evidence(bars, market, step, grid)
        if reading is not None:
            readings[grid] = reading
            if not reading.misfit:
                return grid, None, True
    eligible = [grid for grid, reading in readings.items() if reading.eligible(count)]
    best = min(eligible or readings, key=lambda grid: (
        -readings[grid].fit, readings[grid].wrong, readings[grid].misfit
    ))
    if best.clock != "session" and not best.clip:
        clipped = Grid(best.clock, True)
        if readings[clipped] == readings[best] and readings[best].flat + readings[best].varied:
            best = clipped
    original = readings[best]
    plausible = bool(eligible)
    invisible = original.invisible if plausible else set()
    if invisible:
        for reading in readings.values():
            for pair in invisible:
                reading.pairs.pop(pair, None)
    original_fit = max((readings[grid].fit for grid in eligible), default=0)
    if plausible and original_fit == original.breaks and original.breaks:
        return best, None, True
    if original.flat and original.flat >= original.varied:
        return best, None, True
    offsets = {market.clock.offset(time) for time in times}
    higher = max(offsets) if len(offsets) == 2 and max(offsets) - min(offsets) == HOUR else None

    whole_break = bool(original_fit)

    def trial(move: int, summer: int | None = None, closing: bool = False) -> Correction | None:
        nonlocal whole_break
        earlier = move < 0 or (summer is not None and summer < 0)
        if not closing and abs(move) > 14 * HOUR:
            return None
        seasonal = summer is not None and (not move or not summer)

        def moves(index: int) -> bool:
            if not seasonal:
                return True
            return (market.clock.offset(times[index]) == higher) == bool(summer)

        strongest = None
        for grid, prior in readings.items():
            actual_end = closing and (grid == SESSION or grid.clip)
            proof = _evidence(bars, market, step, grid, move,
                              higher if summer is not None else None, summer, actual_end)
            if proof:
                for pair in invisible:
                    proof.pairs.pop(pair, None)
            if not proof or not proof.fit or proof.fit * MIN_FIT_DIVISOR < proof.breaks:
                continue
            if proof.eligible(count):
                whole_break = True
            if plausible and earlier:
                continue
            if (proof.fit - original_fit) * BREAK_TOLERANCE < proof.breaks:
                continue
            if not proof.eligible(count):
                continue
            moved = fitted = 0
            for pair, fits in proof.pairs.items():
                if moves(pair[0]) or moves(pair[1]):
                    moved += 1
                    fitted += fits
            if not fitted or fitted * MIN_FIT_DIVISOR < moved:
                continue
            if strongest and strongest.proof.fit >= proof.fit:
                continue
            if not seasonal:
                affected = bars.all()
            else:
                affected = Spots()
                for index, time in enumerate(times):
                    if moves(index):
                        affected.next(index, bars.line(index), time)
            alternative = plausible or closing
            strongest = Correction(move, affected, seasonal, prior, proof, grid, alternative,
                                   summer, closing)
        return strongest

    choices: list[Correction] = []
    if original.outside and (close := trial(-step, closing=True)):
        choices.append(close)
    moves: set[int] = set()
    for grid in readings:
        moves.update(_moves(bars, market, step, grid))
    for shift in moves:
        if uniform := trial(shift):
            choices.append(uniform)
    if higher is not None:
        winter = {shift + change for shift in moves for change in (HOUR, -HOUR)}
        for shift in moves | winter | {0, HOUR, -HOUR}:
            for change in (HOUR, -HOUR):
                if combined := trial(shift, shift + change):
                    choices.append(combined)
    if choices:
        most = max(item.proof.fit for item in choices)
        near = (item for item in choices
                if (most - item.proof.fit) * BREAK_TOLERANCE < item.proof.breaks)

        def priority(item: Correction) -> tuple[bool, bool, bool, bool, bool, int, int]:
            summer = item.move if item.summer is None else item.summer
            return (
                not item.closing,
                bool(item.move % HOUR or summer % HOUR),
                bool(item.move % (HOUR // 2) or summer % (HOUR // 2)),
                item.grid != SESSION, item.summer is not None,
                abs(item.move) + abs(summer), -(item.move + summer),
            )

        winner = min(near, key=priority)
        return best, winner, True
    return (best if plausible else SESSION), None, bool(whole_break or invisible)

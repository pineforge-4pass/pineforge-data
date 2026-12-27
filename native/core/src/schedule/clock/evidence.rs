use super::{Bar, File, Grid, Schedule, Shift, Span, BREAK_TOLERANCE, DAY, SESSION};

#[derive(Clone, Copy, Default, PartialEq, Eq)]
pub(super) struct Evidence {
    pub matches: usize,
    pub missing: usize,
    pub holes: usize,
    pub outside: usize,
    pub flat: usize,
    pub varied: usize,
    pub wrong: usize,
    pub short: bool,
    pub breaks: usize,
    pub fit: usize,
    pub invisible: usize,
    pub moved: usize,
    pub fitted: usize,
    bad_edges: usize,
}

impl Evidence {
    pub(super) fn eligible(self, count: usize) -> bool {
        self.matches > 0
            && self.matches as u64 * 100 >= (count - self.flat) as u64 * 99
            && self.bad_edges * BREAK_TOLERANCE <= self.breaks
    }

    pub(super) fn misfit(self) -> usize {
        self.outside + self.wrong + self.missing
    }
}

pub(super) fn print(bar: Bar) -> bool {
    let [open, high, low, close] = bar.prices;
    open == high && high == low && low == close
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Pair {
    left: usize,
    right: usize,
    fits: bool,
    hidden: bool,
}

// Each new row can reveal one shared bar over a break, then one break
// between distinct rows. Several pauses covered by the same bar count once.
type Pairs = [Option<Pair>; 2];

struct Scan<'a, I> {
    market: &'a Schedule,
    step: i64,
    grid: Grid,
    shift: Shift,
    spans: I,
    span: Span,
    start: i64,
    previous: Option<i64>,
    previous_fit: bool,
    last_index: Option<usize>,
    last_slot: Option<i64>,
    last_open: i64,
    boundary: bool,
    left_fits: bool,
    bad_edge: bool,
    result: Evidence,
}

impl<I: Iterator<Item = Span>> Scan<'_, I> {
    fn read(&mut self, index: usize, bar: Bar) -> Option<Pairs> {
        let mut pairs = [None; 2];
        let closing = self.shift.closing && (self.grid == SESSION || self.grid.clip);
        let mut time = if closing {
            bar.time - 1
        } else {
            bar.time + self.shift.distance(self.market, bar.time)
        };
        let mut close = false;
        let step = self.step;
        let result = &mut self.result;
        while time >= self.span.closes {
            let end = self.span.closes;
            let final_slot = (end - self.start - 1) / step;
            self.span = self.spans.next()?;
            self.start = self.grid.start(self.span, self.market, step);
            if self.grid != SESSION
                && !self.grid.clip
                && self.previous_fit
                && self.previous == Some(self.start)
                && self.last_slot == Some(final_slot)
            {
                if end < self.span.opens {
                    let left = self.last_index?;
                    pairs[0] = Some(Pair {
                        left,
                        right: left,
                        fits: true,
                        hidden: true,
                    });
                }
                self.last_slot = Some(0);
                self.last_open = self.start + (self.span.closes - self.start - 1) / step * step;
                continue;
            }
            if end < self.span.opens && self.previous.is_some() {
                if !self.boundary {
                    self.left_fits = self.last_slot == Some(final_slot) && self.previous_fit;
                    self.bad_edge = !self.previous_fit;
                }
                self.boundary = true;
                if let Some(last) = self.last_slot {
                    result.missing += (final_slot - last) as usize;
                }
            }
            close = time == end && end < self.span.opens;
            self.last_slot = None;
        }
        let first = if self.grid.clip {
            self.span.opens
        } else {
            self.start
        };
        if closing {
            if time < first || (bar.time != self.span.closes && (bar.time - self.start) % step != 0)
            {
                return None;
            }
            time = first.max(self.start + (time - self.start) / step * step);
            result.short |= bar.time - time != step;
        }
        if self.previous.is_some_and(|before| time <= before) {
            return None;
        }
        self.previous = Some(time);
        if !closing && close && time != first {
            if print(bar) {
                result.flat += 1;
            } else {
                result.varied += 1;
                self.left_fits = false;
                self.bad_edge = true;
            }
            return Some(pairs);
        }
        if time < first {
            result.outside += 1;
            self.left_fits = false;
            self.bad_edge = true;
            return Some(pairs);
        }
        let slot = (time - self.start) / step;
        self.previous_fit = if self.grid.clip && slot == 0 {
            time == first
        } else {
            (time - self.start) % step == 0
        };
        if self.previous_fit {
            result.matches += 1;
        } else {
            result.wrong += 1;
        }
        if self.boundary {
            if let Some(left) = self.last_index {
                pairs[1] = Some(Pair {
                    left,
                    right: index,
                    fits: self.left_fits && time == first,
                    hidden: first - self.last_open <= step,
                });
                result.bad_edges += usize::from(self.bad_edge || !self.previous_fit);
            }
            result.missing += slot as usize;
            self.boundary = false;
        } else if let Some(last) = self.last_slot {
            result.holes += (slot - last - 1).max(0) as usize;
        }
        self.last_slot = Some(slot);
        self.last_index = Some(index);
        self.last_open = self.start + (self.span.closes - self.start - 1) / step * step;
        Some(pairs)
    }
}

impl<F: Fn(usize) -> Bar> File<'_, F> {
    fn scan(&self, grid: Grid, shift: Shift) -> Option<Scan<'_, impl Iterator<Item = Span> + '_>> {
        let mut spans = self.market.spans_from((self.at)(0).time - DAY);
        let span = spans.next()?;
        Some(Scan {
            market: self.market,
            step: self.step,
            grid,
            shift,
            spans,
            span,
            start: grid.start(span, self.market, self.step),
            previous: None,
            previous_fit: false,
            last_index: None,
            last_slot: None,
            last_open: 0,
            boundary: false,
            left_fits: false,
            bad_edge: false,
            result: Evidence::default(),
        })
    }

    pub(super) fn same_pairs(&self, a: Grid, b: Grid) -> bool {
        let (Some(mut a), Some(mut b)) = (
            self.scan(a, Shift::default()),
            self.scan(b, Shift::default()),
        ) else {
            return false;
        };
        (0..self.count).all(|index| {
            let bar = (self.at)(index);
            a.read(index, bar) == b.read(index, bar)
        })
    }

    pub(super) fn evidence(
        &self,
        grid: Grid,
        shift: Shift,
        mask: Option<Grid>,
    ) -> Option<Evidence> {
        let mut scan = self.scan(grid, shift)?;
        // Replay a plausible original grid in step with the trial. This is
        // equivalent to removing its invisible pairs from a map of all breaks.
        let mut original = mask.and_then(|grid| self.scan(grid, Shift::default()));
        let trial = shift.winter != 0 || shift.summer.is_some();
        for index in 0..self.count {
            let bar = (self.at)(index);
            let pairs = scan.read(index, bar)?;
            let result = &mut scan.result;
            // A trial that cannot reach 99% even if every remaining bar fits
            // contributes neither a correction nor a decisive break.
            if trial && index + 1 - result.matches - result.flat > self.count / 100 {
                return None;
            }
            let hidden = match &mut original {
                Some(other) => other.read(index, bar)?,
                None => [None; 2],
            };
            for pair in pairs.into_iter().flatten() {
                if hidden.iter().flatten().any(|other| {
                    other.hidden && (other.left, other.right) == (pair.left, pair.right)
                }) {
                    continue;
                }
                result.breaks += 1;
                result.fit += usize::from(pair.fits);
                result.invisible += usize::from(pair.hidden);
                if !shift.seasonal()
                    || shift.distance(self.market, (self.at)(pair.left).time) != 0
                    || shift.distance(self.market, (self.at)(pair.right).time) != 0
                {
                    result.moved += 1;
                    result.fitted += usize::from(pair.fits);
                }
            }
        }
        if scan.result.varied > scan.result.flat {
            scan.result.outside += scan.result.varied;
        }
        Some(scan.result)
    }
}

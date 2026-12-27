use super::{evidence::print, Bar, File, Grid, DAY, LIMIT, MINUTE};
use std::collections::{BTreeMap, BTreeSet};

const INTERVAL: i64 = 15 * MINUTE;

impl<F: Fn(usize) -> Bar> File<'_, F> {
    fn lower_bound(&self, stamp: i64, mut left: usize, mut right: usize) -> usize {
        // Bracket the next time from the last known lower bound. Starting
        // each binary search halfway through a spilled file evicts the pages
        // around the opening on every session, even for adjacent minutes.
        let mut width = 1;
        while left < right {
            let probe = left + width.min(right - left) - 1;
            if (self.at)(probe).time >= stamp {
                right = probe;
                break;
            }
            left = probe + 1;
            width *= 2;
        }
        while left < right {
            let mid = left + (right - left) / 2;
            if (self.at)(mid).time < stamp {
                left = mid + 1;
            } else {
                right = mid;
            }
        }
        left
    }

    fn candidates(&self, first: i64, cursor: &mut usize, mut visit: impl FnMut(usize, i64)) {
        // A local grid can move back. Reuse the cursor only when no earlier
        // candidate could qualify; index zero has no predecessor to check.
        if *cursor > 1 && (self.at)(*cursor - 1).time >= first - LIMIT {
            *cursor = 1;
        }
        *cursor = self.lower_bound(first - LIMIT, *cursor, self.count);
        let mut left = *cursor;
        let right = self.lower_bound(first + LIMIT + 1, left, self.count);
        let length = right - left;
        let bits = (usize::BITS - length.leading_zeros()) as usize;
        if length <= (2 * LIMIT / INTERVAL + 1) as usize * bits {
            for index in left..right {
                let shift = first - (self.at)(index).time;
                if shift != 0 && shift % INTERVAL == 0 {
                    visit(index, shift);
                }
            }
        } else {
            // In dense data the 112 legal displacements cost fewer reads
            // than looking at every second around an opening.
            for shift in (-LIMIT..=LIMIT).rev().step_by(INTERVAL as usize) {
                if shift == 0 {
                    continue;
                }
                let stamp = first - shift;
                left = self.lower_bound(stamp, left, right);
                if left == right {
                    break;
                }
                if (self.at)(left).time == stamp {
                    visit(left, shift);
                }
            }
        }
    }

    pub(super) fn moves(&self, grid: Grid, choices: &mut BTreeSet<i64>) {
        let start = (self.at)(0).time - LIMIT - self.step;
        let stop = (self.at)(self.count - 1).time + LIMIT + self.step;
        let mut spans = self.market.spans_from(start);
        let Some(mut before) = spans.next() else {
            return;
        };
        let mut ends = BTreeMap::new();
        let mut prune_at = start;
        let mut prune_cursor = 0;
        let mut cursor = 1;
        for after in spans {
            if after.opens > stop {
                break;
            }
            if before.closes < after.opens && !(before.unsure || after.unsure) {
                let anchor = grid.start(before, self.market, self.step);
                let last = anchor + (before.closes - anchor - 1) / self.step * self.step;
                let last = if grid.clip {
                    last.max(before.opens)
                } else {
                    last
                };
                ends.insert(last, before.closes);
                let first = if grid.clip {
                    after.opens
                } else {
                    grid.start(after, self.market, self.step)
                };
                if first >= prune_at {
                    // The weekly calendar can reach nine days back. Keep
                    // three weeks around its cursor, plus only the two file
                    // predecessors a later opening could use across a gap.
                    let earliest = first - 21 * DAY - LIMIT;
                    prune_cursor = self.lower_bound(earliest, prune_cursor, self.count);
                    let older = (prune_cursor.saturating_sub(2)..prune_cursor)
                        .map(|index| (self.at)(index).time)
                        .collect::<Vec<_>>();
                    ends.retain(|&time, _| {
                        time >= earliest - LIMIT
                            || older.iter().any(|stamp| (time - stamp).abs() <= LIMIT)
                    });
                    prune_at = first + 7 * DAY;
                }
                self.candidates(first, &mut cursor, |index, shift| {
                    if choices.contains(&shift) {
                        return;
                    }
                    let mut prior = (self.at)(index - 1);
                    if index > 1 && print(prior) {
                        let earlier = (self.at)(index - 2);
                        if ends.get(&(earlier.time + shift)) == Some(&(prior.time + shift)) {
                            prior = earlier;
                        }
                    }
                    if first - shift - prior.time > self.step
                        && ends.contains_key(&(prior.time + shift))
                    {
                        choices.insert(shift);
                    }
                });
            }
            before = after;
        }
    }
}

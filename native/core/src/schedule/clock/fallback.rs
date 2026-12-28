//! When neither reading proves a whole break, the repeating edges of
//! several days can still warrant a warning, without a proposed repair.

use super::super::{Edges, DAY_MINUTES, WEEK_MINUTES};
use super::{Bar, File, Spots, Walk, DAY, HOUR, MINUTE};
use serde_json::{json, Value};
use std::cmp::Reverse;
use std::collections::BTreeMap;

fn include(total: &mut Edges, edge: &Edges) {
    total.behind += edge.behind;
    total.nights += edge.nights;
    total.struck += edge.struck;
    total.openings += edge.openings;
    total.punctual += edge.punctual;
    total.late += edge.late;
}

fn minute(time: i64) -> usize {
    time.rem_euclid(WEEK_MINUTES) as usize
}

impl<F: Fn(usize) -> Bar> File<'_, F> {
    fn usual(&self) -> i64 {
        let mut counts = BTreeMap::new();
        for index in 1..self.count.min(101) {
            let gap = (self.at)(index).time - (self.at)(index - 1).time;
            *counts.entry(gap.abs()).or_insert(0_usize) += 1;
        }
        counts
            .into_iter()
            .min_by_key(|&(gap, n)| (Reverse(n), gap))
            .map_or(0, |(gap, _)| gap)
    }

    pub(super) fn summer(&self) -> Spots {
        let step = self.usual();
        if !self.market.rests() || step >= DAY {
            return Spots::default();
        }
        let start = self.market.offset((self.at)(0).time);
        let mut counts = BTreeMap::<i64, BTreeMap<i64, usize>>::new();
        let mut before = (self.at)(0).time;
        for index in 1..self.count {
            let after = (self.at)(index).time;
            if after - before >= step + 30 * MINUTE {
                for (time, base) in [(after, 0), (before, DAY_MINUTES)] {
                    let offset = self.market.offset(time);
                    if offset == start || (offset - start).abs() == HOUR {
                        let at = base + (time + offset).div_euclid(MINUTE).rem_euclid(DAY_MINUTES);
                        *counts.entry(offset).or_default().entry(at).or_default() += 1;
                    }
                }
            }
            before = after;
        }
        let Some(first) = counts.get(&start) else {
            return Spots::default();
        };
        let total = first.values().sum::<usize>();
        if total < 10 {
            return Spots::default();
        }
        let mut off = Vec::new();
        for (&offset, other) in &counts {
            let length = other.values().sum::<usize>();
            if offset == start || length < 10 {
                continue;
            }
            let score = |shift: i64| {
                first
                    .iter()
                    .map(|(&at, &hits)| {
                        let shifted =
                            at / DAY_MINUTES * DAY_MINUTES + (at + shift).rem_euclid(DAY_MINUTES);
                        let theirs = other.get(&shifted).copied().unwrap_or_default();
                        (hits as f64 / total as f64).min(theirs as f64 / length as f64)
                    })
                    .sum::<f64>()
            };
            let best = score(60).max(score(-60));
            if best >= 0.5 && best >= 3.0 * score(0) {
                off.push(offset);
            }
        }
        if off.is_empty() {
            Spots::default()
        } else {
            self.affected(|time| off.contains(&self.market.offset(time)))
        }
    }

    pub(super) fn shifted(&self, walk: &Walk, unset: bool) -> Option<(&'static str, Value)> {
        let mut by_start = BTreeMap::<i64, Edges>::new();
        let mut by_zone = BTreeMap::<i64, Edges>::new();
        let mut total = Edges::default();
        for (&(begins, offset), edge) in &walk.edges {
            include(by_start.entry(begins).or_default(), edge);
            include(by_zone.entry(offset).or_default(), edge);
            include(&mut total, edge);
        }
        if !by_start
            .values()
            .any(|e| e.nights >= 5 && e.struck * 2 >= e.nights)
            || (unset
                && by_zone
                    .values()
                    .any(|e| e.nights >= 5 && e.struck * 10 <= e.nights))
        {
            return None;
        }
        // The older warning computes a fraction before rounding down,
        // unlike the integer tenths in a proven clock correction.
        let percent =
            |out: usize| ((self.count - out) as f64 / self.count as f64 * 1000.0).floor() / 10.0;
        let outside = walk.outside.count;
        let out = outside - total.behind + total.punctual;
        let mut values = json!({"inside_now": percent(outside)});
        if self.step != 0 && total.late * 2 >= total.openings && out * 10 <= outside {
            values["inside_moved"] = json!(percent(out));
            return Some(("closing_times", values));
        }

        let mut opened = vec![0_usize; WEEK_MINUTES as usize];
        for index in 0..self.count {
            let time = (self.at)(index).time;
            let local = time + self.market.offset(time);
            opened[minute(local.div_euclid(MINUTE) + 4 * DAY_MINUTES)] += 1;
        }
        let length = ((self.step + MINUTE - 1) / MINUTE).max(1);
        let closed = self.market.closed(length);
        let own = [0, self.count - 1].map(|index| self.market.offset((self.at)(index).time).abs());
        let misses = |shift: i64| {
            opened
                .iter()
                .enumerate()
                .filter(|&(at, _)| closed[minute(at as i64 + shift)])
                .map(|(_, &hits)| hits)
                .sum::<usize>()
        };
        let opens = |shift: i64, before: i64| {
            let mut hits = 0;
            for part in &self.market.parts {
                for at in part.start - before..=part.start {
                    hits += opened[minute(at - shift)];
                    if hits * 2 >= total.nights {
                        return true;
                    }
                }
            }
            false
        };
        let shift = (-840_i64..=840)
            .step_by(30)
            .filter(|&shift| shift != 0)
            .min_by_key(|&shift| {
                let doubt = if own.contains(&(shift.abs() * MINUTE)) {
                    0
                } else {
                    1 + 2 * usize::from(shift % 60 != 0) + usize::from(!opens(shift, 0))
                };
                (misses(shift), doubt, shift.abs())
            })?;
        let now = misses(0);
        let out = misses(shift);
        if out * 4 > now
            || out * 10 > self.count
            || (!opens(shift, length - 1) && (now - out) * 4 < self.count)
        {
            return None;
        }
        values["move_minutes"] = json!(shift);
        values["inside_moved"] = json!(percent(out));
        Some(("other_time_zone", values))
    }
}

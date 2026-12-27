use crate::{stamp::DAY, storage::BarStore, Bar};
use std::collections::VecDeque;

const TOLERANCE: f64 = 4.0 * f64::EPSILON;
const THRESHOLD: f64 = 20.0 * (1.0 - TOLERANCE);

#[derive(Debug, PartialEq)]
pub(crate) struct Change {
    pub start: usize,
    pub end: usize,
    pub larger: &'static str,
    pub times: f64,
    pub measured: f64,
    pub ratio: String,
}

struct Group {
    start: usize,
    total: f64,
}

fn daily(rows: impl Iterator<Item = (usize, Bar)>) -> impl Iterator<Item = Group> {
    let mut rows = rows.peekable();
    std::iter::from_fn(move || {
        let &(mut start, first) = rows.peek()?;
        let day = first.time / DAY;
        let mut total = 0.0;
        let mut correction = 0.0;
        while let Some((index, bar)) = rows.next_if(|(_, bar)| bar.time / DAY == day) {
            start = start.min(index);
            let amount = if bar.volume.is_nan() { 0.0 } else { bar.volume };
            let add = amount - correction;
            let combined = total + add;
            correction = (combined - total) - add;
            total = combined;
        }
        Some(Group { start, total })
    })
}

struct Candidate {
    index: usize,
    start: usize,
    step: f64,
    increase: bool,
}

fn sixth(groups: &[Group]) -> f64 {
    let mut amounts: [f64; 10] = std::array::from_fn(|index| groups[index].total);
    amounts.sort_unstable_by(f64::total_cmp);
    amounts[5]
}

fn candidate(window: &mut VecDeque<Group>, index: usize) -> Option<Candidate> {
    let left = window[9].total;
    let right = window[10].total;
    if left.max(right) < THRESHOLD * left.min(right) {
        return None;
    }
    let (before, behind) = window.make_contiguous().split_at(10);
    let increase = right > left;
    let (low, high) = if increase {
        (before, behind)
    } else {
        (behind, before)
    };
    let smallest = high
        .iter()
        .map(|group| group.total)
        .fold(f64::INFINITY, f64::min);
    let biggest = low.iter().map(|group| group.total).fold(0.0, f64::max);
    if smallest < THRESHOLD * biggest {
        return None;
    }
    let step = sixth(high) / sixth(low);
    step.is_finite().then_some(Candidate {
        index,
        start: behind[0].start,
        step,
        increase,
    })
}

fn select(ranked: &mut Vec<Candidate>) {
    if ranked.len() < 2 {
        return;
    }
    let first = ranked[0].index;
    let last = ranked[ranked.len() - 1].index;
    ranked.sort_unstable_by(|left, right| right.step.total_cmp(&left.step));
    let mut pending = ranked.as_mut_slice();
    while let Some(best) = pending.first() {
        let count =
            pending.partition_point(|other| best.step - other.step <= TOLERANCE * best.step);
        let (tied, rest) = pending.split_at_mut(count);
        tied.sort_unstable_by_key(|candidate| candidate.index);
        pending = rest;
    }
    let mut near = vec![false; last - first + 19];
    ranked.retain(|candidate| {
        let index = candidate.index - first + 9;
        if near[index] {
            return false;
        }
        near[index - 9..index + 10].fill(true);
        true
    });
    ranked.sort_unstable_by_key(|candidate| candidate.index);
}

fn factors(step: f64) -> (f64, f64) {
    let order = step.log10();
    let unit = 10.0_f64.powf(order.floor() - 1.0);
    let measured = (step / unit).round() * unit;
    let power = 10.0_f64.powf(order.round());
    let margin = TOLERANCE * step;
    let times = if step > power / 2.0 + margin && step < power * 2.0 - margin {
        power
    } else {
        measured
    };
    (times, measured)
}

impl Candidate {
    fn change(self, end: usize) -> Change {
        let (times, measured) = factors(self.step);
        let (larger, ratio) = if self.increase {
            ("behind", format!("{times}:1"))
        } else {
            ("before", format!("1:{times}"))
        };
        Change {
            start: self.start,
            end,
            larger,
            times,
            measured,
            ratio,
        }
    }
}

fn visit_groups(groups: impl Iterator<Item = Group>, end: usize, mut emit: impl FnMut(Change)) {
    let mut window = VecDeque::with_capacity(20);
    let mut cluster: Vec<Candidate> = Vec::new();
    let mut previous: Option<Candidate> = None;
    let mut flush = |cluster: &mut Vec<Candidate>| {
        select(cluster);
        for next in cluster.drain(..) {
            let start = next.start;
            if let Some(last) = previous.replace(next) {
                emit(last.change(start));
            }
        }
    };
    for (index, group) in groups
        .filter(|g| g.total > 0.0 && g.total.is_finite())
        .enumerate()
    {
        if window.len() == 20 {
            window.pop_front();
        }
        window.push_back(group);
        if window.len() < 20 {
            continue;
        }
        let Some(next) = candidate(&mut window, index - 9) else {
            continue;
        };
        // Centers less than ten groups apart must move in the same direction:
        // both halves overlap. Each next center is then at least ~20 times
        // larger (or smaller), so finite positive f64 permits fewer than 500
        // candidates per cluster. No later cluster can exclude an earlier one.
        if cluster
            .last()
            .is_some_and(|last| next.index - last.index >= 10)
        {
            flush(&mut cluster);
        }
        cluster.push(next);
    }
    flush(&mut cluster);
    if let Some(last) = previous {
        emit(last.change(end));
    }
}

/// `bars` holds the first row at each timestamp, in chronological order.
pub(crate) fn visit(bars: &BarStore, separate: bool, descending: bool, emit: impl FnMut(Change)) {
    let rows = bars.iter().enumerate();
    if separate {
        // Weekly and monthly observations count individually even if the
        // provided size disagrees with the timestamps.
        let groups = rows.map(|(start, bar)| Group {
            start,
            total: bar.volume,
        });
        visit_groups(groups, bars.len(), emit);
    } else if descending {
        // Sum each day in emission order, then compare in chronological order.
        // The supported timestamp range contains at most 47,482 UTC days.
        let days: Vec<_> = daily(rows.rev()).collect();
        visit_groups(days.into_iter().rev(), bars.len(), emit);
    } else {
        visit_groups(daily(rows), bars.len(), emit);
    }
}

#[cfg(test)]
mod tests {
    use super::{visit, Bar, BarStore, Change};

    const DAY: i64 = 86_400_000;

    fn bars(rows: impl Iterator<Item = (i64, Option<f64>)>) -> BarStore {
        let mut bars = BarStore::default();
        for (index, (time, amount)) in rows.enumerate() {
            bars.push(Bar {
                line: index as u64 + 2,
                time,
                prices: [1.0; 4],
                volume: amount.unwrap_or(f64::NAN),
            })
            .unwrap();
        }
        bars
    }

    fn changes(rows: impl Iterator<Item = (i64, Option<f64>)>) -> Vec<Change> {
        let mut found = Vec::new();
        visit(&bars(rows), false, false, |change| found.push(change));
        found
    }

    #[test]
    fn weekly_bars_on_the_same_day_are_separate_observations() {
        let rows =
            bars((0..20).map(|index| (index * 60_000, Some(if index < 10 { 1.0 } else { 100.0 }))));
        let mut found = Vec::new();
        visit(&rows, true, false, |change| found.push(change));
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].start, found[0].end), (10, 20));
        assert_eq!(found[0].ratio, "100:1");
        visit(&rows, false, false, |_| panic!("only one UTC day"));
    }

    fn daily(stretches: &[(usize, f64)]) -> Vec<Change> {
        let volumes = stretches
            .iter()
            .flat_map(|&(days, amount)| (0..days).map(move |_| amount));
        changes(
            volumes
                .enumerate()
                .map(|(day, amount)| (day as i64 * DAY, Some(amount))),
        )
    }

    #[test]
    fn every_day_on_each_side_must_clear_the_threshold() {
        assert!(daily(&[(9, 1.0), (10, 100.0)]).is_empty());
        assert!(daily(&[(10, 1.0), (9, 100.0)]).is_empty());
        assert!(daily(&[(10, 1.0), (9, 100.0), (1, 19.0)]).is_empty());
        assert!(daily(&[(1, 6.0), (9, 1.0), (10, 100.0)]).is_empty());
        assert!(daily(&[(10, 1.0), (1, 100.0), (10, 1.0)]).is_empty());
        let threshold = 20.0 * (1.0 - 4.0 * f64::EPSILON);
        assert_eq!(daily(&[(10, 1.0), (10, threshold)])[0].times, 20.0);
        assert!(daily(&[(10, 1.0), (10, threshold - 1e-14)]).is_empty());
        assert!(daily(&[(10, f64::MIN_POSITIVE), (10, f64::MAX)]).is_empty());
    }

    #[test]
    fn measured_and_suggested_factors_round_differently() {
        let epsilon = f64::EPSILON;
        for (step, measured, times) in [
            (36.5, 37.0, 37.0),
            (50.0, 50.0, 50.0),
            (50.0 * (1.0 + 2.0 * epsilon), 50.0, 50.0),
            (50.0 * (1.0 + 6.0 * epsilon), 50.0, 100.0),
            (200.0 * (1.0 - 6.0 * epsilon), 200.0, 100.0),
            (200.0 * (1.0 - 2.0 * epsilon), 200.0, 200.0),
            (200.0, 200.0, 200.0),
            (825.0, 830.0, 1_000.0),
        ] {
            let found = daily(&[(10, 1.0), (10, step)]);
            assert_eq!(found.len(), 1, "{step}");
            assert_eq!(
                (found[0].measured, found[0].times),
                (measured, times),
                "{step}"
            );
        }
    }

    #[test]
    fn empty_weekdays_count_as_bars_but_not_as_evidence() {
        let rows = (0..23).flat_map(|day| {
            let volume = match day {
                4 | 22 => None,
                11 => Some(0.0),
                0..=10 => Some(74.0),
                _ => Some(2.0),
            };
            [(day * DAY, None), ((day + 1) * DAY - 1, volume)]
        });
        assert_eq!(
            changes(rows),
            [Change {
                start: 24,
                end: 46,
                larger: "before",
                times: 37.0,
                measured: 37.0,
                ratio: "1:37".into(),
            }]
        );
    }

    #[test]
    fn the_sixth_day_by_volume_sets_each_step_ten_days_apart() {
        let found = daily(&[(5, 1.0), (5, 2.0), (5, 40.0), (5, 74.0), (10, 0.09)]);
        assert_eq!(found.len(), 2);
        assert_eq!((found[0].start, found[0].end), (10, 20));
        assert_eq!((found[1].start, found[1].end), (20, 30));
        assert_eq!(found[0].ratio, "37:1");
        assert_eq!(found[1].ratio, "1:1000");
        assert_eq!(found[1].measured, 820.0);
    }

    #[test]
    fn small_additions_to_a_day_can_put_a_step_below_twenty() {
        let first = std::iter::once((0, Some(1.0)))
            .chain((1..=16).map(|time| (time, Some(f64::EPSILON / 2.0))));
        let rest = (1..20).map(|day| (day * DAY, Some(if day < 10 { 1.0 } else { 20.0 })));
        assert!(changes(first.chain(rest)).is_empty());
    }

    #[test]
    fn fractional_totals_tie_in_favor_of_the_earlier_change() {
        let rows = (0..26).flat_map(|day| {
            let (early, late) = match day {
                0..=9 => (0.1, 0.2),
                10..=15 => (3.0, 3.0),
                _ => (60.0, 60.0),
            };
            [(day * DAY, Some(early)), (day * DAY + 1, Some(late))]
        });
        let found = changes(rows);
        assert_eq!(found.len(), 1);
        assert_eq!((found[0].start, found[0].end), (20, 52));
        assert_eq!(found[0].larger, "behind");
        assert_eq!(found[0].ratio, "20:1");
    }

    #[test]
    fn only_a_selected_candidate_can_exclude_its_neighbors() {
        let adjacent = daily(&[(10, 1.0), (1, 20.0), (5, 400.0), (5, 800.0)]);
        assert_eq!(adjacent.len(), 1);
        assert_eq!((adjacent[0].start, adjacent[0].measured), (11, 800.0));
        let chain = daily(&[(10, 1.0), (6, 20.0), (6, 1_000.0), (10, 200_000.0)]);
        assert_eq!(chain.len(), 2);
        assert_eq!((chain[0].start, chain[0].end), (10, 22));
        assert_eq!((chain[1].start, chain[1].end), (22, 32));
    }

    #[test]
    fn the_last_supported_day_and_changes_beyond_twenty_are_included() {
        let days = 47_482;
        let found = changes((0..days).map(|day| {
            let volume = if day / 10 % 2 == 0 { 1.0 } else { 100.0 };
            ((day + 1) * DAY - 1, Some(volume))
        }));
        assert_eq!(found.len(), 4_747);
        assert_eq!(found.last().map(|change| change.end), Some(days as usize));
    }
}

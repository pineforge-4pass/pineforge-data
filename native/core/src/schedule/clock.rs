//! A correction must fit both sides of real trading breaks. Gaps within a
//! session are reported on the original grid; they never prove a clock move.

use super::{Schedule, Span, Walk};
use crate::report::{Report, Spots};
use crate::Bar;
use serde_json::{json, Value};
use std::cmp::Reverse;
use std::collections::BTreeSet;

mod evidence;
mod fallback;
mod moves;

use evidence::Evidence;

const MINUTE: i64 = 60_000;
const HOUR: i64 = 60 * MINUTE;
const DAY: i64 = 24 * HOUR;
const LIMIT: i64 = 14 * HOUR;
const BREAK_TOLERANCE: usize = 20;
const MIN_FIT_DIVISOR: usize = 5;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Clock {
    #[default]
    Session,
    Utc,
    Local,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(super) struct Grid {
    clock: Clock,
    pub(super) clip: bool,
}

const SESSION: Grid = Grid {
    clock: Clock::Session,
    clip: false,
};
const GRIDS: [Grid; 5] = [
    SESSION,
    Grid {
        clock: Clock::Utc,
        clip: false,
    },
    Grid {
        clock: Clock::Local,
        clip: false,
    },
    Grid {
        clock: Clock::Utc,
        clip: true,
    },
    Grid {
        clock: Clock::Local,
        clip: true,
    },
];

impl Grid {
    pub(super) fn start(self, span: Span, market: &Schedule, step: i64) -> i64 {
        let offset = match self.clock {
            Clock::Session => return span.opens,
            Clock::Utc => 0,
            Clock::Local => market.offset(span.opens),
        };
        span.opens - (span.opens + offset).rem_euclid(DAY) % step
    }
}

#[derive(Clone, Copy, Default)]
struct Shift {
    winter: i64,
    summer: Option<i64>,
    higher: Option<i64>,
    closing: bool,
}

impl Shift {
    fn distance(self, market: &Schedule, time: i64) -> i64 {
        if let (Some(summer), Some(higher)) = (self.summer, self.higher) {
            if market.offset(time) == higher {
                return summer;
            }
        }
        self.winter
    }

    fn seasonal(self) -> bool {
        self.summer.is_some() && (self.winter == 0 || self.summer == Some(0))
    }
}

#[derive(Clone, Copy)]
pub(super) struct Correction {
    shift: Shift,
    grid: Grid,
    original_matches: usize,
    proof: Evidence,
    either: bool,
}

impl Correction {
    fn priority(&self) -> (bool, bool, bool, bool, bool, i64, i64) {
        let winter = self.shift.winter;
        let summer = self.shift.summer.unwrap_or(winter);
        (
            !self.shift.closing,
            winter % HOUR != 0 || summer % HOUR != 0,
            winter % (HOUR / 2) != 0 || summer % (HOUR / 2) != 0,
            self.grid != SESSION,
            self.shift.summer.is_some(),
            winter.abs() + summer.abs(),
            -(winter + summer),
        )
    }
}

struct File<'a, F> {
    market: &'a Schedule,
    count: usize,
    at: &'a F,
    step: i64,
}

impl<F: Fn(usize) -> Bar> File<'_, F> {
    fn all(&self) -> Spots {
        let mut spots = Spots::default();
        let first = (self.at)(0);
        spots.add(
            Some(first.line),
            Some(first.time),
            Some((self.at)(self.count - 1).time),
            self.count,
            None,
        );
        spots
    }

    fn affected(&self, moves: impl Fn(i64) -> bool) -> Spots {
        let mut spots = Spots::default();
        let mut run = None;
        let mut last = 0;
        for index in 0..self.count {
            let bar = (self.at)(index);
            if moves(bar.time) {
                run.get_or_insert((index, bar.line, bar.time));
                last = bar.time;
            } else if let Some((start, line, first)) = run.take() {
                spots.add(Some(line), Some(first), Some(last), index - start, None);
            }
        }
        if let Some((start, line, first)) = run {
            spots.add(
                Some(line),
                Some(first),
                Some(last),
                self.count - start,
                None,
            );
        }
        spots
    }

    fn higher_offset(&self) -> Option<i64> {
        let first = self.market.offset((self.at)(0).time);
        let mut second = None;
        for index in 1..self.count {
            let offset = self.market.offset((self.at)(index).time);
            if offset != first {
                if (first - offset).abs() != HOUR || second.is_some_and(|other| offset != other) {
                    return None;
                }
                second = Some(offset);
            }
        }
        second.map(|offset| offset.max(first))
    }
}

pub(super) fn explain(
    market: &Schedule,
    count: usize,
    at: &impl Fn(usize) -> Bar,
    step: i64,
    ordered: bool,
) -> (Grid, Option<Correction>, bool) {
    if !ordered || count < 2 || !(1..DAY).contains(&step) || !market.rests() {
        return (SESSION, None, false);
    }
    let file = File {
        market,
        count,
        at,
        step,
    };
    let mut readings = Vec::with_capacity(GRIDS.len());
    for grid in GRIDS {
        if let Some(reading) = file.evidence(grid, Shift::default(), None) {
            if reading.misfit() == 0 {
                return (grid, None, true);
            }
            readings.push((grid, reading));
        }
    }
    let Some(&(mut best, original)) = readings.iter().min_by_key(|(_, reading)| {
        (
            !reading.eligible(count),
            Reverse(reading.fit),
            reading.wrong,
            reading.misfit(),
        )
    }) else {
        return (SESSION, None, false);
    };
    if best != SESSION && !best.clip && original.flat + original.varied > 0 {
        let clipped = Grid { clip: true, ..best };
        if readings.contains(&(clipped, original)) && file.same_pairs(best, clipped) {
            best = clipped;
        }
    }
    let plausible = original.eligible(count);
    let invisible = (plausible && original.invisible > 0).then_some(best);
    let mut original_fit = 0;
    for &(grid, reading) in &readings {
        if reading.eligible(count) {
            let fit = if invisible.is_some() {
                file.evidence(grid, Shift::default(), invisible)
                    .map_or(0, |item| item.fit)
            } else {
                reading.fit
            };
            original_fit = original_fit.max(fit);
        }
    }
    if (plausible && original_fit > 0 && original_fit == original.breaks - original.invisible)
        || (original.flat > 0 && original.flat >= original.varied)
    {
        return (best, None, true);
    }

    let mut whole_break = original_fit > 0;
    let mut choices = Vec::new();
    let mut trial = |shift: Shift| {
        if !shift.closing && shift.winter.abs() > LIMIT {
            return;
        }
        let earlier = shift.winter < 0 || shift.summer.is_some_and(|summer| summer < 0);
        let mut strongest: Option<Correction> = None;
        for &(grid, prior) in &readings {
            let Some(proof) = file.evidence(grid, shift, invisible) else {
                continue;
            };
            if !proof.eligible(count)
                || proof.fit == 0
                || proof.fit * MIN_FIT_DIVISOR < proof.breaks
            {
                continue;
            }
            whole_break = true;
            if (plausible && earlier)
                || proof.fit.saturating_sub(original_fit) * BREAK_TOLERANCE < proof.breaks
                || proof.fitted == 0
                || proof.fitted * MIN_FIT_DIVISOR < proof.moved
                || strongest.is_some_and(|item| item.proof.fit >= proof.fit)
            {
                continue;
            }
            strongest = Some(Correction {
                shift,
                grid,
                original_matches: prior.matches,
                proof,
                either: plausible || shift.closing,
            });
        }
        if let Some(item) = strongest {
            choices.push(item);
        }
    };
    if original.outside > 0 {
        trial(Shift {
            winter: -step,
            closing: true,
            ..Shift::default()
        });
    }
    let mut moves = BTreeSet::new();
    for &(grid, _) in &readings {
        file.moves(grid, &mut moves);
    }
    for &winter in &moves {
        trial(Shift {
            winter,
            ..Shift::default()
        });
    }
    if let Some(higher) = file.higher_offset() {
        let mut winters = BTreeSet::from([0, HOUR, -HOUR]);
        for shift in moves {
            winters.extend([shift, shift - HOUR, shift + HOUR]);
        }
        for winter in winters {
            for change in [HOUR, -HOUR] {
                trial(Shift {
                    winter,
                    summer: Some(winter + change),
                    higher: Some(higher),
                    closing: false,
                });
            }
        }
    }
    if let Some(most) = choices.iter().map(|item| item.proof.fit).max() {
        let winner = choices
            .into_iter()
            .filter(|item| (most - item.proof.fit) * BREAK_TOLERANCE < item.proof.breaks)
            .min_by_key(Correction::priority);
        return (best, winner, true);
    }
    (
        if plausible { best } else { SESSION },
        None,
        whole_break || invisible.is_some(),
    )
}

fn warning(
    report: &mut Report,
    kind: &str,
    spots: Spots,
    total: usize,
    values: Value,
    no_rule: bool,
) {
    if spots.count > 0 {
        report.tell(kind, "wrong", spots, Some(total), values);
        if no_rule {
            if let Some(finding) = report.findings.last_mut() {
                finding["no_rule"] = json!(true);
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(super) fn report(
    market: &Schedule,
    count: usize,
    at: &impl Fn(usize) -> Bar,
    step: i64,
    correction: Option<Correction>,
    decisive: bool,
    walk: &Walk,
    report: &mut Report,
) {
    if count == 0 || step >= DAY {
        return;
    }
    let file = File {
        market,
        count,
        at,
        step,
    };
    let Some(correction) = correction else {
        if !decisive {
            let unset = file.summer();
            let shifted = file.shifted(walk, unset.count > 0);
            warning(report, "no_summer_time", unset, count, json!({}), true);
            if let Some((kind, values)) = shifted {
                warning(report, kind, file.all(), count, values, true);
            }
        }
        return;
    };
    let Correction {
        shift,
        proof,
        original_matches,
        either,
        ..
    } = correction;
    let (kind, affected) = if shift.seasonal() {
        (
            "no_summer_time",
            file.affected(|time| shift.distance(market, time) != 0),
        )
    } else if shift.closing {
        ("closing_times", file.all())
    } else {
        ("other_time_zone", file.all())
    };
    let mut values = json!({});
    if !shift.seasonal() {
        let percent = |outside: usize| {
            let tenths = (count - outside) as u64 * 1000 / count as u64;
            if tenths % 10 == 0 {
                json!(tenths / 10)
            } else {
                json!(tenths as f64 / 10.0)
            }
        };
        values["inside_now"] = percent(walk.outside.count);
        values["inside_moved"] = percent(proof.outside);
    }
    if shift.closing && proof.short {
        warning(report, kind, affected, count, values, market.regular(step));
        return;
    }
    values["openings_now"] = json!(original_matches);
    values["openings_moved"] = json!(proof.matches);
    if kind == "other_time_zone" {
        values["move_minutes"] = json!(shift.winter.div_euclid(MINUTE));
        if let Some(summer) = shift.summer {
            values["move_minutes_summer"] = json!(summer.div_euclid(MINUTE));
        }
    }
    if either || (walk.at_close > 0 && walk.at_close == walk.outside.count) {
        values["either_way"] = json!(true);
    }
    let distance = if shift.winter == 0 {
        shift.summer.unwrap_or(0)
    } else {
        shift.winter
    };
    report.tell_clock(
        kind,
        affected,
        count,
        values,
        distance.div_euclid(MINUTE),
        proof.holes + proof.missing,
        walk.missing.count,
    );
}

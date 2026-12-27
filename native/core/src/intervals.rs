//! Evidence from the chronological, distinct openings. Keep observations in
//! bounded windows; requested edges count openings without enumerating bars.

use crate::{
    report::{ChangeSpots, Report, Spots},
    schedule::Schedule,
    size::{Size, Unit},
    stamp::{DAY, END},
    Bar,
};
use chrono::{DateTime, Duration, Months};
use serde_json::{json, Value};
use std::collections::BTreeMap;

pub(crate) fn validate_asked(asked: &Value) -> Result<(), &'static str> {
    const INVALID: &str = "asked needs whole milliseconds from 1970 to 2100 UTC";
    if !asked.is_null() && !asked.is_object() {
        return Err(INVALID);
    }
    let (start, end) = (&asked["from"], &asked["to"]);
    for bound in [start, end] {
        if !bound.is_null() && !bound.as_i64().is_some_and(|t| (0..=END).contains(&t)) {
            return Err(INVALID);
        }
    }
    if let (Some(from), Some(to)) = (start.as_i64(), end.as_i64()) {
        if from >= to {
            return Err("The start of the asked period must be earlier than its end");
        }
    }
    Ok(())
}

pub(crate) fn changes(
    count: usize,
    at: impl Fn(usize) -> Bar,
) -> Option<(Size, Size, ChangeSpots)> {
    let distances = count.checked_sub(1)?;
    let length = (distances / 4).clamp(20, 100);
    if distances < 2 * length {
        return None;
    }
    let strays = length / 50;
    let mut spots = ChangeSpots::default();
    let mut before = None;
    let mut current = None;
    let mut after = None;
    let (mut first, mut seen) = (0, 0);
    let mut sample = [0_i64; 100];
    let mut scratch = [0_i64; 100];
    let mut next = 0_usize;
    let mut previous = at(0).time;
    let mut turns = Turns::default();

    // Keep the overlap between consecutive windows: each distance is read
    // once, except for locating a transition after two windows disagree.
    for position in (0..distances).step_by(length / 2) {
        let start = position.min(distances - length);
        let overlap = next.saturating_sub(start);
        sample.copy_within(length - overlap..length, 0);
        for gap in &mut sample[overlap..length] {
            next += 1;
            let time = at(next).time;
            *gap = time - previous;
            previous = time;
        }
        scratch[..length].copy_from_slice(&sample[..length]);
        let sorted = &mut scratch[..length];
        let Some(size) = Size::from_distances(sorted) else {
            continue;
        };
        let short = sorted.partition_point(|&d| (d as f64) < 0.9 * size.ms as f64);
        let own = sorted.partition_point(|&d| (d as f64) < 1.1 * size.ms as f64) - short;
        if own * 2 < length || short > strays {
            continue;
        }
        before.get_or_insert(size);
        let old = *current.get_or_insert(size);
        if old != size {
            let turn = if size.ms < old.ms {
                turns.forward(&at, seen, distances, old.ms)
            } else {
                turns.backward(&at, start + strays + 1, size.ms)
            };
            if Some(old) != before {
                add_stretch(&mut spots, &at, first, turn, count);
                after.get_or_insert(old);
            }
            first = turn;
            current = Some(size);
        }
        seen = start;
    }
    if current != before {
        add_stretch(&mut spots, &at, first, count, count);
        after = after.or(current);
    }
    Some((before?, after?, spots))
}

// Similar sizes (e.g. 10 and 11 minutes) can alternate without any gap
// falling below 90% of the larger size. Never walk the whole prefix or
// suffix again at each such turn. Keys are bounded by the legal bar sizes.
#[derive(Default)]
struct Turns {
    next: BTreeMap<i64, usize>,
    last: BTreeMap<i64, (usize, usize)>,
}

impl Turns {
    fn forward(&mut self, at: impl Fn(usize) -> Bar, start: usize, end: usize, ms: i64) -> usize {
        if let Some(&turn) = self.next.get(&ms) {
            if turn >= start {
                return turn;
            }
        }
        let mut turn = start;
        while turn < end && (at(turn + 1).time - at(turn).time) as f64 >= 0.9 * ms as f64 {
            turn += 1;
        }
        self.next.insert(ms, turn);
        turn
    }

    fn backward(&mut self, at: impl Fn(usize) -> Bar, end: usize, ms: i64) -> usize {
        let (seen, earlier) = self.last.get(&ms).copied().unwrap_or_default();
        let mut turn = end;
        while turn > seen && (at(turn).time - at(turn - 1).time) as f64 >= 0.9 * ms as f64 {
            turn -= 1;
        }
        if turn == seen {
            turn = earlier;
        }
        self.last.insert(ms, (end, turn));
        turn
    }
}

fn add_stretch(
    spots: &mut ChangeSpots,
    at: impl Fn(usize) -> Bar,
    start: usize,
    end: usize,
    count: usize,
) {
    // The independent v26 walks can coincide or cross. Its exclusive end
    // of zero uses times[-1]. Keep signed distances out of storage indices.
    let last = end.checked_sub(1).unwrap_or(count - 1);
    spots.add(at(start), at(last).time, end as i64 - start as i64);
}

// Offsets always refer to the original opening. Thus a January 31 series
// clamps February but still opens on March 31. Inputs are bounded to 1970–2100.
pub(crate) fn away(time: i64, size: Size, count: i64) -> i64 {
    if size.unit != Unit::Month {
        return time + size.ms * count;
    }
    let months = Months::new((size.count * count).unsigned_abs() as u32);
    DateTime::from_timestamp_millis(time)
        .and_then(|stamp| {
            let utc = stamp.naive_utc();
            if count < 0 {
                utc.checked_sub_months(months)
            } else {
                utc.checked_add_months(months)
            }
        })
        .map_or(time, |stamp| stamp.and_utc().timestamp_millis())
}

pub(crate) fn gaps(count: usize, at: impl Fn(usize) -> Bar, size: Size) -> Spots {
    let mut spots = Spots::default();
    if count < 2 {
        return spots;
    }
    let mut previous = at(0);
    for index in 1..count {
        let bar = at(index);
        let missing = (bar.time - previous.time + size.ms / 2) / size.ms - 1;
        if missing > 0 {
            spots.add(
                Some(previous.line.max(bar.line)),
                Some(away(previous.time, size, 1)),
                Some(away(previous.time, size, missing)),
                missing as usize,
                None,
            );
        }
        previous = bar;
    }
    spots
}

fn allowance(size: Size, schedule: Option<&Schedule>) -> i64 {
    let Some(market) = schedule else {
        return 14 * DAY / size.ms;
    };
    if size.ms >= DAY {
        if !market.holidays_unknown() {
            return 1;
        }
        if size.unit == Unit::Day {
            return 10 / size.count;
        }
        return 10 * DAY / size.ms;
    }
    let ordinary = market.ordinary(size.ms);
    if market.holidays_unknown() {
        10 * ordinary
    } else {
        ordinary.min(10)
    }
}

#[derive(Default)]
struct Edge {
    first: i64,
    last: i64,
    count: i64,
}

impl Edge {
    fn include(&mut self, first: i64, last: i64, count: i64) {
        if self.count == 0 {
            self.first = first;
            self.last = last;
        } else {
            self.first = self.first.min(first);
            self.last = self.last.max(last);
        }
        self.count += count;
    }

    // Include only openings on the anchor's grid, in [start, end).
    fn grid(&mut self, start: i64, end: i64, anchor: i64, step: i64) {
        let first = start + (anchor - start).rem_euclid(step);
        if first < end {
            let extra = (end - 1 - first) / step;
            self.include(first, first + extra * step, 1 + extra);
        }
    }
}

fn requested_side(
    start: i64,
    end: i64,
    anchor: i64,
    size: Size,
    schedule: Option<&Schedule>,
) -> Result<Option<Edge>, &'static str> {
    if start >= end {
        return Ok(None);
    }
    let direction = if end <= anchor { -1 } else { 1 };
    let mut edge = Edge::default();
    match schedule {
        Some(market) if size.ms < DAY => {
            market.visit_spans(start, end, |open, close| {
                edge.grid(start.max(open), end.min(close), open, size.ms);
            })?;
        }
        Some(market) if size.unit == Unit::Day => {
            let origin = market.day_of(anchor)?;
            let mut traded = 0;
            for offset in 1..(end - start) / DAY + 4 {
                let shift = direction * offset;
                let day = origin
                    .checked_add_signed(Duration::days(shift))
                    .ok_or("invalid session date")?;
                if !market.trades(day)? {
                    continue;
                }
                traded += 1;
                if traded % size.count == 0 {
                    let opening = market.daily(anchor, shift)?;
                    if (start..end).contains(&opening) {
                        edge.include(opening, opening, 1);
                    }
                }
            }
        }
        _ if size.unit == Unit::Month => {
            for offset in 1..(end - start) / (28 * DAY) + 3 {
                let opening = away(anchor, size, direction * offset);
                if (start..end).contains(&opening) {
                    edge.include(opening, opening, 1);
                } else {
                    break;
                }
            }
        }
        _ => edge.grid(start, end, anchor, size.ms),
    }
    Ok((edge.count > allowance(size, schedule)).then_some(edge))
}

pub(crate) fn cut_short(
    first: Bar,
    last: i64,
    size: Size,
    schedule: Option<&Schedule>,
    asked: &Value,
    report: &mut Report,
) -> Result<(), String> {
    let mut spots = Spots::default();
    let mut side = "beginning";
    if let Some(start) = asked["from"].as_i64() {
        if let Some(edge) = requested_side(start, first.time, first.time, size, schedule)? {
            spots.add(
                Some(first.line),
                Some(edge.first),
                Some(edge.last),
                edge.count as usize,
                None,
            );
        }
    }
    if let Some(end) = asked["to"].as_i64() {
        if let Some(edge) = requested_side(last + 1, end, last, size, schedule)? {
            side = if spots.count > 0 { "both" } else { "end" };
            spots.add(
                None,
                Some(edge.first),
                Some(edge.last),
                edge.count as usize,
                None,
            );
        }
    }
    if spots.count > 0 {
        let values = json!({"bars": spots.count, "side": side});
        report.tell("cut_short", "wrong", spots, None, values);
    }
    Ok(())
}

//! Preserve emission order for row findings and expose a chronological
//! replay of the first bar at each timestamp for interval and market checks.
mod sort;

use crate::{
    report::{Spots, MOST_PLACES},
    storage::BarStore,
    Bar,
};
use sort::{Record, Sort};
use std::collections::BinaryHeap;

const BAR_RUN: usize = 131_072; // 8 MiB
const RANGE_RUN: usize = BAR_RUN / 2; // 2 MiB; at most one run per two bars
const SIGN: u64 = 1 << 63;
const MEMORY: &str = "not enough space to record duplicate bars";
const BAD_INDEX: &str = "invalid temporary bar order";

// Flip the sign bit so unsigned byte ordering includes pre-epoch timestamps.
// The ordinal breaks ties in emission order, even after a reader reversal.
fn record(index: usize, bar: Bar) -> Record<8> {
    let [open, high, low, close] = bar.prices;
    [
        bar.time as u64 ^ SIGN,
        index as u64,
        bar.line,
        open.to_bits(),
        high.to_bits(),
        low.to_bits(),
        close.to_bits(),
        bar.volume.to_bits(),
    ]
    .map(u64::to_be_bytes)
}

fn ordinal(value: u64, len: usize) -> Result<usize, String> {
    usize::try_from(value)
        .ok()
        .filter(|index| *index < len)
        .ok_or_else(|| BAD_INDEX.into())
}

#[derive(Default)]
pub(crate) struct Order {
    sorted: Option<BarStore>,
    // Allocated only on a repeat: at most 12,500,000 bytes for 100M bars.
    duplicates: Vec<u8>,
    pub(crate) same: usize,
    descending: bool,
}

impl Order {
    pub(crate) fn new(rows: &BarStore) -> Result<Self, String> {
        let (mut rising, mut falling, mut ties) = (true, true, false);
        let mut previous = None;
        for bar in rows.iter() {
            if let Some(time) = previous {
                rising &= bar.time >= time;
                falling &= bar.time <= time;
                ties |= bar.time == time;
                if !rising && !falling {
                    break;
                }
            }
            previous = Some(bar.time);
        }
        rows.status()?;
        if rising && !ties {
            return Ok(Self::default());
        }

        let mut order = Self::default();
        let mut sorted = BarStore::default();
        let mut first: Option<(usize, Bar)> = None;
        let mut descending = true;
        let mut accept = |index: usize, bar: Bar| -> Result<(), String> {
            if let Some((prior, original)) = first {
                if bar.time == original.time {
                    if order.duplicates.is_empty() {
                        let bytes = rows.len().div_ceil(8);
                        order
                            .duplicates
                            .try_reserve_exact(bytes)
                            .map_err(|_| MEMORY)?;
                        order.duplicates.resize(bytes, 0);
                    }
                    order.duplicates[index / 8] |= 1 << (index % 8);
                    if original.prices == bar.prices
                        && (original.volume == bar.volume
                            || (original.volume.is_nan() && bar.volume.is_nan()))
                    {
                        order.same += 1;
                    }
                    return Ok(());
                }
                descending &= prior > index;
            }
            first = Some((index, bar));
            sorted.push(bar)
        };
        if rising || falling {
            // Adjacent ties can be folded directly in emission order. Reverse
            // only after choosing each group's first representative.
            for (index, bar) in rows.iter().enumerate() {
                accept(index, bar)?;
            }
            rows.status()?;
            if falling {
                sorted.reverse();
            }
            descending = falling;
        } else {
            let mut runs = Sort::new(BAR_RUN);
            for (index, bar) in rows.iter().enumerate() {
                runs.push(record(index, bar))?;
            }
            rows.status()?;
            runs.finish(|item| {
                let [time, index, line, open, high, low, close, volume] =
                    item.map(u64::from_be_bytes);
                accept(
                    ordinal(index, rows.len())?,
                    Bar {
                        line,
                        time: (time ^ SIGN) as i64,
                        prices: [open, high, low, close].map(f64::from_bits),
                        volume: f64::from_bits(volume),
                    },
                )
            })?;
        }
        order.descending = sorted.len() > 1 && descending;
        order.sorted = Some(sorted);
        Ok(order)
    }

    pub(crate) fn chronological<'a>(&'a self, rows: &'a BarStore) -> &'a BarStore {
        self.sorted.as_ref().unwrap_or(rows)
    }

    pub(crate) fn descending(&self) -> bool {
        self.descending
    }

    pub(crate) fn repeated(&self, index: usize) -> bool {
        self.duplicates
            .get(index / 8)
            .is_some_and(|bits| bits & (1 << (index % 8)) != 0)
    }

    pub(crate) fn doubles(&self, rows: &BarStore) -> Result<Spots, String> {
        if self.duplicates.is_empty() {
            return Ok(Spots::default());
        }
        // Each contiguous run of extra rows contributes its entire closed
        // time range. A late run can bridge even the earliest two examples.
        let mut runs = Sort::new(RANGE_RUN);
        let mut index = 0;
        while index < rows.len() {
            if !self.repeated(index) {
                index += 1;
                continue;
            }
            let start = index;
            let (mut from, mut to) = (i64::MAX, i64::MIN);
            while self.repeated(index) {
                let time = rows.at(index).time;
                from = from.min(time);
                to = to.max(time);
                index += 1;
            }
            runs.push(
                [
                    from as u64 ^ SIGN,
                    start as u64,
                    to as u64,
                    (index - start) as u64,
                ]
                .map(u64::to_be_bytes),
            )?;
        }
        rows.status()?;
        let mut active: Option<Span> = None;
        let mut sample = Sample::default();
        runs.finish(|item| {
            let [from, start, to, count] = item.map(u64::from_be_bytes);
            let span = Span {
                start: ordinal(start, rows.len())?,
                from: (from ^ SIGN) as i64,
                to: to as i64,
                count: usize::try_from(count).map_err(|_| BAD_INDEX)?,
            };
            if let Some(last) = active.as_mut() {
                if span.from <= last.to {
                    last.to = last.to.max(span.to);
                    last.start = last.start.min(span.start);
                    last.count = last.count.checked_add(span.count).ok_or(BAD_INDEX)?;
                    return Ok(());
                }
                sample.add(*last)?;
            }
            active = Some(span);
            Ok(())
        })?;
        if let Some(last) = active {
            sample.add(last)?;
        }
        sample.spots(rows)
    }
}

// The heap keeps the earliest emission ordinals, independently of the
// chronological order in which disjoint unions are completed.
#[derive(Clone, Copy, Eq, Ord, PartialEq, PartialOrd)]
struct Span {
    start: usize,
    from: i64,
    to: i64,
    count: usize,
}

#[derive(Default)]
struct Sample {
    earliest: BinaryHeap<Span>,
    count: usize,
    places: usize,
    longest: usize,
}

impl Sample {
    fn add(&mut self, span: Span) -> Result<(), String> {
        self.count = self.count.checked_add(span.count).ok_or(BAD_INDEX)?;
        self.places += 1;
        self.longest = self.longest.max(span.count);
        if self.earliest.len() < MOST_PLACES {
            self.earliest.try_reserve(1).map_err(|_| MEMORY)?;
            self.earliest.push(span);
        } else if let Some(mut last) = self.earliest.peek_mut() {
            if span.start < last.start {
                *last = span;
            }
        }
        Ok(())
    }

    fn spots(self, rows: &BarStore) -> Result<Spots, String> {
        let mut result = Spots::default();
        for span in self.earliest.into_sorted_vec() {
            result.add(
                Some(rows.at(span.start).line),
                Some(span.from),
                Some(span.to),
                span.count,
                None,
            );
        }
        rows.status()?;
        result.set_totals(self.count, self.places, self.longest);
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn add(rows: &mut BarStore, time: i64, volume: f64) {
        rows.push(Bar {
            line: rows.len() as u64 + 2,
            time,
            prices: [-0.0, 12.0, -1.0, 4.0],
            volume,
        })
        .unwrap();
    }

    #[test]
    fn descending_ties_keep_the_first_emitted_bar_after_reader_reversal() {
        let mut rows = BarStore::default();
        for time in [2, 4, 4, 4, 9] {
            add(&mut rows, time, 1.0);
        }
        rows.reverse();
        let order = Order::new(&rows).unwrap();
        assert!(order.descending());
        assert_eq!(order.same, 2);
        assert!(order.repeated(2) && order.repeated(3));
        let firsts = order.chronological(&rows);
        assert_eq!(firsts.len(), 3);
        assert_eq!(firsts.at(1).line, 5);
        firsts.status().unwrap();
    }

    #[cfg(not(target_arch = "wasm32"))]
    #[test]
    fn a_late_bridge_crosses_both_sorts_before_sampling_in_emission_order() {
        use crate::report::Report;
        use serde_json::json;

        let n = RANGE_RUN + 3;
        let mut rows = BarStore::default();
        for time in (0..n).rev() {
            add(&mut rows, time as i64, f64::NAN);
            let volume = if time == n - 1 { 7.0 } else { f64::NAN };
            add(&mut rows, time as i64, volume);
        }
        // One new time separates the last run from this bridge. The final
        // extra bar agrees with its original, not with the changed copy.
        add(&mut rows, -1, 1.0);
        add(&mut rows, n as i64 - 2, f64::NAN);
        add(&mut rows, n as i64 - 1, f64::NAN);

        let order = Order::new(&rows).unwrap();
        assert!(order.descending());
        assert_eq!(order.same, n + 1);
        let firsts = order.chronological(&rows);
        assert_eq!(firsts.len(), n + 1);
        assert_eq!(firsts.at(0).time, -1);
        let last = firsts.at(n);
        assert_eq!(last.line, 2);
        assert!(last.volume.is_nan());
        assert!(last.prices[0].is_sign_negative());
        firsts.status().unwrap();

        let doubles = order.doubles(&rows).unwrap();
        assert_eq!(doubles.count, n + 2);
        assert_eq!(doubles.longest, 4);
        let mut report = Report::default();
        report.tell(
            "doubles",
            "stop",
            doubles,
            Some(rows.len()),
            json!({"same":order.same,"different":1}),
        );
        let finding = &report.findings[0];
        assert_eq!(finding["more_places"], n - 1 - MOST_PLACES);
        assert_eq!(finding["places"][0]["count"], 4);
        assert_eq!(finding["places"][0]["line"], 3);
        assert_eq!(finding["places"][1]["line"], 7);
    }
}

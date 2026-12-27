use crate::{
    report::{Report, Spots},
    size::{Size, Unit},
    stamp::{FileClock, DAY, MINUTE},
    Bar,
};
use chrono::{DateTime, NaiveDate};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

mod calendar;
mod clock;
mod periods;
mod walk;

type Result<T> = std::result::Result<T, &'static str>;
const DAY_MINUTES: i64 = DAY / MINUTE;
const WEEK_MINUTES: i64 = 7 * DAY_MINUTES;

// Wall minutes from Sunday midnight. The day on the label can differ from
// both the date of the opening and the date of the close.
#[derive(Clone, Copy, Debug)]
struct Part {
    start: i64,
    end: i64,
    day: i64,
    early: i64,
    late: i64,
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct Span {
    pub(crate) opens: i64,
    pub(crate) closes: i64,
    early: i64,
    late: i64,
    day: i64,
    begins: i64,
    unsure: bool,
}

#[derive(Clone, Debug)]
pub(crate) struct Schedule {
    zone: FileClock,
    parts: Vec<Part>,
    counts: [usize; 7],
    holidays: BTreeSet<i64>,
    changes: BTreeMap<i64, Vec<Part>>,
    holidays_unknown: bool,
    rests: bool,
}

fn date_at(time: i64) -> Result<NaiveDate> {
    DateTime::from_timestamp_millis(time)
        .map(|stamp| stamp.date_naive())
        .ok_or("invalid instant")
}

fn epoch_day(date: NaiveDate) -> i64 {
    date.signed_duration_since(NaiveDate::default()).num_days()
}

fn weekday(day: i64) -> i64 {
    (day + 4).rem_euclid(7)
}

impl Schedule {
    pub(crate) fn with_clocks(facts: &Value, clocks: &crate::Clocks) -> Result<Option<Self>> {
        // Missing or unreadable hours leave a check without a calendar.
        // They never select a default clock or suppress unrelated findings.
        Ok(Self::parse(facts, false, clocks).ok())
    }

    pub(crate) fn read(facts: &Value) -> Result<Self> {
        Self::parse(facts, true, &crate::Clocks::default())
    }

    #[cfg(test)]
    fn local_date(&self, time: i64) -> Result<NaiveDate> {
        date_at(time)?;
        date_at(self.zone.local(time))
    }

    fn offset(&self, time: i64) -> i64 {
        self.zone.offset(time)
    }

    #[cfg(test)]
    fn spans(&self, day: NaiveDate) -> Result<Vec<(i64, i64)>> {
        Ok(self
            .sessions_on(epoch_day(day))
            .map(|span| (span.opens, span.closes))
            .collect())
    }
}

// Keep the extent and count, not one entry per missing second.
#[derive(Default)]
struct Range {
    first: i64,
    last: i64,
    count: usize,
}

impl Range {
    fn include(&mut self, from: i64, to: i64, count: usize) {
        if count == 0 {
            return;
        }
        if self.count == 0 {
            self.first = from;
            self.last = to;
        } else {
            self.first = self.first.min(from);
            self.last = self.last.max(to);
        }
        self.count += count;
    }

    fn flush(&mut self, spots: &mut Spots, line: u64) {
        if self.count > 0 {
            spots.add(
                Some(line),
                Some(self.first),
                Some(self.last),
                self.count,
                None,
            );
            self.count = 0;
        }
    }
}

#[derive(Default, Clone, Copy)]
struct Edges {
    nights: usize,
    struck: usize,
    openings: usize,
    punctual: usize,
    late: usize,
    behind: usize,
}

#[derive(Default)]
struct Walk {
    missing: Spots,
    empty: Spots,
    outside: Spots,
    at_close: usize,
    edges: BTreeMap<(i64, i64), Edges>,
    inside: usize,
    days: usize,
    short_close: bool,
}

impl Schedule {
    pub(crate) fn check(
        &self,
        count: usize,
        at: impl Fn(usize) -> Bar,
        size: Option<Size>,
        ordered: bool,
        report: &mut Report,
    ) -> Result<()> {
        if count == 0 {
            return Ok(());
        }
        if size.is_some_and(|s| s.ms >= DAY) && self.odd_hour(count, &at) {
            let mut all = Spots::default();
            all.add(
                Some(at(0).line),
                Some(at(0).time),
                Some(at(count - 1).time),
                count,
                None,
            );
            report.tell("odd_hour", "look", all, Some(count), json!({}));
        }
        if let Some(period) = size.filter(|s| matches!(s.unit, Unit::Week | Unit::Month)) {
            if ordered {
                self.period_gaps(count, &at, period, report)?;
            }
            return Ok(());
        }
        let walk = if let Some(period) = size.filter(|s| s.unit == Unit::Day) {
            self.walk_days(count, &at, period.count)?
        } else {
            let step = size.map_or(0, |s| s.ms);
            let (grid, correction, decisive) = clock::explain(self, count, &at, step, ordered);
            let walk = self.walk_hours(count, &at, step, grid);
            if step < DAY {
                clock::report(self, count, &at, step, correction, decisive, &walk, report);
            }
            walk
        };
        if ordered {
            let total = walk.inside + walk.missing.count;
            let longest = walk.missing.longest;
            report.tell(
                "missing_bars",
                "look",
                walk.missing,
                Some(total),
                json!({"longest":longest}),
            );
            report.tell("empty_days", "look", walk.empty, Some(walk.days), json!({}));
        }
        report.tell(
            "outside_hours",
            "look",
            walk.outside,
            Some(count),
            json!({}),
        );
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::Schedule;
    use crate::stamp::test_host;
    use chrono::{DateTime, NaiveDate};
    use serde_json::{json, Value};

    fn date(text: &str) -> NaiveDate {
        text.parse().unwrap()
    }

    fn stamp(text: &str) -> i64 {
        DateTime::parse_from_rfc3339(text)
            .unwrap()
            .timestamp_millis()
    }

    fn read(facts: &Value) -> Schedule {
        Schedule::parse(facts, true, &test_host::clocks()).unwrap()
    }

    fn schedule(timezone: &str, session: &str) -> Schedule {
        read(&json!({"timezone":timezone,"session":session}))
    }

    #[test]
    fn local_open_and_midnight_follow_the_clock_change() {
        let day = schedule("America/New_York", "0930-1600");
        assert_eq!(
            day.spans(date("2025-03-07")).unwrap()[0].0,
            stamp("2025-03-07T14:30:00Z")
        );
        assert_eq!(
            day.spans(date("2025-03-10")).unwrap()[0].0,
            stamp("2025-03-10T13:30:00Z")
        );
        assert!(day.spans(date("2025-03-09")).unwrap().is_empty());
        let continuous = schedule("America/New_York", "24x7");
        for (sunday, hours) in [("2025-03-09", 23), ("2025-11-02", 25)] {
            let (open, close) = continuous.spans(date(sunday)).unwrap()[0];
            assert_eq!(close - open, hours * 3_600_000);
            assert_eq!(continuous.local_date(close - 1).unwrap(), date(sunday));
            assert_eq!(
                continuous.local_date(close).unwrap(),
                date(sunday).succ_opt().unwrap()
            );
        }
    }

    #[test]
    fn the_trading_date_controls_holidays_and_weekends() {
        let night = read(&json!({
            "timezone":"America/Chicago","session":"1700-1600:23456","session_holidays":[20250107]
        }));
        assert!(night.spans(date("2025-01-05")).unwrap().is_empty());
        assert_eq!(
            night.spans(date("2025-01-06")).unwrap(),
            [(stamp("2025-01-05T23:00:00Z"), stamp("2025-01-06T22:00:00Z"))]
        );
        assert!(night.spans(date("2025-01-07")).unwrap().is_empty());
    }

    #[test]
    fn a_weekend_mask_applies_to_every_split() {
        let weekend = schedule("UTC", "1400-1500,0900-1000:17");
        assert_eq!(weekend.spans(date("2025-01-04")).unwrap().len(), 2);
        assert_eq!(
            weekend.spans(date("2025-01-05")).unwrap(),
            [
                (stamp("2025-01-05T09:00:00Z"), stamp("2025-01-05T10:00:00Z")),
                (stamp("2025-01-05T14:00:00Z"), stamp("2025-01-05T15:00:00Z")),
            ]
        );
        assert!(weekend.spans(date("2025-01-06")).unwrap().is_empty());
    }

    #[test]
    fn a_skipped_boundary_moves_forward_and_a_repeated_one_uses_its_first_instant() {
        for (hours, sunday, open, close) in [
            (
                "0230-0500:1",
                "2025-03-09",
                "2025-03-09T07:30:00Z",
                "2025-03-09T09:00:00Z",
            ),
            (
                "0000-0130:1",
                "2025-11-02",
                "2025-11-02T04:00:00Z",
                "2025-11-02T05:30:00Z",
            ),
        ] {
            assert_eq!(
                schedule("America/New_York", hours)
                    .spans(date(sunday))
                    .unwrap(),
                [(stamp(open), stamp(close))]
            );
        }
    }

    #[test]
    fn malformed_or_unsupported_facts_are_not_defaulted() {
        for hours in [
            "",
            "900-1000",
            "2400-0100",
            "1260-1500",
            "0900-2401",
            "0900-1100,",
            "0900-1200,1100-1300",
            "1800-0400,1700-1900",
            "0900-1500:",
            "0900-1500:08",
            "0900-1500:23:4",
            "24x7:1",
            "éé-1000",
        ] {
            assert!(
                Schedule::read(&json!({"timezone":"UTC","session":hours})).is_err(),
                "{hours}"
            );
        }
        for facts in [
            json!({"timezone":"Mars/Phobos","session":"24x7"}),
            json!({"session":"24x7"}),
            json!({"timezone":"UTC"}),
            json!({"timezone":"UTC","session":"24x7","session_holidays":[20250229]}),
            json!({"timezone":"UTC","session":"24x7","session_holidays":["20250101"]}),
            json!({"timezone":"UTC","session":"24x7","session_corrections":{"20250102":"0900-1200"}}),
        ] {
            assert!(Schedule::read(&facts).is_err(), "{facts}");
        }
        assert!(schedule("UTC", "24x7").local_date(i64::MAX).is_err());
    }
}

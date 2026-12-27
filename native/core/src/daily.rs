//! Read the meaning of daily timestamps from the reader's bounded lookahead.
//! A label's clock need not be the clock used for the final market opening.

use crate::{
    schedule::Schedule,
    stamp::{near, FileClock, DAY, HOUR, MINUTE},
};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

fn midnight(ms: i64) -> i64 {
    ms.div_euclid(DAY) * DAY
}

fn weekday(ms: i64) -> usize {
    (ms.div_euclid(DAY) + 4).rem_euclid(7) as usize
}

// Keep the original weekday groups: two periods on the same mask can be
// separated by a break. A break, unlike the last close, is not a day label.
struct Part<'a> {
    start: i64,
    end: i64,
    before: i64,
    days: &'a str,
}

impl Part<'_> {
    fn overnight(&self) -> bool {
        self.end > 0 && self.end <= self.start
    }
}

fn wall_time(text: &str) -> Option<i64> {
    let hhmm = text.get(..4)?.parse::<i64>().ok()?;
    Some(hhmm / 100 * HOUR + hhmm % 100 * MINUTE)
}

// Schedule validates the full session grammar. For reading labels, extended
// hours and the day offset on a close do not change its printed wall time.
fn parts(session: &str) -> Option<Vec<Part<'_>>> {
    let mut result = Vec::new();
    let text = if session.eq_ignore_ascii_case("24x7") {
        "0000-2400"
    } else {
        session
    };
    for group in text.split('|') {
        let (hours, days) = group.split_once(':').unwrap_or((group, ""));
        for period in hours.split(',') {
            let (start, end) = period.split_once('-')?;
            let before = match start.split_once('F') {
                None => 0,
                Some((_, "")) => 1,
                Some((_, digits)) => digits.parse().ok()?,
            };
            result.push(Part {
                start: wall_time(start)?,
                end: wall_time(end)?,
                before,
                days,
            });
        }
    }
    Some(result)
}

pub(crate) struct Openings {
    clock: FileClock,
    weekdays: [bool; 7],
    trading: [bool; 7],
    starts: [i64; 7],
    starts_at_midnight: bool,
    closes: BTreeSet<i64>,
    changed: BTreeMap<i64, (i64, i64)>,
    calendar: Option<Schedule>,
}

impl Openings {
    pub(crate) fn from_facts(facts: &Value, clocks: &crate::Clocks) -> Option<Self> {
        Self::read(facts, facts.get("session_corrections"), clocks)
    }

    pub(crate) fn from_market(market: &Value, clocks: &crate::Clocks) -> Option<Self> {
        Self::read(market, None, clocks)
    }

    fn read(hours: &Value, corrections: Option<&Value>, clocks: &crate::Clocks) -> Option<Self> {
        let zone = crate::layout::trim(hours.get("timezone")?.as_str()?);
        let text = crate::layout::trim(hours.get("session")?.as_str()?);
        let clock = clocks.market(zone).ok()?;
        // A holiday does not change where the date label would open. Only a
        // replacement session changes the interpretation of the stamp.
        let (calendar, changed) = if let Some(corrections) = corrections
            .and_then(Value::as_array)
            .filter(|items| !items.is_empty())
        {
            let calendar = Schedule::with_clocks(
                &json!({
                    "timezone": zone, "session": text, "session_corrections": corrections
                }),
                clocks,
            )
            .ok()??;
            let changed = calendar.corrected_hours();
            ((!changed.is_empty()).then_some(calendar), changed)
        } else {
            if !Schedule::valid_session(text) {
                return None;
            }
            (None, BTreeMap::new())
        };
        let clean: String = text
            .chars()
            .filter(|&c| c != '\u{feff}' && (c == '\u{85}' || !c.is_whitespace()))
            .collect();
        let parts = parts(&clean)?;
        let mut weekdays = [text.eq_ignore_ascii_case("24x7"); 7];
        let mut trading = [false; 7];
        let mut starts = [0; 7];
        for index in 0..7 {
            let digit = b'1' + index as u8;
            let today =
                |part: &&Part<'_>| part.days.is_empty() || part.days.as_bytes().contains(&digit);
            weekdays[index] |= parts.iter().any(|p| {
                if p.days.is_empty() {
                    (1..=5).contains(&index)
                } else {
                    p.days.as_bytes().contains(&digit)
                }
            });
            let count = parts.iter().filter(today).count();
            trading[index] = count > 0;
            // On a non-trading date still map to the usual opening. This
            // preserves the row so the hours check can report it as outside.
            let single = if count == 0 {
                parts.len() == 1
            } else {
                count == 1
            };
            starts[index] = parts
                .iter()
                .filter(|part| count == 0 || today(part))
                .map(|part| {
                    let before = if part.before == 0 && single && part.overnight() {
                        1
                    } else {
                        part.before
                    };
                    part.start - before * DAY
                })
                .min_by_key(|&start| (start < 0, start))?;
        }
        let mut groups = BTreeMap::<&str, usize>::new();
        let mut openings = BTreeSet::new();
        for part in &parts {
            *groups.entry(part.days).or_default() += 1;
            openings.insert(part.start);
        }
        let mut last = BTreeMap::<&str, i64>::new();
        for part in &parts {
            if !part.overnight() || part.before > 0 || groups[part.days] == 1 {
                let close = last.entry(part.days).or_default();
                *close = (*close).max(part.end);
            }
        }
        let closes = last
            .into_values()
            .filter(|end| (1..DAY).contains(end) && !openings.contains(end))
            .collect();
        Some(Self {
            clock,
            weekdays,
            trading,
            starts,
            starts_at_midnight: openings.contains(&0),
            closes,
            changed,
            calendar,
        })
    }

    pub(crate) fn changed(&self) -> bool {
        !self.changed.is_empty()
    }

    pub(crate) fn open(&self, day: i64) -> i64 {
        if let Some(&(open, _)) = self.changed.get(&day.div_euclid(DAY)) {
            return open;
        }
        self.clock.opening(day + self.starts[weekday(day)])
    }

    fn trading_day(&self, ms: i64) -> i64 {
        let mut day = midnight(self.clock.local(ms)) + DAY;
        for _ in 0..8 {
            if self.trading[weekday(day)] && self.open(day) <= ms {
                break;
            }
            day -= DAY;
        }
        day
    }

    fn corrected_closes(&self, first: i64, second: i64) -> bool {
        let Some(calendar) = &self.calendar else {
            return false;
        };
        let a = self.clock.local(first).div_euclid(DAY);
        let b = self.clock.local(second).div_euclid(DAY);
        a.abs_diff(b) == 1
            && (self.changed.contains_key(&a) || self.changed.contains_key(&b))
            && [(a, first), (b, second)].into_iter().all(|(day, stamp)| {
                calendar.sessions_on(day).map(|span| span.closes).max() == Some(stamp)
            })
    }
}

#[derive(Clone, Debug)]
pub(crate) struct DayMark {
    pub(crate) name: &'static str,
    pub(crate) newest: Option<i64>,
    clock: Option<FileClock>,
    substitute: Option<i64>,
    shift: i64,
    last_minute: bool,
}

impl DayMark {
    fn new(name: &'static str, clock: Option<FileClock>) -> Self {
        Self {
            name,
            clock,
            newest: None,
            substitute: None,
            shift: 0,
            last_minute: false,
        }
    }

    fn shifted(self, shift: i64) -> Self {
        Self {
            name: if shift < 0 { "day_end" } else { "day_before" },
            shift,
            ..self
        }
    }

    pub(crate) fn require_last_minute(&self) -> bool {
        self.last_minute
    }

    pub(crate) fn local(&self, ms: i64) -> i64 {
        self.clock.as_ref().map_or(ms, |clock| clock.local(ms))
    }

    pub(crate) fn date(&self, ms: i64) -> i64 {
        if self.newest == Some(ms) {
            if let Some(day) = self.substitute {
                return day;
            }
        }
        midnight(self.local(ms)) + self.shift * DAY
    }
}

fn distinct(mut times: Vec<i64>) -> Vec<i64> {
    times.sort_unstable();
    times.dedup();
    times
}

fn daily(times: Vec<i64>) -> Vec<i64> {
    let dates = distinct(times);
    // Python usual(): the modal gap among the first 101 distinct dates,
    // with frequency ties broken by the shorter gap.
    let mut counts = BTreeMap::<i64, usize>::new();
    for pair in dates.windows(2).take(100) {
        *counts.entry(pair[1] - pair[0]).or_default() += 1;
    }
    if counts
        .into_iter()
        .max_by_key(|&(gap, count)| (count, -gap))
        .is_some_and(|(gap, _)| gap == DAY)
    {
        dates
    } else {
        Vec::new()
    }
}

pub(crate) fn daily_dates(moments: &[i64]) -> Vec<i64> {
    daily(moments.to_vec())
}

fn day_position(dates: &[i64], market: Option<&Openings>) -> Option<i64> {
    let (&first, &last) = (dates.first()?, dates.last()?);
    let mut counts = [0_i64; 7];
    for &date in dates {
        counts[weekday(date)] += 1;
    }
    if let Some(market) = market.filter(|m| !m.weekdays.iter().all(|&day| day)) {
        let closed = |shift: usize| -> i64 {
            (0..7)
                .filter(|&day| !market.weekdays[(day + shift) % 7])
                .map(|day| counts[day])
                .sum()
        };
        let (before, same, after) = (closed(6), closed(0), closed(1));
        let fewest = before.min(after);
        if same == 0 || 4 * same < fewest {
            return Some(0);
        }
        if 4 * fewest < same {
            if after < before {
                return Some(1);
            }
            // One exceptional Saturday does not prove the dates were written
            // a day late. Require the pattern on two different weeks.
            let mut evidence = dates.iter().copied().filter(|&day| {
                let index = weekday(day);
                !market.weekdays[index] && market.weekdays[(index + 6) % 7]
            });
            let earliest = evidence.next()?;
            return (evidence.next_back()? - earliest >= 7 * DAY).then_some(-1);
        }
    }
    let absent = |day: usize, minimum: i64| {
        let offset = ((day + 7 - weekday(first)) % 7) as i64;
        let possible = 1 + (last - (first + offset * DAY)).div_euclid(7 * DAY);
        possible >= minimum && 4 * counts[day] < possible
    };
    if absent(6, 1) && absent(0, 1) {
        return Some(0);
    }
    if absent(0, 1) && absent(1, 2) {
        return (counts[6] >= 2).then_some(-1);
    }
    absent(6, 2).then_some(0)
}

fn session_dates(moments: &[i64], market: &Openings) -> Vec<i64> {
    if daily_dates(moments).is_empty() {
        return Vec::new();
    }
    let mut openings = Vec::with_capacity(moments.len());
    for &ms in moments {
        let day = midnight(market.clock.local(ms));
        if market.open(day) == ms {
            openings.push(day);
        } else if market.open(day + DAY) == ms {
            openings.push(day + DAY);
        } else {
            // A regular evening time after the last close can be a broker's
            // date label. An arbitrary daytime hour is not enough.
            let hour = market.clock.local(moments[0]).rem_euclid(DAY);
            if market.closes.last().is_some_and(|&close| hour > close)
                && moments
                    .iter()
                    .all(|&t| market.clock.local(t).rem_euclid(DAY) == hour)
            {
                return daily(
                    moments
                        .iter()
                        .map(|&t| midnight(market.clock.local(t)))
                        .collect(),
                );
            }
            return Vec::new();
        }
    }
    daily(openings)
}

fn close_mark(times: &[i64], newest: i64, market: &Openings) -> Option<DayMark> {
    let &latest = market.closes.last()?;
    let mut matched = 0;
    let mut mark = DayMark::new("close", Some(market.clock.clone()));
    for &ms in times {
        let shown = market.clock.local(ms);
        let hour = shown.rem_euclid(DAY);
        if hour == 0 {
            return None;
        }
        let closed = if let Some(&(_, close)) = market.changed.get(&shown.div_euclid(DAY)) {
            if ms > close {
                return None;
            }
            ms == close
        } else {
            if hour > latest {
                return None;
            }
            market.closes.contains(&hour)
        };
        matched += usize::from(closed);
        if ms == newest && !closed {
            mark.newest = Some(newest);
        }
    }
    (2 * matched > times.len()).then_some(mark)
}

/// Only successfully parsed, in-range times from the reader's pending records.
/// The reader retains their line numbers, including for a newest-first file.
pub(crate) struct Sample<'a> {
    pub(crate) moments: &'a [i64],
    pub(crate) clocks: &'a crate::Clocks,
    pub(crate) clock: Option<&'a FileClock>,
    pub(crate) labels: Option<&'a Openings>,
    pub(crate) answer: Option<&'a str>,
    pub(crate) descending: bool,
    pub(crate) complete: bool,
    pub(crate) corrected_daily: bool,
    pub(crate) midnight: bool,
    pub(crate) date_only: bool,
    pub(crate) has_2400: bool,
    pub(crate) written_end: bool,
    pub(crate) may_be_daily: bool,
    pub(crate) allow_labels: bool,
    pub(crate) beginning: bool,
    pub(crate) closing_only: bool,
    pub(crate) paired_close: bool,
    /// The downloader's own form: its times are openings.
    pub(crate) openings: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Decision {
    Continue,
    Ask(i64),
    MissingTime,
    Answered(&'static str),
}

fn day_mark(sample: &Sample<'_>) -> Option<DayMark> {
    let times = sample.moments;
    let market = sample.labels;
    let (&newest, others) = if sample.descending {
        times.split_first()?
    } else {
        times.split_last()?
    };
    let &previous = if sample.descending {
        others.first()?
    } else {
        others.last()?
    };

    // Nearby stamps are normally intraday. To overrule that, every short
    // pair must be consecutive local closes with a correction on one day.
    if let Some(market) = market.filter(|_| sample.corrected_daily) {
        let mut short = times.windows(2).filter(|p| near(p[0], p[1])).peekable();
        if short.peek().is_some() && short.all(|p| market.corrected_closes(p[0], p[1])) {
            return close_mark(times, newest, market);
        }
    }
    if others.windows(2).any(|p| near(p[0], p[1])) {
        return None;
    }
    let candidates = [
        Some(DayMark::new("midnight_utc", None)),
        sample
            .clock
            .map(|clock| DayMark::new("midnight", Some(clock.clone()))),
        market.map(|m| DayMark::new("midnight", Some(m.clock.clone()))),
    ];
    // A session starting at midnight is already at the right instant. Its
    // market clock can still provide evidence for a last-minute stamp below.
    let n = if market.is_some_and(|m| m.starts_at_midnight) {
        2
    } else {
        3
    };
    for mark in candidates[..n].iter().flatten() {
        if others.iter().any(|&ms| mark.local(ms).rem_euclid(DAY) != 0) {
            continue;
        }
        let hour = mark.local(newest).rem_euclid(DAY);
        if hour == 0 {
            return Some(mark.clone());
        }
        if !sample.complete || others.len() < 2 {
            continue;
        }
        let before = mark.date(previous);
        let day = if let Some(market) = market {
            let day = market.trading_day(newest);
            if market.open(day) == newest && market.open(before) == previous {
                continue;
            }
            if day <= before && midnight(market.clock.local(previous)) == before {
                continue;
            }
            day
        } else {
            let day = mark.date(newest);
            if hour == HOUR || hour == DAY - HOUR || day <= before {
                continue;
            }
            day
        };
        return Some(DayMark {
            newest: Some(newest),
            substitute: Some(day.max(before)),
            ..mark.clone()
        });
    }
    if others.len() >= 4 {
        for mark in candidates.into_iter().flatten() {
            if others
                .iter()
                .any(|&ms| mark.local(ms).rem_euclid(DAY) < DAY - MINUTE)
            {
                continue;
            }
            if !daily(times.iter().map(|&ms| mark.date(ms)).collect()).is_empty() {
                let partial = sample.complete && mark.local(newest).rem_euclid(DAY) < DAY - MINUTE;
                return Some(DayMark {
                    name: "day_end",
                    newest: partial.then_some(newest),
                    last_minute: !sample.complete,
                    ..mark
                });
            }
        }
    }
    if near(newest, previous) {
        return None;
    }
    close_mark(times, newest, market?)
}

impl Sample<'_> {
    fn answer(&self) -> Option<&'static str> {
        match self.answer {
            Some("end") => Some("end"),
            Some("unknown") => Some("unknown"),
            Some(_) => Some("beginning"),
            None => self.openings.then_some("beginning"),
        }
    }

    fn broker_close(&self, mark: DayMark, dates: &[i64]) -> (Option<DayMark>, Decision) {
        // The close at 17:00 New York can also begin the next broker day.
        let Ok(eastern) = self.clocks.market("America/New_York") else {
            return (Some(mark), Decision::Continue);
        };
        if self
            .moments
            .iter()
            .any(|&ms| Some(ms) != mark.newest && eastern.local(ms).rem_euclid(DAY) != 17 * HOUR)
        {
            return (Some(mark), Decision::Continue);
        }
        let sunday = dates.iter().any(|&day| weekday(day) == 0);
        let friday = dates.iter().any(|&day| weekday(day) == 5);
        if sunday && !friday {
            return (Some(mark.shifted(1)), Decision::Continue);
        }
        if mark.newest.is_some() {
            return (Some(mark), Decision::Continue);
        }
        if self.beginning || self.paired_close {
            return (None, Decision::Continue);
        }
        if friday && !sunday {
            return (Some(mark), Decision::Continue);
        }
        if let Some(answer) = self.answer() {
            let chosen = if answer == "end" {
                mark
            } else {
                mark.shifted(1)
            };
            return (Some(chosen), Decision::Answered(answer));
        }
        let decision = if dates.len() >= 5 {
            Decision::Ask(mark.shifted(1).date(self.moments[0]))
        } else {
            Decision::Continue
        };
        (None, decision)
    }

    fn day_stamp(&self, mark: Option<DayMark>, dates: &[i64]) -> (Option<DayMark>, Decision) {
        if self.beginning || self.paired_close {
            return (mark, Decision::Continue);
        }
        let fallback = DayMark::new("midnight", None);
        let (shift, decision) = if let Some(shift) = day_position(dates, self.labels) {
            (shift, Decision::Continue)
        } else if let Some(answer) = self.answer() {
            (
                if answer == "end" { -1 } else { 0 },
                Decision::Answered(answer),
            )
        } else {
            let weekend = dates.iter().any(|&day| matches!(weekday(day), 0 | 6));
            if dates.len() < 5 || !(self.labels.is_some() || weekend || self.closing_only) {
                return (mark, Decision::Continue);
            }
            let date = mark.as_ref().unwrap_or(&fallback).date(self.moments[0]);
            return (mark, Decision::Ask(date));
        };
        if shift == 0 {
            (mark, decision)
        } else {
            (Some(mark.unwrap_or(fallback).shifted(shift)), decision)
        }
    }
}

/// Decide once, before replaying the stored sample. The mapper is also used
/// for every subsequent record without retaining any additional observations.
pub(crate) fn resolve(sample: Sample<'_>) -> (Option<DayMark>, Decision) {
    let already_dated = sample.midnight || sample.date_only || sample.has_2400;
    let mut mark = if sample.written_end {
        Some(DayMark::new("day_end", None))
    } else if sample.allow_labels && !already_dated {
        day_mark(&sample)
    } else {
        None
    };
    let dates = if !sample.may_be_daily {
        Vec::new()
    } else if let Some(mark) = &mark {
        daily(sample.moments.iter().map(|&ms| mark.date(ms)).collect())
    } else if already_dated {
        daily_dates(sample.moments)
    } else if let Some(labels) = sample.labels {
        session_dates(sample.moments, labels)
    } else {
        Vec::new()
    };
    let mut decision = Decision::Continue;
    if dates.is_empty() {
        if sample.beginning {
            mark = mark.filter(|m| m.name != "close");
        } else if sample.may_be_daily {
            if let Some(close) = mark.take_if(|m| m.name == "close" && m.newest.is_none()) {
                let sparse = distinct(sample.moments.iter().map(|&ms| close.date(ms)).collect());
                (mark, decision) = sample.broker_close(close, &sparse);
            }
        }
        if sample.closing_only && !matches!(decision, Decision::Ask(_)) {
            return (None, Decision::MissingTime);
        }
        return (mark, decision);
    }
    if let Some(labels) = sample.labels.filter(|_| !already_dated) {
        if let Some(close) = mark.take_if(|m| m.name == "close") {
            return sample.broker_close(close, &dates);
        }
        if mark.is_none() && !sample.beginning && day_position(&dates, sample.labels) == Some(1) {
            mark = Some(DayMark::new("day_before", Some(labels.clock.clone())).shifted(1));
        }
    }
    if sample.midnight
        || mark
            .as_ref()
            .is_some_and(|m| m.newest.is_none() && matches!(m.name, "midnight" | "midnight_utc"))
    {
        return sample.day_stamp(mark, &dates);
    }
    (mark, decision)
}

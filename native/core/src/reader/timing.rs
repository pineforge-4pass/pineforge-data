use super::*;
use crate::{
    daily::{self, Decision, Sample},
    size::{Size, Unit},
    stamp::{Written, DAY, END, HOUR, MINUTE},
};

// What pineforge-fetch writes: this time, in milliseconds, is the opening of each bar.
const OPENINGS: [&str; 6] = ["timestamp", "open", "high", "low", "close", "volume"];

fn records(pending: &[Waiting]) -> impl Iterator<Item = &Saved> {
    pending.iter().filter_map(|item| match item {
        Waiting::Record(row) => Some(row),
        Waiting::Fault(_) => None,
    })
}

impl Reader {
    pub(super) fn initialize(&mut self) -> Result<(), String> {
        if self.initialized {
            return Ok(());
        }
        self.quotable = true;
        self.decimal = match self.told["decimal"].as_str() {
            Some(",") => Some(true),
            Some(".") => Some(false),
            _ => None,
        };
        self.clock = self.told["clock"]
            .as_str()
            .map(|name| self.clocks.file(name))
            .transpose()?;
        if let Some(size) = self.told.get("closing") {
            self.closing = match size.as_str() {
                Some(size) => stamp::closing_length(size)?,
                None => stamp::closing_length(&size.to_string())?,
            };
        }
        let size = self.bar.as_deref().and_then(Size::option);
        self.intraday = size.is_some_and(|s| matches!(s.unit, Unit::Minute | Unit::Second));
        self.may_be_daily = size.is_none_or(|s| s.unit == Unit::Day && s.count == 1);
        self.market = Openings::from_facts(&self.facts, &self.clocks);
        self.labels_override = Openings::from_market(&self.told["market"], &self.clocks);
        self.corrected_daily =
            size.is_some() && self.may_be_daily && self.labels().is_some_and(Openings::changed);
        self.initialized = true;
        Ok(())
    }

    pub(super) fn labels(&self) -> Option<&Openings> {
        self.labels_override.as_ref().or(self.market.as_ref())
    }

    fn day_of(&self, written: Written) -> Option<i64> {
        if self.month_first {
            written.month_first
        } else {
            written.day
        }
    }

    fn moment(&mut self, cells: &[&str], column: &TimeColumn) -> Option<i64> {
        let form = column.form?;
        if form == "count" {
            return stamp::count(trim(cell(cells, column.index)));
        }
        let written = column.written(cells, &mut self.dates)?;
        if written.form != form || (self.midnight && written.clock != Some(0)) {
            return None;
        }
        let day = self.day_of(written)?;
        if self.written_end {
            return (written.clock? >= DAY - MINUTE).then_some(day);
        }
        if self.midnight || written.clock.is_none() {
            return Some(day);
        }
        let shown = day + written.clock?;
        if let Some(offset) = written.offset.or(column.offset) {
            return Some(shown - offset);
        }
        if !(-2 * DAY..=END + 2 * DAY).contains(&shown) {
            return Some(shown);
        }
        self.clock.as_ref()?.utc(shown, self.last, self.descending)
    }

    fn instant(&self, shown: i64, offset: Option<i64>) -> i64 {
        if let Some(offset) = offset {
            return shown - offset;
        }
        self.clock
            .as_ref()
            .and_then(|clock| clock.utc(shown, None, false))
            .unwrap_or(shown)
    }

    // Narrow the set of plausible close columns as each row is examined.
    // No row must be re-split for each candidate in a wide header.
    fn paired(
        &mut self,
        candidates: &mut Vec<(usize, Option<i64>)>,
        cells: &[&str],
        column: &TimeColumn,
        mut start: i64,
    ) {
        let offset = if self.midnight {
            column
                .written(cells, &mut self.dates)
                .and_then(|stamp| stamp.offset)
                .or(column.offset)
        } else {
            column.offset
        };
        if self.midnight {
            start = self.instant(start, offset);
        }
        candidates.retain(|&(pos, zone)| {
            let text = trim(cell(cells, pos));
            let close = if let Some(other) = self.dates.parse(text, None) {
                let (Some(day), Some(clock)) = (self.day_of(other), other.clock) else {
                    return false;
                };
                Some(self.instant(day + clock, other.offset.or(zone).or(offset)))
            } else {
                stamp::count(text)
            };
            close.is_some_and(|t| start < t && t <= start + DAY + HOUR)
        });
    }

    pub(super) fn resolve_time(
        &mut self,
        pending: &[Waiting],
        layout: &Layout,
        column: &TimeColumn,
        complete: bool,
    ) -> Result<(), String> {
        let first = records(pending).next().ok_or("no time evidence")?;
        let title = layout.name(column.other.unwrap_or(column.index));
        let beginning = layout::is_beginning(title);
        if beginning {
            self.closing = None;
        }
        let Some(month_first) = self.evidence.month_first(&self.told, column) else {
            self.question(first.span.end, json!({"ask":"day_first"}));
            return Ok(());
        };
        self.month_first = month_first;
        let order = if month_first {
            &self.evidence.month
        } else {
            &self.evidence.day
        };
        self.descending = order.direction < 0;
        let allow_labels = !self.intraday && self.closing.is_none();
        self.midnight =
            allow_labels && column.moment && self.evidence.midnights && self.evidence.odd > 0;
        if allow_labels && self.may_be_daily && column.moment && self.evidence.ends_day {
            let mut written_days = Vec::new();
            for saved in records(pending) {
                if let Some(Some(stamp)) = saved.visit(layout.separator, |row| {
                    column.written(row.cells, &mut self.dates)
                }) {
                    if let Some(day) = self.day_of(stamp) {
                        written_days.push(day);
                    }
                }
            }
            self.written_end = daily::daily_dates(&written_days).len() >= 5;
        }
        if column.clockless() && !self.midnight && !self.written_end && self.clock.is_none() {
            self.question(first.span.end, json!({"ask":"clock"}));
            return Ok(());
        }
        self.known = true;
        self.dated = self.midnight || (!column.moment && column.form != Some("count"));
        let date_only = self.dated && !self.midnight;
        let closing_only = layout::is_end(title);
        if (date_only && !closing_only) || self.closing.is_some() {
            return Ok(());
        }
        let mut candidates = Vec::new();
        if !beginning {
            for (i, name) in layout.names.iter().flatten().enumerate() {
                if i != column.index
                    && Some(i) != column.other
                    && layout::is_end(name)
                    && !layout::plain(name).starts_with("last")
                {
                    candidates.push((i, layout::zone(name)));
                }
            }
        }
        let mut openings = layout
            .names
            .as_ref()
            .is_some_and(|names| names.iter().eq(OPENINGS));
        let mut moments = Vec::new();
        let mut earliest = None;
        let mut second = None;
        let mut latest = None;
        for saved in records(pending) {
            saved
                .visit(layout.separator, |row| {
                    if let Some(ms) = self
                        .moment(row.cells, column)
                        .filter(|ms| (0..END).contains(ms))
                    {
                        if moments.len() == 1 {
                            second = Some(row.span.start);
                        }
                        earliest.get_or_insert(row.span.start);
                        latest = Some(row.span.start);
                        moments.push(ms);
                        openings =
                            openings && trim(cell(row.cells, column.index)) == ms.to_string();
                        if !candidates.is_empty() {
                            self.paired(&mut candidates, row.cells, column, ms);
                        }
                    }
                })
                .ok_or("invalid pending CSV record")?;
        }
        let (mark, decision) = daily::resolve(Sample {
            clocks: &self.clocks,
            moments: &moments,
            clock: self.clock.as_ref(),
            labels: self.labels(),
            answer: self.told["dayStamp"].as_str(),
            descending: self.descending,
            complete,
            corrected_daily: self.corrected_daily,
            midnight: self.midnight,
            date_only,
            has_2400: self.evidence.has_2400,
            written_end: self.written_end,
            may_be_daily: self.may_be_daily,
            allow_labels,
            beginning,
            closing_only,
            paired_close: !candidates.is_empty(),
            openings,
        });
        self.mark = mark;
        if let Some(mark) = &self.mark {
            self.dated = true;
            self.require_last_minute = mark.require_last_minute();
            if mark.newest.is_some() {
                self.late = if self.descending { earliest } else { latest };
            }
        }
        match decision {
            Decision::Continue => {}
            Decision::Ask(day) => {
                let line = earliest.unwrap_or(first.span.start);
                if let (Some(observer), Some(next)) = (&mut self.observer, second) {
                    // The first two valid timestamps in file order can be
                    // separated by faults, folded records, or skipped rows.
                    // Materialize the example only when it is requested.
                    let fields = |start| {
                        records(pending)
                            .find(|saved| saved.span.start == start)
                            .and_then(|saved| saved.visit(layout.separator, |row| json!(row.cells)))
                    };
                    let mut at = vec![column.index];
                    at.extend(column.other);
                    observer.example = Some(json!({
                        "ask":"day_stamp", "role":null, "line":line, "at":at,
                        "names":layout.names, "cells":fields(line),
                        "next":{"line":next,"cells":fields(next)},
                        "times":[day,day - DAY],
                    }));
                }
                self.question(line, json!({"ask":"day_stamp"}));
            }
            Decision::MissingTime => self.missing_time(layout),
            Decision::Answered(answer) => self.day_answer = Some(answer),
        }
        Ok(())
    }

    fn time_error(&mut self, row: Row<'_>, column: &TimeColumn) -> Problem {
        let text = trim(cell(row.cells, column.index));
        let written = column.written(row.cells, &mut self.dates);
        let skipped = column.clockless()
            && !self.midnight
            && written.is_some_and(|s| Some(s.form) == column.form && self.day_of(s).is_some());
        let other = column.form.is_some() && (written.is_some() || stamp::count(text).is_some());
        let code = if skipped {
            "time_skipped"
        } else {
            let joined;
            let whole = if let Some(pos) = column.other {
                joined = format!("{text} {}", trim(cell(row.cells, pos)));
                trim(&joined)
            } else {
                text
            };
            stamp::damage(whole).unwrap_or(if other { "time_mixed" } else { "time_form" })
        };
        Problem::field(
            code,
            row.span.end,
            column.name,
            engine::time_words(column, text),
        )
    }

    pub(super) fn time(&mut self, row: Row<'_>, column: &TimeColumn) -> Result<i64, Problem> {
        let Some(mut ms) = self.moment(row.cells, column) else {
            return Err(self.time_error(row, column));
        };
        if let Some(mark) = &self.mark {
            if self.require_last_minute && mark.local(ms).rem_euclid(DAY) < DAY - MINUTE {
                let text = trim(cell(row.cells, column.index));
                return Err(Problem::field(
                    "time_mixed",
                    row.span.end,
                    column.name,
                    engine::time_words(column, text),
                ));
            }
            if (0..END).contains(&ms) {
                ms = mark.date(ms);
            }
        }
        if !(0..END).contains(&ms) || (self.dated && self.mark.is_none() && ms < DAY) {
            return Err(Problem::field(
                "time_range",
                row.span.end,
                column.name,
                Words::Accepted,
            ));
        }
        Ok(ms)
    }
}

//! CSV interpretation. Only uncertain rows need owned text; ordinary records
//! borrow the line buffer and go directly to the bar store.

mod adjust;
mod engine;
mod header;
mod observe;
mod rows;
mod timing;

use crate::{
    daily::{DayMark, Openings},
    layout::{self, cell, trim, Layout, MISSING},
    lines::Error,
    numbers::{decimal, nothing, numeric, Decimal},
    report::{Report, Spots},
    stamp::{self, Dates, Evidence, FileClock, TimeColumn},
    storage::BarStore,
};
use serde_json::{json, Value};
use std::collections::BTreeMap;

pub(crate) use crate::layout::PRICES;
use engine::{Engine, Words};
use observe::Observation;
use rows::ShortRows;

const MAX_RECORD: usize = 65_536;
pub(crate) const MAX_WAITING: usize = 100_000;
pub(crate) const MAX_KEPT: usize = 4096;
// Includes raw records in BOTH queues. The queues also have independent
// item limits (100,000 for evidence, 4,096 for possibly missing fields).
const MAX_DEFERRED_BYTES: usize = 64 * 1024 * 1024;

#[derive(Clone, Copy)]
struct Span {
    start: u64,
    end: u64,
    quotable: bool,
}

#[derive(Clone, Copy)]
struct Row<'a> {
    span: Span,
    text: &'a str,
    cells: &'a [&'a str],
}

struct Saved {
    span: Span,
    text: Box<str>,
}

enum Waiting {
    Record(Saved),
    Fault(Problem),
}

struct Problem {
    kind: &'static str,
    line: u64,
    column: Option<&'static str>,
    values: Value,
    words: Words,
}

impl Problem {
    fn new(kind: &'static str, line: u64) -> Self {
        Self {
            kind,
            line,
            column: None,
            values: Value::Null,
            words: Words::Unknown,
        }
    }

    fn field(kind: &'static str, line: u64, column: &'static str, words: Words) -> Self {
        Self {
            column: Some(column),
            words,
            ..Self::new(kind, line)
        }
    }
}

// The callback cannot retain split cells. In particular, extra separators
// cannot multiply the memory occupied by deferred records.
fn with_cells<T>(text: &str, separator: char, apply: impl FnOnce(&[&str]) -> T) -> Option<T> {
    if !text.contains('"') {
        let mut common = [""; 16];
        let mut count = 0;
        for part in text.split(separator) {
            let Some(slot) = common.get_mut(count) else {
                let all: Vec<_> = text.split(separator).collect();
                return Some(apply(&all));
            };
            *slot = part;
            count += 1;
        }
        return Some(apply(&common[..count]));
    }
    let fields = layout::split_cells(text, separator)?;
    let cells: Vec<_> = fields.iter().map(|field| field.as_ref()).collect();
    Some(apply(&cells))
}

// Starting *inside* a quoted field, determine whether this physical line
// ends inside one too. An escaped pair cannot straddle a physical newline.
// Scan only the new bytes, even if every line contains escaped quotes.
fn continues(text: &str, separator: char) -> bool {
    let bytes = text.as_bytes();
    let mut inside = true;
    let mut start = false;
    let mut at = 0;
    while at < bytes.len() {
        let byte = bytes[at];
        at += 1;
        if inside {
            if byte == b'"' {
                if bytes.get(at) == Some(&b'"') {
                    at += 1;
                } else {
                    inside = false;
                    start = false;
                }
            }
        } else {
            inside = start && byte == b'"';
            start = byte == separator as u8;
        }
    }
    inside
}

impl Saved {
    fn visit<T>(&self, separator: char, apply: impl FnOnce(Row<'_>) -> T) -> Option<T> {
        with_cells(&self.text, separator, |cells| {
            apply(Row {
                span: self.span,
                text: &self.text,
                cells,
            })
        })
    }
}

#[derive(Default)]
pub(crate) struct Reader {
    pub clocks: crate::Clocks,
    observer: Option<Box<Observation>>,
    pub rows: BarStore,
    pub report: Report,
    pub stopped: bool,
    pub told: Value,
    pub facts: Value,
    pub bar: Option<String>,
    pub utf16: bool,
    pub marked: bool,
    pub waiting_limit: usize,
    pub kept_limit: usize,

    initialized: bool,
    pending: String,
    pending_units: usize,
    begun: u64,
    last_line: u64,
    before: Vec<String>,
    nearest: Option<Problem>,
    headers: Vec<String>,
    layout: Option<Box<Layout>>,
    column: Option<TimeColumn>,
    dates: Dates,
    quotable: bool,

    waiting: Vec<Waiting>,
    deferred_bytes: usize,
    evidence: Evidence,
    known: bool,
    decimal: Option<bool>,
    unsure_comma: Option<u64>,
    unsure_point: Option<u64>,
    pointed: Option<u64>,
    short: ShortRows,

    clock: Option<FileClock>,
    market: Option<Openings>,
    labels_override: Option<Openings>,
    corrected_daily: bool,
    intraday: bool,
    may_be_daily: bool,
    month_first: bool,
    midnight: bool,
    written_end: bool,
    require_last_minute: bool,
    mark: Option<DayMark>,
    dated: bool,
    dated_note: bool,
    day_answer: Option<&'static str>,
    late: Option<u64>,
    late_time: Option<i64>,
    sent: bool,
    adjusted_last: Option<i64>,
    adjusted_disorder: bool,
    closing: Option<i64>,
    ended: Option<i64>,

    descending: bool,
    rising: i64,
    stepped: Option<i64>,
    last: Option<i64>,
    has_fault: bool,
    faults: BTreeMap<&'static str, (Spots, Value)>,
    engine: Engine,
}

impl Reader {
    pub fn observe(&mut self, listener: crate::Listener) {
        self.observer = Some(Box::new(Observation::new(listener)));
    }

    pub fn reading(&self) -> Value {
        let observed = self.observer.as_deref();
        json!({
            "lines": observed.map_or(0, |s| s.lines),
            "fault": observed.and_then(|s| s.fault.as_ref()),
            "question": observed.and_then(|s| s.question.as_deref()),
            "example": observed.and_then(|s| s.example.as_ref()),
            "dated": self.dated,
        })
    }

    fn save(&mut self, row: Row<'_>) -> Result<Saved, String> {
        if row.text.len() > MAX_DEFERRED_BYTES - self.deferred_bytes {
            return Err("too much undecided CSV text".into());
        }
        self.deferred_bytes += row.text.len();
        Ok(Saved {
            span: row.span,
            text: row.text.into(),
        })
    }

    fn emit(&mut self, problem: Problem, quotable: bool) {
        if let Some(observer) = &mut self.observer {
            self.stopped |= observer.problem(&problem, quotable && !self.utf16);
        }
        let Problem {
            kind,
            line,
            column,
            values,
            words,
        } = problem;
        if !matches!(kind, "lines_skipped" | "decimal_point" | "last_bar") {
            self.has_fault = true;
            self.engine.say(kind, line, words, quotable && !self.utf16);
        }
        let (spots, _) = self.faults.entry(kind).or_insert_with(|| {
            let values = if values.is_null() { json!({}) } else { values };
            (Spots::default(), values)
        });
        spots.next(line as usize, line, None, column);
    }

    fn note(&mut self, kind: &'static str, line: u64) {
        self.emit(Problem::new(kind, line), false);
    }

    fn question(&mut self, line: u64, values: Value) {
        let mut problem = Problem::new("question", line);
        problem.values = values;
        self.emit(problem, false);
        self.stopped = true;
    }

    fn lose(&mut self, problem: Problem) -> Result<(), String> {
        if self.waiting.is_empty() {
            self.emit(problem, self.quotable);
        } else {
            self.waiting.push(Waiting::Fault(problem));
            if self.waiting.len() >= self.waiting_limit {
                self.flush_pending(false)?;
            }
        }
        Ok(())
    }

    pub fn damaged(&mut self, line: u64, kind: &'static str) -> Result<(), String> {
        self.initialize()?;
        self.last_line = line;
        self.pending.clear();
        self.pending_units = 0;
        self.lose(Problem::new(kind, line))?;
        self.stopped |= self.layout.is_none();
        self.progress()
    }

    pub fn framing(&mut self, result: Result<(), Error<String>>) -> Result<(), String> {
        self.listener_status()?;
        let (kind, line) = match result {
            Ok(()) => return Ok(()),
            Err(Error::Sink(reason)) if self.stopped && reason.is_empty() => return Ok(()),
            Err(Error::Sink(reason)) => return Err(reason),
            Err(Error::Packed(line)) => ("packed", line),
            Err(Error::TooLong(line)) => ("line_too_long", line),
        };
        self.emit(Problem::new(kind, line), false);
        self.stopped = true;
        self.listener_status()
    }

    fn progress(&self) -> Result<(), String> {
        if self.stopped {
            self.listener_status()?;
            return Err(String::new());
        }
        Ok(())
    }

    pub fn line(&mut self, line: u64, bytes: &[u8]) -> Result<(), String> {
        self.initialize()?;
        self.last_line = line;
        let text = std::str::from_utf8(bytes).map_err(|_| "expected text")?;
        if self.pending.is_empty() {
            self.begun = line;
            if !self.record(text, line, line)? {
                self.pending.push_str(text);
                self.pending_units = text.encode_utf16().count();
            }
        } else {
            self.pending_units += 1 + text.encode_utf16().count();
            if self.pending_units > MAX_RECORD {
                self.unclosed(line)?;
                self.stopped = true;
                return self.progress();
            }
            self.pending.push('\n');
            self.pending.push_str(text);
            let separator = self.layout.as_ref().map_or(',', |layout| layout.separator);
            if continues(text, separator) {
                return Ok(());
            }
            let whole = std::mem::take(&mut self.pending);
            if !self.record(&whole, self.begun, line)? {
                self.pending = whole;
            }
        }
        self.progress()
    }

    fn unclosed(&mut self, line: u64) -> Result<(), String> {
        let mut fault = Problem::new("quote", self.begun);
        if self.layout.is_some() {
            fault.words = Words::Accepted;
        }
        self.lose(fault)?;
        self.quotable = false;
        if self.layout.is_some() && !self.stopped {
            let mut whole = std::mem::take(&mut self.pending);
            whole.push('"');
            self.record(&whole, self.begun, line)?;
        }
        Ok(())
    }

    fn record(&mut self, text: &str, start: u64, end: u64) -> Result<bool, String> {
        let Some(mut layout) = self.layout.take() else {
            if text.contains('"') && layout::split_cells(text, ',').is_none() {
                return Ok(false);
            }
            self.head(text, end)?;
            return Ok(true);
        };
        let result = with_cells(text, layout.separator, |cells| {
            self.cells(&mut layout, text, cells, start, end)
        });
        self.layout = Some(layout);
        Ok(result.transpose()?.is_some())
    }

    fn cells(
        &mut self,
        layout: &mut Layout,
        text: &str,
        cells: &[&str],
        start: u64,
        end: u64,
    ) -> Result<(), String> {
        if text.is_empty() || cells.iter().all(|text| trim(text).is_empty()) {
            return Ok(());
        }
        if !text.as_bytes()[0].is_ascii_digit() && self.headers.iter().any(|s| s == text) {
            self.note("lines_skipped", start);
            return Ok(());
        }
        let column = if let Some(column) = self.column {
            column
        } else if let Some(found) = self.find_column(layout, text, cells) {
            if found.form.is_some() {
                self.column = Some(found);
            }
            found
        } else {
            return Ok(());
        };
        let row = Row {
            span: Span {
                start,
                end,
                quotable: self.quotable,
            },
            cells,
            text,
        };
        if column.form.is_none() {
            return self.row(layout, &column, row);
        }
        if self.priceless(layout, cells) {
            self.note("lines_skipped", start);
            return Ok(());
        }
        if self.known && self.waiting.is_empty() {
            let bare = layout.separator == ',' && !text.contains('"');
            if self.decimal.is_some()
                || bare
                || !layout
                    .numeric()
                    .any(|pos| cell(cells, pos).contains([',', '.']))
            {
                if bare && self.pointed != Some(0) && self.decimal.is_none() && text.contains('.') {
                    for pos in layout.numeric() {
                        match decimal(cell(cells, pos), false) {
                            Decimal::Known(false) => {
                                self.pointed = Some(0);
                                break;
                            }
                            Decimal::Unsure(false) if self.pointed.is_none() => {
                                self.pointed = Some(end);
                            }
                            _ => {}
                        }
                    }
                }
                return self.row(layout, &column, row);
            }
        }
        let stored = self.save(row)?;
        self.waiting.push(Waiting::Record(stored));
        if !self.known {
            self.evidence.add(cells, &column, &mut self.dates);
        }
        if self.decimal.is_none() {
            let joined = Self::joined(layout, cells);
            for pos in layout.numeric() {
                if joined && pos == cells.len() - 1 {
                    continue;
                }
                match decimal(cell(cells, pos), false) {
                    Decimal::Known(comma) => {
                        self.decimal = Some(comma);
                        break;
                    }
                    Decimal::Unsure(true) => {
                        self.unsure_comma.get_or_insert(end);
                    }
                    Decimal::Unsure(false) => {
                        self.unsure_point.get_or_insert(start);
                    }
                    _ => {}
                }
            }
            if let (Some(true), Some(line @ 1..)) = (self.decimal, self.pointed) {
                self.question(line, json!({"ask":"decimal"}));
                return Ok(());
            }
        }
        if self.waiting.len() < self.waiting_limit {
            let uncertain = self.unsure_comma.is_some() || self.unsure_point.is_some();
            if self.decimal.is_none() && uncertain {
                return Ok(());
            }
            if !self.known
                && self.evidence.wait(
                    &column,
                    self.clock.is_some(),
                    self.labels().is_some(),
                    self.corrected_daily,
                )
            {
                return Ok(());
            }
        }
        self.settle(layout, &column, false)
    }

    fn priceless(&mut self, layout: &Layout, cells: &[&str]) -> bool {
        if cell(cells, layout.prices[0])
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_digit)
        {
            return false;
        }
        if layout
            .prices
            .iter()
            .all(|&pos| pos < cells.len() && nothing(cells[pos]))
        {
            return true;
        }
        !cells
            .iter()
            .any(|text| self.dates.parse(trim(text), None).is_some() || numeric(text))
    }

    fn settle(
        &mut self,
        layout: &mut Layout,
        column: &TimeColumn,
        complete: bool,
    ) -> Result<(), String> {
        if self.waiting.is_empty() {
            return Ok(());
        }
        let pending = std::mem::take(&mut self.waiting);
        if !self.known {
            self.resolve_time(&pending, layout, column, complete)?;
            if self.stopped {
                return Ok(());
            }
        }
        if self.decimal.is_none() {
            if let Some(line) = self.unsure_comma {
                self.question(line, json!({"ask":"decimal"}));
                return Ok(());
            }
            if let Some(line) = self.unsure_point {
                self.note("decimal_point", line);
                self.decimal = Some(false);
            }
        }
        let mut quotable = self.quotable;
        for item in pending {
            match item {
                Waiting::Fault(problem) => {
                    self.emit(problem, quotable);
                    self.listener_status()?;
                }
                Waiting::Record(saved) => {
                    self.deferred_bytes -= saved.text.len();
                    quotable = saved.span.quotable;
                    saved
                        .visit(layout.separator, |row| self.row(layout, column, row))
                        .ok_or("invalid pending CSV record")??;
                    if self.stopped {
                        break;
                    }
                }
            }
        }
        Ok(())
    }

    fn flush_pending(&mut self, complete: bool) -> Result<(), String> {
        if let Some(mut layout) = self.layout.take() {
            if let Some(column) = self.column {
                self.settle(&mut layout, &column, complete)?;
                if complete && !self.stopped {
                    self.judge(&mut layout, &column, true)?;
                }
            }
            self.layout = Some(layout);
        }
        Ok(())
    }

    pub fn close(&mut self) -> Result<bool, String> {
        self.listener_status()?;
        self.initialize()?;
        if !self.stopped && !self.pending.is_empty() {
            self.unclosed(self.last_line)?;
        }
        if !self.stopped && self.layout.is_none() && self.before.iter().any(|s| !trim(s).is_empty())
        {
            self.lack_names();
        }
        if !self.stopped {
            self.flush_pending(true)?;
        }
        if self.stopped && self.descending {
            // Newest-first rows are delivered only once the file is complete.
            self.rows.clear();
        } else if !self.stopped {
            self.finish_order()?;
            if let (None, Some(line @ 1..)) = (self.decimal, self.pointed) {
                self.note("decimal_point", line);
            }
            if self.observer.is_some() {
                self.observe_answer();
            }
            if !self.sent && self.rows.is_empty() && !self.has_fault {
                let mut empty = Problem::new("empty", 1);
                empty.words = Words::Message("no bars".into());
                self.emit(empty, self.quotable);
            }
            if self.observer.is_some() && self.closing.is_some() && !self.dated && !self.has_fault {
                self.observe_closing();
            }
        }
        self.listener_status()?;
        let question = self.faults.contains_key("question");
        self.report.engine = self.engine.finish(&self.rows);
        for (kind, (spots, values)) in std::mem::take(&mut self.faults) {
            let grade = match kind {
                "decimal_point" | "lines_skipped" => "note",
                "last_bar" => "look",
                _ => "stop",
            };
            self.report.tell(kind, grade, spots, None, values);
        }
        self.rows.status()?;
        Ok(question)
    }
}

//! What the backtest reader would have said. A row discarded by the checker
//! can still advance the engine's row counter or be its first refusal.

use super::*;
use crate::{numbers::raw, Bar};

pub(super) enum Words {
    Unknown,
    Accepted,
    Message(String),
    Cell(&'static str),
}

fn digits(text: &[u8]) -> bool {
    !text.is_empty() && text.iter().all(u8::is_ascii_digit)
}

fn whole(text: &str) -> bool {
    digits(text.strip_prefix(['+', '-']).unwrap_or(text).as_bytes())
}

fn starts_with_date(text: &str) -> bool {
    let b = text.as_bytes();
    b.len() >= 10
        && b[4] == b'-'
        && b[7] == b'-'
        && digits(&b[..4])
        && digits(&b[5..7])
        && digits(&b[8..10])
}

fn iso(text: &str) -> bool {
    let b = text.as_bytes();
    matches!(b.len(), 20 | 25)
        && starts_with_date(text)
        && b[10] == b'T'
        && b[13] == b':'
        && b[16] == b':'
        && digits(&b[11..13])
        && digits(&b[14..16])
        && digits(&b[17..19])
        && (if b.len() == 20 {
            b[19] == b'Z'
        } else {
            matches!(b[19], b'+' | b'-') && b[22] == b':' && digits(&b[20..22]) && digits(&b[23..])
        })
}

pub(super) fn can_quote(name: &str, text: &str) -> bool {
    if name == "time" && iso(text) {
        return true;
    }
    if !whole(text) {
        return false;
    }
    let Ok(number) = text.parse::<f64>() else {
        return false;
    };
    let ms = stamp::count_allow_serial(text).map(|n| n as f64);
    match name {
        "timestamp" => number < 0.0 || ms == Some(number),
        "time" => ms == Some(number * 1000.0),
        _ => false,
    }
}

pub(super) fn number_words(text: &str) -> Words {
    if raw(text).is_some() {
        Words::Accepted
    } else if trim(text).is_ascii() {
        Words::Cell("not a number")
    } else {
        Words::Unknown
    }
}

fn integer(text: &str) -> Option<f64> {
    if whole(text) || (text.contains('_') && !text.contains(['.', 'e', 'E'])) {
        raw(text)
    } else {
        None
    }
}

pub(super) fn time_words(column: &TimeColumn, text: &str) -> Words {
    let is_time = column.name == "time";
    let date = is_time && starts_with_date(text);
    if date && text.len() == 10 {
        return Words::Cell("time is a date without a time, which does not say when the bar opened; export the file with UNIX timestamp");
    }
    if is_time && column.form.is_some() && column.moment != date {
        return Words::Cell(if date {
            "time is not whole seconds, as in the first row"
        } else {
            "time is not a date with a time and an offset, as in the first row"
        });
    }
    if date {
        return Words::Cell(
            "time is not a date with a time and an offset, such as 2024-01-02T09:30:00-05:00",
        );
    }
    match integer(text) {
        None if text.is_ascii() => Words::Cell("not a number"),
        None => Words::Unknown,
        Some(t) if is_time && t.abs() >= 1e11 => Words::Cell(
            "a column named time holds seconds; milliseconds belong in a column named timestamp",
        ),
        Some(_) => Words::Accepted,
    }
}

pub(super) fn raw_time(column: &TimeColumn, text: &str) -> f64 {
    let text = trim(text);
    if let Some(size) = integer(text) {
        let size = if column.name == "time" {
            size * 1000.0
        } else {
            size
        };
        if size.is_finite() {
            return size.trunc();
        }
        return if size < 0.0 { -1e15 } else { 1e15 };
    }
    if iso(text) {
        if let Some(stamp) = Dates::default().parse(text, None) {
            if let Some(day) = stamp.day {
                return (day + stamp.clock.unwrap_or(0) - stamp.offset.unwrap_or(0)) as f64;
            }
        }
    }
    0.0
}

#[derive(Default, Clone, Copy)]
struct Lost {
    first: Option<&'static str>,
    number: bool,
    time: Option<&'static str>,
}

impl Lost {
    fn cause(self, backward: bool) -> Option<&'static str> {
        if backward {
            self.time.or(self.first)
        } else if self.number {
            Some("number")
        } else {
            self.first
        }
    }
}

type Refusal = (&'static str, String);

#[derive(Default)]
pub(super) struct Engine {
    said: Option<Refusal>,
    failure: Option<Refusal>,
    delegated: bool,
    extra: bool,
    count: usize,
    last: Option<i64>,
    latest: Option<i64>,
    lost: Lost,
    duplicate: Option<(usize, i64)>,
}

impl Engine {
    pub(super) fn needs_replay(&self) -> bool {
        self.extra && self.said.is_none() && self.failure.is_none()
    }

    pub(super) fn say(&mut self, kind: &'static str, line: u64, words: Words, quotable: bool) {
        if self.said.is_some() {
            return;
        }
        // Even an unquotable earlier fault prevents a later quote. A blank
        // cause never matches a finding and suppresses checks' fallback.
        self.said = match if quotable { words } else { Words::Unknown } {
            Words::Unknown => Some(("", String::new())),
            Words::Accepted => None,
            Words::Message(words) => Some((kind, words)),
            Words::Cell(words) => Some((kind, format!("line {line}: {words}"))),
        };
    }

    pub(super) fn lost(
        &mut self,
        row: Row<'_>,
        layout: &Layout,
        column: &TimeColumn,
        problems: &[Problem],
    ) {
        if self.said.is_some() || self.failure.is_some() || self.delegated {
            return;
        }
        let mut lost = Lost::default();
        for problem in problems {
            if !matches!(problem.words, Words::Accepted) {
                return;
            }
            lost.first.get_or_insert(problem.kind);
            if problem.kind == "number" {
                lost.number = true;
            } else {
                lost.time.get_or_insert(problem.kind);
            }
        }
        self.extra = true;
        let value = |pos| raw(cell(row.cells, pos)).unwrap_or(f64::NAN);
        let bar = Bar {
            line: row.span.start,
            time: raw_time(column, cell(row.cells, column.index)) as i64,
            prices: layout.prices.map(value),
            volume: value(layout.volume),
        };
        self.accept(bar, None, lost);
    }

    pub(super) fn row(&mut self, bar: Bar, index: usize) {
        if !self.delegated && self.said.is_none() && self.failure.is_none() {
            self.accept(bar, Some(index), Lost::default());
        }
    }

    pub(super) fn out_of_range(&mut self, bar: Bar) {
        if !self.delegated && self.said.is_none() && self.failure.is_none() {
            self.extra = true;
            self.accept(
                bar,
                None,
                Lost {
                    first: Some("time_range"),
                    time: Some("time_range"),
                    number: false,
                },
            );
        }
    }

    fn accept(&mut self, bar: Bar, index: Option<usize>, lost: Lost) {
        let [open, high, low, close] = bar.prices;
        let refusal = if index.is_none() && bar.prices.iter().any(|x| !x.is_finite()) {
            let price = bar.prices.iter().position(|x| !x.is_finite()).unwrap_or(0);
            Some((
                "number",
                [
                    "open must be finite",
                    "high must be finite",
                    "low must be finite",
                    "close must be finite",
                ][price],
            ))
        } else if bar.volume < 0.0 || bar.volume == f64::INFINITY {
            Some((
                "volume_negative",
                "volume must be non-negative finite or NaN (unavailable)",
            ))
        } else if low > open.min(close) {
            Some(("impossible_bar", "low must not exceed open or close"))
        } else if high < open.max(close) {
            Some(("impossible_bar", "high must not be below open or close"))
        } else if self.last.is_some_and(|last| bar.time <= last) {
            Some(("times_back", "timestamp must be strictly increasing"))
        } else {
            None
        };
        if let Some((kind, message)) = refusal {
            if !self.extra {
                // The order check already knows which of the ordinary bars
                // are duplicates; let it quote this refusal.
                self.delegated = true;
                return;
            }
            let back = kind == "times_back";
            let later = index.is_some() && self.latest.is_none_or(|last| bar.time > last);
            let reasons = if back && later { self.lost } else { lost };
            let kind = reasons.cause(back).unwrap_or(kind);
            if kind == "times_back" {
                self.duplicate = index.map(|i| (i, bar.time));
            }
            self.failure = Some((kind, format!("bar[{}].{message}", self.count)));
            return;
        }
        self.count += 1;
        self.last = Some(bar.time);
        if index.is_some() {
            self.latest = Some(bar.time);
        }
        self.lost = lost;
    }

    pub(super) fn finish(&mut self, rows: &BarStore) -> Option<Refusal> {
        if self.said.is_some() {
            return self.said.take();
        }
        let mut refusal = self.failure.take()?;
        if let Some((index, time)) = self.duplicate {
            if rows.iter().take(index).any(|bar| bar.time == time) {
                refusal.0 = "doubles";
            }
        }
        Some(refusal)
    }
}

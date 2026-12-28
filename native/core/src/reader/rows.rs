use super::*;
use crate::{
    numbers::{number, volume},
    Bar,
};
use std::collections::VecDeque;

const EXCEL_ROWS: usize = 16;

#[derive(Clone, Copy)]
struct Stretch {
    start: u64,
    width: usize,
    count: usize,
}

impl Stretch {
    fn excel(self) -> bool {
        self.start > EXCEL_ROWS as u64 && self.count >= EXCEL_ROWS
    }
}

#[derive(Default)]
pub(super) struct ShortRows {
    kept: VecDeque<(Saved, Option<Stretch>)>,
    current: Option<Stretch>,
    folded: u64,
    filled: bool,
    whole: bool,
    misnamed: bool,
    tired: bool,
    passed: Option<Problem>,
}

fn cut(line: u64, fields: usize, headings: usize) -> Problem {
    let mut problem = Problem::new("columns", line);
    problem.values = json!({"fields":fields,"headings":headings});
    problem
}

fn impossible(layout: &Layout, row: Row<'_>, comma: bool) -> bool {
    let [Some(open), Some(high), Some(low), Some(close)] =
        layout.prices.map(|pos| number(cell(row.cells, pos), comma))
    else {
        return true;
    };
    high < open.max(close) || low > open.min(close)
}

impl Reader {
    pub(super) fn joined(layout: &Layout, cells: &[&str]) -> bool {
        layout.volume != MISSING
            && cells.len() <= layout.volume
            && layout.separator != ','
            && cells.last().is_some_and(|text| text.contains(','))
    }

    // Some spreadsheets omit an entire empty trailing column in runs of
    // sixteen. Delay only the rows whose interpretation still depends on
    // a later record. Count logical spreadsheet rows, not embedded newlines.
    pub(super) fn row(
        &mut self,
        layout: &mut Layout,
        column: &TimeColumn,
        row: Row<'_>,
    ) -> Result<(), String> {
        let width = row.cells.len();
        let volume = layout.volume;
        let short = &mut self.short;
        let number = row.span.start.saturating_sub(short.folded);
        short.folded += row.span.end - row.span.start;
        if volume == MISSING || (short.filled && short.kept.is_empty() && width > volume) {
            short.filled = true;
            short.current = None;
            return self.read_row(layout, column, row);
        }
        short.whole |= width >= layout.width;
        let needed = layout
            .prices
            .into_iter()
            .chain([column.index])
            .filter(|&i| i != MISSING)
            .max();
        if width > volume || needed.is_some_and(|i| width <= i) {
            short.current = None;
            if !short.filled && !trim(cell(row.cells, volume)).is_empty() {
                short.filled = true;
                if let Some(problem) = short.passed.take() {
                    self.emit(problem, row.span.quotable);
                }
            }
        } else if short.misnamed || (self.decimal != Some(true) && Self::joined(layout, row.cells))
        {
            self.emit(cut(row.span.start, width, layout.width), row.span.quotable);
            return Ok(());
        } else {
            let mut stretch = short
                .current
                .filter(|s| s.width == width)
                .unwrap_or(Stretch {
                    start: number,
                    width,
                    count: 0,
                });
            stretch.count += 1;
            if stretch.count == EXCEL_ROWS && stretch.excel() {
                // At most fifteen earlier records can still be undecided.
                for (_, previous) in short.kept.iter_mut().rev().take(EXCEL_ROWS - 1) {
                    if !previous.is_some_and(|s| s.start == stretch.start) {
                        break;
                    }
                    *previous = Some(stretch);
                }
            }
            short.current = Some(stretch);
        }
        if self.short.kept.is_empty() && self.short.current.is_none() {
            return self.read_row(layout, column, row);
        }
        let stored = self.save(row)?;
        self.short.kept.push_back((stored, self.short.current));
        self.judge(layout, column, false)
    }

    pub(super) fn judge(
        &mut self,
        layout: &mut Layout,
        column: &TimeColumn,
        complete: bool,
    ) -> Result<(), String> {
        let short = &mut self.short;
        let end =
            complete || (!short.filled && (short.tired || short.kept.len() >= self.kept_limit));
        if end && !short.tired && !short.filled && !short.whole && !short.kept.is_empty() {
            let comma = self.decimal.unwrap_or(false);
            let bad = short
                .kept
                .iter()
                .filter(|(row, _)| {
                    row.visit(layout.separator, |row| impossible(layout, row, comma))
                        .unwrap_or(true)
                })
                .count();
            short.misnamed = 2 * bad > short.kept.len();
        }
        while !self.stopped {
            let short = &mut self.short;
            let Some((row, stretch)) = short.kept.front() else {
                break;
            };
            let mut lost = None;
            if let Some(s) = stretch.filter(|s| !s.excel()) {
                let growing = s.start > EXCEL_ROWS as u64
                    && short.current.is_some_and(|now| now.start == s.start);
                if !end && (growing || !short.filled) {
                    break;
                }
                if short.filled || short.misnamed {
                    lost = Some(cut(row.span.start, s.width, layout.width));
                } else if !complete && short.passed.is_none() {
                    short.passed = Some(cut(row.span.start, s.width, layout.width));
                }
            }
            let Some((saved, _)) = short.kept.pop_front() else {
                break;
            };
            self.deferred_bytes -= saved.text.len();
            if let Some(problem) = lost {
                self.emit(problem, saved.span.quotable);
            } else {
                saved
                    .visit(layout.separator, |row| self.read_row(layout, column, row))
                    .ok_or("invalid pending CSV record")??;
            }
        }
        self.short.tired |= end;
        Ok(())
    }

    fn read_row(
        &mut self,
        layout: &mut Layout,
        column: &TimeColumn,
        row: Row<'_>,
    ) -> Result<(), String> {
        let cells = row.cells;
        let line = row.span.end;
        let time = self.time(row, column);
        if let Ok(ms) = time {
            if self.last.is_some_and(|last| {
                if self.descending {
                    ms >= last
                } else {
                    ms <= last
                }
            }) {
                self.has_fault = true;
                if let Some(observer) = &mut self.observer {
                    observer.remember("time_order", line, Some(column.name));
                }
            }
        } else if let (Some(observer), Err(problem)) = (&mut self.observer, &time) {
            observer.remember(problem.kind, line, problem.column);
        }
        let comma = self.decimal.unwrap_or(false);
        let mut problems = Vec::new();
        if cells
            .get(layout.width..)
            .is_some_and(|extra| extra.iter().any(|text| !trim(text).is_empty()))
        {
            problems.push(Problem::new("separator", line));
        }
        let mut prices = [0.0; 4];
        for (i, pos) in layout.prices.into_iter().enumerate() {
            let text = cell(cells, pos);
            if let Some(value) = number(text, comma) {
                prices[i] = value;
            } else {
                if let Some(observer) = &mut self.observer {
                    observer.remember("number", line, Some(PRICES[i]));
                }
                problems.push(Problem::field(
                    "number",
                    line,
                    PRICES[i],
                    engine::number_words(text),
                ));
            }
        }
        if problems.is_empty() && !layout.alternatives.is_empty() {
            if let Some(values) = layout.price_question(cells, comma) {
                self.question(line, values);
                return Ok(());
            }
        }
        if !layout.volumes.is_empty() {
            if let Some(values) = layout.choose_volume(cells, comma) {
                self.question(line, values);
                return Ok(());
            }
        }
        let raw = cell(cells, layout.volume);
        let amount = match volume(raw, comma) {
            Ok(value) => value.unwrap_or(f64::NAN),
            Err(()) => {
                problems.push(Problem::field(
                    "number",
                    line,
                    "volume",
                    engine::number_words(raw),
                ));
                f64::NAN
            }
        };
        let ms = match time {
            Ok(ms) => ms,
            Err(problem) => {
                problems.push(problem);
                0
            }
        };
        if !problems.is_empty() {
            let quotable = row.span.quotable && !self.utf16;
            if quotable {
                self.engine.lost(row, layout, column, &problems);
            }
            let read = self.observer.is_some()
                && quotable
                && problems
                    .iter()
                    .all(|problem| matches!(problem.words, Words::Accepted));
            for problem in problems {
                self.emit(problem, row.span.quotable);
                self.listener_status()?;
            }
            if read {
                if let Some(observer) = &mut self.observer {
                    self.stopped |= observer.read(row, layout, column);
                }
                self.listener_status()?;
            }
            return Ok(());
        }
        let [open, high, low, close] = prices;
        let impossible = low > open.min(close) || high < open.max(close);
        if layout.guessed && impossible {
            self.question(line, json!({"ask":"columns"}));
            return Ok(());
        }
        self.has_fault |= impossible || amount < 0.0;
        if let Some(observer) = &mut self.observer {
            if amount < 0.0 {
                observer.remember("volume_negative", line, Some("volume"));
            }
            if low > open.min(close) {
                observer.remember("low_above", line, Some("low"));
            }
            if high < open.max(close) {
                observer.remember("high_below", line, Some("high"));
            }
        }
        let mut bar = Bar {
            line: row.span.start,
            time: ms,
            prices,
            volume: amount,
        };
        if self.descending {
            self.last = Some(self.last.map_or(ms, |last| last.min(ms)));
            if let Some(previous) = self.stepped {
                self.rising += if ms > previous { 1 } else { -1 };
            }
            self.stepped = Some(ms);
        } else {
            self.last = Some(self.last.map_or(ms, |last| last.max(ms)));
            if !self.send(&mut bar, self.rows.len())? {
                return Ok(());
            }
        }
        self.rows.push(bar)
    }
}

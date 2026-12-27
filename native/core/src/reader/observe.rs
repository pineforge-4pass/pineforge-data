//! Optional events for the host's `read_into`. Reading coordinates are local
//! to the file, and advance only when a line is handed to the observer.
use super::*;
use crate::{numbers::raw, Bar, Listener, ReadEvent};

pub(super) struct Observation {
    listener: Listener,
    error: Option<String>,
    pub(super) lines: u64,
    pub(super) fault: Option<Value>,
    pub(super) question: Option<String>,
    pub(super) example: Option<Value>,
}

impl Observation {
    pub(super) fn new(listener: Listener) -> Self {
        Self {
            listener,
            error: None,
            lines: 0,
            fault: None,
            question: None,
            example: None,
        }
    }

    // A failure can occur in the middle of reporting several bad cells or
    // while flushing buffered records at EOF. Never re-enter a failed sink.
    fn deliver(&mut self, line: Option<u64>, event: ReadEvent) -> bool {
        if self.error.is_none() {
            if let Some(line) = line {
                self.lines = self.lines.max(line);
            }
            self.error = (self.listener)(event).err();
        }
        self.error.is_some()
    }

    // First problem and first emitted fault need not coincide. For example
    // the time is checked first, but bad price cells are reported before it.
    pub(super) fn remember(&mut self, code: &str, line: u64, column: Option<&str>) {
        if self.fault.is_none() {
            self.fault = Some(json!({"code":code,"line":line,"column":column}));
        }
    }

    pub(super) fn problem(&mut self, problem: &Problem, quotable: bool) -> bool {
        let Problem {
            kind,
            line,
            column,
            values,
            words,
        } = problem;
        let mut fault = json!({"kind":kind,"line":line,"column":column});
        match *kind {
            "question" => self.question = values["ask"].as_str().map(str::to_owned),
            "decimal_point" | "lines_skipped" | "last_bar" => {}
            _ if self.fault.is_none() => {
                self.remember(kind, *line, *column);
                if let (Some(fault), Some(names)) = (&mut self.fault, values.get("columns")) {
                    fault["missing"] = names.clone();
                }
            }
            _ => {}
        }
        if !values.is_null() {
            fault["values"] = values.clone();
        }
        if quotable {
            match words {
                Words::Unknown => {}
                Words::Accepted => fault["engine"] = Value::Null,
                Words::Message(message) => fault["engine"] = json!(message),
                Words::Cell(message) => fault["engine"] = json!(format!("line {line}: {message}")),
            }
        }
        self.deliver(Some(*line), ReadEvent::Fault(fault))
    }

    pub(super) fn row(&mut self, bar: &Bar, dated: bool) -> bool {
        self.deliver(
            Some(bar.line),
            ReadEvent::Row {
                line: bar.line,
                time: bar.time,
                prices: bar.prices,
                volume: (!bar.volume.is_nan()).then_some(bar.volume),
                dated,
            },
        )
    }

    pub(super) fn read(&mut self, row: Row<'_>, layout: &Layout, column: &TimeColumn) -> bool {
        let value = |pos| raw(cell(row.cells, pos));
        let line = row.span.start;
        self.deliver(
            Some(line),
            ReadEvent::Read {
                line,
                time: engine::raw_time(column, cell(row.cells, column.index)),
                prices: layout.prices.map(|pos| value(pos).unwrap_or(f64::NAN)),
                volume: value(layout.volume).filter(|v| !v.is_nan()),
            },
        )
    }

    pub(super) fn dated_note(&mut self, line: u64, moved: Option<&str>) -> bool {
        let fault = if let Some(stand) = moved {
            json!({"kind":"days_moved","line":line,"column":null,"values":{"stand":stand}})
        } else {
            json!({"kind":"dates_only","line":line,"column":"date"})
        };
        self.deliver(Some(line), ReadEvent::Fault(fault))
    }

    fn closing(&mut self, bar: &str) -> bool {
        self.deliver(
            None,
            ReadEvent::Fault(json!({
                "kind":"closings_moved","line":null,"column":null,"values":{"bar":bar},
            })),
        )
    }
}

impl Reader {
    pub(super) fn listener_status(&self) -> Result<(), String> {
        if let Some(reason) = self.observer.as_ref().and_then(|s| s.error.as_ref()) {
            return Err(reason.clone());
        }
        Ok(())
    }

    pub(super) fn observe_answer(&mut self) {
        if let Some(observer) = &mut self.observer {
            self.stopped |= match self.day_answer {
                Some("unknown") => observer.deliver(
                    None,
                    ReadEvent::Fault(json!({
                        "kind":"day_unclear","line":null,"column":null,
                    })),
                ),
                Some("end") => observer.closing("D"),
                _ => false,
            };
        }
    }

    pub(super) fn observe_closing(&mut self) {
        if let Some(observer) = &mut self.observer {
            let size = &self.told["closing"];
            self.stopped |= match size.as_str() {
                Some(name) => observer.closing(name),
                None => observer.closing(&size.to_string()),
            };
        }
    }
}

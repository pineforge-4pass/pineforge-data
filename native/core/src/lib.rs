use encoding::Source;
use reader::Reader;
use serde_json::Value;
use stamp::Clocks;
pub use stamp::{ClockSource, HostClock};

mod checks;
mod course;
mod daily;
mod encoding;
mod intervals;
mod layout;
mod lines;
mod numbers;
mod ordering;
mod reader;
mod report;
mod schedule;
mod size;
mod stamp;
mod storage;
mod volume;
mod words;

#[cfg(target_arch = "wasm32")]
pub const MAX_FILE_BYTES: usize = 256 * 1024 * 1024;
#[cfg(target_arch = "wasm32")]
pub const MAX_ROWS: usize = 100_000_000;

#[derive(Clone, Copy, Debug)]
struct Bar {
    line: u64,
    time: i64,
    prices: [f64; 4],
    volume: f64,
}

/// Events for callers that need the rows themselves, in reader delivery order.
/// Source line numbers are local to this input. `Read` is an engine-only row:
/// its numbers were readable by the backtest loader despite a checker fault.
pub enum ReadEvent {
    Row {
        line: u64,
        time: i64,
        prices: [f64; 4],
        volume: Option<f64>,
        dated: bool,
    },
    Read {
        line: u64,
        time: f64,
        prices: [f64; 4],
        volume: Option<f64>,
    },
    Fault(Value),
}

pub type Listener = Box<dyn FnMut(ReadEvent) -> Result<(), String> + Send>;

pub struct Check {
    lines: Source,
    reader: Reader,
    facts: Value,
    options: Value,
    failed: bool,
    #[cfg(target_arch = "wasm32")]
    remaining: usize,
}

fn charge(value: &Value, depth: u8, left: &mut usize) -> Option<()> {
    *left = left.checked_sub(64)?;
    let next = depth.checked_sub(1)?;
    match value {
        Value::String(text) => *left = left.checked_sub(text.len())?,
        Value::Object(fields) => {
            for (key, field) in fields {
                *left = left.checked_sub(key.len())?;
                charge(field, next, left)?;
            }
        }
        Value::Array(items) => {
            for field in items {
                charge(field, next, left)?;
            }
        }
        _ => {}
    }
    Some(())
}

impl Check {
    /// Install the host's clock resolver before the first byte is consumed.
    pub fn with_clock_source(mut self, source: std::sync::Arc<dyn ClockSource>) -> Self {
        self.reader.clocks = Clocks(Some(source));
        self
    }

    pub fn new(request: &Value) -> Result<Self, String> {
        let mut budget = 1024 * 1024;
        charge(request, 16, &mut budget).ok_or("request exceeds metadata limits")?;
        if !request.is_object() || request.get("rule").is_some() {
            return Err("expected a check request without a repair".into());
        }
        let options = request["options"].clone();
        intervals::validate_asked(&options["asked"])?;
        let mut reader = Reader::default();
        reader.waiting_limit = reader::MAX_WAITING;
        reader.kept_limit = reader::MAX_KEPT;
        reader.told = options["told"].clone();
        reader.facts = request["facts"].clone();
        reader.bar = options["bar"].as_str().map(str::to_owned);
        Ok(Self {
            lines: Source::default(),
            reader,
            facts: request["facts"].clone(),
            options,
            failed: false,
            #[cfg(target_arch = "wasm32")]
            remaining: MAX_FILE_BYTES,
        })
    }

    /// A terminal reader question or fault requires no more input.
    pub fn stopped(&self) -> bool {
        self.reader.stopped || self.failed
    }

    /// Respect a host's tighter evidence budgets without raising the core ceilings.
    pub fn limit_evidence(&mut self, waiting: usize, kept: usize) {
        self.reader.waiting_limit = waiting.clamp(1, reader::MAX_WAITING);
        self.reader.kept_limit = kept.clamp(1, reader::MAX_KEPT);
    }

    pub fn push(&mut self, bytes: &[u8]) -> Result<(), String> {
        self.feed(bytes, None)
    }

    /// Supply Unicode that has already been decoded by the host.
    pub fn push_text(&mut self, text: &str) -> Result<(), String> {
        self.feed(text.as_bytes(), Some(text))
    }

    fn feed(&mut self, bytes: &[u8], text: Option<&str>) -> Result<(), String> {
        if self.failed {
            return Err("check already failed".into());
        }
        // A failed feed must never allow a report on just the accepted prefix.
        self.failed = true;
        #[cfg(target_arch = "wasm32")]
        {
            self.remaining = self
                .remaining
                .checked_sub(bytes.len())
                .ok_or("file byte limit exceeded")?;
        }
        if !self.reader.stopped {
            let take = frame(&mut self.reader);
            let result = match text {
                Some(text) => self.lines.push_text(text, take),
                None => self.lines.push_events(bytes, take),
            };
            self.reader.framing(result)?;
        }
        self.failed = false;
        Ok(())
    }

    pub fn observe(&mut self, listener: Listener) {
        self.reader.observe(listener);
    }

    fn end_input(&mut self) -> Result<bool, String> {
        if self.failed {
            return Err("check already failed".into());
        }
        if !self.reader.stopped {
            let result = self.lines.finish_events(frame(&mut self.reader));
            self.reader.framing(result)?;
        }
        self.reader.utf16 = self.lines.is_non_utf8();
        self.reader.marked = self.lines.marked();
        self.reader.close()
    }

    /// Finish delivering observer events without computing a second report.
    pub fn finish_reading(mut self) -> Result<Value, String> {
        self.end_input()?;
        self.reader.rows.status()?;
        Ok(self.reader.reading())
    }

    pub fn finish(mut self) -> Result<Value, String> {
        let question = self.end_input()?;
        let schedule = schedule::Schedule::with_clocks(&self.facts, &self.reader.clocks)?;
        self.reader.resolve_dates(schedule.as_ref())?;
        self.reader.rows.status()?;
        let result = checks::run(
            &self.reader.rows,
            self.reader.report,
            &self.facts,
            &self.options,
            question,
            schedule.as_ref(),
            &self.reader.clocks,
        );
        self.reader.rows.status()?;
        result
    }
}

fn frame(
    reader: &mut Reader,
) -> impl FnMut(u64, Result<&[u8], &'static str>, bool, bool) -> Result<(), String> + '_ {
    move |line, event, non_utf8, marked| {
        reader.utf16 = non_utf8;
        reader.marked = marked;
        match event {
            Ok(data) => reader.line(line, data),
            Err(kind) => reader.damaged(line, kind),
        }
    }
}

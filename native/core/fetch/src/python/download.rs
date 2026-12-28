use super::net::{Queue, Reply};
use super::{catalogue, failure, integer, FetchError};
use crate::clock::{settled_through, Clock};
use crate::store::{Store, CHANGED_MEANWHILE, CHANGED_ORIGINAL, CHANGED_PART, LOST_ORIGINAL, NO_JOURNAL};
use crate::{archive, market, ordered, Row};
use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::path::Path;

// Older prefixes can have incomplete direct comparisons and no volume report.
const ARCHIVE_POLICY: u32 = 5;

fn json_of(obj: &Bound<'_, PyAny>) -> PyResult<Value> {
    let py = obj.py();
    let text: String = py.import("json")?.call_method1("dumps", (obj,))?.extract()?;
    serde_json::from_str(&text).map_err(|e| failure(py, "format", &e.to_string(), None))
}

fn file_error(py: Python<'_>, why: String) -> PyErr {
    let code = match why.split(':').next() {
        Some("lock" | "conflict") => "lock",
        Some("exists") => "exists",
        _ => "io",
    };
    failure(py, code, &why, None)
}

fn first_opening<'py>(
    house: &Bound<'py, PyAny>, item: &Bound<'py, PyAny>, size: &str, start: i64, end: i64,
    exchange_ms: Option<i64>, queue: &mut Queue,
) -> PyResult<(Option<i64>, Option<i64>)> {
    let py = house.py();
    let replies = PyList::empty(py);
    let mut seen = HashSet::new();
    let mut bytes = 0;
    let mut first_trade: Option<i64> = None;
    loop {
        let answer = house.call_method1("oldest", (item, size, &replies, start, end, exchange_ms))
            .map_err(|error| {
                let value = error.value(py);
                if value.getattr("code").and_then(|code| code.eq("option")).unwrap_or(false) {
                    failure(py, "option", &value.to_string(), None)
                } else {
                    error
                }
            })?;
        if answer.is_none() {
            return Ok((None, None));
        }
        if !answer.is_instance_of::<PyDict>() {
            return Ok((Some(integer(&answer, "first opening")?), first_trade));
        }
        let url: String = answer.get_item("url")?.extract()?;
        // Coinbase checks days, then hours, up to UTC midnight of trade one.
        let limit = first_trade.map_or(48, |ms| {
            let midnight = ms / 86_400_000 * 86_400_000;
            let pages = |step: i64| {
                let bars = (midnight / step - start / step).max(0) as usize;
                bars.div_ceil(300)
            };
            1 + pages(86_400_000) + pages(3_600_000)
        });
        if seen.len() >= limit || !seen.insert(url) {
            return Err(failure(py, "format", "Repeated or unbounded listing history", None));
        }
        let tag = answer.get_item("tag").and_then(|tag| tag.extract::<String>()).ok();
        let reply = match queue.ask(house, &answer) {
            Ok(reply) => reply,
            Err(error) if matches!(tag.as_deref(), Some("first-trade" | "first-before"))
                && error.value(py).getattr("code")
                .and_then(|code| code.extract::<String>()).is_ok_and(|code| code == "missing")
                => return Ok((None, None)),
            Err(error) => return Err(error),
        };
        bytes += reply.body.len();
        if bytes > 64 * 1024 * 1024 {
            return Err(failure(py, "format", "Listing history exceeds 64 MiB", None));
        }
        let body = PyBytes::new(py, &reply.body);
        if tag.as_deref() == Some("first-trade") {
            first_trade = house.call_method1("first_trade_ms", (&body,))?.extract()?;
        }
        replies.append((answer, reply.headers, body))?;
    }
}

struct Download<'py> {
    house: Bound<'py, PyAny>,
    item: Bound<'py, PyAny>,
    size: String,
    step: i64,
    anchor: i64,
    clock: Clock,
    notify_until: Option<i64>,
    quiet: bool,
    queue: Queue,
}

impl<'py> Download<'py> {
    fn questions(&self, a: i64, b: i64, retry: bool) -> PyResult<Bound<'py, PyAny>> {
        self.house.call_method1("questions", (&self.item, &self.size, a, b, retry))
    }

    fn bounds(q: &Bound<'_, PyAny>, cursor: i64, stop: i64, step: i64) -> PyResult<i64> {
        let a = integer(&q.get_item("a")?, "page start")?;
        let b = integer(&q.get_item("b")?, "page end")?;
        if a != cursor || b <= a || b > stop || (b-a) % step != 0 {
            return Err(failure(q.py(), "format", "Discontinuous page plan", Some((cursor, stop))));
        }
        Ok(b)
    }

    fn direct(&mut self, questions: &Bound<'py, PyAny>, a: i64, b: i64, step: i64, anchor: i64) -> PyResult<Vec<Row>> {
        let mut rows = Vec::new();
        let mut pending = std::collections::VecDeque::new();
        let mut plan = questions.clone();
        let (mut cursor, mut stop) = (a, b);
        loop {
            for question in plan.try_iter()? {
                let q = question?;
                let end = Self::bounds(&q, cursor, stop, step)?;
                if q.contains("checksum_url")? || q.contains("fallback")? {
                    return Err(failure(q.py(), "format", "Expected direct pages", Some((cursor,end))));
                }
                let page = self.read(&q, cursor, end, step, anchor, true)?
                    .ok_or_else(|| failure(q.py(), "format", "Expected direct candles", Some((cursor,end))))?;
                // A venue may cap a valid answer below its advertised limit.
                // Follow only the as-yet unseen suffix of this planned page.
                // Empty replies stop; every queued suffix is strictly shorter.
                if let Some(last) = page.last() {
                    let next = last.ms + step;
                    if next < end {
                        pending.push_back((next, end));
                    }
                }
                rows.extend(page);
                cursor = end;
            }
            if cursor != stop {
                return Err(failure(questions.py(), "format", "Incomplete direct plan", Some((cursor,stop))));
            }
            let Some(range) = pending.pop_front() else { break };
            (cursor, stop) = range;
            let size = if step == self.step { self.size.as_str() } else { "1h" };
            plan = self.house.call_method1("questions", (&self.item, size, cursor, stop, true))?;
        }
        rows.sort_unstable_by_key(|row| row.ms);
        Ok(rows)
    }

    // Only the adapter knows how to change a wire start without losing a bar.
    // Every attempt describes the original page, including its units and layout.
    fn price_reply(&mut self, q: &Bound<'py, PyAny>, spec: &Value, a: i64, b: i64)
        -> PyResult<(Reply, i64)>
    {
        let py = q.py();
        let range = Some((a, b));
        let mut reply = self.queue.ask(&self.house, q)?;
        let mut seen = HashSet::new();
        let mut retries = 0;
        loop {
            let receipt = self.clock.at(reply.received());
            if let Some(date) = reply.page_capture(receipt, b).filter(|&d| settled_through(d) >= b) {
                return Ok((reply, date));
            }
            drop(reply);
            if retries == 3 || !self.house.hasattr("fresh")? {
                break;
            }
            if retries == 0 {
                seen.insert(q.get_item("url")?.extract::<String>()?);
            }
            let original = q.cast::<PyDict>()?.copy()?;
            let question = self.house.call_method1("fresh", (original, retries + 1))?;
            if question.is_none() {
                break;
            }
            let url = question.get_item("url")?.extract::<String>()?;
            let expected = q.cast::<PyDict>()?.copy()?;
            expected.set_item("url", &url)?;
            if !seen.insert(url) || !expected.eq(&question)?
                || json_of(&self.house.call_method1("layout", (&question,))?)? != *spec
            {
                return Err(failure(py, "format", "Repeated or changed candle request", range));
            }
            reply = self.queue.ask(&self.house, &question)?;
            retries += 1;
        }
        let times = if retries == 3 { " three times" } else { "" };
        let why = format!("{}'s network handed on an older answer{times}. Try again in a minute.",
                          self.queue.venue);
        Err(failure(py, "retry", &why, range))
    }

    // None means a missing or shifted archive. A successful empty response
    // is Some([]); it still requires a separate coverage check.
    fn read(&mut self, q: &Bound<'py, PyAny>, a: i64, b: i64, step: i64, anchor: i64, recheck: bool) -> PyResult<Option<Vec<Row>>> {
        let py = q.py();
        let range = Some((a,b));
        let bad = |s: String| failure(py, "format", &s, range);
        let spec = json_of(&self.house.call_method1("layout", (q,))?)?;
        let archive = q.contains("checksum_url")?;
        if archive != (spec["format"] == "zip_csv") {
            return Err(bad("Archive requires a checksum".into()));
        }
        // A named end may have just passed. Wait only for the affected page;
        // earlier requests and pacing already count towards this delay.
        loop {
            let settled = settled_through(self.clock.current());
            // HTTP Date has whole seconds; the price server may trail the catalogue.
            let left = b + 1_000 - settled;
            if left <= 0 { break; }
            if let Some(end) = self.notify_until.take() {
                let seconds = ((end + 1_000 - settled) as u64).div_ceil(1000);
                if seconds >= 5 {
                    self.queue.notice(py, format!(
                        "Waiting {seconds} seconds: the exchange can still add trades to its newest bar.\n"
                    ))?;
                }
            }
            py.detach(|| std::thread::sleep(std::time::Duration::from_millis(left.min(100) as u64)));
            py.check_signals()?;
        }
        let result = if archive {
            self.queue.ask(&self.house, q).and_then(|reply| {
                let date = reply.date().map_err(bad)?.unwrap_or_else(|| self.clock.current());
                if settled_through(date) < b {
                    return Err(failure(py, "retry", "Response predates the requested close", range));
                }
                Ok((reply, date))
            })
        } else {
            self.price_reply(q, &spec, a, b)
        };
        let (reply, date) = match result {
            Ok(pair) => pair,
            Err(e) if archive && e.value(py).getattr("code").and_then(|c| c.extract::<String>()).is_ok_and(|c| c == "missing") => {
                return Ok(None);
            }
            Err(e) => {
                if let Ok(details) = e.value(py).getattr("details") {
                    details.set_item("a", a)?;
                    details.set_item("b", b)?;
                }
                return Err(e);
            }
        };
        if archive {
            let checksum = q.cast::<PyDict>()?.copy()?;
            checksum.set_item("url", q.get_item("checksum_url")?)?;
            let receipt = self.queue.ask(&self.house, checksum.as_any())?;
            let url: String = q.get_item("url")?.extract()?;
            let name = url.rsplit('/').next().unwrap_or_default();
            crate::checksum::verify(&reply.body, &receipt.body, name).map_err(bad)?;
        }
        let raw = py.detach(|| crate::decode::decode(&reply.body, &spec)).map_err(bad)?;
        if recheck && !raw.is_empty() && !raw.iter().any(|row| (a..b).contains(&row.ms)) {
            return Err(bad("No opening in the requested interval; check the page bounds and timestamp unit".into()));
        }
        crate::checked_page(raw, archive, a, b, step, anchor, date).map_err(bad)
    }

    fn compare(&mut self, rows: &mut Vec<Row>, a: i64, b: i64, state: &mut Value) -> PyResult<()> {
        use archive::HOUR;
        let py = self.house.py();
        let bad = |s: String| failure(py, "format", &s, Some((a,b)));
        let mut reference = None;
        let windows = if self.step < HOUR && HOUR % self.step == 0
            && a % HOUR == 0 && b % HOUR == 0
        {
            let plan = self.house.call_method1("questions", (&self.item, "1h", a, b, true))?;
            let hours = self.direct(&plan, a, b, HOUR, 0)?;
            let windows = archive::windows(rows, &hours, a, b, self.step).map_err(bad)?;
            reference = Some(hours);
            windows
        } else {
            // At or above one hour (or without complete UTC hours), compare
            // the requested bars directly. Never subdivide a larger bar.
            vec![(a, b)]
        };
        let mut fresh = Vec::new();
        for (left, right) in windows {
            let plan = self.questions(left, right, true)?;
            fresh.extend(self.direct(&plan, left, right, self.step, self.anchor)?);
        }
        let compared = fresh.len();
        let changes = archive::apply(rows, fresh).map_err(bad)?;
        archive::record(state["mended"].as_array_mut().unwrap(), changes, self.step);
        if let Some(hours) = reference {
            let doubts = state["doubtful"].as_array_mut().unwrap();
            archive::audit(rows, &hours, a, b, self.step, doubts).map_err(bad)?;
        } else {
            // After apply, the rows are the union of distinct openings.
            // A direct-only addition is compared; only archive-only rows lack a peer.
            let previous = state["uncompared_bars"].as_u64().unwrap();
            state["uncompared_bars"] = json!(previous + (rows.len() - compared) as u64);
        }
        Ok(())
    }

    fn page(&mut self, q: &Bound<'py, PyAny>, a: i64, b: i64, state: &mut Value) -> PyResult<crate::Coverage> {
        let bad = |s: String| failure(q.py(), "format", &s, Some((a,b)));
        let mut rows = match self.read(q, a, b, self.step, self.anchor, false)? {
            Some(mut rows) if q.contains("checksum_url")? => {
                // Every incomplete hour was queried at the requested size,
                // so remaining holes already have two independent answers.
                self.compare(&mut rows, a, b, state)?;
                return ordered(rows, a, b, self.step, self.anchor, b).map_err(bad);
            }
            Some(rows) => rows,
            None => self.direct(&q.get_item("fallback")?, a, b, self.step, self.anchor)?,
        };
        // Ask once across the affected part of a page, including zero-volume
        // openings. On quiet feeds request the original window so a real
        // neighbour can establish the bounds even on an inclusive-end API.
        let mut next = a;
        let mut left = b;
        let mut right = a;
        for row in &rows {
            let still = archive::zero(&row.fields[4]);
            if next < row.ms || still {
                left = left.min(next);
                right = row.ms + if still { self.step } else { 0 };
            }
            next = row.ms + self.step;
        }
        if next < b {
            left = left.min(next);
            right = b;
        }
        if left < right {
            if self.quiet {
                (left, right) = (a, b);
            }
            let plan = self.questions(left, right, true)?;
            let mut fresh = self.direct(&plan, left, right, self.step, self.anchor)?;
            // Only repair missing or still bars. Never replace another
            // positive opening on a direct retry or erase an earlier reply.
            fresh.retain(|bar| match rows.binary_search_by_key(&bar.ms, |r| r.ms) {
                Ok(i) => archive::zero(&rows[i].fields[4]) && !archive::zero(&bar.fields[4]),
                Err(_) => true,
            });
            archive::apply(&mut rows, fresh).map_err(bad)?;
        }
        ordered(rows, a, b, self.step, self.anchor, b)
            .map_err(|s| failure(q.py(), "format", &s, Some((a,b))))
    }
}

fn gap(state: &mut Value, a: i64, b: i64, step: i64, kind: &str) {
    if a >= b { return; }
    let count = (b-a)/step;
    state["missing_bars"] = json!(state["missing_bars"].as_i64().unwrap() + count);
    let gaps = state["gaps"].as_array_mut().unwrap();
    if let Some(last) = gaps.last_mut().filter(|g| g["b"] == a && g["kind"] == kind) {
        last["b"] = json!(b);
        last["count"] = json!(last["count"].as_i64().unwrap() + count);
    } else {
        gaps.push(json!({"a":a,"b":b,"count":count,"kind":kind}));
    }
}

// A digest covers the serialized record, not its meaning. Match every gap
// to the verified prefix before allowing a resumed page to extend it.
fn check_prefix(store: &mut Store, state: &Value, start: i64, first: i64, cursor: i64, step: i64, quiet: bool)
    -> Result<(), String>
{
    const INVALID: &str = "io: inconsistent download checkpoint";
    let mut gaps = state["gaps"].as_array().ok_or(INVALID)?.iter();
    let mut check_gap = |a: i64, b: i64, kind: &str| {
        a == b || (quiet && kind == "empty") || gaps.next().is_some_and(|g| {
            g["a"] == a && g["b"] == b && g["count"] == (b-a)/step && g["kind"] == kind
        })
    };
    if !check_gap(start, first, "outside") {
        return Err(INVALID.into());
    }
    let mut next = first;
    let mut count = 0;
    let mut first_bar = None;
    let mut last_bar = None;
    let prefix = state.get("prefix_bars").map_or(Some(0), Value::as_i64).ok_or(INVALID)?;
    let ranges = state["mended"].as_array().ok_or(INVALID)?;
    let mut after = first;
    for range in ranges {
        let a = range[0].as_i64().ok_or(INVALID)?;
        let b = range[1].as_i64().ok_or(INVALID)?;
        if !range.as_array().is_some_and(|v| v.len() == 4) || a < after || b < a || b >= cursor
            || (a-first) % step != 0 || (b-a) % step != 0 || range[2] != (b-a)/step + 1
            || a / 86_400_000 != b / 86_400_000
            || !matches!(range[3].as_str(), Some("interface" | "archive"))
        {
            return Err(INVALID.into());
        }
        after = b + step;
    }
    let mut repairs = ranges.iter().peekable();
    let mut after = first;
    for range in state["doubtful"].as_array().ok_or(INVALID)? {
        let a = range[0].as_i64().ok_or(INVALID)?;
        let b = range[1].as_i64().ok_or(INVALID)?;
        let stride = match range[3].as_str() {
            Some("uncompared") => archive::HOUR,
            Some("thin") => step,
            _ => return Err(INVALID.into()),
        };
        if !range.as_array().is_some_and(|v| v.len() == 4) || a < after || b < a
            || b > cursor - stride || a % stride != 0 || (b-a) % stride != 0
            || range[2] != (b-a)/stride + 1 || a / 86_400_000 != b / 86_400_000
        {
            return Err(INVALID.into());
        }
        after = b + stride;
    }
    store.visit_openings(|ms| {
        if count < prefix {
            if ms < 0 || ms >= first || ms % step != first % step || last_bar.is_some_and(|p| p >= ms) {
                return false;
            }
            first_bar.get_or_insert(ms);
            last_bar = Some(ms);
            count += 1;
            return true;
        }
        if ms < next || ms >= cursor || (ms-next) % step != 0 || !check_gap(next, ms, "empty") {
            return false;
        }
        if let Some(range) = repairs.peek() {
            if range[0].as_i64().is_some_and(|a| a < ms) && next != ms {
                return false;
            }
            if range[1] == ms {
                repairs.next();
            }
        }
        first_bar.get_or_insert(ms);
        last_bar = Some(ms);
        count += 1_i64;
        next = ms + step;
        true
    })?;
    if !check_gap(next, cursor, "empty") || gaps.next().is_some() || repairs.next().is_some()
        || count < prefix || state["bars"] != count || state["first_ms"] != json!(first_bar)
        || state["last_ms"] != json!(last_bar)
    {
        return Err(INVALID.into());
    }
    Ok(())
}

fn run<'py>(
    request: &Bound<'py, PyDict>,
    house: &Bound<'py, PyAny>,
    progress: Option<&Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = house.py();
    let option = |s: &str| failure(py, "option", s, None);
    let req = json_of(request)?;
    let name = req["market"].as_str().and_then(|s| s.split_once(':'))
        .ok_or_else(|| option("Expected VENUE:MARKET"))?;
    let size = req["size"].as_str().ok_or_else(|| option("Missing size"))?;
    let output = req["output"].as_str().filter(|s| !s.is_empty()).ok_or_else(|| option("Missing output"))?;
    let io = |s: String| {
        if let Some(reason) = s.strip_prefix("option: ") {
            return option(reason);
        }
        #[cfg(windows)]
        if s == "io: download interrupted" {
            return pyo3::exceptions::PyKeyboardInterrupt::new_err(());
        }
        if !s.starts_with("io: ") && s.contains(": ") {
            return file_error(py, s);
        }
        if s.contains("checkpoint") || s.contains("CSV prefix") || s.contains("partial CSV")
            || s.starts_with("missing ") || s.starts_with("io: missing ")
            || s.starts_with("unverified final") || s == CHANGED_MEANWHILE {
            let reason = match s.as_str() {
                CHANGED_MEANWHILE => format!("{output} was changed while this command was at work."),
                CHANGED_PART => format!("The half file {output}.fetching was changed since."),
                NO_JOURNAL => format!(
                    "The note {output}.fetching.json for the half file {output}.fetching is missing."
                ),
                CHANGED_ORIGINAL => format!("{output} has changed since the last start was stopped."),
                LOST_ORIGINAL => format!(
                    "{output} was there when the last start was stopped, and now it is gone."
                ),
                _ => "This download can't safely go on.".into(),
            };
            return option(&format!(
                "{reason} Move {output}.fetching and {output}.fetching.json away, then start again."
            ));
        }
        file_error(py, s)
    };
    let overwrite = match req.get("overwrite") {
        None => false,
        Some(v) => v.as_bool().ok_or_else(|| option("Expected boolean overwrite"))?,
    };
    let append = match req.get("append") {
        None => false,
        Some(v) => v.as_bool().ok_or_else(|| option("Expected boolean append"))?,
    };
    if append && overwrite {
        return Err(option("--append and --overwrite cannot be used together"));
    }
    let description = house.call_method0("describe")?;
    let facts = json_of(&description)?;
    if !facts["name"].as_str().is_some_and(|s| s.eq_ignore_ascii_case(name.0)) {
        return Err(option("Market does not match the selected venue"));
    }
    let unavailable = |sizes: Vec<String>| {
        option(&format!("{} has no {size}. It has {}", name.1, sizes.join(", ")))
    };
    let Some(step) = facts["sizes"][size].as_i64().filter(|&n| n > 0) else {
        let sizes = description.get_item("sizes")?.try_iter()?
            .map(|entry| entry?.extract::<String>()).collect::<PyResult<_>>()?;
        return Err(unavailable(sizes));
    };
    let anchor = facts["anchor_ms"][size].as_i64().unwrap_or(0);
    let aligned = |n: i64| n.rem_euclid(step) == anchor.rem_euclid(step);
    let start = req["start_ms"].as_i64().ok_or_else(|| option("Expected integer start_ms"))?;
    let requested = if req["end_ms"].is_null() {
        None
    } else {
        Some(req["end_ms"].as_i64().ok_or_else(|| option("Expected integer end_ms"))?)
    };
    if start < 0 || !aligned(start) || requested.is_some_and(|end| end <= start || !aligned(end)) {
        return Err(option("Expected whole closed bars, in increasing UTC order"));
    }
    let mut queue = Queue::new(&description)?;
    let catalogue = catalogue(house, &mut queue, "", Some(name.1))?;
    let clock = queue.first_clock.ok_or_else(|| option("Missing catalogue clock"))?;
    let now = clock.now();
    let end = clock.end(start, requested, step, anchor, size).map_err(|s| option(&s))?;
    let note = clock.note(&queue.venue);
    let listings = json_of(&catalogue)?;
    let items = listings.as_array().ok_or_else(|| option("Missing catalogue"))?;
    let listing = market::select(items, name.1).map_err(|s| failure(py, "market", &s, None))?;
    if let Some(sizes) = listing["sizes"].as_array().filter(|v| !v.iter().any(|k| k == size)) {
        return Err(unavailable(sizes.iter().filter_map(|k| k.as_str().map(String::from)).collect()));
    }
    // Notes describe this request. A previous run may have used an older
    // adapter that applied a restriction to every bar size.
    let notes = if house.hasattr("notes")? {
        let notes = house.call_method1("notes", (size,))?;
        json!(notes.cast::<PyList>()?.extract::<Vec<String>>()?)
    } else {
        facts["notes"].clone()
    };
    let identity = json!({"request":req, "id":listing["id"], "kind":listing["kind"],
                          "step":step, "anchor":anchor}).to_string();
    let pending = Store::prepare(Path::new(output), &identity, overwrite).map_err(io)?;
    // Even oldest() may ask for a candle. Check what the saved rows measure
    // before that call, while the journal is locked and the CSV is untouched.
    if let Some(prior) = pending.checkpoint() {
        for (field, label) in [("base", "base currency"), ("quote", "quote currency"),
                               ("kind", "market kind"), ("volume_unit", "volume unit")] {
            if !listing[field].as_str().is_some_and(|s| !s.trim().is_empty())
                || prior["market"][field] != listing[field]
                || (field == "volume_unit" && prior[field] != listing[field])
            {
                return Err(option(&format!(
                    "The {label} has changed or is missing. Name another file."
                )));
            }
        }
    }
    let item = py.import("json")?.call_method1("loads", (listing.to_string(),))?;
    let inspected = if append {
        py.detach(|| pending.source(step, anchor)).map_err(|e| {
            if let Some(reason) = e.strip_prefix("option: ") {
                option(&format!(
                    "nothing can be added to {output}: {}. It stays as it is. \
                     Load it anew with --overwrite, or name another file.",
                    reason.replace("{size}", size)
                ))
            } else {
                io(e)
            }
        })?
    } else { None };
    let source = inspected.as_ref().and_then(|original| original.history.as_ref());
    let prior = pending.checkpoint();
    let window = source.as_ref().map(|s| s.overlap_ms)
        .or_else(|| prior.and_then(|p| p["overlap_ms"].as_i64()).filter(|_| append));
    let start = window.unwrap_or(start);
    let (found, first_trade) = if window.is_some() { (None, None) } else {
        first_opening(house, &item, size, start, end, clock.exchange_ms(), &mut queue)?
    };
    let title = facts["title"].as_str().unwrap_or(name.0);
    // A journal describes the prefix actually scanned, even across adapter upgrades.
    let opening = match pending.checkpoint().and_then(|prior| prior.get("opening_ms")) {
        None => found,
        Some(Value::Null) => None,
        Some(saved) => {
            let prior = saved.as_i64().filter(|&ms| ms >= 0 && aligned(ms))
                .ok_or_else(|| io("invalid checkpoint opening".into()))?;
            if found.is_none() && start < prior {
                return Err(option(&format!(
                    "{title} can't confirm the first bar with which this download began. \
                     Try again in a minute. What has come stays where it is."
                )));
            }
            if found.is_some_and(|ms| ms < prior) {
                return Err(option(&format!(
                    "{title} now names another first bar for this market than when this download began. \
                     Start again with another file name; what has come stays where it is"
                )));
            }
            Some(prior)
        }
    };
    let first = opening.unwrap_or(start).max(start);
    let last = listing["end_ms"].as_i64().unwrap_or(end).min(end);
    if let Some(old) = source.filter(|s| s.last >= last) {
        let why = if requested.is_some() {
            "past the last day that you named"
        } else {
            "and that bar isn't over yet"
        };
        return Err(option(&format!(
            "{output} goes to {} already, {why}. It stays as it is.",
            crate::clock::opening_utc(old.last)
        )));
    }
    if first >= end || start >= last {
        let ticker = listing["tv"].as_str().unwrap_or(name.1);
        let why = if start >= last {
            format!("The market ended on {}", crate::clock::opening_utc(last))
        } else if let Some(ms) = first_trade {
            format!("Its first trade was at {}", crate::clock::opening_utc(ms / 60_000 * 60_000))
        } else {
            format!("Its first one is of {}", crate::clock::opening_utc(first))
        };
        return Err(option(&format!("{title} has no bars of {ticker} on these days. {why}")));
    }
    if first >= last || !aligned(first) || !aligned(last) {
        return Err(option("No complete bars within the known listing range"));
    }
    let quiet = facts["quiet"] == true;
    let mut download = Download { house: house.clone(), item, size: size.into(), step, anchor, clock,
                                  notify_until: requested.map(|_| last), quiet, queue };
    let mut state = if let Some(prior) = pending.checkpoint() {
        prior.clone()
    } else {
        let mut initial = json!({"file":output, "bars":0, "missing_bars":0, "gaps":[], "mended":[],
            "doubtful":[], "uncompared_bars":0,
            "first_ms":null,"last_ms":null,"requests":0,"next_ms":first,"stop_ms":last,
            "end_ms":end,"terms":facts["terms"]});
        gap(&mut initial, start, first, step, "outside");
        initial
    };
    if !state.is_object() {
        return Err(io("invalid checkpoint".into()));
    }
    // With no earlier file, a first transfer has identical rows in either
    // mode. Restore the counters from those rows when switching to append.
    if window.is_none() {
        if append {
            state["added"] = state["bars"].clone();
            state["changed"] = json!(0);
        } else {
            state.as_object_mut().unwrap().remove("added");
            state.as_object_mut().unwrap().remove("changed");
        }
    }
    state["asked_from_ms"] = json!(first);
    state["opening_ms"] = json!(opening);
    state["notes"] = notes;
    // Steps describe the current market, not the units of historical rows.
    state["market"] = listing.clone();
    for field in ["price_step", "size_step", "volume_unit"] {
        state[field] = listing[field].clone();
    }
    let current_end = end;
    let mut last = state["stop_ms"].as_i64().ok_or_else(|| io("missing checkpoint end".into()))?;
    let mut end = state["end_ms"].as_i64().ok_or_else(|| io("missing checkpoint bound".into()))?;
    let mut cursor = state["next_ms"].as_i64().ok_or_else(|| io("missing checkpoint cursor".into()))?;
    let previous = state["requests"].as_u64().ok_or_else(|| io("missing request count".into()))?;
    let prefix = if append && pending.checkpoint().is_some() {
        let invalid = || io("invalid append checkpoint".into());
        let bars = state["bars"].as_u64().ok_or_else(invalid)?;
        let added = state["added"].as_u64().ok_or_else(invalid)?;
        let changed = state["changed"].as_u64().ok_or_else(invalid)?;
        let n = state.get("prefix_bars").map_or(Some(0), Value::as_u64)
            .ok_or_else(invalid)?;
        let original = bars.checked_sub(added).ok_or_else(invalid)?;
        if n > original || changed > original - n || changed > 1000 {
            return Err(invalid());
        }
        if window.is_some() {
            let stop = state["append_start_ms"].as_i64().ok_or_else(invalid)?;
            let holes = state["overlap_missing"].as_u64().ok_or_else(invalid)?;
            if state["overlap_ms"] != start || start < 0 || !aligned(start)
                || stop <= start || stop > cursor || !aligned(stop) || (stop-start)/step > 1000
                || holes > state["missing_bars"].as_u64().ok_or_else(invalid)?
                || source.is_some_and(|s| n != s.bars - s.overlap.len() as u64
                    || original != s.bars || stop != s.last + step)
            {
                return Err(invalid());
            }
        }
        n
    } else { 0 };
    if cursor < first || cursor > last || last > end || end >= crate::clock::CALENDAR_END || !aligned(cursor)
        || requested.is_some_and(|limit| end != limit)
        || last != listing["end_ms"].as_i64().unwrap_or(end).min(end)
        || !aligned(last) || !aligned(end) || !state["gaps"].is_array()
        || state["bars"].as_u64().and_then(|n| n.checked_add(state["missing_bars"].as_u64()?))
            != Some(((cursor-start)/step) as u64 + prefix)
        || previous > i64::MAX as u64 {
        return Err(io("inconsistent download checkpoint".into()));
    }
    if pending.checkpoint().is_some() && (state["archive_rechecks"] != ARCHIVE_POLICY
        || !state["mended"].is_array() || !state["doubtful"].is_array()
        || !state["uncompared_bars"].as_u64().is_some_and(|n| n <= state["bars"].as_u64().unwrap())) {
        return Err(io("checkpoint predates archive checks".into()));
    }
    // A wrong market must not leave a journal that blocks the correct one.
    let replacement = if let Some(old) = source.filter(|_| pending.checkpoint().is_none()) {
        let stop = old.last + step;
        let mut fresh = Vec::new();
        for question in download.questions(cursor, stop, true)?.try_iter()? {
            let q = question?;
            let b = Download::bounds(&q, cursor, stop, step)?;
            let (rows, _) = download.page(&q, cursor, b, &mut state)?;
            fresh.extend(rows);
            cursor = b;
        }
        if cursor != stop {
            return Err(failure(py, "format", "Incomplete overlap plan", Some((cursor, stop))));
        }
        let update = old.merge(fresh, req["market"].as_str().unwrap(), size, title, output).map_err(io)?;
        // Only holes in the union are missing. The venue may have omitted
        // openings this file already contains, including its last bar.
        let (rows, holes) = ordered(update.rows, first, stop, step, anchor, stop)
            .map_err(|s| option(&s))?;
        if quiet {
            state["missing_bars"] = json!((stop - first) / step - rows.len() as i64);
        } else {
            for (a, b) in holes { gap(&mut state, a, b, step, "empty"); }
        }
        let kept = old.bars - old.overlap.len() as u64;
        state["prefix_bars"] = json!(kept);
        state["overlap_ms"] = json!(first);
        state["append_start_ms"] = json!(stop);
        state["overlap_missing"] = state["missing_bars"].clone();
        state["added"] = json!(update.added);
        state["changed"] = json!(update.changed);
        state["bars"] = json!(kept + rows.len() as u64);
        state["first_ms"] = json!(old.first);
        state["last_ms"] = json!(old.last);
        state["requests"] = json!(download.queue.requests);
        state["next_ms"] = json!(stop);
        state["plan_complete"] = json!(stop == last);
        state["archive_rechecks"] = json!(ARCHIVE_POLICY);
        Some((old, rows))
    } else { None };
    let mut store = Store::begin(pending, inspected.as_ref().map(|s| s.digest.as_str())).map_err(io)?;
    if store.checkpoint().is_some() {
        py.detach(|| check_prefix(&mut store, &state, start, first, cursor, step, quiet)).map_err(io)?;
    }
    if cursor == last && state["plan_complete"] != true {
        return Err(io("unverified final page; restart with a new output path".into()));
    }
    if end > now {
        return Err(option(&clock.behind(title, end, cursor)));
    }
    // Extend only a verified, unpublished open request, together with its next page.
    if requested.is_none() && store.checkpoint().is_some() && !store.published() && current_end > end {
        end = current_end;
        last = listing["end_ms"].as_i64().unwrap_or(end).min(end);
        state["end_ms"] = json!(end);
        state["stop_ms"] = json!(last);
    }
    if let Some((old, fresh)) = replacement {
        py.detach(|| {
            store.stage_prefix(old)?;
            store.append(&fresh, &state)
        }).map_err(io)?;
    }
    drop(inspected);
    if cursor < last {
        // Only the checked prefix can tell us the last saved row: the cursor
        // may be many quiet intervals later. Keep page callbacks page-only.
        if previous > 0 && !store.published() {
            let notice = progress.and_then(|callback| callback.getattr("resumed").ok())
                .filter(|method| method.is_callable());
            if let (Some(notice), Some(ms)) = (notice, state["last_ms"].as_i64()) {
                notice.call1((state["bars"].as_u64(), ms))?;
            }
        }
        let questions = download.questions(cursor, last, false)?;
        let mut plan = questions.try_iter()?;
        while let Some(q) = plan.next().transpose()? {
            let b = Download::bounds(&q, cursor, last, step)?;
            // A generator can yield a final page and still reject the plan
            // on its next call. Never commit the terminal cursor before EOF.
            if b == last && plan.next().transpose()?.is_some() {
                return Err(failure(py, "format", "Extra page after requested end", Some((cursor,last))));
            }
            let (rows, holes) = download.page(&q, cursor, b, &mut state)?;
            if quiet {
                // Ordered, distinct openings and the verified cursor determine the
                // count, including on restart. Never accumulate a range per lull.
                let missing = (b - cursor) / step - rows.len() as i64;
                state["missing_bars"] = json!(state["missing_bars"].as_i64().unwrap() + missing);
            } else {
                for (a, b) in holes {
                    gap(&mut state, a, b, step, "empty");
                }
            }
            if let Some(row) = rows.first() {
                if state["first_ms"].is_null() {
                    state["first_ms"] = json!(row.ms);
                }
                state["last_ms"] = json!(rows.last().unwrap().ms);
            }
            state["bars"] = json!(state["bars"].as_u64().unwrap() + rows.len() as u64);
            if append {
                state["added"] = json!(state["added"].as_u64().unwrap() + rows.len() as u64);
            }
            state["requests"] = json!(previous + download.queue.requests);
            state["next_ms"] = json!(b);
            state["plan_complete"] = json!(b == last);
            state["archive_rechecks"] = json!(ARCHIVE_POLICY);
            py.detach(|| store.append(&rows, &state)).map_err(io)?;
            cursor = b;
            if let Some(callback) = progress {
                let update = PyDict::new(py);
                update.set_item("asked_from_ms", first)?;
                update.set_item("stop_ms", last)?;
                update.set_item("next_ms", cursor)?;
                update.set_item("bars", state["bars"].as_u64())?;
                update.set_item("requests", state["requests"].as_u64())?;
                update.set_item("remaining_seconds", py.None())?;
                callback.call1((update,))?;
                download.queue.live_progress = callback.getattr("live")
                    .and_then(|live| live.extract::<bool>()).unwrap_or(false);
            }
            py.check_signals()?;
        }
    }
    if cursor != last {
        return Err(failure(py, "format", "Incomplete question plan", Some((cursor,last))));
    }
    gap(&mut state, last, end, step, "outside");
    let kept = state["prefix_bars"].as_i64().unwrap_or(0);
    if state["bars"].as_i64().unwrap() + state["missing_bars"].as_i64().unwrap() != (end-start)/step + kept {
        return Err(io("checkpoint coverage does not match the requested interval".into()));
    }
    // Keep complete coverage in the journal for prefix verification. Only
    // the final report excludes holes and still bars in the old file.
    let beginning = if let Some(stop) = state["append_start_ms"].as_i64() {
        let old_missing = state["overlap_missing"].as_i64().unwrap();
        state["missing_bars"] = json!(state["missing_bars"].as_i64().unwrap() - old_missing);
        state["gaps"].as_array_mut().unwrap().retain(|g| g["b"].as_i64().is_some_and(|b| b > stop));
        stop
    } else { start };
    let (empty, runs) = if beginning == end {
        (0, Vec::new())
    } else {
        py.detach(|| store.volume_since(step, (end-beginning)/step, beginning)).map_err(io)?
    };
    state["empty_bars"] = json!(empty);
    state["empty_runs"] = json!(runs);
    // The clock belongs to this invocation. Never save its note in the
    // checkpoint, where a restart could duplicate an obsolete offset.
    if let Some(note) = note {
        if state["notes"].is_null() {
            state["notes"] = json!([]);
        }
        state["notes"].as_array_mut().ok_or_else(|| io("invalid checkpoint notes".into()))?
            .push(json!(note));
    }
    state.as_object_mut().unwrap().remove("opening_ms");
    state.as_object_mut().unwrap().remove("prefix_bars");
    state.as_object_mut().unwrap().remove("overlap_ms");
    state.as_object_mut().unwrap().remove("overlap_missing");
    state["sha256"] = json!(py.detach(|| store.finish()).map_err(io)?);
    py.import("json")?.call_method1("loads", (state.to_string(),))
}

#[pyfunction(signature=(request, house, progress=None))]
pub(super) fn fetch<'py>(
    request: &Bound<'py, PyDict>,
    house: &Bound<'py, PyAny>,
    progress: Option<&Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let py = house.py();
    run(request, house, progress).map_err(|e| {
        if e.is_instance_of::<FetchError>(py) || !e.is_instance_of::<PyException>(py) {
            return e;
        }
        failure(py, "format", &e.to_string(), None)
    })
}

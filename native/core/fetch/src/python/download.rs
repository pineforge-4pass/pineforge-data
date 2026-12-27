use super::{catalogue, failure, integer, net::Queue, FetchError};
use crate::{archive, market, ordered, store::Store, Row};
use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyList};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::path::Path;

// Version 4 changes the winner when the sources agree only on volume.
const ARCHIVE_POLICY: u32 = 4;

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
    house: &Bound<'py, PyAny>, item: &Bound<'py, PyAny>, size: &str, queue: &mut Queue,
) -> PyResult<Option<i64>> {
    let py = house.py();
    let replies = PyList::empty(py);
    let mut seen = HashSet::new();
    let mut bytes = 0;
    loop {
        let answer = house.call_method1("oldest", (item, size, &replies))?;
        if answer.is_none() {
            return Ok(None);
        }
        if !answer.is_instance_of::<PyDict>() {
            return integer(&answer, "first opening").map(Some);
        }
        let url: String = answer.get_item("url")?.extract()?;
        if seen.len() >= 32 || !seen.insert(url) {
            return Err(failure(py, "format", "Repeated or unbounded listing history", None));
        }
        let reply = queue.ask(house, &answer)?;
        bytes += reply.body.len();
        if bytes > 64 * 1024 * 1024 {
            return Err(failure(py, "format", "Listing history exceeds 64 MiB", None));
        }
        replies.append((answer, reply.headers, PyBytes::new(py, &reply.body)))?;
    }
}

struct Download<'py> {
    house: Bound<'py, PyAny>,
    item: Bound<'py, PyAny>,
    size: String,
    step: i64,
    anchor: i64,
    now: i64,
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
        let mut cursor = a;
        let mut rows = Vec::new();
        for question in questions.try_iter()? {
            let q = question?;
            let end = Self::bounds(&q, cursor, b, step)?;
            if q.contains("checksum_url")? || q.contains("fallback")? {
                return Err(failure(q.py(), "format", "Expected direct pages", Some((cursor,end))));
            }
            let page = self.read(&q, cursor, end, step, anchor, true)?;
            rows.extend(page.ok_or_else(|| failure(q.py(), "format", "Expected direct candles", Some((cursor,end))))?);
            cursor = end;
        }
        if cursor != b {
            return Err(failure(questions.py(), "format", "Incomplete direct plan", Some((cursor,b))));
        }
        Ok(rows)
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
        let reply = match self.queue.ask(&self.house, q) {
            Ok(reply) => reply,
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
        let date = reply.date().map_err(bad)?.unwrap_or(self.now);
        if date < b {
            return Err(failure(py, "retry", "Response predates the requested close", range));
        }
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

    fn comparison(&mut self, rows: &[Row], a: i64, b: i64) -> PyResult<Vec<Row>> {
        use archive::HOUR;
        let windows = if self.step < HOUR && HOUR % self.step == 0
            && a % HOUR == 0 && b % HOUR == 0
        {
            let plan = self.house.call_method1("questions", (&self.item, "1h", a, b, true))?;
            let hours = self.direct(&plan, a, b, HOUR, 0)?;
            archive::windows(rows, &hours, a, b, self.step)
                .map_err(|s| failure(self.house.py(), "format", &s, Some((a,b))))?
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
        Ok(fresh)
    }

    fn page(&mut self, q: &Bound<'py, PyAny>, a: i64, b: i64, ranges: &mut Vec<Value>) -> PyResult<crate::Coverage> {
        let bad = |s: String| failure(q.py(), "format", &s, Some((a,b)));
        let mut rows = match self.read(q, a, b, self.step, self.anchor, false)? {
            Some(mut rows) if q.contains("checksum_url")? => {
                // Every incomplete hour was queried at the requested size,
                // so remaining holes already have two independent answers.
                let fresh = self.comparison(&rows, a, b)?;
                let changes = archive::apply(&mut rows, fresh).map_err(bad)?;
                archive::record(ranges, changes, self.step);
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
fn check_prefix(store: &mut Store, state: &Value, start: i64, first: i64, cursor: i64, step: i64)
    -> Result<(), String>
{
    const INVALID: &str = "io: inconsistent download checkpoint";
    let mut gaps = state["gaps"].as_array().ok_or(INVALID)?.iter();
    let mut check_gap = |a: i64, b: i64, kind: &str| {
        a == b || gaps.next().is_some_and(|g| {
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
    store.visit_openings(|ms| {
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
        || state["bars"] != count || state["first_ms"] != json!(first_bar)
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
        if !s.starts_with("io: ") && s.contains(": ") {
            return file_error(py, s);
        }
        if s.contains("checkpoint") || s.contains("CSV prefix") || s.contains("partial CSV")
            || s.starts_with("missing ") || s.starts_with("io: missing ")
            || s.starts_with("unverified final") {
            return option(&format!(
                "Cannot resume this download safely; move aside {output}.fetching and {output}.fetching.json before starting again"
            ));
        }
        file_error(py, s)
    };
    let overwrite = match req.get("overwrite") {
        None => false,
        Some(v) => v.as_bool().ok_or_else(|| option("Expected boolean overwrite"))?,
    };
    let description = house.call_method0("describe")?;
    let facts = json_of(&description)?;
    if !facts["name"].as_str().is_some_and(|s| s.eq_ignore_ascii_case(name.0)) {
        return Err(option("Market does not match the selected venue"));
    }
    let step = facts["sizes"][size].as_i64().filter(|&n| n > 0)
        .ok_or_else(|| option(&format!("Unknown size {size}: {}", facts["sizes"])))?;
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
    let catalogue = catalogue(house, &mut queue, "")?;
    let clock = queue.first_clock.as_ref().ok_or_else(|| option("Missing catalogue clock"))?;
    let now = clock.now();
    let end = clock.end(start, requested, step, anchor, size).map_err(|s| option(&s))?;
    let note = clock.note(facts["name"].as_str().unwrap_or(name.0));
    let listings = json_of(&catalogue)?;
    let items = listings.as_array().ok_or_else(|| option("Missing catalogue"))?;
    let listing = market::select(items, name.1).map_err(|s| failure(py, "market", &s, None))?;
    if listing["sizes"].as_array().is_some_and(|v| !v.iter().any(|k| k == size)) {
        return Err(option(&format!("Size unavailable for this market: {}", listing["sizes"])));
    }
    let item = py.import("json")?.call_method1("loads", (listing.to_string(),))?;
    let first = first_opening(house, &item, size, &mut queue)?.unwrap_or(start).max(start);
    let last = listing["end_ms"].as_i64().unwrap_or(end).min(end);
    if first >= last || !aligned(first) || !aligned(last) {
        return Err(option("No complete bars within the known listing range"));
    }
    let quiet = facts["quiet"] == true;
    let mut download = Download { house: house.clone(), item, size: size.into(), step, anchor, now, quiet, queue };
    let identity = json!({"request":req, "id":listing["id"], "kind":listing["kind"],
                          "step":step, "anchor":anchor}).to_string();
    let mut store = Store::open(Path::new(output), &identity, overwrite).map_err(io)?;
    let mut state = if let Some(prior) = store.checkpoint() {
        prior.clone()
    } else {
        let mut initial = json!({"file":output, "bars":0, "missing_bars":0, "gaps":[], "mended":[],
            "first_ms":null,"last_ms":null,"requests":0,"next_ms":first,"stop_ms":last,
            "end_ms":end,"notes":facts["notes"],"terms":facts["terms"],
            "price_step":listing["price_step"],"size_step":listing["size_step"],
            "volume_unit":listing["volume_unit"]});
        gap(&mut initial, start, first, step, "outside");
        initial
    };
    if !state.is_object() {
        return Err(io("invalid checkpoint".into()));
    }
    if state.get("market").is_none() {
        state["market"] = listing.clone();
    }
    let last = state["stop_ms"].as_i64().ok_or_else(|| io("missing checkpoint end".into()))?;
    let end = state["end_ms"].as_i64().ok_or_else(|| io("missing checkpoint bound".into()))?;
    let mut cursor = state["next_ms"].as_i64().ok_or_else(|| io("missing checkpoint cursor".into()))?;
    let previous = state["requests"].as_u64().ok_or_else(|| io("missing request count".into()))?;
    if cursor < first || cursor > last || last > end || end > now || !aligned(cursor)
        || requested.is_some_and(|limit| end != limit)
        || last != listing["end_ms"].as_i64().unwrap_or(end).min(end)
        || !aligned(last) || !aligned(end) || !state["gaps"].is_array()
        || state["bars"].as_u64().and_then(|n| n.checked_add(state["missing_bars"].as_u64()?))
            != Some(((cursor-start)/step) as u64)
        || previous > i64::MAX as u64 {
        return Err(io("inconsistent download checkpoint".into()));
    }
    if store.checkpoint().is_some() && (state["archive_rechecks"] != ARCHIVE_POLICY || !state["mended"].is_array()) {
        return Err(io("checkpoint predates archive checks".into()));
    }
    if store.checkpoint().is_some() {
        py.detach(|| check_prefix(&mut store, &state, start, first, cursor, step)).map_err(io)?;
    }
    if cursor == last && state["plan_complete"] != true {
        return Err(io("unverified final page; restart with a new output path".into()));
    }
    if cursor < last {
        let questions = download.questions(cursor, last, false)?;
        let mut plan = questions.try_iter()?;
        while let Some(q) = plan.next().transpose()? {
            let b = Download::bounds(&q, cursor, last, step)?;
            // A generator can yield a final page and still reject the plan
            // on its next call. Never commit the terminal cursor before EOF.
            if b == last && plan.next().transpose()?.is_some() {
                return Err(failure(py, "format", "Extra page after requested end", Some((cursor,last))));
            }
            let ranges = state["mended"].as_array_mut().ok_or_else(|| io("invalid checkpoint ranges".into()))?;
            let (rows, holes) = download.page(&q, cursor, b, ranges)?;
            for (a, b) in holes {
                gap(&mut state, a, b, step, "empty");
            }
            if let Some(row) = rows.first() {
                if state["first_ms"].is_null() {
                    state["first_ms"] = json!(row.ms);
                }
                state["last_ms"] = json!(rows.last().unwrap().ms);
            }
            state["bars"] = json!(state["bars"].as_u64().unwrap() + rows.len() as u64);
            state["requests"] = json!(previous + download.queue.requests);
            state["next_ms"] = json!(b);
            state["plan_complete"] = json!(b == last);
            state["archive_rechecks"] = json!(ARCHIVE_POLICY);
            py.detach(|| store.append(&rows, &state)).map_err(io)?;
            cursor = b;
            if let Some(callback) = progress {
                let update = PyDict::new(py);
                update.set_item("next_ms", cursor)?;
                update.set_item("bars", state["bars"].as_u64())?;
                update.set_item("requests", state["requests"].as_u64())?;
                update.set_item("remaining_seconds", py.None())?;
                callback.call1((update,))?;
            }
            py.check_signals()?;
        }
    }
    if cursor != last {
        return Err(failure(py, "format", "Incomplete question plan", Some((cursor,last))));
    }
    gap(&mut state, last, end, step, "outside");
    if state["bars"].as_i64().unwrap() + state["missing_bars"].as_i64().unwrap() != (end-start)/step {
        return Err(io("checkpoint coverage does not match the requested interval".into()));
    }
    let (empty, runs) = py.detach(|| store.volume_summary(step, (end-start)/step)).map_err(io)?;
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

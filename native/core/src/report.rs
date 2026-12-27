use crate::{schedule::Schedule, size::Size, words};
use chrono::{DateTime, SecondsFormat};
use serde_json::{json, Value};
use std::collections::BTreeMap;

pub(crate) const ORDER: &[&str] = &[
    "not_text",
    "packed",
    "separator",
    "columns",
    "question",
    "empty",
    "quote",
    "line_too_long",
    "number",
    "time_form",
    "time_mixed",
    "time_rounded",
    "time_day_number",
    "time_zone_letters",
    "time_skipped",
    "time_range",
    "doubles",
    "times_back",
    "impossible_bar",
    "volume_negative",
    "dates_only",
    "days_moved",
    "day_unclear",
    "last_bar",
    "closings_moved",
    "lines_skipped",
    "decimal_point",
    "cut_short",
    "bar_size_unclear",
    "bar_size_changes",
    "missing_bars",
    "empty_days",
    "long_gaps",
    "outside_hours",
    "odd_hour",
    "closing_times",
    "other_time_zone",
    "no_summer_time",
    "zero_price",
    "jumps",
    "splits",
    "volume_unit",
    "still",
    "off_step",
    "no_volume",
    "zero_volume",
];

const GRADES: [&str; 4] = ["stop", "wrong", "look", "note"];
pub(crate) const MOST_PLACES: usize = 20;

pub(crate) fn iso(time: i64) -> Option<String> {
    DateTime::from_timestamp_millis(time)
        .map(|date| date.to_rfc3339_opts(SecondsFormat::AutoSi, true))
}

fn fact_text(value: &Value) -> Option<&str> {
    let text = value
        .as_str()?
        .trim_matches(|c: char| c == '\u{feff}' || (c != '\u{85}' && c.is_whitespace()));
    (!text.is_empty()).then_some(text)
}

pub(crate) fn without_hours(facts: &Value, clocks: &crate::Clocks) -> Value {
    // Validate independently: an absent zone must not hide an invalid session, or vice versa.
    let mut needs = Vec::new();
    let mut lacks = Vec::new();
    let zone = fact_text(&facts["timezone"]);
    if zone.is_none_or(|name| clocks.market(name).is_err()) {
        needs.push("timezone");
        lacks.push(if zone.is_some() {
            "a time zone (timezone) that is known"
        } else {
            "the time zone (timezone)"
        });
    }
    let session = fact_text(&facts["session"]);
    if session.is_none_or(|session| {
        Schedule::read(&json!({"timezone":"UTC", "session":session})).is_err()
    }) {
        needs.push("session");
        lacks.push(if session.is_some() {
            "trading hours (session) that can be read"
        } else {
            "the trading hours (session)"
        });
    }
    let verb = if needs.contains(&"session") {
        "weren't"
    } else {
        "wasn't"
    };
    json!({
        "kinds":["missing_bars","empty_days","outside_hours","odd_hour","closing_times",
                 "other_time_zone","no_summer_time"],
        "needs":needs,
        "text":format!("Which bars should be there, and whether the clock is right: {} {verb} given.", lacks.join(" and "))
    })
}

// Whole quantities in price-check/1 are JSON integers, even when calculated as floats.
// Above 2^53 the Python reporter uses the shortest decimal, not a truncating cast.
fn whole(value: &mut Value) {
    if let Value::Number(n) = value {
        if !n.is_f64() {
            return;
        }
        if let Some(x) = n.as_f64().filter(|x| x.fract() == 0.0) {
            if x.abs() <= (1_u64 << 53) as f64 {
                *value = Value::from(x as i64);
            } else if let Ok(integer) = x.to_string().parse::<i128>() {
                if let Some(number) = serde_json::Number::from_i128(integer) {
                    *value = Value::Number(number);
                }
            }
        }
    }
}

#[derive(Default)]
pub(crate) struct Spots {
    pub count: usize,
    pub longest: usize,
    places: usize,
    shown: Vec<Value>,
    // Last row, index of place, and length, including runs beyond the sample.
    runs: BTreeMap<Option<&'static str>, (usize, usize, usize)>,
}

impl Spots {
    pub(crate) fn set_totals(&mut self, count: usize, places: usize, longest: usize) {
        self.count = count;
        self.places = places.max(self.shown.len());
        self.longest = longest;
    }

    pub fn annotate(&mut self, key: &str, value: Value) {
        if self.places <= MOST_PLACES {
            if let Some(place) = self.shown.last_mut() {
                place[key] = value;
            }
        }
    }

    pub fn add(
        &mut self,
        line: Option<u64>,
        from: Option<i64>,
        to: Option<i64>,
        count: usize,
        column: Option<&str>,
    ) {
        self.count += count;
        self.longest = self.longest.max(count);
        self.places += 1;
        if self.places <= MOST_PLACES {
            let mut place = json!({"line":line, "from":from.and_then(iso), "to":to.and_then(iso), "count":count});
            if let Some(name) = column {
                place["column"] = json!(name);
            }
            self.shown.push(place);
        }
    }

    pub fn next(
        &mut self,
        index: usize,
        line: u64,
        time: Option<i64>,
        column: Option<&'static str>,
    ) {
        if let Some((previous, place, length)) = self.runs.get_mut(&column) {
            if previous.checked_add(1) == Some(index) {
                *previous = index;
                *length += 1;
                self.count += 1;
                self.longest = self.longest.max(*length);
                if let Some(found) = self.shown.get_mut(*place) {
                    found["count"] = json!(*length);
                    found["to"] = json!(time.and_then(iso));
                }
                return;
            }
        }
        self.runs.insert(column, (index, self.places, 1));
        self.add(Some(line), time, time, 1, column);
    }
}

/// Only size changes can have signed spans in v26. The sum is bounded by
/// the number of windows times the 100-million-row limit, well within i64.
#[derive(Default)]
pub(crate) struct ChangeSpots {
    total: i64,
    places: Spots,
}

impl ChangeSpots {
    pub(crate) fn add(&mut self, first: crate::Bar, last: i64, delta: i64) {
        self.total += delta;
        self.places
            .add(Some(first.line), Some(first.time), Some(last), 0, None);
        self.places.annotate("count", json!(delta));
    }
}

#[derive(Default)]
pub(crate) struct Report {
    pub findings: Vec<Value>,
    pub unchecked: Vec<Value>,
    pub engine: Option<(&'static str, String)>,
}

impl Report {
    pub(crate) fn tell_changes(&mut self, changes: ChangeSpots, rows: usize, values: Value) {
        if changes.total != 0 {
            let kind = "bar_size_changes";
            let spots = changes.places;
            let text = words::sentence(kind, 0, Some(rows), &values);
            self.findings.push(json!({
                "kind":kind, "grade":"wrong", "count":changes.total, "of":rows,
                "places":spots.shown, "more_places":spots.places - spots.shown.len(),
                "values":values, "text":text
            }));
        }
    }

    pub fn tell(
        &mut self,
        kind: &str,
        grade: &str,
        spots: Spots,
        of: Option<usize>,
        values: Value,
    ) {
        if spots.count == 0 {
            return;
        }
        let count = match kind {
            "long_gaps" | "still" | "volume_unit" => spots.places,
            _ => spots.count,
        };
        let text = words::sentence(kind, count, of, &values);
        let mut finding = json!({
            "kind":kind, "grade":grade, "count":count, "of":of,
            "places":spots.shown, "more_places":spots.places - spots.shown.len(),
            "values":values, "text":text
        });
        if kind == "splits"
            && !spots.shown.is_empty()
            && spots.shown.iter().all(|place| place["no_rule"] == true)
        {
            finding["no_rule"] = json!(true);
            for place in finding["places"].as_array_mut().into_iter().flatten() {
                if let Some(fields) = place.as_object_mut() {
                    fields.remove("no_rule");
                }
            }
        }
        self.findings.push(finding);
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn tell_clock(
        &mut self,
        kind: &str,
        spots: Spots,
        total: usize,
        values: Value,
        move_minutes: i64,
        holes: usize,
        missing: usize,
    ) {
        if spots.count == 0 {
            return;
        }
        self.tell(kind, "wrong", spots, Some(total), values);
        if let Some(finding) = self.findings.last_mut() {
            if let Some(text) = words::clock_sentence(finding, move_minutes, holes, missing) {
                finding["text"] = Value::String(text);
            }
        }
    }

    pub fn unreadable(&mut self, no_rows: bool) {
        let kinds = ORDER
            .iter()
            .copied()
            .skip_while(|kind| *kind != "bar_size_unclear")
            .collect::<Vec<_>>();
        let why = if no_rows {
            "none of them could be read"
        } else {
            "the file isn't read any further than its question"
        };
        self.unchecked
            .push(json!({"kinds":kinds,"needs":["readable_file"],
            "text":format!("The bars themselves: {why}.")}));
    }

    pub fn finish(
        mut self,
        facts: &Value,
        rows: usize,
        range: (Option<i64>, Option<i64>),
        size: Option<Size>,
        volume: bool,
        options: &Value,
    ) -> Value {
        for item in &mut self.findings {
            if let Some((cause, message)) = &self.engine {
                if item["kind"] == *cause {
                    item["engine"] = json!(message);
                }
            }
            if let Some(values) = item["values"].as_object_mut() {
                values.values_mut().for_each(whole);
            }
            for place in item["places"].as_array_mut().into_iter().flatten() {
                for key in ["percent", "measured"] {
                    if let Some(value) = place.get_mut(key) {
                        whole(value);
                    }
                }
            }
            let reason = match item["kind"].as_str() {
                Some("missing_bars" | "empty_days") if options["gaps"] == "no_trade" => "no_trade",
                Some("jumps") if options["prices"] == "proven" => "proven",
                _ => continue,
            };
            item["grade"] = json!("note");
            item["values"]["reason"] = json!(reason);
            item["text"] = Value::String(words::sentence(
                item["kind"].as_str().unwrap_or_default(),
                item["count"].as_u64().unwrap_or_default() as usize,
                item["of"].as_u64().map(|n| n as usize),
                &item["values"],
            ));
        }
        self.findings.sort_by_key(|item| {
            let grade = GRADES.iter().position(|name| item["grade"] == *name);
            let order = ORDER.iter().position(|name| item["kind"] == *name);
            (grade, order)
        });
        let verdict = match self
            .findings
            .first()
            .and_then(|item| item["grade"].as_str())
        {
            Some("note") | None => "clean",
            Some(grade) => grade,
        };
        let (first, last) = range;
        let summary = words::summary(rows, first, last, size, verdict, &self.findings);
        let text = |key: &str, limit: usize| {
            fact_text(&facts[key]).map(|name| name.chars().take(limit).collect::<String>())
        };
        let mut mintick = facts["mintick"]
            .as_f64()
            .filter(|price| *price > 0.0)
            .map_or(Value::Null, |_| facts["mintick"].clone());
        whole(&mut mintick);
        json!({
            "report":"price-check/1", "verdict":verdict, "summary":summary,
            "data":{"rows":rows, "bar":size.map(Size::name), "first":first.and_then(iso),
                    "last":last.and_then(iso), "volume":volume},
            "facts":{"timezone":text("timezone",64), "session":text("session",200),
                     "mintick":mintick,
                     "session_holidays":facts["session_holidays"].as_array().map(Vec::len)},
            "findings":self.findings, "not_checked":self.unchecked
        })
    }
}

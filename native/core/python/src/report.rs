use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyList};
use pyo3::IntoPyObjectExt;
use serde_json::{Map, Value};

// The CLI runs json.dumps(report) without sort_keys. serde_json::Map can be
// sorted or insertion-ordered depending on other crates in the host's build.
// Recreate the insertion order used by PriceCheck and Spot.place explicitly.
fn order(key: &str, fields: &Map<String, Value>) -> &'static [&'static str] {
    match key {
        "" => &[
            "report",
            "verdict",
            "summary",
            "data",
            "facts",
            "findings",
            "not_checked",
        ],
        "data" => &["rows", "bar", "first", "last", "volume"],
        "facts" => &["timezone", "session", "mintick", "session_holidays"],
        "findings" => &[
            "kind",
            "no_rule",
            "grade",
            "count",
            "of",
            "places",
            "more_places",
            "values",
            "text",
            "engine",
        ],
        "places" => &[
            "line", "from", "to", "count", "column", "percent", "ratio", "measured", "no_rule",
        ],
        "not_checked" => &["kinds", "needs", "text"],
        "reading" => &["lines", "fault", "question", "example", "dated"],
        "fault" => &["code", "line", "column", "missing"],
        "example" => &[
            "ask", "role", "line", "at", "names", "cells", "next", "times",
        ],
        "next" => &["line", "cells"],
        "event"
            if matches!(
                fields.get("kind").and_then(Value::as_str),
                Some("question" | "decimal_point")
            ) =>
        {
            &["kind", "column", "line", "values"]
        }
        "event" => &["kind", "line", "column", "values", "engine"],
        // shifted() introduces the move before counting the bars it would put
        // inside. explain() records both counts before specifying the move.
        "values" if fields.contains_key("move_minutes") && !fields.contains_key("openings_now") => {
            &["inside_now", "move_minutes", "inside_moved"]
        }
        "values" => &[
            "ask",
            "role",
            "columns",
            "fields",
            "headings",
            "same",
            "different",
            "opens",
            "stand",
            "bar",
            "bars",
            "side",
            "before",
            "after",
            "longest",
            "openings_now",
            "openings_moved",
            "inside_now",
            "inside_moved",
            "move_minutes",
            "move_minutes_summer",
            "either_way",
            "times",
            "larger",
            "decimals",
            "reason",
        ],
        _ => &[],
    }
}

pub(crate) fn python<'py>(
    py: Python<'py>,
    key: &str,
    value: &Value,
) -> PyResult<Bound<'py, PyAny>> {
    match value {
        Value::Null => Ok(py.None().into_bound(py)),
        Value::Bool(b) => b.into_bound_py_any(py),
        Value::String(s) => s.into_bound_py_any(py),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                return i.into_bound_py_any(py);
            }
            if let Some(i) = n.as_u64() {
                return i.into_bound_py_any(py);
            }
            let x = n
                .as_f64()
                .ok_or_else(|| PyValueError::new_err("invalid report number"))?;
            // A whole value above u64::MAX remains a float in the Rust report.
            // Python's whole() emits an arbitrary-precision integer instead.
            if x.fract() == 0.0 {
                let int = py.get_type::<PyInt>();
                if x.abs() > (1_u64 << 53) as f64 && x.abs() < 1e21 {
                    return int.call1((x.to_string(),));
                }
                return int.call1((x,));
            }
            x.into_bound_py_any(py)
        }
        Value::Array(values) => {
            let list = PyList::empty(py);
            for item in values {
                list.append(python(py, key, item)?)?;
            }
            Ok(list.into_any())
        }
        Value::Object(fields) => {
            let dict = PyDict::new(py);
            let keys = order(key, fields);
            for &name in keys {
                if let Some(field) = fields.get(name) {
                    dict.set_item(name, python(py, name, field)?)?;
                }
            }
            if dict.len() != fields.len() {
                for (name, field) in fields {
                    if !keys.contains(&name.as_str()) {
                        dict.set_item(name, python(py, name, field)?)?;
                    }
                }
            }
            Ok(dict.into_any())
        }
    }
}

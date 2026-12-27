//! Only descriptors cross the JSON bridge. Candle tokens stay in the raw reply.
mod net;
mod download;
use std::collections::{HashMap, HashSet};
use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PyInt, PyList};

pyo3::create_exception!(pineforge_data._core, FetchError, PyException);

fn failure(py: Python<'_>, code: &str, message: &str, bounds: Option<(i64, i64)>) -> PyErr {
    let error = FetchError::new_err(message.to_owned());
    let attach = || -> PyResult<()> {
        let value = error.value(py);
        let details = PyDict::new(py);
        if let Some((a, b)) = bounds {
            details.set_item("a", a)?;
            details.set_item("b", b)?;
        }
        let exit_code = match code {
            "option" | "market" | "region" | "exists" | "lock" => 2,
            _ => 1,
        };
        value.setattr("code", code)?;
        value.setattr("message", message)?;
        value.setattr("details", details)?;
        value.setattr("exit_code", exit_code)
    };
    attach().err().unwrap_or(error)
}

fn integer(value: &Bound<'_, PyAny>, field: &str) -> PyResult<i64> {
    if value.is_exact_instance_of::<PyInt>() {
        if let Ok(n) = value.extract() {
            return Ok(n);
        }
    }
    Err(failure(value.py(), "option", &format!("{field} must be a signed 64-bit integer"), None))
}

#[pyfunction]
fn decode<'py>(
    body: &Bound<'py, PyBytes>,
    layout: &Bound<'py, PyDict>,
    a: &Bound<'py, PyAny>,
    b: &Bound<'py, PyAny>,
    step_ms: &Bound<'py, PyAny>,
    date_ms: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyList>> {
    let py = body.py();
    let (a, b) = (integer(a, "a")?, integer(b, "b")?);
    let step = integer(step_ms, "step_ms")?;
    let date = integer(date_ms, "date_ms")?;
    let bounds = Some((a, b));
    if step <= 0 || a >= b || (i128::from(b) - i128::from(a)) % i128::from(step) != 0 {
        return Err(failure(py, "option", "expected a positive whole range of bars", bounds));
    }
    let descriptor: String = py.import("json")?.call_method1("dumps", (layout,))?.extract()?;
    let spec = serde_json::from_str(&descriptor)
        .map_err(|_| failure(py, "format", "invalid reply layout", bounds))?;
    let bytes = body.as_bytes();
    let (rows, _) = py.detach(|| {
        let rows = crate::decode::decode(bytes, &spec)?;
        crate::ordered(rows, a, b, step, a, date)
    }).map_err(|message| {
        let code = if message.starts_with("conflicting candles") { "conflict" } else { "format" };
        failure(py, code, &message, bounds)
    })?;
    let result = PyList::empty(py);
    for row in rows {
        let values = PyList::empty(py);
        values.append(row.ms)?;
        for text in row.fields {
            values.append(text)?;
        }
        result.append(values)?;
    }
    Ok(result)
}

fn catalogue<'py>(
    house: &Bound<'py, PyAny>,
    queue: &mut net::Queue,
    query: &str,
    wanted: Option<&str>,
) -> PyResult<Bound<'py, PyList>> {
    let py = house.py();
    let mut region = None;
    let mut seen = HashSet::new();
    let mut rows = Vec::new();
    let mut charts = HashMap::<String, usize>::new();
    for first in house.call_method0("markets")?.try_iter()? {
        let mut question = first?;
        if question.is_none() {
            return Err(failure(py, "format", "Missing market question", None));
        }
        while !question.is_none() {
            let url: String = question.get_item("url")?.extract()?;
            if seen.len() >= 10000 || !seen.insert(url) {
                return Err(failure(py, "format", "Repeated or unbounded market pagination", None));
            }
            let reply = match queue.ask(house, &question) {
                Err(e) if e.is_instance_of::<FetchError>(py) && e.value(py).getattr("code")?.eq("region")? => {
                    region.get_or_insert(e);
                    break;
                }
                other => other?,
            };
            let bytes = PyBytes::new(py, &reply.body);
            let page = house.call_method1("read_markets", (&question, &reply.headers, &bytes))?;
            let (items, next) = if page.is_instance_of::<PyList>() {
                let next = if house.hasattr("next_markets")? {
                    house.call_method1("next_markets", (&question, &reply.headers, bytes))?
                } else {
                    py.None().into_bound(py)
                };
                (page, next)
            } else {
                if house.hasattr("next_markets")? {
                    return Err(failure(py, "format", "Two market pagination sources", None));
                }
                (page.get_item("items")?, page.get_item("next")?)
            };
            for row in items.try_iter()? {
                if rows.len() >= 100_000 {
                    return Err(failure(py, "format", "Too many market listings", None));
                }
                let row = row?;
                let tv: String = row.get_item("tv")?.extract()?;
                let id: String = row.get_item("id")?.extract()?;
                if tv.trim().is_empty() || id.trim().is_empty() {
                    return Err(failure(py, "format", "Missing market name", None));
                }
                let faulty = row.contains("fault")?;
                if faulty && row.get_item("fault")?.extract::<String>()?.trim().is_empty() {
                    return Err(failure(py, "format", "Missing market fault explanation", None));
                }
                *charts.entry(tv.to_ascii_uppercase()).or_default() += 1;
                rows.push((row, tv, id, faulty));
            }
            question = next;
        }
    }
    if seen.is_empty() {
        return Err(failure(py, "format", "Missing market questions", None));
    }
    // A later page can invalidate an earlier chart, even when a native ID
    // query would only find one of them. Spot and perpetual may share an ID.
    let result = PyList::empty(py);
    let query = query.to_ascii_uppercase();
    let mut usable = false;
    for (row, tv, id, faulty) in rows {
        let chart = tv.to_ascii_uppercase();
        let duplicate = charts[&chart] > 1;
        usable |= !duplicate && !faulty;
        if !chart.contains(&query) && !id.to_ascii_uppercase().contains(&query) {
            continue;
        }
        if duplicate {
            let fault = PyDict::new(py);
            fault.set_item("fault", format!("Duplicate market: {tv}."))?;
            fault.set_item("tv", tv)?;
            fault.set_item("id", id)?;
            result.append(fault)?;
        } else {
            result.append(row)?;
        }
    }
    if let Some(error) = region {
        // An unseen chart may share a native ID with a different instrument.
        if result.is_empty() || wanted.is_some_and(|s| !charts.contains_key(&s.to_ascii_uppercase())) {
            return Err(error);
        }
        if wanted.is_none() {
            result.get_item(result.len()-1)?.set_item("region", error.value(py).getattr("message")?)?;
        }
    }
    if !usable {
        return Err(failure(py, "format", "No usable market listings", None));
    }
    Ok(result)
}

#[pyfunction]
fn markets<'py>(house: &Bound<'py, PyAny>, query: &str) -> PyResult<Bound<'py, PyList>> {
    let py = house.py();
    let run = || -> PyResult<_> {
        let mut queue = net::Queue::new(&house.call_method0("describe")?)?;
        // A named fault explains why a known instrument cannot be fetched.
        catalogue(house, &mut queue, query, None)
    };
    run().map_err(|e| {
        if e.is_instance_of::<FetchError>(py) || !e.is_instance_of::<PyException>(py) {
            return e;
        }
        failure(py, "format", &e.to_string(), None)
    })
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("FetchError", module.py().get_type::<FetchError>())?;
    module.add_function(wrap_pyfunction!(download::fetch, module)?)?;
    module.add_function(wrap_pyfunction!(markets, module)?)?;
    module.add_function(wrap_pyfunction!(decode, module)?)
}

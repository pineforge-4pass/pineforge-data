use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};
use serde_json::{Map, Number, Value};

// Only walk built-in containers. A user-defined mapping, iterator or number must
// reach Python intact; even asking it for its contents can consume it.
fn value(item: &Bound<'_, PyAny>, depth: u8, budget: &mut usize) -> Option<Value> {
    let depth = depth.checked_sub(1)?;
    *budget = budget.checked_sub(64)?;
    if item.is_none() {
        Some(Value::Null)
    } else if let Ok(text) = item.cast_exact::<PyString>() {
        string(text, budget).map(Value::String)
    } else if item.is_exact_instance_of::<PyBool>() {
        Some(Value::Bool(item.extract().ok()?))
    } else if item.is_exact_instance_of::<PyInt>() {
        Some(Value::from(item.extract::<i64>().ok()?))
    } else if item.is_exact_instance_of::<PyFloat>() {
        Number::from_f64(item.extract().ok()?).map(Value::Number)
    } else if let Ok(fields) = item.cast_exact::<PyDict>() {
        let mut object = Map::new();
        for (key, field) in fields.iter() {
            let name = string(key.cast_exact::<PyString>().ok()?, budget)?;
            object.insert(name, value(&field, depth, budget)?);
        }
        Some(Value::Object(object))
    } else if item.is_exact_instance_of::<PyList>() || item.is_exact_instance_of::<PyTuple>() {
        let mut values = Vec::new();
        for field in item.try_iter().ok()? {
            values.push(value(&field.ok()?, depth, budget)?);
        }
        Some(Value::Array(values))
    } else {
        None
    }
}

fn string(item: &Bound<'_, PyString>, budget: &mut usize) -> Option<String> {
    // Bound the UTF-8 conversion too, before asking Python for a cached encoding.
    if item.len().ok()? > *budget {
        return None;
    }
    let text = item.to_str().ok()?;
    *budget = budget.checked_sub(text.len())?;
    Some(text.to_owned())
}

pub(crate) fn request(kwargs: &Bound<'_, PyDict>) -> Option<Value> {
    // Reserve the two enclosing objects and "options" inside Check's limits.
    let mut budget = 1024 * 1024 - 2 * 64 - "options".len();
    let mut request = Map::new();
    let mut options = Map::new();
    for (key, item) in kwargs.iter() {
        let name = string(key.cast_exact::<PyString>().ok()?, &mut budget)?;
        if item.is_none() {
            continue;
        }
        let mut field = value(&item, 14, &mut budget)?;
        if name == "told" && field.is_object() {
            // Python tests the truth of a supplied date order, including 0
            // and empty strings. None still means no answer was given.
            for key in ["day_first", "dayFirst"] {
                if let Some(answer) = field.get_mut(key).filter(|v| !v.is_null()) {
                    *answer = Value::Bool(item.get_item(key).ok()?.is_truthy().ok()?);
                }
            }
        }
        match name.as_str() {
            "facts" if field.is_object() => request.insert(name, field),
            "asked" | "told" if field.is_object() => options.insert(name, field),
            "bar" | "prices" | "gaps" if field.is_string() => options.insert(name, field),
            _ => return None,
        };
    }
    request.insert("options".into(), Value::Object(options));
    Some(Value::Object(request))
}

/// Reuse the host's option constructors before taking even the first piece.
/// In particular, unpacking a malformed correction must raise the original
/// Python exception, not turn the market into an absent calendar.
pub(crate) fn validate(reader: &Bound<'_, PyModule>, kwargs: &Bound<'_, PyDict>) -> PyResult<()> {
    if let Some(facts) = kwargs.get_item("facts")?.filter(|v| !v.is_none()) {
        if let Some(changes) = facts.cast::<PyDict>()?.get_item("session_corrections")? {
            if changes.is_truthy()? {
                let hours = reader
                    .py()
                    .import("pineforge_data.price_check.hours")?
                    .call_method1("hours_of", (&facts,))?;
                if !hours.is_none() {
                    reader.getattr("Openings")?.call1((hours, changes))?;
                }
            }
        }
    }
    if let Some(told) = kwargs.get_item("told")?.filter(|v| !v.is_none()) {
        let told = told.cast::<PyDict>()?;
        if let Some(market) = told
            .get_item("market")?
            .filter(|v| v.is_instance_of::<PyDict>())
        {
            reader.getattr("Openings")?.call1((market,))?;
        }
        if let Some(clock) = told.get_item("clock")?.filter(|v| !v.is_none()) {
            reader.getattr("FileClock")?.call1((clock.str()?,))?;
        }
        if let Some(size) = told.get_item("closing")? {
            reader
                .getattr("times")?
                .call_method1("closing_length", (size.str()?,))?;
        }
    }
    Ok(())
}

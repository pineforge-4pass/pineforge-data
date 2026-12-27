//! Price checking for the shared `pineforge_data._core` module.
use pineforge_price_core::Check;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict, PySlice, PyString};
use serde_json::Value;
use std::sync::Arc;
use zones::Zones;

mod observer;
mod report;
mod request;
mod zones;

const CHUNK: usize = 64 * 1024;

fn push(
    py: Python<'_>,
    check: &mut Check,
    piece: &Bound<'_, PyAny>,
    zones: &Zones,
) -> PyResult<()> {
    if let Ok(bytes) = piece.cast::<PyBytes>() {
        // A live reference to immutable bytes pins the buffer while detached.
        for block in bytes.as_bytes().chunks(CHUNK) {
            let result = py.detach(|| check.push(block));
            zones.result(py, result)?;
            py.check_signals()?;
            if check.stopped() {
                break;
            }
        }
    } else if let Ok(text) = piece.cast::<PyString>() {
        // Converting a whole Unicode file can cache a second copy of the file
        // inside CPython. Slice first, allowing for four UTF-8 bytes per scalar.
        let length = text.len()?;
        for start in (0..length).step_by(CHUNK / 4) {
            let end = (start + CHUNK / 4).min(length);
            let part = text.get_item(PySlice::new(py, start as isize, end as isize, 1))?;
            // Python str can contain unpaired UTF-16 surrogates. They have
            // no numeric or delimiter meaning. Keep a single non-ASCII unit
            // for each, as opposed to turning a bad cell into a codec error.
            let block = part.cast::<PyString>()?.to_string_lossy();
            let result = py.detach(|| check.push_text(&block));
            zones.result(py, result)?;
            py.check_signals()?;
            if check.stopped() {
                break;
            }
        }
    } else {
        return Err(PyTypeError::new_err(
            "A price file must contain text or bytes",
        ));
    }
    Ok(())
}

fn start(
    py: Python<'_>,
    request: &Value,
    reader: &Bound<'_, PyModule>,
    kwargs: &Bound<'_, PyDict>,
) -> PyResult<(Check, Arc<Zones>)> {
    let mut check = py
        .detach(|| Check::new(request))
        .map_err(PyValueError::new_err)?;
    request::validate(reader, kwargs)?;
    check.limit_evidence(
        reader.getattr("_MAX_WAITING")?.extract()?,
        reader.getattr("_MAX_KEPT")?.extract()?,
    );
    let zones = Arc::new(Zones::new(py)?);
    Ok((check.with_clock_source(zones.clone()), zones))
}

fn consume(
    py: Python<'_>,
    check: &mut Check,
    file: &Bound<'_, PyAny>,
    zones: &Zones,
) -> PyResult<()> {
    if file.is_instance_of::<PyBytes>() || file.is_instance_of::<PyString>() {
        return push(py, check, file, zones);
    }
    for piece in file.try_iter()? {
        push(py, check, &piece?, zones)?;
        if check.stopped() {
            break;
        }
    }
    Ok(())
}

/// Check a price file, stopping at any question that requires an answer.
#[pyfunction(signature = (file, *, facts=None, told=None, bar=None, gaps=None, prices=None, asked=None))]
#[allow(clippy::too_many_arguments)]
fn check_file<'py>(
    py: Python<'py>,
    file: &Bound<'py, PyAny>,
    facts: Option<&Bound<'py, PyAny>>,
    told: Option<&Bound<'py, PyAny>>,
    bar: Option<&Bound<'py, PyAny>>,
    gaps: Option<&Bound<'py, PyAny>>,
    prices: Option<&Bound<'py, PyAny>>,
    asked: Option<&Bound<'py, PyAny>>,
) -> PyResult<Bound<'py, PyAny>> {
    let kwargs = PyDict::new(py);
    for (key, value) in [
        ("facts", facts),
        ("told", told),
        ("bar", bar),
        ("gaps", gaps),
        ("prices", prices),
        ("asked", asked),
    ] {
        kwargs.set_item(key, value)?;
    }
    // Some Mapping / Sequence implementations and numbers have no JSON
    // equivalent. Decide before acquiring even the first iterator.
    let Some(request) = request::request(&kwargs) else {
        return py
            .import("pineforge_data.price_check.files")?
            .getattr("_check_file")?
            .call((file,), Some(&kwargs));
    };
    let reader = py.import("pineforge_data.price_check.reader")?;
    let (mut check, zones) = start(py, &request, &reader, &kwargs)?;
    consume(py, &mut check, file, &zones)?;
    let result = zones.result(py, py.detach(move || check.finish()))?;
    report::python(py, "", &result)
}

/// Call once from the host's `_core` module initializer.
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(check_file, m)?)?;
    m.add_function(wrap_pyfunction!(observer::read_into, m)?)
}

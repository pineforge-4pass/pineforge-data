use crate::{consume, report, request, start};
use pineforge_price_core::ReadEvent;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt};
use pyo3::IntoPyObjectExt;
use std::sync::{Arc, OnceLock};

struct Observer {
    check: Py<PyAny>,
    above: i64,
    hear: Option<Py<PyAny>>,
}

impl Observer {
    fn deliver(&self, py: Python<'_>, event: ReadEvent) -> PyResult<()> {
        let check = self.check.bind(py);
        let offset = |line: u64| i128::from(self.above) + i128::from(line);
        let (line, time, prices, volume, dated) = match event {
            ReadEvent::Fault(fault) => {
                let item = report::python(py, "event", &fault)?;
                if let Some(line) = fault["line"].as_u64() {
                    item.set_item("line", offset(line))?;
                }
                check.call_method1("fault", (item,))?;
                return Ok(());
            }
            ReadEvent::Row {
                line,
                time,
                prices,
                volume,
                dated,
            } => (
                line,
                time.into_bound_py_any(py)?,
                prices,
                volume,
                Some(dated),
            ),
            ReadEvent::Read {
                line,
                time,
                prices,
                volume,
            } => {
                // _raw_time returns int(float(text) * scale), even outside i64.
                let time = py.get_type::<PyInt>().call1((time,))?;
                (line, time, prices, volume, None)
            }
        };

        let bar = PyDict::new(py);
        bar.set_item("line", offset(line))?;
        bar.set_item("time", time)?;
        for (name, price) in ["open", "high", "low", "close"].into_iter().zip(prices) {
            bar.set_item(name, price)?;
        }
        bar.set_item("volume", volume)?;
        if let Some(dated) = dated {
            check.call_method1("row", (&bar,))?;
            if let Some(hear) = &self.hear {
                let hear = hear.bind(py);
                if hear.is_truthy()? {
                    hear.call1((bar, dated))?;
                }
            }
        } else {
            check.call_method1("read", (bar,))?;
        }
        Ok(())
    }
}

/// Pass each row and fault to an observer, returning file-local reading details.
#[pyfunction(
    signature = (check, file, **kwargs),
    text_signature = "(check, file, *, facts=None, told=None, bar=None, above=0, hear=None)"
)]
pub(crate) fn read_into<'py>(
    py: Python<'py>,
    check: &Bound<'py, PyAny>,
    file: &Bound<'py, PyAny>,
    kwargs: Option<&Bound<'py, PyDict>>,
) -> PyResult<Bound<'py, PyAny>> {
    let reader = py.import("pineforge_data.price_check.reader")?;
    let delegate = || reader.getattr("_read_into")?.call((check, file), kwargs);
    let options = PyDict::new(py);
    let mut above = 0;
    let mut hear = None;
    if let Some(kwargs) = kwargs {
        for (key, value) in kwargs.iter() {
            match key.extract::<&str>()? {
                "facts" | "told" | "bar" => options.set_item(&key, value)?,
                "above" => {
                    let Ok(offset) = value.cast_exact::<PyInt>() else {
                        return delegate();
                    };
                    let Ok(offset) = offset.extract::<i64>() else {
                        return delegate();
                    };
                    above = offset;
                }
                "hear" => hear = (!value.is_none()).then(|| value.unbind()),
                _ => return delegate(),
            }
        }
    }
    if options.get_item("bar")?.is_none_or(|v| v.is_none()) {
        let price_check = py
            .import("pineforge_data.price_check.check")?
            .getattr("PriceCheck")?;
        if check.is_instance(&price_check)? {
            let size = check.getattr("_size")?;
            if !size.is_none() {
                options.set_item("bar", size.getattr("name")?)?;
            }
        }
    }
    let Some(request) = request::request(&options) else {
        return delegate();
    };
    let (mut core, zones) = start(py, &request, &reader, &options)?;
    let observer = Observer {
        check: check.clone().unbind(),
        above,
        hear,
    };
    // The Rust listener returns a String error, but the Python caller must
    // receive its original exception object and traceback, including on EOF.
    let failure = Arc::new(OnceLock::new());
    let thrown = Arc::clone(&failure);
    let clocks = Arc::clone(&zones);
    core.observe(Box::new(move |event| {
        if thrown.get().is_none() {
            match Python::attach(|py| {
                if let Some(error) = clocks.failure(py) {
                    return Err(error);
                }
                observer.deliver(py, event)
            }) {
                Ok(()) => return Ok(()),
                Err(error) => {
                    let _ = thrown.set(error);
                }
            }
        }
        Err("price observer failed".into())
    }));
    let result = consume(py, &mut core, file, &zones)
        .and_then(|()| zones.result(py, py.detach(move || core.finish_reading())));
    if let Some(error) = failure.get() {
        return Err(error.clone_ref(py));
    }
    let fields = report::python(py, "reading", &result?)?;
    reader
        .getattr("Reading")?
        .call((), Some(fields.cast::<PyDict>()?))
}

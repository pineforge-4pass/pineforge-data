//! One stable-ABI entry point. Only the requested registrations are linked.
use pyo3::prelude::*;

#[pymodule]
fn _core(_module: &Bound<'_, PyModule>) -> PyResult<()> {
    #[cfg(feature = "fetch")]
    pineforge_fetch_core::register(_module)?;
    Ok(())
}

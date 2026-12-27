//! A stand-in for the compiled part: it proves that a library reaches every system and answers.

use pyo3::prelude::*;

#[pymodule]
mod _core {
    use pyo3::exceptions::{PyOverflowError, PyValueError};
    use pyo3::prelude::*;

    #[pyfunction]
    fn add(left: i64, right: i64) -> PyResult<i64> {
        left.checked_add(right)
            .ok_or_else(|| PyOverflowError::new_err("the sum is too large"))
    }

    #[pyfunction]
    fn refuse(reason: String) -> PyResult<()> {
        Err(PyValueError::new_err(reason))
    }
}

//! Resolve clocks against the Python process's time zone database.
use pineforge_price_core::{ClockSource, HostClock};
use pyo3::exceptions::{PyKeyError, PyOSError, PyValueError};
use pyo3::prelude::*;
use std::sync::{Arc, Mutex, OnceLock, PoisonError};

const WEEK: i64 = 604_800_000;
const SLOTS: usize = 4;

pub(crate) struct Zones {
    file: Py<PyAny>,
    market: Py<PyAny>,
    week: Py<PyAny>,
    failure: Arc<OnceLock<PyErr>>,
}

impl Zones {
    pub(crate) fn result<T>(&self, py: Python<'_>, value: Result<T, String>) -> PyResult<T> {
        if let Some(error) = self.failure(py) {
            return Err(error);
        }
        value.map_err(PyValueError::new_err)
    }

    pub(crate) fn new(py: Python<'_>) -> PyResult<Self> {
        let hours = py.import("pineforge_data.price_check.hours")?;
        let times = py.import("pineforge_data.price_check.times")?;
        Ok(Self {
            file: times.getattr("FileClock")?.unbind(),
            market: hours.getattr("_zone")?.unbind(),
            week: hours.getattr("_week")?.unbind(),
            failure: Arc::new(OnceLock::new()),
        })
    }

    pub(crate) fn failure(&self, py: Python<'_>) -> Option<PyErr> {
        self.failure.get().map(|error| error.clone_ref(py))
    }

    fn clock(&self, py: Python<'_>, name: &str, file: bool) -> PyResult<Option<HostClock>> {
        let resolve = if file { &self.file } else { &self.market };
        let clock = match resolve.bind(py).call1((name,)) {
            Ok(clock) => clock,
            Err(error)
                if error.is_instance_of::<PyValueError>(py)
                    || error.is_instance_of::<PyKeyError>(py)
                    || error.is_instance_of::<PyOSError>(py) =>
            {
                return Ok(None);
            }
            Err(error) => return Err(error),
        };
        let (zone, extra) = if file {
            (
                clock.getattr("zone")?.getattr("_zone")?,
                clock.getattr("extra")?.extract()?,
            )
        } else {
            (clock, 0)
        };
        let weeks = Weeks {
            zone: zone.unbind(),
            lookup: self.week.clone_ref(py),
            cache: Mutex::new([None; SLOTS]),
        };
        let failure = Arc::clone(&self.failure);
        Ok(Some(HostClock::new(extra, move |ms| {
            if failure.get().is_some() {
                return 0;
            }
            weeks.offset(ms).unwrap_or_else(|error| {
                // The host checks this before delivering rows or returning a report.
                let _ = failure.set(error);
                0
            })
        })))
    }
}

impl ClockSource for Zones {
    fn resolve(&self, name: &str, file: bool) -> Option<HostClock> {
        if self.failure.get().is_some() {
            return None;
        }
        Python::attach(|py| self.clock(py, name, file)).unwrap_or_else(|error| {
            let _ = self.failure.set(error);
            None
        })
    }
}

#[derive(Clone, Copy)]
struct Week {
    number: i64,
    turn: i128,
    before: i64,
    after: i64,
}

struct Weeks {
    zone: Py<PyAny>,
    lookup: Py<PyAny>,
    cache: Mutex<[Option<Week>; SLOTS]>,
}

impl Weeks {
    fn offset(&self, ms: i64) -> PyResult<i64> {
        // Local-to-UTC conversion probes both sides of the date. Keep nearby
        // weeks in distinct slots even when the input runs backwards.
        let number = ms.div_euclid(WEEK);
        let slot = number.rem_euclid(SLOTS as i64) as usize;
        let cached = self.cache.lock().unwrap_or_else(PoisonError::into_inner)[slot];
        let week = match cached.filter(|week| week.number == number) {
            Some(week) => week,
            None => {
                // Week boundaries can straddle either end of the i64 range.
                // No cache lock may be held while attaching or calling Python.
                let start = i128::from(number) * i128::from(WEEK);
                let (turn, before, after) = Python::attach(|py| {
                    self.lookup
                        .bind(py)
                        .call1((self.zone.bind(py), start))?
                        .extract::<(i128, i64, i64)>()
                })?;
                let week = Week {
                    number,
                    turn,
                    before,
                    after,
                };
                self.cache.lock().unwrap_or_else(PoisonError::into_inner)[slot] = Some(week);
                week
            }
        };
        Ok(if i128::from(ms) < week.turn {
            week.before
        } else {
            week.after
        })
    }
}

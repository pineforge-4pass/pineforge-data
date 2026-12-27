use super::failure;
use crate::clock::Clock;
use crate::pace::{cooldown, retry_ms, Pace};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use reqwest::blocking::Client;
use reqwest::{redirect, Url};
use std::collections::BTreeMap;
use std::error::Error;
use std::io::Read;
use std::sync::mpsc::{self, RecvTimeoutError};
use std::time::{Duration, Instant, SystemTime};

pub(super) struct Reply {
    pub status: u16,
    pub headers: BTreeMap<String, String>,
    pub body: Vec<u8>,
}

impl Reply {
    pub fn date(&self) -> Result<Option<i64>, String> {
        self.headers.get("date").map(|text| {
            httpdate::parse_http_date(text).ok()
                .and_then(|t| t.duration_since(SystemTime::UNIX_EPOCH).ok())
                .and_then(|d| i64::try_from(d.as_millis()).ok())
                .ok_or_else(|| "Invalid response Date".into())
        }).transpose()
    }
}

pub(super) struct Queue {
    client: Client,
    pub venue: String,
    pub live_progress: bool,
    hosts: Vec<String>,
    clock: Instant,
    pace: Pace,
    pub requests: u64,
    pub first_clock: Option<Clock>,
}

fn public_url(url: &str, hosts: &[String]) -> Option<Url> {
    let target = Url::parse(url).ok()?;
    let host = target.domain()?;
    (target.scheme() == "https"
        && target.username().is_empty()
        && target.password().is_none()
        && target.port().is_none()
        && target.fragment().is_none()
        && hosts.iter().any(|h| host.eq_ignore_ascii_case(h)))
    .then_some(target)
}

enum Problem {
    Retry(String, Option<u64>, SystemTime),
    Invalid(String),
    Trust,
    TooLarge,
}

const TRUST: &str = "Cannot verify the HTTPS certificate. Install or update ca-certificates and check SSL_CERT_FILE.";

fn transport_error(error: reqwest::Error, host: &str) -> Problem {
    // reqwest deliberately omits the underlying TLS cause from Display.
    let mut cause = error.source();
    while let Some(inner) = cause {
        let text = inner.to_string();
        if text.contains("UnknownIssuer") || text.contains("zero valid certificates") {
            return Problem::Trust;
        }
        cause = inner.source();
    }
    let message = if error.is_timeout() && !error.is_connect() {
        format!("{host} sent nothing for 30 seconds")
    } else if error.is_connect() || error.is_builder() {
        format!("No connection to {host}")
    } else {
        format!("The connection to {host} broke off")
    };
    Problem::Retry(message, None, SystemTime::now())
}

fn retry_after(headers: &BTreeMap<String, String>) -> Result<(Option<u64>, SystemTime), Problem> {
    let now = headers.get("date").and_then(|date| httpdate::parse_http_date(date).ok())
        .unwrap_or_else(SystemTime::now);
    let wait = headers.get("retry-after").map(|value| {
        delay(value, now).ok_or_else(|| Problem::Invalid("Invalid Retry-After".into()))
    }).transpose()?;
    Ok((wait, now))
}

fn get(client: &Client, target: Url, cancel: &mpsc::Receiver<()>) -> Result<Reply, Problem> {
    const LIMIT: usize = 64 * 1024 * 1024;
    let host = target.host_str().unwrap_or_default().to_owned();
    let mut response = client.get(target).send().map_err(|e| transport_error(e, &host))?;
    let status = response.status().as_u16();
    let mut headers = BTreeMap::new();
    for (name, value) in response.headers() {
        if let Ok(text) = value.to_str() {
            let prior = headers.insert(name.to_string(), text.to_owned());
            if prior.is_some() && matches!(name.as_str(), "date" | "retry-after") {
                return Err(Problem::Invalid(format!("ambiguous {name} header")));
            }
        } else if matches!(name.as_str(), "date" | "retry-after") {
            return Err(Problem::Invalid(format!("invalid {name} header")));
        }
    }
    if response.content_length().is_some_and(|n| n > LIMIT as u64) {
        return Err(Problem::TooLarge);
    }
    let mut body = Vec::new();
    let mut buf = [0; 32 * 1024];
    loop {
        if cancel.try_recv() != Err(mpsc::TryRecvError::Empty) {
            return Err(Problem::Invalid("Download interrupted".into()));
        }
        // The blocking client applies its timeout to each Read. A slow but
        // moving response therefore has no fixed deadline for the whole body.
        match response.read(&mut buf) {
            Ok(0) => break,
            Ok(n) if body.len() + n > LIMIT => return Err(Problem::TooLarge),
            Ok(n) => body.extend_from_slice(&buf[..n]),
            Err(e) => {
                // A malformed hint must not hide the failed read. A usable
                // deadline still applies even when the body was cut short.
                let (wait, now) = retry_after(&headers).unwrap_or_else(|_| (None, SystemTime::now()));
                let timeout = e.kind() == std::io::ErrorKind::TimedOut
                    || e.get_ref().and_then(|cause| cause.downcast_ref::<reqwest::Error>())
                        .is_some_and(reqwest::Error::is_timeout);
                let message = if timeout {
                    format!("{host} sent nothing for 30 seconds")
                } else {
                    format!("The connection to {host} broke off")
                };
                return Err(Problem::Retry(message, wait, now));
            }
        }
    }
    Ok(Reply { status, headers, body })
}

// Only the caller touches Python, the writer or the retry queue. Dropping
// `alive` cancels a read at its next chunk; an idle socket has a finite timeout.
fn interruptible(py: Python<'_>, client: Client, url: Url) -> PyResult<Result<Reply, Problem>> {
    let (alive, cancel) = mpsc::channel();
    let (sender, mut receiver) = mpsc::sync_channel(1);
    std::thread::Builder::new().spawn(move || {
        let _ = sender.send(get(&client, url, &cancel));
    }).map_err(|e| failure(py, "io", &e.to_string(), None))?;
    loop {
        let rx = &mut receiver;
        let result = py.detach(move || rx.recv_timeout(Duration::from_millis(75)));
        py.check_signals()?;
        match result {
            Ok(reply) => {
                drop(alive);
                return Ok(reply);
            }
            Err(RecvTimeoutError::Timeout) => {}
            Err(RecvTimeoutError::Disconnected) => {
                return Err(failure(py, "io", "The download worker stopped", None));
            }
        }
    }
}

fn delay(value: &str, now: SystemTime) -> Option<u64> {
    let value = value.trim();
    if value.bytes().all(|b| b.is_ascii_digit()) {
        return value.parse::<u64>().ok()?.checked_mul(1000);
    }
    let at = httpdate::parse_http_date(value).ok()?;
    u64::try_from(at.duration_since(now).unwrap_or_default().as_millis()).ok()
}

impl Queue {
    pub fn new(facts: &Bound<'_, PyAny>) -> PyResult<Self> {
        let py = facts.py();
        let hosts = facts.get_item("hosts")?.extract::<Vec<String>>()?;
        let pace = Pace::new(facts.get_item("per_minute")?.extract()?)
            .map_err(|why| failure(py, "format", &why, None))?;
        if hosts.is_empty() || facts.get_item("concurrency")?.extract::<u32>()? == 0 {
            return Err(failure(py, "format", "Missing hosts or concurrency", None));
        }
        let venue = facts.get_item("title").and_then(|v| v.extract::<String>())
            .or_else(|_| facts.get_item("name").and_then(|v| v.extract::<String>()))
            .unwrap_or_else(|_| "The exchange".to_string());
        let client = py.detach(|| Client::builder()
            .https_only(true)
            .redirect(redirect::Policy::none())
            .retry(reqwest::retry::never())
            .user_agent("PineForge-data")
            .connect_timeout(Duration::from_secs(10))
            .timeout(Duration::from_secs(30))
            .build()).map_err(|e| match transport_error(e, "the exchange") {
                Problem::Trust => failure(py, "io", TRUST, None),
                _ => failure(py, "io", "Could not start the HTTPS client", None),
            })?;
        Ok(Self { client, venue, hosts, clock: Instant::now(), pace, requests: 0,
                  first_clock: None, live_progress: false })
    }

    fn now(&self) -> u64 {
        self.clock.elapsed().as_millis() as u64
    }

    pub fn notice(&mut self, py: Python<'_>, notice: String) -> PyResult<()> {
        let stderr = py.import("sys")?.getattr("stderr")?;
        if !stderr.is_none() {
            if std::mem::take(&mut self.live_progress) {
                stderr.call_method1("write", ("\n",))?;
            }
            stderr.call_method1("write", (notice,))?;
            stderr.call_method0("flush")?;
        }
        Ok(())
    }

    pub fn ask(
        &mut self,
        house: &Bound<'_, PyAny>,
        question: &Bound<'_, PyAny>,
    ) -> PyResult<Reply> {
        let py = house.py();
        let url: String = question.get_item("url")?.extract()?;
        let target = public_url(&url, &self.hosts)
            .ok_or_else(|| failure(py, "format", "URL outside the public HTTPS hosts", None))?;
        let bound = |key| question.get_item(key).ok()?.extract::<i64>().ok();
        let range = bound("a").zip(bound("b"));
        let retry_error = |msg: String| failure(py, "retry", &msg, range);
        let mut attempt = 0;
        let mut throttles = 0;
        loop {
            let slot = self.pace.reserve(self.now()).map_err(retry_error)?;
            while let Some(left) = slot.checked_sub(self.now()).filter(|&n| n > 0) {
                py.detach(|| std::thread::sleep(Duration::from_millis(left.min(100))));
                py.check_signals()?;
            }
            py.check_signals()?;
            self.requests += 1;
            let reply = interruptible(py, self.client.clone(), target.clone())?;
            self.pace.completed(self.now()).map_err(retry_error)?;
            let (why, instructed, reference, restart) = match reply {
                Err(Problem::Retry(message, wait, reference)) => {
                    throttles = 0;
                    (message, wait, reference, None)
                }
                Err(Problem::Invalid(message)) => return Err(failure(py, "format", &message, range)),
                Err(Problem::Trust) => return Err(failure(py, "io", TRUST, range)),
                Err(Problem::TooLarge) => return Err(failure(py, "format", &format!(
                    "{} sent more than 64 MiB for one question", self.venue
                ), range)),
                Ok(reply) => {
                    let received = SystemTime::now();
                    let decision = house.call_method1("classify", (
                        question, reply.status, &reply.headers, PyBytes::new(py, &reply.body),
                    ))?;
                    let kind: String = decision.get_item("kind")?.extract()?;
                    if kind == "ok" {
                        if reply.status == 200 {
                            if self.first_clock.is_none() {
                                let local = received.duration_since(SystemTime::UNIX_EPOCH).ok()
                                    .and_then(|d| i64::try_from(d.as_millis()).ok())
                                    .ok_or_else(|| failure(py, "option", "Invalid clock", None))?;
                                // This first (catalogue) clock is optional.
                                // Price pages still validate their own Date.
                                let date = reply.date().ok().flatten();
                                self.first_clock = Some(Clock::new(local, date));
                            }
                            return Ok(reply);
                        }
                        return Err(failure(py, "format", "Unexpected HTTP status for data", range));
                    }
                    let why: String = decision.get_item("message")?.extract()?;
                    if !matches!(kind.as_str(), "wait" | "retry") {
                        return Err(failure(py, &kind, &why, range));
                    }
                    let (server, reference) = retry_after(&reply.headers)
                        .map_err(|_| retry_error("Invalid Retry-After".into()))?;
                    let duration = |key: &str| -> PyResult<Option<u64>> {
                        if !decision.contains(key)? {
                            return Ok(None);
                        }
                        decision.get_item(key)?.extract::<u64>().ok()
                            .and_then(|s| s.checked_mul(1000)).map(Some)
                            .ok_or_else(|| retry_error("Invalid retry duration".into()))
                    };
                    let adapter = duration("seconds")?;
                    let wait = if kind == "wait" {
                        let value = cooldown(server, adapter, throttles);
                        throttles += 1;
                        value
                    } else {
                        throttles = 0;
                        server.max(adapter)
                    };
                    (why, wait, reference, duration("restart_seconds")?)
                }
            };
            // A minimum for starting the command again applies only when
            // handing control back, never to the retries inside this run.
            let suspending = attempt >= 3 || instructed.is_some_and(|ms| ms > 300_000);
            let why = why.trim_end().trim_end_matches(['.', ':', ';']);
            if let Some(ms) = instructed.max(restart).filter(|ms| suspending && *ms > 0) {
                // Keep the wait and its UTC deadline on the same clock, even
                // when the server sent only headers and an incomplete body.
                let deadline = reference.checked_add(Duration::from_millis(ms))
                    .and_then(|at| at.duration_since(SystemTime::UNIX_EPOCH).ok())
                    .map(|d| d.as_secs() + u64::from(d.subsec_nanos() != 0))
                    .filter(|&s| s < 253_402_300_800)
                    .ok_or_else(|| retry_error("Retry time is outside the calendar".into()))?;
                let at = SystemTime::UNIX_EPOCH + Duration::from_secs(deadline);
                let utc = httpdate::fmt_http_date(at).replace("GMT", "UTC");
                let wait = if why.ends_with(" to wait") { "" } else { ": wait" };
                let error = retry_error(format!("{why}{wait} until {utc}."));
                error.value(py).getattr("details")?.set_item("retry_at_ms", deadline * 1000)?;
                return Err(error);
            }
            // Longer waits already returned their UTC deadline above.
            let wait = retry_ms(attempt, instructed)
                .map_err(|_| retry_error(format!("{why}, on three more tries as well.")))?;
            if instructed.is_some() {
                let seconds = wait.div_ceil(1000);
                let unit = if seconds == 1 { "second" } else { "seconds" };
                let notice = format!("{} asked us to wait. Retrying in {seconds} {unit}.\n",
                                     self.venue);
                self.notice(py, notice)?;
            }
            self.pace.defer(self.now(), wait).map_err(retry_error)?;
            attempt += 1;
        }
    }
}

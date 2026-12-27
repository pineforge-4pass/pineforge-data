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
    received: Instant,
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

    pub(super) fn received(&self) -> Instant {
        self.received
    }

    // Age measures time in cache at receipt, not time since Date.
    pub(super) fn capture_ms(&self, receipt_ms: i64) -> Option<i64> {
        if self.status != 200 {
            return None;
        }
        let hit = match self.headers.get("cf-cache-status") {
            Some(status) => cached(status)?,
            None => false,
        } || self.headers.get("x-cache").is_some_and(|v| cache_hit(v));
        let age = match self.headers.get("age") {
            Some(text) => age_ms(text)?,
            None if hit => return None,
            None => 0,
        };
        let bound = receipt_ms.checked_sub(age)?;
        Some(self.date().ok()?.map_or(bound, |date| date.min(bound)))
    }

    pub(super) fn page_capture(&self, receipt: i64, end: i64) -> Option<i64> {
        // Only recent pages need a known cache age; an explicit earlier Date or Age still wins.
        const WEEK_MS: i64 = 7 * 86_400_000;
        if receipt.saturating_sub(end) < WEEK_MS || self.status != 200 {
            return self.capture_ms(receipt);
        }
        let age = self.headers.get("age").and_then(|v| age_ms(v)).unwrap_or(0);
        let bound = receipt.checked_sub(age)?;
        Some(self.date().ok()?.map_or(bound, |date| date.min(bound)))
    }
}

fn age_ms(text: &str) -> Option<i64> {
    if !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse::<i64>().ok()?.checked_mul(1000)
}

fn cached(text: &str) -> Option<bool> {
    match text.to_ascii_uppercase().as_str() {
        "MISS" | "BYPASS" | "DYNAMIC" | "EXPIRED" | "NONE" | "UNKNOWN" => Some(false),
        "HIT" | "STALE" | "UPDATING" | "REVALIDATED" => Some(true),
        _ => None,
    }
}

// X-Cache can name several hops or include a server name after the verdict.
fn cache_hit(text: &str) -> bool {
    text.split(|c: char| !c.is_ascii_alphanumeric())
        .any(|word| word.eq_ignore_ascii_case("hit") || word.eq_ignore_ascii_case("stale"))
}

// A malformed value wins in either order. Defer refusal to capture_ms:
// classifiers still need the response body and Retry-After on a throttle.
fn keep_prior<T: Ord>(prior: Option<T>, next: Option<T>) -> bool {
    match (prior, next) {
        (Some(a), Some(b)) => a >= b,
        (None, _) => true,
        (_, None) => false,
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
    Unanswered(String),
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
    Problem::Unanswered(message)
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
    let received = Instant::now();
    let status = response.status().as_u16();
    let mut headers = BTreeMap::<String, String>::new();
    for (name, value) in response.headers() {
        let name = name.as_str();
        let text = match value.to_str() {
            Ok(text) => text,
            Err(_) if matches!(name, "date" | "retry-after") => {
                return Err(Problem::Invalid(format!("invalid {name} header")));
            }
            Err(_) if matches!(name, "age" | "cf-cache-status") => "",
            Err(_) => continue,
        };
        if let Some(old) = headers.get(name) {
            let keep = match name {
                "retry-after" => return Err(Problem::Invalid("ambiguous retry-after header".into())),
                "date" => {
                    let date = |s: &str| httpdate::parse_http_date(s)
                        .map_err(|_| Problem::Invalid("Invalid response Date".into()));
                    date(old)? <= date(text)?
                }
                "age" => keep_prior(age_ms(old), age_ms(text)),
                "cf-cache-status" => keep_prior(cached(old), cached(text)),
                "x-cache" => cache_hit(old),
                _ => false,
            };
            if keep {
                continue;
            }
        }
        headers.insert(name.to_owned(), text.to_owned());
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
    Ok(Reply { status, headers, body, received })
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
        let mut unanswered_since: Option<Instant> = None;
        let mut notified = false;
        loop {
            let slot = self.pace.reserve(self.now()).map_err(retry_error)?;
            while let Some(left) = slot.checked_sub(self.now()).filter(|&n| n > 0) {
                py.detach(|| std::thread::sleep(Duration::from_millis(left.min(100))));
                py.check_signals()?;
            }
            py.check_signals()?;
            // Only announce a real retry. Count its backoff, but never a wait
            // before the first unanswered request or a slow response body.
            if !notified && unanswered_since.is_some_and(|t| t.elapsed() >= Duration::from_secs(10)) {
                let host = target.host_str().unwrap_or_default();
                self.notice(py, format!("No answer from {host} yet. Trying again.\n"))?;
                notified = true;
            }
            let started = Instant::now();
            self.requests += 1;
            let reply = interruptible(py, self.client.clone(), target.clone())?;
            self.pace.completed(self.now()).map_err(retry_error)?;
            let (why, instructed, reference, restart) = match reply {
                Err(Problem::Unanswered(message)) => {
                    unanswered_since.get_or_insert(started);
                    throttles = 0;
                    (message, None, SystemTime::now(), None)
                }
                Err(Problem::Retry(message, wait, reference)) => {
                    unanswered_since = None;
                    throttles = 0;
                    (message, wait, reference, None)
                }
                Err(Problem::Invalid(message)) => return Err(failure(py, "format", &message, range)),
                Err(Problem::Trust) => return Err(failure(py, "io", TRUST, range)),
                Err(Problem::TooLarge) => return Err(failure(py, "format", &format!(
                    "{} sent more than 64 MiB for one question", self.venue
                ), range)),
                Ok(reply) => {
                    unanswered_since = None;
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

#[cfg(test)]
mod capture_tests {
    use super::*;
    use std::io::Write;

    const END: i64 = 946_684_800_000; // 2000-01-01 00:00:00 UTC
    const DATE: &[u8] = b"Date: Sat, 01 Jan 2000 00:00:40 GMT\r\n";

    fn wire(status: u16, fields: &[u8]) -> Result<Reply, Problem> {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let url = Url::parse(&format!("http://{}/", listener.local_addr().unwrap())).unwrap();
        let head = format!("HTTP/1.1 {status} Response\r\n");
        let response = [head.as_bytes(), fields, b"Content-Length: 2\r\n\r\n[]"].concat();
        let server = std::thread::spawn(move || {
            let (mut socket, _) = listener.accept().unwrap();
            let mut request = [0; 4096];
            assert!(socket.read(&mut request).unwrap() > 0);
            socket.write_all(&response).unwrap();
        });
        let client = Client::builder().no_proxy().build().unwrap();
        let (_alive, cancel) = mpsc::channel();
        let reply = get(&client, url, &cancel);
        server.join().unwrap();
        reply
    }

    fn page(fields: &[u8]) -> Reply {
        let Ok(reply) = wire(200, fields) else { panic!("lost page: {fields:?}") };
        reply
    }

    #[test]
    fn crossed_clocks_bound_capture_at_receipt() {
        let reply = page(&[DATE, b"Age: 40\r\n"].concat());
        assert_eq!(reply.capture_ms(END + 70_000), Some(END + 30_000));
        assert_eq!(reply.capture_ms(END + 69_999), Some(END + 29_999));
        let earlier = page(b"Date: Sat, 01 Jan 2000 00:00:29 GMT\r\nAge: 0040\r\n");
        assert_eq!(earlier.capture_ms(END + 70_000), Some(END + 29_000));
        assert_eq!(page(b"Age: 40\r\n").capture_ms(END + 70_000), Some(END + 30_000));
        assert_eq!(page(b"").capture_ms(END + 70_000), Some(END + 70_000));
        assert_eq!(page(DATE).capture_ms(END + 39_000), Some(END + 39_000));
        let week_later = END + 604_800_000;
        let hit = page(b"X-Cache: Hit\r\n");
        assert_eq!(hit.page_capture(week_later - 1, END), None);
        assert_eq!(hit.page_capture(week_later, END), Some(week_later));
        assert_eq!(earlier.page_capture(week_later, END), Some(END + 29_000));
        assert_eq!(page(b"Date: unreadable\r\n").page_capture(week_later, END), None);
    }

    #[test]
    fn repeated_wire_fields_keep_the_oldest_reading() {
        for (a, b) in [(40, 50), (50, 40)] {
            for (x, y) in [(40, 0), (0, 40)] {
                let fields = format!(
                    "Date: Sat, 01 Jan 2000 00:00:{a} GMT\r\ndate: Sat, 01 Jan 2000 00:00:{b} GMT\r\n\
                     Age: {x}\r\nage: {y}\r\nCF-Cache-Status: HIT\r\n"
                );
                let reply = page(fields.as_bytes());
                assert_eq!(reply.date(), Ok(Some(END + 40_000)));
                assert_eq!(reply.capture_ms(END + 70_000), Some(END + 30_000));
                assert_eq!(reply.capture_ms(END + 69_999), Some(END + 29_999));
                assert_eq!(reply.capture_ms(END + 99_000), Some(END + 40_000));
            }
        }
    }

    #[test]
    fn cached_pages_need_an_age_even_without_a_date() {
        for status in ["HIT", "Hit from cloudfront", "TCP_HIT", "MISS, HIT",
                       "HIT\r\nX-Cache: MISS", "MISS\r\nX-Cache: HIT"] {
            let fields = format!("X-Cache: {status}\r\n");
            assert_eq!(page(fields.as_bytes()).capture_ms(END), None, "{status}");
            let reply = page(&[fields.as_bytes(), b"Age: 1\r\n"].concat());
            assert_eq!(reply.capture_ms(END), Some(END - 1_000));
        }
        assert_eq!(page(b"X-Cache: Miss from cloudfront\r\n").capture_ms(END), Some(END));
        for status in ["HIT", "hIt", "STALE", "UPDATING", "REVALIDATED",
                       "HIT\r\ncf-cache-status: MISS", "MISS\r\ncf-cache-status: HIT"] {
            let fields = format!("CF-Cache-Status: {status}\r\n");
            assert_eq!(page(fields.as_bytes()).capture_ms(END), None, "{status}");
            let reply = page(&[fields.as_bytes(), b"Age: 0\r\n"].concat());
            assert_eq!(reply.capture_ms(END), Some(END));
        }
        for status in ["MISS", "DYNAMIC", "BYPASS", "EXPIRED", "NONE", "UNKNOWN"] {
            let fields = format!("CF-Cache-Status: {status}\r\n");
            assert_eq!(page(fields.as_bytes()).capture_ms(END), Some(END));
        }
    }

    #[test]
    fn bad_metadata_cannot_be_hidden_by_another_field() {
        let good: &[u8] = b"Age: 0\r\nCF-Cache-Status: MISS\r\n";
        for bad in [
            b"Age: \xff\r\n".as_slice(), b"Age: \r\n", b"Age: +1\r\n", b"Age: -1\r\n",
            b"Age: 0.5\r\n", b"Age: 0, 115\r\n", b"Age: 18446744073709551616\r\n",
            b"Age: 9223372036854776\r\n", b"CF-Cache-Status: \xff\r\n",
            b"CF-Cache-Status: \r\n", b"CF-Cache-Status: HIT, MISS\r\n",
        ] {
            for fields in [[good, bad].concat(), [bad, good].concat()] {
                assert_eq!(page(&fields).capture_ms(END), None, "{bad:?}");
            }
        }
        assert_eq!(page(b"Age: 1\r\n").capture_ms(i64::MIN), None);
        let reply = page(b"Date: unreadable\r\n");
        assert!(reply.date().is_err());
        assert_eq!(reply.capture_ms(END), None);
    }

    #[test]
    fn bad_cache_metadata_preserves_throttles_and_strict_retry_hints() {
        let fields = b"Retry-After: 60\r\nAge: \xff\r\nCF-Cache-Status: HIT, MISS\r\n";
        let Ok(reply) = wire(429, fields) else { panic!("lost HTTP 429") };
        assert_eq!(reply.status, 429);
        assert_eq!(reply.body, b"[]");
        assert!(matches!(retry_after(&reply.headers), Ok((Some(60_000), _))));
        for bad in [b"Retry-After: 8\r\nretry-after: 9\r\n".as_slice(), b"Retry-After: \xff\r\n"] {
            assert!(matches!(wire(429, bad), Err(Problem::Invalid(_))));
        }
    }

    #[test]
    fn transport_stamps_receipt_before_returning_the_reply() {
        let before = Instant::now();
        let reply = page(DATE);
        let after = Instant::now();
        assert!((before..=after).contains(&reply.received()));
        assert_eq!(reply.received(), reply.received());
    }
}

use super::{digits, DAY, HOUR, MINUTE};
use std::sync::Arc;

/// Resolve a name against one host's time-zone database. A file clock
/// additionally accepts a shift, as in "Europe/Paris +1".
pub trait ClockSource: Send + Sync {
    fn resolve(&self, name: &str, file: bool) -> Option<HostClock>;
}

#[derive(Clone)]
pub struct HostClock {
    extra: i64,
    offset: Arc<dyn Fn(i64) -> i64 + Send + Sync>,
}

impl HostClock {
    /// Both the fixed shift and the base zone's UTC offset are milliseconds.
    pub fn new(extra: i64, offset: impl Fn(i64) -> i64 + Send + Sync + 'static) -> Self {
        Self {
            extra,
            offset: Arc::new(offset),
        }
    }
}

#[derive(Default)]
pub(crate) struct Clocks(pub(crate) Option<Arc<dyn ClockSource>>);

impl Clocks {
    pub(crate) fn market(&self, name: &str) -> Result<FileClock, &'static str> {
        match &self.0 {
            Some(host) => host
                .resolve(name, false)
                .map(FileClock)
                .ok_or("Unknown time zone"),
            None => FileClock::from_market(name),
        }
    }

    pub(crate) fn file(&self, name: &str) -> Result<FileClock, &'static str> {
        match &self.0 {
            Some(host) => host
                .resolve(name, true)
                .map(FileClock)
                .ok_or("Unknown clock"),
            None => FileClock::new(name),
        }
    }
}

fn signed_offset(text: &str, strict: bool) -> Option<i64> {
    let value = text.strip_prefix(['+', '-'])?;
    let (hours, minutes) = if let Some(pair) = value.split_once(':') {
        pair
    } else if matches!(value.len(), 3 | 4) {
        (value.get(..value.len() - 2)?, value.get(value.len() - 2..)?)
    } else {
        (value, "00")
    };
    if hours.len() > 2
        || (strict && hours.len() != 2)
        || minutes.len() != 2
        || !digits(hours)
        || !digits(minutes)
    {
        return None;
    }
    let hours = hours.parse::<i64>().ok()?;
    let minutes = minutes.parse::<i64>().ok()?;
    if hours > 23 || minutes > 59 {
        return None;
    }
    let sign = if text.starts_with('-') { -1 } else { 1 };
    Some(sign * (hours * HOUR + minutes * MINUTE))
}

pub(super) fn written_offset(text: &str) -> Option<i64> {
    let zone = if let Some((zone, comment)) = text.split_once('(') {
        if !comment.ends_with(')') || comment.contains('\n') {
            return None;
        }
        zone.strip_suffix(' ').unwrap_or(zone)
    } else {
        text
    };
    if zone.eq_ignore_ascii_case("Z") {
        return Some(0);
    }
    if zone
        .get(..3)
        .is_some_and(|head| head.eq_ignore_ascii_case("UTC") || head.eq_ignore_ascii_case("GMT"))
    {
        let rest = &zone[3..];
        let rest = rest.strip_prefix(' ').unwrap_or(rest);
        return if rest.is_empty() {
            Some(0)
        } else {
            signed_offset(rest, false)
        };
    }
    signed_offset(zone, false)
}

#[derive(Clone)]
pub(crate) struct FileClock(HostClock);

impl std::fmt::Debug for FileClock {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_tuple("FileClock").field(&self.0.extra).finish()
    }
}

impl FileClock {
    fn fixed(extra: i64) -> Self {
        Self(HostClock::new(extra, |_| 0))
    }

    fn from_market(name: &str) -> Result<Self, &'static str> {
        if let Some(extra) = signed_offset(name, true) {
            return Ok(Self::fixed(extra));
        }
        if matches!(
            name.to_ascii_lowercase().as_str(),
            "utc" | "etc/utc" | "gmt" | "etc/gmt"
        ) {
            return Ok(Self::fixed(0));
        }
        Err("Unknown time zone")
    }

    pub(crate) fn new(name: &str) -> Result<Self, &'static str> {
        let text = crate::layout::trim(name);
        if let Ok(clock) = Self::from_market(text) {
            return Ok(clock);
        }
        let at = text.rfind(['+', '-']).ok_or("Unknown clock")?;
        let extra = signed_offset(&text[at..], false).ok_or("Unknown clock")?;
        let base = text[..at].strip_suffix(' ').unwrap_or(&text[..at]);
        let mut clock = Self::from_market(if base.is_empty() { "UTC" } else { base })
            .map_err(|_| "Unknown clock")?;
        clock.0.extra += extra;
        Ok(clock)
    }

    pub(crate) fn offset(&self, ms: i64) -> i64 {
        (self.0.offset)(ms) + self.0.extra
    }

    pub(crate) fn local(&self, ms: i64) -> i64 {
        ms.saturating_add(self.offset(ms))
    }

    /// Market openings use the first occurrence of a repeated hour and
    /// move forward over a skipped one.
    pub(crate) fn opening(&self, shown: i64) -> i64 {
        let first = shown - self.offset(shown - DAY);
        let second = shown - self.offset(shown + DAY);
        if first == second || self.local(second) != shown {
            first
        } else if self.local(first) == shown {
            first.min(second)
        } else {
            second
        }
    }

    /// A written time in a skipped hour has no instant. For a fold, take
    /// the first occurrence consistent with the direction of the file.
    pub(crate) fn utc(&self, shown: i64, last: Option<i64>, descending: bool) -> Option<i64> {
        let clock = &self.0;
        let local = shown.checked_sub(clock.extra)?;
        let day = local.div_euclid(DAY);
        let first = local - (clock.offset)((day - 1) * DAY);
        let second = local - (clock.offset)((day + 2) * DAY);
        if first == second {
            return Some(first);
        }
        let valid = |ms| ms + (clock.offset)(ms) == local;
        if !valid(first) {
            return valid(second).then_some(second);
        }
        if !valid(second) {
            return Some(first);
        }
        let later = if descending {
            last.is_none_or(|ms| second < ms)
        } else {
            last.is_some_and(|ms| first <= ms)
        };
        Some(if later { second } else { first })
    }
}

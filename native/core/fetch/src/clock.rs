//! Choose one bound from the first catalogue reply. Later pages must still
//! establish that the bars they supply have closed.

const MINUTE: i64 = 60_000;
const DAY: i64 = 1_440 * MINUTE;
pub(super) const CALENDAR_END: i64 = 253_402_300_800_000; // 10000-01-01, exclusive
const BAD_RANGE: &str = "Expected whole closed bars, in increasing UTC order";
// Perpetuals can still change price and volume six seconds after close; allow headroom for busy markets.
const SETTLE_MS: i64 = 30_000;

pub(super) fn settled_through(date_ms: i64) -> i64 {
    date_ms.saturating_sub(SETTLE_MS)
}

#[derive(Clone, Copy)]
pub(super) struct Clock {
    local_ms: i64,
    date_ms: Option<i64>,
    #[cfg(feature = "python")]
    received: std::time::Instant,
}

impl Clock {
    pub(super) fn new(local_ms: i64, date_ms: Option<i64>) -> Self {
        Self {
            local_ms,
            date_ms: date_ms.filter(|ms| (0..CALENDAR_END).contains(ms)),
            #[cfg(feature = "python")]
            received: std::time::Instant::now(),
        }
    }

    pub(super) fn now(&self) -> i64 {
        self.date_ms.unwrap_or(self.local_ms)
    }

    #[cfg(feature = "python")]
    pub(super) fn exchange_ms(&self) -> Option<i64> {
        self.date_ms
    }

    // Advance the catalogue sample monotonically, even if the local clock changes.
    #[cfg(feature = "python")]
    pub(super) fn current(&self) -> i64 {
        self.at(std::time::Instant::now())
    }

    // Parsing a reply or waiting for the interpreter cannot make its contents newer.
    #[cfg(feature = "python")]
    pub(super) fn at(&self, received: std::time::Instant) -> i64 {
        let elapsed = received.saturating_duration_since(self.received);
        self.now().saturating_add(elapsed.as_millis() as i64)
    }

    #[cfg(feature = "python")]
    pub(super) fn behind(&self, venue: &str, end: i64, cursor: i64) -> String {
        let owner = if self.date_ms.is_some() && label(venue) { venue } else { "This computer" };
        let current = utc(self.now());
        let (saved, limit) = if cursor > self.now() {
            ("what is here already goes up to", cursor)
        } else {
            ("the saved end is", end)
        };
        let boundary = utc(limit);
        let boundary = boundary.trim_end_matches(" (UTC)");
        let boundary = if self.now() / DAY == limit / DAY { &boundary[11..] } else { boundary };
        format!(
            "{owner}'s clock says {current}, and {saved} {boundary}. \
             Start the same command again in some minutes; what has come stays."
        )
    }

    pub(super) fn note(&self, venue: &str) -> Option<String> {
        let Some(date) = self.date_ms else {
            return Some(
                "The exchange supplied no usable Date. This computer's clock was used.".into(),
            );
        };
        let difference = i128::from(date) - i128::from(self.local_ms);
        let minute = i128::from(MINUTE);
        if difference.abs() <= minute {
            return None;
        }
        // HTTP dates have second precision. Round only the displayed offset.
        let minutes = (difference.abs() + minute / 2) / minute;
        let unit = if minutes == 1 { "minute" } else { "minutes" };
        let direction = if difference > 0 { "behind" } else { "ahead of" };
        let venue = if label(venue) { venue } else { "the exchange" };
        Some(format!(
            "This computer's clock is {minutes} {unit} {direction} {venue}'s. The exchange's was used."
        ))
    }

    pub(super) fn end(
        &self,
        start: i64,
        requested: Option<i64>,
        step: i64,
        anchor: i64,
        size: &str,
    ) -> Result<i64, String> {
        let now = self.now();
        let calendar = 0..CALENDAR_END;
        if step <= 0
            || !calendar.contains(&now)
            || !calendar.contains(&start)
            || !label(size)
            || start.rem_euclid(step) != anchor.rem_euclid(step)
        {
            return Err(BAD_RANGE.into());
        }
        let future = |bound| {
            let current = utc(now);
            format!(
                "{} hasn't come yet. In UTC it is {} now",
                utc(bound),
                current.trim_end_matches(" (UTC)")
            )
        };
        if start > now {
            return Err(future(start));
        }
        if let Some(end) = requested {
            if !calendar.contains(&end) || end <= start || (end - start) % step != 0 {
                return Err(BAD_RANGE.into());
            }
            if end > now {
                return Err(format!(
                    "{}. Leave the second day out for everything up to now",
                    future(end)
                ));
            }
            return Ok(end);
        }
        // The first opening is aligned, so we need not subtract an arbitrary
        // (possibly negative) anchor from the current timestamp.
        let settled = settled_through(now);
        if settled - start < step {
            return Err(format!("no bar of {size} has ended since {}", utc(start)));
        }
        Ok(settled - (settled - start) % step)
    }
}

fn label(text: &str) -> bool {
    !text.is_empty() && text.len() <= 128 && !text.chars().any(char::is_control)
}

// Calendar arithmetic for error messages only. The year search takes at most
// 13 iterations over the supported UTC range, independent of the input date.
fn utc(ms: i64) -> String {
    fn days_before(year: i64) -> i64 {
        let y = year - 1;
        365 * y + y / 4 - y / 100 + y / 400
    }
    let ordinal = days_before(1970) + ms / DAY;
    let (mut year, mut upper) = (1970, 10_000);
    while year + 1 < upper {
        let mid = (year + upper) / 2;
        if days_before(mid) <= ordinal {
            year = mid;
        } else {
            upper = mid;
        }
    }
    let mut day = ordinal - days_before(year) + 1;
    let february = 28 + (days_before(year + 1) - days_before(year) - 365);
    let mut month = 1;
    for length in [31, february, 31, 30, 31, 30, 31, 31, 30, 31, 30] {
        if day <= length {
            break;
        }
        day -= length;
        month += 1;
    }
    let hour = ms / (60 * MINUTE) % 24;
    let minute = ms / MINUTE % 60;
    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02} (UTC)")
}

#[cfg(feature = "python")]
pub(super) fn opening_utc(ms: i64) -> String {
    let minute = utc(ms);
    let second = ms / 1000 % 60;
    if second == 0 {
        minute
    } else {
        format!("{}:{second:02} (UTC)", minute.trim_end_matches(" (UTC)"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn open_ranges_stop_at_settled_closes_but_named_ends_keep_their_bound() {
        for (size, step) in [("1s", 1_000), ("1m", MINUTE), ("1d", DAY)] {
            let midnight = 2 * DAY;
            for elapsed in [0, 1_000, 4_000, 5_000, 6_000, 29_999, 30_000, 31_000] {
                let date = midnight + elapsed;
                let expected = if step == 1_000 {
                    midnight + (elapsed / 1_000 - 30) * 1_000
                } else if elapsed < 30_000 {
                    midnight - step
                } else {
                    midnight
                };
                for clock in [Clock::new(date + DAY, Some(date)), Clock::new(date, None)] {
                    assert_eq!(clock.end(0, None, step, 0, size), Ok(expected), "{size} +{elapsed}");
                    assert_eq!(clock.end(0, Some(midnight), step, 0, size), Ok(midnight));
                }
            }
        }
    }

    #[test]
    fn only_the_source_clock_selects_the_last_close() {
        for offset in [-DAY, -2 * MINUTE, -30_000, 0, 30_000, 2 * MINUTE, DAY] {
            let date = 2 * DAY + 30_000;
            let clock = Clock::new(date + offset, Some(date));
            assert_eq!(clock.now(), date);
            assert_eq!(clock.end(DAY, None, MINUTE, 0, "1m"), Ok(2 * DAY));
            assert_eq!(
                clock.end(DAY, Some(2 * DAY - MINUTE), MINUTE, 0, "1m"),
                Ok(2 * DAY - MINUTE)
            );
        }
    }

    #[test]
    fn notes_for_skew_and_missing_dates() {
        let note = |delta| Clock::new(DAY + delta, Some(DAY)).note("BINANCE");
        assert_eq!(note(-MINUTE), None);
        assert_eq!(note(MINUTE), None);
        assert_eq!(
            note(-7 * MINUTE).as_deref(),
            Some("This computer's clock is 7 minutes behind BINANCE's. The exchange's was used.")
        );
        assert_eq!(
            note(MINUTE + 1).as_deref(),
            Some("This computer's clock is 1 minute ahead of BINANCE's. The exchange's was used.")
        );
        assert!(note(-DAY).unwrap().contains("1440 minutes behind"));
        assert!(note(DAY).unwrap().contains("1440 minutes ahead of"));
        let local = Clock::new(DAY + 1, None);
        assert_eq!(local.now(), DAY + 1);
        assert!(local.end(0, None, DAY, 0, "1d").is_err());
        assert_eq!(
            local.note("MADE").as_deref(),
            Some("The exchange supplied no usable Date. This computer's clock was used.")
        );
    }

    #[test]
    fn future_days_and_unfinished_weeks_explain_the_boundary() {
        let jan = 1_798_761_600_000;
        let feb = jan + 31 * DAY;
        let clock = Clock::new(feb + DAY, Some(feb - 1));
        assert_eq!(
            clock.end(feb, None, DAY, 0, "1d").unwrap_err(),
            "2027-02-01 00:00 (UTC) hasn't come yet. In UTC it is 2027-01-31 23:59 now"
        );
        assert_eq!(
            clock.end(jan, Some(feb), DAY, 0, "1d").unwrap_err(),
            "2027-02-01 00:00 (UTC) hasn't come yet. In UTC it is 2027-01-31 23:59 now. Leave the second day out for everything up to now"
        );
        assert_eq!(
            Clock::new(jan + 127 * MINUTE + 1, None)
                .end(jan, Some(feb), DAY, 0, "1d").unwrap_err(),
            "2027-02-01 00:00 (UTC) hasn't come yet. In UTC it is 2027-01-01 02:07 now. Leave the second day out for everything up to now"
        );
        let monday = jan - 11 * DAY;
        let week = 7 * DAY;
        let end = |now| Clock::new(0, Some(now)).end(monday, None, week, -3 * DAY, "1w");
        assert_eq!(
            end(monday + week - 1).unwrap_err(),
            "no bar of 1w has ended since 2026-12-21 00:00 (UTC)"
        );
        assert!(end(monday + week).is_err());
        assert!(end(monday + week + 29_999).is_err());
        assert_eq!(end(monday + week + 30_000), Ok(monday + week));
    }

    #[test]
    fn utc_calendar_boundaries() {
        assert_eq!(utc(0), "1970-01-01 00:00 (UTC)");
        assert_eq!(utc(951_782_400_000), "2000-02-29 00:00 (UTC)");
        assert_eq!(utc(4_107_542_400_000 - 1), "2100-02-28 23:59 (UTC)");
        assert_eq!(utc(CALENDAR_END - 1), "9999-12-31 23:59 (UTC)");
    }

    #[test]
    fn range_and_grid_checks_do_not_wrap() {
        let clock = Clock::new(i64::MIN, Some(DAY));
        assert!(clock.note("MADE").is_some());
        for step in [i64::MIN, -1, 0, i64::MAX] {
            assert!(clock.end(0, None, step, 0, "s").is_err());
        }
        for end in [i64::MIN, -1, 0, 1, CALENDAR_END, i64::MAX] {
            assert!(clock.end(0, Some(end), MINUTE, 0, "1m").is_err());
        }
        assert!(clock.end(1, None, MINUTE, 0, "1m").is_err());
        assert!(clock.end(i64::MAX, None, 1, 0, "1ms").is_err());
        assert_eq!(clock.end(0, None, 1, i64::MIN, "1ms"), Ok(DAY - 30_000));
        assert!(Clock::new(i64::MAX, None).end(0, None, 1, 0, "1ms").is_err());
    }
}

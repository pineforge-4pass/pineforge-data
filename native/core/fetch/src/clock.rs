//! Choose one bound from the first catalogue reply. Later pages must still
//! establish that the bars they supply have closed.

const MINUTE: i64 = 60_000;
const DAY: i64 = 1_440 * MINUTE;
const CALENDAR_END: i64 = 253_402_300_800_000; // 10000-01-01, exclusive
const BAD_RANGE: &str = "Expected whole closed bars, in increasing UTC order";

pub(super) struct Clock {
    local_ms: i64,
    date_ms: Option<i64>,
}

impl Clock {
    pub(super) fn new(local_ms: i64, date_ms: Option<i64>) -> Self {
        Self {
            local_ms,
            date_ms: date_ms.filter(|ms| (0..CALENDAR_END).contains(ms)),
        }
    }

    pub(super) fn now(&self) -> i64 {
        self.date_ms.unwrap_or(self.local_ms)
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
        if start > now {
            return Err(format!("{} hasn't come yet", utc(start)));
        }
        if let Some(end) = requested {
            if !calendar.contains(&end) || end <= start || (end - start) % step != 0 {
                return Err(BAD_RANGE.into());
            }
            if end > now {
                return Err(format!(
                    "{} hasn't come yet. Leave the second day out for everything up to now",
                    utc(end)
                ));
            }
            return Ok(end);
        }
        // The first opening is aligned, so we need not subtract an arbitrary
        // (possibly negative) anchor from the current timestamp.
        let end = now - (now - start) % step;
        if end == start {
            return Err(format!("no bar of {size} has ended since {}", utc(start)));
        }
        Ok(end)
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_source_clock_selects_the_last_close() {
        for offset in [-DAY, -2 * MINUTE, -30_000, 0, 30_000, 2 * MINUTE, DAY] {
            let date = 2 * DAY + 15_000;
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
        assert_eq!(local.end(0, None, DAY, 0, "1d"), Ok(DAY));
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
            "2027-02-01 00:00 (UTC) hasn't come yet"
        );
        assert_eq!(
            clock.end(jan, Some(feb), DAY, 0, "1d").unwrap_err(),
            "2027-02-01 00:00 (UTC) hasn't come yet. Leave the second day out for everything up to now"
        );
        let monday = jan - 11 * DAY;
        let week = 7 * DAY;
        let end = |now| Clock::new(0, Some(now)).end(monday, None, week, -3 * DAY, "1w");
        assert_eq!(
            end(monday + week - 1).unwrap_err(),
            "no bar of 1w has ended since 2026-12-21 00:00 (UTC)"
        );
        assert_eq!(end(monday + week), Ok(monday + week));
        assert_eq!(end(monday + week + 1), Ok(monday + week));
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
        assert_eq!(clock.end(0, None, 1, i64::MIN, "1ms"), Ok(DAY));
        assert!(Clock::new(i64::MAX, None).end(0, None, 1, 0, "1ms").is_err());
    }
}

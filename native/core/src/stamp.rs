//! Written timestamps are kept separate from their interpretation. Dates may
//! need later rows to settle day/month order, local clocks or daily labels.
mod clock;
mod column;
mod dates;
#[cfg(test)]
pub(crate) mod test_host;

pub use clock::{ClockSource, HostClock};
pub(crate) use clock::{Clocks, FileClock};
pub(crate) use column::{find_time, Evidence, TimeColumn};
pub(crate) use dates::{Dates, Written};

pub(crate) const END: i64 = 4_102_444_800_000;
pub(crate) const MINUTE: i64 = 60_000;
pub(crate) const HOUR: i64 = 60 * MINUTE;
pub(crate) const DAY: i64 = 24 * HOUR;

pub(crate) fn near(one: i64, other: i64) -> bool {
    one != other && one.abs_diff(other) <= (DAY / 2) as u64
}

fn digits(text: &str) -> bool {
    !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit())
}

fn millis(fraction: &str) -> i64 {
    fraction
        .bytes()
        .chain(std::iter::repeat(b'0'))
        .take(3)
        .fold(0, |n, b| n * 10 + i64::from(b - b'0'))
}

fn serial(text: &str) -> bool {
    let whole = text.split_once('.').map_or(text, |(whole, _)| whole);
    whole.len() == 5
        && digits(whole)
        && text
            .parse::<f64>()
            .is_ok_and(|n| (25_569.0..73_051.0).contains(&n))
}

pub(crate) fn count(text: &str) -> Option<i64> {
    let ms = count_allow_serial(text)?;
    if text.len() >= 5 && text.as_bytes().get(5).is_none_or(|&b| b == b'.') && serial(text) {
        return None;
    }
    Some(ms)
}

/// Truncate finer units before conversion. Syntactically valid values
/// too large for i64 stay out of bounds so the caller reports time_range.
pub(crate) fn count_allow_serial(text: &str) -> Option<i64> {
    let (whole, fraction) = match text.split_once('.') {
        Some((whole, fraction)) if digits(fraction) => (whole, fraction),
        Some(_) => return None,
        None => (text, ""),
    };
    let unsigned = whole.strip_prefix(['+', '-']).unwrap_or(whole);
    if !digits(unsigned) {
        return None;
    }
    let Ok(raw) = whole.parse::<i64>() else {
        return Some(if whole.starts_with('-') { -1 } else { END });
    };
    if raw < END / 1_000 {
        return Some(
            raw.checked_mul(1_000)
                .map_or(-1, |ms| ms + millis(fraction)),
        );
    }
    if raw < END {
        return Some(raw);
    }
    let finer = raw / if raw < END * 1_000 { 1_000 } else { 1_000_000 };
    Some(if (94_694_400_000..END).contains(&finer) {
        finer
    } else {
        raw
    })
}

pub(crate) fn damage(text: &str) -> Option<&'static str> {
    if let Some((base, power)) = text.split_once(['e', 'E']) {
        let power = power.strip_prefix('+').unwrap_or(power);
        let whole = match base.split_once('.') {
            Some((whole, fraction)) if digits(fraction) => whole,
            _ => base,
        };
        if whole.len() == 1 && digits(whole) && power.len() <= 2 && digits(power) {
            return Some("time_rounded");
        }
    }
    if count_allow_serial(text).is_some() && serial(text) {
        return Some("time_day_number");
    }
    let letters = text
        .bytes()
        .rev()
        .take(5)
        .take_while(u8::is_ascii_alphabetic)
        .count();
    if letters >= 2 && Dates::default().parse(text, None).is_none() {
        let bare = &text[..text.len() - letters];
        if Dates::default()
            .parse(bare.strip_suffix(' ').unwrap_or(bare), None)?
            .clock
            .is_some()
        {
            return Some("time_zone_letters");
        }
    }
    None
}

pub(crate) fn closing_length(size: &str) -> Result<Option<i64>, &'static str> {
    const BAD: &str = "Invalid closing bar size";
    let (number, unit) = match size.strip_suffix(['S', 'D', 'W', 'M']) {
        Some(number) => (number, &size[number.len()..]),
        None => (size, ""),
    };
    let amount = if number.is_empty() {
        1
    } else if number.len() <= 4 && !number.starts_with('0') && digits(number) {
        number.parse::<i64>().map_err(|_| BAD)?
    } else {
        return Err(BAD);
    };
    match unit {
        "S" if !number.is_empty() && amount <= 59 => Ok(Some(amount * 1_000)),
        "" if !number.is_empty() && amount <= 1440 => {
            Ok((amount < 1440).then_some(amount * MINUTE))
        }
        "D" if number != "1" && amount <= 365 && amount % 7 != 0 => Ok(None),
        "W" if number != "1" && amount <= 52 => Ok(None),
        "M" if number != "1" && amount <= 12 => Ok(None),
        _ => Err(BAD),
    }
}

pub(crate) fn whole_end(ms: i64, length: i64) -> i64 {
    if ms.rem_euclid(1_000) == 999 {
        ms + 1
    } else if length % MINUTE == 0 && ms.rem_euclid(MINUTE) == MINUTE - 1_000 {
        ms + 1_000
    } else {
        ms
    }
}

// The original single-stamp entry point treats an all-digit cell as a
// count, accepts strict ISO date labels and has no order to resolve folds.
#[cfg(test)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Form {
    Count,
    Offset,
    Local,
    Date,
}

#[cfg(test)]
fn is_date_shape(text: &str) -> bool {
    text.len() == 10
        && text.bytes().enumerate().all(|(index, byte)| match index {
            4 | 7 => byte == b'-',
            _ => byte.is_ascii_digit(),
        })
}

#[cfg(test)]
pub(crate) fn parse(text: &str, clock: Option<&str>) -> Result<(Form, i64), &'static str> {
    let stamp = if let Some(ms) = count(text) {
        (Form::Count, ms)
    } else if let Some(written) = Dates::default().parse(text, None) {
        let day = written.day.ok_or("time_form")?;
        match (written.clock, written.offset) {
            (None, _) if is_date_shape(text) => (Form::Date, day),
            (None, _) => return Err("time_form"),
            (Some(time), Some(offset)) => (Form::Offset, day + time - offset),
            (Some(time), None) => {
                let zone = test_host::clocks()
                    .file(clock.ok_or("clock")?)
                    .map_err(|_| "unsupported clock")?;
                let first = zone.utc(day + time, None, false).ok_or("time_skipped")?;
                if zone.utc(day + time, None, true) != Some(first) {
                    return Err("ambiguous clock");
                }
                (Form::Local, first)
            }
        }
    } else {
        return Err(damage(text).unwrap_or("time_form"));
    };
    if !(0..END).contains(&stamp.1) {
        return Err("time_range");
    }
    Ok(stamp)
}

#[cfg(test)]
mod tests {
    use super::{parse, Form, DAY};

    const NEW_YORK: Option<&str> = Some("America/New_York");

    #[test]
    fn a_skipped_hour_has_no_instant() {
        assert_eq!(parse("2025-03-09 02:30", NEW_YORK), Err("time_skipped"));
    }

    #[test]
    fn a_repeated_hour_needs_an_explicit_offset() {
        assert_eq!(parse("2025-11-02 01:30", NEW_YORK), Err("ambiguous clock"));
        let (form, first) = parse("2025-11-02T01:30:00-04:00", NEW_YORK).unwrap();
        assert_eq!(form, Form::Offset);
        assert_eq!(
            parse("2025-11-02T01:30:00-05:00", NEW_YORK),
            Ok((Form::Offset, first + 3_600_000))
        );
    }

    #[test]
    fn local_times_follow_the_supplied_clock() {
        let (_, instant) = parse("2025-03-09T07:30:00Z", None).unwrap();
        assert_eq!(
            parse("2025-03-09 03:30", NEW_YORK),
            Ok((Form::Local, instant))
        );
        assert_eq!(parse("2025-03-09 03:30", None), Err("clock"));
        assert_eq!(
            parse("2025-03-09 03:30", Some("Invalid/Zone")),
            Err("unsupported clock")
        );
    }

    #[test]
    fn a_date_labels_midnight_utc_regardless_of_clock() {
        assert_eq!(parse("1970-01-02", None), Ok((Form::Date, DAY)));
        let (_, midnight) = parse("2024-02-29T00:00:00Z", None).unwrap();
        assert_eq!(parse("2024-02-29", NEW_YORK), Ok((Form::Date, midnight)));
        assert_eq!(parse("20240229", None), Ok((Form::Count, 20_240_229_000)));
    }

    #[test]
    fn dates_require_a_real_day_and_exact_width() {
        for text in [
            "2025-02-29",
            "2025-04-31",
            "2025-3-09",
            "2025-03-9",
            "2025- 3-09",
        ] {
            assert_eq!(parse(text, None), Err("time_form"), "{text}");
        }
        assert_eq!(parse("2100-01-01", None), Err("time_range"));
    }
}

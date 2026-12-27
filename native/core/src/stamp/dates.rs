use super::{clock::written_offset, millis, DAY, HOUR, MINUTE};
use chrono::{NaiveDate, NaiveTime};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct Written {
    pub form: &'static str,
    pub day: Option<i64>,
    pub month_first: Option<i64>,
    pub clock: Option<i64>,
    pub offset: Option<i64>,
}

#[derive(Clone, Debug, Default)]
pub(crate) struct Dates {
    prefix: String,
    day: Written,
}

// Keep the distinct spelling of day, clock and offset without building a
// String per timestamp. The reader uses these tags to detect mixed rows.
#[derive(Clone, Copy)]
enum Style {
    Colon,
    HalfDay,
    Short,
    Long,
}

fn tag(day: &str, style: Style, zoned: bool) -> &'static str {
    macro_rules! forms {
        ($date:literal) => {
            match (style, zoned) {
                (Style::Colon, false) => concat!($date, "c"),
                (Style::Colon, true) => concat!($date, "cz"),
                (Style::HalfDay, false) => concat!($date, "h"),
                (Style::HalfDay, true) => concat!($date, "hz"),
                (Style::Short, false) => concat!($date, "4"),
                (Style::Short, true) => concat!($date, "4z"),
                (Style::Long, false) => concat!($date, "6"),
                (Style::Long, true) => concat!($date, "6z"),
            }
        };
    }
    match day {
        "y" => forms!("y"),
        "y-" => forms!("y-"),
        "y." => forms!("y."),
        "y/" => forms!("y/"),
        "d-" => forms!("d-"),
        "d." => forms!("d."),
        "d/" => forms!("d/"),
        "年" => forms!("年"),
        _ => forms!("n"),
    }
}

fn starts_digit(text: &str) -> bool {
    text.as_bytes().first().is_some_and(u8::is_ascii_digit)
}

/// Consume only ASCII digits; every slice boundary below is also a UTF-8
/// boundary, including when an input cell contains a broken date.
fn number(text: &mut &str, min: usize, max: usize) -> Option<u32> {
    let mut value = 0;
    let mut count = 0;
    for digit in text.bytes().take(max).take_while(u8::is_ascii_digit) {
        value = value * 10 + u32::from(digit - b'0');
        count += 1;
    }
    if count < min {
        return None;
    }
    *text = &text[count..];
    Some(value)
}

fn date(year: u32, month: u32, day: u32) -> Option<i64> {
    let year = if year < 100 { year + 1900 } else { year };
    let date = NaiveDate::from_ymd_opt(year as i32, month, day)?;
    Some(date.and_time(NaiveTime::MIN).and_utc().timestamp_millis())
}

fn month_name(text: &mut &str) -> Option<u32> {
    const MONTHS: [&str; 12] = [
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
    ];
    let count = text
        .bytes()
        .take(9)
        .take_while(u8::is_ascii_alphabetic)
        .count();
    if count < 3 {
        return None;
    }
    let index = MONTHS
        .iter()
        .position(|name| text[..3].eq_ignore_ascii_case(name))?;
    *text = text[count..].strip_prefix('.').unwrap_or(&text[count..]);
    Some(index as u32 + 1)
}

fn named_day(mut text: &str) -> Option<(i64, &str)> {
    let (month, day, separators) = if starts_digit(text) {
        let day = number(&mut text, 1, 2)?;
        text = text.strip_prefix([' ', '-'])?;
        (month_name(&mut text)?, day, " ,-")
    } else {
        let month = month_name(&mut text)?;
        text = text.strip_prefix([' ', '-'])?;
        let day = number(&mut text, 1, 2)?;
        text = text.strip_prefix(',').unwrap_or(text);
        (month, day, " -")
    };
    let before = text.len();
    text = text.trim_start_matches(|c: char| separators.contains(c));
    if text.len() == before {
        return None;
    }
    let year = number(&mut text, 4, 4)?;
    Some((date(year, month, day)?, text))
}

fn space(text: &str) -> &str {
    text.strip_prefix(' ').unwrap_or(text)
}

fn prefix(text: &str) -> Option<(Written, usize)> {
    let mut rest = text;
    let width = text.bytes().take(15).take_while(u8::is_ascii_digit).count();
    let (form, day) = match width {
        8 | 12 | 14 if width == 8 || width == text.len() => {
            let year = number(&mut rest, 4, 4)?;
            let month = number(&mut rest, 2, 2)?;
            let day = number(&mut rest, 2, 2)?;
            ("y", date(year, month, day)?)
        }
        3 | 4 => {
            let mut year = number(&mut rest, width, width)?;
            if width == 3 {
                year += 1911;
            }
            if let Some(sep @ ('-' | '/' | '.')) = rest.chars().next() {
                rest = &rest[1..];
                let month = number(&mut rest, 1, 2)?;
                rest = rest.strip_prefix(sep)?;
                let day = number(&mut rest, 1, 2)?;
                let form = match sep {
                    '-' => "y-",
                    '/' => "y/",
                    _ => "y.",
                };
                (form, date(year, month, day)?)
            } else {
                rest = space(space(rest).strip_prefix('年')?);
                let month = number(&mut rest, 1, 2)?;
                rest = space(space(rest).strip_prefix('月')?);
                let day = number(&mut rest, 1, 2)?;
                let after = space(rest);
                if let Some(tail) = after.strip_prefix('日') {
                    // If a clock follows immediately, the optional 日 is
                    // not consumed by the date pattern's digit lookahead.
                    if starts_digit(tail) {
                        return None;
                    }
                    rest = tail;
                } else if !starts_digit(after) {
                    rest = after;
                }
                ("年", date(year, month, day)?)
            }
        }
        0..=2 => {
            if width > 0 {
                let one = number(&mut rest, width, width)?;
                if let Some(sep @ ('-' | '/' | '.')) = rest.chars().next() {
                    if starts_digit(&rest[1..]) {
                        rest = &rest[1..];
                        let two = number(&mut rest, 1, 2)?;
                        rest = rest.strip_prefix(sep)?;
                        let year = number(&mut rest, 4, 4)?;
                        let day = date(year, two, one);
                        let month_first = date(year, one, two);
                        if starts_digit(rest) || (day.is_none() && month_first.is_none()) {
                            return None;
                        }
                        let form = match sep {
                            '-' => "d-",
                            '/' => "d/",
                            _ => "d.",
                        };
                        let stamp = Written {
                            form,
                            day,
                            month_first,
                            ..Written::default()
                        };
                        return Some((stamp, text.len() - rest.len()));
                    }
                }
            }
            let (named, tail) = named_day(text)?;
            rest = tail;
            ("n", named)
        }
        _ => return None,
    };
    if form != "y" && starts_digit(rest) {
        return None;
    }
    let stamp = Written {
        form,
        day: Some(day),
        month_first: Some(day),
        ..Written::default()
    };
    Some((stamp, text.len() - rest.len()))
}

fn meridiem(text: &str) -> Option<(bool, &str)> {
    if let Some(rest) = text.strip_prefix("下午") {
        return Some((true, rest));
    }
    if let Some(rest) = text.strip_prefix("上午") {
        return Some((false, rest));
    }
    let pm = match text.as_bytes().first()? {
        b'p' | b'P' => true,
        b'a' | b'A' => false,
        _ => return None,
    };
    let rest = text[1..].strip_prefix('.').unwrap_or(&text[1..]);
    let rest = rest.strip_prefix(['m', 'M'])?;
    Some((pm, rest.strip_prefix('.').unwrap_or(rest)))
}

fn fraction(text: &mut &str, comma: bool) -> Option<i64> {
    if text.starts_with('.') || (comma && text.starts_with(',')) {
        let value = &text[1..];
        let n = value
            .bytes()
            .take(10)
            .take_while(u8::is_ascii_digit)
            .count();
        if !(1..=9).contains(&n) {
            return None;
        }
        *text = &value[n..];
        Some(millis(&value[..n]))
    } else {
        Some(0)
    }
}

pub(super) fn clock_text(text: &str) -> bool {
    parse_clock(text).is_some()
}

fn parse_clock(mut text: &str) -> Option<(Style, i64, Option<i64>)> {
    let mut half = None;
    if let Some((pm, rest)) = meridiem(text) {
        half = Some(pm);
        text = space(rest);
    }
    let width = text.bytes().take(7).take_while(u8::is_ascii_digit).count();
    let (hour, minute, second, part, style) = match width {
        1 | 2 => {
            let mut hour = number(&mut text, width, width)?;
            text = text.strip_prefix(':')?;
            let minute = number(&mut text, 2, 2)?;
            let (second, part) = if let Some(rest) = text.strip_prefix(':') {
                text = rest;
                (number(&mut text, 2, 2)?, fraction(&mut text, true)?)
            } else {
                (0, 0)
            };
            if let Some((pm, rest)) = meridiem(space(text)) {
                half = half.or(Some(pm));
                text = rest;
            }
            let style = if let Some(pm) = half {
                if hour > 12 {
                    return None;
                }
                hour = hour % 12 + if pm { 12 } else { 0 };
                Style::HalfDay
            } else {
                Style::Colon
            };
            (hour, minute, second, part, style)
        }
        3..=6 if half.is_none() => {
            let hours = if width % 2 == 0 { 2 } else { 1 };
            let hour = number(&mut text, hours, hours)?;
            let minute = number(&mut text, 2, 2)?;
            let (second, style) = if width > 4 {
                (number(&mut text, 2, 2)?, Style::Long)
            } else {
                (0, Style::Short)
            };
            (hour, minute, second, fraction(&mut text, false)?, style)
        }
        _ => return None,
    };
    let time =
        i64::from(hour) * HOUR + i64::from(minute) * MINUTE + i64::from(second) * 1_000 + part;
    if time > DAY || minute >= 60 || second >= 60 {
        return None;
    }
    let suffix = space(text);
    let offset = if suffix.is_empty() {
        None
    } else {
        Some(written_offset(suffix)?)
    };
    Some((style, time, offset))
}

fn midnight(text: &str) -> bool {
    let Some(rest) = text.strip_prefix([' ', 't', 'T']) else {
        return false;
    };
    let Some(rest) = rest
        .strip_prefix("00:00")
        .or_else(|| rest.strip_prefix("0:00"))
    else {
        return false;
    };
    rest.is_empty()
        || rest == ":00"
        || rest
            .strip_prefix(":00.")
            .is_some_and(|digits| !digits.is_empty() && digits.bytes().all(|b| b == b'0'))
}

impl Dates {
    pub(crate) fn parse(&mut self, text: &str, clock: Option<&str>) -> Option<Written> {
        if self.prefix.is_empty()
            || !text.starts_with(&self.prefix)
            || starts_digit(&text[self.prefix.len()..])
        {
            let (day, width) = prefix(text)?;
            self.prefix.clear();
            self.prefix.push_str(&text[..width]);
            self.day = day;
        }
        let mut rest = &text[self.prefix.len()..];
        if let Some(clock) = clock {
            if !rest.is_empty() && !midnight(rest) {
                return None;
            }
            rest = clock;
        } else if rest.is_empty() {
            return Some(self.day);
        } else if !matches!(self.day.form, "y" | "年") || !starts_digit(rest) {
            if let Some(after) = rest.strip_prefix(['t', 'T']) {
                rest = after;
            } else {
                rest = rest.strip_prefix(',').unwrap_or(rest);
                rest = rest.strip_prefix(' ')?.trim_start_matches(' ');
            }
        }
        let (style, time, offset) = parse_clock(rest)?;
        Some(Written {
            form: tag(self.day.form, style, offset.is_some()),
            clock: Some(time),
            offset,
            ..self.day
        })
    }
}

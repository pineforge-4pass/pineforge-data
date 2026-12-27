const SECOND: i64 = 1_000;
const MINUTE: i64 = 60 * SECOND;
const DAY: i64 = 1_440 * MINUTE;
const MONTH: i64 = (365 * DAY + DAY / 4) / 12;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Unit {
    Second,
    Minute,
    Day,
    Week,
    Month,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Size {
    pub(crate) unit: Unit,
    pub(crate) count: i64,
    pub(crate) ms: i64,
}

impl Size {
    fn new(unit: Unit, count: i64) -> Option<Self> {
        let (unit, count) = match unit {
            Unit::Second if count % 60 == 0 => (Unit::Minute, count / 60),
            Unit::Day if count % 7 == 0 => (Unit::Week, count / 7),
            _ => (unit, count),
        };
        let (length, limit) = match unit {
            Unit::Second => (SECOND, 59),
            Unit::Minute => (MINUTE, 1_440),
            Unit::Day => (DAY, 365),
            Unit::Week => (7 * DAY, 52),
            Unit::Month => (MONTH, 12),
        };
        if !(1..=limit).contains(&count) {
            return None;
        }
        Some(Self {
            unit,
            count,
            ms: count * length,
        })
    }

    pub(crate) fn named(text: &str) -> Option<Self> {
        Self::parse(text.trim_matches(|character: char| {
            character == '\u{feff}' || (character != '\u{85}' && character.is_whitespace())
        }))
    }

    // PriceCheck's bar option uses Python str.strip(), unlike the trade wire.
    pub(crate) fn option(text: &str) -> Option<Self> {
        Self::parse(
            text.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')),
        )
    }

    fn parse(text: &str) -> Option<Self> {
        if text.is_empty() || text.len() > 5 {
            return None;
        }
        let suffix = text.trim_start_matches(|character: char| character.is_ascii_digit());
        let unit = match suffix {
            "S" => Unit::Second,
            "" => Unit::Minute,
            "D" => Unit::Day,
            "W" => Unit::Week,
            "M" => Unit::Month,
            _ => return None,
        };
        let digits = text.strip_suffix(suffix)?;
        if digits.len() > 4 || digits.starts_with('0') {
            return None;
        }
        let count = if digits.is_empty() {
            1
        } else {
            digits.parse().ok()?
        };
        Self::new(unit, count)
    }

    pub(crate) fn infer(times: impl Iterator<Item = i64>) -> Option<Self> {
        let mut sample: Vec<_> = times.take(101).collect();
        sample.sort_unstable();
        sample.dedup();
        for index in 1..sample.len() {
            sample[index - 1] = sample[index].checked_sub(sample[index - 1])?;
        }
        sample.pop();
        Self::from_distances(&mut sample)
    }

    // The overlapping change windows reuse the same small scratch buffer.
    // Sorting gaps breaks frequency ties toward the shortest distance.
    pub(crate) fn from_distances(gaps: &mut [i64]) -> Option<Self> {
        gaps.sort_unstable();
        let (mut usual, mut most) = (0, 0);
        for run in gaps.chunk_by(|a, b| a == b) {
            if run.len() > most {
                usual = run[0];
                most = run.len();
            }
        }
        if usual <= 0 {
            return None;
        }
        if usual <= DAY / 2 {
            if usual % SECOND != 0 {
                return None;
            }
            for run in gaps.chunk_by(|a, b| a == b) {
                let gap = run[0];
                if gap > usual
                    && gap < DAY
                    && ((gap == DAY - usual && run.len() + 1 >= most)
                        || (gap % usual != 0 && run.len() * 2 >= most))
                {
                    return None;
                }
            }
            return Self::new(Unit::Second, usual / SECOND);
        }
        if usual % DAY != 0 {
            return None;
        }
        let days = usual / DAY;
        let regular = most >= 6 && most * 10 >= 9 * gaps.len();
        if days == 1 || regular || (days % 7 == 0 && days < 28) {
            return Self::new(Unit::Day, days);
        }
        let months = Self::new(Unit::Month, usual.checked_add(MONTH / 2)? / MONTH)?;
        (days > 28 && (usual - months.ms).abs() <= 2 * DAY).then_some(months)
    }

    pub(crate) fn name(self) -> String {
        let suffix = match self.unit {
            Unit::Second => "S",
            Unit::Minute => "",
            Unit::Day => "D",
            Unit::Week => "W",
            Unit::Month => "M",
        };
        if self.count == 1 && self.ms >= DAY {
            suffix.to_owned()
        } else {
            format!("{}{suffix}", self.count)
        }
    }

    pub(crate) fn words(self) -> String {
        let unit = match self.unit {
            Unit::Second => "second",
            Unit::Minute => "minute",
            Unit::Day => "day",
            Unit::Week => "week",
            Unit::Month => "month",
        };
        let count = if self.count >= 1_000 {
            format!("{},{:03}", self.count / 1_000, self.count % 1_000)
        } else {
            self.count.to_string()
        };
        let plural = if self.count == 1 { "" } else { "s" };
        format!("{count} {unit}{plural}")
    }
}

#[cfg(test)]
mod tests {
    use super::{Size, Unit};

    const DAY: i64 = 86_400_000;

    fn inferred(times: impl IntoIterator<Item = i64>) -> Option<String> {
        Size::infer(times.into_iter()).map(|size| size.name())
    }

    #[test]
    fn names_normalize_seconds_and_days_but_keep_explicit_minutes() {
        for (input, unit, count, ms, name, words) in [
            ("\u{feff} S\t", Unit::Second, 1, 1_000, "1S", "1 second"),
            ("59S", Unit::Second, 59, 59_000, "59S", "59 seconds"),
            ("60S", Unit::Minute, 1, 60_000, "1", "1 minute"),
            ("9960S", Unit::Minute, 166, 9_960_000, "166", "166 minutes"),
            ("1440", Unit::Minute, 1440, DAY, "1440", "1,440 minutes"),
            ("1D", Unit::Day, 1, DAY, "D", "1 day"),
            ("365D", Unit::Day, 365, 365 * DAY, "365D", "365 days"),
            ("7D", Unit::Week, 1, 7 * DAY, "W", "1 week"),
            ("364D", Unit::Week, 52, 364 * DAY, "52W", "52 weeks"),
            ("1M", Unit::Month, 1, 2_629_800_000, "M", "1 month"),
            ("12M", Unit::Month, 12, 31_557_600_000, "12M", "12 months"),
        ] {
            let expected = Size { unit, count, ms };
            assert_eq!(Size::named(input), Some(expected), "{input:?}");
            assert_eq!(expected.name(), name);
            assert_eq!(expected.words(), words);
            assert_eq!(Size::named(name), Some(expected));
        }
    }

    #[test]
    fn rejects_bad_spelling_fractional_minutes_and_excess_counts() {
        for input in [
            "", " ", "0", "01S", "1d", "1H", "D1", "2 W", "+1", "1.0", "1\u{85}", "１２", "61S",
            "10020S", "1441", "366D", "371D", "53W", "13M",
        ] {
            assert_eq!(Size::named(input), None, "{input:?}");
        }
    }

    #[test]
    fn sorts_unique_times_and_breaks_frequency_ties_toward_shorter_gaps() {
        assert_eq!(
            inferred([120_000, 0, 180_000, 0, 60_000, 60_000]),
            Some("1".into())
        );
        let mut times = (0..=50)
            .map(|index| index * 120_000)
            .chain((1..=50).map(|index| 6_000_000 + index * 60_000))
            .chain([9_120_000]);
        assert_eq!(Size::infer(times.by_ref()), Size::named("1"));
        assert_eq!(times.next(), Some(9_120_000));
    }

    #[test]
    fn requires_a_representable_interval() {
        assert_eq!(inferred([]), None);
        assert_eq!(inferred([5, 5]), None);
        assert_eq!(inferred([i64::MIN, i64::MAX]), None);
        for gap in [500, 1_500, 90_000, DAY / 2 + 60_000, i64::MAX / DAY * DAY] {
            assert_eq!(inferred([0, gap]), None, "{gap}");
        }
        assert_eq!(inferred([0, 30_000]), Some("30S".into()));
        assert_eq!(inferred([0, DAY / 2]), Some("720".into()));
        assert_eq!(inferred([0, DAY]), Some("D".into()));
    }

    #[test]
    fn a_gap_and_the_rest_of_a_day_can_trade_places() {
        let gap = 195 * 60_000;
        assert_eq!(inferred([0, gap, DAY]), None);
        assert_eq!(inferred([0, gap, DAY, DAY + gap]), None);
        assert_eq!(
            inferred([0, gap, DAY, DAY + gap, DAY + 2 * gap]),
            Some("195".into())
        );
    }

    #[test]
    fn long_regular_gaps_need_six_matches_and_nine_tenths_of_the_sample() {
        let regular = |count: i64, days: i64| (0..=count).map(move |index| index * days * DAY);
        assert_eq!(inferred(regular(5, 2)), None);
        assert_eq!(inferred(regular(6, 2)), Some("2D".into()));
        assert_eq!(inferred(regular(6, 28)), Some("4W".into()));
        assert_eq!(inferred(regular(6, 366)), None);
        let nine = regular(9, 30).chain([301 * DAY]);
        let eight = regular(8, 30).chain([271 * DAY]);
        assert_eq!(inferred(nine), Some("30D".into()));
        assert_eq!(inferred(eight), Some("M".into()));
    }

    #[test]
    fn short_weeks_and_months_have_distinct_evidence() {
        for (days, name) in [
            (7, "W"),
            (21, "3W"),
            (29, "M"),
            (32, "M"),
            (59, "2M"),
            (367, "12M"),
        ] {
            assert_eq!(inferred([0, days * DAY]).as_deref(), Some(name));
        }
        for days in [28, 33, 58, 368, 396] {
            assert_eq!(inferred([0, days * DAY]), None, "{days}");
        }
    }
}

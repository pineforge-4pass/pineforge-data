//! Read the existing download before staging its replacement.
use crate::Row;
use sha2::{Digest, Sha256};
use std::collections::VecDeque;
use std::io::{BufRead, Read};

const HEADER: &str = "timestamp,open,high,low,close,volume\n";
const BAD_HEADER: &str = "option: its first line isn't timestamp,open,high,low,close,volume";

fn grouped(count: u64) -> String {
    let mut digits = count.to_string();
    let mut position = digits.len();
    while position > 3 {
        position -= 3;
        digits.insert(position, ',');
    }
    digits
}

#[derive(Debug)]
pub(crate) struct Source {
    pub(crate) first: i64,
    pub(crate) last: i64,
    pub(crate) bars: u64,
    pub(crate) prefix_bytes: u64,
    pub(crate) overlap_ms: i64,
    pub(crate) overlap: Vec<Row>,
    pub(crate) sha256: String,
}

#[derive(Debug)]
pub(crate) struct Update {
    pub(crate) rows: Vec<Row>,
    pub(crate) added: u64,
    pub(crate) changed: u64,
}

impl Source {
    /// Keep both sets of openings, but only after verifying the market on
    /// the openings they have in common. Absences are not disagreements.
    pub(crate) fn merge(
        &self, fresh: Vec<Row>, market: &str, size: &str, title: &str, output: &str,
    ) -> Result<Update, String> {
        let mut previous = None;
        for row in &fresh {
            if !(self.overlap_ms..=self.last).contains(&row.ms) {
                return Err("option: opening outside the requested overlap".into());
            }
            if previous.is_some_and(|ms| ms >= row.ms) {
                return Err("option: overlap openings must be strictly increasing".into());
            }
            previous = Some(row.ms);
        }
        let received = fresh.len();
        let mut rows = self.overlap.clone();
        // apply records each insertion and each numeric disagreement once,
        // including those where the file's higher volume wins.
        let changes = crate::archive::apply(&mut rows, fresh)?;
        let added = rows.len() - self.overlap.len();
        let common = received - added;
        let same = received - changes.len();
        if same <= common / 2 {
            let total = grouped(self.overlap.len() as u64);
            let same = if same == 0 { "none".into() } else { format!("only {}", grouped(same as u64)) };
            return Err(format!(
                "option: {output} doesn't look like {market} in {size}: {same} of its last \
                 {total} bars are what {title} has. It stays as it is. Name another file, or \
                 load this one anew with --overwrite."
            ));
        }
        let direct = changes.iter().filter(|(_, side)| *side == "interface").count();
        Ok(Update { rows, added: added as u64, changed: (direct - added) as u64 })
    }
}

fn parse_row(line: &[u8]) -> Option<Row> {
    let mut parts = std::str::from_utf8(line).ok()?.split(',');
    let opening = parts.next()?;
    if !opening.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let ms = opening.parse::<i64>().ok()?;
    if ms >= crate::clock::CALENDAR_END {
        return None;
    }
    let mut fields = [const { String::new() }; 5];
    for field in &mut fields {
        let text = parts.next()?;
        crate::value(text).ok()?;
        field.push_str(text);
    }
    if parts.next().is_some() {
        return None;
    }
    Some(Row { ms, fields })
}

pub(crate) fn scan(mut input: impl BufRead, step: i64, anchor: i64) -> Result<Source, String> {
    if step <= 0 {
        return Err("option: expected a positive bar interval".into());
    }
    let slots = (86_400_000 / step).clamp(10, 1000);
    let span = slots.saturating_mul(step);
    let mut tail: VecDeque<(Row, u64)> = VecDeque::new();
    let mut digest = Sha256::new();
    let mut raw = Vec::new();
    let mut first = None;
    let mut last = 0;
    let mut bars = 0_u64;
    let mut offset = 0_u64;
    let mut overlap_ms = 0;
    loop {
        raw.clear();
        let n = (&mut input).take(2048).read_until(b'\n', &mut raw)
            .map_err(|e| format!("io: reading the existing file: {e}"))?;
        if n == 0 {
            break;
        }
        // The header is line 1, and bars counts only complete preceding rows.
        let number = || grouped(bars + 2);
        let invalid = || format!("option: line {} isn't a time and five numbers", number());
        if n == 2048 {
            return Err(if offset == 0 { BAD_HEADER.into() } else { invalid() });
        }
        if raw.ends_with(b"\r\n") {
            return Err("option: another program has saved it with Windows' line ends".into());
        }
        let line = raw.strip_suffix(b"\n")
            .ok_or("option: its last line has no line end, so it may be cut off")?;
        let start = offset;
        // SHA-256 encodes the length in bits, not bytes.
        offset = offset.checked_add(n as u64).filter(|&len| len <= u64::MAX / 8)
            .ok_or("option: the file is too large")?;
        digest.update(&raw);
        if start == 0 {
            if raw != HEADER.as_bytes() {
                return Err(BAD_HEADER.into());
            }
            continue;
        }
        let row = parse_row(line).ok_or_else(invalid)?;
        if row.ms.rem_euclid(step) != anchor.rem_euclid(step) {
            let opening = crate::clock::opening_utc(row.ms);
            let mut time = opening.trim_end_matches(" (UTC)").to_owned();
            if row.ms % 1000 != 0 {
                // opening_utc omits zero seconds; keep the offending fraction.
                if row.ms / 1000 % 60 == 0 {
                    time.push_str(":00");
                }
                time.push_str(&format!(".{:03}", row.ms % 1000));
            }
            return Err(format!(
                "option: line {} begins at {time}, and no bar of {{size}} does", number()
            ));
        }
        if bars != 0 && row.ms <= last {
            return Err(format!("option: line {} isn't later than the line before it", number()));
        }
        last = row.ms;
        let end = last.checked_add(step).ok_or_else(invalid)?;
        overlap_ms = (end - span).max(*first.get_or_insert(last));
        while tail.front().is_some_and(|(old, _)| old.ms < overlap_ms) {
            tail.pop_front();
        }
        tail.push_back((row, start));
        bars += 1; // Bounded by the checked file length.
    }
    if offset == 0 {
        return Err(BAD_HEADER.into());
    }
    let first = first.ok_or("option: the file has no bars")?;
    let prefix_bytes = tail.front().ok_or("option: the file has no bars")?.1;
    Ok(Source {
        first, last, bars, prefix_bytes, overlap_ms,
        overlap: tail.into_iter().map(|(row, _)| row).collect(),
        sha256: format!("{:x}", digest.finalize()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::BufReader;

    fn read(body: &str) -> Result<Source, String> {
        scan(format!("{HEADER}{body}").as_bytes(), 60_000, 0)
    }

    fn merge(source: &Source, fresh: Vec<Row>) -> Result<Update, String> {
        source.merge(fresh, "OKX:XY", "1m", "OKX", "sample.csv")
    }

    #[test]
    fn reports_the_editor_line_and_actual_opening() {
        use std::fmt::Write;
        let mut prefix = HEADER.to_owned();
        for index in 0..1232_i64 {
            writeln!(prefix, "{},1,2,1,1,0", index * 3_600_000).unwrap();
        }
        for (last, reason) in [
            ("0,1,2,1,1,0\n", "line 1,234 isn't later than the line before it"),
            ("not a bar\n", "line 1,234 isn't a time and five numbers"),
            ("4627020000,1,2,1,1,0\n", "line 1,234 begins at 1970-02-23 13:17, and no bar of {size} does"),
        ] {
            let file = format!("{prefix}{last}");
            assert_eq!(scan(file.as_bytes(), 3_600_000, 0).unwrap_err(), format!("option: {reason}"));
        }
    }

    #[test]
    fn refusal_counts_the_files_last_bars_even_if_some_are_missing_today() {
        use std::fmt::Write;
        let mut body = String::new();
        for index in 0..1232_i64 {
            writeln!(body, "{},1,2,1,1,0", index * 60_000).unwrap();
        }
        let source = read(&body).unwrap();
        let mut fresh = source.overlap[..8].to_vec();
        for row in &mut fresh[3..] {
            row.fields[4] = "5".into();
        }
        let err = source.merge(fresh, "BYBIT:XY.P", "1m", "Bybit", "hourly.csv").unwrap_err();
        assert_eq!(err, concat!(
            "option: hourly.csv doesn't look like BYBIT:XY.P in 1m: only 3 of its last 1,000 bars ",
            "are what Bybit has. It stays as it is. Name another file, or load this one anew with --overwrite.",
        ));
    }

    #[test]
    fn append_daily_checks_ten_places_even_when_the_last_bar_changed() {
        let day = 86_400_000_i64;
        let mut csv = HEADER.to_owned();
        for index in 0..12 {
            csv.push_str(&format!("{},1,3,1,2,{}\n", index * day, index + 1));
        }
        let source = scan(csv.as_bytes(), day, 0).unwrap();
        assert_eq!(source.overlap_ms, 2 * day);
        let mut fresh = source.overlap.clone();
        fresh.last_mut().unwrap().fields[4] = "13".into();
        let update = source.merge(fresh, "BYBIT:XY", "1d", "Bybit", "daily.csv").unwrap();
        assert_eq!((update.added, update.changed), (0, 1));
        assert_eq!(update.rows[9].fields[4], "13");
    }

    #[test]
    fn append_requires_a_strict_majority_of_shared_openings() {
        let source = read(concat!(
            "0,1,3,1,2,1\n60000,1,3,1,2,2\n120000,1,3,1,2,3\n",
            "180000,1,3,1,2,4\n240000,1,3,1,2,5\n",
        )).unwrap();
        let mut fresh = source.overlap[..4].to_vec();
        for row in &mut fresh[1..] {
            row.fields[3] = "3".into();
        }
        assert!(merge(&source, fresh.clone()).is_err(), "one still minute shared");
        fresh[1] = source.overlap[1].clone();
        assert!(merge(&source, fresh.clone()).is_err(), "exactly half shared");
        fresh[2] = source.overlap[2].clone();
        let update = merge(&source, fresh).unwrap();
        assert_eq!((update.added, update.changed), (0, 1));
        assert_eq!(update.rows[3].fields[3], "3");
    }

    #[test]
    fn append_never_counts_an_omission_or_thinner_answer_as_a_repair() {
        let source = read(concat!(
            "0,1,3,1,2,4\n60000,1,3,1,2,5\n120000,1,3,1,2,6\n",
            "180000,1,3,1,2,7\n",
        )).unwrap();
        let mut fresh = source.overlap[..3].to_vec();
        fresh[1].fields[4] = "4".into();
        let update = merge(&source, fresh).unwrap();
        assert_eq!((update.added, update.changed), (0, 0));
        assert_eq!(update.rows, source.overlap);
    }

    #[test]
    fn compare_requires_all_five_numbers_not_just_the_opening() {
        let source = read("0,1,3,1,2,4\n60000,1,3,1,2,4\n").unwrap();
        for field in 0..5 {
            let mut fresh = source.overlap.clone();
            for row in &mut fresh {
                row.fields[field].push_str(".0000000000000000000000000001");
            }
            let err = merge(&source, fresh).unwrap_err();
            assert_eq!(err, concat!(
                "option: sample.csv doesn't look like OKX:XY in 1m: none of its last 2 bars ",
                "are what OKX has. It stays as it is. Name another file, or load this one anew with --overwrite.",
            ));
        }
    }

    #[test]
    fn merge_counts_sparse_fills_and_corrections_but_never_deletes() {
        let source = read(concat!(
            "0,1,2,1,1,0\n180000,1,2,1,1,0\n",
            "240000,1,2,1,1,0\n60060000,1,2,1,1,0\n",
        )).unwrap();
        let mut fresh = read(concat!(
            "120000,1,2,1,1,0\n180000,1,2,1,1,0\n240000,1,2,1,1,8\n",
            "300000,1,2,1,1,0\n360000,1,2,1,1,0\n60060000,1.00,2,1,1,0E-2\n",
        )).unwrap().overlap;
        let update = merge(&source, fresh.clone()).unwrap();
        assert_eq!((update.added, update.changed), (3, 1));
        assert_eq!(update.rows[2].fields[4], "8");
        fresh[2].fields[4] = "0".into();
        fresh.pop();
        let update = merge(&source, fresh[1..].to_vec()).unwrap();
        assert_eq!((update.added, update.changed), (2, 0));
        assert_eq!(update.rows.last(), source.overlap.last());
    }

    #[test]
    fn compare_rejects_empty_disjoint_unordered_and_outside_answers() {
        let source = read("60000,1,2,1,1,0\n180000,1,2,1,1,0\n").unwrap();
        for times in [&[][..], &[120000], &[60000, 60000], &[180000, 60000],
                      &[0, 60000], &[60000, 240000]] {
            let fresh: Vec<_> = times.iter().map(|&ms| Row {
                ms, ..source.overlap[0].clone()
            }).collect();
            assert!(merge(&source, fresh).is_err(), "{times:?}");
        }
    }

    #[test]
    fn compare_preserves_spelling_and_all_significant_digits() {
        let source = read("0,1.00,2,1,1,0E-2\n60000,1,2,1,1,9007199254740992\n120000,1,2,1,1,3\n").unwrap();
        let fresh = read("0,1,2.00,10e-1,1.0,0\n60000,1,2,1,1,9007199254740993\n120000,1,2,1,1,3\n").unwrap().overlap;
        let update = merge(&source, fresh).unwrap();
        assert_eq!((update.added, update.changed), (0, 1));
        assert_eq!(update.rows[0], source.overlap[0]);
        assert_eq!(update.rows[1].fields[4], "9007199254740993");
    }

    #[test]
    fn dropped_or_extra_field() {
        for line in ["0,1,2,1,1\n", "0,1,2,1,1,0,3\n"] {
            assert_eq!(read(line).unwrap_err(), "option: line 2 isn't a time and five numbers");
        }
    }

    #[test]
    fn doubled_or_decreasing_opening() {
        for ms in [60_000, 0] {
            let body = format!("60000,1,2,1,1,0\n{ms},1,2,1,1,0\n");
            assert_eq!(read(&body).unwrap_err(), "option: line 3 isn't later than the line before it");
        }
    }

    #[test]
    fn torn_last_line() {
        assert_eq!(read("0,1,2,1,1,0").unwrap_err(), "option: its last line has no line end, so it may be cut off");
    }

    #[test]
    fn wrong_grid_even_in_prefix() {
        for (ms, time) in [(1000, "00:00:01"), (1, "00:00:00.001"), (5040, "00:00:05.040")] {
            let body = format!("{ms},1,2,1,1,0\n90000000,1,2,1,1,0\n");
            assert_eq!(read(&body).unwrap_err(), format!(
                "option: line 2 begins at 1970-01-01 {time}, and no bar of {{size}} does"
            ));
        }
    }

    #[test]
    fn oversized_line_stops_before_eof() {
        let body = format!("{HEADER}0,1,2,1,1,{}", "0".repeat(8192));
        let mut bytes = body.as_bytes();
        let error = scan(&mut bytes, 60_000, 0).expect_err("oversized line accepted");
        assert_eq!(error, "option: line 2 isn't a time and five numbers");
        assert!(bytes.len() >= 6144);
    }

    #[test]
    fn sparse_overlap_has_exact_prefix_and_digest() {
        let prefix = format!("{HEADER}0,1,2,1,1,0\n60000,1,2,1,1,0\n");
        let file = format!("{prefix}180000,1.00,2,1,1,0E-2\n60060000,1,2,1,1,0\n");
        let got = scan(BufReader::with_capacity(3, file.as_bytes()), 60_000, 0).unwrap();
        assert_eq!((got.first, got.last, got.bars), (0, 60_060_000, 4));
        assert_eq!(got.overlap_ms, 120_000);
        assert_eq!(got.prefix_bytes, prefix.len() as u64);
        assert_eq!(got.sha256, format!("{:x}", Sha256::digest(file.as_bytes())));
        assert_eq!(got.overlap.len(), 2);
        assert_eq!(got.overlap[0].ms, 180_000);
        assert_eq!(got.overlap[0].fields, ["1.00", "2", "1", "1", "0E-2"]);
    }

    #[test]
    fn anchored_short_file_and_partial_day() {
        let file = format!("{HEADER}3,1,2,1,1,0\n13,1,2,1,1,0\n");
        let got = scan(file.as_bytes(), 10, -7).unwrap();
        assert_eq!((got.overlap_ms, got.overlap.len()), (3, 2));
        assert_eq!(got.prefix_bytes, HEADER.len() as u64);
        // Even long intervals retain up to ten places.
        let file = format!("{HEADER}0,1,2,1,1,0\n25200000,1,2,1,1,0\n75600000,1,2,1,1,0\n");
        let got = scan(file.as_bytes(), 25_200_000, 0).unwrap();
        assert_eq!((got.overlap_ms, got.overlap.len()), (0, 3));
        let file = format!("{HEADER}0,1,2,1,1,0\n604800000,1,2,1,1,0\n");
        let got = scan(file.as_bytes(), 604_800_000, 0).unwrap();
        assert_eq!((got.overlap_ms, got.overlap.len()), (0, 2));
    }

    #[test]
    fn dense_minute_history_retains_only_the_last_thousand() {
        use std::fmt::Write;
        let mut body = String::new();
        for i in 0_i64..3000 {
            writeln!(body, "{},1,2,1,1,0", i * 60_000).unwrap();
        }
        let got = read(&body).unwrap();
        assert_eq!((got.bars, got.overlap_ms, got.overlap.len()), (3000, 120_000_000, 1000));
        assert_eq!(got.overlap[0].ms, 120_000_000);
        assert_eq!(got.overlap[999].ms, 179_940_000);
    }

    #[test]
    fn bad_headers_endings_and_numeric_fields() {
        for file in ["", "time,o,h,l,c,v\n0,1,2,1,1,0\n"] {
            assert_eq!(scan(file.as_bytes(), 1, 0).unwrap_err(),
                       "option: its first line isn't timestamp,open,high,low,close,volume");
        }
        assert!(scan(HEADER.as_bytes(), 1, 0).is_err());
        let windows = HEADER.replace('\n', "\r\n");
        let reason = "option: another program has saved it with Windows' line ends";
        assert_eq!(scan(windows.as_bytes(), 1, 0).unwrap_err(), reason);
        assert_eq!(read("0,1,2,1,1,0\r\n").unwrap_err(), reason);
        for bad in ["NaN", "1e1025", "1e-1025", "1_0", "", " 1", &"1".repeat(257)] {
            assert_eq!(read(&format!("0,1,2,1,1,{bad}\n")).unwrap_err(),
                       "option: line 2 isn't a time and five numbers");
        }
        for bad in ["-1", "+0", "0.0", "", "9223372036854775808", "9223372036854775807"] {
            assert_eq!(read(&format!("{bad},1,2,1,1,0\n")).unwrap_err(),
                       "option: line 2 isn't a time and five numbers");
        }
    }

    #[test]
    fn interval_and_integer_limits() {
        let file = format!("{HEADER}0,1,2,1,1,0\n");
        for step in [0, -1, i64::MIN] {
            assert!(scan(file.as_bytes(), step, 0).unwrap_err().contains("interval"));
        }
        let got = scan(file.as_bytes(), i64::MAX, 0).unwrap();
        assert_eq!((got.first, got.last, got.overlap_ms), (0, 0, 0));
        let file = format!("{HEADER}{},1,2,1,1,0\n", i64::MAX);
        assert_eq!(scan(file.as_bytes(), 1, i64::MIN).unwrap_err(),
                   "option: line 2 isn't a time and five numbers");
    }
}

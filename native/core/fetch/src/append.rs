//! Read the existing download before staging its replacement.
use crate::Row;
use sha2::{Digest, Sha256};
use std::collections::VecDeque;
use std::io::{BufRead, Read};

const HEADER: &str = "timestamp,open,high,low,close,volume\n";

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

impl Source {
    /// Compare the complete, validated exchange window, excluding later bars.
    /// Returns (new openings, corrected or removed openings).
    pub(crate) fn compare(&self, fresh: &[Row]) -> Result<(u64, u64), String> {
        let mut old = self.overlap.iter().peekable();
        let mut previous = None;
        let mut added = 0;
        let mut unchanged = 0;
        for row in fresh {
            if !(self.overlap_ms..=self.last).contains(&row.ms) {
                return Err("option: opening outside the requested overlap".into());
            }
            if previous.is_some_and(|ms| ms >= row.ms) {
                return Err("option: overlap openings must be strictly increasing".into());
            }
            previous = Some(row.ms);
            while old.next_if(|prior| prior.ms < row.ms).is_some() {}
            let Some(prior) = old.next_if(|prior| prior.ms == row.ms) else {
                added += 1;
                continue;
            };
            let mut same = true;
            for (a, b) in prior.fields.iter().zip(&row.fields) {
                if a != b && crate::value(a)? != crate::value(b)? {
                    same = false;
                    break;
                }
            }
            if same {
                unchanged += 1;
            }
        }
        if unchanged == 0 {
            return Err("option: no bar matches the existing CSV; check the market or bar size".into());
        }
        // Every other old opening was either revised or absent from the answer.
        Ok((added, self.overlap.len() as u64 - unchanged))
    }
}

fn parse_row(line: &str) -> Result<Row, String> {
    let mut parts = line.split(',');
    let opening = parts.next().ok_or("missing opening")?;
    if !opening.bytes().all(|b| b.is_ascii_digit()) {
        return Err("expected a nonnegative integer opening".into());
    }
    let ms = opening.parse::<i64>().map_err(|_| "invalid opening")?;
    let mut fields = [const { String::new() }; 5];
    for field in &mut fields {
        let text = parts.next().ok_or("expected six columns")?;
        crate::value(text)?;
        field.push_str(text);
    }
    if parts.next().is_some() {
        return Err("expected six columns".into());
    }
    Ok(Row { ms, fields })
}

pub(crate) fn scan(mut input: impl BufRead, step: i64, anchor: i64) -> Result<Source, String> {
    if step <= 0 {
        return Err("option: expected a positive grid interval".into());
    }
    // Count complete slots, including the last one even for weekly bars.
    let slots = (86_400_000 / step).clamp(1, 1000);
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
            .map_err(|e| format!("io: reading existing CSV: {e}"))?;
        if n == 0 {
            break;
        }
        if n == 2048 {
            return Err("option: existing CSV line is too long".into());
        }
        if raw.ends_with(b"\r\n") {
            return Err("option: existing CSV has CRLF line endings; expected LF".into());
        }
        let line = raw.strip_suffix(b"\n").ok_or("option: incomplete line in existing CSV")?;
        let start = offset;
        // SHA-256 encodes the length in bits, not bytes.
        offset = offset.checked_add(n as u64).filter(|&len| len <= u64::MAX / 8)
            .ok_or("option: CSV length overflow")?;
        digest.update(&raw);
        if start == 0 {
            if raw != HEADER.as_bytes() {
                return Err("option: existing CSV has the wrong header".into());
            }
            continue;
        }
        let line = std::str::from_utf8(line).map_err(|_| "option: invalid text in existing CSV")?;
        let row = parse_row(line).map_err(|e| format!("option: existing CSV at byte {start}: {e}"))?;
        if row.ms.rem_euclid(step) != anchor.rem_euclid(step) {
            return Err(format!("option: existing CSV opening {} is off-grid", row.ms));
        }
        if bars != 0 && row.ms <= last {
            return Err("option: existing CSV openings must be strictly increasing".into());
        }
        last = row.ms;
        let end = last.checked_add(step).ok_or("option: CSV interval end overflow")?;
        // slots * step is at most a day, or exactly one larger step.
        overlap_ms = (end - slots * step).max(*first.get_or_insert(last));
        while tail.front().is_some_and(|(old, _)| old.ms < overlap_ms) {
            tail.pop_front();
        }
        tail.push_back((row, start));
        bars = bars.checked_add(1).ok_or("option: CSV row count overflow")?;
    }
    let first = first.ok_or("option: existing CSV contains no bars")?;
    let prefix_bytes = tail.front().ok_or("option: missing CSV overlap")?.1;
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

    #[test]
    fn compare_requires_one_whole_bar_not_just_its_opening() {
        let source = read("0,1,3,1,2,4\n60000,1,3,1,2,4\n").unwrap();
        for field in 0..5 {
            let mut fresh = source.overlap.clone();
            for row in &mut fresh {
                row.fields[field].push_str(".0000000000000000000000000001");
            }
            let err = source.compare(&fresh).unwrap_err();
            assert!(err.starts_with("option:") && err.contains("market") && err.contains("size"));
        }
    }

    #[test]
    fn compare_counts_sparse_fills_deletions_and_corrections() {
        let source = read(concat!(
            "0,1,2,1,1,0\n180000,1,2,1,1,0\n",
            "240000,1,2,1,1,0\n60060000,1,2,1,1,0\n",
        )).unwrap();
        let mut fresh = read(concat!(
            "120000,1,2,1,1,0\n240000,1,2,1,1,8\n",
            "300000,1,2,1,1,0\n360000,1,2,1,1,0\n60060000,1.00,2,1,1,0E-2\n",
        )).unwrap().overlap;
        assert_eq!(source.compare(&fresh).unwrap(), (3, 2));
        fresh[1].fields[4] = "0".into();
        fresh.pop();
        assert_eq!(source.compare(&fresh[1..]).unwrap(), (2, 2));
    }

    #[test]
    fn compare_rejects_empty_disjoint_unordered_and_outside_answers() {
        let source = read("60000,1,2,1,1,0\n180000,1,2,1,1,0\n").unwrap();
        for times in [&[][..], &[120000], &[60000, 60000], &[180000, 60000],
                      &[0, 60000], &[60000, 240000]] {
            let fresh: Vec<_> = times.iter().map(|&ms| Row {
                ms, ..source.overlap[0].clone()
            }).collect();
            assert!(source.compare(&fresh).is_err(), "{times:?}");
        }
    }

    #[test]
    fn compare_preserves_spelling_and_all_significant_digits() {
        let source = read("0,1.00,2,1,1,0E-2\n60000,1,2,1,1,9007199254740992\n").unwrap();
        let fresh = read("0,1,2.00,10e-1,1.0,0\n60000,1,2,1,1,9007199254740993\n").unwrap().overlap;
        assert_eq!(source.compare(&fresh).unwrap(), (0, 1));
        assert_eq!(source.compare(&source.overlap).unwrap(), (0, 0));
        assert_eq!(source.overlap[0].fields[0], "1.00");
        assert_eq!(fresh[0].fields[1], "2.00");
    }

    #[test]
    fn dropped_or_extra_field() {
        for line in ["0,1,2,1,1\n", "0,1,2,1,1,0,3\n"] {
            assert!(read(line).unwrap_err().contains("six"));
        }
    }

    #[test]
    fn doubled_or_decreasing_opening() {
        for ms in [60_000, 0] {
            let body = format!("60000,1,2,1,1,0\n{ms},1,2,1,1,0\n");
            assert!(read(&body).unwrap_err().contains("increasing"));
        }
    }

    #[test]
    fn torn_last_line() {
        assert!(read("0,1,2,1,1,0").unwrap_err().contains("incomplete"));
    }

    #[test]
    fn wrong_grid_even_in_prefix() {
        assert!(read("1,1,2,1,1,0\n90000000,1,2,1,1,0\n").unwrap_err().contains("grid"));
    }

    #[test]
    fn oversized_line_stops_before_eof() {
        let body = format!("{HEADER}0,1,2,1,1,{}", "0".repeat(8192));
        let mut bytes = body.as_bytes();
        let error = scan(&mut bytes, 60_000, 0).err().expect("oversized line accepted");
        assert!(error.contains("too long"), "{error}");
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
        // Three complete seven-hour slots fit; a fourth would reach beyond a day.
        let file = format!("{HEADER}0,1,2,1,1,0\n25200000,1,2,1,1,0\n75600000,1,2,1,1,0\n");
        let got = scan(file.as_bytes(), 25_200_000, 0).unwrap();
        assert_eq!((got.overlap_ms, got.overlap.len()), (25_200_000, 2));
        let file = format!("{HEADER}0,1,2,1,1,0\n604800000,1,2,1,1,0\n");
        let got = scan(file.as_bytes(), 604_800_000, 0).unwrap();
        assert_eq!((got.overlap_ms, got.overlap.len()), (604_800_000, 1));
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
        for file in ["", HEADER, "time,o,h,l,c,v\n0,1,2,1,1,0\n"] {
            assert!(scan(file.as_bytes(), 1, 0).unwrap_err().starts_with("option:"));
        }
        let windows = HEADER.replace('\n', "\r\n");
        assert!(scan(windows.as_bytes(), 1, 0).unwrap_err().contains("CRLF"));
        assert!(read("0,1,2,1,1,0\r\n").unwrap_err().contains("CRLF"));
        for bad in ["NaN", "1e1025", "1e-1025", "1_0", "", " 1", &"1".repeat(257)] {
            assert!(read(&format!("0,1,2,1,1,{bad}\n")).unwrap_err().contains("decimal"));
        }
        for bad in ["-1", "+0", "0.0", "", "9223372036854775808"] {
            assert!(read(&format!("{bad},1,2,1,1,0\n")).unwrap_err().contains("opening"));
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
        assert!(scan(file.as_bytes(), 1, i64::MIN).unwrap_err().contains("overflow"));
    }
}

//! Read the existing download before staging its replacement.
use crate::Row;
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, VecDeque};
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
    /// How far apart its bars lie, where that is longer than the size asked for.
    pub(crate) longer: Option<String>,
}

#[derive(Debug)]
pub(crate) struct Update {
    pub(crate) rows: Vec<Row>,
    pub(crate) added: u64,
    pub(crate) changed: u64,
}

/// Fewer bars can keep a longer distance by chance, in a market that is seldom traded.
const ENOUGH: u64 = 20;

fn common_distance(mut a: i64, mut b: i64) -> i64 {
    while b != 0 {
        (a, b) = (b, a % b);
    }
    a
}

fn spoken(ms: i64) -> String {
    let (unit, name) = [(86_400_000, "day"), (3_600_000, "hour"), (60_000, "minute")]
        .into_iter().find(|(unit, _)| ms % unit == 0).unwrap_or((1000, "second"));
    let count = ms / unit;
    format!("{count} {name}{}", if count == 1 { "" } else { "s" })
}

fn traded(row: &Row) -> bool {
    !crate::archive::zero(&row.fields[4])
}

/// Whether two bars of one moment have any of the four prices in common.
fn related(own: &Row, other: &Row) -> Result<bool, String> {
    for (one, two) in own.fields[..4].iter().zip(&other.fields) {
        if crate::value(one)? == crate::value(two)? {
            return Ok(true);
        }
    }
    Ok(false)
}

impl Source {
    /// Keep both sets of openings, but only after verifying the market and
    /// the size on them. A bar that only the exchange has says nothing by
    /// itself: it can have filled in a pause later.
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
        let received: BTreeSet<i64> = fresh.iter().map(|row| row.ms).collect();
        let here: BTreeSet<i64> = self.overlap.iter().map(|row| row.ms).collect();
        let busy_here: BTreeSet<i64> = self.overlap.iter().filter(|row| traded(row)).map(|row| row.ms).collect();
        let busy_there = fresh.iter().filter(|row| traded(row) && here.contains(&row.ms)).count();
        // A single bar needs one price in common: a trade that came late
        // changes some of them, another market has none of them.
        let stranger = match self.overlap.as_slice() {
            [own] if traded(own) => match fresh.iter().find(|row| row.ms == own.ms) {
                Some(row) => !related(own, row)?,
                None => true,
            },
            _ => false,
        };
        let mut rows = self.overlap.clone();
        // apply records each insertion and each numeric disagreement once,
        // including those where the file's higher volume wins.
        let changes = crate::archive::apply(&mut rows, fresh)?;
        let differs: BTreeSet<i64> = changes.iter().map(|&(ms, _)| ms).collect();
        let same: BTreeSet<i64> = received.difference(&differs).copied().collect();
        let (last, added) = (self.overlap.len(), rows.len() - self.overlap.len());
        // A bar without a trade proves nothing: it looks alike in every size
        // and in every market that stands at this price, and what was traded
        // in it can be filled in later. So the file's own bars with a trade
        // judge, and half of them have to be the same. With fewer than two of
        // them all bars judge, and the exchange may have no two with a trade,
        // unless the file's only one is among them.
        let (judges, kind) = if busy_here.len() > 1 { (&busy_here, " with a trade") } else { (&here, "") };
        let (all, alike) = (judges.len(), judges.intersection(&same).count());
        let strange = busy_here.len() < 2 && busy_here.is_disjoint(&same) && busy_there > 1;
        // One bar that differs never refuses a file: a trade that came late
        // would shut the file of a quiet market for good.
        let doubtful = |all: usize, same: usize| 2 * same < all && all > same + 1;
        let total = |count: usize| grouped(count as u64);
        // Between bars of five minutes the exchange has four minutes that the
        // file lacks. Only where the file's own distances leave its size open
        // does that count, or a pause filled in later would shut it for good.
        let open = self.longer.is_some() || self.bars < ENOUGH;
        let doubt = if open && added > 0 && doubtful(last + added, same.len()) {
            Some(match &self.longer {
                Some(distance) => format!("it has bars of {distance}"),
                None => format!("{title} has {} more bar{} between its last {}", total(added),
                                if added == 1 { "" } else { "s" }, total(last)),
            })
        } else if doubtful(all, alike) {
            let count = if alike == 0 { "none".into() } else { format!("only {}", total(alike)) };
            let are = if alike == 0 { "is" } else { "are" };
            Some(format!("{count} of its last {} bars{kind} {are} what {title} has", total(all)))
        } else if stranger {
            Some(format!("its last bar isn't what {title} has"))
        } else if strange {
            Some(format!("{title} has {} bars with a trade where this file has {}", total(busy_there),
                         if busy_here.is_empty() { "none" } else { "one" }))
        } else {
            None
        };
        if let Some(doubt) = doubt {
            return Err(format!(
                "option: {output} doesn't look like {market} in {size}: {doubt}. It stays as it \
                 is. Name another file, or load this one anew with --overwrite."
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
    let mut distance = 0;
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
            if raw.starts_with(b"\xef\xbb\xbf") {
                return Err("option: an editor has put an invisible mark (BOM) in front of its first \
                            line. Save it as UTF-8 without that mark".into());
            }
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
        if bars != 0 {
            distance = common_distance(distance, row.ms - last);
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
    let longer = (bars >= ENOUGH && distance > step).then(|| spoken(distance));
    let prefix_bytes = tail.front().ok_or("option: the file has no bars")?.1;
    Ok(Source {
        first, last, bars, prefix_bytes, overlap_ms,
        overlap: tail.into_iter().map(|(row, _)| row).collect(),
        sha256: format!("{:x}", digest.finalize()),
        longer,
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
    fn append_requires_at_least_half_of_the_files_last_bars_with_a_trade() {
        let source = read(concat!(
            "0,1,3,1,2,1\n60000,1,3,1,2,2\n120000,1,3,1,2,3\n",
            "180000,1,3,1,2,4\n240000,1,3,1,2,5\n",
        )).unwrap();
        let mut fresh = source.overlap[..4].to_vec();
        for row in &mut fresh[1..] {
            row.fields[3] = "3".into();
        }
        assert!(merge(&source, fresh.clone()).is_err(), "one of five is the same");
        fresh[1] = source.overlap[1].clone();
        assert!(merge(&source, fresh.clone()).is_err(), "two of five are the same");
        fresh[2] = source.overlap[2].clone();
        let update = merge(&source, fresh).unwrap();
        assert_eq!((update.added, update.changed), (0, 1));
        assert_eq!(update.rows[3].fields[3], "3");
    }

    fn bars(openings: impl IntoIterator<Item = i64>, trade: impl Fn(i64) -> i64) -> String {
        openings.into_iter().map(|ms| format!("{ms},7,7,7,7,{}\n", trade(ms))).collect()
    }

    #[test]
    fn a_file_of_longer_bars_is_told_by_the_distance_between_them() {
        for (distance, words) in [(300_000, "5 minutes"), (3_600_000, "1 hour"), (43_200_000, "12 hours")] {
            // Nothing was traded, so each long bar looks like the minute that it begins with.
            let source = read(&bars((0..40).map(|n| n * distance), |_| 0)).unwrap();
            let minutes = |first: i64| read(&bars((first..=39 * distance / 60_000).map(|n| n * 60_000), |_| 0))
                .unwrap().overlap;
            let err = merge(&source, minutes(source.overlap_ms / 60_000)).unwrap_err();
            assert_eq!(err, format!(
                "option: sample.csv doesn't look like OKX:XY in 1m: it has bars of {words}. It stays \
                 as it is. Name another file, or load this one anew with --overwrite."
            ));
            // A robot can be the only one that trades there, always at the same minute.
            assert_eq!(merge(&source, source.overlap.clone()).unwrap().added, 0);
        }
    }

    #[test]
    fn a_pause_that_the_exchange_fills_in_later_never_shuts_the_file() {
        let whole = read(&bars((0..5000).map(|n| n * 60_000), |_| 7)).unwrap();
        let paused = read(&bars((0..5000).filter(|n| !(4100..4900).contains(n)).map(|n| n * 60_000), |_| 7)).unwrap();
        assert_eq!(paused.overlap.len(), 200);
        assert_eq!(merge(&paused, whole.overlap.clone()).unwrap().added, 800);
    }

    #[test]
    fn what_the_exchange_has_between_the_files_bars_counts_against_it() {
        // Nothing was traded, so each bar of five minutes looks like the minute that it begins with.
        let source = read(&bars((0..12).map(|n| n * 300_000), |_| 0)).unwrap();
        let minutes = read(&bars((0..56).map(|n| n * 60_000), |_| 0)).unwrap().overlap;
        assert_eq!(merge(&source, minutes).unwrap_err(), concat!(
            "option: sample.csv doesn't look like OKX:XY in 1m: OKX has 44 more bars between its last 12. ",
            "It stays as it is. Name another file, or load this one anew with --overwrite.",
        ));
        let other = read("0,8,8,8,8,1\n60000,8,8,8,8,1\n120000,8,8,8,8,1\n").unwrap().overlap;
        let err = merge(&read("0,7,7,7,7,1\n120000,7,7,7,7,1\n").unwrap(), other).unwrap_err();
        assert!(err.contains(": OKX has 1 more bar between its last 2. It stays"), "{err}");
    }

    #[test]
    fn bars_without_a_trade_do_not_vouch_for_a_market() {
        let here = read(&bars((0..300).map(|n| n * 60_000), |ms| i64::from(ms % 1_800_000 == 0))).unwrap();
        let answer = |first: i64, count: i64| {
            let volume = |ms: i64| i64::from((ms - first) % 1_800_000 == 0 && ms < first + count * 1_800_000);
            read(&bars((0..300).map(|n| n * 60_000), volume)).unwrap().overlap
        };
        for (other, words) in [
            (answer(60_000, 10), "none of its last 10 bars with a trade is what OKX has"),
            (answer(0, 4), "only 4 of its last 10 bars with a trade are what OKX has"),
        ] {
            assert_eq!(merge(&here, other).unwrap_err(), format!(
                "option: sample.csv doesn't look like OKX:XY in 1m: {words}. It stays as it is. \
                 Name another file, or load this one anew with --overwrite."
            ));
        }
        assert_eq!(merge(&here, answer(0, 5)).unwrap().added, 0);
        let err = merge(&read(&bars((0..300).map(|n| n * 60_000), |_| 0)).unwrap(), answer(0, 2)).unwrap_err();
        assert!(err.contains(": OKX has 2 bars with a trade where this file has none. It stays"), "{err}");
    }

    #[test]
    fn trades_that_an_exchange_fills_in_later_never_shut_the_file() {
        // It was down for ten hours of a busy market, and of a quiet one, and wrote minutes without a trade.
        for every in [1, 40] {
            let normal = |n: i64| i64::from(n % every == 0);
            let minutes = |down: bool| read(&bars((0..1000).map(|n| n * 60_000), |ms| {
                let n = ms / 60_000;
                if !(300..900).contains(&n) { normal(n) } else if down { 0 } else { 5 }
            })).unwrap();
            let update = merge(&minutes(true), minutes(false).overlap).unwrap();
            assert_eq!((update.added, update.changed), (0, 600));
        }
        // One trade in a thousand minutes that is the same at the exchange is enough to know the market.
        let still = |more: i64| read(&bars((0..1000).map(|n| n * 60_000), |ms| {
            i64::from(ms == 60_000 || (1..=more).contains(&(ms / 6_000_000)) && ms % 6_000_000 == 0)
        })).unwrap();
        assert_eq!(merge(&still(0), still(9).overlap).unwrap().changed, 9);
        let mut other = still(9).overlap;
        other[1].fields[4] = "4".into();
        let err = merge(&still(0), other).unwrap_err();
        assert!(err.contains(": OKX has 10 bars with a trade where this file has one. It stays"), "{err}");
    }

    #[test]
    fn a_trade_that_came_late_never_shuts_the_file_of_a_quiet_market() {
        // Its last thousand minutes have no trade, one, or two; then one of them gets another.
        for busy in [&[][..], &[600_000], &[600_000, 1_200_000]] {
            let volume = |late: i64| move |ms: i64| i64::from(busy.contains(&ms)) + late * i64::from(ms == 600_000);
            let minutes = |late| read(&bars((0..1000).map(|n| n * 60_000), volume(late))).unwrap();
            let update = merge(&minutes(0), minutes(3).overlap).unwrap();
            assert_eq!((update.added, update.changed), (0, 1), "{busy:?}");
            assert_eq!(merge(&minutes(3), minutes(0).overlap).unwrap().changed, 0, "the fuller bar stays");
        }
        // Nor does it shut a file that has only this one bar yet.
        let update = merge(&read("0,1,2,1,1,4\n").unwrap(), read("0,1,3,1,1,5\n").unwrap().overlap).unwrap();
        assert_eq!((update.added, update.changed), (0, 1));
    }

    #[test]
    fn a_single_bar_needs_one_price_in_common_with_the_exchanges() {
        let own = read("0,10,12,9,11,4\n").unwrap();
        for late in ["0,10,13,8,12,5\n", "0,8,13,7,11.0,5\n", "0,8,12,7,9,5\n", "0,10.00,12,9,11,4\n"] {
            assert!(merge(&own, read(late).unwrap().overlap).is_ok(), "{late}");
        }
        // Another market, and one that has nothing at this moment: of a coin that hardly
        // anybody trades, a file of five minutes has a bar where the minutes have none.
        for other in [read("0,100,120,90,110,4\n").unwrap().overlap, Vec::new()] {
            assert_eq!(merge(&own, other).unwrap_err(), concat!(
                "option: sample.csv doesn't look like OKX:XY in 1m: its last bar isn't what OKX has. ",
                "It stays as it is. Name another file, or load this one anew with --overwrite.",
            ));
        }
        // Without a trade it proves nothing.
        let still = read("0,10,10,10,10,0\n").unwrap();
        assert!(merge(&still, read("0,11,11,11,11,3\n").unwrap().overlap).is_ok());
    }

    #[test]
    fn append_never_counts_an_omission_or_thinner_answer_as_a_repair() {
        let source = read(concat!(
            "0,1,3,1,2,4\n60000,1,3,1,2,5\n120000,1,3,1,2,6\n",
            "180000,1,3,1,2,7\n240000,1,3,1,2,8\n",
        )).unwrap();
        let mut fresh = source.overlap[..4].to_vec();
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
                "option: sample.csv doesn't look like OKX:XY in 1m: none of its last 2 bars with a trade ",
                "is what OKX has. It stays as it is. Name another file, or load this one anew with --overwrite.",
            ));
        }
    }

    #[test]
    fn merge_counts_sparse_fills_and_corrections_but_never_deletes() {
        let traded = "420000,1,2,1,1,3\n480000,1,2,1,1,3\n540000,1,2,1,1,3\n600000,1,2,1,1,3\n";
        let source = read(&format!(
            "0,1,2,1,1,0\n180000,1,2,1,1,0\n240000,1,2,1,1,0\n{traded}60060000,1,2,1,1,0\n",
        )).unwrap();
        let mut fresh = read(&format!(
            "120000,1,2,1,1,0\n180000,1,2,1,1,0\n240000,1,2,1,1,8\n\
             300000,1,2,1,1,0\n360000,1,2,1,1,0\n{traded}60060000,1.00,2,1,1,0E-2\n",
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
        assert_eq!(scan(format!("\u{feff}{HEADER}0,1,2,1,1,0\n").as_bytes(), 1, 0).unwrap_err(),
                   "option: an editor has put an invisible mark (BOM) in front of its first line. \
                    Save it as UTF-8 without that mark");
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

//! A valid archive checksum says nothing about pauses in the exchange's feed.
#[cfg(any(feature = "python", test))]
use crate::{value, Row};

// The decoder and ordered() have already validated the decimal token.
pub(crate) fn zero(volume: &str) -> bool {
    !volume.bytes().take_while(|b| !matches!(b, b'e' | b'E'))
        .any(|b| matches!(b, b'1'..=b'9'))
}

#[cfg(any(feature = "python", test))]
pub(crate) const HOUR: i64 = 3_600_000;

#[cfg(any(feature = "python", test))]
fn matches_hour(rows: &[Row], hour: &Row) -> Result<bool, String> {
    let Some(first) = rows.first() else { return Ok(false) };
    let mut high = value(&first.fields[1])?;
    let mut low = value(&first.fields[2])?;
    let mut volume = bigdecimal::BigDecimal::default();
    for row in rows {
        high = high.max(value(&row.fields[1])?);
        low = low.min(value(&row.fields[2])?);
        volume += value(&row.fields[4])?;
    }
    Ok(volume == value(&hour.fields[4])?
        && high == value(&hour.fields[1])?
        && low == value(&hour.fields[2])?
        && value(&first.fields[0])? == value(&hour.fields[0])?
        && value(&rows[rows.len()-1].fields[3])? == value(&hour.fields[3])?)
}

/// Both inputs have been checked on their own grids. A missing reference
/// hour is not evidence that the smaller bars are correct or absent.
#[cfg(any(feature = "python", test))]
pub(crate) fn windows(
    mut rows: &[Row], hours: &[Row], a: i64, b: i64, step: i64,
) -> Result<Vec<(i64, i64)>, String> {
    let mut result: Vec<(i64, i64)> = Vec::new();
    for left in (a..b).step_by(HOUR as usize) {
        let right = left + HOUR;
        let (part, rest) = rows.split_at(rows.partition_point(|row| row.ms < right));
        rows = rest;
        if let Ok(i) = hours.binary_search_by_key(&left, |hour| hour.ms) {
            if part.len() as i64 == HOUR / step && matches_hour(part, &hours[i])? {
                continue;
            }
        }
        if let Some(last) = result.last_mut().filter(|last| last.1 == left) {
            last.1 = right;
        } else {
            result.push((left, right));
        }
    }
    Ok(result)
}

#[cfg(any(feature = "python", test))]
pub(crate) type Changes = Vec<(i64, &'static str)>;

#[cfg(any(feature = "python", test))]
pub(crate) fn apply(rows: &mut Vec<Row>, live: Vec<Row>) -> Result<Changes, String> {
    let mut recovered = Vec::new();
    let mut changed = Vec::new();
    for bar in live {
        if let Ok(index) = rows.binary_search_by_key(&bar.ms, |row| row.ms) {
            // Prefer the fuller bar. On equal volume the archive can still
            // carry an old opening price across a gap; trust direct prices.
            let old = &rows[index].fields;
            if bar.fields == *old {
                continue;
            }
            let order = value(&bar.fields[4])?.cmp(&value(&old[4])?);
            if order.is_lt() {
                changed.push((bar.ms, "archive"));
                continue;
            }
            if order.is_eq() {
                let mut changed_price = false;
                for (x, y) in bar.fields[..4].iter().zip(old) {
                    changed_price |= x != y && value(x)? != value(y)?;
                }
                if !changed_price {
                    // A change in decimal spelling alone is not a repair.
                    continue;
                }
            }
            changed.push((bar.ms, "interface"));
            rows[index] = bar;
        } else {
            // A later gap request may no longer return this opening.
            changed.push((bar.ms, "interface"));
            recovered.push(bar);
        }
    }
    if !recovered.is_empty() {
        rows.extend(recovered);
        rows.sort_unstable_by_key(|row| row.ms);
    }
    Ok(changed)
}

#[cfg(any(feature = "python", test))]
pub(crate) fn record(
    ranges: &mut Vec<serde_json::Value>,
    changes: impl IntoIterator<Item = (i64, &'static str)>,
    step: i64,
) {
    use serde_json::json;
    const DAY: i64 = 86_400_000;
    for (ms, source) in changes {
        if let Some(last) = ranges.last_mut() {
            if last[3] == source && last[1] == ms - step
                && ms.div_euclid(DAY) == (ms - step).div_euclid(DAY)
            {
                if let Some(count) = last[2].as_u64().and_then(|n| n.checked_add(1)) {
                    last[1] = json!(ms);
                    last[2] = json!(count);
                    continue;
                }
            }
        }
        ranges.push(json!([ms, ms, 1, source]));
    }
}

/// Compare the winners, not the archive alone. Missing references count in
/// hours; when an hour is thin we cannot identify which of its bars lost trades.
#[cfg(any(feature = "python", test))]
pub(crate) fn audit(
    mut rows: &[Row], hours: &[Row], a: i64, b: i64, step: i64,
    doubts: &mut Vec<serde_json::Value>,
) -> Result<(), String> {
    for left in (a..b).step_by(HOUR as usize) {
        let (part, rest) = rows.split_at(rows.partition_point(|row| row.ms < left + HOUR));
        rows = rest;
        let Ok(i) = hours.binary_search_by_key(&left, |hour| hour.ms) else {
            record(doubts, [(left, "uncompared")], HOUR);
            continue;
        };
        let mut volume = bigdecimal::BigDecimal::default();
        for row in part {
            volume += value(&row.fields[4])?;
        }
        if volume * 100 < value(&hours[i].fields[4])? * 99 {
            record(doubts, part.iter().map(|row| (row.ms, "thin")), step);
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEADER: &str = "open_time,open,high,low,close,volume,close_time,quote_volume,count,\
                          taker_buy_volume,taker_buy_quote_volume,ignore\n";

    fn binance_archive(csv: &str) -> Result<Vec<Row>, String> {
        use std::io::{Cursor, Write};
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        zip.start_file("bars.csv", zip::write::SimpleFileOptions::default()).unwrap();
        zip.write_all(csv.as_bytes()).unwrap();
        let bytes = zip.finish().unwrap().into_inner();
        crate::decode::decode(&bytes, &serde_json::json!({
            "format":"zip_csv", "columns":[0,1,2,3,4,5], "width":12, "unit":"auto", "skip":"auto",
            "header":["open_time", "open", "high", "low", "close", "volume"]
        }))
    }

    #[test]
    fn binance_archive_and_direct_comparison_keep_unusual_decimals() {
        let a = 1_800_000_000_000;
        let b = a + HOUR;
        let csv = format!("{HEADER}{a},0.00,2,-1,3.500,-4.00,1800003599999,0,0,0,0,0\n");
        let archived = binance_archive(&csv).unwrap();
        let mut rows = crate::checked_page(archived, true, a, b, HOUR, 0, b).unwrap().unwrap();
        assert_eq!(rows, [Row {
            ms: a,
            fields: ["0.00", "2", "-1", "3.500", "-4.00"].map(String::from),
        }]);

        let direct = crate::decode::decode(
            br#"[[1800000000000,"0","2","-1","3.5010","-4",1800003599999,"0",0,"0","0","0"]]"#,
            &serde_json::json!({"format":"json", "columns":[0,1,2,3,4,5], "width":12, "unit":"ms"}),
        ).unwrap();
        let direct = crate::checked_page(direct, false, a, b, HOUR, 0, b).unwrap().unwrap();
        assert_eq!(windows(&rows, &direct, a, b, HOUR).unwrap(), [(a, b)]);
        assert_eq!(apply(&mut rows, direct).unwrap(), [(a, "interface")]);
        assert_eq!(rows[0].fields, ["0", "2", "-1", "3.5010", "-4"]);
    }

    #[test]
    fn binance_archive_rejects_malformed_rows_and_mislabeled_columns() {
        let row = "1800000000000,2.1,3,2,2.5,4,1800003599999,0,0,0,0,0\n";
        assert_eq!(binance_archive(row).unwrap().len(), 1);
        for malformed in [
            row.replace("2.5", "2e-"),
            row.replace(",4,", ",,"),
            row.replace(",4,", ","),
        ] {
            assert!(binance_archive(&malformed).is_err(), "{malformed}");
        }
        let swapped = HEADER.replace("high,low", "low,high");
        assert!(binance_archive(&format!("{swapped}{row}")).is_err());
    }

    fn month(n: i64, zeros: &[i64]) -> Vec<Row> {
        (0..n).map(|i| Row {
            ms: 100 + i * 10,
            fields: ["1", "3", "1", "2", if zeros.contains(&i) { "-0e8" } else { "1e-400" }]
                .map(String::from),
        }).collect()
    }

    #[test]
    fn compare_hours_exactly_and_group_only_touching_differences() {
        let mut rows = month(24, &[0, 1, 2, 3]);
        for (i, row) in rows.iter_mut().enumerate() {
            row.ms = i as i64 * 900_000;
        }
        let mut hours = month(6, &[]);
        for (i, row) in hours.iter_mut().enumerate() {
            row.ms = i as i64 * 3_600_000;
            row.fields[4] = if i == 0 { "0" } else { "4.00e-400" }.into();
        }
        rows[4].fields[4] = "0.999999999999999999e-400".into();
        rows[10].fields[1] = "4".into();
        rows.remove(16);
        hours.pop();
        assert_eq!(windows(&rows, &hours, 0, 21_600_000, 900_000).unwrap(),
                   [(3_600_000, 10_800_000), (14_400_000, 21_600_000)]);
    }

    #[test]
    fn audit_reports_strict_shortfalls_and_counts_absent_hours_separately() {
        let mut rows = month(6, &[]);
        for (i, row) in rows.iter_mut().enumerate() {
            row.ms = i as i64 * HOUR / 2;
            row.fields[4] = "49.5".into();
        }
        rows[3].fields[4] = "49.4999999999999999999999".into();
        let mut hours = vec![rows[0].clone(), rows[2].clone()];
        for hour in &mut hours {
            hour.fields[4] = "100".into();
        }
        let mut doubts = vec![];
        audit(&rows, &hours, 0, 3 * HOUR, HOUR / 2, &mut doubts).unwrap();
        assert_eq!(doubts, [
            serde_json::json!([HOUR, HOUR + HOUR / 2, 2, "thin"]),
            serde_json::json!([2 * HOUR, 2 * HOUR, 1, "uncompared"]),
        ]);
    }

    #[test]
    fn split_sources_at_midnight_and_prefer_direct_prices_on_volume_ties() {
        let mut rows = month(6, &[]);
        for (i, row) in rows.iter_mut().enumerate() {
            row.ms = 86_400_000 + (i as i64 - 1) * 60_000;
        }
        let mut live = rows.clone();
        for bar in &mut live[..3] {
            bar.fields[4] = "2e-400".into();
        }
        live[3].fields[4] = "1.000e-400".into();
        live[4].fields[3] = "2.5".into();
        live[5].fields[4] = "0".into();
        rows.remove(1);
        let mut ranges = Vec::new();
        record(&mut ranges, apply(&mut rows, live).unwrap(), 60_000);
        assert_eq!(rows[3].fields[4], "1e-400");
        assert_eq!(rows[4].fields[3], "2.5");
        assert_eq!(ranges, [
            serde_json::json!([86_340_000,86_340_000,1,"interface"]),
            serde_json::json!([86_400_000,86_460_000,2,"interface"]),
            serde_json::json!([86_580_000,86_580_000,1,"interface"]),
            serde_json::json!([86_640_000,86_640_000,1,"archive"]),
        ]);
    }

    #[test]
    fn first_direct_reply_recovers_a_missing_opening_beside_a_cut_bar() {
        let complete = month(201, &[]);
        let mut rows = month(201, &[100]);
        rows.remove(101);
        apply(&mut rows, complete[99..102].to_vec()).unwrap();
        assert_eq!(rows.len(), complete.len());
        assert_eq!(rows, complete);
    }

    #[test]
    fn prefer_more_volume_not_merely_positive_volume() {
        let mut rows = month(3, &[]);
        let mut fresh = rows.clone();
        for (i, v) in ["9e-401", "1.00e-400", "1.00000000000000000001e-400"].iter().enumerate() {
            fresh[i].fields[4] = v.to_string();
            fresh[i].fields[3] = "2.5".into();
        }
        let expected = [rows[0].clone(), fresh[1].clone(), fresh[2].clone()];
        apply(&mut rows, fresh).unwrap();
        assert_eq!(rows, expected);
    }

    #[test]
    fn restore_both_neighbours_and_trades_but_keep_real_still_bars() {
        let mut rows = month(1200, &[2, 3, 4]);
        let original = rows.clone();
        let mut live = month(6, &[3, 5])[1..].to_vec();
        for row in &mut live {
            row.fields[3] = "2.75".into();
            if !zero(&row.fields[4]) {
                row.fields[4] = "2e-400".into();
            }
        }
        apply(&mut rows, live).unwrap();
        for i in [1, 2, 4] {
            assert_eq!(rows[i].fields[3], "2.75");
            assert_eq!(rows[i].fields[4], "2e-400");
        }
        assert_eq!(rows[3].fields[3], "2.75");
        assert!(zero(&rows[3].fields[4]));
        for i in [0, 5, 6] {
            assert_eq!(rows[i], original[i]);
        }
    }
}

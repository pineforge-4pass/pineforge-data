//! Shared checks for closed, fixed-interval candles. Network and exchange
//! metadata are separate from the ordered page and coverage checks.

#[cfg(any(feature = "python", test))]
mod append;
mod archive;
pub mod checksum;
#[cfg(any(feature = "python", test))]
mod clock;
pub mod decode;
pub mod market;
pub mod pace;
#[cfg(feature = "python")]
mod python;
#[cfg(feature = "python")]
pub use python::register;
pub mod store;

use bigdecimal::{BigDecimal, Zero};

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Row {
    pub ms: i64,
    /// Open, high, low, close, volume in their original decimal spelling.
    pub fields: [String; 5],
}

pub type Coverage = (Vec<Row>, Vec<(i64, i64)>);

fn value(text: &str) -> Result<BigDecimal, String> {
    if text.len() > 256 || !decode::decimal(text) {
        return Err("invalid decimal field".into());
    }
    if let Some((_, exponent)) = text.split_once(['e', 'E']) {
        if !matches!(exponent.parse::<i32>(), Ok(-1024..=1024)) {
            return Err("decimal exponent out of bounds".into());
        }
    }
    text.parse().map_err(|_| "invalid decimal field".into())
}

/// Gaps are unconfirmed half-open ranges. Only a second successful request
/// can show that a gap contains no trades. Never count future bars as gaps.
pub fn ordered(
    mut rows: Vec<Row>,
    a: i64,
    b: i64,
    step_ms: i64,
    anchor_ms: i64,
    date_ms: i64,
) -> Result<Coverage, String> {
    let offset = |ms: i64| (i128::from(ms) - i128::from(anchor_ms)).rem_euclid(i128::from(step_ms));
    if step_ms <= 0 || a > b || offset(a) != 0 || offset(b) != 0 {
        return Err("invalid interval or grid".into());
    }
    let end = (i128::from(date_ms) - offset(date_ms)).clamp(i128::from(a), i128::from(b)) as i64;
    rows.retain(|r| (a..end).contains(&r.ms));
    rows.sort_by_key(|r| r.ms);
    let mut kept = Vec::with_capacity(rows.len());
    let mut gaps = Vec::new();
    let mut next = a;
    let mut previous = None;
    for row in rows {
        if offset(row.ms) != 0 {
            return Err(format!("off-grid candle at {}", row.ms));
        }
        let numbers = row.fields.each_ref().map(|s| value(s));
        let [o, h, l, c, v] = numbers;
        let prices = [o?, h?, l?, c?, v?];
        let [o, h, l, c, v] = &prices;
        if l <= &BigDecimal::zero() || v < &BigDecimal::zero() || o < l || c < l || o > h || c > h {
            return Err(format!("invalid OHLCV at {}", row.ms));
        }
        if row.ms < next {
            if previous.as_ref() != Some(&prices) {
                return Err(format!("conflicting candles at {}", row.ms));
            }
            continue;
        }
        if next < row.ms {
            gaps.push((next, row.ms));
        }
        // Aligned rows below end have room for one complete step.
        next = row.ms + step_ms;
        previous = Some(prices);
        kept.push(row);
    }
    if next < end {
        gaps.push((next, end));
    }
    Ok((kept, gaps))
}

#[cfg(any(feature = "python", test))]
fn checked_page(
    rows: Vec<Row>,
    archive: bool,
    a: i64,
    b: i64,
    step: i64,
    anchor: i64,
    date: i64,
) -> Result<Option<Vec<Row>>, String> {
    // A whole archive can carry a shifted exchange clock after an outage.
    // Discard it as a unit: the direct plan supplies even the aligned prefix.
    if archive && step > 0 && rows.iter().any(|row| {
        row.ms.rem_euclid(step) != anchor.rem_euclid(step)
    }) {
        return Ok(None);
    }
    ordered(rows, a, b, step, anchor, date).map(|(rows, _)| Some(rows))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exclude_unfinished_rows_and_find_the_unanswered_middle() {
        let make = |ms| Row {
            ms,
            fields: ["10", "11", "8", "9", "0.0010"].map(String::from),
        };
        let rows = vec![make(180_000), make(120_000), make(0), make(0)];
        let (rows, gaps) = ordered(rows, 0, 240_000, 60_000, 0, 239_999).unwrap();
        assert_eq!(rows, [make(0), make(120_000)]);
        assert_eq!(gaps, [(60_000, 120_000)]);
    }

    #[test]
    fn conflicts_do_not_round_away() {
        let one = Row {
            ms: 0,
            fields: ["1", "2", "1", "1.000000000000000001", "2"].map(String::from),
        };
        let mut other = one.clone();
        other.fields[3] = "1.000000000000000002".into();
        assert!(ordered(vec![one.clone(), other], 0, 60_000, 60_000, 0, 60_000).is_err());
        let mut inverted = one;
        inverted.fields[1] = "1".into();
        assert!(ordered(vec![inverted], 0, 60_000, 60_000, 0, 60_000).is_err());
    }

    #[test]
    fn anchored_grid_keeps_first_spelling_and_only_closed_gaps() {
        let make = |ms, close: &str| Row {
            ms,
            fields: ["1", "2", "1", close, "0"].map(String::from),
        };
        let first = make(3, "1.2500");
        let rows = vec![make(-17, "1"), first.clone(), make(3, "125e-2"), make(33, "1")];
        let (kept, gaps) = ordered(rows, -7, 33, 10, 3, 28).unwrap();
        assert_eq!(kept, [first]);
        assert_eq!(gaps, [(-7, 3), (13, 23)]);
        assert!(ordered(vec![make(4, "1")], 3, 13, 10, 3, 13).is_err());
        for bad in ["0", "3", "1e99999999", "1_0", "NaN"] {
            assert!(ordered(vec![make(3, bad)], 3, 13, 10, 3, 13).is_err());
        }
    }

    #[test]
    fn no_open_bar_can_turn_into_a_missing_bar_at_integer_limits() {
        let a = i64::MAX - 10;
        let b = i64::MAX;
        assert_eq!(ordered(vec![], a, b, 5, i64::MIN, b).unwrap().1, [(a, b)]);
        assert!(ordered(vec![], a, b, 5, i64::MIN, i64::MIN).unwrap().1.is_empty());
        assert!(ordered(vec![], a, b, 0, 0, b).is_err());
        assert!(ordered(vec![], a, b, 3, a, b).is_err());
    }
}

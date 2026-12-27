const WIDTH: usize = 32;
const MAX_BYTES: usize = 3 * 65_536;

fn blank(symbol: char) -> bool {
    symbol == '\u{feff}' || (symbol != '\u{85}' && symbol.is_whitespace())
}

pub(crate) fn trim(text: &str) -> &str {
    text.trim_matches(blank)
}

fn stroke(symbol: char) -> bool {
    blank(symbol) || matches!(symbol, '\u{27}' | '’')
}

fn bare(text: &str) -> (bool, &str) {
    let text = trim(text);
    let unsigned = text.strip_prefix(['+', '-']).unwrap_or(text);
    let mut money = unsigned;
    if let Some(code) = unsigned.get(..2) {
        if ["us", "hk", "nt"]
            .iter()
            .any(|name| code.eq_ignore_ascii_case(name))
        {
            money = &unsigned[2..];
        }
    }
    let Some(amount) = money.strip_prefix(['$', '€', '£', '¥']) else {
        return (text.starts_with('-'), unsigned);
    };
    let amount = amount.trim_start_matches(blank);
    if unsigned.len() == text.len() {
        return (
            amount.starts_with('-'),
            amount.strip_prefix(['+', '-']).unwrap_or(amount),
        );
    }
    (text.starts_with('-'), amount)
}

fn digits(text: &str) -> bool {
    text.bytes().all(|byte| byte.is_ascii_digit())
}

fn grouped(text: &str, separator: impl Fn(char) -> bool) -> Option<usize> {
    let mut groups = text.split(separator);
    let first = groups.next()?;
    if !(1..=3).contains(&first.len()) || !digits(first) {
        return None;
    }
    let mut count = first.len();
    for group in groups {
        if group.len() != 3 || !digits(group) {
            return None;
        }
        count += 3;
    }
    (count > 3).then_some(count)
}

fn exact(text: &str, comma: bool, scale: i64) -> Option<[u8; WIDTH]> {
    if text.len() > MAX_BYTES {
        return None;
    }
    let (negative, body) = bare(text);
    let (base, exponent) = body.split_once(['e', 'E']).unwrap_or((body, "0"));
    let power = exponent.strip_prefix(['+', '-']).unwrap_or(exponent);
    if power.is_empty() || !digits(power) {
        return None;
    }
    let (mark, separator) = if comma { (',', '.') } else { ('.', ',') };
    let (whole, fraction) = base.split_once(mark).unwrap_or((base, ""));
    if (whole.is_empty() && fraction.is_empty()) || !digits(fraction) {
        return None;
    }
    let places = if digits(whole) {
        whole.len()
    } else if base.len() == body.len() {
        grouped(whole, |symbol| symbol == separator).or_else(|| grouped(whole, stroke))?
    } else {
        return None;
    };

    let mut significant = [b'0'; WIDTH];
    let mut leading = 0;
    let mut used = 0;
    let all = whole
        .bytes()
        .filter(u8::is_ascii_digit)
        .chain(fraction.bytes());
    for (index, digit) in all.enumerate() {
        if digit != b'0' {
            let offset = index - leading;
            *significant.get_mut(offset)? = digit;
            used = offset + 1;
        } else if used == 0 {
            leading += 1;
        }
    }
    let mut result = [b' '; WIDTH];
    if used == 0 {
        result[0] = b'0';
        return Some(result);
    }
    // A zero significand is valid even with an arbitrarily large exponent.
    if power.trim_start_matches('0').len() > 5 {
        return None;
    }
    let point = places as i64 - leading as i64 + i64::from(exponent.parse::<i32>().ok()?);
    let length = used as i64;
    let width = if point <= 0 {
        2 - point + length
    } else if point < length {
        length + 1
    } else {
        point
    };
    let mut output = result.iter_mut();
    if negative {
        *output.next()? = b'-';
    }
    if width > output.len() as i64 {
        return None;
    }
    let point = point + scale;
    for index in (point - 1).min(0)..point.max(length) {
        if index == point {
            *output.next()? = b'.';
        }
        *output.next()? = if index < 0 {
            b'0'
        } else {
            *significant.get(index as usize)?
        };
    }
    Some(result)
}

fn finite(text: &str) -> Option<f64> {
    let value = text.parse::<f64>().ok()?;
    value
        .is_finite()
        .then_some(if value == 0.0 { 0.0 } else { value })
}

fn scaled(text: &str, comma: bool, scale: i64) -> Option<f64> {
    let expanded = exact(text, comma, scale)?;
    finite(std::str::from_utf8(&expanded).ok()?.trim_end())
}

pub(crate) fn number(text: &str, comma: bool) -> Option<f64> {
    if text.len() < WIDTH
        && text
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'+' | b'-') || (!comma && byte == b'.'))
    {
        return finite(text);
    }
    scaled(text, comma, 0)
}

pub(crate) fn numeric(text: &str) -> bool {
    number(text, false).is_some() || number(text, true).is_some()
}

/// The backtest reader accepts some cells the price checker rejects. Keep
/// infinities and NaN here so its first refusal can be reported on the right bar.
pub(crate) fn raw(text: &str) -> Option<f64> {
    if text.len() > MAX_BYTES {
        return None;
    }
    let text = trim(text);
    let bytes = text.as_bytes();
    if !bytes.contains(&b'_') {
        return text.parse().ok();
    }
    for (at, _) in text.match_indices('_') {
        if at == 0 || !bytes[at - 1].is_ascii_digit() || !bytes.get(at + 1)?.is_ascii_digit() {
            return None;
        }
    }
    text.replace('_', "").parse().ok()
}

pub(crate) fn same_number(left: &str, right: &str, comma: bool) -> bool {
    exact(left, comma, 0) == exact(right, comma, 0)
}

pub(crate) fn nothing(text: &str) -> bool {
    if text.len() > MAX_BYTES {
        return false;
    }
    let text = trim(text);
    text.bytes().all(|byte| byte == b'-')
        || ["nan", "+nan", "-nan", "null", "none", "n/a"]
            .iter()
            .any(|marker| text.eq_ignore_ascii_case(marker))
}

fn magnitude(text: &str) -> Option<(&str, i64)> {
    let (end, letter) = text.char_indices().next_back()?;
    if letter.is_ascii_digit() {
        return None;
    }
    let scale = match letter.to_lowercase().next()? {
        'k' | '千' => 3,
        'm' => 6,
        'b' => 9,
        '萬' | '万' => 4,
        '億' | '亿' => 8,
        _ => return None,
    };
    Some((text[..end].trim_end_matches(blank), scale))
}

pub(crate) fn volume(text: &str, comma: bool) -> Result<Option<f64>, ()> {
    if text.len() > MAX_BYTES {
        return Err(());
    }
    let text = trim(text);
    if let Some((amount, scale)) = magnitude(text) {
        return scaled(amount, comma, scale).map(Some).ok_or(());
    }
    if let Some(value) = number(text, comma) {
        return Ok(Some(value));
    }
    if nothing(text) {
        Ok(None)
    } else {
        Err(())
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum Decimal {
    #[default]
    Unknown,
    Plain,
    Unsure(bool),
    Known(bool),
}

pub(crate) fn decimal(text: &str, _comma_separator: bool) -> Decimal {
    use Decimal::{Known, Plain, Unknown, Unsure};
    if text.len() > MAX_BYTES {
        return Unknown;
    }
    let (_, body) = bare(text);
    let text = magnitude(body).map_or(body, |(amount, _)| amount);
    if !text
        .bytes()
        .all(|byte| byte.is_ascii_digit() || matches!(byte, b',' | b'.'))
    {
        let (whole, fraction) = body.split_once([',', '.']).unwrap_or((body, ""));
        if !digits(fraction) || grouped(whole, stroke).is_none() {
            return Unknown;
        }
        return if whole.len() == body.len() {
            Plain
        } else {
            Known(body.contains(','))
        };
    }
    let commas = text.rfind(',');
    let points = text.rfind('.');
    if let (Some(comma), Some(point)) = (commas, points) {
        return Known(comma > point);
    }
    let Some(index) = commas.or(points) else {
        return if text.len() > 3 { Plain } else { Unknown };
    };
    let comma = commas.is_some();
    if text[..index].contains([',', '.']) {
        Known(!comma)
    } else if (1..=3).contains(&index) && !text.starts_with('0') && text.len() == index + 4 {
        Unsure(comma)
    } else {
        Known(comma)
    }
}

#[cfg(test)]
impl Decimal {
    pub(crate) fn observe<'cell>(
        &mut self,
        cells: impl IntoIterator<Item = &'cell str>,
        comma_separator: bool,
    ) {
        if matches!(self, Self::Known(_)) {
            return;
        }
        for cell in cells {
            match decimal(cell, comma_separator) {
                Self::Known(comma) => {
                    *self = Self::Known(comma);
                    return;
                }
                // Plain integers cannot decide whether "1,234" is 1.234 or
                // 1234. A comma still needs an answer even after a point.
                Self::Plain if *self == Self::Unknown => *self = Self::Plain,
                sign @ Self::Unsure(_) if *self != Self::Unsure(true) => *self = sign,
                _ => {}
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Decimal::{Known, Plain, Unknown, Unsure};
    use super::{decimal, nothing, number, numeric, raw, same_number, volume};

    #[test]
    fn signed_fractions_and_exponents() {
        assert_eq!(number(" +.5E+02 ", false), Some(50.0));
        assert_eq!(number("-0023.e-1", false), Some(-2.3));
        assert_eq!(number("-,75e+2", true), Some(-75.0));
        assert_eq!(number("-0.000e-999999", false).map(f64::to_bits), Some(0));
        assert_eq!(number("1e000000000000003", true), Some(1000.0));
        assert_eq!(number("0.10000000000000001", false), Some(0.1));
    }

    #[test]
    fn only_the_normalized_spelling_must_fit() {
        for (inside, outside) in [
            ("1e31", "1e32"),
            ("-1e30", "-1e31"),
            ("1e-30", "1e-31"),
            ("-1e-29", "-1e-30"),
            (
                "123456789012345678901234567890.1",
                "123456789012345678901234567890.12",
            ),
        ] {
            assert!(number(inside, false).is_some(), "{inside}");
            assert_eq!(number(outside, false), None, "{outside}");
        }
        let zeros = "0".repeat(60_000);
        assert_eq!(number(&format!("1{zeros}e-60000"), false), Some(1.0));
        assert_eq!(number(&format!(".{zeros}9e60000"), false), Some(0.9));
        assert_eq!(number(&format!("1{zeros}2e-60000"), false), None);
        let huge = "9".repeat(60_000);
        assert_eq!(number(&format!("0e{huge}"), false), Some(0.0));
        assert_eq!(number(&format!("1e-{huge}"), false), None);
        assert_eq!(
            number(&format!("1{}e-100000", "0".repeat(100_000)), false),
            None
        );
    }

    #[test]
    fn engine_acceptance_and_price_acceptance_are_distinct() {
        for (text, value) in [
            ("\u{feff}1_0\t", 10.0),
            ("-.1_2e+0_2", -12.0),
            ("+Inf", f64::INFINITY),
            ("-Infinity", f64::NEG_INFINITY),
            ("1e309", f64::INFINITY),
        ] {
            assert_eq!(raw(text), Some(value), "{text}");
            assert!(!numeric(text), "{text}");
        }
        assert!(raw("-NaN").unwrap().is_nan());
        for text in ["_1", "1_", "1__0", "1_.2", "1e_2", "３", "\u{85}2", "1,25"] {
            assert_eq!(raw(text), None, "{text}");
        }
        assert!(numeric("1,25"));
    }

    #[test]
    fn a_price_column_comparison_precedes_float_rounding() {
        assert!(same_number("+000.01200e3", "12", false));
        assert!(same_number("0", "-0,000", true));
        assert!(same_number("1.200,10", "1200,1", true));
        assert!(!same_number("9007199254740992", "9007199254740993", false));
    }

    #[test]
    fn currency_and_groups_of_three() {
        assert_eq!(number("   -hK$ 1,234,567.8 ", false), Some(-1_234_567.8));
        assert_eq!(number("€1.234.567,80", true), Some(1_234_567.8));
        assert_eq!(number("US$+7,25", true), Some(7.25));
        assert_eq!(
            number("\u{feff}NT$3\u{202f}456’000,5", true),
            Some(3_456_000.5)
        );
        assert_eq!(number("£1\u{27}234.", false), Some(1234.0));
        assert_eq!(number("¥1\u{a0}000", false), Some(1000.0));
        assert_eq!(number("17,200", false), Some(17_200.0));
        assert_eq!(number("17,200", true), Some(17.2));
    }

    #[test]
    fn reject_nonfinite_unrepresentable_and_malformed_cells() {
        for text in [
            "",
            "+",
            "-.",
            ".",
            "e4",
            ".e-1",
            "1e",
            "1e+",
            "1E--3",
            "1e-3e2",
            "0e?",
            "1e309",
            "-1e-324",
            "1e2147483647",
            "1e-2147483648",
            "inf",
            "-Infinity",
            "NaN",
            "１２",
            "0xff",
            "1_000",
            "1 23",
            "1  234",
            "1 234,567.8",
            "1 234e3",
            "1k",
            "-US$-1",
            "--3",
            "€$1",
            "1\0",
            "\u{85}2",
            "1,2.3,4",
            "1.2.3",
            "1,,123",
        ] {
            for comma in [true, false] {
                assert_eq!(number(text, comma), None, "{text:?}, comma={comma}");
            }
        }
        for text in ["1,23", "1234,567", "1,234e2", "1.2,345"] {
            assert_eq!(number(text, false), None, "{text}");
        }
        assert_eq!(number("1.2", true), None);
    }

    #[test]
    fn missing_volume_is_not_zero_or_an_invalid_amount() {
        for text in [
            "", "  ", "-", "---", "+NaN", "-nan", " N/A ", "NULL", "None",
        ] {
            assert!(nothing(text));
            assert_eq!(volume(text, false), Ok(None));
        }
        for text in ["na", "+none", "∞", "1KK", "1e-31k", "1e23b"] {
            assert_eq!(volume(text, false), Err(()), "{text}");
        }
        for (text, expected) in [
            ("0", 0.0),
            ("-1,2 k", -1200.0),
            ("2M", 2e6),
            ("1,5B", 1.5e9),
            ("3千", 3000.0),
            ("1e-2萬", 100.0),
            ("3万", 30000.0),
            ("2億", 2e8),
            ("5亿", 5e8),
            ("0,00029K", 0.29),
            ("1e22b", 1e31),
            ("2K", 2e3),
        ] {
            assert_eq!(volume(text, true), Ok(Some(expected)), "{text}");
        }
    }

    #[test]
    fn a_csv_separator_does_not_resolve_a_decimal_sign() {
        for (text, expected) in [
            ("123", Unknown),
            ("1.2e3", Unknown),
            ("1234", Plain),
            ("1 000", Plain),
            ("17,200", Unsure(true)),
            ("-US$17.200 K", Unsure(false)),
            (",300", Known(true)),
            ("0.001", Known(false)),
            ("1000,000", Known(true)),
            ("1,234,567", Known(false)),
            ("1.234.567", Known(true)),
            ("1,234.567", Known(false)),
            ("1.234,56", Known(true)),
            ("1 234,500", Known(true)),
        ] {
            assert_eq!(decimal(text, false), expected, "{text}");
        }
        assert_eq!(decimal("17.200", true), Unsure(false));
        assert_eq!(decimal("17,200", true), Unsure(true));
    }

    #[test]
    fn only_a_proven_sign_resolves_ambiguous_thousands() {
        let mut sign = Unknown;
        sign.observe(["1,234", "2.300"], false);
        assert_eq!(sign, Unsure(true));
        sign.observe(["1234", "3.14", "9,1"], false);
        assert_eq!(sign, Known(false));
        sign.observe(["1,5"], false);
        assert_eq!(sign, Known(false));
        let mut other = Unknown;
        other.observe(["2222"], false);
        other.observe(["1,234"], false);
        assert_eq!(other, Unsure(true));
        let mut both = Unknown;
        both.observe(["2.300", "8070", "1,234"], true);
        assert_eq!(both, Unsure(true));
    }
}

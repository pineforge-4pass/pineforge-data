//! Decode one reply in source order. Windowing and bar validation follow this step.
use crate::Row;
use bigdecimal::BigDecimal;
use serde::de::{Error, MapAccess, Visitor};
use serde::Deserializer;
use serde_json::{value::RawValue, Value};
use std::borrow::Cow;
use std::collections::btree_map::Entry;
use std::collections::BTreeMap;
use std::io::{Cursor, Read};

const MAX_CSV_BYTES: u64 = 64 * 1024 * 1024;

#[derive(Clone, Copy, PartialEq)]
enum Column<'a> {
    Index(usize),
    Key(&'a str),
}

fn index(value: &Value) -> Result<usize, String> {
    value.as_u64().and_then(|i| usize::try_from(i).ok())
        .ok_or_else(|| "expected a nonnegative integer".to_owned())
}

fn column(value: &Value) -> Result<Column<'_>, String> {
    match value.as_str() {
        Some(key) => Ok(Column::Key(key)),
        None => index(value).map(Column::Index),
    }
}

#[derive(Clone, Copy, PartialEq)]
enum Witness {
    Prices,
    End,
    Turnover,
    Exact,
}

struct Layout<'a> {
    columns: [Column<'a>; 6],
    header: Option<&'a [Value]>,
    closed: Option<(Column<'a>, &'a str)>,
    width: Option<usize>,
    witness: Witness,
    unit: &'a str,
}

impl<'a> Layout<'a> {
    fn parse(spec: &'a Value, csv: bool) -> Result<Self, String> {
        let columns: [Column<'a>; 6] = spec["columns"].as_array()
            .ok_or("missing columns")?
            .iter().map(column).collect::<Result<Vec<_>, _>>()?
            .try_into().map_err(|_| "expected six columns")?;
        let closed = match spec.get("closed") {
            None | Some(Value::Null) => None,
            Some(value) => {
                let pair = value.as_array().filter(|p| p.len() == 2)
                    .ok_or("closed must contain a column and expected text")?;
                Some((column(&pair[0])?, pair[1].as_str().ok_or("expected closed flag text")?))
            }
        };
        let indexed = matches!(columns[0], Column::Index(_));
        let width = spec.get("width").map(index).transpose()?;
        if width.is_some() && !indexed {
            return Err("row width requires indexed columns".into());
        }
        if csv && !indexed {
            return Err("CSV columns must be indices".into());
        }
        for (i, &col) in columns.iter().chain(closed.iter().map(|(col, _)| col)).enumerate() {
            if matches!((width, col), (Some(n), Column::Index(k)) if k >= n) {
                return Err("column outside declared row width".into());
            }
            if matches!(col, Column::Index(_)) != indexed || columns[..i].contains(&col) {
                return Err("expected distinct columns of the same kind".into());
            }
        }
        // End and turnover both occupy the cell immediately after the six
        // selected fields. Do not accept a descriptor that reuses that cell.
        let seventh = width.is_some_and(|n| n >= 7) && !columns.contains(&Column::Index(6))
            && closed.is_none();
        let witness = match spec.get("witness").map(Value::as_str) {
            None => Witness::Prices,
            Some(Some("closed")) if closed.is_some() && width.is_some() => Witness::Prices,
            Some(Some("end")) if seventh => Witness::End,
            Some(Some("turnover")) if seventh => Witness::Turnover,
            Some(Some("exact")) if width.is_some() => Witness::Exact,
            _ => return Err("invalid row width witness".into()),
        };
        let unit = spec["unit"].as_str().ok_or("missing timestamp unit")?;
        if !matches!(unit, "s" | "ms" | "us" | "ns" | "auto") {
            return Err("unknown timestamp unit".into());
        }
        let header = match spec.get("header") {
            None => None,
            Some(names) => {
                let labels = names.as_array().filter(|labels| {
                    csv && spec["skip"] == "auto" && labels.len() == columns.len()
                        && labels.iter().all(Value::is_string)
                }).ok_or("expected six header names for automatic CSV detection")?;
                Some(labels.as_slice())
            }
        };
        Ok(Self { columns, header, closed, width, witness, unit })
    }

    fn check_width(&self, actual: usize) -> Result<Option<WidthMismatch>, String> {
        let Some(expected) = self.width.filter(|n| *n != actual) else {
            return Ok(None);
        };
        let mismatch = WidthMismatch { expected, actual };
        if actual < expected {
            return Err(mismatch.error());
        }
        if self.witness == Witness::Exact {
            return Err(format!("{}; a newer version of pineforge-data may know them", mismatch.error()));
        }
        Ok(Some(mismatch))
    }
}

struct WidthMismatch {
    expected: usize,
    actual: usize,
}

impl WidthMismatch {
    fn error(&self) -> String {
        format!("expected {} fields, found {}", self.expected, self.actual)
    }
}

// Compare raw ticks: an inclusive microsecond end need not land on a whole
// millisecond. Automatic archive units are identified by the opening's length.
fn later_end(start: &str, end: &str, unit: &str) -> bool {
    if !end.bytes().all(|b| b.is_ascii_digit()) || (unit == "auto" && start.len() != end.len()) {
        return false;
    }
    let (Ok(open), Ok(close)) = (start.parse::<u64>(), end.parse::<u64>()) else {
        return false;
    };
    // Binance ends the bars of its 2017 standstill at their own opening.
    close >= open && (unit != "ms" || close < 253_402_300_800_000)
}

fn turnover_fits(fields: &[String; 5], text: &str) -> Result<bool, String> {
    let [_, high, low, _, volume] = fields;
    let volume = crate::value(volume)?;
    let turnover = crate::value(text)?;
    let zero = BigDecimal::default();
    if volume <= zero {
        return Ok(volume == zero && turnover == zero);
    }
    // Nearest rounding can move turnover half a unit in its last printed
    // place. Keep the scale (including trailing zeros), not a relative fudge.
    let half = BigDecimal::new(5.into(), turnover.fractional_digit_count() + 1);
    Ok(&volume * crate::value(low)? - &half <= turnover
        && turnover <= &volume * crate::value(high)? + half)
}

fn prices_fit(fields: &[String; 5]) -> Result<bool, String> {
    let [open, high, low, close, _] = fields;
    let open = crate::value(open)?;
    let high = crate::value(high)?;
    let low = crate::value(low)?;
    let close = crate::value(close)?;
    Ok(high >= open && high >= close && low <= open && low <= close)
}

pub fn decode(body: &[u8], layout: &Value) -> Result<Vec<Row>, String> {
    let format = layout["format"].as_str().ok_or("missing reply format")?;
    let csv = match format {
        "json" => false,
        "csv" | "zip_csv" => true,
        _ => return Err("unknown reply format".into()),
    };
    let spec = Layout::parse(layout, csv)?;
    let path = match layout.get("path") {
        None => &[][..],
        Some(value) => value.as_array().ok_or("path must be an array")?.as_slice(),
    };
    let skip = match layout.get("skip") {
        None => Some(0),
        Some(value) if csv && value == "auto" => None,
        Some(value) => Some(index(value)?),
    };
    if !csv {
        if skip != Some(0) {
            return Err("skip only applies to CSV".into());
        }
        return json_rows(body, path, &spec);
    }
    if !path.is_empty() {
        return Err("path only applies to JSON".into());
    }
    let expanded;
    let bytes = if format == "zip_csv" {
        expanded = read_archive(body, MAX_CSV_BYTES)?;
        expanded.as_slice()
    } else {
        body
    };
    csv_rows(bytes, skip, &spec)
}

fn timestamp(text: &str, unit: &str) -> Result<i64, String> {
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err("expected an integer timestamp".into());
    }
    let unit = if unit == "auto" {
        match digits.len() {
            10 => "s",
            13 => "ms",
            16 => "us",
            19 => "ns",
            _ => return Err("cannot infer timestamp unit".into()),
        }
    } else {
        unit
    };
    let t = text.parse::<i128>().map_err(|_| "timestamp out of range")?;
    let ms = match unit {
        "s" => t.checked_mul(1000).ok_or("timestamp out of range")?,
        "ms" => t,
        "us" if t % 1000 == 0 => t / 1000,
        "ns" if t % 1_000_000 == 0 => t / 1_000_000,
        _ => return Err("timestamp contains a fraction of a millisecond".into()),
    };
    i64::try_from(ms).map_err(|_| "timestamp out of range".into())
}

// Check the spelling without imposing a precision or rewriting an exponent.
pub(crate) fn decimal(text: &str) -> bool {
    let unsigned = text.strip_prefix(['+', '-']).unwrap_or(text);
    let mantissa = match unsigned.split_once(['e', 'E']) {
        None => unsigned,
        Some((base, exp)) => {
            let digits = exp.strip_prefix(['+', '-']).unwrap_or(exp);
            if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
                return false;
            }
            base
        }
    };
    let (whole, fraction) = mantissa.split_once('.').unwrap_or((mantissa, ""));
    !(whole.is_empty() && fraction.is_empty())
        && whole.bytes().chain(fraction.bytes()).all(|b| b.is_ascii_digit())
}

fn read_row<'data, 'spec>(
    spec: &Layout<'spec>,
    cell: impl Fn(Column<'spec>) -> Result<Cow<'data, str>, String>,
    auto_header: bool,
    extra: Option<WidthMismatch>,
) -> Result<Option<Row>, String> {
    let time = cell(spec.columns[0])?;
    if auto_header && !decimal(&time) {
        // A damaged timestamp alone does not make a row a header.
        let mut header = true;
        for &col in spec.columns[1..].iter().chain(spec.closed.iter().map(|(col, _)| col)) {
            header &= !decimal(&cell(col)?);
        }
        if header {
            if let Some(names) = spec.header {
                for (&column, name) in spec.columns.iter().zip(names) {
                    if name.as_str() != Some(cell(column)?.as_ref()) {
                        return Err("CSV header does not match the expected columns".into());
                    }
                }
            }
            return Ok(None);
        }
    }
    let ms = timestamp(&time, spec.unit)
        .map_err(|err| extra.as_ref().map_or(err, WidthMismatch::error))?;
    let mut fields = [String::new(), String::new(), String::new(), String::new(), String::new()];
    for (target, &col) in fields.iter_mut().zip(&spec.columns[1..]) {
        let value = cell(col)?;
        if !decimal(&value) {
            return Err("expected a decimal price or volume".into());
        }
        *target = value.into_owned();
    }
    if let Some(extra) = &extra {
        let fits = match spec.witness {
            Witness::Prices => prices_fit(&fields),
            Witness::End => cell(Column::Index(6)).map(|end| later_end(&time, &end, spec.unit)),
            Witness::Turnover => cell(Column::Index(6)).and_then(|t| turnover_fits(&fields, &t)),
            Witness::Exact => Ok(false),
        };
        if !matches!(fits, Ok(true)) {
            return Err(extra.error());
        }
    }
    if let Some((col, expected)) = spec.closed {
        let flag = cell(col);
        if let Some(extra) = extra {
            if !matches!(flag.as_deref(), Ok("0" | "1")) {
                return Err(extra.error());
            }
        }
        if flag? != expected {
            return Ok(None);
        }
    }
    Ok(Some(Row { ms, fields }))
}

// Borrow each token from the response: even reserializing an arbitrary-precision
// number can change its spelling (for example, the case of the exponent).
enum Container<'a> {
    Array(Vec<&'a RawValue>),
    Object(BTreeMap<String, &'a RawValue>),
}

struct UniqueObject;

impl<'de> Visitor<'de> for UniqueObject {
    type Value = Container<'de>;

    fn expecting(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("a JSON object with unique keys")
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
        let mut items = BTreeMap::new();
        // Compare decoded names, but leave nested values opaque until traversed.
        while let Some(key) = map.next_key::<String>()? {
            match items.entry(key) {
                Entry::Vacant(slot) => {
                    slot.insert(map.next_value::<&'de RawValue>()?);
                }
                Entry::Occupied(slot) => {
                    return Err(M::Error::custom(format!("duplicate JSON key {:?}", slot.key())));
                }
            }
        }
        Ok(Container::Object(items))
    }
}

impl<'a> Container<'a> {
    fn parse(raw: &'a RawValue) -> Result<Self, String> {
        let text = raw.get();
        match text.as_bytes().first() {
            Some(b'[') => serde_json::from_str(text).map(Self::Array),
            Some(b'{') => serde_json::Deserializer::from_str(text).deserialize_map(UniqueObject),
            _ => return Err("expected a JSON array or object".into()),
        }
        .map_err(|e| e.to_string())
    }

    fn get(&self, col: Column<'_>) -> Result<&'a RawValue, String> {
        match (self, col) {
            (Self::Array(items), Column::Index(i)) => items.get(i).copied()
                .ok_or_else(|| format!("missing JSON index {i}")),
            (Self::Object(items), Column::Key(key)) => items.get(key).copied()
                .ok_or_else(|| format!("missing JSON key {key}")),
            _ => Err("JSON container does not match the requested index or key".into()),
        }
    }

    fn cell(&self, col: Column<'_>) -> Result<Cow<'a, str>, String> {
        let token = self.get(col)?.get();
        match token.as_bytes().first() {
            Some(b'"') => serde_json::from_str::<String>(token)
                .map(Cow::Owned).map_err(|e| e.to_string()),
            Some(b'-' | b'0'..=b'9' | b't' | b'f') => Ok(Cow::Borrowed(token)),
            _ => Err("expected a JSON scalar other than null".into()),
        }
    }
}

fn json_rows(body: &[u8], path: &[Value], spec: &Layout<'_>) -> Result<Vec<Row>, String> {
    let mut raw: &RawValue = serde_json::from_slice(body).map_err(|e| e.to_string())?;
    for step in path {
        raw = Container::parse(raw)?.get(column(step)?)?;
    }
    let records: Vec<&RawValue> = serde_json::from_str(raw.get())
        .map_err(|e| format!("expected a JSON array of rows: {e}"))?;
    let mut rows = Vec::new();
    for (i, record) in records.into_iter().enumerate() {
        let row = Container::parse(record)
            .and_then(|cells| {
                let extra = match &cells {
                    Container::Array(values) => spec.check_width(values.len())?,
                    Container::Object(_) => None,
                };
                read_row(spec, |col| cells.cell(col), false, extra)
            })
            .map_err(|e| format!("JSON row {}: {e}", i + 1))?;
        if let Some(row) = row {
            rows.push(row);
        }
    }
    Ok(rows)
}

fn csv_rows(body: &[u8], skip: Option<usize>, spec: &Layout<'_>) -> Result<Vec<Row>, String> {
    // csv strips a leading UTF-8 BOM before exposing the first field.
    let marked_time = skip.is_none() && spec.columns[0] == Column::Index(0)
        && body.starts_with(b"\xef\xbb\xbf");
    // A declared width is checked per row, not against the first CSV record.
    let mut reader = csv::ReaderBuilder::new().has_headers(false)
        .flexible(spec.width.is_some()).from_reader(body);
    let mut rows = Vec::new();
    for (i, record) in reader.records().enumerate() {
        let record = record.map_err(|e| e.to_string())?;
        if i < skip.unwrap_or(0) {
            continue;
        }
        let extra = spec.check_width(record.len())
            .map_err(|e| format!("CSV record {}: {e}", i + 1))?;
        if i == 0 && marked_time && record.get(0).is_some_and(decimal) {
            return Err("CSV record 1: expected an integer timestamp".into());
        }
        let cell = |col| match col {
            Column::Index(n) => record.get(n).map(Cow::Borrowed)
                .ok_or_else(|| format!("missing CSV index {n}")),
            Column::Key(_) => Err("CSV columns must be indices".into()),
        };
        let row = read_row(spec, cell, i == 0 && skip.is_none(), extra)
            .map_err(|e| format!("CSV record {}: {e}", i + 1))?;
        if let Some(row) = row {
            rows.push(row);
        }
    }
    Ok(rows)
}

fn read_archive(body: &[u8], limit: u64) -> Result<Vec<u8>, String> {
    let mut archive = zip::ZipArchive::new(Cursor::new(body))
        .map_err(|e| format!("invalid ZIP: {e}"))?;
    if archive.len() != 1 {
        return Err("expected exactly one CSV in the ZIP".into());
    }
    let file = archive.by_index(0).map_err(|e| format!("cannot open ZIP entry: {e}"))?;
    if !file.is_file() || file.enclosed_name().is_none()
        || !file.name().to_ascii_lowercase().ends_with(".csv")
    {
        return Err("expected a regular CSV file in the ZIP".into());
    }
    let size = file.size();
    if size > limit {
        return Err("uncompressed CSV exceeds the size limit".into());
    }
    // Never allocate from the declared size. Read one byte past it to catch
    // underreported sizes and reach the checksum check on a complete entry.
    let mut bytes = Vec::new();
    file.take(size + 1).read_to_end(&mut bytes)
        .map_err(|e| format!("cannot read zipped CSV: {e}"))?;
    if bytes.len() as u64 != size {
        return Err("uncompressed CSV size differs from the ZIP directory".into());
    }
    Ok(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::io::{Cursor, Write};
    use zip::write::SimpleFileOptions;

    fn layout(format: &str) -> Value {
        json!({"format":format, "path":[], "columns":[0,1,2,3,4,5], "unit":"ms", "skip":0})
    }

    #[test]
    fn end_witness_uses_the_opening_unit_and_keeps_submillisecond_ends() {
        let mut spec = layout("csv");
        spec["width"] = json!(7);
        spec["witness"] = json!("end");
        spec["unit"] = json!("auto");
        for (start, end) in [
            ("1735689600000", "1738367999999"),
            ("1735689600000000", "1735689659999999"),
            ("1735689600000", "1735689600000"),
        ] {
            let line = format!("{start},0,12,8,10,3,{end},new");
            let rows = decode(line.as_bytes(), &spec).unwrap();
            assert_eq!(rows[0].ms, 1_735_689_600_000);
            assert_eq!(rows[0].fields, ["0", "12", "8", "10", "3"]);
        }
        for end in ["1735689599999", "1735689659999.0",
                    "1735689659999999", "1.736e12", "not-a-time"] {
            let line = format!("1735689600000,9,12,8,10,3,{end},new");
            assert_eq!(decode(line.as_bytes(), &spec).unwrap_err(),
                       "CSV record 1: expected 7 fields, found 8");
        }
    }

    #[test]
    fn turnover_witness_allows_only_rounding_at_the_printed_scale() {
        let mut spec = layout("json");
        spec["width"] = json!(7);
        spec["witness"] = json!("turnover");
        let read = |v: &str, t: &str| {
            let row = json!([[0, 0, "2.0125", "1.9875", 2, v, t, "new"]]);
            decode(row.to_string().as_bytes(), &spec)
        };
        for (v, t) in [("2", "3.97"), ("2", "4.03"), ("2", "4.02500"), ("0", "0.00")] {
            assert_eq!(read(v, t).unwrap()[0].fields[4], v);
        }
        for (v, t) in [("2", "3.970"), ("2", "4.030"), ("2", "4.04"), ("0", "0.01"),
                       ("-1", "-2"), ("2", "NaN"), ("2", "1e9999999")] {
            assert_eq!(read(v, t).unwrap_err(), "JSON row 1: expected 7 fields, found 8");
        }
        // No witness or price checks on known-width data.
        assert_eq!(decode(b"[[0,0,1,9,2,3,0]]", &spec).unwrap().len(), 1);
    }

    #[test]
    fn exact_width_explains_an_extension_but_not_a_short_row() {
        let mut spec = layout("json");
        spec["width"] = json!(6);
        spec["witness"] = json!("exact");
        assert_eq!(decode(b"[[0,9,12,8,10,3,4]]", &spec).unwrap_err(),
            "JSON row 1: expected 6 fields, found 7; a newer version of pineforge-data may know them");
        assert_eq!(decode(b"[[0,9,12,8,10]]", &spec).unwrap_err(),
            "JSON row 1: expected 6 fields, found 5");
        for bad in [json!("end"), json!("turnover"), json!("closed"), json!("typo"), json!(3)] {
            spec["witness"] = bad;
            assert!(decode(b"[]", &spec).is_err());
        }
    }

    #[test]
    fn extra_fields_use_exact_prices_before_the_closed_filter() {
        let mut spec = layout("json");
        spec["width"] = json!(7);
        spec["closed"] = json!([6, "1"]);
        spec["witness"] = json!("closed");
        let rows = decode(br#"[
            [0,9.00,1e1,-2,10,3,1,"extra"],
            [1,9,10,8,10,3,"0",null],
            [2,9,7,8,10,3,"1"],
            [3,9,10,8,10,3,"other"]
        ]"#, &spec).unwrap();
        assert_eq!(rows, [
            Row { ms: 0, fields: ["9.00", "1e1", "-2", "10", "3"].map(String::from) },
            Row { ms: 2, fields: ["9", "7", "8", "10", "3"].map(String::from) },
        ]);
        for row in [
            "0,10.000000000000000001,10,8,9,3,0,1",
            "0,9,10,8,10.000000000000000001,3,0,1",
            "0,8,10,8.000000000000000001,9,3,0,1",
            "0,9,10,8.000000000000000001,8,3,0,1",
            "0,9,10,8,9,3,2,1",
            "0,9,10,8,9,3,null,1",
        ] {
            let err = decode(format!("[[{row}]]").as_bytes(), &spec).unwrap_err();
            assert_eq!(err, "JSON row 1: expected 7 fields, found 8", "{row}");
        }
    }

    #[test]
    fn extra_fields_in_csv_allow_mixed_widths_and_still_check_headers() {
        let mut spec = layout("csv");
        spec["width"] = json!(6);
        spec["skip"] = json!("auto");
        spec["header"] = json!(["time", "open", "high", "low", "close", "volume"]);
        let header = "time,open,high,low,close,volume,new\n";
        let csv = format!("{header}0,9,7,8,10,3\n1,9,10,8,9,4,a,b\n");
        let rows = decode(csv.as_bytes(), &spec).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].fields, ["9", "7", "8", "10", "3"]);
        assert_eq!(rows[1].fields, ["9", "10", "8", "9", "4"]);
        let swapped = csv.replace("high,low", "low,high");
        assert!(decode(swapped.as_bytes(), &spec).unwrap_err().contains("CSV header"));
        for (line, n) in [("2,9,10,8,9", 5), ("2,9,10,8,11,4,c", 7)] {
            let err = decode(format!("{csv}{line}\n").as_bytes(), &spec).unwrap_err();
            assert_eq!(err, format!("CSV record 4: expected 6 fields, found {n}"));
        }
    }

    #[test]
    fn duplicate_keys_in_path_objects_are_rejected() {
        let mut spec = layout("json");
        spec["path"] = json!(["data", "rows"]);
        for body in [
            r#"{"data":{"rows":[]},"data":{"rows":[]}}"#,
            r#"{"data":{"rows":[[0,1,2,1,2,3]],"r\u006fws":[]}}"#,
            r#"{"data":{"rows":[],"extra":1,"extra":2}}"#,
        ] {
            let err = decode(body.as_bytes(), &spec).expect_err("duplicate path key");
            assert!(err.contains("duplicate JSON key"), "{err}");
        }
    }

    #[test]
    fn duplicate_row_keys_are_rejected_after_unescaping() {
        let spec = json!({"format":"json", "columns":["t","o","h","l","c","v"], "unit":"ms"});
        for body in [
            r#"[{"t":0,"o":1,"h":2,"l":1,"c":1,"c":2,"v":3}]"#,
            r#"[{"t":0,"o":1,"h":2,"l":1,"c":1,"\u0063":2,"v":3}]"#,
            r#"[{"t":0,"o":1,"h":2,"l":1,"c":2,"v":3,"x":0,"x":0}]"#,
        ] {
            let err = decode(body.as_bytes(), &spec).expect_err("duplicate row key");
            assert!(err.contains("JSON row 1: duplicate JSON key"), "{err}");
        }
    }

    #[test]
    fn unique_object_keys_keep_exact_numbers_and_skip_unvisited_objects() {
        let spec = json!({"format":"json", "path":["rows"],
                          "columns":["t","o","h","l","c","v"], "unit":"ms"});
        let body = br#"{"other":{"x":1,"x":2},"r\u006fws":[{
            "t":9007199254740993,"o":1.00000000000000000001,"h":2.00,"l":0.90,
            "\u0063":1.20,"C":5,"v":2.30E-04,"extra":{"y":1,"y":2}
        }]}"#;
        let rows = decode(body, &spec).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].ms, 9007199254740993);
        assert_eq!(rows[0].fields, ["1.00000000000000000001", "2.00", "0.90", "1.20", "2.30E-04"]);
    }

    #[test]
    fn reversed_page_keeps_source_order_and_decimal_tokens() {
        let spec = json!({"format":"json", "path":["data",0,"rows"],
                          "columns":[0,3,2,1,4,5], "unit":"s", "skip":0});
        let body = br#"{"data":[{"rows":[
            [60,9,13.000,10.00000000000000000001,"11.00",2.30E-04],
            [0,6,10,7,8,3]
        ]}]}"#;
        let rows = decode(body, &spec).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!((rows[0].ms, rows[1].ms), (60_000, 0));
        assert_eq!(rows[0].fields, ["10.00000000000000000001", "13.000", "9", "11.00", "2.30E-04"]);
        assert_eq!(rows[1].fields, ["7", "10", "6", "8", "3"]);
    }

    #[test]
    fn object_keys_and_closed_flag_are_explicit() {
        let spec = json!({"format":"json", "columns":["t","o","h","l","c","v"],
                          "unit":"ms", "closed":["done","1"]});
        let body = br#"[{"t":0,"o":1,"h":2,"l":1,"c":2,"v":0,"done":"0"},
                        {"t":"60000","o":"1.00","h":2,"l":1,"c":2,"v":3,"done":1}]"#;
        let rows = decode(body, &spec).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].ms, 60_000);
        assert_eq!(rows[0].fields[0], "1.00");
        assert!(decode(br#"[{"t":0,"o":1,"h":2,"l":1,"c":2,"v":3}]"#, &spec).is_err());
    }

    #[test]
    fn wrong_shape_is_not_an_empty_or_partial_page() {
        let mut spec = layout("json");
        for body in [
            "{}", "[{}]", "[[0,1,2,1,2,3],[1,2]]", "[[0,null,2,1,2,3]]",
            "[[0,1,2,1,2,true]]", r#"[[0,"NaN",2,1,2,3]]"#, "[[0,1,2,1,2,{}]]",
        ] {
            assert!(decode(body.as_bytes(), &spec).is_err(), "{body}");
        }
        assert!(decode(b"[]", &spec).unwrap().is_empty());
        spec["skip"] = json!("auto");
        assert!(decode(b"[]", &spec).is_err());
        spec["skip"] = json!(0);
        spec["path"] = json!(["rows"]);
        assert!(decode(b"{}", &spec).is_err());
        spec["columns"] = json!([0,1,2,3,4]);
        assert!(decode(br#"{"rows":[]}"#, &spec).is_err());
    }

    #[test]
    fn csv_header_is_optional_and_units_are_per_record() {
        let spec = json!({"format":"csv", "columns":[1,2,3,4,5,6], "unit":"auto",
                          "skip":"auto", "closed":[0,"yes"]});
        let data = concat!(
            "yes,1700000000,1,2,1,2,3\n",
            "yes,1700000060000,1,2,1,2,\"3.00\"\n",
            "yes,1700000120000000,1,2,1,2,5\n",
            "yes,1700000180000000000,1,2,1,2,6\n",
            "no,1700000240000,1,2,1,2,7\n"
        );
        for header in ["", "state,time,o,h,l,c,v\n"] {
            let rows = decode(format!("{header}{data}").as_bytes(), &spec).unwrap();
            let times: Vec<_> = rows.iter().map(|r| r.ms).collect();
            assert_eq!(times, [1700000000000, 1700000060000, 1700000120000, 1700000180000]);
            assert_eq!(rows[1].fields[4], "3.00");
        }
        for t in ["17000000000", "1700000000000001", "1700000000000000001", "1700000000.5"] {
            assert!(decode(format!("yes,{t},1,2,1,2,3\n").as_bytes(), &spec).is_err());
        }
        assert!(decode(b"yes,1700000000,1,2,1,2,3\nyes,time,o,h,l,c,v\n", &spec).is_err());
    }

    #[test]
    fn csv_auto_rejects_a_damaged_first_time() {
        let mut spec = layout("csv");
        spec["skip"] = json!("auto");
        for time in ["bad", "", " 60000", "60000 "] {
            let data = format!("{time},1,2,1,2,3\n120000,1,2,1,2,3\n");
            let err = decode(data.as_bytes(), &spec).unwrap_err();
            assert_eq!(err, "CSV record 1: expected an integer timestamp");
        }
    }

    #[test]
    fn csv_auto_rejects_a_raw_bom_on_the_first_time() {
        let mut spec = layout("csv");
        spec["skip"] = json!("auto");
        let err = decode("\u{feff}60000,1,2,1,2,3\n".as_bytes(), &spec).unwrap_err();
        assert_eq!(err, "CSV record 1: expected an integer timestamp");
        let data = "\u{feff}t,o,h,l,c,v\n60000,1,2,1,2,3\n";
        assert_eq!(decode(data.as_bytes(), &spec).unwrap()[0].ms, 60000);
    }

    #[test]
    fn csv_auto_rejects_a_quoted_bom_on_the_first_time() {
        let mut spec = layout("csv");
        spec["skip"] = json!("auto");
        let err = decode("\"\u{feff}60000\",1,2,1,2,3\n".as_bytes(), &spec).unwrap_err();
        assert_eq!(err, "CSV record 1: expected an integer timestamp");
    }

    #[test]
    fn csv_auto_header_checks_only_selected_cells_including_the_closed_flag() {
        let spec = json!({"format":"csv", "columns":[2,4,5,3,6,1], "unit":"ms",
                          "skip":"auto", "closed":[7,"1"]});
        let data = b"42,v,t,l,o,h,c,done\n43,3,60000,1,1,2,2,1\n";
        let rows = decode(data, &spec).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].ms, 60000);
        assert_eq!(rows[0].fields, ["1", "2", "1", "2", "3"]);
        assert_eq!(decode(b"42,v,t,l,o,h,c\n", &spec).unwrap_err(),
            "CSV record 1: missing CSV index 7");
        for data in ["42,2.3E-04,t,l,o,h,c,done\n", "42,v,t,l,o,h,c,0\n"] {
            assert_eq!(decode(data.as_bytes(), &spec).unwrap_err(),
                "CSV record 1: expected an integer timestamp");
        }
    }

    #[test]
    fn explicit_units_never_round_or_wrap() {
        let mut spec = layout("json");
        for (unit, t) in [("us", "999"), ("ns", "-1"), ("s", "9223372036854776")] {
            spec["unit"] = json!(unit);
            assert!(decode(format!("[[{t},1,2,1,2,3]]").as_bytes(), &spec).is_err());
        }
    }

    fn archive(names: &[&str], contents: &[u8]) -> Vec<u8> {
        let mut zip = zip::ZipWriter::new(Cursor::new(Vec::new()));
        for name in names {
            zip.start_file(*name, SimpleFileOptions::default()
                .compression_method(zip::CompressionMethod::Deflated)).unwrap();
            zip.write_all(contents).unwrap();
        }
        zip.finish().unwrap().into_inner()
    }

    #[test]
    fn shifted_archive_retries_the_entire_month_but_direct_rows_must_align() {
        use std::fmt::Write;
        let mut csv = String::new();
        let count = 28 * 24 * 60;
        let step = 60_000;
        for i in 0..count {
            let stamp = i * step + if i >= count / 2 { 20_799 } else { 0 };
            writeln!(csv, "{stamp},10,11,9,10,2").unwrap();
        }
        let bytes = archive(&["month.csv"], csv.as_bytes());
        let receipt = format!("{:x}  month.zip\n", <sha2::Sha256 as sha2::Digest>::digest(&bytes));
        crate::checksum::verify(&bytes, receipt.as_bytes(), "month.zip").unwrap();
        let spec = serde_json::json!({"format":"zip_csv","columns":[0,1,2,3,4,5],"unit":"ms"});
        let rows = decode(&bytes, &spec).unwrap();
        assert_eq!(rows.len() as i64, count);
        let end = count * step;
        let mut direct = rows[count as usize / 2..].to_vec();
        assert!(crate::checked_page(direct.clone(), false, end/2, end, step, 0, end)
            .unwrap_err().contains("off-grid"));
        for row in &mut direct {
            row.ms -= 20_799;
        }
        assert_eq!(crate::checked_page(direct.clone(), true, end/2, end, step, 0, end)
            .unwrap().unwrap(), direct);
        assert_eq!(crate::checked_page(rows, true, 0, end, step, 0, end).unwrap(), None);
    }

    #[test]
    fn zip_must_hold_one_bounded_csv() {
        let mut spec = layout("zip_csv");
        spec["skip"] = json!(1);
        let csv = b"t,o,h,l,c,v\n0,1,2,1,2,3.000\n";
        let bytes = archive(&["bars.csv"], csv);
        assert_eq!(decode(&bytes, &spec).unwrap()[0].fields[4], "3.000");
        assert!(read_archive(&bytes, csv.len() as u64 - 1).is_err());
        assert!(decode(&archive(&["a.csv", "b.csv"], csv), &spec).is_err());
        assert!(decode(&archive(&["bars.txt"], csv), &spec).is_err());
        assert!(decode(&bytes[..bytes.len() / 2], &spec).is_err());
    }
}

//! Price-file headings and column choices. Positions are zero based internally;
//! questions about competing columns use the numbers printed in a spreadsheet.

pub(crate) use crate::numbers::trim;
use crate::numbers::{same_number, volume};
use serde_json::{json, Value};
use std::borrow::Cow;
use std::collections::HashMap;

pub(crate) const PRICES: [&str; 4] = ["open", "high", "low", "close"];
pub(crate) const SEPARATORS: [char; 4] = [',', ';', '\t', '|'];
pub(crate) const MISSING: usize = usize::MAX;

fn space(c: char) -> bool {
    c == '\u{feff}' || (c != '\u{85}' && c.is_whitespace())
}

pub(crate) fn cell(cells: &[impl AsRef<str>], index: usize) -> &str {
    cells.get(index).map_or("", AsRef::as_ref)
}

/// A quote opens only at the beginning of a cell. `None` means that the next
/// physical line belongs to this record. Borrow all cells except those that
/// contain escaped quotes or whitespace after a nonempty quoted prefix.
pub(crate) fn split_cells(text: &str, separator: char) -> Option<Vec<Cow<'_, str>>> {
    if !text.contains('"') {
        return Some(text.split(separator).map(Cow::Borrowed).collect());
    }
    let mut cells = Vec::with_capacity(8);
    let mut rest = text;
    loop {
        let original = rest;
        let mut prefix = "";
        let mut escaped = false;
        if let Some(body) = rest.strip_prefix('"') {
            let mut at = 0;
            loop {
                at += body[at..].find('"')?;
                if body.as_bytes().get(at + 1) != Some(&b'"') {
                    prefix = &body[..at];
                    rest = &body[at + 1..];
                    break;
                }
                at += 2;
                escaped = true;
            }
        }
        let (tail, next) = match rest.split_once(separator) {
            Some((tail, next)) => (tail, Some(next)),
            None => (rest, None),
        };
        let value = if prefix.is_empty() {
            Cow::Borrowed(tail)
        } else if !trim(tail).is_empty() {
            // `"7"50` is invalid as a number; dropping its quotes invents 750.
            Cow::Borrowed(&original[..original.len() - rest.len() + tail.len()])
        } else if escaped || !tail.is_empty() {
            let mut result = prefix.replace("\"\"", "\"");
            result.push_str(tail);
            Cow::Owned(result)
        } else {
            Cow::Borrowed(prefix)
        };
        cells.push(value);
        let Some(next) = next else { break };
        rest = next;
    }
    Some(cells)
}

pub(crate) fn plain(name: &str) -> String {
    let mut name = name.to_lowercase();
    name.retain(|c| !space(c) && !"_-.<>()[]\"'（）".contains(c));
    name
}

const ALIASES: [&[&str]; 5] = [
    &[
        "priceopen",
        "openprice",
        "o",
        "開",
        "開盤",
        "開盤價",
        "开",
        "开盘",
        "开盘价",
        "始値",
    ],
    &[
        "pricehigh",
        "highprice",
        "h",
        "高",
        "最高",
        "最高價",
        "最高价",
        "高値",
    ],
    &[
        "pricelow",
        "lowprice",
        "l",
        "低",
        "最低",
        "最低價",
        "最低价",
        "安値",
    ],
    &[
        "priceclose",
        "closeprice",
        "c",
        "收",
        "收盤",
        "收盤價",
        "收盘",
        "收盘价",
        "終値",
    ],
    &[
        "v",
        "vol",
        "totalvolume",
        "volumebase",
        "basevolume",
        "tickvol",
        "tickvolume",
        "realvolume",
        "成交量",
        "交易量",
        "總量",
        "总量",
        "總成交量",
        "总成交量",
        "成交股數",
        "成交股数",
        "成交口數",
        "成交張數",
        "出来高",
    ],
];

fn volume_heading(name: &str) -> bool {
    let Some(tail) = name.strip_prefix("volume") else {
        return false;
    };
    if tail.is_empty()
        || tail.starts_with("avg")
        || tail.starts_with("average")
        || tail.starts_with("mean")
    {
        return false;
    }
    let average = tail.strip_prefix(['s', 'e', 'w']).unwrap_or(tail);
    if average
        .strip_prefix("ma")
        .is_some_and(|n| n.bytes().all(|b| b.is_ascii_digit()))
    {
        return false;
    }
    tail.bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'$' | b'/'))
}

fn beginning(name: &str) -> bool {
    matches!(
        name,
        "opentime"
            | "openat"
            | "opendate"
            | "opentimestamp"
            | "opentimeutc"
            | "start"
            | "startdate"
            | "starttime"
            | "begin"
            | "begintime"
            | "candlebegintime"
            | "開盤時間"
            | "开盘时间"
            | "開始時間"
            | "开始时间"
    )
}

fn time_heading(name: &str) -> bool {
    beginning(name)
        || matches!(
            name,
            "time"
                | "date"
                | "timestamp"
                | "t"
                | "ts"
                | "dt"
                | "d"
                | "datetime"
                | "dateandtime"
                | "timestampms"
                | "bartime"
                | "bardate"
                | "candletime"
                | "localdate"
                | "localtime"
                | "gmtdate"
                | "gmttime"
                | "utc"
                | "utctime"
                | "utcdate"
                | "timeutc"
                | "dateutc"
                | "timestamputc"
                | "datetimeutc"
                | "unix"
                | "unixtime"
                | "unixtimestamp"
                | "epoch"
                | "epochtime"
                | "tradedate"
                | "tradetime"
                | "tradingdate"
                | "tradingday"
                | "yyyymmdd"
                | "dtyyyymmdd"
                | "日期"
                | "時間"
                | "时间"
                | "日期時間"
                | "日期时间"
                | "時間戳記"
                | "時間戳"
                | "时间戳"
                | "交易日"
                | "交易日期"
                | "交易時間"
                | "交易时间"
                | "成交日期"
                | "成交時間"
                | "成交时间"
                | "日付"
                | "日時"
                | "時刻"
        )
}

pub(crate) fn is_beginning(name: &str) -> bool {
    beginning(&plain(name))
}

fn ending(name: &str) -> bool {
    ["close", "closing", "last", "end"].iter().any(|&prefix| {
        matches!(
            name.strip_prefix(prefix),
            Some("time" | "date" | "timestamp" | "at")
        )
    }) || ["收盤", "收盘", "結束", "结束"]
        .iter()
        .any(|&prefix| matches!(name.strip_prefix(prefix), Some("時間" | "时间")))
}

pub(crate) fn is_end(name: &str) -> bool {
    ending(&plain(name))
}

pub(crate) fn is_clock(name: &str) -> bool {
    matches!(
        plain(name).as_str(),
        "time" | "時間" | "时间" | "交易時間" | "交易时间" | "成交時間" | "成交时间"
    )
}

/// Read a whole signed offset or leave it unresolved. In particular, don't
/// interpret a malformed minute or a second colon as part of the heading.
pub(crate) fn zone(name: &str) -> Option<i64> {
    let name = name.to_ascii_lowercase().replace(['−', '–'], "-");
    let start = name.char_indices().find_map(|(i, _)| {
        let before = &name[..i];
        let after = &name[i..];
        ((after.starts_with("gmt") || after.starts_with("utc"))
            && (!before
                .as_bytes()
                .last()
                .is_some_and(u8::is_ascii_alphabetic)
                || before.ends_with("time")
                || before.ends_with("timestamp")
                || before.ends_with("date")))
        .then_some(i + 3)
    })?;
    let rest = name[start..].trim_start_matches(space);
    let (sign, rest) = match rest.as_bytes().first() {
        Some(b'+') => (1, rest[1..].trim_start_matches(space)),
        Some(b'-') => (-1, rest[1..].trim_start_matches(space)),
        Some(b'0'..=b'9' | b':' | b'.') => return None,
        _ => return Some(0),
    };
    let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
    // With no colon the first two digits are hours; any remaining
    // minutes must be a full pair.
    if !matches!(digits, 1 | 2 | 4) {
        return None;
    }
    let hour_width = digits.min(2);
    let hours: i64 = rest[..hour_width].parse().ok()?;
    let (minutes, tail) = if digits > 2 {
        (
            rest[hour_width..digits].parse::<i64>().ok()?,
            &rest[digits..],
        )
    } else if let Some(time) = rest[digits..].strip_prefix(':') {
        let pair = time.get(..2)?;
        if !pair.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        (pair.parse::<i64>().ok()?, &time[2..])
    } else {
        (0, &rest[digits..])
    };
    if hours > 14
        || minutes > 59
        || tail.trim_start_matches(space).starts_with(['+', '-'])
        || matches!(tail.as_bytes().first(), Some(b'0'..=b'9' | b':' | b'.'))
    {
        None
    } else {
        Some(sign * (hours * 60 + minutes) * 60_000)
    }
}

/// First missing heading for the original (stricter) engine reader. Its
/// `time` dialect folds case, but `timestamp` requires exact spelling.
pub(crate) fn missing(names: &[impl AsRef<str>], marked: bool) -> Option<&'static str> {
    let has = |role: &str| {
        names
            .iter()
            .enumerate()
            .any(|(index, name)| !(marked && index == 0) && name.as_ref() == role)
    };
    let fold = !has("timestamp") && names.iter().any(|name| name.as_ref() == "time");
    let stamp = if fold { "time" } else { "timestamp" };
    PRICES.into_iter().chain([stamp]).find(|role| {
        if fold {
            !names
                .iter()
                .any(|name| name.as_ref().eq_ignore_ascii_case(role))
        } else {
            !has(role)
        }
    })
}

#[derive(Debug)]
pub(crate) struct Header {
    pub separator: char,
    pub names: Vec<String>,
    pub times: Vec<usize>,
    // Price roles in PRICES order, then volume.
    matches: [Vec<usize>; 5],
}

impl Header {
    pub(crate) fn score(&self) -> usize {
        self.matches[..4].iter().filter(|m| !m.is_empty()).count()
    }
}

/// Keep all candidates at the strongest matching level for each role. A
/// literal spelling elsewhere in the row supersedes a weaker earlier alias.
pub(crate) fn header(names: Vec<String>, separator: char) -> Header {
    let mut matches: [Vec<usize>; 5] = Default::default();
    let mut best = [usize::MAX; 5];
    let mut times: [Vec<usize>; 6] = Default::default();
    let mut ends = Vec::new();
    for (pos, name) in names.iter().enumerate() {
        let lower = trim(name).to_lowercase();
        let compact = plain(name);
        for (i, role) in PRICES.into_iter().chain(["volume"]).enumerate() {
            let rank = if name == role {
                0
            } else if lower == role {
                1
            } else if compact == role {
                2
            } else if ALIASES[i].contains(&compact.as_str()) {
                3
            } else if (role == "close"
                && matches!(
                    compact.as_str(),
                    "price" | "latest" | "lastprice" | "last" | "close/last"
                ))
                || (role == "volume" && volume_heading(&compact))
            {
                4
            } else {
                continue;
            };
            if rank < best[i] {
                matches[i].clear();
                best[i] = rank;
            }
            if rank == best[i] {
                matches[i].push(pos);
            }
        }
        match (name.as_str(), lower.as_str()) {
            ("timestamp", _) => times[0].push(pos),
            ("time", _) => times[1].push(pos),
            (_, "timestamp") => times[2].push(pos),
            (_, "time") => times[3].push(pos),
            (_, "date") => times[4].push(pos),
            _ if time_heading(&compact) => times[5].push(pos),
            _ if ending(&compact) => ends.push(pos),
            _ => (),
        }
    }
    let times = if times.iter().all(Vec::is_empty) {
        ends
    } else {
        times.into_iter().flatten().collect()
    };
    Header {
        separator,
        names,
        matches,
        times,
    }
}

pub(crate) fn best_header(text: &str) -> Option<Header> {
    let mut best = None;
    let mut score = 0;
    for separator in SEPARATORS {
        let Some(cells) = split_cells(text, separator) else {
            continue;
        };
        let names = cells.into_iter().map(Cow::into_owned).collect();
        let found = header(names, separator);
        if found.score() > score {
            score = found.score();
            best = Some(found);
            if score == PRICES.len() {
                break;
            }
        }
    }
    best
}

pub(crate) fn space_header(text: &str) -> bool {
    let words = text
        .split(space)
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect();
    header(words, ' ').score() == PRICES.len()
}

/// Unspecified, explicitly disabled, and unresolvable choices differ: only
/// the second suppresses inference, via the MISSING sentinel.
pub(crate) fn chosen(
    told: &Value,
    names: Option<&[String]>,
    length: usize,
) -> HashMap<String, usize> {
    let mut result = HashMap::new();
    let Some(columns) = told["columns"].as_object() else {
        return result;
    };
    // Restrict lookups to the seven roles the reader can use. A large request
    // with irrelevant keys must not trigger a full scan per key.
    for role in PRICES.into_iter().chain(["volume", "date", "time"]) {
        let Some(choice) = columns.get(role) else {
            continue;
        };
        let pos = match choice {
            Value::Null => {
                result.insert(role.to_owned(), MISSING);
                continue;
            }
            Value::Number(n) => n.as_u64().and_then(|i| usize::try_from(i).ok()),
            Value::Bool(b) => Some(usize::from(*b)),
            Value::String(target) => names.and_then(|names| {
                names.iter().position(|name| name == target).or_else(|| {
                    let wanted = plain(target);
                    names.iter().position(|name| plain(name) == wanted)
                })
            }),
            _ => None,
        };
        if let Some(index) = pos.filter(|&i| i < length) {
            result.insert(role.to_owned(), index);
        }
    }
    result
}

#[derive(Clone, Debug, Default)]
pub(crate) struct Layout {
    pub separator: char,
    pub names: Option<Vec<String>>,
    pub line: u64,
    pub prices: [usize; 4],
    pub volume: usize,
    pub times: Vec<usize>,
    pub guessed: bool,
    pub alternatives: Vec<(&'static str, Vec<usize>)>,
    pub volumes: Vec<usize>,
    pub width: usize,
    // Once any volume is nonzero, mirror `volumes` in heading order, with
    // MISSING at positions that have never contributed a nonzero volume.
    pub active: Vec<usize>,
}

pub(crate) fn named_layout(found: Header, line: u64, told: &Value) -> Layout {
    let Header {
        names,
        times,
        separator,
        mut matches,
    } = found;
    let width = names.len();
    let selected = chosen(told, Some(&names), width);
    // Selecting one duplicate chooses the sibling columns at that ordinal.
    let mut choice = false;
    let mut group = 0;
    for (i, role) in PRICES.into_iter().enumerate() {
        if let Some(pos) = selected.get(role) {
            choice |= matches[i].len() > 1;
            if let Some(ordinal) = matches[i].iter().position(|p| p == pos) {
                group = group.max(ordinal);
            }
        }
    }
    let prices = std::array::from_fn(|i| {
        let options = &matches[i];
        selected
            .get(PRICES[i])
            .or_else(|| options.get(group))
            .or_else(|| options.first())
            .copied()
            .unwrap_or(MISSING)
    });
    let mut alternatives = Vec::new();
    if !choice {
        for i in [3, 0, 1, 2] {
            if matches[i].len() > 1 {
                alternatives.push((PRICES[i], std::mem::take(&mut matches[i])));
            }
        }
    }
    let mut volumes = std::mem::take(&mut matches[4]);
    let pick = selected.get("volume").copied().or_else(|| {
        if choice {
            volumes.get(group).copied()
        } else {
            None
        }
    });
    let volume = pick.or_else(|| volumes.first().copied()).unwrap_or(MISSING);
    if pick.is_some() || volumes.len() < 2 {
        volumes.clear();
    }
    Layout {
        separator,
        names: Some(names),
        line,
        prices,
        volume,
        times,
        guessed: false,
        alternatives,
        volumes,
        width,
        active: Vec::new(),
    }
}

fn column_question(role: &str, positions: &[usize]) -> Value {
    let columns: Vec<_> = positions
        .iter()
        .copied()
        .filter(|&pos| pos != MISSING)
        .map(|pos| (pos + 1).to_string())
        .collect();
    json!({"ask":"column", "role":role, "columns":columns})
}

impl Layout {
    pub(crate) fn name(&self, index: usize) -> &str {
        self.names
            .as_ref()
            .and_then(|names| names.get(index))
            .map_or("", String::as_str)
    }

    pub(crate) fn numeric(&self) -> impl Iterator<Item = usize> + '_ {
        let volumes = if self.volumes.is_empty() {
            std::slice::from_ref(&self.volume)
        } else {
            self.volumes.as_slice()
        };
        self.prices.into_iter().chain(volumes.iter().copied())
    }

    /// Called only after the selected prices and row width have been checked.
    /// Compare adjacent candidates to avoid reparsing one long cell for every
    /// duplicate heading in a wide file.
    pub(crate) fn price_question(&self, cells: &[impl AsRef<str>], comma: bool) -> Option<Value> {
        for (role, places) in &self.alternatives {
            if places
                .windows(2)
                .any(|pair| !same_number(cell(cells, pair[0]), cell(cells, pair[1]), comma))
            {
                return Some(column_question(role, places));
            }
        }
        None
    }

    /// The first active volume remains selected. A series of all zeroes is
    /// not an alternative until it supplies a nonzero amount, but after that
    /// a zero can disagree with another active column.
    pub(crate) fn choose_volume(
        &mut self,
        cells: &[impl AsRef<str>],
        comma: bool,
    ) -> Option<Value> {
        let mut first = None;
        let mut conflict = false;
        for (ordinal, &pos) in self.volumes.iter().enumerate() {
            let value = volume(cell(cells, pos), comma)
                .ok()
                .flatten()
                .unwrap_or(0.0);
            if value != 0.0 {
                if self.active.is_empty() {
                    self.active.resize(self.volumes.len(), MISSING);
                    self.volume = pos;
                }
                self.active[ordinal] = pos;
            } else if self.active.is_empty() || self.active[ordinal] == MISSING {
                continue;
            }
            conflict |= *first.get_or_insert(value) != value;
        }
        conflict.then(|| column_question("volume", &self.active))
    }
}

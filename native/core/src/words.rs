use crate::size::Size;
use chrono::{DateTime, NaiveDate, Timelike, Utc};
use serde_json::Value;

fn grouped(value: impl ToString) -> String {
    let mut text = value.to_string();
    if !text.bytes().all(|digit| digit.is_ascii_digit()) {
        return text;
    }
    let end = text.len();
    for offset in (3..end).step_by(3) {
        text.insert(end - offset, ',');
    }
    text
}

fn number(value: &Value) -> f64 {
    value
        .as_f64()
        .or_else(|| value.as_str()?.trim().parse().ok())
        .unwrap_or(f64::NAN)
}

fn decimal(value: f64) -> String {
    if value == 0.0 {
        "0".into()
    } else if value.abs() >= 1e21 {
        format!("{value:e}").replace('e', "e+")
    } else if value.abs() < 1e-6 {
        format!("{value:e}")
    } else {
        value.to_string()
    }
}

fn label(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Number(_) => decimal(number(value)),
        _ => String::new(),
    }
}

fn columns(values: &Value) -> &[Value] {
    match &values["columns"] {
        Value::Null => &[],
        Value::Array(names) => names,
        single => std::slice::from_ref(single),
    }
}

fn question(values: &Value) -> String {
    match values["ask"].as_str() {
        Some("day_stamp") => "Does the time on each daily bar mark the beginning or the end of that day (day_stamp)?".into(),
        Some("clock") => "The times don't say which clock they follow: the market's own, UTC or another one (clock).".into(),
        Some("day_first") => "The dates don't show whether the day or the month comes first (day_first).".into(),
        Some("decimal") => "The comma in the numbers can mean thousands or decimals (decimal).".into(),
        Some("column") => {
            let role = label(&values["role"]);
            let choices = columns(values)
                .iter()
                .map(|column| format!("number {}", label(column)))
                .collect::<Vec<_>>()
                .join(", ");
            format!("More than one column could be the {role}: {choices} (columns).")
        }
        _ => "The columns have no names that are known, and their order alone doesn't tell what they hold (columns).".into(),
    }
}

fn size_words(value: &Value) -> String {
    Size::named(&label(value))
        .map(|size| size.words())
        .unwrap_or_default()
}

fn doubles(count: usize, values: &Value) -> String {
    let same = number(&values["same"]);
    if count == 1 {
        let which = if same == 1.0 {
            "the same bar once more"
        } else {
            "another bar at the same time"
        };
        return format!("1 bar has a time that was there before: it is {which}.");
    }
    let different = number(&values["different"]);
    let repeated = if same == 1.0 { "is" } else { "are" };
    let changed = if different == 1.0 {
        "is another bar"
    } else {
        "are other bars"
    };
    format!(
        "{} bars have a time that was there before: {} of them {repeated} the same bar once more, {} {changed} at the same time.",
        grouped(count), grouped(decimal(same)), grouped(decimal(different))
    )
}

pub(crate) fn sentence(kind: &str, count: usize, of: Option<usize>, values: &Value) -> String {
    let amount = grouped(count);
    let total = grouped(of.unwrap_or_default());
    let say = |one: &'static str, many: &'static str| if count == 1 { one } else { many };
    let have = say("has", "have");
    let quantity = |key: &str| decimal(number(&values[key]));
    let no_trade = values["reason"] == "no_trade";
    match kind {
        "not_text" => "This file isn't readable text (UTF-8).".into(),
        "packed" => "This is a packed file or a workbook, not text. Unpack it, or save it as CSV.".into(),
        "separator" => "The columns can't be told apart: a comma, a semicolon, a tab or a vertical bar has to stand between them.".into(),
        "columns" if values.get("fields").is_some() => format!(
            "A row has {} fields, the heading {}: a field or a separator may be missing.",
            label(&values["fields"]), label(&values["headings"])
        ),
        "columns" => {
            let names = columns(values);
            let missing = if names.len() == 1 { "is no column" } else { "are no columns" };
            let list = names.iter().map(label).collect::<Vec<_>>().join(", ");
            format!("There {missing} named {list}.")
        }
        "question" => question(values),
        "empty" => "There is no bar in this file.".into(),
        "quote" => "A quotation mark is opened and never closed.".into(),
        "line_too_long" => "A line is far longer than any line of prices.".into(),
        "number" => format!("{amount} {} that should hold a number {}.", say("cell", "cells"), say("doesn't", "don't")),
        "time_form" => format!("{amount} {} can't be read.", say("time", "times")),
        "time_mixed" => format!("{amount} {} written in another form than the first one.", say("time is", "times are")),
        "time_rounded" => format!(
            "{amount} {} rounded by a spreadsheet, so the real {} lost. Take the file as it was downloaded.",
            say("time was", "times were"), say("one is", "ones are")
        ),
        "time_day_number" => format!(
            "{amount} {}, like 45292.5. Write {} as a date and a time.",
            say("time is a spreadsheet's day number", "times are a spreadsheet's day numbers"), say("it", "them")
        ),
        "time_zone_letters" => format!("{amount} {} zone by letters that mean more than one zone. Write UTC, or an offset from it.", say("time names its", "times name their")),
        "time_skipped" => format!("{amount} {} exist on the clock that was given, because it skips an hour there: the file most likely follows another clock.", say("time doesn't", "times don't")),
        "time_range" => format!("{amount} {} before 1970 or behind 2099.", say("time lies", "times lie")),
        "doubles" => doubles(count, values),
        "times_back" => format!("{amount} {} behind a bar that is later than {}.", say("bar stands", "bars stand"), say("it is", "they are")),
        "impossible_bar" => {
            let whose = say("its", "their");
            format!("{amount} {} can't be: {whose} high or low doesn't hold {whose} open and close.", say("bar", "bars"))
        }
        "volume_negative" => format!("{amount} {} a volume below zero.", say("bar has", "bars have")),
        "dates_only" => {
            let opens = if values["opens"] == "session" {
                "opens when the trading hours open that day"
            } else {
                "is taken to open at midnight UTC"
            };
            format!("The file has dates without a time; each bar {opens}.")
        }
        "day_unclear" => "The file does not tell whether each day stands at its beginning or at its end. If it is the end, every bar here comes one day late.".into(),
        "days_moved" => match values["stand"].as_str() {
            Some("day_end") => "The days in the file stand at their end. Each bar was moved to the opening of its day.",
            Some("day_before") => "The days in the file stand on the day before the one they describe. Each bar was moved to the opening of its day.",
            Some("close") => "The days in the file stand at the hour at which the market closes; each bar was moved to the opening of its day.",
            Some("midnight") => "The days in the file stand at midnight; each bar opens when the trading hours open that day.",
            _ => "The days in the file stand at midnight UTC, and this market's day begins at another hour; each bar opens when the trading hours open on the day that it names.",
        }.into(),
        "last_bar" => "The newest bar stands at another hour than the others: its day may not have been over when the file was made.".into(),
        "closings_moved" => format!("The times were said to be those at which the bars end: each bar was moved to its opening, {} earlier.", size_words(&values["bar"])),
        "lines_skipped" => format!("{amount} {} no bar, because there is no price in {}.", say("line gives", "lines give"), say("it", "them")),
        "decimal_point" => "The numbers are read with a point before the decimals: 17.200 is 17.2. If 17200 is meant, say that the decimal sign is a comma.".into(),
        "cut_short" => {
            let bars = number(&values["bars"]);
            let unit = if bars == 1.0 { "bar" } else { "bars" };
            let missing = format!("{} {unit}", grouped(decimal(bars)));
            match values["side"].as_str() {
                Some("both") => format!("The file is short by {missing} at the beginning and end of the time that was asked for."),
                Some("beginning") => format!("The file begins {missing} after the time that was asked for."),
                _ => format!("The file ends {missing} before the time that was asked for."),
            }
        }
        "bar_size_unclear" => "The distances between the bars don't tell how long a bar is.".into(),
        "bar_size_changes" => format!(
            "The bars change their size: {} at first, {} later.",
            size_words(&values["before"]), size_words(&values["after"])
        ),
        "missing_bars" => {
            let reason = if no_trade { ", because nobody traded." } else { ". Either nobody traded or the file has a hole." };
            format!("Inside the trading hours {amount} of {total} bars {} there{reason}", say("isn't", "aren't"))
        }
        "empty_days" => {
            let reason = if no_trade { ", because nobody traded." } else { ": a day off or a hole." };
            format!("On {amount} trading {} there is no bar at all{reason}", say("day", "days"))
        }
        "long_gaps" => format!(
            "In {amount} {} bars are missing between two others, {} in a row at most. Without the trading hours the check can't tell a hole from a closed market.",
            say("place", "places"), grouped(quantity("longest"))
        ),
        "outside_hours" => format!("{amount} of {total} bars {} outside the trading hours.", say("opens", "open")),
        "odd_hour" => "The days in the file all stand at one hour, at which this market's day neither begins nor ends: their dates may be those of another clock (clock).".into(),
        "closing_times" | "other_time_zone" => {
            let shift = if kind == "closing_times" {
                "those at which the bars end: one bar earlier".into()
            } else {
                let minutes = number(&values["move_minutes"]);
                let direction = if minutes > 0.0 { "later" } else { "earlier" };
                format!("those of another time zone: {} minutes {direction}", grouped(decimal(minutes.abs())))
            };
            format!(
                "The times look like {shift} {} percent of the bars would lie inside the hours, now {} percent do.",
                quantity("inside_moved"), quantity("inside_now")
            )
        }
        "no_summer_time" => "The first bar of the day moves by an hour in spring and autumn: these times don't follow the market's summer time.".into(),
        "zero_price" => format!("{amount} of {total} bars {have} a price of zero. A run would take it for a real price."),
        "jumps" => {
            let reason = if values["reason"] == "proven" { " The market really did that: every price is proven." } else { "" };
            format!(
                "{amount} {} more than {} times as far as usual and the next {} it back.{reason}",
                say("bar moves", "bars move"), quantity("times"), say("one takes", "ones take")
            )
        }
        "splits" => format!("In {amount} {} the price changes by a whole ratio from one bar to the next and stays there, as after a split.", say("place", "places")),
        "volume_unit" => {
            let direction = if values["larger"] == "before" { "less than" } else { "as much as" };
            let comparison = format!("about {} times {direction} before", grouped(quantity("times")));
            if count == 1 {
                format!("From one day on the volume counts {comparison} and stays there: the file seems to be put together from two that count it in different units.")
            } else {
                format!("On {amount} days the volume begins to count something else, the first time {comparison}: the file seems to be put together from several that count it in different units.")
            }
        }
        "still" => format!("In {amount} {} the price doesn't move at all, {} bars at most.", say("stretch", "stretches"), grouped(quantity("longest"))),
        "off_step" => format!("{amount} of {total} prices {} not a whole multiple of the market's smallest price step.", say("is", "are")),
        "no_volume" if of == Some(count) => "The file has no volume; a script that asks for it reads na.".into(),
        "no_volume" => format!("{amount} of {total} bars {have} no volume; a script that asks for it reads na there."),
        "zero_volume" => format!("{amount} of {total} bars {have} a volume of zero."),
        _ => String::new(),
    }
}

fn clock_dates(finding: &Value) -> Option<String> {
    let shown = finding["places"].as_array()?;
    let first = shown.first()?;
    let places = shown.len() as u64 + finding["more_places"].as_u64()?;
    let date = |key: &str| {
        let iso = first[key].as_str()?.get(..10)?;
        Some(
            NaiveDate::parse_from_str(iso, "%Y-%m-%d")
                .ok()?
                .format("%-d %B %Y")
                .to_string(),
        )
    };
    let start = date("from")?;
    let end = date("to")?;
    if start == end && places == 1 {
        let count = finding["count"].as_u64()?;
        return Some(if count == 1 {
            format!("On {start} the bar is")
        } else {
            format!("On {start} {} bars are", grouped(count))
        });
    }
    let mut when = if start == end {
        format!("On {start}")
    } else {
        format!("From {start} to {end}")
    };
    if places > 1 {
        let more = places - 1;
        let unit = if more == 1 { "stretch" } else { "stretches" };
        when.push_str(&format!(" (and {} more {unit})", grouped(more)));
    }
    Some(format!("{when} they are"))
}

/// Enrich the ordinary clock sentence when the check proved a better set of openings.
/// The additional evidence affects the prose, not the public `values` object.
pub(crate) fn clock_sentence(
    finding: &Value,
    move_minutes: i64,
    holes: usize,
    missing: usize,
) -> Option<String> {
    let kind = finding["kind"].as_str()?;
    let values = &finding["values"];
    let now = number(values.get("openings_now")?);
    let moved = number(values.get("openings_moved")?);
    let total = finding["of"].as_u64()?;
    let all = moved == total as f64;
    let fit = if all {
        format!("all {}", grouped(total))
    } else {
        format!("{} of {}", grouped(decimal(moved)), grouped(total))
    };
    let direction = |positive| if positive { "later" } else { "earlier" };
    let mut message = if kind == "closing_times" && values.get("inside_now").is_some() {
        finding["text"].as_str()?.to_owned()
    } else if kind == "no_summer_time" {
        let base = finding["text"].as_str()?;
        let dates = clock_dates(finding)?;
        let early = if move_minutes > 0 { "early" } else { "late" };
        let mut text = format!("{base} {dates} an hour {early}");
        if all {
            text.push_str("; the rest opens with the market.");
        } else {
            text.push_str(&format!(". After the change {fit} bars would fit."));
        }
        text
    } else if kind == "other_time_zone"
        && values.get("move_minutes").is_some()
        && values.get("move_minutes_summer").is_some()
        && number(&values["move_minutes"]) != number(&values["move_minutes_summer"])
    {
        let mut winter = number(&values["move_minutes"]);
        let mut summer = number(&values["move_minutes_summer"]);
        let unit = if winter % 60.0 == 0.0 && summer % 60.0 == 0.0 {
            winter /= 60.0;
            summer /= 60.0;
            if winter.abs() == 1.0 {
                "hour"
            } else {
                "hours"
            }
        } else if winter.abs() == 1.0 {
            "minute"
        } else {
            "minutes"
        };
        let mut second = grouped(decimal(summer.abs()));
        if (summer > 0.0) != (winter > 0.0) {
            second.push(' ');
            second.push_str(direction(summer > 0.0));
        }
        format!(
            "The clock of this file goes with the market's summer time. \
             {} {unit} {} in winter and {second} in summer, {fit} would open when the market does.",
            grouped(decimal(winter.abs())),
            direction(winter > 0.0)
        )
    } else {
        let verb = if now == 1.0 { "opens" } else { "open" };
        let amount = match move_minutes.unsigned_abs() {
            60 => "One hour".into(),
            n if n % 60 == 0 => format!("{} hours", grouped(n / 60)),
            1 => "1 minute".into(),
            n => format!("{} minutes", grouped(n)),
        };
        let complete = if all && holes == 0 {
            ", and nothing would be missing"
        } else {
            ""
        };
        format!(
            "{} of {} bars {verb} when the market does. {amount} {} {fit} would{complete}.",
            grouped(decimal(now)),
            grouped(total),
            direction(move_minutes > 0)
        )
    };
    if holes != 0 && kind != "closing_times" {
        message.push_str(" The gaps inside the trading hours stay as they are.");
    }
    if values["either_way"] == true {
        let alternative = if kind == "closing_times" {
            "and the last bar of each day is from after the close".to_owned()
        } else if number(&values["inside_now"]) < 100.0 && move_minutes < 0 {
            "and the last bar before each break is from after the close".to_owned()
        } else {
            let verb = if missing == 1 { "is" } else { "are" };
            format!(
                "the bars are cut at full hours, and only {} {verb} missing",
                grouped(missing)
            )
        };
        message.push_str(&format!(
            " Or the clock is right, {alternative}. If so, say that the clock is right."
        ));
    }
    Some(message)
}

fn when(milliseconds: i64) -> Option<String> {
    let time = DateTime::<Utc>::from_timestamp_millis(milliseconds)?;
    let pattern = if time.second() == 0 {
        "%-d %B %Y %H:%M"
    } else {
        "%-d %B %Y %H:%M:%S"
    };
    Some(time.format(pattern).to_string())
}

pub(crate) fn summary(
    rows: usize,
    first: Option<i64>,
    last: Option<i64>,
    size: Option<Size>,
    verdict: &str,
    findings: &[Value],
) -> String {
    let grade = if verdict == "clean" { "note" } else { verdict };
    let count = findings
        .iter()
        .filter(|finding| finding["grade"] == grade)
        .count();
    if count == 1 && findings.iter().any(|finding| finding["kind"] == "question") {
        return "The file leaves a question open. It can be read once that is answered.".into();
    }

    let length = size
        .map(|size| format!(" of {}", size.words()))
        .unwrap_or_default();
    let bars = match (first.and_then(when), last.and_then(when)) {
        (Some(start), Some(_)) if rows == 1 => format!("1 bar{length}, {start} UTC."),
        (Some(start), Some(end)) => {
            format!("{} bars{length}, from {start} to {end} UTC.", grouped(rows))
        }
        _ => "No bar could be read.".into(),
    };
    let amount = grouped(count);
    let plural = if count == 1 { "" } else { "s" };
    let ending = match verdict {
        "stop" => {
            let have = if count == 1 { "has" } else { "have" };
            format!("The file can't be run as it is: {amount} thing{plural} {have} to be repaired first.")
        }
        "wrong" => {
            let are = if count == 1 { "is" } else { "are" };
            format!("The file can be run, but its results would most likely be false: {amount} thing{plural} {are} wrong.")
        }
        "look" => format!("The file can be run; {amount} thing{plural} to look at."),
        "clean" if count == 0 => "Nothing was found.".into(),
        "clean" => format!("Nothing was found that needs a look; {amount} note{plural}."),
        _ => return bars,
    };
    format!("{bars} {ending}")
}

#[cfg(test)]
mod tests {
    use super::{sentence, summary, Size};
    use serde_json::json;

    #[test]
    fn each_count_has_its_own_grouping_and_agreement() {
        assert_eq!(
            sentence("zero_volume", 1, Some(3_456_789), &json!({})),
            "1 of 3,456,789 bars has a volume of zero."
        );
        let repeats = json!({"same": 1_000, "different": 1});
        assert_eq!(
            sentence("doubles", 1_001, None, &repeats),
            "1,001 bars have a time that was there before: 1,000 of them are the same bar once more, 1 is another bar at the same time."
        );
    }

    #[test]
    fn ratios_and_shares_keep_decimals_but_drop_trailing_zeroes() {
        let comparison = json!({"times": 3.7, "larger": "behind"});
        assert_eq!(
            sentence("volume_unit", 1, None, &comparison),
            "From one day on the volume counts about 3.7 times as much as before and stays there: the file seems to be put together from two that count it in different units."
        );
        let shift = json!({"move_minutes": -90, "inside_moved": 100.0, "inside_now": 71.2});
        assert_eq!(
            sentence("other_time_zone", 3, None, &shift),
            "The times look like those of another time zone: 90 minutes earlier 100 percent of the bars would lie inside the hours, now 71.2 percent do."
        );
    }

    #[test]
    fn column_names_and_numbers_keep_their_order() {
        let missing = json!({"columns": "volume"});
        let choice = json!({"ask": "column", "role": "open", "columns": ["7", "2"]});
        assert_eq!(
            sentence("columns", 2, None, &missing),
            "There is no column named volume."
        );
        assert_eq!(
            sentence("question", 1, None, &choice),
            "More than one column could be the open: number 7, number 2 (columns)."
        );
    }

    #[test]
    fn a_reason_replaces_speculation() {
        let vouched = json!({"reason": "no_trade"});
        assert_eq!(
            sentence("missing_bars", 1, Some(24), &vouched),
            "Inside the trading hours 1 of 24 bars isn't there, because nobody traded."
        );
        assert_eq!(
            sentence("empty_days", 2, None, &json!({})),
            "On 2 trading days there is no bar at all: a day off or a hole."
        );
    }

    #[test]
    fn summaries_show_seconds_only_when_nonzero_and_never_milliseconds() {
        let size = Size::named("1");
        assert_eq!(
            summary(1_234, Some(999), Some(86_461_001), size, "clean", &[]),
            "1,234 bars of 1 minute, from 1 January 1970 00:00 to 2 January 1970 00:01:01 UTC. Nothing was found."
        );
        assert_eq!(
            summary(
                1,
                Some(1_999),
                Some(1_999),
                None,
                "clean",
                &[json!({"grade":"note"})]
            ),
            "1 bar, 1 January 1970 00:00:01 UTC. Nothing was found that needs a look; 1 note."
        );
    }

    #[test]
    fn only_findings_at_the_verdict_grade_count_not_their_occurrences() {
        let findings = [
            json!({"grade":"wrong", "count":17}),
            json!({"grade":"stop"}),
            json!({"grade":"look"}),
            json!({"grade":"stop"}),
            json!({"grade":"note"}),
            json!({"grade":"note"}),
        ];
        for (verdict, ending) in [
            ("stop", "The file can't be run as it is: 2 things have to be repaired first."),
            ("wrong", "The file can be run, but its results would most likely be false: 1 thing is wrong."),
            ("look", "The file can be run; 1 thing to look at."),
            ("clean", "Nothing was found that needs a look; 2 notes."),
        ] {
            assert_eq!(
                summary(0, None, None, None, verdict, &findings),
                format!("No bar could be read. {ending}")
            );
        }
    }

    #[test]
    fn a_lone_blocking_question_replaces_the_whole_summary() {
        let findings = [
            json!({"kind":"question", "grade":"stop"}),
            json!({"grade":"note"}),
        ];
        assert_eq!(
            summary(1, Some(0), Some(0), None, "stop", &findings),
            "The file leaves a question open. It can be read once that is answered."
        );
    }

    #[test]
    fn out_of_range_milliseconds_do_not_break_reporting() {
        assert_eq!(
            summary(2, Some(i64::MIN), Some(i64::MAX), None, "clean", &[]),
            "No bar could be read. Nothing was found."
        );
    }
}

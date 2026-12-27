use crate::{
    intervals,
    ordering::Order,
    reader::PRICES,
    report::{without_hours, Report, Spots},
    schedule::Schedule,
    size::{Size, Unit},
    stamp::DAY,
    storage::BarStore,
};
use serde_json::{json, Value};

struct Summary {
    ordered: bool,
    volume: bool,
    below: bool,
}

fn check_order(rows: &BarStore, order: &Order, report: &mut Report) -> Result<Summary, String> {
    let mut back = Spots::default();
    let mut impossible = Spots::default();
    let mut negative = Spots::default();
    let mut latest = i64::MIN;
    let (mut volume, mut below) = (false, false);
    for (index, bar) in rows.iter().enumerate() {
        let [open, high, low, close] = bar.prices;
        let bad_low = low > open.min(close);
        let bad_high = high < open.max(close);
        let repeated = order.repeated(index);
        volume |= !bar.volume.is_nan();
        below |= bar.prices.iter().any(|price| *price < 0.0);
        if bar.volume < 0.0 {
            negative.next(index, bar.line, Some(bar.time), Some("volume"));
        }
        if bad_low || bad_high {
            impossible.next(index, bar.line, Some(bar.time), None);
        }
        if !repeated && bar.time < latest {
            back.next(index, bar.line, Some(bar.time), None);
        }
        if report.engine.is_none() {
            let refusal = if bar.volume < 0.0 {
                Some((
                    "volume_negative",
                    "volume must be non-negative finite or NaN (unavailable)",
                ))
            } else if bad_low {
                Some(("impossible_bar", "low must not exceed open or close"))
            } else if bad_high {
                Some(("impossible_bar", "high must not be below open or close"))
            } else if bar.time <= latest {
                let kind = if repeated { "doubles" } else { "times_back" };
                Some((kind, "timestamp must be strictly increasing"))
            } else {
                None
            };
            report.engine =
                refusal.map(|(kind, message)| (kind, format!("bar[{index}].{message}")));
        }
        latest = latest.max(bar.time);
    }
    rows.status()?;
    let ordered = back.count == 0 || order.descending();
    let doubles = order.doubles(rows)?;
    let values = json!({"same":order.same,"different":doubles.count - order.same});
    let total = Some(rows.len());
    report.tell("doubles", "stop", doubles, total, values);
    report.tell("times_back", "stop", back, total, json!({}));
    report.tell("impossible_bar", "stop", impossible, total, json!({}));
    report.tell("volume_negative", "stop", negative, total, json!({}));
    Ok(Summary {
        ordered,
        volume,
        below,
    })
}

fn on_step(price: f64, step: f64) -> bool {
    let steps = price / step;
    if !steps.is_finite() {
        return false;
    }
    let nearest = (steps + 0.5).floor();
    (steps - nearest).abs() <= 1e-6 + steps.abs() * 1e-15
        || (f64::from(price as f32) == price && f64::from((nearest * step) as f32) == price)
}

fn prices(rows: &BarStore, report: &mut Report, step: Option<f64>, summary: &Summary) {
    let mut zero_price = Spots::default();
    let mut no_volume = Spots::default();
    let mut zero_volume = Spots::default();
    let mut off = Spots::default();
    // The reference compares the first group of twenty and the last two groups.
    let (mut first, mut previous, mut current) = (0, 0, 0);
    let mut eligible = 0usize;
    for (index, bar) in rows.iter().enumerate() {
        if summary.volume && bar.volume.is_nan() {
            no_volume.next(index, bar.line, Some(bar.time), Some("volume"));
        }
        if bar.volume == 0.0 {
            zero_volume.next(index, bar.line, Some(bar.time), Some("volume"));
        }
        if !summary.below && bar.prices.contains(&0.0) {
            zero_price.next(index, bar.line, Some(bar.time), None);
            continue;
        }
        if let Some(tick) = step {
            if eligible % 20 == 0 {
                previous = std::mem::take(&mut current);
            }
            for (price, column) in bar.prices.into_iter().zip(PRICES) {
                if !on_step(price, tick) {
                    off.next(index, bar.line, Some(bar.time), Some(column));
                    current += 1;
                    first += usize::from(eligible < 20);
                }
            }
            eligible += 1;
        }
    }
    if step.is_none() {
        report.unchecked.push(json!({"kinds":["off_step"],"needs":["mintick"],
            "text":"Whether the prices lie on the market's price step: the price step (mintick) wasn't given."}));
    } else if off.count > 0 {
        let last = eligible.div_ceil(20).saturating_sub(2);
        let fits = first < eligible.min(20) || previous + current < eligible - last * 20;
        report.tell(
            "off_step",
            if fits { "note" } else { "wrong" },
            off,
            Some(eligible * 4),
            json!({}),
        );
    }
    report.tell(
        "zero_price",
        "wrong",
        zero_price,
        Some(rows.len()),
        json!({}),
    );
    report.tell("no_volume", "note", no_volume, Some(rows.len()), json!({}));
    report.tell(
        "zero_volume",
        "note",
        zero_volume,
        Some(rows.len()),
        json!({}),
    );
}

fn all(bars: &BarStore) -> Spots {
    let mut spots = Spots::default();
    if !bars.is_empty() {
        let first = bars.at(0);
        spots.add(
            Some(first.line),
            Some(first.time),
            Some(bars.at(bars.len() - 1).time),
            bars.len(),
            None,
        );
    }
    spots
}

fn calendar(
    bars: &BarStore,
    size: Option<Size>,
    ordered: bool,
    missing_hours: impl Fn() -> Value,
    options: &Value,
    schedule: Option<&Schedule>,
    report: &mut Report,
) -> Result<(), String> {
    let count = bars.len();
    let at = |index| bars.at(index);
    if size.is_none() {
        report.tell(
            "bar_size_unclear",
            "look",
            all(bars),
            Some(count),
            json!({}),
        );
    }
    let mut mixed = false;
    let mut changed = false;
    if let Some((before, after, spots)) = ordered.then(|| intervals::changes(count, at)).flatten() {
        mixed = before.ms.max(after.ms) >= DAY;
        changed = true;
        report.tell_changes(
            spots,
            count,
            json!({"before":before.name(),"after":after.name()}),
        );
    }
    let size = size.filter(|_| !changed);
    if let Some(step) = size {
        intervals::cut_short(
            at(0),
            at(count - 1).time,
            step,
            schedule,
            &options["asked"],
            report,
        )?;
    }
    if let Some(market) = schedule {
        if !mixed {
            market.check(count, at, size, ordered, report)?;
        }
    } else {
        report.unchecked.push(missing_hours());
        if let Some(step) = size.filter(|_| ordered) {
            let holes = intervals::gaps(count, at, step);
            let longest = holes.longest;
            report.tell("long_gaps", "note", holes, None, json!({"longest":longest}));
        }
    }
    let hours = schedule.is_some();
    let missing = if hours {
        vec!["missing_bars", "closing_times"]
    } else {
        vec!["long_gaps"]
    };
    if !ordered {
        let mut kinds = vec!["bar_size_changes"];
        if hours {
            kinds.extend(["missing_bars", "empty_days"]);
        } else {
            kinds.push("long_gaps");
        }
        kinds.extend(["jumps", "splits", "volume_unit", "still"]);
        report.unchecked.push(json!({"kinds":kinds,"needs":["readable_file"],
            "text":"Which bars are missing, and how the price goes from bar to bar: that shows only once the bars stand in the order of their times."}));
    } else if hours && mixed {
        report.unchecked.push(json!({"kinds":missing_hours()["kinds"],"needs":["readable_file"],
            "text":"Which bars should be there, and whether the clock is right: that shows only once all bars have one size."}));
    } else if changed {
        report
            .unchecked
            .push(json!({"kinds":missing,"needs":["readable_file"],
            "text":"Which bars are missing: that shows only once all bars have one size."}));
    } else if size.is_none() {
        report.unchecked.push(json!({"kinds":missing,"needs":["bar"],
            "text":"Which bars are missing: the file doesn't show how long a bar is, and it wasn't given (bar)."}));
    }
    bars.status()
}

fn volume(bars: &BarStore, size: Option<Size>, descending: bool, report: &mut Report) {
    let separate = size.is_some_and(|s| matches!(s.unit, Unit::Week | Unit::Month));
    let mut first = None;
    let mut spots = Spots::default();
    crate::volume::visit(bars, separate, descending, |change| {
        first.get_or_insert_with(|| json!({"times":change.times,"larger":change.larger}));
        let start = bars.at(change.start);
        let end = bars.at(change.end - 1);
        spots.add(
            Some(start.line),
            Some(start.time),
            Some(end.time),
            change.end - change.start,
            None,
        );
        spots.annotate("ratio", json!(change.ratio));
        spots.annotate("measured", json!(change.measured));
    });
    if let Some(values) = first {
        report.tell("volume_unit", "look", spots, None, values);
    }
}

pub(crate) fn run(
    rows: &BarStore,
    mut report: Report,
    facts: &Value,
    options: &Value,
    question: bool,
    schedule: Option<&Schedule>,
    clocks: &crate::Clocks,
) -> Result<Value, String> {
    let order = Order::new(rows)?;
    let summary = check_order(rows, &order, &mut report)?;
    let bars = order.chronological(rows);
    let size = options["bar"]
        .as_str()
        .and_then(Size::option)
        .or_else(|| Size::infer(bars.iter().map(|bar| bar.time)));
    let first = bars.iter().next().map(|bar| bar.time);
    let last = bars.iter().next_back().map(|bar| bar.time);
    if question || bars.is_empty() {
        report.unreadable(bars.is_empty());
    } else {
        calendar(
            bars,
            size,
            summary.ordered,
            || without_hours(facts, clocks),
            options,
            schedule,
            &mut report,
        )?;
        let tick = facts["mintick"].as_f64().filter(|tick| *tick > 0.0);
        if summary.ordered {
            crate::course::check(rows.iter(), tick, &mut report);
            if summary.volume {
                volume(bars, size, order.descending(), &mut report);
            }
        }
        prices(rows, &mut report, tick, &summary);
        if !summary.volume {
            report.tell("no_volume", "note", all(bars), Some(bars.len()), json!({}));
        }
    }
    bars.status()?;
    Ok(report.finish(
        facts,
        rows.len(),
        (first, last),
        size,
        summary.volume,
        options,
    ))
}

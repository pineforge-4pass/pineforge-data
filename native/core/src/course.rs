use crate::report::{Report, Spots};
use serde_json::{json, Value};
use std::collections::{BTreeMap, VecDeque};

const TIMES: usize = 10;
#[cfg(test)]
type Row = (u64, i64, [f64; 4]);
type VolumeRow = (u64, i64, [f64; 4], Option<f64>);
const LIMIT: usize = 20;
const GROUP: usize = 100;
const FLAT: usize = 10;

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Course {
    pub jumps: Finding,
    pub splits: Finding,
    pub still: Finding,
    pub decimals: Option<usize>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Finding {
    pub count: usize,
    pub of: Option<usize>,
    pub places: Vec<Place>,
    pub more_places: usize,
    pub longest: usize,
    pub no_rule: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Place {
    pub line: u64,
    pub from: i64,
    pub to: i64,
    pub count: usize,
    pub percent: Option<f64>,
    pub ratio: Option<(f64, f64)>,
    pub no_rule: bool,
}

pub(crate) fn check(
    rows: impl Iterator<Item = crate::Bar> + Clone,
    tick: Option<f64>,
    report: &mut Report,
) {
    let input = rows.map(|bar| {
        (
            bar.line,
            bar.time,
            bar.prices,
            (!bar.volume.is_nan()).then_some(bar.volume),
        )
    });
    let result = with_volume(input, tick);
    result.jumps.tell(report, "jumps", json!({"times": TIMES}));
    let values = result
        .decimals
        .map_or_else(|| json!({}), |n| json!({"decimals": n}));
    result.splits.tell(report, "splits", values);
    result
        .still
        .tell(report, "still", json!({"longest": result.still.longest}));
}

#[cfg(test)]
fn course(rows: &[Row], tick: Option<f64>) -> Course {
    let bars = rows
        .iter()
        .map(|&(line, time, prices)| (line, time, prices, None));
    with_volume(bars, tick)
}

fn with_volume(rows: impl Iterator<Item = VolumeRow> + Clone, tick: Option<f64>) -> Course {
    let mut count = 0;
    let mut below_zero = false;
    let mut largest = 0.0_f64;
    let mut previous = None;
    let mut descending = None;
    let mut stream = Stream::default();
    let mut without_zero = None;
    for (line, time, prices, volume) in rows.clone() {
        count += 1;
        for price in prices {
            below_zero |= price < 0.0;
            largest = largest.max(price.abs());
        }
        if below_zero {
            without_zero = None;
        }
        // The caller checked that first occurrences are ordered. A time behind
        // this frontier is a repeat even if the copies are far apart.
        if let Some(last) = previous {
            if last == time || *descending.get_or_insert(last > time) != (last > time) {
                continue;
            }
        }
        previous = Some(time);
        let [open, high, low, close] = prices;
        if !prices.into_iter().all(f64::is_finite)
            || low > open.min(close)
            || high < open.max(close)
        {
            continue;
        }
        let bar = Bar {
            line,
            time,
            open,
            high,
            low,
            close,
            volume,
        };
        let reversed = descending.unwrap_or(false);
        // A negative anywhere (including an impossible or repeated bar)
        // makes earlier zeroes legitimate. Fork only at the first zero.
        if !below_zero && low == 0.0 {
            without_zero.get_or_insert_with(|| stream.clone());
        } else if let Some(other) = &mut without_zero {
            other.push(bar, reversed);
        }
        stream.push(bar, reversed);
    }
    let mut result = without_zero
        .unwrap_or(stream)
        .finish(descending.unwrap_or(false));
    result.jumps.of = Some(count);
    result.divisions(
        rows,
        tick.filter(|value| value.is_finite() && *value > 0.0),
        largest,
    );
    result
}

#[derive(Clone, Default)]
struct Stream {
    initial: Vec<Bar>,
    window: VecDeque<Bar>,
    study: Study,
    result: Course,
}

impl Stream {
    fn push(&mut self, bar: Bar, descending: bool) {
        self.study.count += 1;
        if self.study.count <= GROUP + 1 {
            self.initial.push(bar);
            if self.study.count == GROUP + 1 {
                self.begin(descending);
            }
        } else {
            self.advance(bar, descending);
        }
    }

    fn begin(&mut self, descending: bool) {
        self.study.pause = pause_after(self.initial.iter().copied());
        for bar in std::mem::take(&mut self.initial) {
            self.advance(bar, descending);
        }
    }

    fn advance(&mut self, bar: Bar, descending: bool) {
        let window = &mut self.window;
        let index = if descending {
            window.push_front(bar);
            3
        } else {
            window.push_back(bar);
            window.len().saturating_sub(4)
        };
        if (1..window.len()).contains(&index) {
            self.study
                .inspect(window, index, descending, &mut self.result);
        }
        if window.len() == 7 {
            if descending {
                window.pop_back();
            } else {
                window.pop_front();
            }
        }
    }

    fn finish(mut self, descending: bool) -> Course {
        if !self.initial.is_empty() {
            self.begin(descending);
        }
        let window = &self.window;
        if descending {
            for index in (1..window.len().min(3)).rev() {
                self.study.inspect(window, index, true, &mut self.result);
            }
        } else {
            for index in window.len().saturating_sub(3).max(1)..window.len() {
                self.study.inspect(window, index, false, &mut self.result);
            }
        }
        self.study.finish(descending, &mut self.result);
        self.result
    }
}

#[derive(Clone, Copy)]
struct Bar {
    line: u64,
    time: i64,
    open: f64,
    high: f64,
    low: f64,
    close: f64,
    volume: Option<f64>,
}

impl Bar {
    fn place(self) -> Place {
        Place {
            line: self.line,
            from: self.time,
            to: self.time,
            count: 1,
            ..Place::default()
        }
    }

    fn movement(self, basis: f64) -> f64 {
        distance(self.high, basis).max(distance(self.low, basis))
    }

    fn flat_after(self, before: Self) -> bool {
        self.high == self.low
            && before.high == before.low
            && self.close == before.close
            && (self.volume.unwrap_or(0.0) == 0.0 || self.volume == before.volume)
    }
}

fn distance(price: f64, basis: f64) -> f64 {
    if price == basis {
        0.0
    } else if price > 0.0 && basis > 0.0 {
        (price / basis).ln().abs()
    } else {
        f64::INFINITY
    }
}

fn percent(price: f64, basis: f64) -> Option<f64> {
    let change = (price / basis - 1.0) * 1000.0;
    let lower = change.floor();
    let rounded = if change - lower >= 0.5 {
        lower + 1.0
    } else {
        lower
    };
    rounded.is_finite().then_some(rounded / 10.0)
}

impl Place {
    fn extend(&mut self, bar: Bar) {
        if bar.time < self.from {
            self.from = bar.time;
            self.line = bar.line;
        }
        self.to = self.to.max(bar.time);
        self.count += 1;
    }
}

impl Finding {
    fn tell(&self, report: &mut Report, kind: &str, values: Value) {
        if self.count == 0 {
            return;
        }
        let mut spots = Spots::default();
        for place in &self.places {
            spots.add(
                Some(place.line),
                Some(place.from),
                Some(place.to),
                place.count,
                None,
            );
            if let Some(percent) = place.percent {
                spots.annotate("percent", json!(percent));
            }
            if let Some((by, times)) = place.ratio {
                spots.annotate("ratio", json!(format!("{by:.0}:{times:.0}")));
            }
            if place.no_rule {
                spots.annotate("no_rule", json!(true));
            }
        }
        spots.set_totals(
            self.count,
            self.places.len() + self.more_places,
            self.longest,
        );
        report.tell(kind, "look", spots, self.of, values);
        if self.no_rule {
            if let Some(item) = report.findings.last_mut() {
                item["no_rule"] = json!(true);
            }
        }
    }

    // Measurements can mature at different times. Sample the first twenty
    // judgements, then sort them for display, as in the Python report.
    fn record(&mut self, place: Place) {
        self.count += place.count;
        self.longest = self.longest.max(place.count);
        if self.places.len() < LIMIT {
            self.places.push(place);
        } else {
            self.more_places += 1;
        }
    }

    fn add(&mut self, place: Place, latest: bool, count: usize) {
        self.count += count;
        self.longest = self.longest.max(place.count);
        let mut index = self
            .places
            .partition_point(|other| other.from <= place.from);
        if self.places.len() == LIMIT {
            self.more_places += 1;
            if latest {
                if index == 0 {
                    return;
                }
                self.places.remove(0);
                index -= 1;
            } else if index == LIMIT {
                return;
            } else {
                self.places.pop();
            }
        }
        self.places.insert(index, place);
    }

    fn merge(&mut self, other: Self, latest: bool) {
        self.count += other.count;
        self.more_places += other.more_places;
        self.longest = self.longest.max(other.longest);
        for place in other.places {
            self.add(place, latest, 0);
        }
    }
}

fn pairs(mut bars: impl Iterator<Item = Bar>) -> impl Iterator<Item = (Bar, Bar)> {
    let mut previous = bars.next();
    bars.filter_map(move |bar| previous.replace(bar).map(|last| (last, bar)))
}

fn pause_after(bars: impl Iterator<Item = Bar>) -> u64 {
    let mut gaps: Vec<_> = pairs(bars)
        .take(GROUP)
        .map(|(last, bar)| bar.time.abs_diff(last.time))
        .collect();
    gaps.sort_unstable();
    let mut usual = 0;
    let mut most = 0;
    for group in gaps.chunk_by(|left, right| left == right) {
        if group.len() > most {
            usual = group[0];
            most = group.len();
        }
    }
    usual.saturating_add(usual / 2)
}

#[derive(Clone, Copy)]
struct Movement {
    relative: f64,
    absolute: f64,
}

impl Movement {
    fn new(bar: Bar, basis: f64) -> Self {
        Self {
            relative: bar.movement(basis),
            absolute: (bar.high - basis).max(basis - bar.low),
        }
    }

    fn median(sample: &[Self]) -> Self {
        let middle = |field: fn(&Self) -> f64| {
            let mut values = [0.0; GROUP];
            for (slot, movement) in values.iter_mut().zip(sample) {
                *slot = field(movement);
            }
            *values[..sample.len()]
                .select_nth_unstable_by(sample.len() / 2, f64::total_cmp)
                .1
        };
        Self {
            relative: middle(|item| item.relative),
            absolute: middle(|item| item.absolute),
        }
    }
}

#[derive(Clone, Copy)]
struct Candidate {
    place: Place,
    distance: f64,
    basis: f64,
    opening: f64,
    times: f64,
}

impl Candidate {
    fn judge(self, usual: Movement, result: &mut Course) {
        let floor = usual.absolute / self.basis / 2.0;
        if self.distance > self.times * usual.relative.max(floor) {
            if self.place.ratio.is_some() {
                result.splits.record(self.place);
            } else {
                result.jumps.record(self.place);
            }
        }
    }
}

#[derive(Clone, Default)]
struct Measure {
    group: Vec<Movement>,
    history: Vec<Movement>,
    typical: Option<Movement>,
    pending: Vec<Candidate>,
}

impl Measure {
    fn update(&mut self, result: &mut Course) {
        if self.history.len() == 50 {
            self.history.remove(0);
        }
        self.history.push(Movement::median(&self.group));
        self.group.clear();
        let recent = &self.history[self.history.len().saturating_sub(5)..];
        let mut typical = Movement::median(recent);
        typical.relative = typical
            .relative
            .max(Movement::median(&self.history).relative);
        self.typical = Some(typical);
        for candidate in self.pending.drain(..) {
            candidate.judge(typical, result);
        }
    }

    fn sample(&mut self, movement: Movement, result: &mut Course) {
        self.group.push(movement);
        if self.group.len() == GROUP {
            self.update(result);
        }
    }

    fn judge(&mut self, candidate: Candidate, result: &mut Course) {
        if let Some(typical) = self.typical {
            candidate.judge(typical, result);
        } else {
            // At most one jump and one split per nonzero movement before
            // the first batch of 100 establishes the threshold.
            self.pending.push(candidate);
        }
    }
}

#[derive(Clone, Default)]
struct Study {
    pause: u64,
    measures: [Measure; 2],
    count: usize,
    run: Option<Place>,
    short: usize,
    long: usize,
    stretches: BTreeMap<usize, Finding>,
    negative: usize,
    dip: Option<(Place, f64, f64)>,
    dips: Finding,
}

impl Study {
    fn end_stretch(&mut self) {
        if let Some(run) = self.run.take() {
            if run.count < FLAT {
                self.short += run.count - 1;
            } else {
                self.long += run.count;
                // Each short run contributes at most 8 repeats per 9 bars.
                // Even for usize::MAX bars, -3 ln(100 n) / ln(8/9) < 1250
                // on a 64-bit host. All longer runs always qualify together.
                let bucket = self.stretches.entry(run.count.min(1250)).or_default();
                bucket.add(run, false, 1);
            }
        }
    }

    fn finish(mut self, descending: bool, result: &mut Course) {
        self.end_stretch();
        for measure in &mut self.measures {
            if measure.typical.is_none() && measure.group.len() >= 5 {
                measure.update(result);
            }
        }
        // Fewer than five moves across pauses: judge only the waiting
        // splits against the ordinary moves, using the higher price.
        if let Some(ordinary) = self.measures[0].typical {
            for mut candidate in self.measures[1].pending.drain(..) {
                if candidate.place.ratio.is_some() {
                    candidate.basis = candidate.basis.max(candidate.opening);
                    candidate.judge(ordinary, result);
                }
            }
        }
        result.jumps.places.sort_by_key(|place| place.from);
        result.splits.places.sort_by_key(|place| place.from);
        if self.negative < 3 {
            result.jumps.merge(self.dips, descending);
        }
        let frequency = self.short as f64 / self.count.saturating_sub(self.long).max(1) as f64;
        let mut least = FLAT as f64;
        if frequency > 0.0 && frequency < 1.0 {
            least = least.max(-3.0 * (100.0 * self.count as f64).ln() / frequency.ln());
        }
        for (length, bucket) in self.stretches {
            if length as f64 >= least {
                result.still.merge(bucket, false);
            }
        }
    }

    fn follow(&mut self, before: Bar, bar: Bar, descending: bool) {
        if !bar.flat_after(before) {
            self.end_stretch();
            return;
        }
        let (last, next) = if descending {
            (bar, before)
        } else {
            (before, bar)
        };
        self.run.get_or_insert_with(|| last.place()).extend(next);
    }

    fn sink(&mut self, before: Bar, bar: Bar, descending: bool) {
        let (last, next) = if descending {
            (bar, before)
        } else {
            (before, bar)
        };
        if next.close < 0.0 && next.low < next.high {
            self.negative += 1;
        }
        if next.low > 0.0 {
            if let Some((mut place, low, basis)) = self.dip.take() {
                place.percent = percent(low, if descending { next.close } else { basis });
                self.dips.record(place);
            }
        } else if let Some((place, low, _)) = &mut self.dip {
            *low = (*low).min(next.low);
            place.extend(next);
        } else if last.low > 0.0 {
            self.dip = Some((next.place(), next.low, last.close));
        }
    }

    fn inspect(
        &mut self,
        window: &VecDeque<Bar>,
        index: usize,
        descending: bool,
        result: &mut Course,
    ) {
        let before = window[index - 1];
        let bar = window[index];
        self.follow(before, bar, descending);
        if self.negative < 3 {
            self.sink(before, bar, descending);
        }
        let basis = before.close;
        let movement = Movement::new(bar, basis);
        if movement.absolute == 0.0 {
            return;
        }
        let overnight = bar.time.abs_diff(before.time) > self.pause;
        let measure = &mut self.measures[usize::from(overnight)];
        measure.sample(movement, result);
        if basis <= 0.0 || bar.low <= 0.0 {
            return;
        }
        if let Some(usual) = measure.typical {
            let threshold = TIMES as f64 * usual.relative.max(usual.absolute / basis / 2.0);
            if movement.relative <= threshold {
                return;
            }
        }
        if let Some(place) = reversal(window, index, basis, movement.relative) {
            let wick = distance(bar.close, basis) * 2.0 < movement.relative;
            measure.judge(
                Candidate {
                    place,
                    distance: movement.relative,
                    basis,
                    opening: bar.open,
                    times: if wick { 20.0 } else { TIMES as f64 },
                },
                result,
            );
        }
        if let Some((place, step)) = split(window, index, basis) {
            measure.judge(
                Candidate {
                    place,
                    distance: step,
                    basis,
                    opening: bar.open,
                    times: TIMES as f64,
                },
                result,
            );
        }
    }
}

fn reversal(window: &VecDeque<Bar>, index: usize, basis: f64, movement: f64) -> Option<Place> {
    let bar = window[index];
    let next = *window.get(index + 1)?;
    let mut place = bar.place();
    if next.movement(basis) * 4.0 > movement {
        if distance(next.close, basis) * 2.0 < movement
            || window.get(index + 2)?.movement(basis) * 4.0 > movement
        {
            return None;
        }
        place.extend(next);
    }
    for position in index + place.count + 1..window.len() {
        if window[position].movement(window[position - 1].close) * 4.0 > movement {
            return None;
        }
    }
    let high = distance(bar.high, basis) >= distance(bar.low, basis);
    place.percent = percent(if high { bar.high } else { bar.low }, basis);
    Some(place)
}

fn split(window: &VecDeque<Bar>, index: usize, basis: f64) -> Option<(Place, f64)> {
    if index < 3 || index + 3 > window.len() {
        return None;
    }
    let bar = window[index];
    let factor = bar.open / basis;
    let ratio = factor.max(factor.recip()).round();
    if !ratio.is_finite() || ratio < 2.0 {
        return None;
    }
    let whole = ratio.ln();
    if (distance(bar.open, basis) - whole).abs() > 0.03 {
        return None;
    }
    for (offset, nearby) in window.range(index - 3..index + 3).enumerate() {
        let level = if offset < 3 { basis } else { bar.open };
        if distance(nearby.close, level) * 4.0 > whole {
            return None;
        }
    }
    let mut place = bar.place();
    place.percent = percent(bar.open, basis);
    place.ratio = Some(if factor < 1.0 {
        (ratio, 1.0)
    } else {
        (1.0, ratio)
    });
    Some((place, whole))
}

#[derive(Clone, Copy)]
struct Decimal {
    units: u128,
    power: i32,
}

impl Decimal {
    fn of(positive: f64) -> Option<Self> {
        if !positive.is_finite() || positive <= 0.0 {
            return None;
        }
        let text = serde_json::Number::from_f64(positive)?.to_string();
        let (digits, exponent) = text.split_once('e').unwrap_or((&text, "0"));
        let (whole, fraction) = digits.split_once('.').unwrap_or((digits, ""));
        let units = format!("{whole}{fraction}").parse::<u128>().ok()?;
        let power = exponent.parse::<i32>().ok()? - fraction.len() as i32;
        Some(Self { units, power })
    }

    // Exact comparison of decimal * integer. A finite split ratio may have
    // up to 309 digits, so never narrow it to a machine-sized integer.
    fn scaled(self, factor: f64, twice: bool) -> (i32, Vec<u8>) {
        let units = if twice { self.units * 2 } else { self.units };
        let mut digits = Vec::new();
        let mut carry = 0;
        for digit in format!("{factor:.0}").bytes().rev() {
            carry += u128::from(digit - b'0') * units;
            digits.push((carry % 10) as u8);
            carry /= 10;
        }
        while carry != 0 {
            digits.push((carry % 10) as u8);
            carry /= 10;
        }
        let magnitude = self.power + digits.len() as i32 - 1;
        digits.reverse();
        while digits.last() == Some(&0) {
            digits.pop();
        }
        (magnitude, digits)
    }
}

#[derive(Clone, Copy)]
struct Closest {
    positive: f64,
    negative: f64,
}

impl Closest {
    const EMPTY: Self = Self {
        positive: f64::INFINITY,
        negative: f64::INFINITY,
    };

    fn record(&mut self, price: f64) {
        if price > 0.0 {
            self.positive = self.positive.min(price);
        } else if price < 0.0 {
            self.negative = self.negative.min(-price);
        }
    }

    fn loses_price(self, step: Decimal, (divide, multiply): (f64, f64)) -> bool {
        let half = step.scaled(divide, false);
        Decimal::of(self.positive).is_some_and(|price| price.scaled(multiply, true) < half)
            || Decimal::of(self.negative).is_some_and(|price| price.scaled(multiply, true) <= half)
    }
}

impl Course {
    fn divisions(
        &mut self,
        rows: impl Iterator<Item = VolumeRow>,
        tick: Option<f64>,
        largest: f64,
    ) {
        let places = &mut self.splits.places;
        if places.is_empty() {
            return;
        }
        let cap = Decimal::of(largest).map_or(0, |price| {
            (14 - price.power - price.units.ilog10() as i32).max(0) as usize
        });
        let mut precision = cap.min(2);
        let mut groups = [Closest::EMPTY; LIMIT];
        for (_, time, prices, _) in rows {
            let next = places.partition_point(|place| place.from <= time);
            for price in prices.into_iter().filter(|price| price.is_finite()) {
                if next < places.len() {
                    groups[next].record(price);
                }
                if tick.is_none() && precision < cap && price.fract() != 0.0 {
                    if let Some((_, digits)) = price.to_string().split_once('.') {
                        precision = precision.max(digits.len() + 2).min(cap);
                    }
                }
            }
        }
        let step = tick.and_then(Decimal::of).unwrap_or_else(|| {
            self.decimals = Some(precision);
            Decimal {
                units: 1,
                power: -(precision as i32),
            }
        });
        let mut closest = Closest::EMPTY;
        for (place, group) in places.iter_mut().zip(groups) {
            closest.record(group.positive);
            closest.record(-group.negative);
            place.no_rule = place
                .ratio
                .is_some_and(|ratio| closest.loses_price(step, ratio));
        }
        if places.iter().all(|place| place.no_rule) {
            self.splits.no_rule = true;
            for place in places {
                place.no_rule = false;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn band(price: f64) -> [f64; 4] {
        [price, price + 0.25, price - 0.25, price]
    }

    fn series(count: usize) -> Vec<Row> {
        (0..count)
            .map(|index| (index as u64 + 2, index as i64 * 1000, band(100.0)))
            .collect()
    }

    #[test]
    fn incomplete_windows_and_extreme_timestamps_do_not_invent_changes() {
        let rows = [
            (1, i64::MIN, band(1.0)),
            (2, i64::MIN, band(10.0)),
            (3, 0, [f64::NAN; 4]),
            (4, i64::MAX, band(1.0)),
        ];
        for end in 0..=rows.len() {
            let result = course(&rows[..end], None);
            assert_eq!(result.jumps.of, Some(end));
            assert_eq!(
                (result.jumps.count, result.splits.count, result.still.count),
                (0, 0, 0)
            );
        }
    }

    #[test]
    fn a_later_move_outside_the_window_cannot_hide_an_earlier_reversal() {
        let mut rows = series(20);
        rows[2].2 = [130.0; 4];
        rows[6].2 = [70.0; 4];
        let forward = course(&rows, None);
        assert_eq!(forward.jumps.count, 2);
        rows.reverse();
        assert_eq!(course(&rows, None), forward);
    }

    #[test]
    fn one_and_two_bar_reversals_have_different_counts_and_endpoints() {
        let mut rows = series(35);
        rows[1].2 = [125.0; 4];
        rows[20].2 = [10.0; 4];
        rows[21].2 = [10.0; 4];
        rows[33].2[2] = 80.0;
        let result = course(&rows, None);
        assert_eq!(result.jumps.of, Some(35));
        assert_eq!(result.jumps.count, 4);
        assert_eq!(result.splits.count, 0);
        assert_eq!(result.jumps.places.len(), 3);
        let middle = &result.jumps.places[1];
        assert_eq!((middle.line, middle.from, middle.to), (22, 20_000, 21_000));
        assert_eq!((middle.count, middle.percent), (2, Some(-90.0)));
        assert_eq!(result.jumps.places[0].percent, Some(25.0));
        assert_eq!(result.jumps.places[2].percent, Some(-20.0));
        rows.reverse();
        assert_eq!(course(&rows, None), result);
    }

    #[test]
    fn an_extreme_wick_needs_twice_the_move_of_a_close() {
        let mut rows = series(15);
        rows[5].2[1] = 104.0;
        assert_eq!(course(&rows, None).jumps.count, 0);
        rows[5].2[3] = 104.0;
        assert_eq!(course(&rows, None).jumps.count, 1);
        rows[6].2[1] = 104.0;
        assert_eq!(course(&rows, None).jumps.count, 0);
    }

    #[test]
    fn the_first_five_moves_establish_a_separate_measure_after_pauses() {
        let mut rows = series(60);
        for (index, row) in rows.iter_mut().enumerate() {
            row.1 += (index / 10) as i64 * 10_000;
        }
        rows[20].2 = [135.0; 4];
        assert_eq!(course(&rows[..50], None).jumps.count, 0);
        assert_eq!(course(&rows, None).jumps.count, 1);
    }

    #[test]
    fn a_quiet_interval_does_not_replace_the_longer_history() {
        let mut rows = series(1800);
        for row in &mut rows[1001..] {
            row.2 = [100.0, 100.01, 99.99, 100.0];
        }
        rows[1610].2 = [101.0; 4];
        rows[1730].2 = [110.0; 4];
        let jumps = course(&rows, None).jumps;
        assert_eq!(jumps.count, 1);
        assert_eq!(jumps.places[0].line, 1732);
    }

    #[test]
    fn zeroes_depend_on_the_whole_file_and_a_real_negative_market_is_not_a_dip() {
        let mut rows = series(60);
        rows[2].2 = [0.0; 4];
        rows[3].2 = [0.0; 4];
        assert_eq!(course(&rows, None).jumps.count, 0);
        rows[59].2 = band(-3.0);
        let jumps = course(&rows, None).jumps;
        assert_eq!(jumps.count, 2);
        assert_eq!(jumps.places[0].percent, Some(-100.0));
        rows[10].2 = band(-2.0);
        rows[30].2 = band(-1.0);
        assert_eq!(course(&rows, None).jumps.count, 0);
    }

    #[test]
    fn keep_twenty_places_in_file_order_but_list_them_by_time() {
        let mut rows = series(251);
        for index in (5..250).step_by(10) {
            rows[index].2 = [125.0; 4];
        }
        let forward = course(&rows, None).jumps;
        assert_eq!((forward.count, forward.more_places), (25, 5));
        assert_eq!(forward.places.len(), 20);
        assert_eq!((forward.places[0].line, forward.places[19].line), (7, 197));
        rows.reverse();
        let reverse = course(&rows, None).jumps;
        assert_eq!((reverse.places[0].line, reverse.places[19].line), (57, 247));
    }

    #[test]
    fn flat_stretches_ignore_bad_bars_but_not_active_trading() {
        let mut rows = series(60);
        for row in &mut rows[5..17] {
            row.2 = [100.0; 4];
        }
        rows[7].2 = [0.0; 4];
        rows[9].2[1] = 90.0;
        let still = course(&rows, None).still;
        assert_eq!((still.count, still.longest), (1, 10));
        assert_eq!((still.places[0].from, still.places[0].to), (5000, 16_000));
        let trading = rows
            .iter()
            .map(|&(line, time, prices)| (line, time, prices, Some(line as f64)));
        assert_eq!(with_volume(trading, None).still.count, 0);
    }

    #[test]
    fn common_short_stops_raise_the_minimum_for_an_exceptional_one() {
        let mut rows = series(400);
        for (index, row) in rows.iter_mut().enumerate() {
            if index % 5 != 0 || index >= 200 {
                row.2 = [100.0; 4];
            }
        }
        rows[214].2 = band(100.0);
        let still = course(&rows, None).still;
        assert_eq!((still.count, still.longest), (1, 185));
        assert_eq!((still.places[0].line, still.places[0].to), (217, 399_000));
    }

    fn split_rows(low: f64) -> Vec<Row> {
        let mut rows = series(30);
        for (index, row) in rows.iter_mut().enumerate() {
            row.2 = band(if (10..20).contains(&index) {
                100.0
            } else {
                600.0
            });
        }
        rows[0].2[2] = low;
        rows
    }

    #[test]
    fn only_a_sustained_near_integer_change_is_a_split() {
        let mut rows = split_rows(599.0);
        let splits = course(&rows, Some(0.25)).splits;
        assert_eq!(splits.count, 2);
        assert_eq!(splits.places[0].ratio, Some((6.0, 1.0)));
        assert_eq!(splits.places[0].percent, Some(-83.3));
        assert_eq!(splits.places[1].ratio, Some((1.0, 6.0)));
        assert_eq!(splits.places[1].percent, Some(500.0));
        assert_eq!(course(&rows[..12], None).splits.count, 0);
        for row in &mut rows[10..20] {
            row.2 = band(113.0);
        }
        assert_eq!(course(&rows, None).splits.count, 0);
    }

    #[test]
    fn only_a_price_below_the_exact_positive_half_step_blocks_division() {
        let exact = course(&split_rows(0.21), Some(0.07));
        assert_eq!(exact.splits.count, 2);
        assert!(exact.splits.places.iter().all(|place| !place.no_rule));
        let mut rows = split_rows(0.20999999999999996);
        let mixed = course(&rows, Some(0.07)).splits;
        assert!(!mixed.no_rule);
        assert!(mixed.places[0].no_rule);
        assert!(!mixed.places[1].no_rule);
        let blocked = course(&rows[..20], Some(0.07)).splits;
        assert!(blocked.no_rule);
        assert!(!blocked.places[0].no_rule);
        rows.reverse();
        assert_eq!(course(&rows, Some(0.07)).splits, mixed);
    }

    #[test]
    fn a_negative_half_step_rounds_up_to_zero() {
        let exact = course(&split_rows(-0.21), Some(0.07));
        assert!(exact.splits.places[0].no_rule);
        let below = course(&split_rows(-0.21000000000000002), Some(0.07));
        assert!(!below.splits.places[0].no_rule);
    }

    #[test]
    fn leading_fractional_zeroes_do_not_use_significant_digits() {
        let mut rows = series(30);
        for (index, row) in rows.iter_mut().enumerate() {
            row.2 = if index < 15 {
                [6e-6, 6.001e-6, 5.999e-6, 6e-6]
            } else {
                [1e-6, 1.001e-6, 9.99e-7, 1e-6]
            };
        }
        rows[0].2[2] = 1e-26;
        let result = course(&rows, None);
        assert_eq!(result.decimals, Some(20));
        assert!(result.splits.no_rule);
    }

    #[test]
    fn decimal_precision_uses_all_prices_but_no_volume() {
        let mut rows = split_rows(599.0);
        rows[27].2[2] = 599.12345;
        let bars = rows
            .iter()
            .map(|&(line, time, prices)| (line, time, prices, Some(1e-16)));
        assert_eq!(with_volume(bars, None).decimals, Some(7));
        assert_eq!(course(&rows, Some(0.01)).decimals, None);
        rows[0].2[2] = 1e-16;
        let capped = course(&rows, None);
        assert_eq!(capped.decimals, Some(12));
        assert!(capped.splits.no_rule);
    }
}

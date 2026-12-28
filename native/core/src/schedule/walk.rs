use super::clock::Grid;
use super::*;

// Count whole dates both by the label on the session and by the date on
// which it opened. A week's final part can start nine days before its label,
// so retain a short window of split dates, not a list of all the empty bars.
#[derive(Default)]
struct Dates {
    partial: BTreeMap<i64, usize>,
    whole: usize,
}

impl Dates {
    fn add(&mut self, day: i64, expected: usize) {
        let n = self.partial.entry(day).or_default();
        *n += 1;
        if *n >= expected {
            self.whole += 1;
            self.partial.remove(&day);
        }
        while self
            .partial
            .first_key_value()
            .is_some_and(|(&d, _)| d < day - 21)
        {
            self.partial.pop_first();
        }
    }
}

#[derive(Default)]
struct Blank {
    labels: Dates,
    starts: Dates,
    extent: Option<(i64, i64)>,
    bars: Range,
}

impl Blank {
    fn add(&mut self, market: &Schedule, span: Span, first: i64, step: i64) {
        self.labels.add(span.day, market.expected(span.day, false));
        self.starts
            .add(span.begins, market.expected(span.begins, true));
        let length = if step == 0 {
            0
        } else {
            (span.closes - first - 1).div_euclid(step) + 1
        };
        let last = first + (length - 1) * step;
        self.extent.get_or_insert((first, last)).1 = last;
        if length > 0 {
            self.bars.include(first, last, length as usize);
        }
    }

    fn finish(&mut self, line: u64, partial: &mut Range, empty: &mut Spots) {
        if let Some((first, last)) = self.extent {
            let days = self.labels.whole.max(self.starts.whole);
            if days > 0 {
                empty.add(Some(line), Some(first), Some(last), days, None);
            } else {
                partial.include(self.bars.first, self.bars.last, self.bars.count);
            }
            *self = Self::default();
        }
    }
}

#[derive(Default)]
struct Gap {
    blank: Blank,
    partial: Range,
}

impl Gap {
    fn flush(&mut self, line: u64, empty: &mut Spots, missing: &mut Spots) {
        self.blank.finish(line, &mut self.partial, empty);
        self.partial.flush(missing, line);
    }
}

impl Schedule {
    pub(super) fn walk_hours(
        &self,
        count: usize,
        at: &impl Fn(usize) -> Bar,
        step: i64,
        grid: Grid,
    ) -> Walk {
        let mut walk = Walk::default();
        let mut gap = Gap::default();
        let first_time = at(0).time;
        let mut previous_end = first_time - 21 * DAY;
        let mut late = 0;
        let mut traded = false;
        let mut previous_slot = None;
        let mut day = None;
        let mut index = 0;
        let mut previous = at(0);
        for span in self.spans_from(first_time) {
            let (opens, closes) = (span.opens, span.closes);
            if closes <= first_time {
                walk.short_close |=
                    closes == first_time && step > 0 && (closes - opens) % step != 0;
                previous_end = closes;
                late = span.late;
                continue;
            }
            let anchor = if step > 0 {
                grid.start(span, self, step)
            } else {
                opens
            };
            let offset = self.offset(previous_end);
            let key = (
                (previous_end + offset)
                    .div_euclid(MINUTE)
                    .rem_euclid(DAY_MINUTES),
                offset,
            );
            let edge = walk.edges.entry(key).or_default();
            let known = walk.outside.count;
            let begun = index > 0;
            while index < count {
                let bar = at(index);
                if bar.time >= opens || bar.time + step > opens {
                    break;
                }
                if bar.time >= previous_end + late && bar.time + step <= opens - span.early {
                    walk.outside.next(index, bar.line, Some(bar.time), None);
                    walk.at_close += usize::from(bar.time == previous_end);
                    edge.behind += usize::from(bar.time - step < previous_end);
                }
                gap.flush(
                    bar.line.max(previous.line),
                    &mut walk.empty,
                    &mut walk.missing,
                );
                previous = bar;
                index += 1;
            }
            let first = index;
            // A bar cut to a wall clock can cover both sides of a short
            // break. The shared slot belongs to both sessions, but counts once.
            let shared = previous_slot == Some(anchor);
            let carried = shared && first > 0 && previous.time >= anchor;
            let next_slot = if shared { anchor + step } else { anchor };
            while index < count {
                let bar = at(index);
                let time = bar.time;
                if time >= closes {
                    break;
                }
                if !span.unsure {
                    walk.inside += 1;
                    if step > 0 && index > 0 {
                        let mut n = if index > first {
                            if grid.clip && previous.time == opens {
                                (time - anchor).div_euclid(step) - 1
                            } else {
                                (time - previous.time + step / 2).div_euclid(step) - 1
                            }
                        } else if previous_end == opens && !shared {
                            (time - opens).div_euclid(step)
                        } else {
                            (time - next_slot).div_euclid(step)
                        };
                        if n > 0 {
                            if grid.clip && index == first && anchor != opens && !shared {
                                gap.partial.include(opens, opens, 1);
                                n -= 1;
                            }
                            gap.partial
                                .include(time - n * step, time - step, n as usize);
                        }
                    }
                }
                gap.flush(
                    bar.line.max(previous.line),
                    &mut walk.empty,
                    &mut walk.missing,
                );
                previous = bar;
                index += 1;
            }
            let met = carried || index > first;
            let struck = walk.outside.count > known;
            if previous_end + late < opens - span.early {
                edge.nights += usize::from(struck || (begun && (met || traded)));
                edge.struck += usize::from(struck);
                if met && !span.unsure {
                    edge.openings += 1;
                    let opening = at(if carried { first - 1 } else { first }).time;
                    edge.punctual += usize::from(opening <= opens);
                    edge.late += usize::from(opens < opening && opening <= opens + step);
                }
            }
            if !span.unsure && Some(span.day) != day && (met || index < count) {
                walk.days += 1;
                day = Some(span.day);
            }
            if index >= count {
                break;
            }
            walk.short_close |=
                step > 0 && at(index).time == closes && (closes - opens) % step != 0;
            previous_slot = (step > 0 && grid != Grid::default() && !span.unsure)
                .then(|| anchor + (closes - anchor - 1).div_euclid(step) * step);
            if !span.unsure && !met {
                let start = if grid.clip && !shared {
                    opens
                } else {
                    next_slot
                };
                gap.blank.add(self, span, start, step);
            } else if !span.unsure && step > 0 {
                let last = if (grid.clip && previous.time == opens) || first == index {
                    anchor
                } else {
                    previous.time
                };
                let n = (closes - last - 1).div_euclid(step);
                if n > 0 {
                    gap.partial
                        .include(last + step, last + n * step, n as usize);
                }
            }
            previous_end = closes;
            late = span.late;
            traded = met;
        }
        walk
    }
}

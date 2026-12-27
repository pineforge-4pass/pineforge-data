use crate::layout::{cell, chosen, is_clock, is_end, trim, zone, Layout};
use serde_json::Value;
use std::collections::HashSet;

use super::{count, dates::clock_text, near, Dates, Written, DAY, HOUR, MINUTE};

#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct TimeColumn {
    pub index: usize,
    pub name: &'static str,
    pub form: Option<&'static str>,
    pub moment: bool,
    pub other: Option<usize>,
    pub offset: Option<i64>,
}

impl TimeColumn {
    pub(crate) fn written(&self, cells: &[impl AsRef<str>], dates: &mut Dates) -> Option<Written> {
        let extra = self.other.map(|pos| trim(cell(cells, pos)));
        dates.parse(trim(cell(cells, self.index)), extra)
    }

    pub(crate) fn clockless(&self) -> bool {
        self.moment && !self.form.is_some_and(|form| form.ends_with('z')) && self.offset.is_none()
    }

    fn either_order(&self) -> bool {
        self.form.is_some_and(|form| form.starts_with('d'))
    }
}

/// Only the first eligible clock other than the date itself can be used.
/// Cache two candidates so a wide file full of dates is still linear.
#[derive(Default)]
struct Clocks {
    usable: Vec<usize>,
    nonempty: Vec<usize>,
}

impl Clocks {
    fn collect(cells: &[impl AsRef<str>], layout: &Layout, taken: &HashSet<usize>) -> Self {
        let mut clocks = Self::default();
        for &pos in &layout.times {
            let text = trim(cell(cells, pos));
            if taken.contains(&pos) || text.is_empty() {
                continue;
            }
            if clocks.usable.len() < 2 && clock_text(text) {
                clocks.usable.push(pos);
            }
            if clocks.nonempty.len() < 2 && is_clock(layout.name(pos)) {
                clocks.nonempty.push(pos);
            }
        }
        clocks
    }
}

/// Try named columns before the remaining fields, and prefer an epoch
/// count or a timestamp with a zone to a local reading or a date.
pub(crate) fn find_time(
    cells: &[impl AsRef<str>],
    layout: &Layout,
    told: &Value,
    dates: &mut Dates,
) -> Option<TimeColumn> {
    let selected = chosen(told, layout.names.as_deref(), cells.len());
    let position = selected
        .get("date")
        .or_else(|| selected.get("time"))
        .copied();
    let split = selected
        .get("date")
        .and_then(|_| selected.get("time"))
        .copied();
    let taken: HashSet<_> = layout.numeric().collect();
    let named: HashSet<_> = layout.times.iter().copied().collect();
    let remaining = (0..cells.len())
        .filter(|i| !named.contains(i) && !taken.contains(i) && !is_end(layout.name(*i)));
    let candidates = layout.times.iter().copied().chain(remaining);
    let mut clocks = None;
    let mut best: Option<(u8, TimeColumn)> = None;
    for index in position
        .into_iter()
        .chain(candidates.take_while(|_| position.is_none()))
    {
        let title = layout.name(index);
        let name = trim(title);
        let name = if name.eq_ignore_ascii_case("timestamp") {
            "timestamp"
        } else if name.eq_ignore_ascii_case("date") {
            "date"
        } else {
            "time"
        };
        let text = trim(cell(cells, index));
        let mut column = TimeColumn {
            index,
            name,
            ..TimeColumn::default()
        };
        let rank = if let Some(value) = dates.parse(text, None) {
            column.form = Some(value.form);
            let mut offset = zone(title);
            let mut blocked = false;
            if value.clock.is_none() || (value.clock == Some(0) && value.offset.is_none()) {
                let adjacent = index.saturating_add(1);
                let other = if let Some(clock) = split {
                    blocked = is_clock(layout.name(clock)) && !trim(cell(cells, clock)).is_empty();
                    Some(clock)
                } else {
                    let clocks =
                        clocks.get_or_insert_with(|| Clocks::collect(cells, layout, &taken));
                    let next = !taken.contains(&adjacent);
                    blocked = clocks.nonempty.iter().any(|&pos| pos != index)
                        || (next
                            && is_clock(layout.name(adjacent))
                            && !trim(cell(cells, adjacent)).is_empty());
                    clocks
                        .usable
                        .iter()
                        .copied()
                        .find(|&pos| pos != index)
                        .or_else(|| next.then_some(adjacent))
                };
                if let Some(other) = other {
                    if let Some(both) = dates.parse(text, Some(trim(cell(cells, other)))) {
                        let colon = both.form.trim_end_matches('z').ends_with(['c', 'h']);
                        if named.contains(&other) || colon {
                            offset = offset.or_else(|| zone(layout.name(other)));
                            column.form = Some(both.form);
                            column.name = "time";
                            column.other = Some(other);
                            column.moment = true;
                            column.offset = offset;
                        }
                    }
                }
            }
            if column.other.is_some() {
                if column.clockless() {
                    3
                } else {
                    1
                }
            } else if value.clock.is_some() {
                column.moment = true;
                column.offset = offset;
                if column.clockless() {
                    2
                } else {
                    1
                }
            } else if !blocked {
                if name != "timestamp" && !trim(title).eq_ignore_ascii_case("time") {
                    column.name = "date";
                }
                4
            } else {
                continue;
            }
        } else {
            let long = text.len() >= 9;
            let eligible =
                named.contains(&index) || (long && (position.is_some() || trim(title).is_empty()));
            if !eligible || count(text).is_none() {
                continue;
            }
            column.form = Some("count");
            column.offset = Some(0);
            if long {
                return Some(column);
            }
            5
        };
        if best.is_none_or(|(prior, _)| rank < prior) {
            best = Some((rank, column));
        }
    }
    best.map(|(_, column)| column)
}

#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct Order {
    pub last: Option<i64>,
    pub direction: i8,
    pub broken: bool,
    pub intraday: bool,
}

impl Order {
    fn add(&mut self, ms: Option<i64>) {
        let Some(ms) = ms else {
            self.broken = true;
            return;
        };
        if let Some(last) = self.last.filter(|&last| last != ms) {
            let direction = if ms > last { 1 } else { -1 };
            self.intraday |= near(last, ms);
            if self.direction == 0 {
                self.direction = direction;
            } else if self.direction != direction && ms.abs_diff(last) >= HOUR as u64 {
                self.broken = true;
            }
        }
        self.last = Some(ms);
    }
}

#[derive(Clone, Copy, Debug)]
pub(crate) struct Evidence {
    pub day: Order,
    pub month: Order,
    pub rows: usize,
    pub ambiguous: bool,
    pub midnights: bool,
    pub ends_day: bool,
    pub has_2400: bool,
    pub odd: usize,
    pub last_odd: usize,
}

impl Default for Evidence {
    fn default() -> Self {
        Self {
            day: Order::default(),
            month: Order::default(),
            rows: 0,
            ambiguous: false,
            midnights: true,
            ends_day: true,
            has_2400: false,
            odd: 0,
            last_odd: 0,
        }
    }
}

impl Evidence {
    pub(crate) fn add(
        &mut self,
        cells: &[impl AsRef<str>],
        column: &TimeColumn,
        dates: &mut Dates,
    ) {
        self.rows += 1;
        let odd = if column.form == Some("count") {
            let Some(ms) = count(trim(cell(cells, column.index))) else {
                return;
            };
            self.ends_day &= ms.rem_euclid(DAY) >= DAY - MINUTE;
            self.day.add(Some(ms));
            ms % DAY != 0
        } else {
            let Some(stamp) = column
                .written(cells, dates)
                .filter(|s| Some(s.form) == column.form)
            else {
                return;
            };
            let time = stamp.clock.unwrap_or(0);
            self.day.add(stamp.day.map(|day| day + time));
            self.month.add(stamp.month_first.map(|day| day + time));
            self.ambiguous |= stamp.day != stamp.month_first;
            self.midnights &= time == 0;
            self.ends_day &= time >= DAY - MINUTE;
            self.has_2400 |= time == DAY;
            stamp
                .offset
                .or(column.offset)
                .is_none_or(|offset| (time - offset) % DAY != 0)
        };
        if odd {
            self.odd += 1;
            self.last_odd = self.rows;
        }
    }

    pub(crate) fn wait(
        &self,
        column: &TimeColumn,
        clock: bool,
        market: bool,
        corrected_daily: bool,
    ) -> bool {
        let either = column.either_order();
        if either && !self.day.broken && !self.month.broken {
            return true;
        }
        let order = if either && self.day.broken {
            self.month
        } else {
            self.day
        };
        if order.direction == 0 || self.odd == 0 {
            return true;
        }
        if self.odd == 1
            && ((self.last_odd == 1 && order.direction < 0)
                || (self.rows > 2 && self.last_odd == self.rows))
        {
            return true;
        }
        if column.moment && self.midnights {
            return self.rows < 50;
        }
        let moment = column.moment || column.form == Some("count");
        if moment && self.ends_day && !order.intraday {
            return true;
        }
        let known = clock || (market && !column.clockless());
        moment && known && (!order.intraday || corrected_daily)
    }

    pub(crate) fn month_first(&self, told: &Value, column: &TimeColumn) -> Option<bool> {
        if !column.either_order() {
            return Some(false);
        }
        if let Some(day_first) = told
            .get("day_first")
            .or_else(|| told.get("dayFirst"))
            .and_then(Value::as_bool)
        {
            return Some(!day_first);
        }
        if !self.ambiguous {
            return Some(false);
        }
        if self.day.broken != self.month.broken {
            return Some(self.day.broken);
        }
        self.day.broken.then_some(false)
    }
}

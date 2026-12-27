use super::*;
use std::borrow::Cow;

fn space(c: char) -> bool {
    c == '\u{feff}' || (c != '\u{85}' && c.is_whitespace())
}

fn minutes(s: &str) -> Option<i64> {
    if s.len() != 4 || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let digits = s.parse::<i64>().ok()?;
    (digits % 100 < 60).then_some(digits / 100 * 60 + digits % 100)
}

fn boundary(s: &str) -> Option<(i64, i64)> {
    let Some((at, days)) = s.split_once('F') else {
        return Some((minutes(s)?, 0));
    };
    let count = match days.as_bytes() {
        [] => 1,
        [d @ b'0'..=b'9'] => i64::from(*d - b'0'),
        _ => return None,
    };
    Some((minutes(at)?, count))
}

#[derive(Clone, Copy)]
struct Hours {
    start: i64,
    end: i64,
    before: i64,
    until: i64,
    early: i64,
    late: i64,
}

impl Hours {
    fn parse(s: &str) -> Option<Self> {
        let (normal, extended) = s.split_once('E').map_or((s, None), |(a, b)| (a, Some(b)));
        let (left, right) = normal.split_once('-')?;
        let (start, before) = boundary(left)?;
        let (end, until) = boundary(right)?;
        if start >= DAY_MINUTES || end > DAY_MINUTES {
            return None;
        }
        let (early, late) = if let Some(extra) = extended {
            let (a, b) = extra.split_once('-')?;
            (
                (start - minutes(a)?).rem_euclid(DAY_MINUTES),
                (minutes(b)? - end).rem_euclid(DAY_MINUTES),
            )
        } else {
            (0, 0)
        };
        Some(Self {
            start,
            end,
            before,
            until,
            early,
            late,
        })
    }

    fn on(self, day: i64, single: bool) -> Option<Part> {
        let night = self.end > 0 && self.end <= self.start;
        let (before, until) = if self.before > 0 {
            (self.before, self.until)
        } else {
            let before = i64::from(single && night);
            (before, before - i64::from(night || self.end == 0))
        };
        let start = (day - before) * DAY_MINUTES + self.start;
        let end = (day - until) * DAY_MINUTES + self.end;
        (1..=WEEK_MINUTES).contains(&(end - start)).then_some(Part {
            start,
            end,
            day,
            early: self.early,
            late: self.late,
        })
    }
}

fn parts(text: &str, replacement: Option<i64>) -> Option<Vec<Part>> {
    let text: String = text.chars().filter(|&c| !space(c)).collect();
    let hours = if replacement.is_none() && text.eq_ignore_ascii_case("24x7") {
        "0000-2400:1234567"
    } else {
        &text
    };
    let mut days: [Vec<Hours>; 7] = Default::default();
    for group in hours.split('|') {
        let (times, mask) = group.split_once(':').unwrap_or((group, "23456"));
        let mut selected = [false; 7];
        if let Some(day) = replacement {
            selected[day as usize] = true;
        } else {
            if mask.is_empty() {
                return None;
            }
            for day in mask.bytes() {
                if !matches!(day, b'1'..=b'7') {
                    return None;
                }
                selected[usize::from(day - b'1')] = true;
            }
        }
        for item in times.split(',') {
            let period = Hours::parse(item)?;
            for (day, list) in days.iter_mut().enumerate() {
                if selected[day] {
                    list.push(period);
                }
            }
        }
    }
    let mut week = Vec::new();
    for (day, list) in days.into_iter().enumerate() {
        let single = list.len() == 1;
        for period in list {
            week.push(period.on(day as i64, single)?);
        }
    }
    week.sort_by_key(|part| part.start);
    (!week.is_empty()).then_some(week)
}

fn date_number(value: &Value) -> Option<i64> {
    let n = value.as_f64()?;
    if !(10_000_000.0..=99_999_999.0).contains(&n) || n.fract() != 0.0 {
        return None;
    }
    let n = n as u32;
    NaiveDate::from_ymd_opt((n / 10000) as i32, n / 100 % 100, n % 100).map(epoch_day)
}

impl Schedule {
    pub(crate) fn valid_session(text: &str) -> bool {
        parts(text, None).is_some()
    }

    pub(super) fn parse(facts: &Value, strict: bool, clocks: &crate::Clocks) -> Result<Self> {
        let name = facts["timezone"]
            .as_str()
            .ok_or("missing timezone")?
            .trim_matches(space);
        let zone = clocks.market(name)?;
        let text = facts["session"].as_str().ok_or("missing session")?;
        let week = parts(text, None).ok_or("invalid session")?;
        if strict
            && (week.windows(2).any(|pair| pair[0].end > pair[1].start)
                || week.last().unwrap().end > week[0].start + WEEK_MINUTES)
        {
            return Err("overlapping sessions");
        }
        let mut counts = [0; 7];
        for part in &week {
            counts[part.day as usize] += 1;
        }
        let dates = facts["session_holidays"].as_array();
        let holidays_unknown = dates.is_none() && counts.contains(&0);
        let mut holidays = BTreeSet::new();
        for value in dates.into_iter().flatten() {
            if let Some(day) = date_number(value) {
                holidays.insert(day);
            } else if strict {
                return Err("invalid holiday");
            }
        }
        let mut changes = BTreeMap::new();
        let corrections = &facts["session_corrections"];
        if !corrections.is_null() && !corrections.is_array() {
            return Err("invalid session corrections");
        }
        for pair in corrections.as_array().into_iter().flatten() {
            let (Some(day), Some(text)) = (date_number(&pair[0]), pair[1].as_str()) else {
                continue;
            };
            if let Some(changed) = parts(text, Some(weekday(day))) {
                holidays.remove(&day);
                changes.insert(day, changed);
            }
        }
        let mut schedule = Self {
            zone,
            parts: week,
            counts,
            holidays,
            changes,
            holidays_unknown,
            rests: false,
        };
        schedule.rests = schedule.closed(1).contains(&true);
        Ok(schedule)
    }

    pub(super) fn rests(&self) -> bool {
        self.rests
    }

    pub(super) fn regular(&self, step: i64) -> bool {
        step > 0
            && self
                .parts
                .iter()
                .all(|p| (p.end - p.start) * MINUTE % step == 0)
    }

    pub(super) fn closed(&self, minutes: i64) -> Vec<bool> {
        let mut closed = vec![true; WEEK_MINUTES as usize];
        for part in &self.parts {
            let first = part.start - part.early - minutes + 1;
            let length = part.end + part.late - first;
            if length >= WEEK_MINUTES {
                closed.fill(false);
                break;
            }
            let from = first.rem_euclid(WEEK_MINUTES);
            let end = from + length;
            closed[from as usize..end.min(WEEK_MINUTES) as usize].fill(false);
            if end > WEEK_MINUTES {
                closed[..(end - WEEK_MINUTES) as usize].fill(false);
            }
        }
        closed
    }

    pub(crate) fn holidays_unknown(&self) -> bool {
        self.holidays_unknown
    }

    pub(crate) fn ordinary(&self, step: i64) -> i64 {
        let mut days = [0; 7];
        for part in &self.parts {
            days[part.day as usize] += ((part.end - part.start) * MINUTE - 1) / step + 1;
        }
        days.into_iter().max().unwrap_or_default()
    }

    fn week(&self, sunday: i64) -> Cow<'_, [Part]> {
        let changes = self.changes.range(sunday..sunday + 7);
        if changes.clone().next().is_none() {
            return Cow::Borrowed(&self.parts);
        }
        let mut week: Vec<_> = self
            .parts
            .iter()
            .copied()
            .filter(|p| !self.changes.contains_key(&(sunday + p.day)))
            .collect();
        for (_, replacement) in changes {
            week.extend_from_slice(replacement);
        }
        week.sort_by_key(|p| p.start);
        Cow::Owned(week)
    }

    fn span(&self, sunday: i64, part: &Part) -> Option<Span> {
        let day = sunday + part.day;
        let begins = sunday + part.start.div_euclid(DAY_MINUTES);
        let ends = sunday + (part.end - 1).div_euclid(DAY_MINUTES);
        let count = self
            .changes
            .get(&day)
            .map_or(self.counts[part.day as usize], Vec::len);
        let unsure = begins != ends
            && count > 1
            && [day, begins, ends]
                .iter()
                .any(|d| self.holidays.contains(d));
        if !unsure && self.holidays.contains(&day) {
            return None;
        }
        let opens = self.zone.opening(sunday * DAY + part.start * MINUTE);
        let closes = self.zone.opening(sunday * DAY + part.end * MINUTE);
        (opens < closes).then_some(Span {
            opens,
            closes,
            day,
            begins,
            unsure,
            early: part.early * MINUTE,
            late: part.late * MINUTE,
        })
    }

    pub(crate) fn sessions_on(&self, day: i64) -> impl Iterator<Item = Span> + '_ {
        let which = weekday(day);
        let parts = self.changes.get(&day).unwrap_or(&self.parts);
        parts
            .iter()
            .filter(move |p| p.day == which)
            .filter_map(move |p| self.span(day - which, p))
    }

    pub(crate) fn corrected_hours(&self) -> BTreeMap<i64, (i64, i64)> {
        self.changes
            .keys()
            .filter_map(|&day| {
                let mut sessions = self.sessions_on(day);
                let first = sessions.next()?;
                let limits = sessions.fold((first.opens, first.closes), |(open, close), span| {
                    (open.min(span.opens), close.max(span.closes))
                });
                Some((day, limits))
            })
            .collect()
    }

    // Retain one week, even across a gap of many decades. The extended
    // lookback covers explicit F9 starts as well as sessions ending next week.
    pub(super) fn spans_from(&self, time: i64) -> impl Iterator<Item = Span> + '_ {
        let day = self.zone.local(time).div_euclid(DAY);
        let mut sunday = day - weekday(day) - 14;
        let mut week = self.week(sunday);
        let mut index = 0;
        std::iter::from_fn(move || loop {
            if index == week.len() {
                sunday += 7;
                week = self.week(sunday);
                index = 0;
                continue;
            }
            let part = &week[index];
            index += 1;
            if let Some(span) = self.span(sunday, part) {
                return Some(span);
            }
        })
    }

    pub(crate) fn visit_spans(
        &self,
        start: i64,
        end: i64,
        mut visit: impl FnMut(i64, i64),
    ) -> Result<()> {
        for span in self.spans_from(start) {
            if span.opens >= end {
                break;
            }
            if span.closes > start && !span.unsure {
                visit(span.opens, span.closes);
            }
        }
        Ok(())
    }

    pub(super) fn expected(&self, day: i64, by_opening: bool) -> usize {
        if !by_opening {
            return self.sessions_on(day).filter(|s| !s.unsure).count();
        }
        let first = day - weekday(day);
        let mut total = 0;
        for sunday in [first, first + 7, first + 14] {
            for part in self.week(sunday).iter() {
                if sunday + part.start.div_euclid(DAY_MINUTES) == day
                    && self.span(sunday, part).is_some_and(|s| !s.unsure)
                {
                    total += 1;
                }
            }
        }
        total
    }

    pub(super) fn closes_at(&self, time: i64) -> bool {
        let local = self.zone.local(time);
        if local % MINUTE != 0 {
            return false;
        }
        let day = local.div_euclid(DAY);
        let week = day - weekday(day);
        let mut closing = false;
        for sunday in [week - 7, week, week + 7, week + 14] {
            for part in self.week(sunday).iter() {
                if !(part.start.div_euclid(DAY_MINUTES)..=part.end.div_euclid(DAY_MINUTES))
                    .contains(&(day - sunday))
                {
                    continue;
                }
                if let Some(span) = self.span(sunday, part) {
                    if (span.opens..span.closes).contains(&time) {
                        return false;
                    }
                    closing |= span.closes == time;
                }
            }
        }
        closing
    }

    fn date_label(&self, time: i64) -> bool {
        if time % DAY != 0 {
            return false;
        }
        let minute =
            (self.zone.local(time).div_euclid(MINUTE) + 4 * DAY_MINUTES).rem_euclid(WEEK_MINUTES);
        !self
            .parts
            .iter()
            .any(|p| p.start.rem_euclid(WEEK_MINUTES) == minute)
    }

    pub(crate) fn day_of(&self, time: i64) -> Result<NaiveDate> {
        if self.date_label(time) {
            return date_at(time);
        }
        let local = self.zone.local(time);
        let minute = local.div_euclid(MINUTE);
        for part in &self.parts {
            let since = (minute + 4 * DAY_MINUTES - part.start).rem_euclid(WEEK_MINUTES);
            if since < part.end - part.start {
                let begins = (minute - since).div_euclid(DAY_MINUTES);
                let day = begins + part.day - part.start.div_euclid(DAY_MINUTES);
                return date_at(day * DAY);
            }
        }
        date_at(local)
    }

    pub(crate) fn trades(&self, date: NaiveDate) -> Result<bool> {
        let day = epoch_day(date);
        Ok(!self.holidays.contains(&day) && self.sessions_on(day).next().is_some())
    }

    pub(crate) fn daily(&self, anchor: i64, offset_days: i64) -> Result<i64> {
        let shift = offset_days.checked_mul(DAY).ok_or("date range")?;
        if self.date_label(anchor) {
            return anchor.checked_add(shift).ok_or("date range");
        }
        let local = self
            .zone
            .local(anchor)
            .checked_add(shift)
            .ok_or("date range")?;
        Ok(self.zone.opening(local))
    }
}

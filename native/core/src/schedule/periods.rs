use super::*;
use crate::intervals::away;
use chrono::Datelike;

impl Schedule {
    pub(super) fn odd_hour(&self, count: usize, at: &impl Fn(usize) -> Bar) -> bool {
        if count < 5 {
            return false;
        }
        let mut local = true;
        let mut utc = true;
        let first = at(0).time;
        let first_local = self.zone.local(first).rem_euclid(DAY);
        for index in 0..count {
            let time = at(index).time;
            let hour = self.zone.local(time).rem_euclid(DAY);
            utc &= time % DAY == first % DAY;
            local &= hour == first_local;
            if time % DAY == 0
                || hour == 0
                || !(utc || local)
                || self.parts.iter().any(|part| {
                    [part.start, part.end]
                        .iter()
                        .any(|edge| edge.rem_euclid(DAY_MINUTES) * MINUTE == hour)
                })
            {
                // A final, still forming day need not carry the usual hour.
                return index >= 5 && index == count - 1;
            }
        }
        true
    }

    pub(super) fn walk_days(
        &self,
        count: usize,
        at: &impl Fn(usize) -> Bar,
        length: i64,
    ) -> Result<Walk> {
        let mut walk = Walk::default();
        let mut previous = None;
        let mut stamp = 0;
        for index in 0..count {
            let bar = at(index);
            let date = self.day_of(bar.time)?;
            let day = epoch_day(date);
            if self.closes_at(bar.time) || !self.trades(date)? {
                walk.outside.next(index, bar.line, Some(bar.time), None);
            } else {
                walk.inside += 1;
                walk.days += usize::from(previous.is_none_or(|p| day > p));
            }
            if let Some(before) = previous {
                if day > before + 1 {
                    let mut traded = 0;
                    let mut first = 0;
                    let mut last = 0;
                    let mut next = 0;
                    for other in before + 1..day {
                        if !self.trades(date_at(other * DAY)?)? {
                            continue;
                        }
                        traded += 1;
                        // A multi-day bar counts only if enough trading days
                        // remain before the next label to complete that bar.
                        if length == 1 || (traded + 1) % length == 0 {
                            last = next;
                        }
                        if traded % length == 0 {
                            next = other;
                            if traded == length {
                                first = other;
                            }
                        }
                    }
                    walk.days += traded as usize;
                    let (missing, target) = if length == 1 {
                        last = next;
                        (traded, &mut walk.empty)
                    } else {
                        ((traded + 1) / length - 1, &mut walk.missing)
                    };
                    if missing > 0 {
                        target.add(
                            Some(at(index - 1).line.max(bar.line)),
                            Some(self.daily(stamp, first - before)?),
                            Some(self.daily(stamp, last - before)?),
                            missing as usize,
                            None,
                        );
                    }
                }
            }
            if previous.is_none_or(|p| day > p) {
                previous = Some(day);
                stamp = bar.time;
            }
        }
        Ok(walk)
    }

    fn first_session(&self, start: i64, end: i64) -> Option<(i64, i64)> {
        (start..end).find_map(|day| self.sessions_on(day).next().map(|span| (span.opens, day)))
    }

    fn first_of_period(day: i64, size: Size) -> Result<i64> {
        if size.unit == Unit::Week {
            Ok(day - (weekday(day) - 1).rem_euclid(7))
        } else {
            Ok(day - i64::from(date_at(day * DAY)?.day0()))
        }
    }

    // Only follow the changing first session of a week/month when both
    // neighbours are themselves first sessions. Otherwise preserve their grid.
    fn periods(&self, before: i64, after: i64, size: Size, no_rule: &mut bool) -> Result<Range> {
        let mut gap = Range::default();
        let left = epoch_day(self.day_of(before)?);
        let right = epoch_day(self.day_of(after)?);
        let start = Self::first_of_period(left, size)?;
        let stop = Self::first_of_period(right, size)?;
        let following = |day| away(day * DAY, size, 1).div_euclid(DAY);
        let mut current = following(start);
        if self.first_session(start, current) == Some((before, left))
            && self.first_session(stop, following(stop)) == Some((after, right))
        {
            while current < stop {
                let end = following(current);
                if end > stop || end <= current {
                    break;
                }
                if let Some((time, _)) = self.first_session(current, end) {
                    gap.include(time, time, 1);
                }
                current = end;
            }
            return Ok(gap);
        }
        let absent = (after - before + size.ms / 2) / size.ms - 1;
        if absent <= 0 {
            return Ok(gap);
        }
        let local = self.first_session(left, left + 1) == Some((before, left))
            && self.first_session(right, right + 1) == Some((after, right));
        let monday = |t: i64| t % DAY == 0 && weekday(t.div_euclid(DAY)) == 1;
        if !local && size.unit == Unit::Week && (!monday(before) || !monday(after)) {
            *no_rule = true;
        }
        let base = if local {
            self.zone.local(before)
        } else {
            before
        };
        for number in 1..=absent {
            let mut time = away(base, size, number);
            if local {
                time = self.zone.opening(time);
            }
            let date = self.day_of(time)?;
            let day = epoch_day(date);
            if !self.trades(date)?
                || (time % DAY != 0 && self.first_session(day, day + 1) != Some((time, day)))
            {
                *no_rule = true;
            }
            gap.include(time, time, 1);
        }
        Ok(gap)
    }

    pub(super) fn period_gaps(
        &self,
        count: usize,
        at: &impl Fn(usize) -> Bar,
        size: Size,
        report: &mut Report,
    ) -> Result<()> {
        let mut missing = Spots::default();
        let mut no_rule = false;
        for index in 1..count {
            let (before, after) = (at(index - 1), at(index));
            let mut gap = self.periods(before.time, after.time, size, &mut no_rule)?;
            gap.flush(&mut missing, before.line.max(after.line));
        }
        if missing.count != 0 {
            let longest = missing.longest;
            let total = count + missing.count;
            report.tell(
                "missing_bars",
                "look",
                missing,
                Some(total),
                json!({"longest":longest}),
            );
            if no_rule {
                if let Some(finding) = report.findings.last_mut() {
                    finding["no_rule"] = json!(true);
                }
            }
        }
        Ok(())
    }
}

use super::*;
use crate::{ordering::Order, schedule::Schedule, stamp::END, Bar};

impl Reader {
    // `last` tracks input timestamps for resolving repeated clock hours.
    // Closing and session corrections operate in *output* order instead.
    pub(super) fn send(&mut self, bar: &mut Bar, index: usize) -> Result<bool, String> {
        self.sent = true;
        if self.dated {
            let label = bar.time;
            if let Some(openings) = &self.market {
                bar.time = openings.open(label);
            }
            let unchanged = self
                .mark
                .as_ref()
                .is_some_and(|mark| mark.name == "midnight_utc")
                && label == bar.time;
            if !self.dated_note && !unchanged && self.day_answer != Some("end") {
                self.dated_note = true;
                if let Some(observer) = &mut self.observer {
                    let stand = self
                        .mark
                        .as_ref()
                        .filter(|mark| {
                            self.market.is_some() || matches!(mark.name, "day_end" | "day_before")
                        })
                        .map(|mark| mark.name);
                    self.stopped |= observer.dated_note(bar.line, stand);
                    self.listener_status()?;
                }
            }
            if Some(bar.line) == self.late {
                self.note("last_bar", bar.line);
                self.listener_status()?;
                self.late_time = Some(bar.time);
            }
        } else if let Some(length) = self.closing {
            let end = stamp::whole_end(bar.time, length);
            let start = end - length;
            bar.time = self
                .ended
                .filter(|&previous| start < previous && previous < end)
                .unwrap_or(start);
            self.ended = Some(end);
        }
        if let Some(observer) = &mut self.observer {
            self.stopped |= observer.row(bar, self.dated);
            self.listener_status()?;
        }
        if !(0..END).contains(&bar.time) {
            // A valid label can map outside the range. This is a check fault,
            // not a bad field in the original CSV.
            let (spots, _) = self
                .faults
                .entry("time_range")
                .or_insert_with(|| (Spots::default(), json!({})));
            spots.next(bar.line as usize, bar.line, None, None);
            self.engine.out_of_range(*bar);
            return Ok(false);
        }
        if self.dated || self.closing.is_some() {
            self.adjusted_disorder |= self.adjusted_last.is_some_and(|last| bar.time <= last);
            self.adjusted_last = Some(bar.time);
        }
        self.engine.row(*bar, index);
        Ok(true)
    }

    pub(super) fn finish_order(&mut self) -> Result<(), String> {
        if !self.descending {
            return Ok(());
        }
        if self.rising <= 0 {
            self.rows.reverse();
        }
        if !self.dated && self.closing.is_none() && !self.engine.needs_replay() {
            if let Some(observer) = &mut self.observer {
                for bar in self.rows.iter() {
                    if observer.row(&bar, false) {
                        self.stopped = true;
                        break;
                    }
                }
                self.listener_status()?;
                self.rows.status()?;
            }
            return Ok(());
        }
        let mut rows = std::mem::take(&mut self.rows);
        let mut sent = 0;
        rows.transform(|mut bar| {
            if self.send(&mut bar, sent)? {
                sent += 1;
            }
            Ok(bar)
        })?;
        if sent == rows.len() {
            self.rows = rows;
        } else {
            for bar in rows.iter().filter(|bar| (0..END).contains(&bar.time)) {
                self.rows.push(bar)?;
            }
            rows.status()?;
        }
        Ok(())
    }

    pub fn resolve_dates(&mut self, schedule: Option<&Schedule>) -> Result<bool, String> {
        let moved = !self.stopped && self.closing.is_some() && !self.dated && !self.has_fault;
        let answer = if self.stopped { None } else { self.day_answer };
        if self.rows.is_empty()
            || (!self.dated_note
                && self.late_time.is_none()
                && !moved
                && !matches!(answer, Some("unknown" | "end")))
        {
            return Ok(self.dated);
        }
        // A note describes all distinct times, including when corrections
        // collapsed several rows onto a single opening.
        let order = self
            .adjusted_disorder
            .then(|| Order::new(&self.rows))
            .transpose()?;
        let rows = order
            .as_ref()
            .map_or(&self.rows, |order| order.chronological(&self.rows));
        let count = rows.len();
        if count == 0 {
            rows.status()?;
            return Ok(self.dated);
        }
        let first = rows.at(0);
        let last = rows.at(count - 1);
        rows.status()?;
        let all = |column: Option<&str>| {
            let mut spots = Spots::default();
            spots.add(
                Some(first.line),
                Some(first.time),
                Some(last.time),
                count,
                column,
            );
            spots
        };
        if self.dated_note {
            if let Some(mark) = self.mark.as_ref().filter(|mark| {
                self.market.is_some() || matches!(mark.name, "day_end" | "day_before")
            }) {
                self.report.tell(
                    "days_moved",
                    "note",
                    all(None),
                    Some(count),
                    json!({"stand":mark.name}),
                );
            } else {
                let (grade, opens) = if schedule.is_some() {
                    ("note", "session")
                } else {
                    ("look", "midnight_utc")
                };
                self.report.tell(
                    "dates_only",
                    grade,
                    all(Some("date")),
                    Some(count),
                    json!({"opens":opens}),
                );
            }
        }
        if self.late_time.is_some_and(|time| time != last.time) {
            if let Some(finding) = self
                .report
                .findings
                .iter_mut()
                .find(|item| item["kind"] == "last_bar")
            {
                finding["no_rule"] = Value::Bool(true);
            }
        }
        if answer == Some("unknown") {
            self.report
                .tell("day_unclear", "look", all(None), Some(count), json!({}));
        }
        if moved || answer == Some("end") {
            let bar = if moved {
                self.told["closing"]
                    .as_str()
                    .map(str::to_owned)
                    .unwrap_or_else(|| self.told["closing"].to_string())
            } else {
                "D".to_owned()
            };
            self.report.tell(
                "closings_moved",
                "note",
                all(None),
                Some(count),
                json!({"bar":bar}),
            );
        }
        Ok(self.dated)
    }
}

use super::*;
use crate::numbers::number;

fn dated(cells: &[impl AsRef<str>], place: usize, prices: [usize; 4], dates: &mut Dates) -> bool {
    let text = trim(cell(cells, place));
    (dates.parse(text, None).is_some()
        || (text.len() >= 9 && stamp::count_allow_serial(text).is_some()))
        && prices.into_iter().all(|pos| numeric(cell(cells, pos)))
}

fn plausible(cells: &[impl AsRef<str>], first: usize) -> bool {
    let mut prices = [0.0; 4];
    for (offset, slot) in prices.iter_mut().enumerate() {
        let text = cell(cells, first + offset);
        let Some(value) = number(text, false).or_else(|| number(text, true)) else {
            return false;
        };
        *slot = value;
    }
    let [open, high, low, close] = prices;
    low <= open.min(close) && high >= open.max(close)
}

// A row of data can be the first evidence for an unfamiliar header, or
// itself be the first line of the file. Do not silently skip either case.
fn unnamed(
    text: &str,
    line: u64,
    previous: &str,
    told: &Value,
    dates: &mut Dates,
) -> Option<(Layout, bool)> {
    for separator in layout::SEPARATORS {
        let Some(cells) = layout::split_cells(text, separator) else {
            continue;
        };
        let width = cells.len();
        let names = layout::split_cells(previous, separator)
            .filter(|fields| fields.len() == width && !fields.iter().any(|s| numeric(s)))
            .map(|fields| {
                fields
                    .into_iter()
                    .map(|s| s.into_owned())
                    .collect::<Vec<_>>()
            });
        let selected = layout::chosen(told, names.as_deref(), width);
        let times: Vec<_> = ["date", "time"]
            .iter()
            .filter_map(|&role| selected.get(role).copied().filter(|&pos| pos != MISSING))
            .collect();
        let prices = PRICES.map(|role| selected.get(role).copied().unwrap_or(MISSING));
        if !times.is_empty() && !prices.contains(&MISSING) {
            if dated(&cells, times[0], prices, dates) {
                return Some((
                    Layout {
                        separator,
                        names,
                        line,
                        prices,
                        times,
                        width,
                        volume: selected.get("volume").copied().unwrap_or(MISSING),
                        ..Layout::default()
                    },
                    false,
                ));
            }
            continue;
        }
        let filled = cells
            .iter()
            .rposition(|text| !trim(text).is_empty())
            .map_or(0, |i| i + 1);
        for index in 0..filled.saturating_sub(4).min(3) {
            let stamp = trim(&cells[index]);
            let parsed = dates.parse(stamp, None);
            if parsed.is_none() && (stamp.len() < 9 || stamp::count_allow_serial(stamp).is_none()) {
                continue;
            }
            let both = parsed
                .filter(|written| written.clock.is_none())
                .and_then(|_| dates.parse(stamp, Some(trim(&cells[index + 1]))));
            let colon = both.is_some_and(|v| v.form.trim_end_matches('z').ends_with(['c', 'h']));
            let later = both.is_some() && plausible(&cells, index + 2);
            let earlier = both.is_some() && plausible(&cells, index + 1);
            let split = both.is_some() && (colon || later || !earlier);
            let first = index + if split { 2 } else { 1 };
            if !(first..first + 4).all(|pos| numeric(cell(&cells, pos))) {
                continue;
            }
            let end = trim(cell(&cells, first + 5));
            let kline = parsed.is_none()
                && end.len() == stamp.len()
                && end
                    .parse::<f64>()
                    .ok()
                    .zip(stamp.parse::<f64>().ok())
                    .is_some_and(|(end, begin)| end > begin && (end - begin + 1.0) % 1000.0 == 0.0);
            let guessed = PRICES.iter().any(|&role| !selected.contains_key(role));
            let prices =
                std::array::from_fn(|i| selected.get(PRICES[i]).copied().unwrap_or(first + i));
            let volume = selected.get("volume").copied().unwrap_or_else(|| {
                if guessed && filled > first + 4 {
                    first + 4
                } else {
                    MISSING
                }
            });
            let times = if split {
                vec![index, index + 1]
            } else {
                vec![index]
            };
            let unclear =
                names.is_some() || (filled > first + 5 && !kline) || (!colon && earlier && later);
            return Some((
                Layout {
                    separator,
                    names,
                    line,
                    prices,
                    volume,
                    times,
                    guessed,
                    width,
                    ..Layout::default()
                },
                guessed && unclear,
            ));
        }
    }
    None
}

impl Reader {
    fn missing(&mut self, mut problem: Problem, fields: &[impl AsRef<str>]) {
        if problem.line == 1 {
            let missing = layout::missing(fields, self.marked).unwrap_or("null");
            problem.words = Words::Message(format!("no column {missing}"));
        }
        self.emit(problem, self.quotable);
        self.stopped = true;
    }

    pub(super) fn missing_time(&mut self, layout: &Layout) {
        let mut problem = Problem::new("columns", layout.line);
        problem.values = json!({"columns":["time"]});
        self.missing(problem, layout.names.as_deref().unwrap_or_default());
    }

    pub(super) fn lack_names(&mut self) {
        let mut problem = self.nearest.take().unwrap_or_else(|| {
            let mut problem = Problem::new("columns", 1);
            problem.values = json!({"columns":["time","open","high","low","close"]});
            problem
        });
        if let Some(index) = self
            .before
            .iter()
            .position(|line| layout::space_header(line))
        {
            problem = Problem::new("separator", index as u64 + 1);
        }
        let before = std::mem::take(&mut self.before);
        let first = before.first().map_or("", String::as_str);
        self.missing(
            problem,
            &layout::split_cells(first, ',').unwrap_or_default(),
        );
    }

    pub(super) fn head(&mut self, text: &str, line: u64) -> Result<(), String> {
        if !trim(text).is_empty() {
            if let Some(found) = layout::best_header(text) {
                let score = found.score();
                let layout = layout::named_layout(found, line, &self.told);
                let mut absent: Vec<_> = PRICES
                    .into_iter()
                    .zip(layout.prices)
                    .filter_map(|(role, pos)| (pos == MISSING).then_some(role))
                    .collect();
                if absent.is_empty() {
                    self.quotable &= line == 1
                        && layout.separator == ','
                        && layout::missing(
                            layout.names.as_deref().unwrap_or_default(),
                            self.marked,
                        )
                        .is_none();
                    self.headers.push(text.to_owned());
                    self.layout = Some(Box::new(layout));
                    self.before.clear();
                    return Ok(());
                }
                if layout.times.is_empty() {
                    absent.insert(0, "time");
                }
                let mut problem = Problem::new("columns", line);
                problem.values = json!({"columns":absent});
                if score >= 2 {
                    self.missing(problem, &layout::split_cells(text, ',').unwrap_or_default());
                    return Ok(());
                }
                self.nearest.get_or_insert(problem);
            }
            let previous = self.before.last().map_or("", String::as_str);
            if let Some((mut layout, unclear)) =
                unnamed(text, line, previous, &self.told, &mut self.dates)
            {
                self.quotable = false;
                if unclear {
                    self.question(line, json!({"ask":"columns"}));
                    return Ok(());
                }
                for (index, passed) in std::mem::take(&mut self.before).into_iter().enumerate() {
                    let n = index as u64 + 1;
                    with_cells(&passed, layout.separator, |cells| {
                        if cells.len() == layout.width
                            && dated(cells, layout.times[0], layout.prices, &mut self.dates)
                        {
                            self.cells(&mut layout, &passed, cells, n, n)
                        } else {
                            Ok(())
                        }
                    })
                    .transpose()?;
                    if self.stopped {
                        return Ok(());
                    }
                }
                with_cells(text, layout.separator, |cells| {
                    self.cells(&mut layout, text, cells, line, line)
                })
                .transpose()?;
                self.layout = Some(Box::new(layout));
                return Ok(());
            }
        }
        self.before.push(text.to_owned());
        if self.before.len() > 5 {
            self.lack_names();
        }
        Ok(())
    }

    pub(super) fn find_column(
        &mut self,
        layout: &Layout,
        text: &str,
        cells: &[&str],
    ) -> Option<TimeColumn> {
        if let Some(found) = stamp::find_time(cells, layout, &self.told, &mut self.dates) {
            self.quotable &= engine::can_quote(found.name, trim(cell(cells, found.index)));
            return Some(found);
        }
        if layout.names.is_some()
            && self.headers.len() < 3
            && !layout.prices.iter().any(|&pos| numeric(cell(cells, pos)))
        {
            self.headers.push(text.to_owned());
            self.quotable = false;
            return None;
        }
        let selected = layout::chosen(&self.told, layout.names.as_deref(), cells.len());
        let Some(&index) = selected
            .get("date")
            .or_else(|| selected.get("time"))
            .or_else(|| layout.times.first())
        else {
            self.missing_time(layout);
            return None;
        };
        let name = match trim(layout.name(index)).to_ascii_lowercase().as_str() {
            "date" => "date",
            "timestamp" => "timestamp",
            _ => "time",
        };
        Some(TimeColumn {
            index,
            name,
            ..TimeColumn::default()
        })
    }
}

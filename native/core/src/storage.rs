//! Bounded replay of parsed bars. The caller's input is never reopened.
use crate::Bar;
use std::cell::{Cell, RefCell};
use std::fs::File;
use std::io::{Read, Seek, SeekFrom, Write};

// A small check opens no files. Thereafter the log contains whole pages and
// the not-yet-spilled suffix stays in memory. Each spilled bar uses 56 bytes.
// The suffix and four cached pages together use at most 8 MiB
// unless temporary storage is unavailable and the whole log moves to RAM.
const MEMORY_ROWS: usize = 131_072;
const PAGE_ROWS: usize = 4_096;
pub(crate) const RECORD: usize = 7 * 8;
const PAGE_BYTES: usize = PAGE_ROWS * RECORD;
#[cfg(target_arch = "wasm32")]
const VISIT_BUDGET: u64 = 128 * crate::MAX_ROWS as u64;
const MEMORY_ERROR: &str = "not enough space for bars";
const INDEX_ERROR: &str = "invalid bar storage index";
pub(crate) const READ_ERROR: &str = if cfg!(windows) {
    "The temporary file that this check needs can't be read back. Name another folder in TMP and run the check again."
} else {
    "The temporary file that this check needs can't be read back. Name another folder in TMPDIR and run the check again."
};

type StorageResult<T> = Result<T, &'static str>;

// Explicit fields avoid padding and preserve signed zero and missing volumes.
pub(crate) fn encode(bar: Bar, bytes: &mut [u8]) {
    let [open, high, low, close] = bar.prices;
    let fields = [
        bar.line,
        bar.time as u64,
        open.to_bits(),
        high.to_bits(),
        low.to_bits(),
        close.to_bits(),
        bar.volume.to_bits(),
    ];
    for (slot, value) in bytes.as_chunks_mut::<8>().0.iter_mut().zip(fields) {
        slot.copy_from_slice(&value.to_le_bytes());
    }
}

pub(crate) fn decode(bytes: &[u8]) -> StorageResult<Bar> {
    let mut slots = bytes.as_chunks::<8>().0.iter();
    let mut next = || -> StorageResult<u64> {
        let word = slots.next().ok_or(INDEX_ERROR)?;
        Ok(u64::from_le_bytes(*word))
    };
    Ok(Bar {
        line: next()?,
        time: next()? as i64,
        prices: [
            f64::from_bits(next()?),
            f64::from_bits(next()?),
            f64::from_bits(next()?),
            f64::from_bits(next()?),
        ],
        volume: f64::from_bits(next()?),
    })
}

#[derive(Default)]
struct Page {
    number: Option<usize>,
    bytes: Vec<u8>,
}

struct Disk {
    file: File,
    // Most recently used first. Concurrent forward and reverse iterators can
    // alternate between opposite ends without re-reading a page per bar.
    pages: [Page; 4],
}

impl Disk {
    #[cfg(not(target_arch = "wasm32"))]
    fn new() -> StorageResult<Option<Self>> {
        Ok(tempfile::tempfile().ok().map(|file| Self {
            file,
            pages: Default::default(),
        }))
    }

    #[cfg(target_arch = "wasm32")]
    fn new() -> StorageResult<Option<Self>> {
        Err("in-memory bar limit exceeded")
    }

    fn seek(&mut self, number: usize) -> StorageResult<()> {
        let offset = (number as u64)
            .checked_mul(PAGE_BYTES as u64)
            .ok_or(INDEX_ERROR)?;
        self.file
            .seek(SeekFrom::Start(offset))
            .map_err(|_| READ_ERROR)?;
        Ok(())
    }

    /// Select a page for replay, or a new page that will be filled completely.
    fn page(&mut self, number: usize, new: bool) -> StorageResult<&mut [u8]> {
        if self.pages[0].number != Some(number) {
            if let Some(hit) = self.pages.iter().position(|p| p.number == Some(number)) {
                self.pages[..=hit].rotate_right(1);
            } else {
                self.pages.rotate_right(1);
                if !new {
                    self.seek(number)?;
                }
                let page = &mut self.pages[0];
                if page.bytes.is_empty() {
                    page.bytes
                        .try_reserve_exact(PAGE_BYTES)
                        .map_err(|_| MEMORY_ERROR)?;
                    page.bytes.resize(PAGE_BYTES, 0);
                }
                if !new {
                    self.file
                        .read_exact(&mut page.bytes)
                        .map_err(|_| READ_ERROR)?;
                }
                page.number = Some(number);
            }
        }
        Ok(&mut self.pages[0].bytes)
    }

    /// On a short write, the complete page is still first in the cache.
    fn save(&mut self) -> StorageResult<bool> {
        self.seek(self.pages[0].number.ok_or(INDEX_ERROR)?)?;
        Ok(self.file.write_all(&self.pages[0].bytes).is_ok())
    }
}

#[derive(Default)]
pub(crate) struct BarStore {
    disk: RefCell<Option<Disk>>,
    spilled: usize,
    tail: Vec<Bar>,
    memory_only: bool,
    reversed: bool,
    #[cfg(target_arch = "wasm32")]
    visits: Cell<u64>,
    failed: Cell<Option<&'static str>>,
}

impl BarStore {
    pub(crate) fn len(&self) -> usize {
        self.spilled + self.tail.len()
    }

    pub(crate) fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub(crate) fn status(&self) -> Result<(), String> {
        match self.failed.get() {
            None => Ok(()),
            Some(reason) => Err(reason.into()),
        }
    }

    fn fail(&self, reason: &'static str) {
        if self.failed.get().is_none() {
            self.failed.set(Some(reason));
        }
    }

    pub(crate) fn clear(&mut self) {
        *self.disk.get_mut() = None;
        self.spilled = 0;
        self.tail.clear();
        self.reversed = false;
        // A reader decision may discard data, but cannot undo an I/O failure.
    }

    pub(crate) fn reverse(&mut self) {
        if self.len() > 1 {
            self.reversed = !self.reversed;
        }
    }

    pub(crate) fn push(&mut self, bar: Bar) -> Result<(), String> {
        self.status()?;
        if let Err(reason) = self.append(bar) {
            self.fail(reason);
            return Err(reason.into());
        }
        Ok(())
    }

    fn append(&mut self, bar: Bar) -> StorageResult<()> {
        #[cfg(target_arch = "wasm32")]
        if self.len() >= crate::MAX_ROWS {
            return Err("bar limit exceeded");
        }
        self.len().checked_add(1).ok_or(INDEX_ERROR)?;
        if self.reversed {
            return Err("cannot append after reversing bars");
        }
        if !self.memory_only && self.tail.len() == MEMORY_ROWS {
            self.spill()?;
        }
        if self.tail.len() == self.tail.capacity() {
            self.tail.try_reserve(1).map_err(|_| MEMORY_ERROR)?;
        }
        self.tail.push(bar);
        Ok(())
    }

    fn spill(&mut self) -> StorageResult<()> {
        let disk = self.disk.get_mut();
        if disk.is_none() {
            *disk = Disk::new()?;
        }
        let Some(disk) = disk else {
            self.memory_only = true;
            return Ok(());
        };
        for (offset, block) in self.tail.as_chunks::<PAGE_ROWS>().0.iter().enumerate() {
            let page = disk.page(self.spilled / PAGE_ROWS + offset, true)?;
            for (bar, bytes) in block.iter().zip(page.as_chunks_mut::<RECORD>().0) {
                encode(*bar, bytes);
            }
            if !disk.save()? {
                return self.recover();
            }
        }
        self.spilled += self.tail.len();
        self.tail.clear();
        Ok(())
    }

    // Only whole batches count. The failed page is outside that prefix on
    // append. During an in-place rewrite it replaces a possibly torn page;
    // take it out of the cache before reading anything that might evict it.
    fn recover(&mut self) -> StorageResult<()> {
        let mut disk = self.disk.get_mut().take().ok_or(INDEX_ERROR)?;
        self.memory_only = true;
        if self.spilled == 0 {
            return Ok(());
        }
        let mut bars = Vec::new();
        bars.try_reserve_exact(self.len().saturating_add(MEMORY_ROWS))
            .map_err(|_| MEMORY_ERROR)?;
        let changed = std::mem::take(&mut disk.pages[0]);
        for number in 0..self.spilled / PAGE_ROWS {
            let page = if changed.number == Some(number) {
                changed.bytes.as_slice()
            } else {
                disk.page(number, false)?
            };
            for record in page.as_chunks::<RECORD>().0 {
                bars.push(decode(record)?);
            }
        }
        bars.append(&mut self.tail);
        self.tail = bars;
        self.spilled = 0;
        Ok(())
    }

    #[cfg(target_arch = "wasm32")]
    fn visit(&self, count: usize) -> StorageResult<()> {
        let visits = self
            .visits
            .get()
            .checked_add(count as u64)
            .filter(|&n| n <= VISIT_BUDGET)
            .ok_or("bar replay work limit exceeded")?;
        self.visits.set(visits);
        Ok(())
    }

    fn read(&self, index: usize) -> StorageResult<Bar> {
        #[cfg(target_arch = "wasm32")]
        self.visit(1)?;
        if index >= self.len() {
            return Err(INDEX_ERROR);
        }
        let physical = if self.reversed {
            self.len() - 1 - index
        } else {
            index
        };
        if physical >= self.spilled {
            return self
                .tail
                .get(physical - self.spilled)
                .copied()
                .ok_or(INDEX_ERROR);
        }
        let mut disk = self
            .disk
            .try_borrow_mut()
            .map_err(|_| "bar storage is busy")?;
        let disk = disk.as_mut().ok_or(INDEX_ERROR)?;
        let page = disk.page(physical / PAGE_ROWS, false)?;
        let offset = physical % PAGE_ROWS * RECORD;
        decode(page.get(offset..offset + RECORD).ok_or(INDEX_ERROR)?)
    }

    /// The analysis API expects a value even on failure. Once a read fails,
    /// never attempt more I/O; the owner checks status before returning a report.
    pub(crate) fn at(&self, index: usize) -> Bar {
        if self.failed.get().is_none() {
            match self.read(index) {
                Ok(bar) => return bar,
                Err(reason) => self.fail(reason),
            }
        }
        Bar {
            line: 1,
            time: 0,
            prices: [1.0; 4],
            volume: f64::NAN,
        }
    }

    pub(crate) fn iter(
        &self,
    ) -> impl DoubleEndedIterator<Item = Bar> + Clone + ExactSizeIterator + '_ {
        (0..self.len()).map(move |index| self.at(index))
    }

    /// Apply stateful time resolution exactly once in logical emission order,
    /// including the reversed partial suffix before any earlier disk pages.
    pub(crate) fn transform(
        &mut self,
        mut apply: impl FnMut(Bar) -> Result<Bar, String>,
    ) -> Result<(), String> {
        self.status()?;
        let result = self.rewrite(&mut apply);
        if result.is_err() {
            self.fail("bar transformation failed");
        }
        result
    }

    fn rewrite(
        &mut self,
        apply: &mut impl FnMut(Bar) -> Result<Bar, String>,
    ) -> Result<(), String> {
        #[cfg(target_arch = "wasm32")]
        self.visit(self.len())?;
        let mut start = 0;
        if self.reversed {
            for bar in self.tail.iter_mut().rev() {
                *bar = apply(*bar)?;
            }
        }
        if let Some(disk) = self.disk.get_mut() {
            let count = self.spilled / PAGE_ROWS;
            for position in 0..count {
                let number = if self.reversed {
                    count - 1 - position
                } else {
                    position
                };
                let page = disk.page(number, false)?;
                let mut records = page.as_chunks_mut::<RECORD>().0.iter_mut();
                while let Some(record) = if self.reversed {
                    records.next_back()
                } else {
                    records.next()
                } {
                    encode(apply(decode(record)?)?, record);
                }
                if !disk.save()? {
                    self.recover()?;
                    // The current page and everything before it in emission
                    // order have already passed through the stateful callback.
                    if self.reversed {
                        for bar in self.tail[..number * PAGE_ROWS].iter_mut().rev() {
                            *bar = apply(*bar)?;
                        }
                    } else {
                        start = (number + 1) * PAGE_ROWS;
                    }
                    break;
                }
            }
        }
        if !self.reversed {
            for bar in &mut self.tail[start..] {
                *bar = apply(*bar)?;
            }
        }
        Ok(())
    }
}

#[cfg(all(test, not(target_arch = "wasm32")))]
mod tests {
    use super::{Bar, BarStore, MEMORY_ROWS, PAGE_BYTES, PAGE_ROWS};
    use std::io::{Seek, SeekFrom, Write};

    fn bar(index: usize) -> Bar {
        Bar {
            line: index as u64 + 2,
            time: index as i64,
            prices: [1.0, 2.5, -0.0, 1.25],
            volume: f64::NAN,
        }
    }

    fn spilled() -> BarStore {
        let mut rows = BarStore::default();
        for index in 0..MEMORY_ROWS + 3 {
            rows.push(bar(index)).unwrap();
        }
        rows
    }

    // Freeze the file at the point where a write broke. A separate writable
    // handle lets the test leave a partial page behind, even during a rewrite.
    fn freeze(rows: &mut BarStore) -> tempfile::NamedTempFile {
        let disk = rows.disk.get_mut().as_mut().unwrap();
        let mut copy = tempfile::NamedTempFile::new().unwrap();
        disk.file.rewind().unwrap();
        std::io::copy(&mut disk.file, &mut copy).unwrap();
        disk.file = std::fs::File::open(copy.path()).unwrap();
        copy
    }

    #[test]
    fn partial_batch_keeps_the_entire_tail_and_only_the_committed_prefix() {
        let mut rows = spilled();
        let mut file = freeze(&mut rows);
        file.write_all(&vec![0x55; PAGE_BYTES + 13]).unwrap();
        let count = 2 * MEMORY_ROWS + 7;
        for index in rows.len()..count {
            rows.push(bar(index)).unwrap();
        }
        assert!(rows.disk.get_mut().is_none());
        assert_eq!(rows.len(), count);
        for (index, item) in rows.iter().enumerate() {
            assert_eq!(item.line, bar(index).line);
            assert_eq!(item.time, bar(index).time);
        }
        rows.status().unwrap();
    }

    #[test]
    fn partial_rewrite_resumes_after_the_changed_page_in_both_directions() {
        for reverse in [false, true] {
            let mut rows = spilled();
            let mut file = freeze(&mut rows);
            let mut start = 0;
            if reverse {
                rows.reverse();
                start = (MEMORY_ROWS - PAGE_ROWS) * super::RECORD;
            }
            file.seek(SeekFrom::Start(start as u64)).unwrap();
            let len = rows.len();
            let mut seen = 0;
            rows.transform(|mut item| {
                let index = if reverse { len - 1 - seen } else { seen };
                assert_eq!(item.time, index as i64);
                item.time += 3 * seen as i64 + 1;
                if seen == PAGE_ROWS / 2 {
                    file.write_all(&[0xff; 93]).unwrap();
                }
                seen += 1;
                Ok(item)
            })
            .unwrap();
            assert_eq!(seen, len);
            assert!(rows.disk.get_mut().is_none());
            for (pos, item) in rows.iter().enumerate() {
                let index = if reverse { len - 1 - pos } else { pos };
                assert_eq!(item.line, bar(index).line);
                assert_eq!(item.time, index as i64 + 3 * pos as i64 + 1);
            }
            rows.status().unwrap();
        }
    }

    #[test]
    fn missing_committed_data_during_recovery_reports_the_temp_folder() {
        let mut rows = spilled();
        let file = freeze(&mut rows);
        file.as_file().set_len(1).unwrap();
        for index in rows.len()..2 * MEMORY_ROWS {
            rows.push(bar(index)).unwrap();
        }
        let reason = rows.push(bar(rows.len())).unwrap_err();
        super::assert_read_error(&reason);
        assert_eq!(rows.status().unwrap_err(), reason);
    }

    #[test]
    fn stateful_rewrite_visits_newest_first_input_in_emission_order() {
        let mut rows = spilled();
        rows.reverse();
        let mut seen = 0;
        rows.transform(|mut bar| {
            bar.time = seen;
            seen += 1;
            Ok(bar)
        })
        .unwrap();
        assert_eq!(seen as usize, rows.len());
        let forward = rows.iter();
        for (index, (bar, other)) in forward.clone().zip(forward.rev()).enumerate() {
            assert_eq!(bar.line, (rows.len() + 1 - index) as u64);
            assert_eq!(bar.time, index as i64);
            assert_eq!(other.line, index as u64 + 2);
            assert_eq!(other.time, (rows.len() - 1 - index) as i64);
            assert_eq!(bar.prices[2].to_bits(), (-0.0_f64).to_bits());
            assert!(bar.volume.is_nan());
        }
        rows.status().unwrap();
    }

    #[test]
    fn a_short_read_is_terminal_even_if_the_reader_discards_its_bars() {
        let mut rows = spilled();
        rows.disk
            .get_mut()
            .as_ref()
            .unwrap()
            .file
            .set_len(0)
            .unwrap();
        // The first page was evicted while writing the later pages.
        rows.at(0);
        let reason = rows.status().unwrap_err();
        super::assert_read_error(&reason);
        rows.clear();
        assert!(rows.is_empty());
        assert_eq!(rows.status(), Err(reason));
    }
}

#[cfg(all(test, not(target_arch = "wasm32")))]
pub(crate) fn assert_read_error(reason: &str) {
    let variable = if cfg!(windows) { "TMP" } else { "TMPDIR" };
    assert_eq!(
        reason,
        format!("The temporary file that this check needs can't be read back. Name another folder in {variable} and run the check again.")
    );
}

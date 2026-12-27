//! Fixed-width external sort for both bars and duplicate ranges. A record's
//! first two big-endian words (time, ordinal) give it a unique bytewise order.
use crate::MAX_ROWS;
use std::cmp::Reverse;
use std::collections::BinaryHeap;
use std::fs::File;
use std::io::{BufWriter, Read, Seek, SeekFrom, Write};

pub(super) type Record<const N: usize> = [[u8; 8]; N];
const FAN_IN: usize = 32;
const BLOCK: usize = 1024;
const MEMORY: &str = "not enough space to order bars";
const LIMIT: &str = "bar ordering limit exceeded";

#[cfg(not(target_arch = "wasm32"))]
fn scratch() -> Result<Option<File>, String> {
    Ok(tempfile::tempfile().ok())
}

#[cfg(target_arch = "wasm32")]
fn scratch() -> Result<Option<File>, String> {
    Err("in-memory bar ordering limit exceeded".into())
}

// All runs except the last have the same length. Normally only the current
// run is held in memory. If scratch fills, keep all records in memory.
pub(super) struct Sort<const N: usize> {
    capacity: usize,
    pending: Vec<Record<N>>,
    file: Option<File>,
    count: usize,
}

impl<const N: usize> Sort<N> {
    pub(super) fn new(capacity: usize) -> Self {
        Self {
            capacity,
            pending: Vec::new(),
            file: None,
            count: 0,
        }
    }

    pub(super) fn push(&mut self, item: Record<N>) -> Result<(), String> {
        if self.count >= MAX_ROWS {
            return Err(LIMIT.into());
        }
        if self.pending.len() == self.capacity {
            if self.file.is_none() {
                self.file = scratch()?;
            }
            self.spill()?;
        }
        if self.pending.len() == self.pending.capacity() {
            self.pending.try_reserve(1).map_err(|_| MEMORY)?;
        }
        self.pending.push(item);
        self.count += 1;
        Ok(())
    }

    fn spill(&mut self) -> Result<(), String> {
        if let Some(file) = self.file.as_mut() {
            self.pending.sort_unstable();
            if file
                .write_all(self.pending.as_flattened().as_flattened())
                .is_ok()
            {
                self.pending.clear();
                return Ok(());
            }
        }
        self.recover()
    }

    // A failed write may have appended part of pending. Read exactly the
    // committed prefix after pending; their relative order is immaterial.
    fn recover(&mut self) -> Result<(), String> {
        self.capacity = MAX_ROWS;
        let start = self.pending.len();
        let committed = self.count.checked_sub(start).ok_or(LIMIT)?;
        let file = self.file.take();
        if committed != 0 {
            let mut file = file.ok_or(LIMIT)?;
            self.pending
                .try_reserve_exact(committed)
                .map_err(|_| MEMORY)?;
            self.pending.resize(self.count, [[0; 8]; N]);
            let bytes = self.pending[start..].as_flattened_mut().as_flattened_mut();
            file.rewind()
                .and_then(|_| file.read_exact(bytes))
                .map_err(|_| crate::storage::NO_ROOM)?;
        }
        Ok(())
    }

    pub(super) fn finish(
        self,
        emit: impl FnMut(Record<N>) -> Result<(), String>,
    ) -> Result<(), String> {
        self.finish_with(emit, scratch)
    }

    fn finish_with(
        mut self,
        mut emit: impl FnMut(Record<N>) -> Result<(), String>,
        mut create: impl FnMut() -> Result<Option<File>, String>,
    ) -> Result<(), String> {
        if self.file.is_some() {
            self.spill()?;
            if self.pending.is_empty() {
                self.pending = Vec::new();
            }
        }
        let mut run = self.capacity;
        // At 100M rows there are at most 763 runs, then 24. The final
        // merge feeds the consumer directly. During the intermediate pass
        // input bars + source + destination take at most (56+64+64)*100M
        // bytes; both sort files are dropped before sorting any ranges.
        'passes: while let Some(source) = self.file.as_mut() {
            if self.count.div_ceil(run) <= FAN_IN {
                merge(source, 0, self.count, run, |item| emit(item).map(|_| true))?;
                return Ok(());
            }
            let group = run.checked_mul(FAN_IN).ok_or(LIMIT)?;
            let Some(dest) = create()? else { break };
            let mut dest = BufWriter::with_capacity(64 * 1024, dest);
            for start in (0..self.count).step_by(group) {
                let end = (start + group).min(self.count);
                let complete = merge::<N>(source, start, end, run, |item| {
                    Ok(dest.write_all(item.as_flattened()).is_ok())
                })?;
                if !complete {
                    break 'passes;
                }
            }
            // Keep the source until the destination has fully flushed.
            let Ok(next) = dest.into_inner() else { break };
            self.file = Some(next);
            run = group;
        }
        if self.file.is_some() {
            self.recover()?;
        }
        self.pending.sort_unstable();
        self.pending.into_iter().try_for_each(emit)
    }
}

// Cursors share one file descriptor. Every refill seeks explicitly: a
// cloned File would still share its current offset with the other readers.
struct Cursor<const N: usize> {
    next: usize,
    end: usize,
    block: Vec<Record<N>>,
    used: usize,
}

impl<const N: usize> Cursor<N> {
    fn next(&mut self, file: &mut File) -> Result<Option<Record<N>>, String> {
        if self.used == self.block.len() {
            if self.next == self.end {
                return Ok(None);
            }
            let count = (self.end - self.next).min(BLOCK);
            self.block.clear();
            self.block.try_reserve_exact(count).map_err(|_| MEMORY)?;
            self.block.resize(count, [[0; 8]; N]);
            let offset = (self.next as u64)
                .checked_mul(std::mem::size_of::<Record<N>>() as u64)
                .ok_or(LIMIT)?;
            file.seek(SeekFrom::Start(offset))
                .map_err(|_| "cannot seek temporary bar order")?;
            file.read_exact(self.block.as_flattened_mut().as_flattened_mut())
                .map_err(|_| "cannot read temporary bar order")?;
            self.next += count;
            self.used = 0;
        }
        let item = self.block[self.used];
        self.used += 1;
        Ok(Some(item))
    }
}

// Only an intermediate destination can decline a record (Ok(false)).
// Propagate all source and final consumer errors without retrying.
fn merge<const N: usize>(
    file: &mut File,
    start: usize,
    end: usize,
    run: usize,
    mut emit: impl FnMut(Record<N>) -> Result<bool, String>,
) -> Result<bool, String> {
    let mut cursors = Vec::new();
    let mut heads = BinaryHeap::new();
    cursors.try_reserve_exact(FAN_IN).map_err(|_| MEMORY)?;
    heads.try_reserve_exact(FAN_IN).map_err(|_| MEMORY)?;
    for next in (start..end).step_by(run) {
        let mut cursor = Cursor::<N> {
            next,
            end: (next + run).min(end),
            block: Vec::new(),
            used: 0,
        };
        if let Some(item) = cursor.next(file)? {
            heads.push(Reverse((item, cursors.len())));
        }
        cursors.push(cursor);
    }
    while let Some(Reverse((item, index))) = heads.pop() {
        if !emit(item)? {
            return Ok(false);
        }
        if let Some(next) = cursors[index].next(file)? {
            heads.push(Reverse((next, index)));
        }
    }
    Ok(true)
}

#[cfg(all(test, not(target_arch = "wasm32")))]
mod tests {
    use super::{merge, Sort, FAN_IN};
    use std::fs::File;
    use tempfile::NamedTempFile;

    #[test]
    fn merges_partial_runs_across_generations_and_block_boundaries() {
        let run = 67;
        let count = run * (FAN_IN + 2) + 3;
        let mut sort = Sort::new(run);
        for index in (0..count as u64).rev() {
            sort.push([index % 9, index].map(u64::to_be_bytes)).unwrap();
        }
        let mut expected = (0..9).flat_map(|key| {
            (key..count as u64)
                .step_by(9)
                .map(move |index| [key, index])
        });
        sort.finish(|item| {
            assert_eq!(Some(item.map(u64::from_be_bytes)), expected.next());
            Ok(())
        })
        .unwrap();
        assert_eq!(expected.next(), None);
    }

    #[test]
    fn a_short_run_is_an_error_not_end_of_input() {
        let mut file = tempfile::tempfile().unwrap();
        let result = merge::<2>(&mut file, 0, 1, 1, |_| Ok(true));
        assert_eq!(result.unwrap_err(), "cannot read temporary bar order");
    }

    #[test]
    fn failed_run_keeps_pending_and_only_the_complete_prefix() {
        for truncate in [false, true] {
            let mut file = NamedTempFile::new().unwrap();
            let mut sort = Sort::new(3);
            sort.file = Some(file.reopen().unwrap());
            let mut expected = Vec::new();
            for i in (0..6u64).rev() {
                let item = [i % 2, i, !i, i * 3].map(u64::to_be_bytes);
                sort.push(item).unwrap();
                expected.push(item);
            }
            // A failed write can leave an arbitrary fraction of the next run.
            let prefix = file.as_file().metadata().unwrap().len();
            file.as_file_mut().set_len(prefix + 13).unwrap();
            if truncate {
                file.as_file_mut().set_len(prefix - 1).unwrap();
            }
            sort.file = Some(File::open(file.path()).unwrap());
            let item = [7u64.to_be_bytes(); 4];
            let result = sort.push(item);
            if truncate {
                assert_eq!(result.unwrap_err(), crate::storage::NO_ROOM);
                continue;
            }
            result.unwrap();
            expected.push(item);
            expected.sort_unstable();
            let mut actual = Vec::new();
            sort.finish(|item| {
                actual.push(item);
                Ok(())
            })
            .unwrap();
            assert_eq!(actual, expected);
        }
    }

    #[test]
    fn failed_intermediate_create_write_or_flush_emits_once_from_source() {
        // A regular file cannot serve as a directory or, opened read-only,
        // accept a buffered flush. Exercise both sides of the buffer boundary.
        let file = NamedTempFile::new().unwrap();
        for (run, create) in [(2, false), (2, true), (64, true)] {
            let mut sort = Sort::new(run);
            let mut expected = Vec::new();
            for i in (0..(FAN_IN * run + 1) as u64).rev() {
                let item = [i % 7, i, 3, 4, 5, 6, 7, !i].map(u64::to_be_bytes);
                sort.push(item).unwrap();
                expected.push(item);
            }
            expected.sort_unstable();
            let mut actual = Vec::new();
            let mut attempts = 0;
            sort.finish_with(
                |item| {
                    actual.push(item);
                    Ok(())
                },
                || {
                    attempts += 1;
                    if create {
                        Ok(Some(File::open(file.path()).unwrap()))
                    } else {
                        Ok(tempfile::tempfile_in(file.path()).ok())
                    }
                },
            )
            .unwrap();
            assert_eq!(attempts, 1);
            assert_eq!(actual, expected);
        }
    }
}

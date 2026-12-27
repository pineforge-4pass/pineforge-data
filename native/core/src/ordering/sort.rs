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
fn scratch() -> Result<File, String> {
    tempfile::tempfile().map_err(|_| "cannot create temporary bar order".into())
}

#[cfg(target_arch = "wasm32")]
fn scratch() -> Result<File, String> {
    Err("in-memory bar ordering limit exceeded".into())
}

fn write(file: &mut impl Write, data: &[u8]) -> Result<(), String> {
    file.write_all(data)
        .map_err(|_| "cannot write temporary bar order".into())
}

// All runs except the last have the same length. Only the current run is
// held in memory, and a small sort never creates a file.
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
                self.file = Some(scratch()?);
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
        self.pending.sort_unstable();
        write(
            self.file.as_mut().ok_or(LIMIT)?,
            self.pending.as_flattened().as_flattened(),
        )?;
        self.pending.clear();
        Ok(())
    }

    pub(super) fn finish(
        mut self,
        mut emit: impl FnMut(Record<N>) -> Result<(), String>,
    ) -> Result<(), String> {
        if self.file.is_none() {
            self.pending.sort_unstable();
            return self.pending.into_iter().try_for_each(emit);
        }
        self.spill()?;
        drop(self.pending);
        let mut source = self.file.ok_or(LIMIT)?;
        let mut run = self.capacity;
        // At 100M rows there are at most 763 runs, then 24. The final
        // merge feeds the consumer directly. During the intermediate pass
        // input bars + source + destination take at most (56+64+64)*100M
        // bytes; both sort files are dropped before sorting any ranges.
        while self.count.div_ceil(run) > FAN_IN {
            let group = run.checked_mul(FAN_IN).ok_or(LIMIT)?;
            let mut dest = BufWriter::with_capacity(64 * 1024, scratch()?);
            for start in (0..self.count).step_by(group) {
                let end = (start + group).min(self.count);
                merge::<N>(&mut source, start, end, run, |item| {
                    write(&mut dest, item.as_flattened())
                })?;
            }
            source = dest
                .into_inner()
                .map_err(|_| "cannot flush temporary bar order")?;
            run = group;
        }
        merge(&mut source, 0, self.count, run, &mut emit)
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

fn merge<const N: usize>(
    file: &mut File,
    start: usize,
    end: usize,
    run: usize,
    mut emit: impl FnMut(Record<N>) -> Result<(), String>,
) -> Result<(), String> {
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
        emit(item)?;
        if let Some(next) = cursors[index].next(file)? {
            heads.push(Reverse((next, index)));
        }
    }
    Ok(())
}

#[cfg(all(test, not(target_arch = "wasm32")))]
mod tests {
    use super::{merge, scratch, Sort, FAN_IN};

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
        let result = merge::<2>(&mut scratch().unwrap(), 0, 1, 1, |_| Ok(()));
        assert_eq!(result.unwrap_err(), "cannot read temporary bar order");
    }
}

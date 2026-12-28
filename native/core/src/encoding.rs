//! Select the bar file's codec once. Trade inputs keep the strict `Lines` path.

use crate::layout::{best_header, PRICES};
use crate::lines::{Error, MAX_UNITS, PACKED};
use encoding_rs::{Decoder, BIG5, GB18030, UTF_16BE, UTF_16LE, UTF_8};

mod legacy;
mod records;

enum Codec {
    Unicode(Decoder),
    Legacy(legacy::Legacy),
}

type Event<'a> = Result<&'a [u8], &'static str>;

fn has_header(mut text: &str) -> bool {
    // The first six physical lines, counting CRLF as one separator.
    for _ in 0..6 {
        let end = text.find(['\r', '\n']).unwrap_or(text.len());
        let (line, rest) = text.split_at(end);
        if !line.is_ascii() && best_header(line).is_some_and(|h| h.score() == PRICES.len()) {
            return true;
        }
        if rest.is_empty() {
            break;
        }
        text = rest.strip_prefix("\r\n").unwrap_or(&rest[1..]);
    }
    false
}

fn legacy(sample: &[u8]) -> Option<Codec> {
    // A partial UTF-8 character at the sample boundary is not a decoding error.
    std::str::from_utf8(sample).err()?.error_len()?;
    let prefix = &sample[..sample.len().min(MAX_UNITS)];
    for codec in [BIG5, GB18030] {
        let mut text = String::new();
        legacy::Legacy::new(codec).decode(prefix, true, &mut text);
        if has_header(&text) {
            return Some(Codec::Legacy(legacy::Legacy::new(codec)));
        }
    }
    None
}

#[derive(Default)]
pub(crate) struct Source {
    lines: records::Records,
    sample: Vec<u8>,
    endings: usize,
    started: bool,
    decoder: Option<Codec>,
    decoded: String,
    first: bool,
    strip_mark: bool,
    non_utf8: bool,
    marked: bool,
}

impl Source {
    pub(crate) fn is_non_utf8(&self) -> bool {
        self.non_utf8
    }

    pub(crate) fn marked(&self) -> bool {
        self.marked
    }

    pub(crate) fn push_events<E>(
        &mut self,
        mut bytes: &[u8],
        mut take: impl FnMut(u64, Event<'_>, bool, bool) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        // Mirror _Source._text: an input piece is at most 4096 bytes, so the
        // only sample kept is strictly smaller than MAX_UNITS + 4096.
        while !self.started && !bytes.is_empty() {
            let (part, rest) = bytes.split_at(bytes.len().min(4096));
            bytes = rest;
            self.sample.extend_from_slice(part);
            self.endings += part.iter().filter(|&&b| matches!(b, b'\r' | b'\n')).count();
            if self.endings > 18 || self.sample.len() >= MAX_UNITS {
                self.begin(&mut take)?;
            }
        }
        for piece in bytes.chunks(4096) {
            self.feed(piece, false, &mut take)?;
        }
        Ok(())
    }

    pub(crate) fn push_text<E>(
        &mut self,
        text: &str,
        mut take: impl FnMut(u64, Event<'_>, bool, bool) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        if text.is_empty() {
            return Ok(());
        }
        if !self.started && !self.sample.is_empty() {
            self.begin(&mut take)?;
        }
        if !self.started {
            self.started = true;
            self.first = true;
        }
        // End the current byte decoder without ending the physical line.
        if self.decoder.is_some() {
            self.feed(&[], true, &mut take)?;
            self.decoder = None;
        }
        let mut rest = text;
        while !rest.is_empty() {
            let end = rest.char_indices().nth(4096).map_or(rest.len(), |(i, _)| i);
            let (piece, next) = rest.split_at(end);
            self.piece(piece, &mut take)?;
            rest = next;
        }
        Ok(())
    }

    pub(crate) fn finish_events<E>(
        &mut self,
        mut take: impl FnMut(u64, Event<'_>, bool, bool) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        if !self.started {
            self.begin(&mut take)?;
        }
        if self.decoder.is_some() {
            self.feed(&[], true, &mut take)?;
        }
        let (non_utf8, marked) = (self.non_utf8, self.marked);
        self.lines
            .finish(|line, event| take(line, event, non_utf8, marked))
    }

    fn begin<E>(
        &mut self,
        take: impl FnMut(u64, Event<'_>, bool, bool) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        self.started = true;
        let sample = std::mem::take(&mut self.sample);
        if PACKED.iter().any(|magic| sample.starts_with(magic)) {
            return Err(Error::Packed(1));
        }
        self.marked = sample.starts_with(b"\xef\xbb\xbf");
        self.first = true;
        self.strip_mark = true;
        self.decoder = match sample.as_slice() {
            [0xff, 0xfe, ..] | [1..=255, 0, 1..=255, 0, ..] => {
                Some(Codec::Unicode(UTF_16LE.new_decoder_without_bom_handling()))
            }
            [0xfe, 0xff, ..] | [0, 1..=255, 0, 1..=255, ..] => {
                Some(Codec::Unicode(UTF_16BE.new_decoder_without_bom_handling()))
            }
            _ => legacy(&sample),
        };
        self.non_utf8 = self.decoder.is_some();
        self.feed(&sample, false, take)
    }

    fn feed<E>(
        &mut self,
        bytes: &[u8],
        last: bool,
        take: impl FnMut(u64, Event<'_>, bool, bool) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        // A complete UTF-8 block needs no decoder state or second copy.
        if self.decoder.is_none() {
            if let Ok(text) = std::str::from_utf8(bytes) {
                return self.piece(text, take);
            }
        }
        let decoder = self
            .decoder
            .get_or_insert_with(|| Codec::Unicode(UTF_8.new_decoder_without_bom_handling()));
        let mut block = std::mem::take(&mut self.decoded);
        block.clear();
        // One call is at most the initial sample (65,536 + 4,095 bytes).
        self.lines.broken |= match decoder {
            Codec::Unicode(decoder) => {
                let size = decoder
                    .max_utf8_buffer_length(bytes.len())
                    .ok_or(Error::TooLong(1))?;
                block.try_reserve(size).map_err(|_| Error::TooLong(1))?;
                decoder.decode_to_string(bytes, &mut block, last).2
            }
            Codec::Legacy(decoder) => decoder.decode(bytes, last, &mut block),
        };
        let result = self.piece(&block, take);
        self.decoded = block;
        result
    }

    fn piece<E>(
        &mut self,
        mut text: &str,
        mut take: impl FnMut(u64, Event<'_>, bool, bool) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        if std::mem::take(&mut self.strip_mark) {
            text = text.strip_prefix('\u{feff}').unwrap_or(text);
        }
        if self.first && !text.is_empty() {
            self.first = false;
            if let Some(rest) = text.strip_prefix('\u{feff}') {
                text = rest;
                self.marked = true;
            }
        }
        let (non_utf8, marked) = (self.non_utf8, self.marked);
        self.lines
            .piece(text, |line, event| take(line, event, non_utf8, marked))
    }
}

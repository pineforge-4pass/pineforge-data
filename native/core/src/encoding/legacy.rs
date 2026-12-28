//! Python's Big5 and GB18030 are narrower/older than the web codecs. Hand
//! encoding_rs only complete, shared runs, so it never chooses error boundaries.

use encoding_rs::{Decoder, Encoding, BIG5};

pub(super) struct Legacy {
    big5: bool,
    decoder: Decoder,
    buffer: Vec<u8>,
}

impl Legacy {
    pub(super) fn new(codec: &'static Encoding) -> Self {
        Self {
            big5: codec == BIG5,
            decoder: codec.new_decoder_without_bom_handling(),
            buffer: Vec::new(),
        }
    }

    pub(super) fn decode(&mut self, bytes: &[u8], last: bool, out: &mut String) -> bool {
        self.buffer.extend_from_slice(bytes);
        let data = &self.buffer;
        // Even a run of single-byte errors fits, with room for decoder lookahead.
        out.reserve(data.len() * 3 + 4);
        let mut broken = false;
        let mut start = 0;
        let mut pos = 0;
        while pos < data.len() {
            let part = &data[pos..];
            if part[0].is_ascii() {
                pos += 1;
                continue;
            }
            let unit = if self.big5 { big5(part) } else { gb18030(part) };
            let (width, ch) = match unit {
                Unit::Shared(width) => {
                    pos += width;
                    continue;
                }
                Unit::Mapped(width, ch) => (width, ch),
                Unit::Incomplete if !last => break,
                // A malformed sequence consumes only its lead; a truncated
                // sequence at EOF consumes the entire remaining fragment.
                Unit::Invalid => {
                    broken = true;
                    (1, char::REPLACEMENT_CHARACTER)
                }
                Unit::Incomplete => {
                    broken = true;
                    (part.len(), char::REPLACEMENT_CHARACTER)
                }
            };
            if start < pos {
                broken |= self
                    .decoder
                    .decode_to_string(&data[start..pos], out, false)
                    .2;
            }
            out.push(ch);
            pos += width;
            start = pos;
        }
        if start < pos {
            broken |= self
                .decoder
                .decode_to_string(&data[start..pos], out, false)
                .2;
        }
        self.buffer.drain(..pos); // at most three bytes remain
        broken
    }
}

enum Unit {
    Shared(usize),
    Mapped(usize, char),
    Invalid,
    Incomplete,
}

fn big5(bytes: &[u8]) -> Unit {
    let &[lead, trail, ..] = bytes else {
        return Unit::Incomplete;
    };
    let end = match lead {
        0xa1..=0xa2 | 0xa4..=0xc6 | 0xc9..=0xf8 => 0xfe,
        0xa3 => 0xbf,
        0xc7 => 0xfc,
        0xf9 => 0xd5,
        _ => return Unit::Invalid,
    };
    if !(0x40..=0x7e).contains(&trail) && !(0xa1..=end).contains(&trail) {
        return Unit::Invalid;
    }
    // Original Big5 punctuation, then the kana, Cyrillic and enclosed digits
    // displaced by the Hong Kong extensions in the web index.
    let pair = u16::from_be_bytes([lead, trail]);
    let scalar = match pair {
        0xa145 => 0x2022,
        0xa14e => 0xff64,
        0xa1c2 => 0x203e,
        0xa1e3 => 0x223c,
        0xa1f2 => 0x2641,
        0xa1f3 => 0x2609,
        0xa241 => 0xff0f,
        0xa242 => 0xff3c,
        0xa244 => 0x00a5,
        0xa246 => 0x00a2,
        0xa247 => 0x00a3,
        0xc6a1 => 0x30fe,
        0xc6a2..=0xc6a3 => 0x309d + (pair - 0xc6a2),
        0xc6a4 => 0x3005,
        0xc6a5..=0xc6f7 => 0x3041 + (pair - 0xc6a5),
        0xc6f8..=0xc6fe => 0x30a1 + (pair - 0xc6f8),
        0xc740..=0xc77e => 0x30a8 + (pair - 0xc740),
        0xc7a1..=0xc7b0 => 0x30e7 + (pair - 0xc7a1),
        0xc7b1..=0xc7b2 => 0x0414 + (pair - 0xc7b1),
        0xc7b3 => 0x0401,
        0xc7b4..=0xc7ba => 0x0416 + (pair - 0xc7b4),
        0xc7bb..=0xc7cd => 0x0423 + (pair - 0xc7bb),
        0xc7ce => 0x0451,
        0xc7cf..=0xc7e8 => 0x0436 + (pair - 0xc7cf),
        0xc7e9..=0xc7f2 => 0x2460 + (pair - 0xc7e9),
        0xc7f3..=0xc7fc => 0x2474 + (pair - 0xc7f3),
        _ => return Unit::Shared(2),
    };
    Unit::Mapped(2, char::from_u32(scalar.into()).unwrap())
}

fn gb18030(bytes: &[u8]) -> Unit {
    let &[lead, trail, ..] = bytes else {
        return Unit::Incomplete;
    };
    // Like CPython, wait for all four bytes before validating any of them.
    if trail.is_ascii_digit() {
        let &[_, _, third, fourth, ..] = bytes else {
            return Unit::Incomplete;
        };
        if !(0x81..=0xfe).contains(&third) || !fourth.is_ascii_digit() {
            return Unit::Invalid;
        }
        return match u32::from_be_bytes([lead, trail, third, fourth]) {
            0x8135_f437 => Unit::Mapped(4, '\u{1e3f}'),
            // Last BMP pointer (39419), then U+10000 through U+10FFFF.
            0x8130_8130..=0x8431_a439 | 0x9030_8130..=0xe332_9a35 => Unit::Shared(4),
            _ => Unit::Invalid,
        };
    }
    if !(0x81..=0xfe).contains(&lead) || !matches!(trail, 0x40..=0x7e | 0x80..=0xfe) {
        return Unit::Invalid;
    }
    // Python retains the original private-use mappings changed by later
    // revisions of GB18030 and the web's special handling of A3 A0.
    let pair = u16::from_be_bytes([lead, trail]);
    let scalar = match pair {
        0xa3a0 => 0xe5e5,
        0xa6d9..=0xa6df => 0xe78d + (pair - 0xa6d9),
        0xa6ec..=0xa6ed => 0xe794 + (pair - 0xa6ec),
        0xa6f3 => 0xe796,
        0xa8bc => 0xe7c7,
        0xfe59 => 0xe81e,
        0xfe61 => 0xe826,
        0xfe66 => 0xe82b,
        0xfe67 => 0xe82c,
        0xfe6d => 0xe832,
        0xfe7e => 0xe843,
        0xfe90 => 0xe854,
        0xfea0 => 0xe864,
        _ => return Unit::Shared(2),
    };
    Unit::Mapped(2, char::from_u32(scalar.into()).unwrap())
}

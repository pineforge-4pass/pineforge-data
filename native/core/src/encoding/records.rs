//! Physical lines for the recovering bar reader. A decoding error affects
//! every replacement character in that decode call, including a carried line.
use super::{Error, Event, MAX_UNITS};

#[derive(Default)]
pub(super) struct Records {
    carry: String,
    chars: usize,
    completed: u64,
    cr: bool,
    skipping: bool,
    pub(super) broken: bool,
}

impl Records {
    fn line<E>(
        &mut self,
        last: &str,
        take: &mut impl FnMut(u64, Event<'_>) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        self.completed += 1;
        if std::mem::take(&mut self.skipping) {
            return Ok(());
        }
        let text = if self.carry.is_empty() {
            last
        } else {
            self.carry.push_str(last);
            self.carry.as_str()
        };
        let event = if self.broken && text.contains('\u{fffd}') {
            Err("not_text")
        } else if text.len() > MAX_UNITS && text.encode_utf16().count() > MAX_UNITS {
            Err("line_too_long")
        } else {
            Ok(text.as_bytes())
        };
        let result = take(self.completed, event).map_err(Error::Sink);
        self.carry.clear();
        self.chars = 0;
        result
    }

    pub(super) fn piece<E>(
        &mut self,
        mut block: &str,
        mut take: impl FnMut(u64, Event<'_>) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        if block.is_empty() {
            return Ok(());
        }
        if std::mem::take(&mut self.cr) {
            self.line("", &mut take)?;
            block = block.strip_prefix('\n').unwrap_or(block);
        }
        while let Some(end) = block
            .as_bytes()
            .iter()
            .position(|b| matches!(b, b'\r' | b'\n'))
        {
            let (text, rest) = block.split_at(end);
            if rest == "\r" {
                self.cr = true;
                block = text;
                break;
            }
            self.line(text, &mut take)?;
            block = rest.strip_prefix("\r\n").unwrap_or(&rest[1..]);
        }
        // v26 caps an unfinished carry in Unicode code points. On a complete
        // line it checks decoding first, then length in UTF-16 units.
        if !self.skipping && !block.is_empty() {
            self.chars += block.chars().count();
            if self.chars > MAX_UNITS {
                self.skipping = true;
                self.carry.clear();
                self.chars = 0;
                take(self.completed + 1, Err("line_too_long")).map_err(Error::Sink)?;
            } else {
                self.carry.push_str(block);
            }
        }
        Ok(())
    }

    pub(super) fn finish<E>(
        &mut self,
        mut take: impl FnMut(u64, Event<'_>) -> Result<(), E>,
    ) -> Result<(), Error<E>> {
        if self.cr || !self.carry.is_empty() {
            self.line("", &mut take)?;
        }
        Ok(())
    }
}

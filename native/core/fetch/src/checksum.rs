use sha2::{Digest, Sha256};

/// Verify a single GNU SHA-256 record against the requested archive before decoding it.
pub fn verify(body: &[u8], receipt: &[u8], name: &str) -> Result<(), String> {
    if matches!(name, "" | "." | "..")
        || name.contains(['/', '\\'])
        || name.chars().any(char::is_control)
    {
        return Err("Invalid archive basename".into());
    }

    let text = std::str::from_utf8(receipt).map_err(|_| "Invalid UTF-8 in SHA-256 receipt")?;
    let line = text
        .strip_suffix("\r\n")
        .or_else(|| text.strip_suffix('\n'))
        .unwrap_or(text);
    let (hex, field) = line
        .split_once([' ', '\t'])
        .ok_or("Expected a SHA-256 digest followed by an archive name")?;
    if hex.len() != 64 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("Expected 64 hexadecimal digits in SHA-256 receipt".into());
    }

    let field = field.trim_start_matches([' ', '\t']);
    let recorded = field.strip_prefix('*').unwrap_or(field);
    if recorded != name {
        return Err(format!("Expected a single SHA-256 receipt for {name}"));
    }
    if !hex.eq_ignore_ascii_case(&format!("{:x}", Sha256::digest(body))) {
        return Err(format!("SHA-256 mismatch for {name}"));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::verify;
    use sha2::{Digest, Sha256};

    const ZIP: &[u8] = b"PK\x03\x04\xff\x00invented candles";
    const NAME: &str = "hourly candles.zip";

    fn digest() -> String {
        format!("{:x}", Sha256::digest(ZIP))
    }

    #[test]
    fn accepts_named_text_and_binary_receipts() {
        let hex = digest();
        for line in [
            format!("{hex}  {NAME}\n"),
            format!("{} *{NAME}\r\n", hex.to_ascii_uppercase()),
            format!("{hex}\t{NAME}"),
            format!("{hex} \t *{NAME}"),
        ] {
            verify(ZIP, line.as_bytes(), NAME).unwrap();
        }
    }

    #[test]
    fn rejects_wrong_digest_and_same_size_mutation() {
        let wrong = format!("{:x}  {NAME}", Sha256::digest(b"other archive"));
        assert!(verify(ZIP, wrong.as_bytes(), NAME).is_err());

        let receipt = format!("{}  {NAME}", digest());
        let mut changed = ZIP.to_vec();
        changed[4] ^= 1;
        assert!(verify(&changed, receipt.as_bytes(), NAME).is_err());
    }

    #[test]
    fn requires_the_exact_basename_even_for_matching_bytes() {
        let hex = digest();
        for other in ["other.zip", "Hourly candles.zip", "./hourly candles.zip"] {
            let receipt = format!("{hex} *{other}");
            assert!(verify(ZIP, receipt.as_bytes(), NAME).is_err());
        }
        for bad in ["", ".", "..", "dir/a.zip", "dir\\a.zip", "a\nb.zip", "a\0.zip"] {
            let receipt = format!("{hex}  {bad}");
            assert!(verify(ZIP, receipt.as_bytes(), bad).is_err());
        }
    }

    #[test]
    fn rejects_escaped_invalid_or_repeated_records() {
        let hex = digest();
        let line = format!("{hex}  {NAME}");
        for bad in [
            String::new(),
            hex.clone(),
            format!("\\{line}"),
            format!("{line}\n{line}\n"),
            format!("{line}\n\n"),
            format!("{line}\r"),
            format!("{line} "),
            format!("{hex}*{NAME}"),
            format!("{hex} **{NAME}"),
            format!("{hex}0  {NAME}"),
            format!("{}  {NAME}", &hex[1..]),
            format!("z{}  {NAME}", &hex[1..]),
        ] {
            assert!(verify(ZIP, bad.as_bytes(), NAME).is_err(), "{bad:?}");
        }
        let mut invalid = line.into_bytes();
        invalid[66] = 0xff;
        assert!(verify(ZIP, &invalid, NAME).is_err());
    }
}

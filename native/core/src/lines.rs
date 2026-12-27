pub(crate) const MAX_UNITS: usize = 65_536;
pub(crate) const PACKED: &[&[u8]] = &[
    b"PK\x03\x04",
    b"\x1f\x8b",
    b"\xd0\xcf\x11\xe0",
    b"7z\xbc\xaf",
    b"Rar!",
    b"\x28\xb5\x2f\xfd",
    b"\xfd7zX",
    b"PAR1",
];

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Error<E> {
    TooLong(u64),
    Packed(u64),
    Sink(E),
}

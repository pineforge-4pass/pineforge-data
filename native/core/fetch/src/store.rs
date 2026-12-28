//! A checkpoint commits exactly one durable prefix of the CSV. Unix locks
//! successive journals; Windows keeps an exclusive sibling handle so the
//! journal is closed whenever it is replaced.
use crate::Row;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, Write};
use std::path::{Path, PathBuf};
use tempfile::NamedTempFile;

pub type VolumeSummary = (i64, Vec<(i64, i64)>);

const HEADER: &[u8] = b"timestamp,open,high,low,close,volume\n";
const MAX_JOURNAL: u64 = 64 * 1024 * 1024;
const MISMATCH: &str = "io: CSV prefix does not match the checkpoint";
pub(crate) const CHANGED_PART: &str = "io: partial CSV prefix does not match the checkpoint";
pub(crate) const NO_JOURNAL: &str = "io: partial CSV has no checkpoint";
pub(crate) const CHANGED_MEANWHILE: &str = "io: original CSV changed before append";
#[cfg(feature = "python")]
pub(crate) const CHANGED_ORIGINAL: &str = "io: original changed since append checkpoint";
#[cfg(feature = "python")]
pub(crate) const LOST_ORIGINAL: &str = "io: original missing since append checkpoint";

pub struct Store {
    output: PathBuf,
    part: PathBuf,
    journal: PathBuf,
    #[cfg(not(windows))]
    lock: File,
    csv: File,
    identity: String,
    overwrite: bool,
    checkpoint: Option<Value>,
    append_source: Option<(u64, String)>,
    len: u64,
    hash: Sha256,
    failed: bool,
    published: bool,
    #[cfg(windows)]
    _writer: File,
}

fn io_error(error: impl std::fmt::Display) -> String {
    format!("io: {error}")
}

fn regular(path: &Path) -> Result<bool, String> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() => Ok(true),
        Ok(_) => Err(format!("exists: {} is not a regular file", path.display())),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(io_error(e)),
    }
}

fn check_download(owner: &str, identity: &str, first_download: bool) -> Result<(), String> {
    if owner == identity {
        return Ok(());
    }
    // Overwrite is permission for this invocation, not part of the data.
    // Older journals include it in the serialized request.
    let normalize = |text: &str| -> Option<serde_json::Map<String, Value>> {
        let mut command: serde_json::Map<String, Value> = serde_json::from_str(text).ok()?;
        let request = command.get_mut("request")?.as_object_mut()?;
        request.remove("overwrite");
        if first_download {
            request.remove("append");
        }
        Some(command)
    };
    if let (Some(mut saved), Some(mut current)) = (normalize(owner), normalize(identity)) {
        if saved == current {
            return Ok(());
        }
        // Only name a changed listing when the command and instrument match.
        saved.remove("kind");
        current.remove("kind");
        if saved == current {
            return Err("lock: The market kind has changed or is missing. Name another file.".into());
        }
    }
    Err(format!("conflict: download started by {owner}"))
}

fn same_file(part: &Path, output: &Path) -> Result<bool, String> {
    // Exclusive publication can fall back to link/unlink on Unix. A crash
    // between the two leaves aliases; equal bytes alone cannot prove that.
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let a = fs::symlink_metadata(part).map_err(io_error)?;
        let b = fs::symlink_metadata(output).map_err(io_error)?;
        Ok((a.dev(), a.ino()) == (b.dev(), b.ino()))
    }
    #[cfg(not(unix))]
    {
        let _ = (part, output);
        Ok(false)
    }
}

// Platforms using a native move alone never construct the other two variants.
#[cfg_attr(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")), allow(dead_code))]
enum Install {
    Renamed,
    Linked,
    Unsupported,
}

// EPERM on a rename is not the same as EPERM on a hard link.
#[cfg(any(target_os = "linux", target_os = "android", target_vendor = "apple"))]
fn install_exclusive(from: &Path, to: &Path) -> io::Result<Install> {
    use rustix::fs::{linkat, renameat_with, AtFlags, RenameFlags, CWD};
    use rustix::io::Errno;

    match renameat_with(CWD, from, CWD, to, RenameFlags::NOREPLACE) {
        Ok(()) => return Ok(Install::Renamed),
        // Some filesystems reject exclusive moves with ENOTSUP. Its
        // numeric value can be the same as EOPNOTSUPP or distinct from it.
        Err(e) if [Errno::NOSYS, Errno::INVAL, Errno::NOTSUP, Errno::OPNOTSUPP].contains(&e) => {}
        Err(e) => return Err(e.into()),
    }
    match linkat(CWD, from, CWD, to, AtFlags::empty()) {
        Ok(()) => Ok(Install::Linked),
        Err(e) if [Errno::PERM, Errno::OPNOTSUPP, Errno::NOTSUP, Errno::MLINK].contains(&e) => {
            Ok(Install::Unsupported)
        }
        Err(e) => Err(e.into()),
    }
}

#[cfg(not(any(target_os = "linux", target_os = "android", target_vendor = "apple")))]
fn install_exclusive(from: &Path, to: &Path) -> io::Result<Install> {
    let mut part = tempfile::TempPath::try_from_path(from)?;
    part.disable_cleanup(true);
    part.persist_noclobber(to).map_err(|e| e.error)?;
    Ok(Install::Renamed)
}

fn publish(part: &Path, output: &Path, overwrite: bool) -> io::Result<()> {
    if !overwrite {
        // A link's old name must survive until the output directory is synced.
        if !matches!(install_exclusive(part, output)?, Install::Unsupported) {
            return Ok(());
        }
        // Only on filesystems lacking both primitives. The journal excludes
        // other downloaders, but an unrelated creator can race this last check.
        match fs::symlink_metadata(output) {
            Ok(_) => return Err(io::ErrorKind::AlreadyExists.into()),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
        }
    }
    fs::rename(part, output)
}

fn sync_dir(path: &Path) -> Result<(), String> {
    #[cfg(unix)]
    File::open(path.parent().unwrap())
        .and_then(|dir| dir.sync_all())
        .map_err(io_error)?;
    // std has no portable directory flush on Windows.
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}

#[cfg(windows)]
fn claim_writer(path: &Path) -> Result<File, String> {
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
    const FILE_FLAG_DELETE_ON_CLOSE: u32 = 0x0400_0000;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
    const FILE_SHARE_DELETE: u32 = 4;
    const DELETE: u32 = 0x0001_0000;
    let busy = |e: io::Error| {
        if e.kind() == io::ErrorKind::AlreadyExists || e.raw_os_error() == Some(32) {
            format!("lock: another download is writing this file ({})", path.display())
        } else {
            io_error(e)
        }
    };
    let flags = FILE_FLAG_DELETE_ON_CLOSE | FILE_FLAG_OPEN_REPARSE_POINT;
    if !regular(path)? {
        return OpenOptions::new().write(true).create_new(true).share_mode(0)
            .custom_flags(flags).open(path).map_err(busy);
    }
    // A power failure can leave our empty name. Deny data access while
    // checking it; never open a foreign file with delete-on-close to inspect it.
    let guard = OpenOptions::new().access_mode(0).share_mode(FILE_SHARE_DELETE)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT).open(path).map_err(busy)?;
    let meta = guard.metadata().map_err(io_error)?;
    if !meta.is_file() || meta.len() != 0 || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(format!("exists: {} is not an empty lock file", path.display()));
    }
    let writer = OpenOptions::new().access_mode(DELETE).share_mode(0)
        .custom_flags(flags).open(path).map_err(busy)?;
    drop(guard);
    Ok(writer)
}

// A Windows scanner may briefly deny replacement or removal. Only retry
// the same final file operation, never the writes that precede it.
fn file_step<T>(mut operation: impl FnMut() -> io::Result<T>) -> io::Result<T> {
    #[cfg(not(windows))]
    return operation();
    #[cfg(windows)]
    {
        use std::time::{Duration, Instant};
        let end = Instant::now() + Duration::from_secs(2);
        loop {
            match operation() {
                Err(e) if matches!(e.raw_os_error(), Some(5 | 32)) && Instant::now() < end => {
                    std::thread::sleep(Duration::from_millis(40).min(end.saturating_duration_since(Instant::now())));
                    #[cfg(feature = "python")]
                    if pyo3::Python::try_attach(|py| py.check_signals().is_err()) == Some(true) {
                        return Err(io::Error::new(io::ErrorKind::Interrupted, "download interrupted"));
                    }
                }
                other => return other,
            }
        }
    }
}

#[cfg(not(windows))]
fn lock(file: &File) -> Result<(), String> {
    match file.try_lock() {
        Ok(()) => Ok(()),
        Err(fs::TryLockError::WouldBlock) => {
            Err("lock: another download is writing this file".into())
        }
        Err(fs::TryLockError::Error(e)) => Err(io_error(e)),
    }
}

fn open_journal(path: &Path) -> Result<File, String> {
    let file = File::open(path).map_err(io_error)?;
    lock_named(&file, path)?;
    Ok(file)
}

fn lock_named(file: &File, path: &Path) -> Result<(), String> {
    #[cfg(not(windows))]
    lock(file)?;
    #[cfg(not(unix))]
    let _ = (file, path);
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let held = file.metadata().map_err(io_error)?;
        let named = fs::symlink_metadata(path).map_err(io_error)?;
        if (held.dev(), held.ino()) != (named.dev(), named.ino()) {
            return Err("lock: another download is updating this file".into());
        }
    }
    Ok(())
}

fn disposable_stage(file: &mut File, identity: &str) -> bool {
    let mut bytes = Vec::new();
    if file.take(MAX_JOURNAL + 1).read_to_end(&mut bytes).is_err()
        || bytes.len() as u64 > MAX_JOURNAL
    {
        return false;
    }
    // A kill can leave any prefix, including zero bytes. Never resume from it.
    const BEGIN: &[u8] = br#"{"fetch_v1":{"#;
    if BEGIN.starts_with(&bytes) {
        return true;
    }
    match serde_json::from_slice::<Value>(&bytes) {
        Ok(envelope) => envelope["fetch_v1"]["identity"].as_str()
            .is_some_and(|owner| check_download(owner, identity, false).is_ok()),
        Err(e) => e.is_eof() && bytes.starts_with(BEGIN),
    }
}

fn staging_file(path: &Path, identity: &str) -> Result<NamedTempFile, String> {
    let mut name = std::ffi::OsString::from(".");
    name.push(path.file_name().ok_or("io: missing journal name")?);
    name.push(".new");
    let stage = path.with_file_name(&name);
    let parent = path.parent().unwrap();
    let preferred = || -> Option<NamedTempFile> {
        if regular(&stage).ok()? {
            let mut held = open_journal(&stage).ok()?;
            if !disposable_stage(&mut held, identity) {
                return None;
            }
            file_step(|| fs::remove_file(&stage)).ok()?;
        }
        let mut temp = tempfile::Builder::new().prefix(&name).rand_bytes(0)
            .tempfile_in(parent).ok()?;
        // Two first starts can race before the journal exists. A losing
        // creator must not clean up a name now held by its successor.
        temp.disable_cleanup(true);
        lock_named(temp.as_file(), &stage).ok()?;
        temp.disable_cleanup(false);
        Some(temp)
    };
    match preferred() {
        Some(temp) => Ok(temp),
        None => NamedTempFile::new_in(parent).map_err(io_error),
    }
}

fn save_journal(path: &Path, record: &Value, create: bool) -> Result<Option<File>, String> {
    // Cover the cursor as well as the CSV. A damaged but still valid JSON
    // cursor must not skip a page on restart.
    let body = serde_json::to_vec(record).map_err(io_error)?;
    let bytes = serde_json::to_vec(&json!({
        "fetch_v1": record,
        "sha256": format!("{:x}", Sha256::digest(&body)),
    }))
    .map_err(io_error)?;
    if bytes.len() as u64 > MAX_JOURNAL {
        return Err("io: checkpoint exceeds 64 MiB".into());
    }
    let mut temp = staging_file(path, record["identity"].as_str().ok_or("io: missing command")?)?;
    temp.write_all(&bytes).map_err(io_error)?;
    temp.as_file().sync_all().map_err(io_error)?;
    let claim_error = |e: io::Error| {
        if e.kind() == io::ErrorKind::AlreadyExists {
            "lock: another download started writing this file".into()
        } else {
            io_error(e)
        }
    };
    #[cfg(windows)]
    {
        // Close the source too. This permits replacement on volumes that
        // cannot rename open files, without a gap in writer exclusion.
        let mut source = Some(temp.into_temp_path());
        file_step(|| {
            let temp = source.take().ok_or(io::ErrorKind::NotFound)?;
            let result = if create { temp.persist_noclobber(path) } else { temp.persist(path) };
            result.map_err(|e| {
                source = Some(e.path);
                e.error
            })
        }).map_err(claim_error)?;
        Ok(None)
    }
    #[cfg(not(windows))]
    install_journal(temp, path, create, claim_error).map(Some)
}

#[cfg(not(windows))]
fn install_journal(
    temp: NamedTempFile, path: &Path, create: bool,
    claim_error: impl Fn(io::Error) -> String + Copy,
) -> Result<File, String> {
    let mut temp = temp;
    lock(temp.as_file())?;
    let file = if create {
        match install_exclusive(temp.path(), path).map_err(claim_error)? {
            Install::Renamed => {
                temp.disable_cleanup(true);
                temp.into_file()
            }
            Install::Linked => temp.into_file(),
            Install::Unsupported => {
                // Claim only the journal, never the output. Keep its lock until
                // the already synced, locked replacement is in place.
                let claim = File::create_new(path).map_err(claim_error)?;
                lock(&claim)?;
                match temp.persist(path) {
                    Ok(file) => file,
                    Err(e) => {
                        // Only the empty reservation made by this invocation
                        // may be removed after the replacement fails.
                        #[cfg(unix)]
                        {
                            use std::os::unix::fs::MetadataExt;
                            let held = claim.metadata().map_err(io_error)?;
                            let named = fs::symlink_metadata(path).map_err(io_error)?;
                            if (held.dev(), held.ino()) == (named.dev(), named.ino()) {
                                let _ = fs::remove_file(path);
                            }
                        }
                        return Err(io_error(e.error));
                    }
                }
            }
        }
    } else {
        temp.persist(path).map_err(|e| io_error(e.error))?
    };
    sync_dir(path)?;
    Ok(file)
}

fn read_journal(file: &mut File) -> Result<Value, String> {
    let mut bytes = Vec::new();
    file.take(MAX_JOURNAL + 1)
        .read_to_end(&mut bytes)
        .map_err(io_error)?;
    if bytes.len() as u64 > MAX_JOURNAL {
        return Err("io: checkpoint exceeds 64 MiB".into());
    }
    let mut envelope: Value = serde_json::from_slice(&bytes)
        .map_err(|_| "io: damaged download checkpoint")?;
    let record = envelope
        .get_mut("fetch_v1")
        .ok_or("io: unrecognized checkpoint")?
        .take();
    let body = serde_json::to_vec(&record).map_err(io_error)?;
    let digest = format!("{:x}", Sha256::digest(&body));
    if !record.is_object() || envelope["sha256"].as_str() != Some(digest.as_str()) {
        return Err("io: damaged download checkpoint".into());
    }
    Ok(record)
}

fn verify(csv: &mut File, len: u64, expected: &str, mismatch: &str) -> Result<Sha256, String> {
    csv.rewind().map_err(io_error)?;
    let mut hash = Sha256::new();
    let mut buf = [0; 64 * 1024];
    let mut left = len;
    while left != 0 {
        let n = left.min(buf.len() as u64) as usize;
        csv.read_exact(&mut buf[..n]).map_err(io_error)?;
        hash.update(&buf[..n]);
        left -= n as u64;
    }
    if format!("{:x}", hash.clone().finalize()) != expected {
        return Err(mismatch.into());
    }
    Ok(hash)
}

// Keep the saved journal locked while the caller checks its listing. A
// refused resume must not repair a header or discard an uncommitted tail.
pub(crate) struct Pending<'a> {
    output: PathBuf,
    part: PathBuf,
    journal: PathBuf,
    identity: &'a str,
    overwrite: bool,
    saved: Option<(File, Value)>,
    #[cfg(windows)]
    writer: File,
}

#[cfg(feature = "python")]
pub(crate) struct Original {
    pub(crate) history: Option<crate::append::Source>,
    pub(crate) digest: String,
    _lock: File,
}

impl Pending<'_> {
    #[cfg(feature = "python")]
    pub(crate) fn source(&self, step: i64, anchor: i64) -> Result<Option<Original>, String> {
        let record = self.saved.as_ref().map(|(_, record)| record);
        if record.is_some_and(|r| r["publishing"] == true) && !regular(&self.part)? {
            return Ok(None); // start() verifies the installed file against the final digest.
        }
        if !regular(&self.output)? {
            if record.is_some_and(|r| r.get("append_source").is_some()) {
                return Err(LOST_ORIGINAL.into());
            }
            return Ok(None);
        }
        if record.is_none() && regular(&self.part)? {
            return Err(NO_JOURNAL.into());
        }
        // Exclude competing appends while checking the overlap, before a
        // journal exists. Windows already holds the sibling writer lock.
        let mut file = File::open(&self.output).map_err(io_error)?;
        lock_named(&file, &self.output)?;
        // A completed download with no trades has a header but no window
        // to verify. Retain its lock and digest until atomic publication.
        let len = file.metadata().map_err(io_error)?.len();
        let mut header = [0; HEADER.len()];
        let (history, digest) = if len == HEADER.len() as u64
            && { file.read_exact(&mut header).map_err(io_error)?; header == HEADER }
        {
            (None, format!("{:x}", Sha256::digest(header)))
        } else {
            file.rewind().map_err(io_error)?;
            let scanned = crate::append::scan(io::BufReader::new(&file), step, anchor);
            let source = match scanned {
                Err(e) if record.is_some() && e.starts_with("option: ") => {
                    return Err(CHANGED_ORIGINAL.into());
                }
                other => other?,
            };
            let digest = source.sha256.clone();
            (Some(source), digest)
        };
        if let Some(saved) = record {
            if saved["append_source"][1] != digest || saved["append_source"][0] != len {
                return Err(CHANGED_ORIGINAL.into());
            }
        }
        Ok(Some(Original { history, digest, _lock: file }))
    }

    #[cfg(feature = "python")]
    pub(crate) fn checkpoint(&self) -> Option<&Value> {
        self.saved.as_ref()?.1.get("checkpoint")
    }
}

impl Store {
    pub fn open(path: &Path, identity: &str, overwrite: bool) -> Result<Self, String> {
        Self::start(Self::prepare(path, identity, overwrite)?)
    }

    pub(crate) fn prepare<'a>(path: &Path, identity: &'a str, overwrite: bool) -> Result<Pending<'a>, String> {
        let output = std::path::absolute(path).map_err(io_error)?;
        let sidecar = |suffix: &str| {
            let mut name = output.as_os_str().to_owned();
            name.push(suffix);
            PathBuf::from(name)
        };
        let part = sidecar(".fetching");
        let journal = sidecar(".fetching.json");
        #[cfg(windows)]
        let writer = claim_writer(&sidecar(".fetching.lock"))?;
        let saved = if regular(&journal)? {
            let mut file = open_journal(&journal)?;
            let record = read_journal(&mut file)?;
            let first_download = record.get("append_source").is_none() && !regular(&output)?;
            check_download(record["identity"].as_str().ok_or("io: missing command")?, identity, first_download)?;
            Some((file, record))
        } else {
            None
        };
        Ok(Pending {
            output, part, journal, identity, overwrite, saved,
            #[cfg(windows)]
            writer,
        })
    }

    pub(crate) fn start(pending: Pending<'_>) -> Result<Self, String> {
        Self::begin(pending, None)
    }

    pub(crate) fn begin(pending: Pending<'_>, original: Option<&str>) -> Result<Self, String> {
        let Pending {
            output, part, journal, identity, overwrite, saved,
            #[cfg(windows)]
            writer,
        } = pending;
        let exists = || format!("exists: {} already exists", output.display());
        let (lock, mut record) = if let Some((file, record)) = saved {
            (Some(file), record)
        } else {
            if regular(&output)? && !overwrite && original.is_none() {
                return Err(exists());
            }
            if regular(&part)? {
                return Err(NO_JOURNAL.into());
            }
            // Claim the name before creating the CSV. A restart can safely
            // complete a missing or partially written header at this stage.
            let mut record = json!({"identity": identity, "len": 0});
            if let Some(digest) = original {
                record["append_source"] = json!([fs::metadata(&output).map_err(io_error)?.len(), digest]);
            }
            (save_journal(&journal, &record, true)?, record)
        };
        #[cfg(windows)]
        drop(lock);
        let len = record["len"].as_u64().ok_or("io: missing CSV length")?;
        let has_part = regular(&part)?;
        let has_output = regular(&output)?;
        let published = record["publishing"] == true && has_output
            && (!has_part || same_file(&part, &output)?);
        if !published && has_part && has_output && same_file(&part, &output)? {
            return Err("option: original CSV and partial file are the same file".into());
        }
        if has_output && !overwrite && !published && original.is_none() {
            return Err(exists());
        }
        if !published && original.is_some() && (!has_output || record["append_source"][1] != original.unwrap()) {
            return Err(CHANGED_MEANWHILE.into());
        }
        if !published && !has_part && len != 0 {
            return Err("io: missing CSV prefix".into());
        }
        let mut csv = if published {
            File::open(&output).map_err(io_error)?
        } else {
            OpenOptions::new()
                .read(true)
                .write(true)
                .create_new(!has_part && len == 0)
                .open(&part)
                .map_err(io_error)?
        };
        let hash = if len == 0 {
            let mut start = Vec::new();
            (&mut csv)
                .take(HEADER.len() as u64 + 1)
                .read_to_end(&mut start)
                .map_err(io_error)?;
            if !HEADER.starts_with(&start) {
                return Err("io: unrecognized partial CSV header".into());
            }
            csv.write_all(&HEADER[start.len()..]).map_err(io_error)?;
            Sha256::new_with_prefix(HEADER)
        } else {
            let digest = record["csv_sha256"].as_str().ok_or("io: missing CSV digest")?;
            if csv.metadata().map_err(io_error)?.len() < len {
                return Err(if published { "io: incomplete CSV prefix" } else { CHANGED_PART }.into());
            }
            let hash = verify(&mut csv, len, digest, if published { MISMATCH } else { CHANGED_PART })?;
            if csv.metadata().map_err(io_error)?.len() != len {
                if published {
                    return Err("io: published CSV length changed".into());
                }
                // Only uncommitted bytes beyond a verified prefix may go.
                csv.set_len(len).map_err(io_error)?;
                csv.sync_all().map_err(io_error)?;
            }
            hash
        };
        let append_source = record.get("append_source")
            .map(|v| serde_json::from_value(v.clone()).map_err(|_| "io: invalid append checkpoint"))
            .transpose()?;
        let mut store = Self {
            output,
            part,
            journal,
            #[cfg(not(windows))]
            lock: lock.ok_or("io: missing journal lock")?,
            #[cfg(windows)]
            _writer: writer,
            csv,
            identity: identity.to_owned(),
            overwrite,
            checkpoint: record.get_mut("checkpoint").map(Value::take),
            append_source,
            len: len.max(HEADER.len() as u64),
            hash,
            failed: false,
            published,
        };
        if len == 0 {
            store.csv.sync_all().map_err(io_error)?;
            sync_dir(&store.part)?;
            store.commit(None, false)?;
        }
        Ok(store)
    }

    pub fn checkpoint(&self) -> Option<&Value> {
        self.checkpoint.as_ref()
    }

    #[cfg(feature = "python")]
    pub(crate) fn published(&self) -> bool {
        self.published
    }

    /// Check a resumed prefix without collecting its openings in memory.
    /// Reading through the committed length leaves the writer at append.
    #[cfg(feature = "python")]
    pub(crate) fn visit_openings(&mut self, mut accept: impl FnMut(i64) -> bool) -> Result<(), String> {
        use std::io::{BufRead, BufReader};
        const INVALID: &str = "io: CSV prefix disagrees with checkpoint";
        self.csv.rewind().map_err(io_error)?;
        let mut input = BufReader::new((&mut self.csv).take(self.len));
        let mut header = [0; HEADER.len()];
        input.read_exact(&mut header).map_err(io_error)?;
        if header != HEADER {
            return Err(INVALID.into());
        }
        let mut line = String::new();
        loop {
            line.clear();
            // An opening and five validated tokens (at most 256 bytes each).
            if (&mut input).take(2048).read_line(&mut line).map_err(io_error)? == 0 {
                return Ok(());
            }
            let (time, fields) = line.split_once(',').ok_or(INVALID)?;
            if !fields.ends_with('\n') || fields.split(',').count() != 5
                || !time.parse().is_ok_and(&mut accept)
            {
                return Err(INVALID.into());
            }
        }
    }

    fn commit(&mut self, checkpoint: Option<&Value>, publishing: bool) -> Result<(), String> {
        let mut record = json!({
            "identity": self.identity,
            "len": self.len,
            "csv_sha256": format!("{:x}", self.hash.clone().finalize()),
            "publishing": publishing,
        });
        if let Some(value) = checkpoint {
            record["checkpoint"] = value.clone();
        }
        if let Some(source) = &self.append_source {
            record["append_source"] = json!(source);
        }
        let next = save_journal(&self.journal, &record, false)?;
        #[cfg(not(windows))]
        {
            self.lock = next.ok_or("io: missing journal lock")?;
        }
        #[cfg(windows)]
        drop(next);
        Ok(())
    }

    pub fn append(&mut self, rows: &[Row], checkpoint: &Value) -> Result<(), String> {
        if self.failed || self.published {
            return Err("io: cannot append to this download; reopen it".into());
        }
        // Even if a caller ignores a failed write, it must never be able
        // to publish that batch or advance the cursor past it.
        self.failed = true;
        let mut chunk = Vec::with_capacity(64 * 1024);
        for row in rows {
            let [o, h, l, c, v] = &row.fields;
            writeln!(chunk, "{},{o},{h},{l},{c},{v}", row.ms).map_err(io_error)?;
            if chunk.len() >= 64 * 1024 {
                self.write_chunk(&chunk)?;
                chunk.clear();
            }
        }
        self.write_chunk(&chunk)?;
        self.csv.sync_all().map_err(io_error)?;
        self.commit(Some(checkpoint), false)?;
        self.checkpoint = Some(checkpoint.clone());
        self.failed = false;
        Ok(())
    }

    fn write_chunk(&mut self, bytes: &[u8]) -> Result<(), String> {
        self.csv.write_all(bytes).map_err(io_error)?;
        self.hash.update(bytes);
        self.len += bytes.len() as u64;
        Ok(())
    }

    /// Copy only unchanged history. The first overlap commit makes this copy
    /// durable; an interruption before then restarts at the verified header.
    #[cfg(any(feature = "python", test))]
    pub(crate) fn stage_prefix(&mut self, source: &crate::append::Source) -> Result<(), String> {
        if self.failed || self.published || self.checkpoint.is_some()
            || !self.overwrite && self.append_source.as_ref().is_none_or(|(_, sha)| sha != &source.sha256)
            || self.len != HEADER.len() as u64
            || source.prefix_bytes < self.len
        {
            return Err("io: cannot stage the existing CSV here".into());
        }
        self.failed = true;
        if !regular(&self.output)? || same_file(&self.part, &self.output)? {
            return Err("io: existing CSV is missing or aliases the partial file".into());
        }
        let mut input = File::open(&self.output).map_err(io_error)?;
        let len = input.metadata().map_err(io_error)?.len();
        if source.prefix_bytes > len {
            return Err("io: existing CSV was shortened".into());
        }
        let mut buffer = [0; 64 * 1024];
        let mut hash = Sha256::new();
        let mut offset = 0;
        while offset < len {
            let n = (len - offset).min(buffer.len() as u64) as usize;
            input.read_exact(&mut buffer[..n]).map_err(io_error)?;
            hash.update(&buffer[..n]);
            if offset < source.prefix_bytes {
                let begin = self.len.saturating_sub(offset) as usize;
                let end = (source.prefix_bytes - offset).min(n as u64) as usize;
                self.write_chunk(&buffer[begin..end])?;
            }
            offset += n as u64;
        }
        if input.metadata().map_err(io_error)?.len() != len
            || format!("{:x}", hash.finalize()) != source.sha256
        {
            return Err("io: existing CSV changed while preparing the append".into());
        }
        self.append_source = Some((len, source.sha256.clone()));
        self.failed = false;
        Ok(())
    }

    /// Count the actual deduplicated file once, including any resumed prefix.
    /// A missing opening interrupts a run but is not a zero-volume candle.
    pub fn volume_summary(&mut self, step: i64, requested: i64) -> Result<VolumeSummary, String> {
        self.volume_since(step, requested, 0)
    }

    pub(crate) fn volume_since(&mut self, step: i64, requested: i64, since: i64) -> Result<VolumeSummary, String> {
        use std::io::{BufRead, BufReader};
        if self.failed || step <= 0 || requested <= 0 {
            return Err("io: cannot count incomplete rows".into());
        }
        self.csv.rewind().map_err(io_error)?;
        let mut input = BufReader::new((&mut self.csv).take(self.len));
        let mut line = String::new();
        input.read_line(&mut line).map_err(io_error)?;
        if line.as_bytes() != HEADER {
            return Err("io: incomplete CSV header".into());
        }
        let mut total = 0_i64;
        let mut runs = Vec::new();
        let mut first = 0;
        let mut length = 0;
        let mut next = None;
        loop {
            line.clear();
            let n = input.read_line(&mut line).map_err(io_error)?;
            let opening = if n == 0 {
                None
            } else {
                let (time, rest) = line.split_once(',').ok_or("io: incomplete CSV row")?;
                let (_, volume) = rest.rsplit_once(',').ok_or("io: missing volume")?;
                let ms = time.parse::<i64>().map_err(io_error)?;
                if ms < since {
                    continue;
                }
                // Tokens were validated before append. Ignore exponent digits:
                // 0e9 is zero, while 1e-400 is still a trade.
                crate::archive::zero(volume).then_some(ms)
            };
            if opening.is_none() || opening != next {
                if length >= 10 && runs.len() < 100 {
                    runs.push((first, length));
                }
                length = 0;
            }
            if n == 0 {
                break;
            }
            if let Some(ms) = opening {
                if length == 0 {
                    first = ms;
                }
                total += 1;
                length += 1;
            }
            next = opening.and_then(|ms| ms.checked_add(step));
        }
        if i128::from(total) * 200 >= i128::from(requested) {
            runs.clear();
        }
        Ok((total, runs))
    }

    pub fn finish(mut self) -> Result<String, String> {
        if self.failed {
            return Err("io: incomplete write; start the same command again".into());
        }
        let digest = format!("{:x}", self.hash.clone().finalize());
        let check = |path: &Path| -> Result<(), String> {
            let mut file = File::open(path).map_err(io_error)?;
            if file.metadata().map_err(io_error)?.len() != self.len {
                return Err("io: CSV length changed before publication".into());
            }
            verify(&mut file, self.len, &digest, MISMATCH)?;
            Ok(())
        };
        if self.published {
            check(&self.output)?;
        } else {
            self.csv.sync_all().map_err(io_error)?;
            check(&self.part)?;
            if let Some((len, expected)) = &self.append_source {
                if self.checkpoint.is_none() || !regular(&self.output)? || same_file(&self.part, &self.output)? {
                    return Err(CHANGED_MEANWHILE.into());
                }
                let mut input = File::open(&self.output).map_err(io_error)?;
                if input.metadata().map_err(io_error)?.len() != *len {
                    return Err(CHANGED_MEANWHILE.into());
                }
                verify(&mut input, *len, expected, CHANGED_MEANWHILE)?;
            }
            let checkpoint = self.checkpoint.take();
            self.commit(checkpoint.as_ref(), true)?;
            #[cfg(windows)]
            drop(self.csv);
            let replace = self.overwrite || self.append_source.is_some();
            file_step(|| publish(&self.part, &self.output, replace)).map_err(|e| {
                #[cfg(windows)]
                if e.kind() == io::ErrorKind::Interrupted {
                    return io_error(e);
                }
                #[cfg(windows)]
                if replace && matches!(e.raw_os_error(), Some(5 | 32)) && self.output.is_file() {
                    return format!(
                        "io: {} is open in another program or write-protected. Close that program or take the protection off, then start the same command again. No bar is lost",
                        self.output.display()
                    );
                }
                let code = if e.kind() == io::ErrorKind::AlreadyExists {
                    "exists"
                } else {
                    "io"
                };
                format!(
                    "{code}: All bars are in {}, but this disk refused to give it the name {} ({e})",
                    self.part.display(), self.output.display()
                )
            })?;
        }
        sync_dir(&self.output)?;
        if regular(&self.part)? {
            if !same_file(&self.part, &self.output)? {
                return Err("io: partial file changed during publication".into());
            }
            fs::remove_file(&self.part).map_err(io_error)?;
            sync_dir(&self.output)?;
        }
        file_step(|| fs::remove_file(&self.journal)).map_err(io_error)?;
        // The output is durable. A lost cleanup merely restores a journal
        // that the next invocation can verify and retire.
        let _ = sync_dir(&self.output);
        Ok(digest)
    }
}

#[cfg(test)]
mod tests {
    use super::Store;
    use crate::Row;
    use serde_json::json;
    use sha2::{Digest, Sha256};
    use std::fs::{self, OpenOptions};
    use std::io::{Seek, SeekFrom, Write};
    use tempfile::tempdir;

    fn row(ms: i64) -> Row {
        Row {
            ms,
            fields: ["7.00", "10", "6", "8.1", "3e-2"].map(String::from),
        }
    }

    #[test]
    fn renewal_discards_only_a_checked_sibling_of_this_download() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bars.csv");
        let stage = dir.path().join(".bars.csv.fetching.json.new");
        let note = dir.path().join("bars.csv.fetching.json");
        let mut writer = Store::open(&path, "X", false).unwrap();
        writer.append(&[row(0)], &json!(1)).unwrap();
        fs::copy(&note, &stage).unwrap();
        drop(writer);
        let mut writer = Store::open(&path, "X", false).unwrap();
        writer.append(&[row(60000)], &json!(2)).unwrap();
        assert!(!stage.exists());
        assert_eq!(writer.checkpoint(), Some(&json!(2)));
        writer.finish().unwrap();
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        assert_eq!(fs::read_to_string(path).unwrap().lines().count(), 3);
    }

    #[test]
    fn a_torn_stage_never_advances_the_committed_cursor() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bars.csv");
        let stage = dir.path().join(".bars.csv.fetching.json.new");
        let note = dir.path().join("bars.csv.fetching.json");
        let mut writer = Store::open(&path, "X", false).unwrap();
        writer.append(&[row(0)], &json!(1)).unwrap();
        let saved = fs::read(&note).unwrap();
        for (i, n) in [0, 1, 40, saved.len() - 1].into_iter().enumerate() {
            drop(writer);
            fs::write(&stage, &saved[..n]).unwrap();
            writer = Store::open(&path, "X", false).unwrap();
            assert_eq!(writer.checkpoint(), Some(&json!(i + 1)));
            writer.append(&[row((i as i64 + 1) * 60000)], &json!(i + 2)).unwrap();
            assert!(!stage.exists());
        }
        writer.finish().unwrap();
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        assert_eq!(fs::read_to_string(path).unwrap().lines().count(), 6);
    }

    #[test]
    fn a_complete_foreign_stage_survives_claim_and_renewal() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bars.csv");
        let stage = dir.path().join(".bars.csv.fetching.json.new");
        let other = dir.path().join("other.csv");
        let mut original = Store::open(&other, "other", false).unwrap();
        original.append(&[row(0)], &json!(7)).unwrap();
        drop(original);
        let foreign = fs::read(dir.path().join("other.csv.fetching.json")).unwrap();
        fs::write(&stage, &foreign).unwrap();
        let mut writer = Store::open(&path, "X", false).unwrap();
        writer.append(&[row(60000)], &json!(1)).unwrap();
        writer.finish().unwrap();
        assert_eq!(fs::read(stage).unwrap(), foreign);
        assert_eq!(fs::read_to_string(path).unwrap().lines().nth(1), Some("60000,7.00,10,6,8.1,3e-2"));
    }

    #[test]
    fn renewal_never_consumes_a_foreign_file() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bars.csv");
        let stage = dir.path().join(".bars.csv.fetching.json.new");
        let note = dir.path().join("bars.csv.fetching.json");
        let mut writer = Store::open(&path, "X", false).unwrap();
        fs::write(&stage, b"mine").unwrap();
        writer.append(&[row(0)], &json!(1)).unwrap();
        drop(writer);
        let writer = Store::open(&path, "X", false).unwrap();
        assert_eq!(writer.checkpoint(), Some(&json!(1)));
        writer.finish().unwrap();
        assert_eq!(fs::read(stage).unwrap(), b"mine");
        assert!(!note.exists());
        assert_eq!(fs::read_to_string(path).unwrap().lines().count(), 2);
    }

    #[test]
    fn stage_prefix_restarts_from_the_header_and_keeps_exact_bytes() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices.csv");
        let part = dir.path().join("prices.csv.fetching");
        let mut prefix = super::HEADER.to_vec();
        for i in 0..3500 {
            writeln!(prefix, "{},7.00,10,6,8.1,3e-2", i * 60_000).unwrap();
        }
        let mut old = prefix.clone();
        old.extend_from_slice(b"300000000,7.00,10,6,8.1,3e-2\n");
        fs::write(&path, &old).unwrap();
        let source = crate::append::scan(old.as_slice(), 60_000, 0).unwrap();
        assert_eq!(source.prefix_bytes, prefix.len() as u64);
        let mut store = Store::open(&path, "daily", true).unwrap();
        store.stage_prefix(&source).unwrap();
        assert_eq!(fs::read(&part).unwrap(), prefix);
        assert!(store.stage_prefix(&source).is_err());
        drop(store);
        assert_eq!(fs::read(&path).unwrap(), old);
        let mut resumed = Store::open(&path, "daily", true).unwrap();
        assert_eq!(fs::read(&part).unwrap(), super::HEADER);
        resumed.stage_prefix(&source).unwrap();
        resumed.append(&[row(300000000), row(300060000)], &json!({"bars":3502})).unwrap();
        drop(resumed);
        let resumed = Store::open(&path, "daily", true).unwrap();
        assert_eq!(fs::read(&path).unwrap(), old);
        let mut expected = old;
        expected.extend_from_slice(b"300060000,7.00,10,6,8.1,3e-2\n");
        assert_eq!(resumed.finish().unwrap(), format!("{:x}", Sha256::digest(&expected)));
        assert_eq!(fs::read(path).unwrap(), expected);
    }

    #[test]
    fn stage_prefix_rejects_changes_to_either_side_of_the_overlap() {
        for change in ["prefix", "tail", "growth"] {
            source_change(change);
        }
    }

    #[test]
    fn stage_prefix_rechecks_source_on_publication() {
        source_change("before_publish");
    }

    #[test]
    fn stage_prefix_rechecks_source_after_restart() {
        source_change("after_restart");
    }

    fn source_change(change: &str) {
            let dir = tempdir().unwrap();
            let path = dir.path().join("prices.csv");
            let mut old = super::HEADER.to_vec();
            old.extend_from_slice(b"0,7.00,10,6,8.1,3e-2\n120000000,7.00,10,6,8.1,3e-2\n");
            fs::write(&path, &old).unwrap();
            let source = crate::append::scan(old.as_slice(), 60_000, 0).unwrap();
            let mut store = Store::open(&path, "daily", true).unwrap();
            if matches!(change, "before_publish" | "after_restart") {
                store.stage_prefix(&source).unwrap();
                store.append(&[row(120000000)], &json!({"bars":2})).unwrap();
                if change == "after_restart" {
                    drop(store);
                    store = Store::open(&path, "daily", true).unwrap();
                }
            }
            let mut changed = old.clone();
            match change {
                "prefix" => changed[super::HEADER.len() + 2] = b'8',
                "growth" => changed.extend_from_slice(b"120060000,8,10,6,8,5\n"),
                _ => *changed.iter_mut().rev().nth(4).unwrap() = b'4',
            }
            fs::write(&path, &changed).unwrap();
            if !matches!(change, "before_publish" | "after_restart") {
                assert!(store.stage_prefix(&source).is_err(), "{change}");
            }
            assert!(store.finish().is_err(), "{change}");
            assert_eq!(fs::read(&path).unwrap(), changed);
    }

    #[test]
    fn empty_volume_threshold_and_page_restart_are_exact() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("resumed");
        let rows: Vec<_> = (0..2001).map(|i| {
            let mut bar = row(i * 60000);
            bar.fields[4] = match i {
                1991..=2000 => ["0", "-0", "0.00", "0e9", "+0.00E-03"][i as usize % 5],
                _ => "1e-400",
            }.into();
            bar
        }).collect();
        let mut store = Store::open(&path, "XY", false).unwrap();
        store.append(&rows[..1997], &json!(1997)).unwrap();
        drop(store);
        let mut resumed = Store::open(&path, "XY", false).unwrap();
        resumed.append(&rows[1997..], &json!(2001)).unwrap();
        drop(resumed);
        let mut terminal = Store::open(&path, "XY", false).unwrap();
        let summary = terminal.volume_summary(60000, 2001).unwrap();
        assert_eq!(summary, (10, vec![(1991 * 60000, 10)]));
        let mut whole = Store::open(&dir.path().join("whole"), "XY", false).unwrap();
        whole.append(&rows, &json!(2001)).unwrap();
        assert_eq!(whole.volume_summary(60000, 2001).unwrap(), summary);
        assert_eq!(whole.finish().unwrap(), terminal.finish().unwrap());
        let mut edge = Store::open(&dir.path().join("edge"), "XY", false).unwrap();
        edge.append(&rows[1..], &json!(2000)).unwrap();
        assert_eq!(edge.volume_summary(60000, 2000).unwrap(), (10, vec![]));
    }

    #[test]
    fn empty_volume_holes_break_runs_and_the_limit_only_caps_the_list() {
        let dir = tempdir().unwrap();
        let mut store = Store::open(&dir.path().join("bars"), "XY", false).unwrap();
        let mut rows = Vec::new();
        for i in 0..102 {
            for j in 0..11 {
                if i == 0 && j == 5 {
                    continue;
                }
                let mut bar = row((i * 12 + j) * 60000);
                bar.fields[4] = "0.000".into();
                rows.push(bar);
            }
        }
        store.append(&rows, &json!(rows.len())).unwrap();
        let (count, runs) = store.volume_summary(60000, 250000).unwrap();
        assert_eq!(count, 101 * 11 + 10);
        assert_eq!(runs, (1..=100).map(|i| (i * 12 * 60000, 11)).collect::<Vec<_>>());
    }

    #[test]
    fn torn_tail_resumes_at_the_checkpoint_and_matches_one_pass() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bars.csv");
        let next = json!({"next_ms": 60000, "bars": 1});
        let end = json!({"next_ms": 120000, "bars": 2});
        let mut first = Store::open(&path, "XY", false).unwrap();
        assert_eq!(first.checkpoint(), None);
        first.append(&[row(0)], &next).unwrap();
        drop(first);

        assert!(!path.exists());
        let part = dir.path().join("bars.csv.fetching");
        let state = dir.path().join("bars.csv.fetching.json");
        assert!(state.is_file());
        OpenOptions::new()
            .append(true)
            .open(&part)
            .unwrap()
            .write_all(b"60000,7.")
            .unwrap();
        let mut resumed = Store::open(&path, "XY", false).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&next));
        resumed.append(&[row(60000)], &end).unwrap();
        let hash = resumed.finish().unwrap();
        assert!(!part.exists());
        assert!(!state.exists());

        let other = dir.path().join("whole.csv");
        let mut whole = Store::open(&other, "XY", false).unwrap();
        whole.append(&[row(0), row(60000)], &end).unwrap();
        assert_eq!(whole.finish().unwrap(), hash);
        let bytes = fs::read(&path).unwrap();
        assert_eq!(fs::read(other).unwrap(), bytes);
        assert_eq!(
            bytes,
            b"timestamp,open,high,low,close,volume\n0,7.00,10,6,8.1,3e-2\n60000,7.00,10,6,8.1,3e-2\n"
        );
        assert_eq!(hash, format!("{:x}", Sha256::digest(&bytes)));
    }

    #[test]
    fn damaged_prefix_is_not_a_discardable_tail() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices");
        let mut first = Store::open(&path, "XY", false).unwrap();
        first.append(&[row(0)], &json!(1)).unwrap();
        drop(first);
        let part = dir.path().join("prices.fetching");
        let mut file = OpenOptions::new().write(true).open(&part).unwrap();
        file.seek(SeekFrom::End(-2)).unwrap();
        file.write_all(b"9").unwrap();
        drop(file);
        let damaged = fs::read(&part).unwrap();
        assert!(Store::open(&path, "XY", true).is_err());
        assert_eq!(fs::read(&part).unwrap(), damaged);
        fs::write(&part, &damaged[..damaged.len() - 1]).unwrap();
        assert!(Store::open(&path, "XY", false).is_err());
        assert!(!path.exists());
    }

    #[test]
    fn a_live_writer_and_a_different_command_are_both_refused() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices");
        let mut writer = Store::open(&path, "XY 1m", false).unwrap();
        assert!(Store::open(&path, "XY 1m", true).is_err());
        let gap = json!({"next_ms": 60000, "bars": 0});
        writer.append(&[], &gap).unwrap();
        drop(writer);
        let error = Store::open(&path, "XY 1h", true).err().unwrap();
        assert!(error.contains("XY 1m"), "{error}");
        let resumed = Store::open(&path, "XY 1m", false).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&gap));
    }

    #[test]
    #[cfg(windows)]
    fn an_abandoned_empty_lock_resumes_the_exact_prefix() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("power.csv");
        let lock = dir.path().join("power.csv.fetching.lock");
        let mut writer = Store::open(&path, "XY", false).unwrap();
        writer.append(&[row(0)], &json!(1)).unwrap();
        drop(writer);
        fs::write(&lock, []).unwrap();
        let mut resumed = Store::open(&path, "XY", false).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&json!(1)));
        resumed.append(&[row(60000)], &json!(2)).unwrap();
        resumed.finish().unwrap();
        assert!(!lock.exists());
        let other = dir.path().join("whole.csv");
        let mut whole = Store::open(&other, "XY", false).unwrap();
        whole.append(&[row(0), row(60000)], &json!(2)).unwrap();
        whole.finish().unwrap();
        assert_eq!(fs::read(path).unwrap(), fs::read(other).unwrap());
    }

    #[test]
    #[cfg(windows)]
    fn a_held_empty_lock_still_excludes_a_second_writer() {
        use std::os::windows::fs::OpenOptionsExt;
        let dir = tempdir().unwrap();
        let path = dir.path().join("busy.csv");
        let lock = dir.path().join("busy.csv.fetching.lock");
        let held = OpenOptions::new().write(true).create_new(true)
            .share_mode(0).open(&lock).unwrap();
        let why = Store::open(&path, "XY", true).err().unwrap();
        assert!(why.starts_with("lock: another download"), "{why}");
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        drop(held);
        assert_eq!(fs::read(lock).unwrap(), b"");
    }

    #[test]
    #[cfg(windows)]
    fn a_foreign_lock_is_named_and_left_untouched() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("other.csv");
        let lock = dir.path().join("other.csv.fetching.lock");
        fs::write(&lock, b"mine").unwrap();
        let refused = || {
            let why = Store::open(&path, "XY", true).err().unwrap();
            assert!(why.starts_with("exists:") && why.contains("other.csv.fetching.lock"), "{why}");
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        };
        refused();
        assert_eq!(fs::read(&lock).unwrap(), b"mine");
        fs::remove_file(&lock).unwrap();
        fs::create_dir(&lock).unwrap();
        refused();
        assert!(lock.is_dir());
    }

    #[cfg(windows)]
    fn deny_delete(path: &std::path::Path) -> std::fs::File {
        use std::os::windows::fs::OpenOptionsExt;
        OpenOptions::new().read(true).share_mode(3).open(path).unwrap()
    }

    #[test]
    #[cfg(windows)]
    fn a_short_scanner_hold_allows_checkpoint_and_publication() {
        use std::time::Duration;
        let dir = tempdir().unwrap();
        let path = dir.path().join("scan.csv");
        let journal = dir.path().join("scan.csv.fetching.json");
        let mut writer = Store::open(&path, "XY", false).unwrap();
        let release_later = |file| std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(300));
            drop(file);
        });
        let scanner = release_later(deny_delete(&journal));
        writer.append(&[row(0)], &json!(1)).unwrap();
        scanner.join().unwrap();
        drop(writer);
        let resumed = Store::open(&path, "XY", false).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&json!(1)));
        let part = dir.path().join("scan.csv.fetching");
        let expected = fs::read(&part).unwrap();
        let scanner = release_later(deny_delete(&part));
        resumed.finish().unwrap();
        scanner.join().unwrap();
        assert_eq!(fs::read(&path).unwrap(), expected);
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[test]
    #[cfg(windows)]
    fn a_long_scanner_hold_is_bounded_and_keeps_the_previous_checkpoint() {
        use std::time::{Duration, Instant};
        let dir = tempdir().unwrap();
        let path = dir.path().join("slow.csv");
        let journal = dir.path().join("slow.csv.fetching.json");
        let mut writer = Store::open(&path, "XY", false).unwrap();
        writer.append(&[row(0)], &json!(1)).unwrap();
        let scanner = deny_delete(&journal);
        let start = Instant::now();
        let why = writer.append(&[row(60000)], &json!(2)).unwrap_err();
        assert!(why.starts_with("io:"), "{why}");
        assert!((Duration::from_millis(1800)..Duration::from_secs(5)).contains(&start.elapsed()));
        drop(scanner);
        assert!(writer.finish().is_err());
        assert!(!path.exists());
        let mut resumed = Store::open(&path, "XY", false).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&json!(1)));
        resumed.append(&[row(60000)], &json!(2)).unwrap();
        resumed.finish().unwrap();
        assert_eq!(fs::read_to_string(&path).unwrap().lines().count(), 3);
    }

    #[test]
    #[cfg(windows)]
    fn close_an_open_destination_then_resume_without_downloading_again() {
        use std::os::windows::fs::OpenOptionsExt;
        let dir = tempdir().unwrap();
        let path = dir.path().join("book.csv");
        let part = dir.path().join("book.csv.fetching");
        fs::write(&path, b"old file").unwrap();
        // A spreadsheet permits readers, but denies replacement.
        let reader = OpenOptions::new().read(true).share_mode(1).open(&path).unwrap();
        let mut writer = Store::open(&path, "XY", true).unwrap();
        writer.append(&[row(0)], &json!(1)).unwrap();
        let expected = fs::read(&part).unwrap();
        let error = writer.finish().unwrap_err();
        assert!(error.contains("book.csv is open in another program"), "{error}");
        assert!(error.contains("then start the same command again. No bar is lost"), "{error}");
        assert_eq!(fs::read(&path).unwrap(), b"old file");
        assert_eq!(fs::read(&part).unwrap(), expected);
        drop(reader);
        let resumed = Store::open(&path, "XY", true).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&json!(1)));
        resumed.finish().unwrap();
        assert_eq!(fs::read(&path).unwrap(), expected);
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }

    #[test]
    fn overwrite_is_explicit_and_only_takes_effect_at_publication() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices");
        fs::write(&path, b"original").unwrap();
        assert!(Store::open(&path, "XY", false).is_err());
        assert!(!dir.path().join("prices.fetching").exists());
        let mut store = Store::open(&path, "XY", true).unwrap();
        store.append(&[row(0)], &json!(1)).unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"original");
        store.finish().unwrap();
        assert!(fs::read_to_string(&path).unwrap().ends_with("0,7.00,10,6,8.1,3e-2\n"));
    }

    #[test]
    fn a_file_created_during_download_wins_without_overwrite() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices");
        let mut store = Store::open(&path, "XY", false).unwrap();
        store.append(&[row(0)], &json!(1)).unwrap();
        fs::write(&path, b"another file").unwrap();
        let error = store.finish().unwrap_err();
        assert!(error.starts_with("exists:"), "{error}");
        assert!(error.contains("All bars") && error.contains("prices.fetching"), "{error}");
        assert_eq!(fs::read(path).unwrap(), b"another file");
    }

    #[test]
    fn a_market_kind_change_is_distinct_from_a_different_command() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("bars.csv");
        let command = |name: &str, kind: &str| {
            json!({"request":{"market":name}, "id":"XY", "kind":kind}).to_string()
        };
        let mut writer = Store::open(&path, &command("XY", "spot"), false).unwrap();
        writer.append(&[row(0)], &json!({"market":{"kind":"spot"}})).unwrap();
        drop(writer);
        let different = Store::open(&path, &command("ZY", "swap"), false).err().unwrap();
        assert!(different.starts_with("conflict:") && different.contains("XY"));
        let changed = Store::open(&path, &command("XY", "swap"), false).err().unwrap();
        assert!(changed.contains("market kind") && !changed.contains('{'), "{changed}");
    }

    #[test]
    fn resume_may_change_overwrite_but_not_the_download() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices");
        let command = |market: &str, overwrite: bool| {
            json!({"request": {"market": market, "overwrite": overwrite}, "step": 60000}).to_string()
        };
        let mut first = Store::open(&path, &command("XY", false), false).unwrap();
        first.append(&[row(0)], &json!(1)).unwrap();
        drop(first);
        fs::write(&path, b"original").unwrap();
        let wrong = Store::open(&path, &command("ZY", true), true).err().unwrap();
        assert!(wrong.starts_with("conflict:"), "{wrong}");
        let mut resumed = Store::open(&path, &command("XY", true), true).unwrap();
        assert_eq!(resumed.checkpoint(), Some(&json!(1)));
        assert_eq!(fs::read(&path).unwrap(), b"original");
        resumed.append(&[row(60000)], &json!(2)).unwrap();
        drop(resumed);
        let denied = Store::open(&path, &command("XY", false), false).err().unwrap();
        assert!(denied.starts_with("exists:"), "{denied}");
        let resumed = Store::open(&path, &command("XY", true), true).unwrap();
        resumed.finish().unwrap();
        assert_eq!(fs::read_to_string(path).unwrap().lines().count(), 3);
    }

    #[test]
    fn a_racing_creator_is_not_a_completed_publication_on_retry() {
        let dir = tempdir().unwrap();
        let path = dir.path().join("prices");
        let part = dir.path().join("prices.fetching");
        let mut store = Store::open(&path, "XY", false).unwrap();
        store.append(&[row(0)], &json!(1)).unwrap();
        let expected = fs::read(&part).unwrap();
        // Equal contents alone do not make these names aliases.
        fs::write(&path, &expected).unwrap();
        assert!(store.finish().unwrap_err().starts_with("exists:"));
        for bytes in [expected.as_slice(), b"unrelated"] {
            fs::write(&path, bytes).unwrap();
            let why = Store::open(&path, "XY", false).err().unwrap();
            assert!(why.starts_with("exists:"), "{why}");
            assert_eq!(fs::read(&path).unwrap(), bytes);
            assert_eq!(fs::read(&part).unwrap(), expected);
        }
        fs::remove_file(&path).unwrap();
        Store::open(&path, "XY", false).unwrap().finish().unwrap();
        assert_eq!(fs::read(&path).unwrap(), expected);
        assert!(!part.exists());
    }
}

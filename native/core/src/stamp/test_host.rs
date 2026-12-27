//! Named-zone tests use Python 3.9+ and the system time zone database.
use super::{ClockSource, Clocks, HostClock};
use crate::layout::trim;
use std::process::Command;
use std::sync::Arc;

pub(crate) fn clocks() -> Clocks {
    Clocks(Some(Arc::new(ZoneInfo)))
}

struct ZoneInfo;

impl ClockSource for ZoneInfo {
    fn resolve(&self, name: &str, file: bool) -> Option<HostClock> {
        let name = if file { trim(name) } else { name };
        // Reject unknown keys at resolution, before the infallible callback.
        offset(name, 0)?;
        let name = name.to_owned();
        Some(HostClock::new(0, move |ms| {
            offset(&name, ms).expect("resolved time zone disappeared")
        }))
    }
}

fn offset(name: &str, ms: i64) -> Option<i64> {
    const LOOKUP: &str = r#"
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    zone = ZoneInfo(sys.argv[1])
except (ZoneInfoNotFoundError, ValueError):
    print("unknown")
else:
    utc = datetime.fromtimestamp(0, timezone.utc) + timedelta(milliseconds=int(sys.argv[2]))
    print(utc.astimezone(zone).utcoffset() // timedelta(milliseconds=1))
"#;
    let output = Command::new("python3")
        .args(["-I", "-S", "-c", LOOKUP, name])
        .arg(ms.to_string())
        .output()
        .expect("run python3 for time zone lookup");
    assert!(
        output.status.success(),
        "zoneinfo lookup failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let answer = std::str::from_utf8(&output.stdout).unwrap().trim();
    match answer {
        "unknown" => None,
        _ => Some(answer.parse().expect("expected offset in milliseconds")),
    }
}

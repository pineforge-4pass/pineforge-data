/// Share one queue across all requests to a source, including retries.
/// All times use the same monotonic clock in milliseconds.
#[derive(Debug)]
pub struct Pace {
    spacing_ms: u64,
    next_ms: u64,
}

impl Pace {
    /// The adapter has already reduced the source's quota to its safe rate.
    pub fn new(per_minute: u32) -> Result<Self, String> {
        if per_minute == 0 {
            return Err("The request limit per minute must be positive.".into());
        }
        // Round up so even a full queue cannot exceed the rolling limit.
        Ok(Self {
            spacing_ms: 60_000_u64.div_ceil(u64::from(per_minute)),
            next_ms: 0,
        })
    }

    /// Consume one slot and return its absolute earliest dispatch time.
    /// Later deferrals cannot change a slot already handed to the caller.
    pub fn reserve(&mut self, now_ms: u64) -> Result<u64, String> {
        let slot = now_ms.max(self.next_ms);
        self.next_ms = slot
            .checked_add(self.spacing_ms)
            .ok_or("The next request time is out of range.")?;
        Ok(slot)
    }

    /// The actual dispatch may be late (for example, after a process pause).
    /// Space serial calls from the last observed response, never from an
    /// appointment we might have missed. The clock rounds down to milliseconds.
    pub fn completed(&mut self, now_ms: u64) -> Result<(), String> {
        self.defer(now_ms, self.spacing_ms + 1)
    }

    /// A server wait applies to the whole queue, even if another reply arrives.
    pub fn defer(&mut self, now_ms: u64, wait_ms: u64) -> Result<(), String> {
        let deadline = now_ms
            .checked_add(wait_ms)
            .ok_or("The requested wait ends outside the clock's range.")?;
        self.next_ms = self.next_ms.max(deadline);
        Ok(())
    }
}

/// `retries_used` excludes the original request. Apply the returned delay
/// with `defer` and reserve a fresh slot for the retry.
pub fn retry_ms(retries_used: u32, instructed_ms: Option<u64>) -> Result<u64, String> {
    if retries_used >= 3 {
        return Err("The request failed after three retries.".into());
    }
    let backoff_ms = 1_000_u64 << retries_used;
    let wait_ms = backoff_ms.max(instructed_ms.unwrap_or(0));
    if wait_ms > 300_000 {
        return Err(format!(
            "The source requested a wait of {wait_ms} ms. Resume after that wait."
        ));
    }
    Ok(wait_ms)
}

/// Back off automatic retries only. A server deadline or a delay that already
/// requires a manual restart applies to this answer alone.
#[cfg(any(feature = "python", test))]
pub(crate) fn cooldown(
    server: Option<u64>,
    default: Option<u64>,
    consecutive: u32,
) -> Option<u64> {
    if server.is_some() || default.is_some_and(|ms| ms > 300_000) {
        return server.max(default);
    }
    default.map(|ms| ms.saturating_mul(1_u64 << consecutive.min(3)))
}

#[cfg(test)]
mod tests {
    use super::{retry_ms, Pace};

    #[test]
    fn only_default_cooldowns_grow_on_repeated_throttles() {
        for (i, wait) in [10_000, 20_000, 40_000].into_iter().enumerate() {
            assert_eq!(super::cooldown(None, Some(10_000), i as u32), Some(wait));
            assert_eq!(super::cooldown(Some(91_000), Some(91_000), i as u32), Some(91_000));
        }
        assert_eq!(super::cooldown(None, Some(u64::MAX), 2), Some(u64::MAX));
    }

    #[test]
    fn a_stop_after_repeated_throttles_keeps_its_own_deadline() {
        // Three short throttles, then an answer requiring a manual restart.
        assert_eq!(super::cooldown(None, Some(600_000), 3), Some(600_000));
        assert_eq!(super::cooldown(Some(913_000), Some(600_000), 3), Some(913_000));
        assert_eq!(super::cooldown(None, Some(300_001), 1), Some(300_001));
        assert_eq!(super::cooldown(None, Some(10_000), 2), Some(40_000));
    }

    #[test]
    fn a_burst_gets_only_300_slots_in_any_minute() {
        let mut pace = Pace::new(300).unwrap();
        let slots: Vec<_> = (0..901).map(|_| pace.reserve(17).unwrap()).collect();
        assert_eq!(slots[0], 17);
        assert_eq!(slots[299], 59_817);
        assert_eq!(slots[300], 60_017);
        assert!(slots.windows(301).all(|w| w[300] - w[0] >= 60_000));
    }

    #[test]
    fn fractional_spacing_rounds_up_and_idle_time_does_not_bank_slots() {
        let mut pace = Pace::new(7).unwrap();
        assert_eq!(pace.reserve(0).unwrap(), 0);
        assert_eq!(pace.reserve(90_000).unwrap(), 90_000);
        assert_eq!(pace.reserve(90_000).unwrap(), 98_572);

        let mut fast = Pace::new(u32::MAX).unwrap();
        assert_eq!(fast.reserve(8).unwrap(), 8);
        assert_eq!(fast.reserve(8).unwrap(), 9);
    }

    #[test]
    fn retries_and_other_requests_share_the_same_slots() {
        let mut pace = Pace::new(6).unwrap();
        let mut sent = pace.reserve(0).unwrap();
        for (used, delay) in [(0, 1_000), (1, 2_000), (2, 4_000)] {
            let wait = retry_ms(used, None).unwrap();
            assert_eq!(wait, delay);
            pace.defer(sent, wait).unwrap();
            let retry = pace.reserve(sent).unwrap();
            assert_eq!(retry, sent + 10_000);
            sent = retry;
        }
        assert_eq!(pace.reserve(sent).unwrap(), 40_000);
        assert!(retry_ms(3, None).is_err());
        assert!(retry_ms(u32::MAX, Some(1)).is_err());
    }

    #[test]
    fn a_shorter_wait_cannot_release_the_queue_early() {
        let mut pace = Pace::new(300).unwrap();
        assert_eq!(pace.reserve(10).unwrap(), 10);
        pace.defer(30, retry_ms(0, Some(60_000)).unwrap()).unwrap();
        pace.defer(40, 5_000).unwrap();
        assert_eq!(pace.reserve(50).unwrap(), 60_030);
        assert_eq!(pace.reserve(60_030).unwrap(), 60_230);
    }

    #[test]
    fn a_late_dispatch_cannot_borrow_the_next_slot() {
        let mut pace = Pace::new(37).unwrap();
        assert_eq!(pace.reserve(0).unwrap(), 0);
        pace.completed(1_805).unwrap();
        assert!(pace.reserve(1_805).unwrap() >= 1_805 + 1_622);
        assert!(pace.completed(u64::MAX).is_err());
    }

    #[test]
    fn long_retry_after_interrupts_instead_of_being_capped() {
        assert_eq!(retry_ms(2, Some(300_000)).unwrap(), 300_000);
        assert!(retry_ms(0, Some(300_001)).is_err());
        assert!(retry_ms(0, Some(u64::MAX)).is_err());
    }

    #[test]
    fn invalid_quota_and_unrepresentable_deadlines_fail_without_wraparound() {
        assert!(Pace::new(0).is_err());
        let mut pace = Pace::new(300).unwrap();
        assert!(pace.defer(1, u64::MAX).is_err());
        assert_eq!(pace.reserve(u64::MAX - 200).unwrap(), u64::MAX - 200);
        assert!(pace.reserve(u64::MAX - 200).is_err());
        assert!(pace.reserve(u64::MAX).is_err());
    }
}

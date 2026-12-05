//! Slow-stream / backlog circuit breaker for `kmux-relay`.
//!
//! Protects against unbounded memory growth in upstream `zmx` (`client.write_buf`) and
//! `zmx attach` when a pane produces output faster than the SSH tunnel or client terminal
//! can drain it. Instead of letting gigabytes of stale frames pile up and freeze the pane,
//! `kmux-relay` transparently recycles ONLY the `zmx attach` client in-place on the same
//! `stream_id` (leaving the underlying `zmx` session and TUI/shell untouched), immediately
//! freeing the backlog and re-syncing the live screen state.

use std::env;
use std::time::{Duration, Instant};

#[cfg(target_os = "linux")]
use std::fs;

/// Default max RSS for a `zmx attach` child process before recycling it (64 MiB).
/// Healthy `zmx attach` uses ~1.5–4 MiB; exceeding 64 MiB indicates severe stdout backpressure.
pub const DEFAULT_ATTACH_MAX_RSS_BYTES: u64 = 64 * 1024 * 1024;

/// Default max RSS for a `zmx` session daemon before recycling our `zmx attach` client (192 MiB).
/// Healthy `zmx` daemons use ~3–25 MiB (even with 10 MiB scrollback); exceeding 192 MiB
/// indicates an unbounded `client.write_buf` buildup behind a slow-draining client.
pub const DEFAULT_DAEMON_MAX_RSS_BYTES: u64 = 192 * 1024 * 1024;

/// Default continuous credit-starvation duration (with zero `WINDOW_UPDATE` progress and unread
/// PTY data waiting) before recycling `zmx attach` (20s). Cross-platform fallback even without RSS.
pub const DEFAULT_STARVE_RECYCLE_SECS: u64 = 20;

/// Watchdog sweep interval (3s).
pub const DEFAULT_SWEEP_INTERVAL_MS: u64 = 3_000;

/// Minimum cooldown between consecutive recycles of the same stream (15s).
pub const DEFAULT_RECYCLE_COOLDOWN_SECS: u64 = 15;

/// Minimum stream age before the breaker may recycle it (5s), guaranteeing `zmx attach`
/// has finished creating/attaching to its daemon.
pub const DEFAULT_STREAM_MIN_AGE_SECS: u64 = 5;

/// Delay after a daemon-RSS-triggered recycle before checking whether daemon RSS actually dropped.
pub const DEFAULT_DAEMON_VERIFY_DELAY_SECS: u64 = 3;

/// Extra headroom added above an irreducible daemon RSS baseline (e.g., user configured huge
/// scrollback) so the breaker never loop-recycles a healthy large session.
pub const DEFAULT_DAEMON_HEADROOM_BYTES: u64 = 64 * 1024 * 1024;

/// How often to refresh the `session -> daemon_pid` map if no `metrics` RPC refreshed it.
pub const DAEMON_PID_CACHE_TTL: Duration = Duration::from_secs(20);

/// VT reset prefix emitted before a recycled `zmx attach` sends its fresh `Init` screen snapshot.
/// `0x18` (CAN) aborts any CSI/OSC/DCS/APC sequence truncated when stale frames were dropped,
/// `\x1b]8;;\x1b\\` closes any dangling OSC 8 hyperlink, and the remaining sequences match
/// `mux_proto.TTY_CLEANUP_SEQ` so the fresh `zmx` Init restores exact terminal modes cleanly.
pub const STREAM_RECYCLE_RESET_SEQ: &[u8] =
    b"\x18\x1b]8;;\x1b\\\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?1049l\x1b[<u\x1b[?25h\x1b[0m";

#[derive(Debug, Clone)]
pub struct BreakerConfig {
    pub attach_max_rss_bytes: u64,
    pub daemon_max_rss_bytes: u64,
    pub starve_recycle_dur: Duration,
    pub sweep_interval: Duration,
    pub recycle_cooldown: Duration,
    pub stream_min_age: Duration,
    pub daemon_verify_delay: Duration,
    pub daemon_headroom_bytes: u64,
}

impl Default for BreakerConfig {
    fn default() -> Self {
        Self {
            attach_max_rss_bytes: DEFAULT_ATTACH_MAX_RSS_BYTES,
            daemon_max_rss_bytes: DEFAULT_DAEMON_MAX_RSS_BYTES,
            starve_recycle_dur: Duration::from_secs(DEFAULT_STARVE_RECYCLE_SECS),
            sweep_interval: Duration::from_millis(DEFAULT_SWEEP_INTERVAL_MS),
            recycle_cooldown: Duration::from_secs(DEFAULT_RECYCLE_COOLDOWN_SECS),
            stream_min_age: Duration::from_secs(DEFAULT_STREAM_MIN_AGE_SECS),
            daemon_verify_delay: Duration::from_secs(DEFAULT_DAEMON_VERIFY_DELAY_SECS),
            daemon_headroom_bytes: DEFAULT_DAEMON_HEADROOM_BYTES,
        }
    }
}

fn env_u64(key: &str) -> Option<u64> {
    env::var(key).ok().and_then(|s| s.trim().parse::<u64>().ok())
}

impl BreakerConfig {
    pub fn from_env() -> Self {
        let mut cfg = Self::default();
        if let Some(mb) = env_u64("KMUX_RELAY_ATTACH_MAX_RSS_MB") {
            cfg.attach_max_rss_bytes = mb.saturating_mul(1024 * 1024);
        }
        if let Some(mb) = env_u64("KMUX_RELAY_DAEMON_MAX_RSS_MB") {
            cfg.daemon_max_rss_bytes = mb.saturating_mul(1024 * 1024);
        }
        if let Some(secs) = env_u64("KMUX_RELAY_STARVE_RECYCLE_SECS") {
            cfg.starve_recycle_dur = Duration::from_secs(secs);
        }
        if let Some(ms) = env_u64("KMUX_RELAY_BREAKER_INTERVAL_MS") {
            cfg.sweep_interval = Duration::from_millis(ms.max(50));
        }
        if let Some(secs) = env_u64("KMUX_RELAY_RECYCLE_COOLDOWN_SECS") {
            cfg.recycle_cooldown = Duration::from_secs(secs);
        }
        cfg
    }

    pub fn is_enabled(&self) -> bool {
        self.attach_max_rss_bytes > 0
            || self.daemon_max_rss_bytes > 0
            || !self.starve_recycle_dur.is_zero()
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RecycleReason {
    AttachRss {
        rss_bytes: u64,
        limit_bytes: u64,
    },
    DaemonRss {
        daemon_pid: u32,
        rss_bytes: u64,
        limit_bytes: u64,
    },
    CreditStarved {
        starved_secs: u64,
    },
}

impl RecycleReason {
    pub fn describe(&self) -> String {
        match *self {
            Self::AttachRss {
                rss_bytes,
                limit_bytes,
            } => format!(
                "attach_rss({}MiB>={}MiB)",
                rss_bytes / (1024 * 1024),
                limit_bytes / (1024 * 1024)
            ),
            Self::DaemonRss {
                daemon_pid,
                rss_bytes,
                limit_bytes,
            } => format!(
                "daemon_rss(pid={daemon_pid},{}MiB>={}MiB)",
                rss_bytes / (1024 * 1024),
                limit_bytes / (1024 * 1024)
            ),
            Self::CreditStarved { starved_secs } => format!("credit_starved({starved_secs}s)"),
        }
    }
}

#[derive(Debug, Clone)]
pub struct PendingDaemonVerify {
    pub daemon_pid: u32,
    pub pre_rss_bytes: u64,
    pub check_after: Instant,
}

#[derive(Debug, Clone)]
pub struct StreamBreakerState {
    pub recycle_count: u32,
    pub last_recycled_at: Option<Instant>,
    pub last_reason: Option<String>,
    pub effective_daemon_max_rss: u64,
    pub pending_daemon_verify: Option<PendingDaemonVerify>,
    pub starved_readable_since: Option<Instant>,
}

impl StreamBreakerState {
    pub fn new(cfg: &BreakerConfig) -> Self {
        Self {
            recycle_count: 0,
            last_recycled_at: None,
            last_reason: None,
            effective_daemon_max_rss: cfg.daemon_max_rss_bytes,
            pending_daemon_verify: None,
            starved_readable_since: None,
        }
    }

    /// Record a completed recycle and schedule daemon-RSS verification if triggered by `DaemonRss`.
    pub fn record_recycle(&mut self, cfg: &BreakerConfig, reason: &RecycleReason, now: Instant) {
        self.recycle_count = self.recycle_count.saturating_add(1);
        self.last_recycled_at = Some(now);
        self.last_reason = Some(reason.describe());
        self.starved_readable_since = None;
        if let RecycleReason::DaemonRss {
            daemon_pid,
            rss_bytes,
            ..
        } = *reason
        {
            self.pending_daemon_verify = Some(PendingDaemonVerify {
                daemon_pid,
                pre_rss_bytes: rss_bytes,
                check_after: now + cfg.daemon_verify_delay,
            });
        } else {
            self.pending_daemon_verify = None;
        }
    }
}

/// Snapshot of a stream's live health inputs for pure, deterministic circuit-breaker evaluation.
#[derive(Debug, Clone, Copy)]
pub struct StreamSample {
    pub now: Instant,
    pub attached_at: Instant,
    pub credit_starved: bool,
    pub last_credit_grant_at: Option<Instant>,
    pub pty_readable: bool,
    pub attach_rss_bytes: Option<u64>,
    pub daemon_pid: Option<u32>,
    pub daemon_rss_bytes: Option<u64>,
}

/// Pure circuit-breaker state transition & trigger evaluation for one stream.
pub fn evaluate_stream(
    cfg: &BreakerConfig,
    state: &mut StreamBreakerState,
    sample: StreamSample,
) -> Option<RecycleReason> {
    // 1. Verify whether a prior daemon-RSS recycle actually freed daemon memory.
    //    If daemon RSS did not drop by at least 25%, raise the per-stream baseline so we never
    //    loop-recycle a session with legitimately large scrollback.
    if let Some(verify) = state.pending_daemon_verify.as_ref() {
        if sample.now >= verify.check_after {
            let verify = state.pending_daemon_verify.take().unwrap();
            if sample.daemon_pid == Some(verify.daemon_pid) {
                if let Some(post_rss) = sample.daemon_rss_bytes {
                    if post_rss > verify.pre_rss_bytes.saturating_mul(3) / 4 {
                        let raised = post_rss.saturating_add(cfg.daemon_headroom_bytes);
                        state.effective_daemon_max_rss =
                            state.effective_daemon_max_rss.max(raised);
                    } else {
                        state.effective_daemon_max_rss = cfg.daemon_max_rss_bytes;
                    }
                }
            }
        }
    }

    // 2. Track continuous credit starvation with unread PTY bytes and zero WINDOW_UPDATE progress.
    if sample.credit_starved && sample.pty_readable {
        match state.starved_readable_since {
            None => state.starved_readable_since = Some(sample.now),
            Some(since) => {
                if let Some(grant_at) = sample.last_credit_grant_at {
                    if grant_at > since {
                        state.starved_readable_since = Some(sample.now);
                    }
                }
            }
        }
    } else {
        state.starved_readable_since = None;
    }

    // 3. Respect startup grace period and per-stream recycle cooldown.
    if sample.now.saturating_duration_since(sample.attached_at) < cfg.stream_min_age {
        return None;
    }
    if let Some(last) = state.last_recycled_at {
        if sample.now.saturating_duration_since(last) < cfg.recycle_cooldown {
            return None;
        }
    }

    // 4. Trigger A1: `zmx attach` child RSS bloat.
    if cfg.attach_max_rss_bytes > 0 {
        if let Some(rss) = sample.attach_rss_bytes {
            if rss >= cfg.attach_max_rss_bytes {
                return Some(RecycleReason::AttachRss {
                    rss_bytes: rss,
                    limit_bytes: cfg.attach_max_rss_bytes,
                });
            }
        }
    }

    // 5. Trigger A2: `zmx` session daemon RSS bloat (catches slow-drain floods even when
    //    WINDOW_UPDATE keeps flowing).
    if cfg.daemon_max_rss_bytes > 0 {
        if let (Some(daemon_pid), Some(drss)) = (sample.daemon_pid, sample.daemon_rss_bytes) {
            let limit = state.effective_daemon_max_rss.max(cfg.daemon_max_rss_bytes);
            if drss >= limit {
                return Some(RecycleReason::DaemonRss {
                    daemon_pid,
                    rss_bytes: drss,
                    limit_bytes: limit,
                });
            }
        }
    }

    // 6. Trigger B: sustained zero-progress credit starvation with unread PTY output waiting.
    if !cfg.starve_recycle_dur.is_zero() {
        if let Some(since) = state.starved_readable_since {
            let elapsed = sample.now.saturating_duration_since(since);
            if elapsed >= cfg.starve_recycle_dur {
                return Some(RecycleReason::CreditStarved {
                    starved_secs: elapsed.as_secs(),
                });
            }
        }
    }

    None
}

/// Read resident set size (RSS) in bytes for `pid` without spawning subprocesses.
#[cfg(target_os = "linux")]
pub fn read_process_rss_bytes(pid: u32) -> Option<u64> {
    if pid == 0 {
        return None;
    }
    let raw = fs::read_to_string(format!("/proc/{pid}/statm")).ok()?;
    let resident_pages: u64 = raw.split_whitespace().nth(1)?.parse().ok()?;
    let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    if page_size <= 0 {
        return None;
    }
    Some(resident_pages.saturating_mul(page_size as u64))
}

#[cfg(target_os = "macos")]
pub fn read_process_rss_bytes(pid: u32) -> Option<u64> {
    if pid == 0 {
        return None;
    }
    let mut info: libc::proc_taskinfo = unsafe { std::mem::zeroed() };
    let size = std::mem::size_of::<libc::proc_taskinfo>() as libc::c_int;
    let rc = unsafe {
        libc::proc_pidinfo(
            pid as libc::c_int,
            libc::PROC_PIDTASKINFO,
            0,
            (&mut info as *mut libc::proc_taskinfo).cast::<libc::c_void>(),
            size,
        )
    };
    if rc == size {
        Some(info.pti_resident_size)
    } else {
        None
    }
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
pub fn read_process_rss_bytes(_pid: u32) -> Option<u64> {
    None
}

/// Verify that `pid` is a live `zmx` daemon process (not a recycled PID of another command).
#[cfg(target_os = "linux")]
pub fn is_zmx_process(pid: u32) -> bool {
    if pid <= 1 {
        return false;
    }
    fs::read_to_string(format!("/proc/{pid}/comm"))
        .map(|s| s.trim() == "zmx")
        .unwrap_or(false)
}

#[cfg(target_os = "macos")]
pub fn is_zmx_process(pid: u32) -> bool {
    if pid <= 1 {
        return false;
    }
    let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
    let rc = unsafe {
        libc::proc_pidinfo(
            pid as libc::c_int,
            libc::PROC_PIDTBSDINFO,
            0,
            (&mut info as *mut libc::proc_bsdinfo).cast::<libc::c_void>(),
            size,
        )
    };
    if rc != size {
        return false;
    }
    let bytes: Vec<u8> = info
        .pbi_comm
        .iter()
        .take_while(|&&c| c != 0)
        .map(|&c| c as u8)
        .collect();
    bytes == b"zmx"
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
pub fn is_zmx_process(_pid: u32) -> bool {
    false
}

/// Given a `zmx` session's child shell PID (from `zmx list`), resolve its parent `zmx` daemon PID.
#[cfg(target_os = "linux")]
pub fn resolve_daemon_pid_from_shell(shell_pid: u32, relay_pid: u32) -> Option<u32> {
    if shell_pid <= 1 {
        return None;
    }
    let raw = fs::read_to_string(format!("/proc/{shell_pid}/stat")).ok()?;
    let rp = raw.rfind(')')?;
    let rest = raw.get(rp + 2..)?;
    let ppid: u32 = rest.split_whitespace().nth(1)?.parse().ok()?;
    if ppid > 1 && ppid != relay_pid && is_zmx_process(ppid) {
        Some(ppid)
    } else {
        None
    }
}

#[cfg(target_os = "macos")]
pub fn resolve_daemon_pid_from_shell(shell_pid: u32, relay_pid: u32) -> Option<u32> {
    if shell_pid <= 1 {
        return None;
    }
    let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
    let rc = unsafe {
        libc::proc_pidinfo(
            shell_pid as libc::c_int,
            libc::PROC_PIDTBSDINFO,
            0,
            (&mut info as *mut libc::proc_bsdinfo).cast::<libc::c_void>(),
            size,
        )
    };
    if rc != size {
        return None;
    }
    let ppid = info.pbi_ppid;
    if ppid > 1 && ppid != relay_pid && is_zmx_process(ppid) {
        Some(ppid)
    } else {
        None
    }
}

#[cfg(not(any(target_os = "linux", target_os = "macos")))]
pub fn resolve_daemon_pid_from_shell(_shell_pid: u32, _relay_pid: u32) -> Option<u32> {
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_cfg() -> BreakerConfig {
        BreakerConfig {
            attach_max_rss_bytes: 64 * 1024 * 1024,
            daemon_max_rss_bytes: 192 * 1024 * 1024,
            starve_recycle_dur: Duration::from_secs(20),
            sweep_interval: Duration::from_secs(3),
            recycle_cooldown: Duration::from_secs(15),
            stream_min_age: Duration::from_secs(5),
            daemon_verify_delay: Duration::from_secs(3),
            daemon_headroom_bytes: 64 * 1024 * 1024,
        }
    }

    #[test]
    fn read_own_process_rss_returns_positive_bytes() {
        let rss = read_process_rss_bytes(std::process::id());
        if cfg!(any(target_os = "linux", target_os = "macos")) {
            let bytes = rss.expect("expected RSS bytes for current process");
            assert!(bytes > 100 * 1024, "unexpectedly small RSS: {bytes}");
        }
    }

    #[test]
    fn evaluate_respects_startup_grace_and_cooldown() {
        let cfg = test_cfg();
        let mut st = StreamBreakerState::new(&cfg);
        let t0 = Instant::now();

        // Within startup grace period (< 5s): must NOT trigger even on huge RSS.
        let r = evaluate_stream(
            &cfg,
            &mut st,
            StreamSample {
                now: t0 + Duration::from_secs(2),
                attached_at: t0,
                credit_starved: true,
                last_credit_grant_at: None,
                pty_readable: true,
                attach_rss_bytes: Some(128 * 1024 * 1024),
                daemon_pid: None,
                daemon_rss_bytes: None,
            },
        );
        assert_eq!(r, None);

        // After startup grace (>= 5s): AttachRss fires.
        let t1 = t0 + Duration::from_secs(6);
        let r = evaluate_stream(
            &cfg,
            &mut st,
            StreamSample {
                now: t1,
                attached_at: t0,
                credit_starved: false,
                last_credit_grant_at: None,
                pty_readable: false,
                attach_rss_bytes: Some(80 * 1024 * 1024),
                daemon_pid: None,
                daemon_rss_bytes: None,
            },
        );
        assert_eq!(
            r,
            Some(RecycleReason::AttachRss {
                rss_bytes: 80 * 1024 * 1024,
                limit_bytes: 64 * 1024 * 1024,
            })
        );
        st.record_recycle(&cfg, &r.unwrap(), t1);

        // Within cooldown (< 15s): must NOT re-trigger.
        let r2 = evaluate_stream(
            &cfg,
            &mut st,
            StreamSample {
                now: t1 + Duration::from_secs(10),
                attached_at: t1,
                credit_starved: false,
                last_credit_grant_at: None,
                pty_readable: false,
                attach_rss_bytes: Some(90 * 1024 * 1024),
                daemon_pid: None,
                daemon_rss_bytes: None,
            },
        );
        assert_eq!(r2, None);
    }

    #[test]
    fn evaluate_credit_starvation_requires_zero_grant_progress() {
        let cfg = test_cfg();
        let mut st = StreamBreakerState::new(&cfg);
        let t0 = Instant::now();

        // Start starving at t0 + 5s.
        assert_eq!(
            evaluate_stream(
                &cfg,
                &mut st,
                StreamSample {
                    now: t0 + Duration::from_secs(5),
                    attached_at: t0,
                    credit_starved: true,
                    last_credit_grant_at: None,
                    pty_readable: true,
                    attach_rss_bytes: Some(2 * 1024 * 1024),
                    daemon_pid: None,
                    daemon_rss_bytes: None,
                },
            ),
            None
        );

        // If a WINDOW_UPDATE grant happened at t0 + 18s (normal steady stream), timer resets!
        assert_eq!(
            evaluate_stream(
                &cfg,
                &mut st,
                StreamSample {
                    now: t0 + Duration::from_secs(26),
                    attached_at: t0,
                    credit_starved: true,
                    last_credit_grant_at: Some(t0 + Duration::from_secs(18)),
                    pty_readable: true,
                    attach_rss_bytes: Some(2 * 1024 * 1024),
                    daemon_pid: None,
                    daemon_rss_bytes: None,
                },
            ),
            None
        );

        // With NO further grants for 20s (t0 + 46s), CreditStarved triggers!
        let r = evaluate_stream(
            &cfg,
            &mut st,
            StreamSample {
                now: t0 + Duration::from_secs(46),
                attached_at: t0,
                credit_starved: true,
                last_credit_grant_at: Some(t0 + Duration::from_secs(18)),
                pty_readable: true,
                attach_rss_bytes: Some(2 * 1024 * 1024),
                daemon_pid: None,
                daemon_rss_bytes: None,
            },
        );
        assert_eq!(r, Some(RecycleReason::CreditStarved { starved_secs: 20 }));
    }

    #[test]
    fn evaluate_daemon_rss_adapts_baseline_when_recycle_does_not_free_memory() {
        let cfg = test_cfg();
        let mut st = StreamBreakerState::new(&cfg);
        let t0 = Instant::now();

        // Daemon hits 220 MiB -> triggers DaemonRss.
        let t1 = t0 + Duration::from_secs(10);
        let r = evaluate_stream(
            &cfg,
            &mut st,
            StreamSample {
                now: t1,
                attached_at: t0,
                credit_starved: false,
                last_credit_grant_at: None,
                pty_readable: false,
                attach_rss_bytes: Some(2 * 1024 * 1024),
                daemon_pid: Some(4242),
                daemon_rss_bytes: Some(220 * 1024 * 1024),
            },
        );
        assert_eq!(
            r,
            Some(RecycleReason::DaemonRss {
                daemon_pid: 4242,
                rss_bytes: 220 * 1024 * 1024,
                limit_bytes: 192 * 1024 * 1024,
            })
        );
        st.record_recycle(&cfg, &r.unwrap(), t1);

        // 4s later, daemon RSS is still 215 MiB (< 25% drop) -> baseline adapts to 215 + 64 = 279 MiB.
        assert_eq!(
            evaluate_stream(
                &cfg,
                &mut st,
                StreamSample {
                    now: t1 + Duration::from_secs(4),
                    attached_at: t1,
                    credit_starved: false,
                    last_credit_grant_at: None,
                    pty_readable: false,
                    attach_rss_bytes: Some(2 * 1024 * 1024),
                    daemon_pid: Some(4242),
                    daemon_rss_bytes: Some(215 * 1024 * 1024),
                },
            ),
            None
        );
        assert_eq!(st.effective_daemon_max_rss, (215 + 64) * 1024 * 1024);

        // Even after cooldown expires, 220 MiB does NOT loop-recycle!
        assert_eq!(
            evaluate_stream(
                &cfg,
                &mut st,
                StreamSample {
                    now: t1 + Duration::from_secs(30),
                    attached_at: t1,
                    credit_starved: false,
                    last_credit_grant_at: None,
                    pty_readable: false,
                    attach_rss_bytes: Some(2 * 1024 * 1024),
                    daemon_pid: Some(4242),
                    daemon_rss_bytes: Some(220 * 1024 * 1024),
                },
            ),
            None
        );

        // If daemon later balloons further past 279 MiB (e.g. 300 MiB) AND recycling drops it to 10 MiB,
        // threshold resets back to default 192 MiB!
        let t2 = t1 + Duration::from_secs(35);
        let r2 = evaluate_stream(
            &cfg,
            &mut st,
            StreamSample {
                now: t2,
                attached_at: t1,
                credit_starved: false,
                last_credit_grant_at: None,
                pty_readable: false,
                attach_rss_bytes: Some(2 * 1024 * 1024),
                daemon_pid: Some(4242),
                daemon_rss_bytes: Some(300 * 1024 * 1024),
            },
        );
        assert!(matches!(r2, Some(RecycleReason::DaemonRss { .. })));
        st.record_recycle(&cfg, &r2.unwrap(), t2);

        assert_eq!(
            evaluate_stream(
                &cfg,
                &mut st,
                StreamSample {
                    now: t2 + Duration::from_secs(4),
                    attached_at: t2,
                    credit_starved: false,
                    last_credit_grant_at: None,
                    pty_readable: false,
                    attach_rss_bytes: Some(2 * 1024 * 1024),
                    daemon_pid: Some(4242),
                    daemon_rss_bytes: Some(10 * 1024 * 1024),
                },
            ),
            None
        );
        assert_eq!(st.effective_daemon_max_rss, 192 * 1024 * 1024);
    }
}

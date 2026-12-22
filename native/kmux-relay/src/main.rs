//! Stateless Rust single-tunnel multiplexer relay for `kitty-mux` (Path A).
//!
//! Runs over SSH stdin/stdout (`kmux-relay stdio`), multiplexing all Kitty pane streams
//! onto one SSH pipe while keeping `zmx` as the crash-isolated PTY owner per pane.

mod breaker;
mod pane_vars;
mod proto;
mod pty;
mod rpc;

use breaker::{
    evaluate_stream, is_zmx_process, read_process_rss_bytes, resolve_daemon_pid_from_shell,
    BreakerConfig, RecycleReason, StreamBreakerState, StreamSample, DAEMON_PID_CACHE_TTL,
    STREAM_RECYCLE_RESET_SEQ,
};
use pane_vars::{
    build_pane_vars_replay_seq, pane_vars_file_path, prune_transient_pane_vars_on_create,
};
use proto::{
    is_valid_session_name, is_valid_ws_id, read_frame_async, write_frame_async, AttachErr,
    AttachOk, AttachReq, FocusHint, Frame, Hello, HelloAck, PriorityWriter, RpcReq, RpcResp,
    INITIAL_STREAM_WINDOW, MAX_PTY_CHUNK, MAX_STREAM_WINDOW, MSG_ATTACH, MSG_ATTACH_ERR,
    MSG_ATTACH_OK, MSG_DETACH, MSG_FOCUS_HINT, MSG_HELLO, MSG_HELLO_ACK, MSG_PING, MSG_PONG,
    MSG_PTY_IN, MSG_PTY_OUT, MSG_RESIZE, MSG_RPC_REQ, MSG_RPC_RESP, MSG_SHUTDOWN,
    MSG_WINDOW_UPDATE, PROTO_VERSION,
};
use pty::{dup_slave_stdio, open_pty, pty_has_readable_data, pty_read, pty_write_all, set_pty_size};

use std::collections::{HashMap, HashSet, VecDeque};
use std::env;
use std::fs;
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::os::unix::io::{AsRawFd, OwnedFd};
use std::os::unix::net::UnixStream as StdUnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::io::unix::AsyncFd;
use tokio::io::{AsyncRead, AsyncWrite, AsyncWriteExt, BufReader, BufWriter};
use tokio::process::Command;
use tokio::sync::{mpsc, Notify, Semaphore};

const RELAY_VERSION: &str = env!("CARGO_PKG_VERSION");
const MAX_CONCURRENT_RPCS: usize = 16;
const EXIT_COALESCE_DELAY: Duration = Duration::from_millis(200);
const MASS_EXIT_WINDOW: Duration = Duration::from_millis(500);
const MASS_EXIT_THRESHOLD: usize = 3;

struct CreditState {
    credits: i64,
    io_stopped: bool,
    closed: bool,
    last_grant_at: Option<Instant>,
}

struct PaneStream {
    id: u32,
    session: String,
    req: AttachReq,
    size: Mutex<(u16, u16)>,
    master: Arc<AsyncFd<OwnedFd>>,
    child_pid: u32,
    attached_at: Instant,
    in_tx: mpsc::Sender<Vec<u8>>,
    credit_state: Mutex<CreditState>,
    credit_notify: Notify,
    detached: AtomicBool,
    recycling: AtomicBool,
    cancel_notify: Notify,
    read_done: Notify,
    read_finished: AtomicBool,
    child_exited: Notify,
    child_has_exited: AtomicBool,
    breaker: Mutex<StreamBreakerState>,
}

impl PaneStream {
    fn add_credits(&self, delta: u32) {
        if let Ok(mut g) = self.credit_state.lock() {
            if !g.closed {
                g.credits = (g.credits + delta as i64).min(MAX_STREAM_WINDOW);
                if delta > 0 {
                    g.last_grant_at = Some(Instant::now());
                }
                if !g.io_stopped {
                    self.credit_notify.notify_one();
                }
            }
        }
    }

    fn set_initial_credits(&self, credits: i64, last_grant_at: Option<Instant>) {
        if let Ok(mut g) = self.credit_state.lock() {
            g.credits = credits.min(MAX_STREAM_WINDOW);
            g.last_grant_at = last_grant_at;
            if !g.closed && !g.io_stopped && g.credits > 0 {
                self.credit_notify.notify_one();
            }
        }
    }

    fn credit_snapshot(&self) -> (i64, Option<Instant>) {
        if let Ok(g) = self.credit_state.lock() {
            (g.credits, g.last_grant_at)
        } else {
            (0, None)
        }
    }

    fn set_size(&self, cols: u16, rows: u16) {
        let c = if cols == 0 { 80 } else { cols };
        let r = if rows == 0 { 24 } else { rows };
        if let Ok(mut g) = self.size.lock() {
            *g = (c, r);
        }
    }

    fn current_size(&self) -> (u16, u16) {
        self.size.lock().map(|g| *g).unwrap_or((80, 24))
    }

    async fn wait_credit(&self, max_chunk: usize) -> Option<usize> {
        loop {
            let notified = self.credit_notify.notified();
            if let Ok(g) = self.credit_state.lock() {
                if g.closed || g.io_stopped {
                    return None;
                }
                if g.credits > 0 {
                    return Some((g.credits as usize).min(max_chunk));
                }
            }
            notified.await;
        }
    }

    fn consume_credit(&self, n: usize) {
        if let Ok(mut g) = self.credit_state.lock() {
            g.credits -= n as i64;
        }
    }

    /// Stop PTY reader/writer and kill only `zmx attach`, while keeping `credit_state` open
    /// so any `WINDOW_UPDATE` frames arriving during the brief in-place recycle are preserved.
    fn mark_recycling(&self) {
        self.detached.store(true, Ordering::SeqCst);
        if let Ok(mut g) = self.credit_state.lock() {
            g.io_stopped = true;
        }
        self.credit_notify.notify_waiters();
        self.cancel_notify.notify_waiters();
        if self.child_pid > 1 {
            unsafe {
                libc::kill(self.child_pid as libc::pid_t, libc::SIGTERM);
            }
        }
    }

    fn mark_detached(&self) {
        self.detached.store(true, Ordering::SeqCst);
        self.close_io();
        if self.child_pid > 1 {
            unsafe {
                // Terminate only the local `zmx attach` client; the zmx session daemon stays alive!
                libc::kill(self.child_pid as libc::pid_t, libc::SIGTERM);
            }
        }
    }

    fn close_io(&self) {
        if let Ok(mut g) = self.credit_state.lock() {
            g.io_stopped = true;
            g.closed = true;
        }
        self.credit_notify.notify_waiters();
        self.cancel_notify.notify_waiters();
    }
}

struct CtlLinkState {
    remote_abs: String,
    remote_dir: String,
    links: Vec<PathBuf>,
    sock_env: String,
}

struct DaemonPidCache {
    refreshed_at: Option<Instant>,
    by_session: HashMap<String, u32>,
}

pub(crate) struct Relay {
    pw: Arc<PriorityWriter>,
    pub(crate) home_dir: PathBuf,
    pub(crate) xdg_runtime: String,
    zmx_bin: Mutex<String>,
    ctl: Mutex<CtlLinkState>,
    streams: Mutex<HashMap<u32, Arc<PaneStream>>>,
    auto_alloc: Mutex<HashMap<String, String>>,
    rpc_sem: Arc<Semaphore>,
    breaker_cfg: BreakerConfig,
    daemon_pids: Mutex<DaemonPidCache>,
    recycles_total: AtomicU64,
    last_recycle: Mutex<Option<(String, String)>>,
    shutting_down: AtomicBool,
    recent_exits: Mutex<VecDeque<Instant>>,
    nologin_path: Mutex<PathBuf>,
    exit_coalesce_delay: Duration,
}

impl Relay {
    fn new() -> Arc<Self> {
        let home_dir = env::var("HOME")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/tmp"));
        Self::new_with_home_and_breaker(home_dir, BreakerConfig::from_env())
    }

    #[cfg(test)]
    pub(crate) fn new_with_home(home_dir: PathBuf) -> Arc<Self> {
        Self::new_with_home_and_breaker(home_dir, BreakerConfig::default())
    }

    pub(crate) fn new_with_home_and_breaker(
        home_dir: PathBuf,
        breaker_cfg: BreakerConfig,
    ) -> Arc<Self> {
        let mut xdg_runtime = env::var("XDG_RUNTIME_DIR").unwrap_or_default().trim().to_string();
        if xdg_runtime.is_empty() && cfg!(target_os = "linux") {
            xdg_runtime = format!("/run/user/{}", unsafe { libc::getuid() });
        }
        let zmx = find_zmx_bin(&home_dir);
        Arc::new(Self {
            pw: Arc::new(PriorityWriter::new()),
            home_dir,
            xdg_runtime,
            zmx_bin: Mutex::new(zmx),
            ctl: Mutex::new(CtlLinkState {
                remote_abs: String::new(),
                remote_dir: String::new(),
                links: Vec::new(),
                sock_env: String::new(),
            }),
            streams: Mutex::new(HashMap::new()),
            auto_alloc: Mutex::new(HashMap::new()),
            rpc_sem: Arc::new(Semaphore::new(MAX_CONCURRENT_RPCS)),
            breaker_cfg,
            daemon_pids: Mutex::new(DaemonPidCache {
                refreshed_at: None,
                by_session: HashMap::new(),
            }),
            recycles_total: AtomicU64::new(0),
            last_recycle: Mutex::new(None),
            shutting_down: AtomicBool::new(false),
            recent_exits: Mutex::new(VecDeque::new()),
            nologin_path: Mutex::new(if cfg!(target_os = "linux") {
                PathBuf::from("/run/nologin")
            } else {
                PathBuf::new()
            }),
            exit_coalesce_delay: EXIT_COALESCE_DELAY,
        })
    }

    fn record_exit_event(&self) -> usize {
        let now = Instant::now();
        let mut g = self.recent_exits.lock().unwrap_or_else(|e| e.into_inner());
        while g
            .front()
            .map(|t| now.saturating_duration_since(*t) > MASS_EXIT_WINDOW)
            .unwrap_or(false)
        {
            g.pop_front();
        }
        g.push_back(now);
        g.len()
    }

    fn count_recent_exits(&self) -> usize {
        let now = Instant::now();
        let mut g = self.recent_exits.lock().unwrap_or_else(|e| e.into_inner());
        while g
            .front()
            .map(|t| now.saturating_duration_since(*t) > MASS_EXIT_WINDOW)
            .unwrap_or(false)
        {
            g.pop_front();
        }
        g.len()
    }

    async fn is_host_shutting_down(&self) -> bool {
        if self.shutting_down.load(Ordering::SeqCst) {
            return true;
        }
        let nologin = self
            .nologin_path
            .lock()
            .map(|g| g.clone())
            .unwrap_or_default();
        if !nologin.as_os_str().is_empty() && nologin.exists() {
            return true;
        }
        if cfg!(target_os = "linux") {
            if Path::new("/run/systemd/shutdown/scheduled").exists() {
                return true;
            }
            let mut cmd = Command::new("systemctl");
            cmd.arg("is-system-running");
            if let Ok(Ok(out)) =
                tokio::time::timeout(Duration::from_millis(200), cmd.output()).await
            {
                let state = String::from_utf8_lossy(&out.stdout);
                if state.trim() == "stopping" {
                    return true;
                }
            }
        }
        false
    }

    pub(crate) fn update_daemon_pids_from_pairs(&self, pairs: &[(u32, String)]) {
        let my_pid = process::id();
        let mut resolved: HashMap<String, u32> = HashMap::with_capacity(pairs.len());
        for (shell_pid, sess) in pairs {
            if let Some(dpid) = resolve_daemon_pid_from_shell(*shell_pid, my_pid) {
                resolved.insert(sess.clone(), dpid);
            }
        }
        if let Ok(mut g) = self.daemon_pids.lock() {
            g.refreshed_at = Some(Instant::now());
            g.by_session = resolved;
        }
    }

    fn cached_daemon_pid(&self, session: &str) -> Option<u32> {
        let pid = self
            .daemon_pids
            .lock()
            .ok()
            .and_then(|g| g.by_session.get(session).copied())?;
        if is_zmx_process(pid) {
            Some(pid)
        } else {
            None
        }
    }

    pub(crate) fn snapshot_stats(&self) -> serde_json::Value {
        let active: Vec<Arc<PaneStream>> = self
            .streams
            .lock()
            .map(|g| g.values().cloned().collect())
            .unwrap_or_default();
        let mut stream_rows = Vec::with_capacity(active.len());
        for ps in active {
            let (credits, _) = ps.credit_snapshot();
            let attach_rss = read_process_rss_bytes(ps.child_pid);
            let daemon_pid = self.cached_daemon_pid(&ps.session);
            let daemon_rss = daemon_pid.and_then(read_process_rss_bytes);
            let (rcount, last_reason, eff_dmax) = ps
                .breaker
                .lock()
                .map(|b| (b.recycle_count, b.last_reason.clone(), b.effective_daemon_max_rss))
                .unwrap_or((0, None, self.breaker_cfg.daemon_max_rss_bytes));
            stream_rows.push(serde_json::json!({
                "stream_id": ps.id,
                "session": ps.session,
                "child_pid": ps.child_pid,
                "daemon_pid": daemon_pid,
                "credits": credits,
                "attach_rss_bytes": attach_rss,
                "daemon_rss_bytes": daemon_rss,
                "recycle_count": rcount,
                "last_recycle_reason": last_reason,
                "effective_daemon_max_rss_bytes": eff_dmax,
            }));
        }
        let last_rec = self.last_recycle.lock().ok().and_then(|g| g.clone());
        serde_json::json!({
            "version": RELAY_VERSION,
            "pid": process::id(),
            "recycles_total": self.recycles_total.load(Ordering::Relaxed),
            "last_recycle": last_rec.map(|(s, r)| serde_json::json!({"session": s, "reason": r})),
            "breaker": {
                "enabled": self.breaker_cfg.is_enabled(),
                "attach_max_rss_bytes": self.breaker_cfg.attach_max_rss_bytes,
                "daemon_max_rss_bytes": self.breaker_cfg.daemon_max_rss_bytes,
                "starve_recycle_secs": self.breaker_cfg.starve_recycle_dur.as_secs(),
                "recycle_cooldown_secs": self.breaker_cfg.recycle_cooldown.as_secs(),
            },
            "streams": stream_rows,
        })
    }

    pub(crate) fn get_zmx_bin(&self) -> String {
        let mut g = self.zmx_bin.lock().unwrap_or_else(|e| e.into_inner());
        if g.is_empty() {
            *g = find_zmx_bin(&self.home_dir);
        }
        g.clone()
    }

    pub(crate) fn apply_zmx_env(&self, cmd: &mut Command, extra: &[(&str, &str)]) {
        if !self.xdg_runtime.is_empty() && env::var_os("XDG_RUNTIME_DIR").is_none() {
            cmd.env("XDG_RUNTIME_DIR", &self.xdg_runtime);
        }
        cmd.env("ZMX_NO_DETACH_KEY", "1");
        cmd.env("KMUX_MANAGED", "1");
        let ctl_env = self
            .ctl
            .lock()
            .map(|c| c.sock_env.clone())
            .unwrap_or_default();
        if !ctl_env.is_empty() {
            cmd.env("KMUX_CTL_SOCK", &ctl_env);
        }
        for &(k, v) in extra {
            cmd.env(k, v);
        }
    }

    async fn setup_ctl_links(&self, remote_abs: &str, remote_dir: &str) -> String {
        if remote_abs.is_empty() {
            return String::new();
        }
        let abs_path = Path::new(remote_abs);
        let mut ready = false;
        for _ in 0..10 {
            if let Ok(meta) = fs::metadata(abs_path) {
                if meta.file_type().is_socket() {
                    ready = true;
                    break;
                }
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        if !ready {
            return String::new();
        }
        let _ = fs::set_permissions(abs_path, fs::Permissions::from_mode(0o600));

        let home_ctl_dir = self.home_dir.join(".local/state/kitty-mux/ctl");
        let _ = fs::create_dir_all(&home_ctl_dir);
        let _ = fs::set_permissions(&home_ctl_dir, fs::Permissions::from_mode(0o700));

        let mut links = Vec::new();
        let mut link_in_dir = |dir: &Path| -> String {
            let _ = fs::create_dir_all(dir);
            let dst = dir.join("kmux-ctl.sock");
            let tmp = dir.join(format!("kmux-ctl.sock.{}.tmp", process::id()));
            let _ = fs::remove_file(&tmp);
            if std::os::unix::fs::symlink(abs_path, &tmp).is_ok() {
                if fs::rename(&tmp, &dst).is_ok() {
                    links.push(dst.clone());
                    return dst.to_string_lossy().into_owned();
                }
                let _ = fs::remove_file(&tmp);
            }
            String::new()
        };

        if !remote_dir.is_empty() && Path::new(remote_dir) != home_ctl_dir {
            link_in_dir(Path::new(remote_dir));
        }
        let home_link = link_in_dir(&home_ctl_dir);
        let mut preferred = home_link;
        if !self.xdg_runtime.is_empty() {
            let run_p = Path::new(&self.xdg_runtime);
            if run_p.is_dir() {
                let rl = link_in_dir(run_p);
                if !rl.is_empty() {
                    preferred = rl;
                }
            }
        }

        if let Ok(mut g) = self.ctl.lock() {
            g.remote_abs = remote_abs.to_string();
            g.remote_dir = remote_dir.to_string();
            g.links = links;
            g.sock_env = preferred.clone();
        }
        preferred
    }

    pub(crate) fn relink_ctl_links_if_live(&self) -> bool {
        let (remote_abs, remote_dir) = match self.ctl.lock() {
            Ok(g) => (g.remote_abs.clone(), g.remote_dir.clone()),
            Err(_) => return false,
        };
        if remote_abs.is_empty() {
            return false;
        }
        let abs_path = Path::new(&remote_abs);
        let live = fs::metadata(abs_path)
            .map(|m| m.file_type().is_socket())
            .unwrap_or(false);
        if !live {
            return false;
        }
        let home_ctl_dir = self.home_dir.join(".local/state/kitty-mux/ctl");
        let _ = fs::create_dir_all(&home_ctl_dir);
        let _ = fs::set_permissions(&home_ctl_dir, fs::Permissions::from_mode(0o700));
        let mut links = Vec::new();
        let mut link_in_dir = |dir: &Path| {
            let _ = fs::create_dir_all(dir);
            let dst = dir.join("kmux-ctl.sock");
            let tmp = dir.join(format!("kmux-ctl.sock.{}.tmp", process::id()));
            let _ = fs::remove_file(&tmp);
            if std::os::unix::fs::symlink(abs_path, &tmp).is_ok() {
                if fs::rename(&tmp, &dst).is_ok() {
                    links.push(dst);
                } else {
                    let _ = fs::remove_file(&tmp);
                }
            }
        };
        if !remote_dir.is_empty() && Path::new(&remote_dir) != home_ctl_dir {
            link_in_dir(Path::new(&remote_dir));
        }
        link_in_dir(&home_ctl_dir);
        if !self.xdg_runtime.is_empty() {
            let run_p = Path::new(&self.xdg_runtime);
            if run_p.is_dir() {
                link_in_dir(run_p);
            }
        }
        if let Ok(mut g) = self.ctl.lock() {
            g.links = links;
        }
        true
    }

    fn cleanup_ctl_links(&self) {
        let (abs, links) = {
            let mut g = match self.ctl.lock() {
                Ok(g) => g,
                Err(_) => return,
            };
            let abs = std::mem::take(&mut g.remote_abs);
            let links = std::mem::take(&mut g.links);
            (abs, links)
        };
        if abs.is_empty() {
            return;
        }
        let abs_p = Path::new(&abs);
        for lnk in links {
            if let Ok(tgt) = fs::read_link(&lnk) {
                if tgt == abs_p {
                    let _ = fs::remove_file(&lnk);
                }
            }
        }
        let _ = fs::remove_file(abs_p);
    }

    async fn list_zmx_sessions(&self, zmx_bin: &str) -> (HashSet<String>, bool) {
        if zmx_bin.is_empty() {
            return (HashSet::new(), false);
        }
        let mut cmd = Command::new(zmx_bin);
        cmd.args(["list", "--short"]);
        self.apply_zmx_env(&mut cmd, &[]);
        let fut = cmd.output();
        match tokio::time::timeout(Duration::from_secs(3), fut).await {
            Ok(Ok(out)) if out.status.success() => {
                let mut set = HashSet::new();
                let txt = String::from_utf8_lossy(&out.stdout);
                for line in txt.lines() {
                    let s = line.trim();
                    if s.is_empty() || s.starts_with("no sessions found") {
                        continue;
                    }
                    if s.contains("name=") {
                        for tok in s.split_whitespace() {
                            if let Some(v) = tok.strip_prefix("name=") {
                                set.insert(v.to_string());
                                break;
                            }
                        }
                    } else {
                        set.insert(s.to_string());
                    }
                }
                (set, true)
            }
            _ => (HashSet::new(), false),
        }
    }

    fn zmx_session_socket_exists(&self, session: &str) -> bool {
        if session.is_empty() {
            return false;
        }
        if !self.xdg_runtime.is_empty() {
            let p = Path::new(&self.xdg_runtime).join("zmx").join(session);
            if fs::metadata(&p)
                .map(|m| m.file_type().is_socket())
                .unwrap_or(false)
            {
                return true;
            }
        }
        let tmp_p = PathBuf::from(format!("/tmp/zmx-{}", unsafe { libc::getuid() })).join(session);
        fs::metadata(&tmp_p)
            .map(|m| m.file_type().is_socket())
            .unwrap_or(false)
    }

    async fn is_zmx_session_alive(&self, zmx_bin: &str, session: &str, exit_code: i32) -> bool {
        if session.is_empty() {
            return false;
        }
        let (live, list_ok) = self.list_zmx_sessions(zmx_bin).await;
        if list_ok {
            return live.contains(session);
        }
        // Fail safe under extreme host load (when `zmx list` times out): keep the pane open
        // rather than emitting MSG_EXITED and closing the user's tab.
        exit_code != 0 || self.zmx_session_socket_exists(session)
    }

    fn allocate_auto_session(&self, auto_key: &str, live: &HashSet<String>) -> String {
        let mut alloc = self.auto_alloc.lock().unwrap_or_else(|e| e.into_inner());
        if !auto_key.is_empty() {
            if let Some(existing) = alloc.get(auto_key) {
                if !existing.is_empty() {
                    return existing.clone();
                }
            }
        }
        let mut used: HashSet<String> = live.clone();
        if let Ok(st) = self.streams.lock() {
            for ps in st.values() {
                used.insert(ps.session.clone());
            }
        }
        for v in alloc.values() {
            used.insert(v.clone());
        }
        let mut chosen = String::new();
        for n in 1..=999 {
            let cand = format!("s{n}");
            if !used.contains(&cand) {
                chosen = cand;
                break;
            }
        }
        if chosen.is_empty() {
            let ts = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_secs())
                .unwrap_or(0);
            chosen = format!("s_{}_{}", process::id(), ts);
        }
        if !auto_key.is_empty() {
            alloc.insert(auto_key.to_string(), chosen.clone());
        }
        chosen
    }

    fn send_attach_err(&self, stream_id: u32, code: &str, message: &str, retryable: bool) {
        if let Ok(f) = Frame::json(
            stream_id,
            MSG_ATTACH_ERR,
            &AttachErr {
                code: code.to_string(),
                message: message.to_string(),
                retryable,
            },
        ) {
            self.pw.enqueue_control(f);
        }
    }

    fn spawn_zmx_stream(
        &self,
        stream_id: u32,
        zmx_bin: &str,
        eff_sess: String,
        req: &AttachReq,
        exists: bool,
        cols: u16,
        rows: u16,
        initial_credits: i64,
        breaker_state: StreamBreakerState,
    ) -> Result<(Arc<PaneStream>, tokio::process::Child, mpsc::Receiver<Vec<u8>>), (&'static str, String)> {
        let eff_cols = if cols == 0 { 80 } else { cols };
        let eff_rows = if rows == 0 { 24 } else { rows };
        let pair = open_pty(eff_cols, eff_rows).map_err(|e| ("pty_error", e.to_string()))?;
        let (stdin_s, stdout_s, stderr_s) =
            dup_slave_stdio(&pair.slave).map_err(|e| ("pty_dup_error", e.to_string()))?;

        let labels = if req.ws_id.is_empty() {
            "managed_by=kmux".to_string()
        } else {
            format!("managed_by=kmux ws_id={}", req.ws_id)
        };

        let mut args: Vec<String> = vec![
            "attach".to_string(),
            "--labels".to_string(),
            labels.clone(),
            eff_sess.clone(),
        ];
        const POSIX_PATH_BOOTSTRAP: &str = concat!(
            r#"if [ -x /usr/libexec/path_helper ]; then eval "$(/usr/libexec/path_helper -s)" 2>/dev/null || true; fi; "#,
            r#"for _d in /usr/local/sbin /usr/local/bin /opt/homebrew/sbin /opt/homebrew/bin "$HOME/.cargo/bin" "$HOME/bin" "$HOME/.local/bin"; do "#,
            r#"[ -d "$_d" ] && case ":$PATH:" in *":$_d:"*) ;; *) PATH="$_d:$PATH" ;; esac; "#,
            r#"done; export PATH; "#,
            r#"_cmd=""; _rest="$1"; _need_path=0; "#,
            r#"while [ -n "$_rest" ]; do "#,
            r#"_tok="${_rest%% *}"; "#,
            r#"if [ "$_tok" = "$_rest" ]; then _rest=""; else _rest="${_rest#* }"; fi; "#,
            r#"case "$_tok" in "#,
            r#""") ;; "#,
            r#"*=*\'*|*=*\"*|*=*\\*) _need_path=1; _cmd=""; break ;; "#,
            r#"*=*) ;; "#,
            r#"exec|env) _cmd=""; break ;; "#,
            r#"*) _cmd="$_tok"; break ;; "#,
            r#"esac; done; "#,
            r#"if [ "$_need_path" -eq 1 ] || { [ -n "$_cmd" ] && ! command -v "$_cmd" >/dev/null 2>&1; }; then "#,
            r#"_sh="${SHELL:-/bin/sh}"; _shb="${_sh##*/}"; _lp=""; "#,
            r#"if [ "$_shb" = "fish" ]; then "#,
            r#"_lp="$("$_sh" -lc 'printf "\n__KMUX_PATH__%s\n" (string join : $PATH)' </dev/null 2>/dev/null | sed -n 's/^__KMUX_PATH__//p' | tail -n 1)"; "#,
            r#"else "#,
            r#"_lp="$("$_sh" -lic 'printf "\n__KMUX_PATH__%s\n" "$PATH"' </dev/null 2>/dev/null | sed -n 's/^__KMUX_PATH__//p' | tail -n 1)"; "#,
            r#"[ -n "$_lp" ] || _lp="$("$_sh" -lc 'printf "\n__KMUX_PATH__%s\n" "$PATH"' </dev/null 2>/dev/null | sed -n 's/^__KMUX_PATH__//p' | tail -n 1)"; "#,
            r#"fi; "#,
            r#"[ -n "$_lp" ] && PATH="$_lp:$PATH" && export PATH; "#,
            r#"fi; unset _d _cmd _rest _tok _need_path _sh _shb _lp"#
        );
        if !exists {
            if !req.exec_cmd.is_empty() {
                args.extend([
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    format!(r#"{POSIX_PATH_BOOTSTRAP}; eval "$1""#),
                    "_".to_string(),
                    req.exec_cmd.clone(),
                ]);
            } else if !req.resurrect_cmd.is_empty() {
                args.extend([
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    format!(r#"{POSIX_PATH_BOOTSTRAP}; eval "$1"; exec "${{SHELL:-/bin/sh}}" -l"#),
                    "_".to_string(),
                    req.resurrect_cmd.clone(),
                ]);
            }
        }

        let term_val = if req.term.is_empty() {
            "xterm-kitty".to_string()
        } else {
            req.term.clone()
        };
        let color_val = if req.colorterm.is_empty() {
            "truecolor".to_string()
        } else {
            req.colorterm.clone()
        };

        let mut std_cmd = std::process::Command::new(zmx_bin);
        std_cmd.args(&args);
        if !self.xdg_runtime.is_empty() && env::var_os("XDG_RUNTIME_DIR").is_none() {
            std_cmd.env("XDG_RUNTIME_DIR", &self.xdg_runtime);
        }
        std_cmd.env("ZMX_NO_DETACH_KEY", "1");
        std_cmd.env("KMUX_MANAGED", "1");
        std_cmd.env("TERM", &term_val);
        std_cmd.env("COLORTERM", &color_val);
        std_cmd.env("KMUX_SESSION", &eff_sess);
        std_cmd.env("KMUX_LABELS", &labels);
        if !req.host.is_empty() {
            std_cmd.env("KITTY_SSH_HOST", &req.host);
        }
        if !req.ws_id.is_empty() {
            std_cmd.env("KMUX_WS_ID", &req.ws_id);
        }
        if !req.kitty_window_id.is_empty() {
            std_cmd.env("KITTY_WINDOW_ID", &req.kitty_window_id);
        }
        if let Ok(c) = self.ctl.lock() {
            if !c.sock_env.is_empty() {
                std_cmd.env("KMUX_CTL_SOCK", &c.sock_env);
            }
        }
        if !req.dir.is_empty() && Path::new(&req.dir).is_dir() {
            std_cmd.current_dir(&req.dir);
        }
        std_cmd.stdin(stdin_s).stdout(stdout_s).stderr(stderr_s);
        unsafe {
            std_cmd.pre_exec(|| {
                if libc::setsid() < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                let _ = libc::ioctl(0, libc::TIOCSCTTY as _, 0);
                Ok(())
            });
        }

        let child = Command::from(std_cmd)
            .spawn()
            .map_err(|e| ("spawn_error", e.to_string()))?;
        // Drop slave fd in parent immediately so master gets EOF/EIO when child exits
        drop(pair.slave);

        let child_pid = child.id().unwrap_or(0);
        let (in_tx, in_rx) = mpsc::channel::<Vec<u8>>(64);
        let mut stored_req = req.clone();
        stored_req.session = eff_sess.clone();
        stored_req.exec_cmd.clear();
        stored_req.resurrect_cmd.clear();
        stored_req.prefill_cmd.clear();
        stored_req.is_reconnect = true;

        let ps = Arc::new(PaneStream {
            id: stream_id,
            session: eff_sess,
            req: stored_req,
            size: Mutex::new((eff_cols, eff_rows)),
            master: Arc::new(pair.master),
            child_pid,
            attached_at: Instant::now(),
            in_tx,
            credit_state: Mutex::new(CreditState {
                credits: initial_credits,
                io_stopped: false,
                closed: false,
                last_grant_at: None,
            }),
            credit_notify: Notify::new(),
            detached: AtomicBool::new(false),
            recycling: AtomicBool::new(false),
            cancel_notify: Notify::new(),
            read_done: Notify::new(),
            read_finished: AtomicBool::new(false),
            child_exited: Notify::new(),
            child_has_exited: AtomicBool::new(false),
            breaker: Mutex::new(breaker_state),
        });
        Ok((ps, child, in_rx))
    }

    fn start_stream_tasks(
        self: Arc<Self>,
        ps: Arc<PaneStream>,
        mut child: tokio::process::Child,
        mut in_rx: mpsc::Receiver<Vec<u8>>,
        zmx_bin: String,
    ) {
        // Writer task: PTY_IN -> PTY master
        let ps_w = Arc::clone(&ps);
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = ps_w.cancel_notify.notified() => break,
                    maybe_data = in_rx.recv() => {
                        match maybe_data {
                            Some(data) => {
                                if pty_write_all(&ps_w.master, &data).await.is_err() {
                                    break;
                                }
                            }
                            None => break,
                        }
                    }
                }
            }
        });

        // Reader task: credit-gated PTY master -> PriorityWriter
        let ps_r = Arc::clone(&ps);
        let pw_r = Arc::clone(&self.pw);
        tokio::spawn(async move {
            let mut buf = vec![0u8; MAX_PTY_CHUNK];
            loop {
                let allow = match ps_r.wait_credit(MAX_PTY_CHUNK).await {
                    Some(n) => n,
                    None => break,
                };
                let read_res = tokio::select! {
                    _ = ps_r.cancel_notify.notified() => break,
                    res = pty_read(&ps_r.master, &mut buf[..allow]) => res,
                };
                match read_res {
                    Ok(0) => break,
                    Ok(n) => {
                        ps_r.consume_credit(n);
                        pw_r.enqueue_pty_out(Frame::new(
                            ps_r.id,
                            MSG_PTY_OUT,
                            buf[..n].to_vec(),
                        ));
                    }
                    Err(_) => break,
                }
            }
            ps_r.read_finished.store(true, Ordering::SeqCst);
            ps_r.read_done.notify_waiters();
        });

        // Child waiter task
        let relay_wait = Arc::clone(&self);
        let ps_wait = Arc::clone(&ps);
        tokio::spawn(async move {
            let (code, killed_by_signal) = match child.wait().await {
                Ok(st) => match st.code() {
                    Some(c) => (c, false),
                    None => (st.signal().map(|s| 128 + s).unwrap_or(1), true),
                },
                Err(_) => (1, false),
            };
            ps_wait.child_has_exited.store(true, Ordering::SeqCst);
            ps_wait.child_exited.notify_waiters();
            if !ps_wait.read_finished.load(Ordering::SeqCst) {
                let done_fut = ps_wait.read_done.notified();
                if !ps_wait.read_finished.load(Ordering::SeqCst) {
                    let _ = tokio::time::timeout(Duration::from_millis(150), done_fut).await;
                }
            }
            let was_detached = ps_wait.detached.load(Ordering::SeqCst);
            let is_recycling = ps_wait.recycling.load(Ordering::SeqCst);
            if !is_recycling {
                ps_wait.close_io();
                let mut g = relay_wait.streams.lock().unwrap_or_else(|e| e.into_inner());
                if let Some(cur) = g.get(&ps_wait.id) {
                    if Arc::ptr_eq(cur, &ps_wait) {
                        g.remove(&ps_wait.id);
                    }
                }
            }
            if !was_detached {
                let still_alive = relay_wait
                    .is_zmx_session_alive(&zmx_bin, &ps_wait.session, code)
                    .await;
                if killed_by_signal || still_alive {
                    let msg = if killed_by_signal {
                        format!(
                            "zmx attach terminated by signal (exit {code}); session still active — retrying"
                        )
                    } else {
                        format!(
                            "zmx attach exited ({code}) while session is still running — retrying"
                        )
                    };
                    relay_wait.send_attach_err(ps_wait.id, "zmx_detached", &msg, true);
                } else {
                    // Record exit before coalescing wait so sibling streams torn down during
                    // host shutdown (e.g. systemd stopping user@.service before sshd) observe
                    // the burst and suppress MSG_EXITED instead of closing Kitty tabs.
                    let _ = relay_wait.record_exit_event();
                    if !relay_wait.exit_coalesce_delay.is_zero() {
                        tokio::time::sleep(relay_wait.exit_coalesce_delay).await;
                    }
                    if ps_wait.detached.load(Ordering::SeqCst)
                        || relay_wait.shutting_down.load(Ordering::SeqCst)
                    {
                        return;
                    }
                    let mass_cnt = relay_wait.count_recent_exits();
                    if relay_wait.is_host_shutting_down().await {
                        relay_wait.send_attach_err(
                            ps_wait.id,
                            "host_shutting_down",
                            "remote host is shutting down — holding pane open",
                            true,
                        );
                    } else if mass_cnt >= MASS_EXIT_THRESHOLD {
                        relay_wait.send_attach_err(
                            ps_wait.id,
                            "mass_exit",
                            &format!(
                                "{mass_cnt} remote sessions exited simultaneously (possible host shutdown) — holding pane open"
                            ),
                            true,
                        );
                    } else {
                        relay_wait
                            .pw
                            .enqueue_control(Frame::exited(ps_wait.id, code, ""));
                    }
                }
            }
        });
    }

    async fn handle_attach(self: Arc<Self>, stream_id: u32, req: AttachReq) {
        let zmx_bin = self.get_zmx_bin();
        if zmx_bin.is_empty() {
            self.send_attach_err(
                stream_id,
                "zmx_not_found",
                "zmx binary not found on remote host",
                false,
            );
            return;
        }
        if !req.session.is_empty() && !is_valid_session_name(&req.session) {
            self.send_attach_err(stream_id, "invalid_session", "invalid session name", false);
            return;
        }
        if !req.ws_id.is_empty() && !is_valid_ws_id(&req.ws_id) {
            self.send_attach_err(stream_id, "invalid_ws_id", "invalid workspace id", false);
            return;
        }

        let (eff_sess, exists, list_ok, live_empty) =
            if req.is_reconnect && !req.session.is_empty() && self.zmx_session_socket_exists(&req.session) {
                // Zero-fork fast path for N-pane reconnect bursts: socket already exists on disk.
                (req.session.clone(), true, true, false)
            } else {
                let (live, ok) = self.list_zmx_sessions(&zmx_bin).await;
                let s = if !req.session.is_empty() {
                    req.session.clone()
                } else if req.auto {
                    self.allocate_auto_session(&req.auto_key, &live)
                } else {
                    "main".to_string()
                };
                let ex = (ok && live.contains(&s)) || (!ok && self.zmx_session_socket_exists(&s));
                (s, ex, ok || ex, ok && live.is_empty())
            };
        if req.no_create && list_ok && !exists {
            // Reconnect guard: never silently spawn an empty shell or delete pane-vars when
            // a previously attached session vanished (e.g. after a remote host reboot).
            let (code, msg) = if live_empty {
                (
                    "host_rebooted",
                    format!("session '{eff_sess}' is gone and no zmx sessions are running (host likely rebooted)"),
                )
            } else {
                (
                    "session_gone",
                    format!("session '{eff_sess}' no longer exists on host"),
                )
            };
            self.send_attach_err(stream_id, code, &msg, false);
            return;
        }
        let pv_path = pane_vars_file_path(&self.home_dir, &eff_sess);
        let replay_seq = if list_ok {
            if exists {
                build_pane_vars_replay_seq(&pv_path)
            } else {
                prune_transient_pane_vars_on_create(&self.home_dir, &eff_sess);
                Vec::new()
            }
        } else {
            Vec::new()
        };

        let missing_dir = !exists && !req.dir.is_empty() && !Path::new(&req.dir).is_dir();

        let (ps, child, in_rx) = match self.spawn_zmx_stream(
            stream_id,
            &zmx_bin,
            eff_sess.clone(),
            &req,
            exists,
            req.cols,
            req.rows,
            INITIAL_STREAM_WINDOW,
            StreamBreakerState::new(&self.breaker_cfg),
        ) {
            Ok(v) => v,
            Err((code, msg)) => {
                self.send_attach_err(stream_id, code, &msg, true);
                return;
            }
        };

        let prev = {
            let mut g = self.streams.lock().unwrap_or_else(|e| e.into_inner());
            g.insert(stream_id, Arc::clone(&ps))
        };
        if let Some(old) = prev {
            old.mark_detached();
            self.pw.drop_stream(old.id);
        }

        if let Ok(ok_f) = Frame::json(
            stream_id,
            MSG_ATTACH_OK,
            &AttachOk {
                session: eff_sess.clone(),
                stream_id,
                reconnected: req.is_reconnect,
            },
        ) {
            self.pw.enqueue_control(ok_f);
        }

        if !replay_seq.is_empty() {
            self.pw
                .enqueue_pty_out(Frame::new(stream_id, MSG_PTY_OUT, replay_seq));
        }

        if missing_dir {
            let clean_dir = req.dir.replace(['\r', '\n', '\x1b'], "");
            let warn = format!(
                "\r\n\x1b[38;2;249;226;175m\u{26a0} kmux: directory unavailable: {clean_dir} (started in $HOME)\x1b[0m\r\n"
            );
            self.pw
                .enqueue_pty_out(Frame::new(stream_id, MSG_PTY_OUT, warn.into_bytes()));
        }

        // Optional async prefill for newly created sessions
        if !exists && req.exec_cmd.is_empty() && req.resurrect_cmd.is_empty() && !req.prefill_cmd.is_empty() {
            let relay_c = Arc::clone(&self);
            let sess_c = eff_sess.clone();
            let pf_c = req.prefill_cmd.clone();
            let zmx_c = zmx_bin.clone();
            tokio::spawn(async move {
                relay_c.send_prefill_async(&zmx_c, &sess_c, &pf_c).await;
            });
        }

        self.start_stream_tasks(ps, child, in_rx, zmx_bin);
    }

    /// Transparently recycle ONLY the `zmx attach` client for `stream_id` in-place while keeping
    /// the underlying `zmx` session and client stream alive. Immediately frees any accumulated
    /// `zmx` per-client `write_buf` and re-syncs the live terminal state cleanly.
    async fn recycle_stream(
        self: Arc<Self>,
        stream_id: u32,
        expected_ps: Arc<PaneStream>,
        reason: RecycleReason,
    ) -> bool {
        if expected_ps.recycling.swap(true, Ordering::SeqCst) {
            return false;
        }
        {
            let g = self.streams.lock().unwrap_or_else(|e| e.into_inner());
            let still_current = g
                .get(&stream_id)
                .map(|cur| Arc::ptr_eq(cur, &expected_ps))
                .unwrap_or(false);
            if !still_current || expected_ps.detached.load(Ordering::SeqCst) {
                expected_ps.recycling.store(false, Ordering::SeqCst);
                return false;
            }
        }

        let zmx_bin = self.get_zmx_bin();
        if zmx_bin.is_empty() {
            expected_ps.recycling.store(false, Ordering::SeqCst);
            return false;
        }
        let session = expected_ps.session.clone();
        let alive = self.zmx_session_socket_exists(&session)
            || self.is_zmx_session_alive(&zmx_bin, &session, 1).await;
        if !alive {
            expected_ps.recycling.store(false, Ordering::SeqCst);
            return false;
        }

        // Stop old PTY I/O and terminate only `zmx attach`, keeping `credit_state` open
        // so any WINDOW_UPDATE arriving during the brief handoff is accumulated accurately.
        expected_ps.mark_recycling();

        if !expected_ps.read_finished.load(Ordering::SeqCst) {
            let done_fut = expected_ps.read_done.notified();
            if !expected_ps.read_finished.load(Ordering::SeqCst) {
                let _ = tokio::time::timeout(Duration::from_millis(150), done_fut).await;
            }
        }
        if !expected_ps.child_has_exited.load(Ordering::SeqCst) {
            let exit_fut = expected_ps.child_exited.notified();
            if !expected_ps.child_has_exited.load(Ordering::SeqCst) {
                let _ = tokio::time::timeout(Duration::from_millis(250), exit_fut).await;
            }
        }
        if !expected_ps.child_has_exited.load(Ordering::SeqCst) && expected_ps.child_pid > 1 {
            unsafe {
                libc::kill(expected_ps.child_pid as libc::pid_t, libc::SIGKILL);
            }
            let exit_fut = expected_ps.child_exited.notified();
            if !expected_ps.child_has_exited.load(Ordering::SeqCst) {
                let _ = tokio::time::timeout(Duration::from_millis(150), exit_fut).await;
            }
        }

        // Abort if client detached or re-attached while we were tearing down the old child.
        {
            let g = self.streams.lock().unwrap_or_else(|e| e.into_inner());
            if !g
                .get(&stream_id)
                .map(|cur| Arc::ptr_eq(cur, &expected_ps))
                .unwrap_or(false)
            {
                expected_ps.close_io();
                return false;
            }
        }

        let mut next_breaker = expected_ps
            .breaker
            .lock()
            .map(|b| b.clone())
            .unwrap_or_else(|_| StreamBreakerState::new(&self.breaker_cfg));
        next_breaker.record_recycle(&self.breaker_cfg, &reason, Instant::now());

        let (cols, rows) = expected_ps.current_size();
        let (new_ps, child, in_rx) = match self.spawn_zmx_stream(
            stream_id,
            &zmx_bin,
            session.clone(),
            &expected_ps.req,
            true,
            cols,
            rows,
            0,
            next_breaker,
        ) {
            Ok(v) => v,
            Err((_, msg)) => {
                expected_ps.close_io();
                {
                    let mut g = self.streams.lock().unwrap_or_else(|e| e.into_inner());
                    if g.get(&stream_id)
                        .map(|cur| Arc::ptr_eq(cur, &expected_ps))
                        .unwrap_or(false)
                    {
                        g.remove(&stream_id);
                    }
                }
                self.pw.drop_stream(stream_id);
                self.send_attach_err(
                    stream_id,
                    "zmx_detached",
                    &format!("circuit breaker recycle failed ({msg}) — retrying"),
                    true,
                );
                return false;
            }
        };

        let pv_path = pane_vars_file_path(&self.home_dir, &session);
        let mut prefix = STREAM_RECYCLE_RESET_SEQ.to_vec();
        prefix.extend_from_slice(&build_pane_vars_replay_seq(&pv_path));
        let prefix_len = prefix.len() as i64;

        // Atomic swap: verify stream still owns `expected_ps`, drop stale frames, preserve
        // exact credit window + any resize that arrived during spawn, and enqueue reset prefix
        // strictly before starting the new reader task.
        let swapped = {
            let mut g = self.streams.lock().unwrap_or_else(|e| e.into_inner());
            if g.get(&stream_id)
                .map(|cur| Arc::ptr_eq(cur, &expected_ps))
                .unwrap_or(false)
            {
                let dropped_bytes = self.pw.drop_stream(stream_id) as i64;
                let (old_credits, old_grant) = expected_ps.credit_snapshot();
                expected_ps.close_io();
                let carried = (old_credits + dropped_bytes - prefix_len).min(MAX_STREAM_WINDOW);
                new_ps.set_initial_credits(carried, old_grant);
                let latest_sz = expected_ps.current_size();
                if latest_sz != (cols, rows) {
                    new_ps.set_size(latest_sz.0, latest_sz.1);
                    let _ = set_pty_size(new_ps.master.as_raw_fd(), latest_sz.0, latest_sz.1);
                }
                self.pw
                    .enqueue_pty_out(Frame::new(stream_id, MSG_PTY_OUT, prefix));
                g.insert(stream_id, Arc::clone(&new_ps));
                true
            } else {
                false
            }
        };

        if !swapped {
            new_ps.mark_detached();
            expected_ps.close_io();
            let mut c = child;
            tokio::spawn(async move {
                let _ = c.wait().await;
            });
            return false;
        }

        self.recycles_total.fetch_add(1, Ordering::Relaxed);
        if let Ok(mut lr) = self.last_recycle.lock() {
            *lr = Some((session, reason.describe()));
        }
        self.start_stream_tasks(new_ps, child, in_rx, zmx_bin);
        true
    }

    async fn run_breaker_sweep(self: &Arc<Self>) {
        if !self.breaker_cfg.is_enabled() {
            return;
        }
        let active: Vec<(u32, Arc<PaneStream>)> = self
            .streams
            .lock()
            .map(|g| g.iter().map(|(&id, ps)| (id, Arc::clone(ps))).collect())
            .unwrap_or_default();
        if active.is_empty() {
            return;
        }

        // Refresh session -> zmx daemon PID cache if daemon RSS protection is enabled and
        // metrics/session_cwds RPCs have not refreshed it recently.
        if self.breaker_cfg.daemon_max_rss_bytes > 0 {
            let need_refresh = self
                .daemon_pids
                .lock()
                .map(|g| {
                    g.refreshed_at
                        .map(|t| t.elapsed() >= DAEMON_PID_CACHE_TTL)
                        .unwrap_or(true)
                })
                .unwrap_or(false);
            if need_refresh {
                // Stamp refreshed_at upfront so a slow/failing `zmx list` is throttled by TTL.
                if let Ok(mut g) = self.daemon_pids.lock() {
                    g.refreshed_at = Some(Instant::now());
                }
                if let Ok((0, out)) = rpc::run_zmx_list_raw(self, 1_500).await {
                    let pairs = rpc::parse_zmx_pid_pairs(&out);
                    if !pairs.is_empty() {
                        let relay_c = Arc::clone(self);
                        let _ = tokio::task::spawn_blocking(move || {
                            relay_c.update_daemon_pids_from_pairs(&pairs);
                        })
                        .await;
                    }
                }
            }
        }

        let now = Instant::now();
        let mut to_recycle: Vec<(u32, Arc<PaneStream>, RecycleReason)> = Vec::new();
        for (stream_id, ps) in active {
            if ps.detached.load(Ordering::SeqCst) || ps.recycling.load(Ordering::SeqCst) {
                continue;
            }
            let (credits, last_grant_at) = ps.credit_snapshot();
            let credit_starved = credits <= 0;
            let pty_readable = if credit_starved {
                pty_has_readable_data(ps.master.as_raw_fd())
            } else {
                false
            };
            let attach_rss_bytes = if self.breaker_cfg.attach_max_rss_bytes > 0 {
                read_process_rss_bytes(ps.child_pid)
            } else {
                None
            };
            let (daemon_pid, daemon_rss_bytes) = if self.breaker_cfg.daemon_max_rss_bytes > 0 {
                let dpid = self.cached_daemon_pid(&ps.session);
                let drss = dpid.and_then(read_process_rss_bytes);
                (dpid, drss)
            } else {
                (None, None)
            };

            let sample = StreamSample {
                now,
                attached_at: ps.attached_at,
                credit_starved,
                last_credit_grant_at: last_grant_at,
                pty_readable,
                attach_rss_bytes,
                daemon_pid,
                daemon_rss_bytes,
            };
            let decision = ps
                .breaker
                .lock()
                .ok()
                .and_then(|mut b| evaluate_stream(&self.breaker_cfg, &mut b, sample));
            if let Some(reason) = decision {
                to_recycle.push((stream_id, ps, reason));
            }
        }

        for (stream_id, ps, reason) in to_recycle {
            let relay_c = Arc::clone(self);
            tokio::spawn(async move {
                relay_c.recycle_stream(stream_id, ps, reason).await;
            });
        }
    }

    async fn send_prefill_async(&self, zmx_bin: &str, session: &str, prefill_cmd: &str) {
        for _ in 0..12 {
            let (live, ok) = self.list_zmx_sessions(zmx_bin).await;
            if ok && live.contains(session) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(150)).await;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
        let mut cmd = Command::new(zmx_bin);
        cmd.args(["send", session]);
        self.apply_zmx_env(&mut cmd, &[]);
        cmd.stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        if let Ok(mut child) = cmd.spawn() {
            if let Some(mut stdin) = child.stdin.take() {
                let _ = stdin.write_all(prefill_cmd.as_bytes()).await;
            }
            let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
        }
    }

    fn detach_all(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
        let all: Vec<Arc<PaneStream>> = {
            let mut g = self.streams.lock().unwrap_or_else(|e| e.into_inner());
            g.drain().map(|(_, v)| v).collect()
        };
        for ps in all {
            ps.mark_detached();
            self.pw.drop_stream(ps.id);
        }
    }

    async fn run_stream<R, W>(self: Arc<Self>, input: R, output: W) -> i32
    where
        R: AsyncRead + Unpin,
        W: AsyncWrite + Unpin + Send + 'static,
    {
        let pw_writer = Arc::clone(&self.pw);
        let writer_handle = tokio::spawn(async move {
            let mut bw = BufWriter::with_capacity(64 * 1024, output);
            let mut batch = 0usize;
            while let Some(frame) = pw_writer.next().await {
                if write_frame_async(&mut bw, &frame).await.is_err() {
                    break;
                }
                batch += 1;
                if !pw_writer.has_pending() || batch >= 32 {
                    if bw.flush().await.is_err() {
                        break;
                    }
                    batch = 0;
                }
            }
            let _ = bw.flush().await;
        });

        let breaker_handle = if self.breaker_cfg.is_enabled() {
            let relay_brk = Arc::clone(&self);
            let interval = self.breaker_cfg.sweep_interval;
            Some(tokio::spawn(async move {
                loop {
                    tokio::time::sleep(interval).await;
                    relay_brk.run_breaker_sweep().await;
                }
            }))
        } else {
            None
        };

        let mut br = BufReader::with_capacity(64 * 1024, input);
        while let Ok(Some(f)) = read_frame_async(&mut br).await {
            match f.msg_type {
                MSG_HELLO => {
                    let h: Hello = serde_json::from_slice(&f.payload).unwrap_or_default();
                    let linked = self
                        .setup_ctl_links(&h.ctl_remote_sock, &h.ctl_remote_dir)
                        .await;
                    let zmx_bin = self.get_zmx_bin();
                    if let Ok(ack) = Frame::json(
                        0,
                        MSG_HELLO_ACK,
                        &HelloAck {
                            version: PROTO_VERSION,
                            server_pid: process::id(),
                            zmx_bin,
                            ctl_sock_linked: linked,
                            caps: vec![
                                "rpc".to_string(),
                                "exec".to_string(),
                                "metrics".to_string(),
                                "metrics_env".to_string(),
                                "session_cwds".to_string(),
                                "zmx".to_string(),
                                "pane_vars".to_string(),
                                "relay_stats".to_string(),
                                "circuit_breaker".to_string(),
                                "no_create".to_string(),
                            ],
                            boot_id: read_boot_id(),
                        },
                    ) {
                        self.pw.enqueue_control(ack);
                    }
                }
                MSG_RPC_REQ => match serde_json::from_slice::<RpcReq>(&f.payload) {
                    Ok(req) => {
                        let relay_c = Arc::clone(&self);
                        tokio::spawn(async move {
                            let _permit = match relay_c.rpc_sem.clone().acquire_owned().await {
                                Ok(p) => p,
                                Err(_) => return,
                            };
                            let req_id = req.id;
                            let resp = rpc::dispatch_rpc(Arc::clone(&relay_c), req).await;
                            let frame = Frame::json(0, MSG_RPC_RESP, &resp).unwrap_or_else(|e| {
                                Frame::json(
                                    0,
                                    MSG_RPC_RESP,
                                    &RpcResp {
                                        id: req_id,
                                        ok: false,
                                        result: None,
                                        error: format!("rpc response too large: {e}"),
                                    },
                                )
                                .unwrap_or_else(|_| Frame::new(0, MSG_RPC_RESP, Vec::new()))
                            });
                            relay_c.pw.enqueue_rpc(frame);
                        });
                    }
                    Err(e) => {
                        if let Ok(fr) = Frame::json(
                            0,
                            MSG_RPC_RESP,
                            &RpcResp {
                                id: 0,
                                ok: false,
                                result: None,
                                error: format!("invalid rpc request: {e}"),
                            },
                        ) {
                            self.pw.enqueue_rpc(fr);
                        }
                    }
                },
                MSG_PING => {
                    self.pw.enqueue_control(Frame::new(0, MSG_PONG, f.payload));
                }
                MSG_FOCUS_HINT => {
                    if let Ok(hint) = serde_json::from_slice::<FocusHint>(&f.payload) {
                        let mut sid = hint.stream_id;
                        if sid == 0 && !hint.session.is_empty() {
                            if let Ok(st) = self.streams.lock() {
                                for (&id, ps) in st.iter() {
                                    if ps.session == hint.session {
                                        sid = id;
                                        break;
                                    }
                                }
                            }
                        }
                        self.pw.set_focus(sid);
                    }
                }
                MSG_SHUTDOWN => break,
                MSG_ATTACH => match serde_json::from_slice::<AttachReq>(&f.payload) {
                    Ok(req) => {
                        let relay_c = Arc::clone(&self);
                        tokio::spawn(async move {
                            relay_c.handle_attach(f.stream_id, req).await;
                        });
                    }
                    Err(e) => {
                        self.send_attach_err(f.stream_id, "bad_request", &e.to_string(), false);
                    }
                },
                MSG_PTY_IN => {
                    let ps = self
                        .streams
                        .lock()
                        .ok()
                        .and_then(|st| st.get(&f.stream_id).cloned());
                    if let Some(ps) = ps {
                        if !f.payload.is_empty() {
                            let _ = ps.in_tx.try_send(f.payload);
                        }
                    }
                }
                MSG_RESIZE => {
                    if let Ok((cols, rows)) = f.decode_resize() {
                        let ps = self
                            .streams
                            .lock()
                            .ok()
                            .and_then(|st| st.get(&f.stream_id).cloned());
                        if let Some(ps) = ps {
                            ps.set_size(cols, rows);
                            let _ = set_pty_size(ps.master.as_raw_fd(), cols, rows);
                        }
                    }
                }
                MSG_WINDOW_UPDATE => {
                    if let Ok(delta) = f.decode_window_update() {
                        let ps = self
                            .streams
                            .lock()
                            .ok()
                            .and_then(|st| st.get(&f.stream_id).cloned());
                        if let Some(ps) = ps {
                            ps.add_credits(delta);
                        }
                    }
                }
                MSG_DETACH => {
                    let ps = self
                        .streams
                        .lock()
                        .ok()
                        .and_then(|mut st| st.remove(&f.stream_id));
                    if let Some(ps) = ps {
                        ps.mark_detached();
                        self.pw.drop_stream(f.stream_id);
                    }
                }
                _ => {}
            }
        }

        if let Some(h) = breaker_handle {
            h.abort();
        }
        self.detach_all();
        self.cleanup_ctl_links();
        self.pw.close();
        let _ = writer_handle.await;
        0
    }
}

fn find_zmx_bin(home: &Path) -> String {
    if let Ok(path_var) = env::var("PATH") {
        for dir in env::split_paths(&path_var) {
            let cand = dir.join("zmx");
            if is_executable(&cand) {
                return cand.to_string_lossy().into_owned();
            }
        }
    }
    let cands = [
        home.join(".local/bin/zmx"),
        home.join(".cargo/bin/zmx"),
        PathBuf::from("/opt/homebrew/bin/zmx"),
        PathBuf::from("/usr/local/bin/zmx"),
        PathBuf::from("/usr/bin/zmx"),
    ];
    for c in cands {
        if is_executable(&c) {
            return c.to_string_lossy().into_owned();
        }
    }
    String::new()
}

fn read_boot_id() -> String {
    if let Ok(ov) = env::var("KMUX_BOOT_ID") {
        let t = ov.trim();
        if !t.is_empty() {
            return t.to_string();
        }
    }
    fs::read_to_string("/proc/sys/kernel/random/boot_id")
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

fn is_executable(p: &Path) -> bool {
    fs::metadata(p)
        .map(|m| !m.is_dir() && (m.permissions().mode() & 0o111) != 0)
        .unwrap_or(false)
}

#[allow(dead_code)]
fn _keep_unix_stream_ref(_: Option<StdUnixStream>) {}

#[tokio::main]
async fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() {
        eprintln!("Usage: kmux-relay <stdio|version>");
        process::exit(2);
    }
    match args[0].as_str() {
        "version" | "--version" => {
            println!(
                "kmux-relay {RELAY_VERSION} (proto v{PROTO_VERSION}, rust {}/{})",
                env::consts::OS,
                env::consts::ARCH
            );
        }
        "stdio" => {
            let relay = Relay::new();
            let relay_sig = Arc::clone(&relay);
            tokio::spawn(async move {
                let mut sigterm =
                    tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()).ok();
                let mut sighup =
                    tokio::signal::unix::signal(tokio::signal::unix::SignalKind::hangup()).ok();
                tokio::select! {
                    _ = async {
                        if let Some(ref mut s) = sigterm { s.recv().await; } else { std::future::pending::<()>().await; }
                    } => {}
                    _ = async {
                        if let Some(ref mut s) = sighup { s.recv().await; } else { std::future::pending::<()>().await; }
                    } => {}
                }
                relay_sig.detach_all();
                relay_sig.cleanup_ctl_links();
                process::exit(0);
            });
            let rc = relay
                .run_stream(tokio::io::stdin(), tokio::io::stdout())
                .await;
            process::exit(rc);
        }
        other => {
            eprintln!("kmux-relay: unknown command {other:?}");
            process::exit(2);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[tokio::test]
    async fn frame_roundtrip_async() {
        let mut wire = Vec::new();
        let f1 = Frame::new(4, MSG_PTY_OUT, b"hello rust".to_vec());
        let f2 = Frame::exited(4, 7, "done");
        write_frame_async(&mut wire, &f1).await.unwrap();
        write_frame_async(&mut wire, &f2).await.unwrap();

        let mut cur = Cursor::new(wire);
        assert_eq!(read_frame_async(&mut cur).await.unwrap(), Some(f1));
        assert_eq!(read_frame_async(&mut cur).await.unwrap(), Some(f2));
        assert_eq!(read_frame_async(&mut cur).await.unwrap(), None);
    }

    #[tokio::test]
    async fn priority_writer_ordering_and_fairness() {
        let pw = PriorityWriter::new();
        pw.set_focus(2);
        pw.enqueue_pty_out(Frame::new(1, MSG_PTY_OUT, b"1a".to_vec()));
        pw.enqueue_pty_out(Frame::new(1, MSG_PTY_OUT, b"1b".to_vec()));
        pw.enqueue_pty_out(Frame::new(3, MSG_PTY_OUT, b"3a".to_vec()));
        pw.enqueue_pty_out(Frame::new(2, MSG_PTY_OUT, b"2a".to_vec()));
        pw.enqueue_control(Frame::new(0, MSG_PONG, b"p".to_vec()));

        let mut got = Vec::new();
        for _ in 0..5 {
            got.push(String::from_utf8(pw.next().await.unwrap().payload).unwrap());
        }
        assert_eq!(got, vec!["p", "2a", "1a", "3a", "1b"]);
    }

    #[test]
    fn pane_vars_replay_parity() {
        let td = env::temp_dir().join(format!("kmux-pv-test-{}", process::id()));
        let _ = fs::create_dir_all(&td);
        let pv = td.join("kmux_w1_p1.json");
        fs::write(&pv, r#"{"pin_icon":"X","pin_badge":"3","notify_priority":"high"}"#).unwrap();
        let seq = String::from_utf8(build_pane_vars_replay_seq(&pv)).unwrap();
        let _ = fs::remove_dir_all(&td);

        assert!(seq.contains(&format!(
            "\x1b]1337;SetUserVar=pin_icon={}\x1b\\",
            proto::base64_encode(b"X")
        )));
        // Absent structural var `tab_name` must NOT be cleared
        assert!(!seq.contains("SetUserVar=tab_name="));
        assert!(seq.contains(&format!(
            "\x1b]1337;SetUserVar=pin_badge={}\x1b\\",
            proto::base64_encode(b"3")
        )));
        // Absent runtime vars must be explicitly cleared
        assert!(seq.contains("\x1b]1337;SetUserVar=tab_badge=\x1b\\"));
        assert!(seq.contains("\x1b]1337;SetUserVar=notify_suppress=\x1b\\"));
        assert!(seq.contains("\x1b]1337;SetUserVar=notify_always=\x1b\\"));
    }

    #[tokio::test]
    async fn open_pty_and_command_io() {
        let pair = open_pty(90, 30).unwrap();
        let (si, so, se) = dup_slave_stdio(&pair.slave).unwrap();
        let mut std_cmd = std::process::Command::new("/bin/sh");
        std_cmd.args(["-c", "stty size; echo RUST_PTY_OK"]);
        std_cmd.stdin(si).stdout(so).stderr(se);
        unsafe {
            std_cmd.pre_exec(|| {
                libc::setsid();
                let _ = libc::ioctl(0, libc::TIOCSCTTY as _, 0);
                Ok(())
            });
        }
        let mut child = Command::from(std_cmd).spawn().unwrap();
        drop(pair.slave);

        let mut out = Vec::new();
        let mut buf = [0u8; 4096];
        loop {
            match tokio::time::timeout(Duration::from_secs(2), pty_read(&pair.master, &mut buf)).await {
                Ok(Ok(0)) | Ok(Err(_)) | Err(_) => break,
                Ok(Ok(n)) => out.extend_from_slice(&buf[..n]),
            }
        }
        let _ = child.wait().await;
        let txt = String::from_utf8_lossy(&out);
        assert!(txt.contains("30 90"), "missing stty size: {txt:?}");
        assert!(txt.contains("RUST_PTY_OK"), "missing output: {txt:?}");
    }

    #[tokio::test]
    async fn zmx_exit_while_session_alive_emits_retryable_attach_err_not_exited() {
        let td = env::temp_dir().join(format!("kmux-zmx-alive-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  echo \"live_sess\"\n  exit 0\nfi\nexit 1\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        let req = AttachReq {
            session: "live_sess".to_string(),
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(7, req).await;

        let f1 = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(f1.msg_type, MSG_ATTACH_OK);

        let f2 = loop {
            let f = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
                .await
                .unwrap()
                .unwrap();
            if f.msg_type != MSG_PTY_OUT {
                break f;
            }
        };
        assert_eq!(f2.msg_type, MSG_ATTACH_ERR);
        let err: AttachErr = serde_json::from_slice(&f2.payload).unwrap();
        assert_eq!(err.code, "zmx_detached");
        assert!(err.retryable);
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn zmx_exit_when_session_gone_emits_exited() {
        let td = env::temp_dir().join(format!("kmux-zmx-gone-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  exit 0\nfi\nexit 0\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        let req = AttachReq {
            session: "gone_sess".to_string(),
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(9, req).await;

        let f1 = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(f1.msg_type, MSG_ATTACH_OK);

        let f2 = loop {
            let f = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
                .await
                .unwrap()
                .unwrap();
            if f.msg_type != MSG_PTY_OUT {
                break f;
            }
        };
        assert_eq!(f2.msg_type, proto::MSG_EXITED);
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn priority_writer_drop_stream_returns_dropped_bytes_and_dedups_rr() {
        let pw = PriorityWriter::new();
        pw.enqueue_pty_out(Frame::new(5, MSG_PTY_OUT, b"hello".to_vec()));
        pw.enqueue_pty_out(Frame::new(5, MSG_PTY_OUT, b" world!".to_vec()));
        pw.enqueue_pty_out(Frame::new(6, MSG_PTY_OUT, b"other".to_vec()));
        let dropped = pw.drop_stream(5);
        assert_eq!(dropped, 12);
        // Re-enqueue stream 5 and ensure round-robin alternates cleanly without duplicate turns.
        pw.enqueue_pty_out(Frame::new(5, MSG_PTY_OUT, b"5a".to_vec()));
        pw.enqueue_pty_out(Frame::new(5, MSG_PTY_OUT, b"5b".to_vec()));
        pw.enqueue_pty_out(Frame::new(6, MSG_PTY_OUT, b"6b".to_vec()));
        let mut order = Vec::new();
        for _ in 0..4 {
            let f = pw.next().await.unwrap();
            order.push((f.stream_id, String::from_utf8(f.payload).unwrap()));
        }
        assert_eq!(
            order,
            vec![
                (6, "other".to_string()),
                (5, "5a".to_string()),
                (6, "6b".to_string()),
                (5, "5b".to_string()),
            ]
        );
    }

    #[tokio::test]
    async fn circuit_breaker_recycles_credit_starved_stream_in_place() {
        let td = env::temp_dir().join(format!("kmux-brk-starve-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let counter_file = td.join("attach_count");
        let fake_zmx = td.join("zmx");
        // 1st attach: floods >160 KiB so the 128 KiB credit window hits 0 and leaves unread bytes
        // queued on the PTY master. 2nd attach (after recycle): prints a clean marker and waits.
        let script = format!(
            "#!/bin/sh\n\
             if [ \"$1\" = \"list\" ]; then\n\
               echo \"flood_sess\"\n\
               exit 0\n\
             fi\n\
             cnt=0\n\
             if [ -f \"{cf}\" ]; then cnt=$(cat \"{cf}\"); fi\n\
             cnt=$((cnt + 1))\n\
             echo \"$cnt\" > \"{cf}\"\n\
             if [ \"$cnt\" -eq 1 ]; then\n\
               dd if=/dev/zero bs=4096 count=64 2>/dev/null | tr '\\0' 'A'\n\
               sleep 30\n\
             else\n\
               printf 'RECYCLED_OK_%s\\n' \"$cnt\"\n\
               sleep 30\n\
             fi\n",
            cf = counter_file.display()
        );
        fs::write(&fake_zmx, script).unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let cfg = BreakerConfig {
            attach_max_rss_bytes: 0,
            daemon_max_rss_bytes: 0,
            starve_recycle_dur: Duration::from_millis(120),
            sweep_interval: Duration::from_millis(50),
            recycle_cooldown: Duration::from_secs(30),
            stream_min_age: Duration::ZERO,
            daemon_verify_delay: Duration::from_secs(1),
            daemon_headroom_bytes: 64 * 1024 * 1024,
        };
        let relay = Relay::new_with_home_and_breaker(td.clone(), cfg);
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();

        let req = AttachReq {
            session: "flood_sess".to_string(),
            cols: 90,
            rows: 30,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(11, req).await;

        let ok = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(ok.msg_type, MSG_ATTACH_OK);

        // Wait for the 1st attach to exhaust all 128 KiB credits while still having unread PTY data.
        let mut old_pid = 0u32;
        for _ in 0..60 {
            if let Some(ps) = relay.streams.lock().unwrap().get(&11).cloned() {
                old_pid = ps.child_pid;
                let (cr, _) = ps.credit_snapshot();
                if cr <= 0 && pty_has_readable_data(ps.master.as_raw_fd()) {
                    break;
                }
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert!(old_pid > 0);
        // Simulate client draining what was already sent on the wire so frames are in flight,
        // without granting WINDOW_UPDATE yet (simulating a stalled/slow client).
        let ps_before = relay.streams.lock().unwrap().get(&11).cloned().unwrap();
        assert!(ps_before.credit_snapshot().0 <= 0);
        assert!(pty_has_readable_data(ps_before.master.as_raw_fd()));

        // First sweep starts the starvation timer; second sweep >=120ms later triggers recycle.
        relay.run_breaker_sweep().await;
        tokio::time::sleep(Duration::from_millis(160)).await;
        relay.run_breaker_sweep().await;

        // Wait for recycle to swap in the replacement child on the same stream_id.
        let mut new_pid = 0u32;
        for _ in 0..80 {
            if relay.recycles_total.load(Ordering::Relaxed) >= 1 {
                if let Some(ps) = relay.streams.lock().unwrap().get(&11).cloned() {
                    if ps.child_pid != old_pid {
                        new_pid = ps.child_pid;
                        break;
                    }
                }
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert_eq!(relay.recycles_total.load(Ordering::Relaxed), 1);
        assert!(new_pid > 0 && new_pid != old_pid);

        // Grant credits as if client caught up -> reset prefix + RECYCLED_OK_2 must flow cleanly,
        // with ZERO MSG_ATTACH_ERR or MSG_EXITED frames.
        relay
            .streams
            .lock()
            .unwrap()
            .get(&11)
            .unwrap()
            .add_credits(65536);

        let mut collected = Vec::new();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
        while tokio::time::Instant::now() < deadline {
            match tokio::time::timeout(Duration::from_millis(300), relay.pw.next()).await {
                Ok(Some(f)) => {
                    assert_ne!(f.msg_type, MSG_ATTACH_ERR, "unexpected ATTACH_ERR: {f:?}");
                    assert_ne!(f.msg_type, proto::MSG_EXITED, "unexpected EXITED: {f:?}");
                    if f.msg_type == MSG_PTY_OUT {
                        collected.extend_from_slice(&f.payload);
                        if String::from_utf8_lossy(&collected).contains("RECYCLED_OK_2") {
                            break;
                        }
                    }
                }
                _ => break,
            }
        }
        assert!(
            collected
                .windows(STREAM_RECYCLE_RESET_SEQ.len())
                .any(|w| w == STREAM_RECYCLE_RESET_SEQ),
            "missing STREAM_RECYCLE_RESET_SEQ prefix"
        );
        let txt = String::from_utf8_lossy(&collected);
        assert!(txt.contains("RECYCLED_OK_2"), "missing recycled output: {txt:?}");

        let stats = relay.snapshot_stats();
        assert_eq!(stats["recycles_total"], 1);
        assert_eq!(stats["streams"][0]["recycle_count"], 1);

        relay.detach_all();
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn circuit_breaker_recycles_on_attach_rss_and_respects_cooldown() {
        if !cfg!(any(target_os = "linux", target_os = "macos")) {
            return;
        }
        let td = env::temp_dir().join(format!("kmux-brk-rss-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  echo \"rss_sess\"\n  exit 0\nfi\necho \"ATTACH_READY\"\nsleep 30\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let cfg = BreakerConfig {
            attach_max_rss_bytes: 1, // Any live process exceeds 1 byte
            daemon_max_rss_bytes: 0,
            starve_recycle_dur: Duration::ZERO,
            sweep_interval: Duration::from_millis(50),
            recycle_cooldown: Duration::from_secs(60),
            stream_min_age: Duration::ZERO,
            daemon_verify_delay: Duration::from_secs(1),
            daemon_headroom_bytes: 64 * 1024 * 1024,
        };
        let relay = Relay::new_with_home_and_breaker(td.clone(), cfg);
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();

        let req = AttachReq {
            session: "rss_sess".to_string(),
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(15, req).await;
        let ok = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(ok.msg_type, MSG_ATTACH_OK);

        let old_pid = relay.streams.lock().unwrap().get(&15).unwrap().child_pid;
        relay.run_breaker_sweep().await;
        for _ in 0..80 {
            if relay.recycles_total.load(Ordering::Relaxed) >= 1 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
        assert_eq!(relay.recycles_total.load(Ordering::Relaxed), 1);
        let new_pid = relay.streams.lock().unwrap().get(&15).unwrap().child_pid;
        assert_ne!(new_pid, old_pid);

        // Immediate second sweep must be suppressed by recycle_cooldown (60s).
        relay.run_breaker_sweep().await;
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert_eq!(relay.recycles_total.load(Ordering::Relaxed), 1);
        assert_eq!(
            relay.streams.lock().unwrap().get(&15).unwrap().child_pid,
            new_pid
        );

        relay.detach_all();
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn no_create_emits_host_rebooted_when_all_sessions_gone_and_preserves_pane_vars() {
        let td = env::temp_dir().join(format!("kmux-nocreate-reboot-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        let pv_dir = td.join(".local/state/kitty-mux/pane-vars");
        fs::create_dir_all(&pv_dir).unwrap();
        let pv_file = pv_dir.join("kmux_w1_p1.json");
        fs::write(&pv_file, r#"{"notify_suppress":"1"}"#).unwrap();

        let marker = td.join("attach_called");
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            format!(
                "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  exit 0\nfi\ntouch \"{}\"\nexit 0\n",
                marker.display()
            ),
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        let req = AttachReq {
            session: "kmux_w1_p1".to_string(),
            is_reconnect: true,
            no_create: true,
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(21, req).await;

        let f = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(f.msg_type, MSG_ATTACH_ERR);
        let err: AttachErr = serde_json::from_slice(&f.payload).unwrap();
        assert_eq!(err.code, "host_rebooted");
        assert!(!err.retryable);
        assert!(!marker.exists(), "no_create must never spawn zmx attach");
        assert!(pv_file.exists(), "no_create must preserve pane-vars file");
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn no_create_emits_session_gone_when_other_sessions_remain() {
        let td = env::temp_dir().join(format!("kmux-nocreate-gone-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  echo \"kmux_w1_p2\"\n  exit 0\nfi\nexit 0\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        let req = AttachReq {
            session: "kmux_w1_p1".to_string(),
            is_reconnect: true,
            no_create: true,
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(22, req).await;

        let f = tokio::time::timeout(Duration::from_secs(3), relay.pw.next())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(f.msg_type, MSG_ATTACH_ERR);
        let err: AttachErr = serde_json::from_slice(&f.payload).unwrap();
        assert_eq!(err.code, "session_gone");
        assert!(!err.retryable);
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn shutdown_nologin_suppresses_msg_exited() {
        let td = env::temp_dir().join(format!("kmux-shutdown-nologin-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let nologin = td.join("nologin");
        fs::write(&nologin, "System is going down\n").unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  exit 0\nfi\nexit 0\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        *relay.nologin_path.lock().unwrap() = nologin;
        let req = AttachReq {
            session: "kmux_sd_p1".to_string(),
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(31, req).await;

        let mut saw_shutdown = false;
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline {
            if let Ok(Some(f)) = tokio::time::timeout(Duration::from_millis(500), relay.pw.next()).await {
                assert_ne!(f.msg_type, proto::MSG_EXITED, "must not emit MSG_EXITED during host shutdown");
                if f.msg_type == MSG_ATTACH_ERR {
                    let err: AttachErr = serde_json::from_slice(&f.payload).unwrap();
                    assert_eq!(err.code, "host_shutting_down");
                    assert!(err.retryable);
                    saw_shutdown = true;
                    break;
                }
            }
        }
        assert!(saw_shutdown, "expected retryable host_shutting_down ATTACH_ERR");
        relay.detach_all();
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn mass_exit_burst_suppresses_msg_exited() {
        let td = env::temp_dir().join(format!("kmux-mass-exit-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  exit 0\nfi\nexit 0\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        *relay.nologin_path.lock().unwrap() = PathBuf::new();

        for sid in 41u32..=43u32 {
            let req = AttachReq {
                session: format!("kmux_burst_p{sid}"),
                cols: 80,
                rows: 24,
                ..Default::default()
            };
            Arc::clone(&relay).handle_attach(sid, req).await;
        }

        let mut err_sids: HashSet<u32> = HashSet::new();
        let deadline = Instant::now() + Duration::from_secs(4);
        while Instant::now() < deadline && err_sids.len() < 3 {
            if let Ok(Some(f)) = tokio::time::timeout(Duration::from_millis(500), relay.pw.next()).await {
                assert_ne!(f.msg_type, proto::MSG_EXITED, "burst exit must suppress MSG_EXITED");
                if f.msg_type == MSG_ATTACH_ERR {
                    let err: AttachErr = serde_json::from_slice(&f.payload).unwrap();
                    assert_eq!(err.code, "mass_exit");
                    assert!(err.retryable);
                    err_sids.insert(f.stream_id);
                }
            }
        }
        assert_eq!(err_sids.len(), 3, "all 3 simultaneous exits should get retryable mass_exit");
        relay.detach_all();
        let _ = fs::remove_dir_all(&td);
    }

    #[tokio::test]
    async fn missing_dir_emits_pty_warning_on_new_session() {
        let td = env::temp_dir().join(format!("kmux-missing-dir-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();
        let fake_zmx = td.join("zmx");
        fs::write(
            &fake_zmx,
            "#!/bin/sh\nif [ \"$1\" = \"list\" ]; then\n  exit 0\nfi\nsleep 2\n",
        )
        .unwrap();
        fs::set_permissions(&fake_zmx, fs::Permissions::from_mode(0o755)).unwrap();

        let relay = Relay::new_with_home(td.clone());
        *relay.zmx_bin.lock().unwrap() = fake_zmx.to_string_lossy().into_owned();
        let missing = td.join("does-not-exist-mount/project");
        let req = AttachReq {
            session: "kmux_md_p1".to_string(),
            dir: missing.to_string_lossy().into_owned(),
            cols: 80,
            rows: 24,
            ..Default::default()
        };
        Arc::clone(&relay).handle_attach(51, req).await;

        let mut saw_ok = false;
        let mut saw_warn = false;
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline && !saw_warn {
            if let Ok(Some(f)) = tokio::time::timeout(Duration::from_millis(500), relay.pw.next()).await {
                if f.msg_type == MSG_ATTACH_OK {
                    saw_ok = true;
                } else if f.msg_type == MSG_PTY_OUT {
                    let s = String::from_utf8_lossy(&f.payload);
                    if s.contains("directory unavailable:") && s.contains("does-not-exist-mount/project") {
                        saw_warn = true;
                    }
                }
            }
        }
        assert!(saw_ok);
        assert!(saw_warn, "expected PTY warning for unavailable directory");
        relay.detach_all();
        let _ = fs::remove_dir_all(&td);
    }
}

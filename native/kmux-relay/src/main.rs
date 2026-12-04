//! Stateless Rust single-tunnel multiplexer relay for `kitty-mux` (Path A).
//!
//! Runs over SSH stdin/stdout (`kmux-relay stdio`), multiplexing all Kitty pane streams
//! onto one SSH pipe while keeping `zmx` as the crash-isolated PTY owner per pane.

mod pane_vars;
mod proto;
mod pty;
mod rpc;

use pane_vars::{build_pane_vars_replay_seq, pane_vars_file_path};
use proto::{
    is_valid_session_name, is_valid_ws_id, read_frame_async, write_frame_async, AttachErr,
    AttachOk, AttachReq, FocusHint, Frame, Hello, HelloAck, PriorityWriter, RpcReq, RpcResp,
    INITIAL_STREAM_WINDOW, MAX_PTY_CHUNK, MAX_STREAM_WINDOW, MSG_ATTACH, MSG_ATTACH_ERR,
    MSG_ATTACH_OK, MSG_DETACH, MSG_FOCUS_HINT, MSG_HELLO, MSG_HELLO_ACK, MSG_PING, MSG_PONG,
    MSG_PTY_IN, MSG_PTY_OUT, MSG_RESIZE, MSG_RPC_REQ, MSG_RPC_RESP, MSG_SHUTDOWN,
    MSG_WINDOW_UPDATE, PROTO_VERSION,
};
use pty::{dup_slave_stdio, open_pty, pty_read, pty_write_all, set_pty_size};

use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::os::unix::io::{AsRawFd, OwnedFd};
use std::os::unix::net::UnixStream as StdUnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::unix::AsyncFd;
use tokio::io::{AsyncRead, AsyncWrite, AsyncWriteExt, BufReader, BufWriter};
use tokio::process::Command;
use tokio::sync::{mpsc, Notify, Semaphore};

const RELAY_VERSION: &str = env!("CARGO_PKG_VERSION");
const MAX_CONCURRENT_RPCS: usize = 16;

struct CreditState {
    credits: i64,
    closed: bool,
}

struct PaneStream {
    id: u32,
    session: String,
    master: Arc<AsyncFd<OwnedFd>>,
    child_pid: u32,
    in_tx: mpsc::Sender<Vec<u8>>,
    credit_state: Mutex<CreditState>,
    credit_notify: Notify,
    detached: AtomicBool,
    cancel_notify: Notify,
    read_done: Notify,
    read_finished: AtomicBool,
}

impl PaneStream {
    fn add_credits(&self, delta: u32) {
        if let Ok(mut g) = self.credit_state.lock() {
            if !g.closed {
                g.credits = (g.credits + delta as i64).min(MAX_STREAM_WINDOW);
                self.credit_notify.notify_one();
            }
        }
    }

    async fn wait_credit(&self, max_chunk: usize) -> Option<usize> {
        loop {
            let notified = self.credit_notify.notified();
            if let Ok(g) = self.credit_state.lock() {
                if g.closed {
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
            g.credits = (g.credits - n as i64).max(0);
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

pub(crate) struct Relay {
    pw: Arc<PriorityWriter>,
    pub(crate) home_dir: PathBuf,
    pub(crate) xdg_runtime: String,
    zmx_bin: Mutex<String>,
    ctl: Mutex<CtlLinkState>,
    streams: Mutex<HashMap<u32, Arc<PaneStream>>>,
    auto_alloc: Mutex<HashMap<String, String>>,
    rpc_sem: Arc<Semaphore>,
}

impl Relay {
    fn new() -> Arc<Self> {
        let home_dir = env::var("HOME")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/tmp"));
        Self::new_with_home(home_dir)
    }

    pub(crate) fn new_with_home(home_dir: PathBuf) -> Arc<Self> {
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

        let (eff_sess, exists, list_ok) =
            if req.is_reconnect && !req.session.is_empty() && self.zmx_session_socket_exists(&req.session) {
                // Zero-fork fast path for N-pane reconnect bursts: socket already exists on disk.
                (req.session.clone(), true, true)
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
                (s, ex, ok || ex)
            };
        let pv_path = pane_vars_file_path(&self.home_dir, &eff_sess);
        let replay_seq = if list_ok {
            if exists {
                build_pane_vars_replay_seq(&pv_path)
            } else {
                let _ = fs::remove_file(&pv_path);
                Vec::new()
            }
        } else {
            Vec::new()
        };

        let cols = if req.cols == 0 { 80 } else { req.cols };
        let rows = if req.rows == 0 { 24 } else { req.rows };
        let pair = match open_pty(cols, rows) {
            Ok(p) => p,
            Err(e) => {
                self.send_attach_err(stream_id, "pty_error", &e.to_string(), true);
                return;
            }
        };

        let (stdin_s, stdout_s, stderr_s) = match dup_slave_stdio(&pair.slave) {
            Ok(s) => s,
            Err(e) => {
                self.send_attach_err(stream_id, "pty_dup_error", &e.to_string(), true);
                return;
            }
        };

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
        if !exists {
            if !req.exec_cmd.is_empty() {
                args.extend([
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    r#"eval "$1""#.to_string(),
                    "_".to_string(),
                    req.exec_cmd.clone(),
                ]);
            } else if !req.resurrect_cmd.is_empty() {
                args.extend([
                    "/bin/sh".to_string(),
                    "-c".to_string(),
                    r#"eval "$1"; exec "${SHELL:-/bin/sh}" -l"#.to_string(),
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

        let mut std_cmd = std::process::Command::new(&zmx_bin);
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

        let mut child = match Command::from(std_cmd).spawn() {
            Ok(c) => c,
            Err(e) => {
                self.send_attach_err(stream_id, "spawn_error", &e.to_string(), true);
                return;
            }
        };
        // Drop slave fd in parent immediately so master gets EOF/EIO when child exits
        drop(pair.slave);

        let child_pid = child.id().unwrap_or(0);
        let (in_tx, mut in_rx) = mpsc::channel::<Vec<u8>>(64);
        let ps = Arc::new(PaneStream {
            id: stream_id,
            session: eff_sess.clone(),
            master: Arc::new(pair.master),
            child_pid,
            in_tx,
            credit_state: Mutex::new(CreditState {
                credits: INITIAL_STREAM_WINDOW,
                closed: false,
            }),
            credit_notify: Notify::new(),
            detached: AtomicBool::new(false),
            cancel_notify: Notify::new(),
            read_done: Notify::new(),
            read_finished: AtomicBool::new(false),
        });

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
        let zmx_bin_wait = zmx_bin.clone();
        tokio::spawn(async move {
            let (code, killed_by_signal) = match child.wait().await {
                Ok(st) => match st.code() {
                    Some(c) => (c, false),
                    None => (st.signal().map(|s| 128 + s).unwrap_or(1), true),
                },
                Err(_) => (1, false),
            };
            if !ps_wait.read_finished.load(Ordering::SeqCst) {
                let _ = tokio::time::timeout(
                    Duration::from_millis(150),
                    ps_wait.read_done.notified(),
                )
                .await;
            }
            let was_detached = ps_wait.detached.load(Ordering::SeqCst);
            ps_wait.close_io();
            {
                let mut g = relay_wait.streams.lock().unwrap_or_else(|e| e.into_inner());
                if let Some(cur) = g.get(&ps_wait.id) {
                    if Arc::ptr_eq(cur, &ps_wait) {
                        g.remove(&ps_wait.id);
                    }
                }
            }
            if !was_detached {
                let still_alive = relay_wait
                    .is_zmx_session_alive(&zmx_bin_wait, &ps_wait.session, code)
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
                    relay_wait
                        .pw
                        .enqueue_control(Frame::exited(ps_wait.id, code, ""));
                }
            }
        });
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
                                "session_cwds".to_string(),
                                "zmx".to_string(),
                                "pane_vars".to_string(),
                            ],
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
}

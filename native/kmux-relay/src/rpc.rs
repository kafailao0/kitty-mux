//! Control-plane RPC handlers for `kmux-relay` (Milestone 2).
//!
//! Hybrid design:
//! - Generic bounded `exec` RPC for arbitrary control-plane commands (`remote_helper.py`, plugins).
//! - Native Rust fast-paths for hot polling & state ops (`metrics`, `session_cwds`, `zmx_list`,
//!   `zmx_kill`, `persist_pane_vars`) with zero `sh`/`awk`/`python3` fork churn.

use crate::pane_vars::persist_pane_vars_batch;
use crate::proto::{is_valid_session_name, RpcReq, RpcResp};
use crate::Relay;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::env;
use std::ffi::CString;
use std::fs;
use std::io;
use std::os::unix::fs::FileTypeExt;
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWriteExt};
use tokio::process::Command;

const DEFAULT_EXEC_TIMEOUT_MS: u64 = 5_000;
const MIN_EXEC_TIMEOUT_MS: u64 = 100;
const MAX_EXEC_TIMEOUT_MS: u64 = 60_000;
const DEFAULT_MAX_OUTPUT: usize = 512 * 1024;
const HARD_MAX_OUTPUT: usize = 768 * 1024;
const MAX_ENV_PATTERNS: usize = 32;
const MAX_ENV_PATTERN_LEN: usize = 128;
const MAX_ENV_NAME_LEN: usize = 128;
const MAX_ENV_VARS: usize = 16;
const MAX_ENV_VAL_LEN: usize = 512;

const SHELLS: &[&str] = &[
    "sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "ash", "nu", "elvish", "xonsh",
    "pwsh",
];

pub async fn dispatch_rpc(relay: Arc<Relay>, req: RpcReq) -> RpcResp {
    let id = req.id;
    let method = req.method.as_str();
    let res = match method {
        "exec" => handle_exec(&relay, &req.params, req.timeout_ms).await,
        "metrics" => handle_metrics(&relay, &req.params).await,
        "session_cwds" => handle_session_cwds(&relay).await,
        "zmx_list" => handle_zmx_list(&relay, req.timeout_ms).await,
        "zmx_kill" => handle_zmx_kill(&relay, &req.params, req.timeout_ms).await,
        "persist_pane_vars" => handle_persist_pane_vars(&relay, &req.params).await,
        "relay_stats" => Ok(relay.snapshot_stats()),
        other => Err(format!("unknown rpc method: {other}")),
    };
    match res {
        Ok(val) => RpcResp {
            id,
            ok: true,
            result: Some(val),
            error: String::new(),
        },
        Err(err) => RpcResp {
            id,
            ok: false,
            result: None,
            error: err,
        },
    }
}

fn augmented_path(home_dir: &Path) -> String {
    let base = env::var("PATH").unwrap_or_default();
    let home_local = home_dir.join(".local/bin").to_string_lossy().into_owned();
    let mut parts: Vec<String> = Vec::new();
    for p in [
        home_local,
        "/usr/local/bin".to_string(),
        "/opt/homebrew/bin".to_string(),
    ] {
        if !base.split(':').any(|x| x == p) {
            parts.push(p);
        }
    }
    if !base.is_empty() {
        parts.push(base);
    }
    parts.join(":")
}

async fn read_bounded<R: AsyncRead + Unpin>(mut reader: R, limit: usize) -> (Vec<u8>, bool) {
    let mut out = Vec::new();
    let mut truncated = false;
    let mut buf = [0u8; 8192];
    loop {
        match reader.read(&mut buf).await {
            Ok(0) | Err(_) => break,
            Ok(n) => {
                if out.len() < limit {
                    let take = n.min(limit - out.len());
                    out.extend_from_slice(&buf[..take]);
                    if take < n {
                        truncated = true;
                    }
                } else {
                    truncated = true;
                }
            }
        }
    }
    (out, truncated)
}

async fn handle_exec(relay: &Relay, params: &Value, req_timeout_ms: u64) -> Result<Value, String> {
    let timeout_ms = params
        .get("timeout_ms")
        .and_then(|v| v.as_u64())
        .filter(|&v| v > 0)
        .or_else(|| (req_timeout_ms > 0).then_some(req_timeout_ms))
        .unwrap_or(DEFAULT_EXEC_TIMEOUT_MS)
        .clamp(MIN_EXEC_TIMEOUT_MS, MAX_EXEC_TIMEOUT_MS);

    let max_output = params
        .get("max_output")
        .and_then(|v| v.as_u64())
        .map(|v| (v as usize).clamp(4096, HARD_MAX_OUTPUT))
        .unwrap_or(DEFAULT_MAX_OUTPUT);

    let mut cmd = if let Some(arr) = params.get("argv").and_then(|v| v.as_array()) {
        let argv: Vec<String> = arr
            .iter()
            .filter_map(|v| v.as_str().map(|s| s.to_string()))
            .collect();
        if argv.is_empty() || argv[0].is_empty() {
            return Err("empty argv".to_string());
        }
        let mut c = Command::new(&argv[0]);
        if argv.len() > 1 {
            c.args(&argv[1..]);
        }
        c
    } else if let Some(sh_cmd) = params.get("cmd").and_then(|v| v.as_str()) {
        if sh_cmd.is_empty() {
            return Err("empty cmd".to_string());
        }
        let mut c = Command::new("/bin/sh");
        c.args(["-c", sh_cmd]);
        c
    } else {
        return Err("exec requires 'argv' or 'cmd'".to_string());
    };

    let stdin_data = params
        .get("stdin")
        .and_then(|v| v.as_str())
        .map(|s| s.as_bytes().to_vec());

    cmd.env("PATH", augmented_path(&relay.home_dir));
    if !relay.xdg_runtime.is_empty() && env::var_os("XDG_RUNTIME_DIR").is_none() {
        cmd.env("XDG_RUNTIME_DIR", &relay.xdg_runtime);
    }
    cmd.stdin(if stdin_data.is_some() {
        Stdio::piped()
    } else {
        Stdio::null()
    });
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    cmd.kill_on_drop(true);

    let mut child = cmd.spawn().map_err(|e| format!("spawn failed: {e}"))?;

    if let Some(bytes) = stdin_data {
        if let Some(mut child_in) = child.stdin.take() {
            tokio::spawn(async move {
                let _ = child_in.write_all(&bytes).await;
                let _ = child_in.shutdown().await;
            });
        }
    }

    let out_task = child
        .stdout
        .take()
        .map(|r| tokio::spawn(read_bounded(r, max_output)));
    let err_task = child
        .stderr
        .take()
        .map(|r| tokio::spawn(read_bounded(r, max_output / 4)));

    let wait_res = tokio::time::timeout(Duration::from_millis(timeout_ms), child.wait()).await;
    let (exit_code, timed_out) = match wait_res {
        Ok(Ok(st)) => (st.code().unwrap_or(1), false),
        Ok(Err(e)) => return Err(format!("wait failed: {e}")),
        Err(_) => {
            let _ = child.kill().await;
            let _ = child.wait().await;
            (124, true)
        }
    };

    let (stdout_b, out_trunc) = match out_task {
        Some(t) => tokio::time::timeout(Duration::from_millis(300), t)
            .await
            .ok()
            .and_then(|r| r.ok())
            .unwrap_or_default(),
        None => (Vec::new(), false),
    };
    let (stderr_b, err_trunc) = match err_task {
        Some(t) => tokio::time::timeout(Duration::from_millis(300), t)
            .await
            .ok()
            .and_then(|r| r.ok())
            .unwrap_or_default(),
        None => (Vec::new(), false),
    };

    Ok(json!({
        "exit_code": exit_code,
        "stdout": String::from_utf8_lossy(&stdout_b),
        "stderr": String::from_utf8_lossy(&stderr_b),
        "timed_out": timed_out,
        "truncated": out_trunc || err_trunc,
    }))
}

pub(crate) async fn run_zmx_list_raw(relay: &Relay, timeout_ms: u64) -> Result<(i32, String), String> {
    let zmx_bin = relay.get_zmx_bin();
    if zmx_bin.is_empty() {
        return Ok((127, String::new()));
    }
    let mut cmd = Command::new(&zmx_bin);
    cmd.arg("list");
    relay.apply_zmx_env(&mut cmd, &[]);
    cmd.stdin(Stdio::null());
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::null());
    cmd.kill_on_drop(true);
    let dur = Duration::from_millis(timeout_ms.clamp(200, 10_000));
    let out = tokio::time::timeout(dur, cmd.output())
        .await
        .map_err(|_| "zmx list timed out".to_string())?
        .map_err(|e| format!("zmx list failed: {e}"))?;
    Ok((
        out.status.code().unwrap_or(1),
        String::from_utf8_lossy(&out.stdout).into_owned(),
    ))
}

async fn handle_zmx_list(relay: &Relay, req_timeout_ms: u64) -> Result<Value, String> {
    let tms = if req_timeout_ms > 0 {
        req_timeout_ms
    } else {
        2_000
    };
    let (rc, stdout) = run_zmx_list_raw(relay, tms).await?;
    Ok(json!({
        "exit_code": rc,
        "stdout": stdout,
    }))
}

async fn handle_zmx_kill(
    relay: &Relay,
    params: &Value,
    req_timeout_ms: u64,
) -> Result<Value, String> {
    let zmx_bin = relay.get_zmx_bin();
    if zmx_bin.is_empty() {
        return Err("zmx not found".to_string());
    }
    let arr = params
        .get("sessions")
        .and_then(|v| v.as_array())
        .ok_or_else(|| "missing sessions array".to_string())?;
    let mut clean: Vec<String> = Vec::new();
    for v in arr {
        if let Some(s) = v.as_str() {
            let t = s.trim();
            if t.is_empty() {
                continue;
            }
            if !is_valid_session_name(t) {
                return Err(format!("invalid session name: {t:?}"));
            }
            clean.push(t.to_string());
        }
    }
    if clean.is_empty() {
        return Ok(json!({"exit_code": 0, "stdout": "", "stderr": ""}));
    }
    let mut cmd = Command::new(&zmx_bin);
    cmd.args(["kill", "--force"]);
    cmd.args(&clean);
    relay.apply_zmx_env(&mut cmd, &[]);
    cmd.stdin(Stdio::null());
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    cmd.kill_on_drop(true);
    let dur = Duration::from_millis(
        if req_timeout_ms > 0 {
            req_timeout_ms
        } else {
            4_000
        }
        .clamp(200, 15_000),
    );
    let out = tokio::time::timeout(dur, cmd.output())
        .await
        .map_err(|_| "zmx kill timed out".to_string())?
        .map_err(|e| format!("zmx kill failed: {e}"))?;
    Ok(json!({
        "exit_code": out.status.code().unwrap_or(1),
        "stdout": String::from_utf8_lossy(&out.stdout),
        "stderr": String::from_utf8_lossy(&out.stderr),
    }))
}

async fn handle_persist_pane_vars(relay: &Relay, params: &Value) -> Result<Value, String> {
    let raw_batch = params
        .get("batch")
        .and_then(|v| v.as_object())
        .ok_or_else(|| "missing batch object".to_string())?;
    let mut batch: HashMap<String, HashMap<String, String>> = HashMap::new();
    for (sess, obj) in raw_batch {
        if let Some(map) = obj.as_object() {
            let mut inner = HashMap::new();
            for (k, v) in map {
                if let Some(s) = v.as_str() {
                    inner.insert(k.clone(), s.to_string());
                }
            }
            batch.insert(sess.clone(), inner);
        }
    }
    let home = relay.home_dir.clone();
    let updated = tokio::task::spawn_blocking(move || persist_pane_vars_batch(&home, &batch))
        .await
        .map_err(|e| format!("persist task failed: {e}"))?;
    Ok(json!({"updated": updated}))
}

// --- Native Linux telemetry & CWD collection ---

pub(crate) fn parse_zmx_pid_pairs(stdout: &str) -> Vec<(u32, String)> {
    let mut pairs = Vec::new();
    for line in stdout.lines() {
        let mut sess = "";
        let mut pid: u32 = 0;
        for tok in line.split_whitespace() {
            if let Some(v) = tok
                .strip_prefix("name=")
                .or_else(|| tok.strip_prefix("session_name="))
            {
                sess = v;
            } else if let Some(v) = tok.strip_prefix("pid=") {
                pid = v.parse::<u32>().unwrap_or(0);
            }
        }
        if !sess.is_empty() && pid > 0 {
            pairs.push((pid, sess.to_string()));
        }
    }
    pairs
}

fn read_fuse_mountpoints(mounts_path: &Path) -> Vec<String> {
    let Ok(raw) = fs::read_to_string(mounts_path) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for line in raw.lines() {
        let mut it = line.split_whitespace();
        let _dev = it.next();
        let Some(raw_mp) = it.next() else { continue };
        let Some(fstype) = it.next() else { continue };
        if fstype != "fuse" && !fstype.starts_with("fuse.") {
            continue;
        }
        let mp = raw_mp
            .replace("\\040", " ")
            .replace("\\011", "\t")
            .replace("\\134", "\\")
            .trim_end_matches('/')
            .to_string();
        if !mp.is_empty() && mp.starts_with('/') && seen.insert(mp.clone()) {
            out.push(mp);
        }
    }
    out
}

fn resolve_detached_fuse_cwd(cwd: &str, fuse_mounts: &mut Option<Vec<String>>) -> String {
    if !cwd.starts_with('/') || cwd.ends_with(" (deleted)") {
        return cwd.to_string();
    }
    if Path::new(cwd).is_dir() {
        return cwd.to_string();
    }
    let mounts = fuse_mounts.get_or_insert_with(|| {
        let p = env::var("KMUX_PROC_MOUNTS")
            .ok()
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/proc/mounts"));
        read_fuse_mountpoints(&p)
    });
    for mp in mounts.iter() {
        let cand = format!("{mp}{cwd}");
        if Path::new(&cand).is_dir() {
            return cand;
        }
    }
    cwd.to_string()
}

fn read_proc_cwd(pid: u32, fuse_mounts: &mut Option<Vec<String>>) -> Option<String> {
    let raw = fs::read_link(format!("/proc/{pid}/cwd")).ok()?;
    let s = raw.to_string_lossy();
    if !s.starts_with('/') {
        return None;
    }
    Some(resolve_detached_fuse_cwd(&s, fuse_mounts))
}

fn fallback_proc_zmx_pairs() -> Vec<(u32, String)> {
    let mut out = Vec::new();
    let Ok(rd) = fs::read_dir("/proc") else {
        return out;
    };
    for ent in rd.flatten() {
        let name = ent.file_name();
        let Some(ns) = name.to_str() else { continue };
        let Ok(pid) = ns.parse::<u32>() else { continue };
        let Ok(bytes) = fs::read(format!("/proc/{pid}/environ")) else {
            continue;
        };
        for part in bytes.split(|&b| b == 0) {
            if let Some(val) = part.strip_prefix(b"ZMX_SESSION=") {
                if !val.is_empty() {
                    let s = String::from_utf8_lossy(val).into_owned();
                    out.push((pid, s));
                    break;
                }
            }
        }
    }
    out
}

fn read_proc_stat(pid: u32) -> Option<(u32, i32, i32)> {
    let raw = fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let rp = raw.rfind(')')?;
    let rest = raw.get(rp + 2..)?;
    let mut f = rest.split_whitespace();
    let _state = f.next()?;
    let ppid = f.next()?.parse::<u32>().ok()?;
    let pgrp = f.next()?.parse::<i32>().ok()?;
    let _session = f.next()?;
    let _tty_nr = f.next()?;
    let tpgid = f.next()?.parse::<i32>().ok()?;
    Some((ppid, pgrp, tpgid))
}

fn read_proc_comm(pid: u32) -> String {
    fs::read_to_string(format!("/proc/{pid}/comm"))
        .map(|s| s.trim().to_string())
        .unwrap_or_default()
}

fn read_proc_argv(pid: u32) -> Vec<String> {
    let Ok(bytes) = fs::read(format!("/proc/{pid}/cmdline")) else {
        return Vec::new();
    };
    bytes
        .split(|&b| b == 0)
        .filter(|p| !p.is_empty())
        .map(|p| String::from_utf8_lossy(p).into_owned())
        .collect()
}

fn basename_lower(raw: &str) -> String {
    let stripped = raw.trim_start_matches('-');
    Path::new(stripped)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or(stripped)
        .to_ascii_lowercase()
}

fn select_fg_pid_for_pgrp(
    spid: u32,
    tpgid: i32,
    procs: &HashMap<u32, (u32, i32, i32)>,
) -> Option<u32> {
    let cands: Vec<u32> = procs
        .iter()
        .filter_map(|(&pid, &(_pp, pg, _tg))| (pg == tpgid && pid != spid).then_some(pid))
        .collect();
    if cands.is_empty() {
        return None;
    }
    if let Some(d) = cands
        .iter()
        .copied()
        .filter(|&pid| procs.get(&pid).map(|r| r.0) == Some(spid))
        .min()
    {
        return Some(d);
    }
    if cands.contains(&(tpgid as u32)) {
        return Some(tpgid as u32);
    }
    cands.into_iter().min()
}

fn is_valid_env_name(name: &str) -> bool {
    let bytes = name.as_bytes();
    if bytes.is_empty() || bytes.len() > MAX_ENV_NAME_LEN {
        return false;
    }
    (bytes[0].is_ascii_alphabetic() || bytes[0] == b'_')
        && bytes[1..].iter().all(|&b| b.is_ascii_alphanumeric() || b == b'_')
}

fn has_env_control_chars(val: &str) -> bool {
    val.chars().any(|ch| {
        let o = ch as u32;
        o < 0x20 || (0x7F..=0x9F).contains(&o) || ch == '\u{2028}' || ch == '\u{2029}'
    })
}

fn parse_env_patterns(params: &Value) -> Vec<String> {
    let Some(arr) = params.get("env_patterns").and_then(|v| v.as_array()) else {
        return Vec::new();
    };
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in arr {
        let Some(raw) = item.as_str() else { continue };
        let pat = raw.trim();
        if pat.is_empty() || pat.len() > MAX_ENV_PATTERN_LEN || !seen.insert(pat.to_string()) {
            continue;
        }
        if pat
            .bytes()
            .any(|b| b <= 0x20 || b >= 0x7F || b == b'=')
        {
            continue;
        }
        out.push(pat.to_string());
        if out.len() >= MAX_ENV_PATTERNS {
            break;
        }
    }
    out
}

/// Match an ASCII glob pattern (`*`, `?`, `[...]`, `[!...]`) against ASCII `text` in O(P*T) time,
/// matching Python `fnmatch.fnmatchcase` semantics (unclosed `[` matches literal `[`).
fn glob_match(pattern: &[u8], text: &[u8]) -> bool {
    let mut pi = 0usize;
    let mut ti = 0usize;
    let mut star_pi: Option<usize> = None;
    let mut star_ti = 0usize;

    while ti < text.len() {
        if pi < pattern.len() {
            match pattern[pi] {
                b'*' => {
                    star_pi = Some(pi);
                    star_ti = ti;
                    pi += 1;
                    continue;
                }
                b'?' => {
                    pi += 1;
                    ti += 1;
                    continue;
                }
                b'[' => {
                    let mut j = pi + 1;
                    let neg = j < pattern.len() && pattern[j] == b'!';
                    if neg {
                        j += 1;
                    }
                    if j < pattern.len() && pattern[j] == b']' {
                        j += 1;
                    }
                    while j < pattern.len() && pattern[j] != b']' {
                        j += 1;
                    }
                    if j < pattern.len() {
                        let start = pi + 1 + usize::from(neg);
                        let class = &pattern[start..j];
                        let ch = text[ti];
                        let mut matched = false;
                        let mut k = 0usize;
                        while k < class.len() {
                            if k + 2 < class.len() && class[k + 1] == b'-' {
                                if class[k] <= ch && ch <= class[k + 2] {
                                    matched = true;
                                }
                                k += 3;
                            } else {
                                if class[k] == ch {
                                    matched = true;
                                }
                                k += 1;
                            }
                        }
                        if matched ^ neg {
                            pi = j + 1;
                            ti += 1;
                            continue;
                        }
                    } else if text[ti] == b'[' {
                        pi += 1;
                        ti += 1;
                        continue;
                    }
                }
                pb if pb == text[ti] => {
                    pi += 1;
                    ti += 1;
                    continue;
                }
                _ => {}
            }
        }
        if let Some(sp) = star_pi {
            star_ti += 1;
            ti = star_ti;
            pi = sp + 1;
        } else {
            return false;
        }
    }
    while pi < pattern.len() && pattern[pi] == b'*' {
        pi += 1;
    }
    pi == pattern.len()
}

fn parse_proc_environ_bytes(bytes: &[u8], patterns: &[String]) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    if patterns.is_empty() {
        return out;
    }
    for entry in bytes.split(|&b| b == 0) {
        let Some(eq) = entry.iter().position(|&b| b == b'=') else {
            continue;
        };
        let Ok(key) = std::str::from_utf8(&entry[..eq]) else {
            continue;
        };
        if !is_valid_env_name(key) {
            continue;
        }
        if !patterns
            .iter()
            .any(|p| glob_match(p.as_bytes(), key.as_bytes()))
        {
            continue;
        }
        let val = String::from_utf8_lossy(&entry[eq + 1..]).into_owned();
        if val.len() <= MAX_ENV_VAL_LEN && !has_env_control_chars(&val) {
            out.insert(key.to_string(), val);
        }
    }
    out
}

fn diff_env_maps(
    fg_env: BTreeMap<String, String>,
    base_env: Option<&BTreeMap<String, String>>,
    require_base: bool,
) -> Map<String, Value> {
    let mut out = Map::new();
    if fg_env.is_empty() {
        return out;
    }
    if base_env.is_none() && require_base {
        return out;
    }
    for (k, v) in fg_env {
        let same = base_env
            .and_then(|b| b.get(&k))
            .map(|bv| bv == &v)
            .unwrap_or(false);
        if !same {
            out.insert(k, Value::String(v));
            if out.len() >= MAX_ENV_VARS {
                break;
            }
        }
    }
    out
}

fn collect_proc_diff_env(
    fg_pid: u32,
    base_pid: u32,
    patterns: &[String],
    require_base: bool,
) -> Map<String, Value> {
    if patterns.is_empty() {
        return Map::new();
    }
    let Ok(fg_bytes) = fs::read(format!("/proc/{fg_pid}/environ")) else {
        return Map::new();
    };
    let fg_env = parse_proc_environ_bytes(&fg_bytes, patterns);
    if fg_env.is_empty() {
        return Map::new();
    }
    let base_env = if base_pid > 1 {
        fs::read(format!("/proc/{base_pid}/environ"))
            .ok()
            .map(|b| parse_proc_environ_bytes(&b, patterns))
    } else {
        None
    };
    diff_env_maps(fg_env, base_env.as_ref(), require_base)
}

fn collect_metrics_blocking(
    home_dir: &Path,
    xdg_runtime: &str,
    zmx_pairs: Vec<(u32, String)>,
    has_zmx: bool,
    ctl_ok: bool,
    env_patterns: &[String],
) -> String {
    let mut lines: Vec<String> = Vec::with_capacity(64);

    // 1. CPU jiffies (/proc/stat)
    if let Ok(stat) = fs::read_to_string("/proc/stat") {
        if let Some(first) = stat.lines().next() {
            let nums: Vec<u64> = first
                .split_whitespace()
                .skip(1)
                .filter_map(|t| t.parse::<u64>().ok())
                .collect();
            if nums.len() >= 5 {
                let total: u64 = nums.iter().sum();
                let idle = nums[3].saturating_add(nums[4]);
                lines.push(format!("STAT {total} {idle}"));
            }
        }
    }

    // 2. Load average (/proc/loadavg)
    if let Ok(la) = fs::read_to_string("/proc/loadavg") {
        if let Some(l1) = la.split_whitespace().next() {
            lines.push(format!("LOAD {l1}"));
        }
    }

    // 3. CPU count
    let ncpu = unsafe { libc::sysconf(libc::_SC_NPROCESSORS_ONLN) }.max(1);
    lines.push(format!("NCPU {ncpu}"));

    // 4. Memory (/proc/meminfo)
    if let Ok(mi) = fs::read_to_string("/proc/meminfo") {
        let mut total_kb: u64 = 0;
        let mut avail_kb: u64 = 0;
        for line in mi.lines() {
            if let Some(rest) = line.strip_prefix("MemTotal:") {
                total_kb = rest
                    .split_whitespace()
                    .next()
                    .and_then(|v| v.parse().ok())
                    .unwrap_or(0);
            } else if let Some(rest) = line.strip_prefix("MemAvailable:") {
                avail_kb = rest
                    .split_whitespace()
                    .next()
                    .and_then(|v| v.parse().ok())
                    .unwrap_or(0);
            }
            if total_kb > 0 && avail_kb > 0 {
                break;
            }
        }
        if total_kb > 0 {
            let used = total_kb.saturating_sub(avail_kb);
            let pct = ((used.saturating_mul(100)) / total_kb).min(100);
            lines.push(format!("MEM {pct}"));
        }
    }

    // 5. Root disk usage (statvfs("/"))
    if let Ok(c_root) = CString::new("/") {
        let mut svfs: libc::statvfs = unsafe { std::mem::zeroed() };
        if unsafe { libc::statvfs(c_root.as_ptr(), &mut svfs) } == 0 && svfs.f_blocks > 0 {
            let used = (svfs.f_blocks as u128).saturating_sub(svfs.f_bfree as u128);
            let non_root_total = used.saturating_add(svfs.f_bavail as u128);
            if non_root_total > 0 {
                // Match GNU df rounding (ceiling to integer percent)
                let pct = ((used.saturating_mul(100) + non_root_total - 1) / non_root_total).min(100);
                lines.push(format!("DISK {pct}"));
            }
        }
    }

    // 6. OS ID (/etc/os-release)
    let mut os_id = String::new();
    if let Ok(osr) = fs::read_to_string("/etc/os-release") {
        for line in osr.lines() {
            if let Some(rest) = line.strip_prefix("ID=") {
                os_id = rest
                    .chars()
                    .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '_' | '-'))
                    .collect::<String>()
                    .to_ascii_lowercase();
                break;
            }
        }
    }
    if os_id.is_empty() {
        os_id = env::consts::OS.to_ascii_lowercase();
    }
    if !os_id.is_empty() {
        lines.push(format!("OS {os_id}"));
    }

    // 7. Session CWDs & foreground commands
    let pairs = if has_zmx {
        zmx_pairs
    } else {
        fallback_proc_zmx_pairs()
    };
    let mut fuse_mounts: Option<Vec<String>> = None;
    for &(pid, ref sess) in &pairs {
        if let Some(cwd) = read_proc_cwd(pid, &mut fuse_mounts) {
            lines.push(format!("SESS_CWD {pid} {sess} {cwd}"));
        }
    }

    if has_zmx && !pairs.is_empty() {
        let mut procs: HashMap<u32, (u32, i32, i32)> = HashMap::new();
        if let Ok(rd) = fs::read_dir("/proc") {
            for ent in rd.flatten() {
                if let Some(ns) = ent.file_name().to_str() {
                    if let Ok(pid) = ns.parse::<u32>() {
                        if let Some(st) = read_proc_stat(pid) {
                            procs.insert(pid, st);
                        }
                    }
                }
            }
        }

        for &(spid, ref sess) in &pairs {
            let Some(&(sppid, spgrp, tpgid)) = procs.get(&spid) else {
                continue;
            };
            if tpgid <= 0 || tpgid == spgrp || tpgid == spid as i32 {
                let s_comm = read_proc_comm(spid);
                let s_argv = read_proc_argv(spid);
                let base = basename_lower(s_argv.first().map(|s| s.as_str()).unwrap_or(&s_comm));
                if (!s_comm.is_empty() || !s_argv.is_empty()) && !SHELLS.contains(&base.as_str()) {
                    let mut obj = Map::new();
                    obj.insert("comm".to_string(), Value::String(s_comm));
                    obj.insert("argv".to_string(), json!(s_argv));
                    let s_env = collect_proc_diff_env(spid, sppid, env_patterns, false);
                    if !s_env.is_empty() {
                        obj.insert("env".to_string(), Value::Object(s_env));
                    }
                    lines.push(format!("SESS_CMD_JSON {sess} {}", Value::Object(obj)));
                    continue;
                }
                if tpgid <= 0 {
                    lines.push(format!("SESS_IDLE {sess}"));
                    continue;
                }
                // Non-interactive wrapper shells (e.g. `/bin/sh -c 'eval "$1"; ...'` used during
                // workspace resurrection) run child commands in the same pgrp (tpgid == spgrp).
                // Fall through to inspect foreground pgrp descendants rather than falsely emitting SESS_IDLE.
            }
            let Some(fg_pid) = select_fg_pid_for_pgrp(spid, tpgid, &procs) else {
                lines.push(format!("SESS_IDLE {sess}"));
                continue;
            };
            let comm = read_proc_comm(fg_pid);
            let argv = read_proc_argv(fg_pid);
            let mut chain: Vec<Value> = Vec::new();
            let mut cur = fg_pid;
            let mut seen: HashSet<u32> = HashSet::from([fg_pid, spid]);
            for _ in 0..32 {
                let Some(&(pp, _, _)) = procs.get(&cur) else {
                    break;
                };
                if pp <= 1 || !seen.insert(pp) || !procs.contains_key(&pp) {
                    break;
                }
                let ac = read_proc_comm(pp);
                let aa = read_proc_argv(pp);
                if !ac.is_empty() || !aa.is_empty() {
                    chain.push(json!([ac, aa]));
                }
                cur = pp;
            }
            if !comm.is_empty() || !argv.is_empty() {
                let mut obj = Map::new();
                obj.insert("comm".to_string(), Value::String(comm));
                obj.insert("argv".to_string(), json!(argv));
                if !chain.is_empty() {
                    obj.insert("chain".to_string(), Value::Array(chain));
                }
                let f_env = collect_proc_diff_env(fg_pid, spid, env_patterns, true);
                if !f_env.is_empty() {
                    obj.insert("env".to_string(), Value::Object(f_env));
                }
                lines.push(format!("SESS_CMD_JSON {sess} {}", Value::Object(obj)));
            } else {
                lines.push(format!("SESS_IDLE {sess}"));
            }
        }
    }

    // 8. Workspace owners (~/.local/state/kitty-mux/workspaces/*.json)
    let ws_dir = home_dir.join(".local/state/kitty-mux/workspaces");
    if ws_dir.is_dir() {
        let mut owners = Map::new();
        if let Ok(rd) = fs::read_dir(&ws_dir) {
            for ent in rd.flatten() {
                let p = ent.path();
                if p.extension().and_then(|e| e.to_str()) != Some("json") {
                    continue;
                }
                if let Ok(raw) = fs::read_to_string(&p) {
                    if let Ok(Value::Object(j)) = serde_json::from_str::<Value>(&raw) {
                        if let Some(id) = j.get("id").and_then(|v| v.as_str()) {
                            if !id.is_empty() {
                                owners.insert(
                                    id.to_string(),
                                    json!({
                                        "owner_client_id": j.get("owner_client_id").and_then(|v| v.as_str()).unwrap_or(""),
                                        "owner_host": j.get("owner_host").and_then(|v| v.as_str()).unwrap_or(""),
                                        "name": j.get("name").and_then(|v| v.as_str()).unwrap_or(""),
                                        "generation": j.get("generation").and_then(|v| v.as_i64()).unwrap_or(0),
                                    }),
                                );
                            }
                        }
                    }
                }
            }
        }
        lines.push(format!("WS_OWNERS {}", Value::Object(owners)));
    }

    // 9. Remote per-host config (~/.config/kitty-mux/host.toml)
    let host_cfg_path = env::var_os("XDG_CONFIG_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home_dir.join(".config"))
        .join("kitty-mux/host.toml");
    match fs::metadata(&host_cfg_path) {
        Ok(meta) if meta.is_file() && meta.len() <= MAX_HOST_CFG_BYTES => {
            if let Ok(bytes) = fs::read(&host_cfg_path) {
                if bytes.len() as u64 <= MAX_HOST_CFG_BYTES {
                    lines.push(format!("HOST_CFG_B64 {}", encode_base64(&bytes)));
                }
            }
        }
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            lines.push("HOST_CFG_ABSENT 1".to_string());
        }
        _ => {}
    }

    // 10. kmux-ctl socket health
    let _ = xdg_runtime;
    lines.push(format!("CTL_SOCK {}", if ctl_ok { 1 } else { 0 }));

    lines.join("\n")
}

const MAX_HOST_CFG_BYTES: u64 = 32 * 1024;

fn encode_base64(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(((input.len() + 2) / 3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((n >> 18) & 0x3f) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3f) as usize] as char);
        out.push(if chunk.len() > 1 { TABLE[((n >> 6) & 0x3f) as usize] as char } else { '=' });
        out.push(if chunk.len() > 2 { TABLE[(n & 0x3f) as usize] as char } else { '=' });
    }
    out
}

fn is_socket_path(p: &Path) -> bool {
    fs::metadata(p)
        .map(|m| m.file_type().is_socket())
        .unwrap_or(false)
}

fn check_ctl_sock_health(relay: &Relay) -> bool {
    let home_sock = relay.home_dir.join(".local/state/kitty-mux/ctl/kmux-ctl.sock");
    let run_ok = if relay.xdg_runtime.is_empty() {
        true
    } else {
        let rdir = Path::new(&relay.xdg_runtime);
        if !rdir.is_dir() {
            true
        } else {
            is_socket_path(&rdir.join("kmux-ctl.sock"))
        }
    };
    is_socket_path(&home_sock) && run_ok
}

async fn handle_metrics(relay: &Arc<Relay>, params: &Value) -> Result<Value, String> {
    let env_patterns = parse_env_patterns(params);
    let zmx_bin = relay.get_zmx_bin();
    let (has_zmx, zmx_pairs) = if !zmx_bin.is_empty() {
        match run_zmx_list_raw(relay, 1_500).await {
            Ok((0, out)) => (true, parse_zmx_pid_pairs(&out)),
            _ => (true, Vec::new()),
        }
    } else {
        (false, Vec::new())
    };

    let mut ctl_ok = check_ctl_sock_health(relay);
    if !ctl_ok {
        // Self-heal symlink if this relay owns an active forwarded ctl socket
        if relay.relink_ctl_links_if_live() {
            ctl_ok = check_ctl_sock_health(relay);
        }
    }

    let relay_c = Arc::clone(relay);
    let home = relay.home_dir.clone();
    let xdg = relay.xdg_runtime.clone();
    let raw_lines = tokio::task::spawn_blocking(move || {
        if has_zmx && !zmx_pairs.is_empty() {
            relay_c.update_daemon_pids_from_pairs(&zmx_pairs);
        }
        collect_metrics_blocking(&home, &xdg, zmx_pairs, has_zmx, ctl_ok, &env_patterns)
    })
    .await
    .map_err(|e| format!("metrics task failed: {e}"))?;

    Ok(json!({
        "raw_lines": raw_lines,
        "ctl_sock_ok": ctl_ok,
    }))
}

async fn handle_session_cwds(relay: &Arc<Relay>) -> Result<Value, String> {
    let zmx_bin = relay.get_zmx_bin();
    let (has_zmx, zmx_pairs) = if !zmx_bin.is_empty() {
        match run_zmx_list_raw(relay, 1_500).await {
            Ok((0, out)) => (true, parse_zmx_pid_pairs(&out)),
            _ => (true, Vec::new()),
        }
    } else {
        (false, Vec::new())
    };

    let relay_c = Arc::clone(relay);
    let cwds = tokio::task::spawn_blocking(move || {
        if has_zmx && !zmx_pairs.is_empty() {
            relay_c.update_daemon_pids_from_pairs(&zmx_pairs);
        }
        let pairs = if has_zmx {
            zmx_pairs
        } else {
            fallback_proc_zmx_pairs()
        };
        let mut by_sess: HashMap<String, (u32, String)> = HashMap::new();
        let mut fuse_mounts: Option<Vec<String>> = None;
        for (pid, sess) in pairs {
            if let Some(cwd) = read_proc_cwd(pid, &mut fuse_mounts) {
                match by_sess.get(&sess) {
                    Some((prev_pid, _)) if *prev_pid <= pid => {}
                    _ => {
                        by_sess.insert(sess, (pid, cwd));
                    }
                }
            }
        }
        by_sess
            .into_iter()
            .map(|(k, (_, v))| (k, v))
            .collect::<HashMap<String, String>>()
    })
    .await
    .map_err(|e| format!("session_cwds task failed: {e}"))?;

    Ok(json!({ "cwds": cwds }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_zmx_pid_pairs_works() {
        let sample = "session_name=kmux_w1_p1\tpid=4210\tclients=1\nname=dev\tpid=99\tclients=0\n";
        let pairs = parse_zmx_pid_pairs(sample);
        assert_eq!(
            pairs,
            vec![(4210, "kmux_w1_p1".to_string()), (99, "dev".to_string())]
        );
    }

    #[test]
    fn read_fuse_mounts_decodes_escapes() {
        let td = env::temp_dir().join(format!("kmux-fuse-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&td);
        let mp_file = td.join("mounts");
        fs::write(
            &mp_file,
            "myfuse /mnt/workspace fuse.myfuse rw 0 0\n\
             overlay / overlay rw 0 0\n\
             myfs /mnt/my\\040drive fuse rw 0 0\n",
        )
        .unwrap();
        let mounts = read_fuse_mountpoints(&mp_file);
        let _ = fs::remove_dir_all(&td);
        assert_eq!(
            mounts,
            vec!["/mnt/workspace".to_string(), "/mnt/my drive".to_string()]
        );
    }

    #[tokio::test]
    async fn exec_rpc_handles_argv_stdin_and_timeout() {
        let relay = Relay::new();
        let resp = dispatch_rpc(
            Arc::clone(&relay),
            RpcReq {
                id: 7,
                method: "exec".to_string(),
                params: json!({
                    "argv": ["/bin/sh", "-c", "cat; printf '_TAIL'"],
                    "stdin": "HELLO",
                    "timeout_ms": 2000
                }),
                timeout_ms: 2000,
            },
        )
        .await;
        assert!(resp.ok, "resp={resp:?}");
        let res = resp.result.unwrap();
        assert_eq!(res["exit_code"], 0);
        assert_eq!(res["stdout"], "HELLO_TAIL");
        assert_eq!(res["timed_out"], false);

        // Timeout test
        let resp2 = dispatch_rpc(
            Arc::clone(&relay),
            RpcReq {
                id: 8,
                method: "exec".to_string(),
                params: json!({
                    "cmd": "sleep 5",
                    "timeout_ms": 150
                }),
                timeout_ms: 150,
            },
        )
        .await;
        assert!(resp2.ok);
        let res2 = resp2.result.unwrap();
        assert_eq!(res2["timed_out"], true);
        assert_eq!(res2["exit_code"], 124);
    }

    #[tokio::test]
    async fn persist_pane_vars_rpc_roundtrip() {
        let td = env::temp_dir().join(format!("kmux-pv-rpc-{}", std::process::id()));
        let _ = fs::remove_dir_all(&td);
        let _ = fs::create_dir_all(&td);
        let mut relay = Relay::new_with_home(td.clone());
        let resp = dispatch_rpc(
            Arc::clone(&relay),
            RpcReq {
                id: 9,
                method: "persist_pane_vars".to_string(),
                params: json!({
                    "batch": {
                        "kmux_w1_p1": {"pin_icon": "M", "pin_badge": "5", "ignored_key": "nope"}
                    }
                }),
                timeout_ms: 2000,
            },
        )
        .await;
        assert!(resp.ok, "resp={resp:?}");
        assert_eq!(resp.result.unwrap()["updated"], 1);
        let pv = td.join(".local/state/kitty-mux/pane-vars/kmux_w1_p1.json");
        let parsed: Value = serde_json::from_str(&fs::read_to_string(&pv).unwrap()).unwrap();
        assert_eq!(parsed["pin_icon"], "M");
        assert_eq!(parsed["pin_badge"], "5");
        assert!(parsed.get("ignored_key").is_none());

        // Clear all keys removes the file
        let resp2 = dispatch_rpc(
            Arc::clone(&relay),
            RpcReq {
                id: 10,
                method: "persist_pane_vars".to_string(),
                params: json!({
                    "batch": {
                        "kmux_w1_p1": {"pin_icon": "", "pin_badge": ""}
                    }
                }),
                timeout_ms: 2000,
            },
        )
        .await;
        assert!(resp2.ok);
        assert!(!pv.exists());
        let _ = fs::remove_dir_all(&td);
        let _ = &mut relay;
    }

    #[tokio::test]
    async fn metrics_rpc_emits_structured_lines() {
        let relay = Relay::new();
        let resp = dispatch_rpc(
            Arc::clone(&relay),
            RpcReq {
                id: 11,
                method: "metrics".to_string(),
                params: json!({}),
                timeout_ms: 3000,
            },
        )
        .await;
        assert!(resp.ok, "resp={resp:?}");
        let raw = resp.result.unwrap()["raw_lines"].as_str().unwrap().to_string();
        assert!(raw.contains("NCPU "), "raw={raw}");
        assert!(raw.contains("OS "), "raw={raw}");
        assert!(raw.contains("CTL_SOCK "), "raw={raw}");
        assert!(
            raw.contains("HOST_CFG_B64 ") || raw.contains("HOST_CFG_ABSENT 1"),
            "raw={raw}"
        );
        if cfg!(target_os = "linux") {
            assert!(raw.contains("STAT "), "raw={raw}");
            assert!(raw.contains("MEM "), "raw={raw}");
            assert!(raw.contains("DISK "), "raw={raw}");
        }
    }

    #[test]
    fn encode_base64_matches_rfc4648() {
        assert_eq!(encode_base64(b""), "");
        assert_eq!(encode_base64(b"f"), "Zg==");
        assert_eq!(encode_base64(b"fo"), "Zm8=");
        assert_eq!(encode_base64(b"foo"), "Zm9v");
        assert_eq!(encode_base64(b"[goto]\nk = {}\n"), "W2dvdG9dCmsgPSB7fQo=");
    }

    #[tokio::test]
    async fn relay_stats_rpc_reports_breaker_and_streams() {
        let relay = Relay::new();
        let resp = dispatch_rpc(
            Arc::clone(&relay),
            RpcReq {
                id: 12,
                method: "relay_stats".to_string(),
                params: json!({}),
                timeout_ms: 2000,
            },
        )
        .await;
        assert!(resp.ok, "resp={resp:?}");
        let res = resp.result.unwrap();
        assert_eq!(res["recycles_total"], 0);
        assert_eq!(res["breaker"]["enabled"], true);
        assert!(res["streams"].is_array());
    }

    #[test]
    fn select_fg_pid_finds_child_in_same_pgrp_for_resurrect_wrapper() {
        let mut procs: HashMap<u32, (u32, i32, i32)> = HashMap::new();
        // Resurrect wrapper `/bin/sh -c ...` (pid=100, pgid=100, tpgid=100) + child (pid=101, ppid=100, pgid=100)
        procs.insert(100, (99, 100, 100));
        procs.insert(101, (100, 100, 100));
        procs.insert(102, (101, 100, 100));
        assert_eq!(select_fg_pid_for_pgrp(100, 100, &procs), Some(101));

        // Idle interactive shell (pid=200, pgid=200, tpgid=200) with no child in pgrp 200
        procs.insert(200, (199, 200, 200));
        assert_eq!(select_fg_pid_for_pgrp(200, 200, &procs), None);
    }

    #[test]
    fn glob_match_and_env_filtering() {
        assert!(glob_match(b"MY_APP*", b"MY_APP"));
        assert!(glob_match(b"MY_APP*", b"MY_APP_MODE"));
        assert!(!glob_match(b"MY_APP*", b"OTHER_MY_APP"));
        assert!(glob_match(b"FOO_?", b"FOO_1"));
        assert!(!glob_match(b"FOO_?", b"FOO_12"));
        assert!(glob_match(b"FOO_[AB]", b"FOO_B"));
        assert!(!glob_match(b"FOO_[AB]", b"FOO_C"));
        assert!(glob_match(b"FOO_[!0-9]", b"FOO_X"));
        assert!(!glob_match(b"FOO_[!0-9]", b"FOO_7"));
        assert!(glob_match(b"FOO_[a-z]", b"FOO_m"));
        assert!(glob_match(b"a[", b"a["));
        assert!(glob_match(b"*a*b*c*", b"xxayybzzcww"));

        let pats = parse_env_patterns(&json!({
            "env_patterns": ["MY_APP*", "MY_APP*", "BAD PAT", "BAD=1", "", "EXACT"]
        }));
        assert_eq!(pats, vec!["MY_APP*".to_string(), "EXACT".to_string()]);

        let fg_bytes = b"MY_APP_A=1\0MY_APP_SHARED=on\0MY_APP_BAD=x\ny\0SECRET=tok\01BAD=2\0EXACT=v\0";
        let base_bytes = b"MY_APP_SHARED=on\0EXACT=old\0";
        let fg = parse_proc_environ_bytes(fg_bytes, &pats);
        let base = parse_proc_environ_bytes(base_bytes, &pats);
        let diff = diff_env_maps(fg.clone(), Some(&base), true);
        assert_eq!(diff.get("MY_APP_A").and_then(|v| v.as_str()), Some("1"));
        assert_eq!(diff.get("EXACT").and_then(|v| v.as_str()), Some("v"));
        assert!(!diff.contains_key("MY_APP_SHARED"));
        assert!(!diff.contains_key("MY_APP_BAD"));
        assert!(!diff.contains_key("SECRET"));
        assert!(!diff.contains_key("1BAD"));

        // Missing base env skips diff when require_base=true, keeps fg when false
        assert!(diff_env_maps(fg.clone(), None, true).is_empty());
        assert_eq!(diff_env_maps(fg, None, false).len(), 3);
    }
}

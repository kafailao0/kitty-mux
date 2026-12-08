//! Native Rust `pane-vars` replay and atomic persistence matching `kitty_mux/var_schema.py`.

use crate::proto::{base64_encode, is_valid_session_name};
use serde_json::{Map, Value};
use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{self, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicU64, Ordering};

const STRUCTURAL_PANE_VARS: &[&str] = &["pin_icon", "tab_name"];
const TRANSIENT_APP_PANE_VARS: &[&str] = &["pin_badge", "tab_badge", "notify_priority"];
const PERSISTED_PANE_VARS_ORDER: &[&str] = &[
    "pin_icon",
    "tab_name",
    "pin_badge",
    "tab_badge",
    "notify_priority",
    "notify_suppress",
    "notify_always",
];

static TMP_SEQ: AtomicU64 = AtomicU64::new(1);

struct PaneVarsLock {
    file: File,
}

impl PaneVarsLock {
    fn acquire(dir: &Path) -> io::Result<Self> {
        let lock_path = dir.join(".lock");
        let file = fs::OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .mode(0o600)
            .open(&lock_path)?;
        let fd = file.as_raw_fd();
        loop {
            let rc = unsafe { libc::flock(fd, libc::LOCK_EX) };
            if rc == 0 {
                return Ok(Self { file });
            }
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
    }
}

impl Drop for PaneVarsLock {
    fn drop(&mut self) {
        let fd = self.file.as_raw_fd();
        unsafe {
            let _ = libc::flock(fd, libc::LOCK_UN);
        }
    }
}

pub fn pane_vars_file_path(home_dir: &Path, session: &str) -> PathBuf {
    home_dir
        .join(".local/state/kitty-mux/pane-vars")
        .join(format!("{session}.json"))
}

/// Atomically persist filtered `pane-vars` updates for one or more sessions.
/// Empty values delete the corresponding key; if no keys remain the JSON file is removed.
pub fn persist_pane_vars_batch(
    home_dir: &Path,
    batch: &HashMap<String, HashMap<String, String>>,
) -> usize {
    let dir = home_dir.join(".local/state/kitty-mux/pane-vars");
    if fs::create_dir_all(&dir).is_err() {
        return 0;
    }
    let _ = fs::set_permissions(&dir, fs::Permissions::from_mode(0o700));
    let Ok(_lock) = PaneVarsLock::acquire(&dir) else {
        return 0;
    };

    let mut updated_sessions = 0usize;
    for (sess, updates) in batch {
        let s = sess.trim();
        if s.is_empty() || s.chars().all(|c| c.is_ascii_digit()) || !is_valid_session_name(s) {
            continue;
        }
        let mut filtered: Vec<(&str, String)> = Vec::new();
        for (k, v) in updates {
            let ks = k.trim();
            if let Some(&allowed) = PERSISTED_PANE_VARS_ORDER.iter().find(|&&ak| ak == ks) {
                filtered.push((allowed, v.clone()));
            }
        }
        if filtered.is_empty() {
            continue;
        }
        let path = dir.join(format!("{s}.json"));
        let mut cur: Map<String, Value> = fs::read_to_string(&path)
            .ok()
            .and_then(|raw| serde_json::from_str::<Value>(&raw).ok())
            .and_then(|v| v.as_object().cloned())
            .unwrap_or_default();

        for (k, v) in filtered {
            if v.is_empty() {
                cur.remove(k);
            } else {
                cur.insert(k.to_string(), Value::String(v));
            }
        }

        if cur.is_empty() {
            let _ = fs::remove_file(&path);
            updated_sessions += 1;
            continue;
        }

        let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let tmp = dir.join(format!(".{s}.{}.{seq}.tmp", process::id()));
        let Ok(bytes) = serde_json::to_vec(&Value::Object(cur)) else {
            continue;
        };
        let wrote = fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tmp)
            .and_then(|mut f| {
                f.write_all(&bytes)?;
                f.flush()
            });
        if wrote.is_ok() && fs::rename(&tmp, &path).is_ok() {
            updated_sessions += 1;
        } else {
            let _ = fs::remove_file(&tmp);
        }
    }
    updated_sessions
}

/// Strip stale transient app vars (`pin_badge`, `tab_badge`, `notify_priority`) when creating a
/// fresh `zmx` session (e.g. post-reboot resurrect), while preserving user-owned vars
/// (`pin_icon`, `tab_name`, `notify_suppress`, `notify_always`). Deletes the file if empty.
pub fn prune_transient_pane_vars_on_create(home_dir: &Path, session: &str) {
    let pv_path = pane_vars_file_path(home_dir, session);
    if !pv_path.exists() {
        return;
    }
    let mut inner = HashMap::new();
    for &k in TRANSIENT_APP_PANE_VARS {
        inner.insert(k.to_string(), String::new());
    }
    let mut batch = HashMap::new();
    batch.insert(session.to_string(), inner);
    let _ = persist_pane_vars_batch(home_dir, &batch);
}

/// Build ST-terminated OSC 1337 SetUserVar replay bytes for an existing `zmx` session.
/// Structural vars (`pin_icon`, `tab_name`) are preserved when absent; runtime vars
/// (`pin_badge`, `tab_badge`, `notify_priority`, `notify_suppress`, `notify_always`) are
/// explicitly cleared.
pub fn build_pane_vars_replay_seq(pv_path: &Path) -> Vec<u8> {
    let map = fs::read_to_string(pv_path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v.as_object().cloned())
        .unwrap_or_default();

    let mut out = Vec::with_capacity(256);
    for &key in PERSISTED_PANE_VARS_ORDER {
        let val = map.get(key).and_then(|v| v.as_str()).unwrap_or("");
        if !val.is_empty() {
            let enc = base64_encode(val.as_bytes());
            out.extend_from_slice(b"\x1b]1337;SetUserVar=");
            out.extend_from_slice(key.as_bytes());
            out.push(b'=');
            out.extend_from_slice(enc.as_bytes());
            out.extend_from_slice(b"\x1b\\");
        } else if !STRUCTURAL_PANE_VARS.contains(&key) {
            out.extend_from_slice(b"\x1b]1337;SetUserVar=");
            out.extend_from_slice(key.as_bytes());
            out.extend_from_slice(b"=\x1b\\");
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Arc, Barrier};
    use std::thread;
    use std::time::Duration;

    #[test]
    fn persist_pane_vars_concurrent_threads_no_lost_updates() {
        let td = std::env::temp_dir().join(format!("kmux-pv-conc-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();

        let keys: [(&str, &str); 7] = [
            ("pin_icon", "M"),
            ("tab_name", "docs"),
            ("pin_badge", "4"),
            ("tab_badge", "2"),
            ("notify_priority", "high"),
            ("notify_suppress", "1"),
            ("notify_always", "1"),
        ];
        let barrier = Arc::new(Barrier::new(keys.len()));
        let mut handles = Vec::new();
        for (k, v) in keys {
            let td_c = td.clone();
            let bar_c = Arc::clone(&barrier);
            handles.push(thread::spawn(move || {
                bar_c.wait();
                for _ in 0..10 {
                    let mut inner = HashMap::new();
                    inner.insert(k.to_string(), v.to_string());
                    let mut batch = HashMap::new();
                    batch.insert("kmux_w1_p1".to_string(), inner);
                    assert_eq!(persist_pane_vars_batch(&td_c, &batch), 1);
                }
            }));
        }
        for h in handles {
            h.join().unwrap();
        }

        let pv = pane_vars_file_path(&td, "kmux_w1_p1");
        let parsed: Value = serde_json::from_str(&fs::read_to_string(&pv).unwrap()).unwrap();
        for (k, v) in keys {
            assert_eq!(parsed[k], v, "lost update for key {k}");
        }
        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn persist_pane_vars_respects_external_flock() {
        let td = std::env::temp_dir().join(format!("kmux-pv-flock-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        let dir = td.join(".local/state/kitty-mux/pane-vars");
        fs::create_dir_all(&dir).unwrap();

        let ext_lock = PaneVarsLock::acquire(&dir).unwrap();
        let (tx, rx) = std::sync::mpsc::channel();
        let td_c = td.clone();
        let h = thread::spawn(move || {
            let mut inner = HashMap::new();
            inner.insert("pin_badge".to_string(), "9".to_string());
            let mut batch = HashMap::new();
            batch.insert("kmux_w1_p2".to_string(), inner);
            let n = persist_pane_vars_batch(&td_c, &batch);
            let _ = tx.send(n);
        });

        // Must block while external lock is held
        assert!(rx.recv_timeout(Duration::from_millis(120)).is_err());
        drop(ext_lock);

        assert_eq!(rx.recv_timeout(Duration::from_secs(2)).unwrap(), 1);
        h.join().unwrap();
        let pv = pane_vars_file_path(&td, "kmux_w1_p2");
        let parsed: Value = serde_json::from_str(&fs::read_to_string(&pv).unwrap()).unwrap();
        assert_eq!(parsed["pin_badge"], "9");
        let _ = fs::remove_dir_all(&td);
    }

    #[test]
    fn prune_transient_on_create_preserves_user_notify_vars_and_deletes_empty() {
        let td = std::env::temp_dir().join(format!("kmux-pv-prune-{}", process::id()));
        let _ = fs::remove_dir_all(&td);
        fs::create_dir_all(&td).unwrap();

        let mut batch = HashMap::new();
        batch.insert(
            "kmux_w1_p1".to_string(),
            HashMap::from([
                ("notify_always".to_string(), "1".to_string()),
                ("pin_icon".to_string(), "D".to_string()),
                ("tab_badge".to_string(), "3".to_string()),
                ("notify_priority".to_string(), "low".to_string()),
            ]),
        );
        batch.insert(
            "kmux_w1_p2".to_string(),
            HashMap::from([
                ("pin_badge".to_string(), "2".to_string()),
                ("notify_priority".to_string(), "high".to_string()),
            ]),
        );
        assert_eq!(persist_pane_vars_batch(&td, &batch), 2);

        prune_transient_pane_vars_on_create(&td, "kmux_w1_p1");
        prune_transient_pane_vars_on_create(&td, "kmux_w1_p2");

        let pv1 = pane_vars_file_path(&td, "kmux_w1_p1");
        let parsed: Value = serde_json::from_str(&fs::read_to_string(&pv1).unwrap()).unwrap();
        assert_eq!(parsed["notify_always"], "1");
        assert_eq!(parsed["pin_icon"], "D");
        assert!(parsed.get("tab_badge").is_none());
        assert!(parsed.get("notify_priority").is_none());

        // Session with only transient app vars has its file removed cleanly.
        assert!(!pane_vars_file_path(&td, "kmux_w1_p2").exists());
        let _ = fs::remove_dir_all(&td);
    }
}

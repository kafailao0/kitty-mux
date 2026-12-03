//! Native Rust `pane-vars` replay and atomic persistence matching `kitty_mux/var_schema.py`.

use crate::proto::{base64_encode, is_valid_session_name};
use serde_json::{Map, Value};
use std::collections::HashMap;
use std::fs;
use std::io::Write;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process;
use std::sync::atomic::{AtomicU64, Ordering};

const STRUCTURAL_PANE_VARS: &[&str] = &["pin_icon", "tab_name"];
const PERSISTED_PANE_VARS_ORDER: &[&str] = &[
    "pin_icon",
    "tab_name",
    "pin_badge",
    "tab_badge",
    "notify_priority",
    "notify_suppress",
];

static TMP_SEQ: AtomicU64 = AtomicU64::new(1);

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

/// Build ST-terminated OSC 1337 SetUserVar replay bytes for an existing `zmx` session.
/// Structural vars (`pin_icon`, `tab_name`) are preserved when absent; runtime vars
/// (`pin_badge`, `tab_badge`, `notify_priority`, `notify_suppress`) are explicitly cleared.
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

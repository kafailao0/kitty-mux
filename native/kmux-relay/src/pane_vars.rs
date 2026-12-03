//! Native Rust `pane-vars` replay matching `kitty_mux/var_schema.py`.

use crate::proto::base64_encode;
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};

const STRUCTURAL_PANE_VARS: &[&str] = &["pin_icon", "tab_name"];
const PERSISTED_PANE_VARS_ORDER: &[&str] = &[
    "pin_icon",
    "tab_name",
    "pin_badge",
    "tab_badge",
    "notify_priority",
    "notify_suppress",
];

pub fn pane_vars_file_path(home_dir: &Path, session: &str) -> PathBuf {
    home_dir
        .join(".local/state/kitty-mux/pane-vars")
        .join(format!("{session}.json"))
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

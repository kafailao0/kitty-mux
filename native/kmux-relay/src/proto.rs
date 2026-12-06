//! Binary framing protocol and 3-tier priority frame scheduler for `kmux-relay`.
//!
//! Wire format (10-byte big-endian fixed header, exact parity with `mux_proto.py`):
//! `[stream_id: u32][msg_type: u8][flags: u8][payload_len: u32][payload: payload_len bytes]`

use serde::{Deserialize, Serialize};
use std::collections::{HashMap, VecDeque};
use std::io;
use std::sync::Mutex;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::sync::Notify;

pub const PROTO_VERSION: u32 = 1;
pub const FRAME_HEADER_LEN: usize = 10;
pub const MAX_PAYLOAD_LEN: usize = 1024 * 1024;
pub const MAX_PTY_CHUNK: usize = 16 * 1024;
pub const INITIAL_STREAM_WINDOW: i64 = 128 * 1024;
pub const MAX_STREAM_WINDOW: i64 = 1024 * 1024;

// Control plane (stream_id == 0)
pub const MSG_HELLO: u8 = 0x01;
pub const MSG_HELLO_ACK: u8 = 0x02;
pub const MSG_PING: u8 = 0x03;
pub const MSG_PONG: u8 = 0x04;
pub const MSG_FOCUS_HINT: u8 = 0x07;
pub const MSG_SHUTDOWN: u8 = 0x0A;
pub const MSG_RPC_REQ: u8 = 0x0B;
pub const MSG_RPC_RESP: u8 = 0x0C;

// Per-pane stream (stream_id >= 1)
pub const MSG_ATTACH: u8 = 0x10;
pub const MSG_ATTACH_OK: u8 = 0x11;
pub const MSG_ATTACH_ERR: u8 = 0x12;
pub const MSG_PTY_IN: u8 = 0x13;
pub const MSG_PTY_OUT: u8 = 0x14;
pub const MSG_RESIZE: u8 = 0x15;
pub const MSG_WINDOW_UPDATE: u8 = 0x16;
pub const MSG_DETACH: u8 = 0x17;
pub const MSG_EXITED: u8 = 0x18;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Frame {
    pub stream_id: u32,
    pub msg_type: u8,
    pub flags: u8,
    pub payload: Vec<u8>,
}

impl Frame {
    pub fn new(stream_id: u32, msg_type: u8, payload: Vec<u8>) -> Self {
        Self {
            stream_id,
            msg_type,
            flags: 0,
            payload,
        }
    }

    pub fn json<T: Serialize>(stream_id: u32, msg_type: u8, value: &T) -> io::Result<Self> {
        let payload = serde_json::to_vec(value)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
        if payload.len() > MAX_PAYLOAD_LEN {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "JSON payload exceeds MAX_PAYLOAD_LEN",
            ));
        }
        Ok(Self::new(stream_id, msg_type, payload))
    }

    pub fn exited(stream_id: u32, exit_code: i32, reason: &str) -> Self {
        let mut p = Vec::with_capacity(4 + reason.len());
        p.extend_from_slice(&exit_code.to_be_bytes());
        p.extend_from_slice(reason.as_bytes());
        Self::new(stream_id, MSG_EXITED, p)
    }

    pub fn decode_resize(&self) -> io::Result<(u16, u16)> {
        if self.payload.len() < 4 {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "short RESIZE"));
        }
        Ok((
            u16::from_be_bytes([self.payload[0], self.payload[1]]),
            u16::from_be_bytes([self.payload[2], self.payload[3]]),
        ))
    }

    pub fn decode_window_update(&self) -> io::Result<u32> {
        if self.payload.len() < 4 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "short WINDOW_UPDATE",
            ));
        }
        Ok(u32::from_be_bytes([
            self.payload[0],
            self.payload[1],
            self.payload[2],
            self.payload[3],
        ]))
    }
}

pub async fn read_frame_async<R: AsyncRead + Unpin>(r: &mut R) -> io::Result<Option<Frame>> {
    let mut hdr = [0u8; FRAME_HEADER_LEN];
    let mut got = 0usize;
    while got < FRAME_HEADER_LEN {
        let n = r.read(&mut hdr[got..]).await?;
        if n == 0 {
            if got == 0 {
                return Ok(None);
            }
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "truncated frame header",
            ));
        }
        got += n;
    }
    let stream_id = u32::from_be_bytes([hdr[0], hdr[1], hdr[2], hdr[3]]);
    let msg_type = hdr[4];
    let flags = hdr[5];
    let plen = u32::from_be_bytes([hdr[6], hdr[7], hdr[8], hdr[9]]) as usize;
    if plen > MAX_PAYLOAD_LEN {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("frame payload too large: {plen} > {MAX_PAYLOAD_LEN}"),
        ));
    }
    let mut payload = vec![0u8; plen];
    if plen > 0 {
        r.read_exact(&mut payload).await?;
    }
    Ok(Some(Frame {
        stream_id,
        msg_type,
        flags,
        payload,
    }))
}

pub async fn write_frame_async<W: AsyncWrite + Unpin>(w: &mut W, f: &Frame) -> io::Result<()> {
    if f.payload.len() > MAX_PAYLOAD_LEN {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "frame payload exceeds MAX_PAYLOAD_LEN",
        ));
    }
    let mut hdr = [0u8; FRAME_HEADER_LEN];
    hdr[0..4].copy_from_slice(&f.stream_id.to_be_bytes());
    hdr[4] = f.msg_type;
    hdr[5] = f.flags;
    hdr[6..10].copy_from_slice(&(f.payload.len() as u32).to_be_bytes());
    w.write_all(&hdr).await?;
    if !f.payload.is_empty() {
        w.write_all(&f.payload).await?;
    }
    Ok(())
}

// --- JSON payloads ---

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Hello {
    #[serde(default)]
    pub version: u32,
    #[serde(default)]
    pub host: String,
    #[serde(default)]
    pub ctl_remote_sock: String,
    #[serde(default)]
    pub ctl_remote_dir: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HelloAck {
    pub version: u32,
    pub server_pid: u32,
    pub zmx_bin: String,
    pub ctl_sock_linked: String,
    #[serde(default)]
    pub caps: Vec<String>,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub boot_id: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct RpcReq {
    #[serde(default)]
    pub id: u64,
    #[serde(default)]
    pub method: String,
    #[serde(default)]
    pub params: serde_json::Value,
    #[serde(default)]
    pub timeout_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RpcResp {
    pub id: u64,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<serde_json::Value>,
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub error: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct FocusHint {
    #[serde(default)]
    pub host: String,
    #[serde(default)]
    pub session: String,
    #[serde(default)]
    pub stream_id: u32,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct AttachReq {
    #[serde(default)]
    pub host: String,
    #[serde(default)]
    pub session: String,
    #[serde(default)]
    pub ws_id: String,
    #[serde(default)]
    pub client_id: String,
    #[serde(default)]
    pub dir: String,
    #[serde(default)]
    pub exec_cmd: String,
    #[serde(default)]
    pub resurrect_cmd: String,
    #[serde(default)]
    pub prefill_cmd: String,
    #[serde(default)]
    pub auto: bool,
    #[serde(default)]
    pub auto_key: String,
    #[serde(default)]
    pub once: bool,
    #[serde(default)]
    pub connect_timeout: u32,
    #[serde(default)]
    pub cols: u16,
    #[serde(default)]
    pub rows: u16,
    #[serde(default)]
    pub term: String,
    #[serde(default)]
    pub colorterm: String,
    #[serde(default)]
    pub kitty_window_id: String,
    #[serde(default)]
    pub local_ctl_sock: String,
    #[serde(default)]
    pub is_reconnect: bool,
    #[serde(default)]
    pub no_create: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AttachOk {
    pub session: String,
    pub stream_id: u32,
    pub reconnected: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AttachErr {
    pub code: String,
    pub message: String,
    pub retryable: bool,
}

// --- 4-tier async PriorityWriter ---
// P0: Control frames (HELLO_ACK, PONG, ATTACH_OK/ERR, EXITED)
// P1: Focused stream PTY_OUT
// P2a: Control-plane RPC responses (MSG_RPC_RESP — never starved by background floods)
// P2b: Fair round-robin PTY_OUT across non-focused streams

struct PwInner {
    closed: bool,
    focused_id: u32,
    p0: VecDeque<Frame>,
    p_rpc: VecDeque<Frame>,
    streams: HashMap<u32, VecDeque<Frame>>,
    rr: VecDeque<u32>,
}

pub struct PriorityWriter {
    inner: Mutex<PwInner>,
    notify: Notify,
}

impl PriorityWriter {
    pub fn new() -> Self {
        Self {
            inner: Mutex::new(PwInner {
                closed: false,
                focused_id: 0,
                p0: VecDeque::new(),
                p_rpc: VecDeque::new(),
                streams: HashMap::new(),
                rr: VecDeque::new(),
            }),
            notify: Notify::new(),
        }
    }

    pub fn set_focus(&self, stream_id: u32) {
        if let Ok(mut g) = self.inner.lock() {
            g.focused_id = stream_id;
        }
    }

    pub fn enqueue_control(&self, f: Frame) {
        if let Ok(mut g) = self.inner.lock() {
            if !g.closed {
                g.p0.push_back(f);
                self.notify.notify_one();
            }
        }
    }

    pub fn enqueue_rpc(&self, f: Frame) {
        if let Ok(mut g) = self.inner.lock() {
            if !g.closed {
                g.p_rpc.push_back(f);
                self.notify.notify_one();
            }
        }
    }

    pub fn enqueue_pty_out(&self, f: Frame) {
        if let Ok(mut g) = self.inner.lock() {
            if !g.closed {
                let sid = f.stream_id;
                if !g.streams.contains_key(&sid) {
                    g.rr.push_back(sid);
                    g.streams.insert(sid, VecDeque::new());
                }
                if let Some(q) = g.streams.get_mut(&sid) {
                    q.push_back(f);
                }
                self.notify.notify_one();
            }
        }
    }

    pub fn drop_stream(&self, stream_id: u32) -> usize {
        if let Ok(mut g) = self.inner.lock() {
            g.rr.retain(|&id| id != stream_id);
            if let Some(q) = g.streams.remove(&stream_id) {
                return q
                    .iter()
                    .filter(|f| f.msg_type == MSG_PTY_OUT)
                    .map(|f| f.payload.len())
                    .sum();
            }
        }
        0
    }

    pub fn close(&self) {
        if let Ok(mut g) = self.inner.lock() {
            g.closed = true;
            self.notify.notify_waiters();
        }
    }

    pub fn has_pending(&self) -> bool {
        if let Ok(g) = self.inner.lock() {
            !g.p0.is_empty() || !g.p_rpc.is_empty() || !g.streams.is_empty()
        } else {
            false
        }
    }

    fn try_pop(&self) -> Option<Option<Frame>> {
        let mut g = self.inner.lock().ok()?;
        // P0: control frames first
        if let Some(f) = g.p0.pop_front() {
            return Some(Some(f));
        }
        // P1: focused stream
        let fid = g.focused_id;
        if fid != 0 {
            if let Some(q) = g.streams.get_mut(&fid) {
                if let Some(f) = q.pop_front() {
                    if q.is_empty() {
                        g.streams.remove(&fid);
                    }
                    return Some(Some(f));
                }
            }
        }
        // P2a: control-plane RPC responses (below interactive focus, above background floods)
        if let Some(f) = g.p_rpc.pop_front() {
            return Some(Some(f));
        }
        // P2b: fair round-robin across remaining streams
        while let Some(sid) = g.rr.pop_front() {
            if let Some(q) = g.streams.get_mut(&sid) {
                if let Some(f) = q.pop_front() {
                    if q.is_empty() {
                        g.streams.remove(&sid);
                    } else {
                        g.rr.push_back(sid);
                    }
                    return Some(Some(f));
                }
            }
        }
        if g.closed {
            Some(None)
        } else {
            None
        }
    }

    pub async fn next(&self) -> Option<Frame> {
        loop {
            let notified = self.notify.notified();
            if let Some(res) = self.try_pop() {
                return res;
            }
            notified.await;
        }
    }
}

pub fn base64_encode(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(((input.len() + 2) / 3) * 4);
    let mut i = 0;
    while i < input.len() {
        let b0 = input[i] as u32;
        let b1 = if i + 1 < input.len() { input[i + 1] as u32 } else { 0 };
        let b2 = if i + 2 < input.len() { input[i + 2] as u32 } else { 0 };
        let triple = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((triple >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((triple >> 12) & 0x3F) as usize] as char);
        out.push(if i + 1 < input.len() { TABLE[((triple >> 6) & 0x3F) as usize] as char } else { '=' });
        out.push(if i + 2 < input.len() { TABLE[(triple & 0x3F) as usize] as char } else { '=' });
        i += 3;
    }
    out
}

pub fn is_valid_session_name(name: &str) -> bool {
    if name.is_empty() || name.len() > 128 {
        return false;
    }
    let bytes = name.as_bytes();
    bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|&b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'@' | b':' | b'-'))
}

pub fn is_valid_ws_id(ws_id: &str) -> bool {
    if ws_id.is_empty() || ws_id.len() > 64 {
        return false;
    }
    let bytes = ws_id.as_bytes();
    bytes[0].is_ascii_alphanumeric()
        && bytes[1..]
            .iter()
            .all(|&b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
}

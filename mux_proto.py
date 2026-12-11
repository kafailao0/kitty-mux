"""Binary framing protocol and message helpers for kitty-mux single-tunnel transport.

Wire format (10-byte big-endian fixed header):
    [stream_id: u32][msg_type: u8][flags: u8][payload_len: u32][payload: payload_len bytes]

- ``stream_id == 0``: Control plane (HELLO, PING/PONG, TUNNEL_STATE, RETRY_NOW, FOCUS_HINT,
  STATUS_REQ/RESP, SHUTDOWN, RPC_REQ/RESP).
- ``stream_id >= 1``: Per-pane bidirectional stream (ATTACH, ATTACH_OK/ERR, PTY_IN, PTY_OUT,
  RESIZE, WINDOW_UPDATE, DETACH, EXITED).

Zero non-stdlib imports so ``mux_attach.py`` stays ultra-lightweight (~5-7 MB RSS).
"""

from __future__ import annotations

import json
import os
import re
import struct
from typing import Any

PROTO_VERSION = 1

HEADER_STRUCT = struct.Struct('>IBBI')
FRAME_HEADER_LEN = HEADER_STRUCT.size  # 10 bytes

MAX_PAYLOAD_LEN = 1024 * 1024         # 1 MiB hard frame limit (fits control-plane RPCs)
MAX_PTY_CHUNK = 16 * 1024             # 16 KiB per PTY_OUT frame
INITIAL_STREAM_WINDOW = 128 * 1024    # 128 KiB initial credit window per stream
WINDOW_UPDATE_THRESHOLD = 64 * 1024   # Send credit grant once 64 KiB consumed
MAX_STREAM_WINDOW = 1024 * 1024       # 1 MiB credit cap

FLAG_RECONNECT = 0x01

# Control plane (stream_id == 0)
MSG_HELLO = 0x01
MSG_HELLO_ACK = 0x02
MSG_PING = 0x03
MSG_PONG = 0x04
MSG_TUNNEL_STATE = 0x05
MSG_RETRY_NOW = 0x06
MSG_FOCUS_HINT = 0x07
MSG_STATUS_REQ = 0x08
MSG_STATUS_RESP = 0x09
MSG_SHUTDOWN = 0x0A
MSG_RPC_REQ = 0x0B
MSG_RPC_RESP = 0x0C

# Per-pane stream (stream_id >= 1)
MSG_ATTACH = 0x10
MSG_ATTACH_OK = 0x11
MSG_ATTACH_ERR = 0x12
MSG_PTY_IN = 0x13
MSG_PTY_OUT = 0x14
MSG_RESIZE = 0x15
MSG_WINDOW_UPDATE = 0x16
MSG_DETACH = 0x17
MSG_EXITED = 0x18

TTY_CLEANUP_SEQ = (
    b'\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l'
    b'\x1b[?2004l\x1b[?1049l\x1b[<u\x1b[r\x1b[?25h\x1b[0m'
)

_SESSION_NAME_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}\Z')
_HOST_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9._@:-]{0,254}\Z')
_WS_ID_RE = re.compile(r'\A[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z')


def is_valid_session_name(name: str) -> bool:
    return bool(name and _SESSION_NAME_RE.match(name))


def is_valid_host(host: str) -> bool:
    return bool(host and not host.startswith('-') and _HOST_RE.match(host))


def is_valid_ws_id(ws_id: str) -> bool:
    return bool(ws_id and _WS_ID_RE.match(ws_id))


def default_bridge_sock_path() -> str:
    env_p = (os.environ.get('KMUX_BRIDGE_SOCK') or '').strip()
    if env_p:
        return os.path.expanduser(env_p)
    xdg = (os.environ.get('XDG_STATE_HOME') or '').strip()
    base = os.path.expanduser(xdg) if xdg else os.path.expanduser('~/.local/state')
    return os.path.join(base, 'kitty', 'kmux-bridge.sock')


def encode_frame(stream_id: int, msg_type: int, payload: bytes = b'', flags: int = 0) -> bytes:
    plen = len(payload)
    if plen > MAX_PAYLOAD_LEN:
        raise ValueError(f'frame payload too large: {plen} > {MAX_PAYLOAD_LEN}')
    return HEADER_STRUCT.pack(stream_id & 0xFFFFFFFF, msg_type & 0xFF, flags & 0xFF, plen) + payload


def encode_json_frame(stream_id: int, msg_type: int, obj: Any, flags: int = 0) -> bytes:
    payload = json.dumps(obj, ensure_ascii=True, separators=(',', ':')).encode('utf-8')
    return encode_frame(stream_id, msg_type, payload, flags=flags)


def decode_json_payload(payload: bytes) -> dict[str, Any]:
    raw = json.loads(payload.decode('utf-8'))
    return raw if isinstance(raw, dict) else {}


def encode_resize(stream_id: int, cols: int, rows: int) -> bytes:
    c = max(1, min(65535, int(cols)))
    r = max(1, min(65535, int(rows)))
    return encode_frame(stream_id, MSG_RESIZE, struct.pack('>HH', c, r))


def decode_resize(payload: bytes) -> tuple[int, int]:
    if len(payload) < 4:
        raise ValueError('short RESIZE payload')
    return struct.unpack('>HH', payload[:4])


def encode_window_update(stream_id: int, delta: int) -> bytes:
    return encode_frame(stream_id, MSG_WINDOW_UPDATE, struct.pack('>I', max(0, int(delta)) & 0xFFFFFFFF))


def decode_window_update(payload: bytes) -> int:
    if len(payload) < 4:
        raise ValueError('short WINDOW_UPDATE payload')
    return int(struct.unpack('>I', payload[:4])[0])


def encode_exited(stream_id: int, exit_code: int, reason: str = '') -> bytes:
    return encode_frame(stream_id, MSG_EXITED, struct.pack('>i', int(exit_code)) + reason.encode('utf-8'))


def decode_exited(payload: bytes) -> tuple[int, str]:
    if len(payload) < 4:
        raise ValueError('short EXITED payload')
    code = int(struct.unpack('>i', payload[:4])[0])
    reason = payload[4:].decode('utf-8', errors='replace')
    return (code, reason)


def drain_frames(buf: bytearray) -> list[tuple[int, int, int, bytes]]:
    """Extract all complete `(stream_id, msg_type, flags, payload)` frames from `buf` in place."""
    frames: list[tuple[int, int, int, bytes]] = []
    pos = 0
    blen = len(buf)
    while blen - pos >= FRAME_HEADER_LEN:
        stream_id, msg_type, flags, plen = HEADER_STRUCT.unpack_from(buf, pos)
        if plen > MAX_PAYLOAD_LEN:
            raise ValueError(f'frame payload too large: {plen} > {MAX_PAYLOAD_LEN}')
        end = pos + FRAME_HEADER_LEN + plen
        if blen < end:
            break
        payload = bytes(buf[pos + FRAME_HEADER_LEN : end])
        frames.append((stream_id, msg_type, flags, payload))
        pos = end
    if pos:
        del buf[:pos]
    return frames
